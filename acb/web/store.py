"""Everything the web app persists, all as plain files in one private data folder.

data/
  journal.csv          the transactions (source of truth, editable in Excel)
  staging/<id>.json    imports waiting for review
  imports.json         import history (what was imported, when, from which file)
  documents/           every uploaded file, stored unchanged (evidence for an audit)
  documents.json       document index + which transactions each one supports
  audit.jsonl          append-only log of every change (who/when/before/after)
  settings.toml        personal defaults
  years.json           per-tax-year status and notes
  drip.json            per security: dates dividend reinvestment (DRIP) was turned on or off
"""
from __future__ import annotations

import hashlib
import json
import re
import tomllib
import uuid
from contextvars import ContextVar
from dataclasses import dataclass, field, replace
from datetime import date, datetime, timedelta
from decimal import Decimal
from pathlib import Path

from .. import drip as drip_plan, provinces
from .. import journal
from .. import dedupe, deposits
from ..importers import PARSERS, acbca, schwab
from ..importers import etrade, fidelity, pdf_text, questrade, td
from ..models import Kind, Txn
from . import quickstart, report

DEFAULT_SETTINGS = {"designate_47_3": False, "hide_47_3_hint": False, "hide_merger_refund": False, "superficial_loss": True, "fx_settlement": False, "marginal_rate": provinces.AUTO,
                    "province": "QC", "inclusion_rate": "0.5",
                    "province_set": False}      # True once the person chose their province: Québec is only the start value
IMAGE_EXT = {".png", ".jpg", ".jpeg", ".gif", ".webp", ".heic"}
_HASHED_ACCOUNT = re.compile(r"^Schwab [0-9a-f]{16}-")
YEAR_STATUSES = ["Not started", "In progress", "Filed", "Amended"]
DONE_STATUSES = ("Filed", "Amended")
_OLD_STATUSES = {"Ready for accountant": "In progress", "Sent to accountant": "In progress"}    # before Dec 2026


NOTE_LABELS = {Kind.VEST: "vest", Kind.ESPP: "ESPP purchase", Kind.BUY: "purchase", Kind.SELL: "sale",
               Kind.DRIP: "reinvestment", Kind.DIVIDEND: "dividend", Kind.WITHHOLDING: "tax withheld",
               Kind.TRANSFER: "transfer", Kind.OPENING: "opening balance", Kind.SPLIT: "split", Kind.ROC: "return of capital"}


OPERATION: ContextVar[str] = ContextVar("operation", default="")        # the request being handled


def _operation() -> dict:
    return {"op": OPERATION.get()} if OPERATION.get() else {}


def _short_note(txns: list, warnings: list[str]) -> str:
    """One line for the import history, e.g. "6 sales · 1 ESPP purchase · cash-only rows skipped"."""
    counts: dict = {}
    for t in txns:
        counts[t.kind] = counts.get(t.kind, 0) + 1
    parts = [f"{n} {NOTE_LABELS.get(k, k.value.lower())}{'s' if n != 1 and k != Kind.WITHHOLDING else ''}"
             for k, n in sorted(counts.items(), key=lambda kv: -kv[1])]
    if any(w.startswith("Cash-only rows") for w in warnings):
        parts.append("cash-only rows skipped")
    if not txns:
        parts.append("no transactions read")
    return " · ".join(parts)


FORMAT_LABELS = {
    "schwab-brokerage": "Schwab brokerage transaction history", "schwab-eac": "Schwab Equity Awards history",
    "adjustedcostbase.ca": "AdjustedCostBase.ca export", "etrade-benefit-history": "E*TRADE Benefit History",
    "etrade-gains-losses": "E*TRADE Gains & Losses", "etrade-release-confirmation": "E*TRADE release confirmation",
    "etrade-trade-confirmation": "E*TRADE trade confirmation", "etrade-merger-statement": "E*TRADE statement",
    "td-statement": "TD Direct Investing statement", "fidelity-netbenefits": "Fidelity custom transaction summary",
    "fidelity-year-end": "Fidelity year-end report",
    "fidelity-rsu-confirmation": "Fidelity RSU distribution confirmation",
    "fidelity-espp-confirmation": "Fidelity ESPP purchase confirmation",
    "fidelity-trade-confirmation": "Fidelity trade confirmation", "questrade-activities": "Questrade account activities"}
SUPPORTED = {
    ".csv": "CSV files the app reads: Schwab brokerage and Equity Awards transaction history, and AdjustedCostBase.ca "
            "exports.",
    ".xlsx": "Excel files the app reads: E*TRADE Benefit History and Gains & Losses (the expanded downloads), "
             "Questrade account activities.",
    ".pdf": "PDFs the app reads: Fidelity custom transaction summary, year-end report and trade confirmations, "
            "E*TRADE release and trade "
            "confirmations and the VMware merger statement, TD Direct Investing statements.",
}


def completed_message(updates: list[tuple[str, dict, str]], proof: list[str], existing: list[Txn]) -> dict:
    """What a file that only completes transactions already there did, one line per transaction."""
    by = {x.source: x for x in existing}
    changed: dict[str, dict] = {}
    for src, ch, _ in updates:
        changed.setdefault(src, {}).update(ch)
    what = {Kind.SELL: "sale", Kind.BUY: "purchase", Kind.VEST: "RSU vest", Kind.ESPP: "ESPP purchase"}
    lines, kinds = [], set()
    for src in dict.fromkeys([u[0] for u in updates] + list(proof)):
        x = by.get(src)
        if x is None:
            continue
        kinds.add(x.kind)
        c, bits = changed.get(src, {}), []
        if "price" in c:
            label = "market value" if x.kind in (Kind.VEST, Kind.ESPP) else "price"
            bits.append(f"{label} US${Decimal(c['price']).normalize():f}")
        if "fees" in c:
            bits.append(f"fees US${Decimal(c['fees']):,.2f}")
        day = f"{x.date.strftime('%b')} {x.date.day}, {x.date.year}"
        lines.append(f"{what.get(x.kind, x.kind.value.lower()).capitalize()} of {x.qty.normalize():f} {x.symbol} on {day}: "
                     + (", ".join(bits) + " filled in." if bits else "already complete."))
    noun = (what.get(next(iter(kinds)), "transaction") if len(kinds) == 1 else "transaction")
    title = (f"{noun.capitalize()} completed" if len(lines) == 1 else f"{len(lines)} {noun}s completed")
    return {"title": title, "message": " ".join(lines) + " Nothing new to add: this file is linked to "
            + ("it" if len(lines) == 1 else "them") + " as proof."}


def took_over_message(took: list[dict]) -> dict:
    """A file whose vests were all in from Schwab's copy: already done, one line per vest."""
    n, changed = len(took), sum(x["changed"] for x in took)
    return {"kind": "completed", "title": "Already added: nothing to do", "lines": [x["line"] for x in took],
            "message": ("This vest was" if n == 1 else f"These {n} vests were") + " already in your transactions. "
                       + (f"This file has priority over {' and '.join(sorted({x['over'] for x in took if x['changed']}))}, so its details "
                          "are used. " if changed else "")
                       + "The file is linked as proof."}


def upload_outcome(fmt: str | None, ext: str, has_rows: bool, unreadable: str, warnings: list[str]) -> dict:
    """What the upload box says about a file: kind = rows (open the review) | unrecognised | empty | unreadable |
    image, with a plain title and message for the others."""
    if has_rows:
        return {"kind": "rows"}
    if unreadable == "scan":
        return {"kind": "unreadable", "title": "No text in this PDF",
                "message": "It's a scan or a photo, so nothing can be read from it automatically. Download the "
                           "broker's own PDF or CSV instead, or add the transactions by hand."}
    if unreadable:
        return {"kind": "unreadable", "title": "This file couldn't be read",
                "message": "It may be damaged, password-protected, or not really a "
                           f"{ext.lstrip('.').upper() or 'supported'} file. Download it again from your broker and retry."}
    if fmt == "image":
        return {"kind": "image", "title": "Screenshot stored",
                "message": "Pictures aren't read automatically. Add the transactions by hand: the picture is shown "
                           "beside the form, and each one you add is linked to it."}
    if fmt == "fidelity-year-end":
        found = [w.split(": ", 1)[-1] for w in warnings if w.startswith(("RSU check", "ESPP purchase of")) or w.endswith(
            fidelity.NO_ESPP)]
        return {"kind": "read", "title": "Year-end report read: nothing to add",
                "message": " ".join(w[:1].upper() + w[1:] for w in found) + " The report is kept under Documents as proof."}
    if fmt in FORMAT_LABELS:
        why = next((w for w in warnings if w.startswith(("Cash-only rows", "Rows not imported"))), "")
        return {"kind": "empty", "title": "No transactions found in this file",
                "message": f"It's a {FORMAT_LABELS[fmt]}, but it has no purchases, sales, vests or dividends to add"
                           + (" (for example, no activity in the dates it covers)." if not why else f". {why}")}
    return {"kind": "unrecognised", "title": "This kind of file can't be imported",
            "message": SUPPORTED.get(ext, "The app reads CSV, Excel (.xlsx) and PDF files from Schwab, E*TRADE, "
                                          "Fidelity, Questrade and TD, and AdjustedCostBase.ca exports.")}


def _now() -> str:
    return datetime.now().isoformat(timespec="seconds")


def _safe_name(name: str) -> str:
    return re.sub(r"[^A-Za-z0-9._ ()-]", "_", Path(name).name)[:120] or "file"


MAX_RESTORE_BYTES = 1024 * 1024 * 1024     # uncompressed size of a backup being restored


@dataclass
class _Match:
    """How the rows of a file meet the rows already in the journal (Store._match)."""
    updates: list[tuple[str, dict, str]] = field(default_factory=list)   # rows already there that the file fills in
    proof: list[str] = field(default_factory=list)                       # rows already there that it's proof of
    explain: dict[str, str] = field(default_factory=dict)                # row of the file -> what it filled in
    known: dict[str, str] = field(default_factory=dict)                  # vest of the file already there -> why skipped
    reduced: list[str] = field(default_factory=list)                     # summary sales cut down for its confirmations
    warnings: list[str] = field(default_factory=list)
    match: dict[str, list[str]] = field(default_factory=dict)            # row of the file -> the rows it repeats
    left: list[dict] = field(default_factory=list)                       # rows not proposed at all: {row, match, why}
    before: list[Txn] = field(default_factory=list)                      # the file's rows as they were read
    have: set[str] = field(default_factory=set)                          # every row in the journal, not only those compared

    def leave_out(self, t: Txn, there: list[Txn], why: str) -> None:
        self.match[t.source] = [x.source for x in there]
        self.left.append({"row": journal.txn_to_row(t), "match": self.match[t.source], "why": why})

    def updates_of(self, source: str) -> dict:
        return {k: v for s, ch, _ in self.updates if s == source for k, v in ch.items()}

    def taken(self) -> set[str]:
        """Rows already there that a vest of the file accounts for: they can't be taken for another one too."""
        return {x for s in self.known if s not in self.have for x in self.match.get(s, [])}


NOT_IN_SUMMARY = ("rows", "text", "seen", "known", "known_match", "left_out")   # kept with the review, not in the list


class Store:
    def __init__(self, root: Path | str = "data"):
        self.root = Path(root)
        for sub in ("staging", "documents"):
            (self.root / sub).mkdir(parents=True, exist_ok=True)
        self.journal_path = self.root / "journal.csv"
        self._journal: tuple[bytes, list[Txn]] | None = None                 # see txns
        self._waiting: dict[str, tuple[bytes, str, list[Txn]]] = {}          # see _waiting_vests

    @property
    def is_demo(self) -> bool:
        return (self.root / "DEMO").exists()

    # ---------- small JSON helpers ----------
    def _read_json(self, name: str, default):
        p = self.root / name
        return json.loads(p.read_text()) if p.exists() else default

    def _write_json(self, name: str, data) -> None:
        p = self.root / name
        tmp = p.with_suffix(p.suffix + ".tmp")
        tmp.write_text(json.dumps(data, indent=1, default=str))
        tmp.replace(p)

    # ---------- audit log ----------
    def log(self, action: str, **details) -> None:
        with (self.root / "audit.jsonl").open("a", encoding="utf-8") as f:
            f.write(json.dumps({"at": _now(), "action": action, **_operation(), **details}, default=str) + "\n")

    def audit(self, limit: int | None = None) -> list[dict]:
        p = self.root / "audit.jsonl"
        if not p.exists():
            return []
        rows = [json.loads(line) for line in p.read_text(encoding="utf-8").splitlines() if line.strip()]
        rows.reverse()
        return rows[:limit] if limit else rows

    # ---------- settings ----------
    def settings(self) -> dict:
        s = dict(DEFAULT_SETTINGS)
        p = self.root / "settings.toml"
        if p.exists():
            s.update(tomllib.loads(p.read_text()))
        if s["province"] not in provinces.TOP_RATES:
            s["province"], s["province_set"] = "QC", False
        elif s["province"] != "QC":                         # saved before the app asked: it was chosen in Settings
            s["province_set"] = True
        top = f"{provinces.top_rate(s['province']).normalize():f}"
        if str(s["marginal_rate"]) in (provinces.AUTO, "0.5331"):    # (0.5331 was saved for every province before Dec 2026)
            s["marginal_rate"] = top
        for k in ("marginal_rate", "inclusion_rate"):     # saved as 53.31 before rates were checked: 53.31 %
            try:
                v = Decimal(str(s[k]))
                if 1 < v <= 100:
                    s[k] = f"{(v / 100).normalize():f}"
                elif not 0 <= v <= 1:
                    s[k] = top if k == "marginal_rate" else DEFAULT_SETTINGS[k]
            except ArithmeticError:
                s[k] = top if k == "marginal_rate" else DEFAULT_SETTINGS[k]
        return s

    def save_settings(self, new: dict) -> None:
        old = self.settings()
        merged = {**old, **{k: v for k, v in new.items() if k in DEFAULT_SETTINGS}}
        was_top = Decimal(old["marginal_rate"]) == provinces.top_rate(old["province"])
        if merged["province"] not in provinces.TOP_RATES:
            raise ValueError("Unknown province")
        if "province" in new:
            merged["province_set"] = True
        if was_top and "marginal_rate" not in new:              # the province's rate, not the person's: it follows
            merged["marginal_rate"] = f"{provinces.top_rate(merged['province']).normalize():f}"
        saved = {**merged, **({"marginal_rate": provinces.AUTO} if Decimal(merged["marginal_rate"])
                              == provinces.top_rate(merged["province"]) else {})}
        lines = ["# Personal defaults (private). Edited from the web app."]
        for k, v in saved.items():
            lines.append(f"{k} = {str(v).lower() if isinstance(v, bool) else json.dumps(str(v))}")
        p = self.root / "settings.toml"
        tmp = p.with_name(p.name + ".tmp")          # swap in whole: a crash mid-save can't leave it half-written
        tmp.write_text("\n".join(lines) + "\n")
        tmp.replace(p)
        changed = {k: [old.get(k), merged[k]] for k in merged if old.get(k) != merged[k]}
        if changed:
            self.log("settings.update", changed=changed)

    # ---------- journal ----------
    def txns(self) -> list[Txn]:
        """The journal's rows, each time as new copies that the caller may change. An upload or a page asks for them several
        times: the file is read again only when its content isn't what it was (also after an edit outside the app)."""
        try:
            data = self.journal_path.read_bytes()
        except FileNotFoundError:
            return []
        if not self._journal or self._journal[0] != data:
            txns = journal.read(self.journal_path)
            for t in txns:                # older imports named the account after the stored file ("Schwab 7fc1…-Individual")
                if t.account and _HASHED_ACCOUNT.match(t.account):
                    t.account = _HASHED_ACCOUNT.sub("Schwab ", t.account)
            self._journal = (data, txns)
        out = []
        for t in self._journal[1]:
            c = object.__new__(Txn)                     # like copy.copy, but much faster (the values are immutable)
            c.__dict__.update(t.__dict__)
            out.append(c)
        return out

    def _save(self, txns: list[Txn]) -> None:
        journal.write(self.journal_path, txns)

    def get(self, source: str) -> Txn | None:
        return next((t for t in self.txns() if t.source == source), None)

    def add(self, row: dict, reason: str = "manual entry") -> Txn:
        row = {**row, "source": row.get("source") or f"manual:{uuid.uuid4().hex[:12]}"}
        t = journal.row_to_txn(row)
        txns = self.txns()
        if any(x.source == t.source for x in txns):
            raise ValueError(f"A transaction with id {t.source} already exists.")
        self._save(txns + [t])
        self.log("txn.add", source=t.source, after=journal.txn_to_row(t), reason=reason)
        return t

    def update(self, source: str, row: dict, reason: str = "") -> Txn:
        return self.update_many([(source, row, reason)])[0]

    def update_many(self, changes: list[tuple[str, dict, str]]) -> list[Txn]:
        """Several edits (source, changed fields, reason) in one go: the journal is read and saved once, each edit
        is in the change log. Nothing is saved if one source is unknown (KeyError) or a value is wrong."""
        if not changes:
            return []
        txns = self.txns()
        at = {t.source: i for i, t in enumerate(txns)}
        done, entries = [], []
        for source, row, reason in changes:
            if source not in at:
                raise KeyError(source)
            old = txns[at[source]]
            new = journal.row_to_txn({**journal.txn_to_row(old), **row, "source": source})
            txns[at[source]] = new
            done.append(new)
            entries.append({"action": "txn.update", "source": source, "before": journal.txn_to_row(old),
                            "after": journal.txn_to_row(new), "reason": reason})
        self._save(txns)
        with (self.root / "audit.jsonl").open("a", encoding="utf-8") as f:
            for e in entries:
                f.write(json.dumps({"at": _now(), **_operation(), **e}, default=str) + "\n")
        return done

    def delete(self, source: str, reason: str = "") -> None:
        txns = self.txns()
        keep = [t for t in txns if t.source != source]
        if len(keep) == len(txns):
            raise KeyError(source)
        gone = next(t for t in txns if t.source == source)
        self._save(keep)
        tomb = self.deleted() + [{"source": source, "fingerprint": list(journal.fingerprint(gone)),
                                  "at": _now(), "reason": reason}]
        self._write_json("deleted.json", tomb)
        self.log("txn.delete", source=source, before=journal.txn_to_row(gone), reason=reason)

    # ---------- documents (evidence) ----------
    def documents(self) -> dict:
        return self._read_json("documents.json", {})

    def store_document(self, filename: str, data: bytes, note: str = "") -> str:
        h = hashlib.sha256(data).hexdigest()
        docs = self.documents()
        if h not in docs:
            stored = f"{h[:16]}-{_safe_name(filename)}"
            (self.root / "documents" / stored).write_bytes(data)
            docs[h] = {"name": _safe_name(filename), "stored": stored, "uploaded_at": _now(), "size": len(data),
                       "sha256": h, "note": note, "links": []}
            self._write_json("documents.json", docs)
            self.log("document.store", sha256=h, name=filename, size=len(data))
        return h

    def link(self, doc_hash: str, sources: list[str]) -> None:
        docs = self.documents()
        if doc_hash not in docs:
            raise KeyError(doc_hash)
        links = set(docs[doc_hash]["links"]) | set(sources)
        docs[doc_hash]["links"] = sorted(links)
        self._write_json("documents.json", docs)
        self.log("document.link", sha256=doc_hash, sources=sources)

    def documents_for(self, source: str) -> list[dict]:
        return [d for d in self.documents().values() if source in d["links"]]

    def documents_by_source(self) -> dict[str, list[dict]]:
        """{transaction source: [documents linked to it]}, built in one pass over the document index."""
        out: dict[str, list[dict]] = {}
        for d in self.documents().values():
            for s in d["links"]:
                out.setdefault(s, []).append(d)
        return out

    def stored_file(self, stored: str) -> Path:
        """The file for a document index entry. Only a plain file name inside documents/ is accepted, so an edited
        or tampered index (e.g. in a backup someone sent you) can't point at a file elsewhere on the computer."""
        name = str(stored or "")
        if not name or name != Path(name).name or name.startswith(".") or "\\" in name:
            raise KeyError(f"unsafe document name {name!r}")
        return self.root / "documents" / name

    def document_path(self, doc_hash: str) -> Path:
        return self.stored_file(self.documents()[doc_hash]["stored"])

    # ---------- imports & review queue ----------
    def imports(self) -> list[dict]:
        return self._read_json("imports.json", [])

    def _save_import(self, rec: dict) -> None:
        recs = [r for r in self.imports() if r["id"] != rec["id"]] + [rec]
        self._write_json("imports.json", sorted(recs, key=lambda r: r["created"]))

    def stage(self, filename: str, data: bytes, default_symbol: str = "") -> dict:
        """Store the original file, parse it, and put proposed rows in the review queue."""
        doc_hash = self.store_document(filename, data)
        path = self.document_path(doc_hash)
        ext = path.suffix.lower()
        fmt, txns, warnings, text = None, [], [], ""
        existing = self.txns()            # the journal as it is now, read once
        m = _Match()                      # how this file's rows meet the rows already there
        replaces: dict[str, str] = {}     # vest added -> Schwab's copy of it in the journal, removed on accept
        copy_dates: dict[str, str] = {}   # vest added -> the date on Schwab's copy (noted on the vest on accept)
        name = _safe_name(filename)
        unreadable = error = ""
        numbered = False
        try:
            if ext == ".csv":
                fmt = "adjustedcostbase.ca" if acbca.detect(path) else schwab.detect(path)
                if fmt:
                    txns, warnings = PARSERS[fmt](path)
                    if fmt == "schwab-eac":
                        have = {x.source for x in existing}
                        here = {dedupe.award_key(t) for t in txns}
                        copies = dedupe.copied_vests([t for t in txns if t.source not in have], existing, out=[
                            t for t in self.schwab_vests_out(existing) if dedupe.award_key(t) not in here])
                        for c, o in copies:
                            m.known[c.source] = dedupe.copy_why(o)
                            m.match[c.source] = [o.source]
                        self.note_copies([(o, c.date) for c, o in copies])
                        existing = self.txns()
                        if copies:
                            warnings.append(f"{len(copies)} vest(s) in this file are Schwab's copy of your earlier "
                                            "plan history (they happened at another broker and are already in your "
                                            "transactions from there): not added again.")
                        left = [t for t in self.from_schwabs_copy(existing, txns) if t.source not in have and t.source not in m.known]
                        m.known.update({t.source: self.LEFT_WHY + (
                            ", so it comes from your Fidelity files. If they don't have it, the Dashboard asks for it."
                            if dedupe.received(t) > 0 else ". All its shares were withheld for tax: you received none, so there's "
                            "nothing to add.") for t in left})
                        if left:
                            warnings.append(f"{len(left)} vest(s) in this file happened at Fidelity: they come from your Fidelity "
                                            "files, so Schwab's copy isn't added. The Dashboard shows the ones that are missing.")
                else:
                    warnings.append("Unrecognized CSV layout. Supported: Schwab brokerage, Schwab Equity Awards, "
                                    "AdjustedCostBase.ca. Use manual entry with the file open beside it.")
            elif ext == ".xlsx" and questrade.detect_xlsx(path):
                fmt = "questrade-activities"
                txns, warnings = questrade.parse_xlsx(path)
            elif ext == ".xlsx":
                fmt = etrade.detect_xlsx(path)
                if fmt:
                    txns, warnings = etrade.parse_xlsx(path)
                    txns = self._match(fmt, txns, existing, name, m)
                else:
                    fmt = "other"
                    warnings.append("Unrecognized spreadsheet. Supported: E*TRADE Benefit History and Gains & Losses "
                                    "(expanded downloads), Questrade account activities.")
            elif ext == ".pdf":
                fmt = "pdf-text"
                text = pdf_text.extract_text(path)
                if not text.strip():
                    warnings.append("This PDF has no text layer (it's a scan). OCR is not enabled: enter the rows "
                                    "manually; the PDF is kept as supporting evidence.")
                elif etrade.detect_release(text):
                    fmt = "etrade-release-confirmation"
                    txns, warnings = etrade.parse_release(text, name)
                    txns = self._match(fmt, txns, existing, name, m)
                elif etrade.detect_trade_confirmation(text):
                    fmt = "etrade-trade-confirmation"
                    txns, warnings = etrade.parse_trade_confirmation(text, name)
                    existing, numbered = self._tell_apart(txns, existing, doc_hash), True
                    txns = self._match(fmt, txns, existing, name, m)
                elif etrade.detect_merger_statement(text):
                    fmt = "etrade-merger-statement"
                    txns, warnings = etrade.parse_merger_statement(text, _safe_name(filename))
                elif td.detect(text):
                    fmt = "td-statement"
                    txns, warnings = td.parse_text(text, _safe_name(filename))
                elif fidelity.detect_espp_confirmation(text):
                    fmt = "fidelity-espp-confirmation"
                    txns, warnings = fidelity.parse_espp_confirmation(text, name)
                    txns = self._match(fmt, txns, existing, name, m)
                elif fidelity.detect_sale_confirmation(text):
                    fmt = "fidelity-trade-confirmation"
                    txns, warnings = fidelity.parse_sale_confirmation(text, name)
                    existing, numbered = self._tell_apart(txns, existing, doc_hash), True
                    txns = self._match(fmt, txns, existing, name, m)
                elif fidelity.detect_rsu_confirmation(text):
                    fmt = "fidelity-rsu-confirmation"
                    txns, warnings = fidelity.parse_rsu_confirmation(text, _safe_name(filename))
                    existing, numbered = self._tell_apart(txns, existing, doc_hash), True
                    self._replace_copies(txns, existing, replaces, copy_dates)
                    txns = self._match(fmt, txns, existing, name, m)
                elif fidelity.detect_year_end(text):
                    fmt = "fidelity-year-end"
                    txns, warnings, rsu = fidelity.parse_year_end(text, name)
                    vests = fidelity.parse_year_end_vests(text, name)
                    self._replace_copies(vests, existing, replaces, copy_dates)
                    txns = self._match(fmt, txns + vests, existing, name, m)
                    warnings += fidelity.rsu_check(rsu, existing)
                    if vests:
                        warnings.append(f"{len(vests)} RSU vest(s) read from the report, each with its market value "
                                        "and the shares withheld for tax.")
                elif fidelity.detect(text):
                    fmt = "fidelity-netbenefits"
                    txns, warnings = fidelity.parse_text(text, _safe_name(filename))
                    txns = self._match(fmt, txns, existing, name, m)
                else:
                    txns = pdf_text.propose(text, default_symbol)
                    if txns:
                        warnings.append(f"{len(txns)} row(s) proposed from the PDF text. Check every value against "
                                        "the document before accepting.")
                    else:
                        warnings.append("No transactions could be read from this PDF. Broker PDFs (e.g. a Schwab "
                                        "sell-to-cover confirmation or statement) have the same figures as the CSV "
                                        "exports: import the Equity Awards and brokerage CSV files instead. Press "
                                        "Discard: the PDF stays under Documents as supporting evidence.")
            elif ext in IMAGE_EXT:
                fmt = "image"
                warnings.append("Screenshot stored as evidence. OCR is not enabled: add the transactions manually "
                                "(the image is shown beside the form) and they will be linked to it.")
            else:
                warnings.append(f"Unsupported file type {ext}; the file is stored as evidence only.")
                fmt = "other"

        except Exception as e:                 # damaged file, or one that only looks like a known format
            unreadable, error = "damaged", report.where(e)
            txns, m, warnings = [], _Match(), []
            self.log("import.unreadable", filename=filename, format=fmt or ext, error=f"{type(e).__name__}: {e}")
        if fmt == "pdf-text" and not text.strip() and not unreadable:
            unreadable = "scan"
        later = bool(m.updates) and not self._settled(txns, existing, m, replaces, doc_hash)
        if later:                                  # something to review: nothing changes until it's accepted
            txns = m.before
            m = _Match(known=m.known, match={s: m.match[s] for s in m.known if s in m.match}, have=m.have, warnings=[
                "Some rows here complete transactions you already have, or are part of them. They're marked \"Counted once\": "
                "nothing changes until you add them."])
        warnings += m.warnings
        if m.updates:
            self.update_many(m.updates)
            existing = self.with_numbers(self.txns()) if numbered else self.txns()
        if m.proof:
            self.link(doc_hash, m.proof)
        # a confirmation is not a duplicate of the summary row just cut down to make room for it (same day, and
        # maybe the same shares: 30 of 60)
        apart = m.taken() | set(m.reduced)
        rows = self._mark_other_securities(self.classify(txns, [x for x in existing if x.source not in apart], doc_hash),
                                           txns, existing)
        took = self._take_over(rows, txns, replaces, copy_dates, doc_hash, name)
        if replaces:
            warnings.append(f"{len(replaces)} vest(s) here are also in your transactions from Schwab's copy of your plan "
                            "history. This file has priority: if you add them, Schwab's copy is removed.")
        if took:
            existing = self.txns()
        for r, t in zip(rows, txns):
            if t.source in m.explain and r["status"] == "already_imported":
                r["why"] = m.explain[t.source]
            if t.source in m.known and r["status"] in ("new", "possible_duplicate"):
                r.update(status="already_imported", why=m.known[t.source], include=False, match=m.match.get(t.source, []))
        for s in self._ask_value(rows, txns, doc_hash):
            m.known.pop(s, None)
        if fmt == "fidelity-rsu-confirmation" and (confirmed := self._confirm_vests(rows, txns, doc_hash, name, set(took))):
            took.update(confirmed)
            existing = self.txns()
        self._mark_acbca_copies(rows, txns, existing, warnings)
        self._mark_pending_copies(rows, txns, warnings, _safe_name(filename))
        to_review = [r for r in rows if r["status"] != "already_imported"]
        if took and not to_review:
            outcome = took_over_message(list(took.values()))
            if m.updates or m.proof:
                outcome["message"] += " " + completed_message(m.updates, m.proof, existing)["message"]
        elif (m.updates or m.proof) and not to_review:   # the file only completes rows already there: nothing to review
            outcome = {"kind": "completed", **completed_message(m.updates, m.proof, existing)}
        elif not rows and m.left:
            n = len(m.left)
            outcome = {"kind": "read", "title": "Nothing new in this file",
                       "message": ("Its transaction is" if n == 1 else f"Its {n} transactions are") + " already in your "
                                  "transactions, from other files. See Details in the list of imported files."}
        else:
            outcome = upload_outcome(fmt, ext, bool(rows or m.updates or m.proof), unreadable, warnings)
        if outcome["kind"] in ("unrecognised", "empty") or unreadable == "damaged":       # for "Report this problem"
            outcome["report"] = report.of_file(ext, fmt, FORMAT_LABELS, error)
        status = {"rows": "staged", "completed": "accepted"}.get(outcome["kind"], "stored")
        rec = {"id": uuid.uuid4().hex[:10], "filename": _safe_name(filename), "doc": doc_hash, "format": fmt,
               "created": _now(), "status": status,
               "warnings": warnings, "text": text[:200000], "rows": rows, "added": [], "skipped": 0,
               "years": quickstart.years_of(fmt or "", rows, text, _safe_name(filename)),
               "outcome": outcome, "replaces": replaces, "copy_dates": copy_dates, "reduced": m.reduced,
               "known": {**m.known, **{s: x["why"] for s, x in took.items()}},
               "known_match": {**{s: m.match.get(s, [s]) for s in m.known}, **{s: [x.get("match", s)] for s, x in took.items()}}, "took": sorted(took),
               "left_out": m.left, "left": len(m.left), "already": len(rows) + len(m.left) if status == "accepted" else 0, "seen": [] if later else sorted(x.source for x in existing)}
        self._write_json(f"staging/{rec['id']}.json", rec)
        summary = {k: v for k, v in rec.items() if k not in NOT_IN_SUMMARY}
        summary["proposed"] = len(rows)
        summary["note"] = _short_note(txns, warnings)
        self._save_import(summary)
        self.log("import.stage", id=rec["id"], filename=filename, format=fmt, proposed=len(rows))
        rec = self.reclassify(rec["id"]) if later and status == "staged" else rec
        return self._add_missing_vests(rec) if status == "staged" and fmt in self.PRIORITY else rec

    def _settled(self, txns: list[Txn], existing: list[Txn], m: _Match, replaces: dict[str, str], doc: str) -> bool:
        """Whether a file only completes or confirms transactions already there, with nothing left to decide."""
        by = {x.source: x for x in existing}
        apart = m.taken() | set(m.reduced)
        rows = self.classify(txns, [x for x in existing if x.source not in apart], doc)
        return all(r["status"] == "already_imported" or t.source in m.known and r["status"] in ("new", "possible_duplicate")
                   or self._takes_over(r, t, by, replaces) for r, t in zip(rows, txns))

    @staticmethod
    def _match(fmt: str, txns: list[Txn], existing: list[Txn], name: str, m: _Match) -> list[Txn]:
        """How the rows of a file meet the same events already in the journal from another kind of file. Returns the
        rows still to add; `m` collects the changes to the rows already there, what they're proof of, and why.

        Run at upload against the whole journal, then again for a file waiting for review against the rows added since
        (see _new_since): each pair of rows is compared once, whichever file was uploaded or accepted first."""
        def complete(prefix: str, account: str | None, what: str, source: str):
            """Trade confirmations: they complete a summary sale of the same shares, or take their part of a larger one."""
            nonlocal txns
            fresh = [t for t in txns if t.source not in m.have]     # (one already in had its shares taken out then)
            matched = etrade.match_confirmations(fresh, existing, prefix=prefix, account=account)
            for x, confs in matched:
                qty = sum((c.qty for c in confs), Decimal(0))
                fees = sum((c.fees for c in confs), Decimal(0))
                price = (sum((c.qty * c.price for c in confs), Decimal(0)) / qty).quantize(Decimal("0.000001"))
                if (x.fees, x.price) != (fees, price):
                    m.updates.append((x.source, {"price": str(price), "fees": str(fees),
                                                 "note": (x.note + " | " if x.note else "") + f"price and {what} "
                                                 + dedupe.FROM_CONFIRMATION}, f"price, {what} from trade confirmation {name}"))
                m.proof.append(x.source)
            done = {id(c) for _, confs in matched for c in confs}
            for x, confs in matched:
                for c in confs:
                    m.leave_out(c, [x], f"This confirmation completed the sale already in from {source} (price and {what}).")
            txns = [t for t in txns if id(t) not in done]
            if matched:
                m.warnings.append(f"{len(matched)} sale(s) already imported from {source} got their exact price and "
                                  f"{what} from this confirmation, which is linked to them as proof.")
            used = {x.source for x, _ in matched}
            sums = [x for x in existing if dedupe.is_summary_sale(x) and x.source not in used]
            fresh = [t for t in fresh if id(t) not in done]
            for t, s in dedupe.completed_by(sums, fresh):
                m.leave_out(t, [s], f"Part of the sale of {s.qty.normalize():f} shares that another confirmation already completed.")
                m.proof.append(s.source)
                done.add(id(t))
            txns = [t for t in txns if id(t) not in done]
            fresh = [t for t in fresh if id(t) not in done]
            for s, confs in dedupe.summary_overlaps(sums + fresh, again=True):   # part of a line that holds several orders
                ch = dedupe.remainder(s, confs)
                if ch is None:
                    continue
                q = sum((c.qty for c in confs), Decimal(0))
                m.updates.append((s.source, ch, f"{q.normalize():f} shares now from trade confirmation {name}"))
                m.proof.append(s.source)
                m.reduced.append(s.source)
                m.warnings.append(f"The {dedupe.summary_name(s)}'s sale of {s.qty.normalize():f} shares on {s.date} holds "
                                  "several orders: this confirmation is one of them, so the summary row now "
                                  f"keeps only the other {Decimal(ch['qty']).normalize():f} shares (nothing "
                                  "counted twice).")

        def make_room(prefix: str, source: str):
            """Summary sales: the shares that trade confirmations already hold are left out."""
            nonlocal txns
            confirmed = {id(t) for t in etrade.covered_by_confirmations(txns, existing, prefix)}
            if confirmed:
                for t in (t for t in txns if id(t) in confirmed):
                    m.leave_out(t, [x for x in existing if x.kind == Kind.SELL and x.source.startswith(prefix)
                                    and (x.symbol, x.date) == (t.symbol, t.date)], "Already in from its trade confirmations.")
                txns = [t for t in txns if id(t) not in confirmed]
                m.warnings.append(f"{len(confirmed)} sale(s) skipped: already imported from {source}trade confirmations "
                                  "(same day, stock and shares).")
            for t, confs in dedupe.summary_overlaps(txns + [x for x in existing if dedupe.is_confirmation(x)], again=True):
                ch = dedupe.remainder(t, confs)
                if ch is None:
                    m.leave_out(t, confs, "Already in from its trade confirmations.")
                    txns = [x for x in txns if x is not t]
                    continue
                m.warnings.append(f"Sale of {t.qty.normalize():f} shares on {t.date}: "
                                  f"{(t.qty - Decimal(ch['qty'])).normalize():f} of them are already in from trade "
                                  f"confirmations, so this row keeps the other {Decimal(ch['qty']).normalize():f}.")
                t.qty, t.price, t.note = Decimal(ch["qty"]), Decimal(ch["price"]), ch["note"]

        m.before = [replace(t) for t in txns]
        m.have |= {x.source for x in existing}
        if fmt == "etrade-benefit-history":
            for x, f in etrade.fill_release_values(txns, existing, exact=False):
                m.updates.append((x.source, {"qty": str(f.qty), "price": str(f.price), "note": x.note.replace(
                    f"{etrade.RELEASE_FMV_NOTE} (on the release confirmation)",
                    f"market value US${f.price.normalize():f}/sh {etrade.GAIN_FMV_NOTE} (taxable gain / shares "
                    "vested; a release confirmation gives the exact value)")}, f"value from the taxable gain in {name}"))
                m.explain[x.source] = (f"Price filled in: this release was already in your transactions without "
                                       f"a price. It now has US${f.price.normalize():f}/sh, worked out from the "
                                       "taxable gain in this file. Nothing else to add.")
            if m.explain:
                m.warnings.append(f"Price per share filled in for {len(m.explain)} release(s) that were already in "
                                  "your transactions without one.")
        elif fmt == "etrade-release-confirmation":
            filled = etrade.fill_release_values(txns, existing)
            for x, f in filled:
                note = (f"E*TRADE RSU release, grant {x.lot.split('@')[0]}: {f.qty.normalize():f} net shares; market "
                        f"value US${f.price.normalize():f}/sh from the release confirmation"
                        + (" | split-adjusted" + f.note.split("split-adjusted", 1)[1] if "split-adjusted" in f.note else ""))
                m.updates.append((x.source, {"qty": str(f.qty), "price": str(f.price), "note": note},
                                  f"value from release confirmation {name}"))
                m.explain[x.source] = (
                    (f"Price filled in: this release was already in your transactions without a price. It now has "
                     if not x.price else
                     f"Price confirmed: this release had US${x.price.normalize():f}/sh worked out from Benefit "
                     "History; it now has the exact ")
                    + f"US${f.price.normalize():f}/sh from this confirmation, which is linked to it as proof. "
                      "Nothing else to add.")
            have = {x.source for x in existing}
            for t in txns:
                if t.source in have:
                    m.proof.append(t.source)
                    m.explain.setdefault(t.source, "Already in your transactions, with this price per share. "
                                                   "This confirmation is linked to it as proof.")
            if filled:
                m.warnings.append(f"Price per share filled in for {len(filled)} release(s) that were already in "
                                  "your transactions without one. They are listed below as already imported: "
                                  "nothing else to add, press Accept or Discard.")
        elif fmt == "etrade-gains-losses":
            make_room(etrade.CONF_PREFIX, "")
        elif fmt == "etrade-trade-confirmation":
            complete(etrade.CONF_PREFIX, None, "commission and fees", "Gains & Losses")
        elif fmt == "fidelity-trade-confirmation":
            complete(fidelity.SALE_PREFIX, "Fidelity Stock Plan", "fees", "the Fidelity summary")
        elif fmt in ("fidelity-espp-confirmation", "fidelity-year-end", "fidelity-rsu-confirmation"):
            vests = [t for t in txns if t.kind == Kind.VEST]
            others = [t for t in txns if t.kind != Kind.VEST]
            if fmt != "fidelity-rsu-confirmation":
                bought = others
                ups, others, confirmed, notes = fidelity.match_year_end(others, existing, *(
                    [fidelity.ESPP_CONF] if fmt == "fidelity-espp-confirmation" else []))
                m.updates += ups
                m.proof += confirmed
                m.warnings += notes
                for t in (t for t in bought if not any(t is o for o in others)):
                    m.leave_out(t, [x for x in existing if x.kind == Kind.ESPP and (x.symbol, x.date) == (t.symbol, t.date)],
                                "This ESPP purchase is already in: the file completes it or confirms it.")
            have = {x.source for x in existing}
            pairs = Store._copies_to_replace(existing, vests)     # Schwab's copies: replaced when these are accepted
            copies, replacing = {c.source for c, _ in pairs}, {o.source for _, o in pairs}
            for t, x in fidelity.already_vested([t for t in vests if t.source not in have | replacing],
                                             [x for x in existing if x.source not in copies]):
                m.known[t.source] = ("This vest is already in your transactions (from another file or added by hand: "
                                     "same date within a few days, same shares), so it isn't added again.")
                m.match[t.source] = [x.source]
            txns = others + vests
        elif fmt == "fidelity-netbenefits":
            make_room(fidelity.SALE_PREFIX, "Fidelity ")
            done = {id(t) for t in fidelity.covered_by_year_end(txns, existing)}
            if done:
                for t in (t for t in txns if id(t) in done):
                    m.leave_out(t, [x for x in existing if x.kind == Kind.ESPP and (x.symbol, x.date) == (t.symbol, t.date)],
                                "This ESPP purchase is already complete from another Fidelity file.")
                txns = [t for t in txns if id(t) not in done]
                m.warnings.append(f"{len(done)} ESPP purchase(s) in these sales are already complete from your "
                                  "Fidelity year-end report or purchase confirmation (all shares bought, with their "
                                  "market value), so they "
                                  "aren't rebuilt from the sales again.")
        return txns

    @staticmethod
    def _new_since(rec: dict, journal_rows: list[Txn]) -> list[Txn]:
        """Transactions added since this file was uploaded: the only ones it hasn't been matched with."""
        seen = rec.get("seen")
        return [] if seen is None else [x for x in journal_rows if x.source not in set(seen)]

    def _mark_acbca_copies(self, rows: list[dict], txns: list[Txn], existing: list[Txn], warnings: list[str] | None = None
                           ) -> None:
        """An AdjustedCostBase.ca export next to the broker files it was typed from: rows that say the same thing are
        unticked, even when several vests were added together there."""
        known = {t.source for t in txns}
        at = {t.source: r for r, t in zip(rows, txns)}
        n = twice = 0
        for a, broker in dedupe.acbca_copies(txns + [x for x in existing if x.source not in known]):
            theirs = a.source in at
            for t in ([a] if theirs else [b for b in broker if b.source in at]):
                r = at[t.source]
                if r["status"] != "new":
                    continue
                if not theirs and any(b.sell_to_cover_qty for b in broker):
                    # The shares sold for tax are a sale in the broker's file: leaving the vest out would remove them
                    # from nowhere. The vest stays ticked; the dashboard offers to remove the other copy.
                    r["also_pending"] = "AdjustedCostBase.ca"
                    r["why"] = (f"Also in your transactions from AdjustedCostBase.ca ({a.qty.normalize():f} shares on "
                                f"{a.date}). Add this row, which has the shares sold for tax, then remove the "
                                "AdjustedCostBase.ca copy from the dashboard.")
                    twice += 1
                    continue
                other = (f"{' + '.join(b.qty.normalize().to_eng_string() for b in broker)} from {dedupe.broker_of(broker[0])} "
                         f"on {broker[0].date}" if theirs else
                         f"{a.qty.normalize():f} from AdjustedCostBase.ca on {a.date}")
                r.update(status="possible_duplicate", include=False,
                         why=f"Already counted: {other} is the same {'sale' if t.kind == Kind.SELL else 'purchase or vest'}. "
                             "Tick only if it's a different transaction.",
                         match=[b.source for b in broker] if theirs else [a.source], counted=True)
                n += 1
        if twice and warnings is not None:
            warnings.append(f"{twice} vest(s) here are also in your transactions from AdjustedCostBase.ca. After adding "
                            "them, open the dashboard and remove the AdjustedCostBase.ca copies (one click): until then "
                            "those shares count twice.")
        if n and warnings is not None:
            warnings.append(f"{n} row(s) here repeat transactions already in from "
                            + ("your broker files" if any(t.source.startswith(dedupe.ACBCA_PREFIX) for t in txns)
                               else "AdjustedCostBase.ca") + ", so they're unticked. Keep one source per account: "
                            "broker files are the better one. The AdjustedCostBase.ca export stays stored, so you can "
                            "still compare it on the security's page.")

    def deleted(self) -> list[dict]:
        return self._read_json("deleted.json", [])

    COPY_REASON = "Schwab's copy of a vest that happened at"     # how the change log starts when the app removes one

    LEFT_REASON = COPY_REASON + " Fidelity, left out:"            # nothing from Fidelity had that vest at the time
    LEFT_WHY = "Happened at Fidelity: Schwab only copied it"

    def _schwab_vests_seen(self) -> list[tuple[Txn, str, str]]:
        """(Schwab vest, why the app left it out, document) for those that a file or the change log shows were left out or
        deleted, oldest first. Why: "copy" of a vest already in, "left" to Fidelity's files, or "" (the person's choice).
        Remembered until the imports or the deletions change."""
        stamp = self._stamp("imports.json", "deleted.json")
        cached = getattr(self, "_vests_seen", None)
        if cached and cached[0] == stamp:
            return cached[1]
        out = []
        for imp in self.imports():
            if imp.get("format") != "schwab-eac" or imp["status"] != "accepted":
                continue
            try:
                rec = self.staged(imp["id"])
            except (KeyError, ValueError):
                continue
            for r in rec["rows"]:
                if r["row"].get("kind") != "VEST" or r["status"] == "before_opening" or r["row"].get("source") in rec["added"]:
                    continue
                copy = (r.get("why") or "").startswith("History copied by Schwab") or r.get("result") == "already" and any(
                    not dedupe.is_copy_source(x) for x in r.get("match", []))
                left = (r.get("why") or "").startswith(self.LEFT_WHY)
                out.append((journal.row_to_txn(r["row"]), "left" if left else "copy" if copy else "", rec["doc"]))
        if any(str(d["source"]).startswith(dedupe.COPY_PREFIX) for d in self.deleted()):
            for e in reversed(self.audit()):
                if e.get("action") == "txn.delete" and str(e.get("source")).startswith(dedupe.COPY_PREFIX) \
                        and e["before"].get("kind") == "VEST":
                    why = e.get("reason") or ""
                    out.append((journal.row_to_txn(e["before"]), "left" if why.startswith(self.LEFT_REASON)
                                else "copy" if why.startswith(self.COPY_REASON) else "", ""))
        self._vests_seen = (stamp, out)
        return out

    def _schwab_out(self, txns: list[Txn]) -> list[tuple[Txn, str, str]]:
        here = {k for t in txns if dedupe.is_copy_source(t.source) for k in (t.source, dedupe.award_key(t))}
        last = {}                       # (the change log's version of a row is the latest one)
        for t, by_app, doc in self._schwab_vests_seen():
            k = dedupe.award_key(t)
            if t.source not in here and k not in here:
                before = last.pop(k, None)
                last[k] = (t, by_app, doc or (before[2] if before else ""))
        return list(last.values())

    def schwab_vests_out(self, txns: list[Txn]) -> list[Txn]:
        """Schwab's vests, from its files or deleted since, that aren't in these transactions."""
        return [t for t, _, _ in self._schwab_out(txns)]

    def vests_to_restore(self, txns: list[Txn]) -> list[tuple[Txn, int, int]]:
        """Vests that an earlier version of the app took for copies by mistake (dedupe.removed_by_mistake), except those
        an opening balance covers or that the person said aren't missing."""
        out = [(t, why == "copy") for t, why, _ in self._schwab_out(txns)]
        if not any(by_app for _, by_app in out):
            return []
        said = set(self._read_json("meta.json", {}).get("vests_not_missing", []))
        until = self._opened(txns)
        return [(t, a, b) for t, a, b in dedupe.removed_by_mistake(txns, out)
                if t.source not in said and not (t.symbol in until and t.date <= until[t.symbol])]

    def _opened(self, txns: list[Txn]) -> dict[str, date]:
        """{symbol: the day up to which an opening balance (or its lock) already covers everything}"""
        until = {}
        for sym, d in [(t.symbol, t.date) for t in txns if t.kind == Kind.OPENING] + [
                (sym, date.fromisoformat(d)) for sym, d in self.locks().items() if d]:
            until[sym] = max(d, until.get(sym, d))
        return until

    def restore_vests(self, keep_out: bool = False) -> int:
        """Dashboard: put back the vests removed by mistake (or, with keep_out, stop saying they're missing)."""
        txns = self.txns()
        found = [t for t, _, _ in self.vests_to_restore(txns)]
        if keep_out:
            meta = self._read_json("meta.json", {})
            meta["vests_not_missing"] = sorted(set(meta.get("vests_not_missing", [])) | {t.source for t in found})
            self._write_json("meta.json", meta)
            self.log("vests.not_missing", sources=[t.source for t in found])
            return len(found)
        self._put_back(found, "restored: the app had taken it for a copy by mistake")
        return len(found)

    def _put_back(self, vests: list[Txn], reason: str) -> None:
        """Count these Schwab vests again, and don't ask to leave them to Fidelity's files."""
        docs = {t.source: doc for t, _, doc in self._schwab_out(self.txns())}
        for t in vests:
            self.add(journal.txn_to_row(t), reason)
            if docs.get(t.source) in self.documents():
                self.link(docs[t.source], [t.source])
        gone = {t.source for t in vests}
        self._write_json("deleted.json", [d for d in self.deleted() if d["source"] not in gone])
        self._remember("vests_from_schwab", vests)

    def _remember(self, what: str, vests: list[Txn]) -> None:
        meta = self._read_json("meta.json", {})
        meta[what] = sorted(set(meta.get(what, [])) | {dedupe.award_key(t) for t in vests})
        self._write_json("meta.json", meta)

    # ---------- Fidelity's vests come from Fidelity's files ----------
    def from_schwabs_copy(self, txns: list[Txn], vests: list[Txn] | None = None) -> list[Txn]:
        """Schwab's vests (those in `txns`, or `vests`) that Fidelity's files should have instead, except those that the
        person chose to take from Schwab."""
        found = deposits.happened_at_fidelity(txns if vests is None else vests, txns)
        chosen = set(self._read_json("meta.json", {}).get("vests_from_schwab", [])) if found else ()
        return [t for t in found if dedupe.award_key(t) not in chosen]

    def fidelity_vests(self, txns: list[Txn]) -> dict[str, list]:
        """What there is to settle between Fidelity's files and Schwab's copy of them:
        "counted": Schwab's vests still in the transactions; "empty": those among them with 0 shares received, as (vest, whether
        Fidelity's files have one too); "missing": left out, and nothing from Fidelity has them;
        "differ": [(left out, the vests Fidelity has around that day with other shares)]: maybe the same vest."""
        out = self._schwab_out(txns)
        gone = [t for t, _, _ in out]
        pairs = dedupe.copied_vests(gone + txns, txns)
        paired, taken = {id(c) for c, _ in pairs}, {id(o) for _, o in pairs}
        here = [t for t in self.from_schwabs_copy(txns) if id(t) not in paired]
        none = [x for x in txns if x.kind == Kind.VEST and x.source.startswith("fidelity:") and dedupe.received(x) == 0]
        res = {"counted": [t for t in here if dedupe.received(t) > 0], "missing": [], "differ": [],
               "empty": [(t, any(x.symbol == t.symbol and abs((x.date - t.date).days) <= dedupe.DAYS for x in none))
                         for t in here if dedupe.received(t) == 0]}
        left = [t for t, why, _ in out if why == "left" and id(t) not in paired and dedupe.received(t) > 0]
        if not left:
            return res
        said, until = set(self._read_json("meta.json", {}).get("vests_not_missing", [])), self._opened(txns)
        for t in sorted(left, key=lambda t: (t.date, t.source)):
            near = [x for x in txns if x.symbol == t.symbol and abs((x.date - t.date).days) <= dedupe.DAYS]
            if dedupe.award_key(t) in said or t.symbol in until and t.date <= until[t.symbol] or any(
                    x.kind == Kind.BUY and x.qty == dedupe.received(t) for x in near):       # (AdjustedCostBase.ca: vest = buy)
                continue
            other = [x for x in near if x.kind == Kind.VEST and not dedupe.is_copy_source(x.source) and id(x) not in taken
                     and dedupe.received(x) > 0]
            if other:
                res["differ"].append((t, other))
            else:
                res["missing"].append(t)
        return res

    def settle_fidelity_vests(self, what: str, schwab: bool) -> int:
        """Dashboard: the person's answer about the vests of fidelity_vests()[what]: count Schwab's, or don't."""
        found = [x[0] if what in ("differ", "empty") else x for x in self.fidelity_vests(self.txns())[what]]
        if what in ("counted", "empty") and not schwab:
            self._leave_to_fidelity(found)
        elif what in ("counted", "empty"):
            self._remember("vests_from_schwab", found)
        elif schwab:
            self._put_back(found, "taken from Schwab's copy: your choice")
        else:
            self._remember("vests_not_missing", found)
        self.log("vests.fidelity", what=what, schwab=schwab, sources=[t.source for t in found])
        return len(found)

    def _leave_to_fidelity(self, vests: list[Txn]) -> None:
        for t in vests:
            self.delete(t.source, self.LEFT_REASON + (" it comes from your Fidelity files" if dedupe.received(t) > 0 else
                                                      " 0 shares received, all withheld for tax"))

    def _add_missing_vests(self, rec: dict) -> dict:
        """A Fidelity file with only vests that were missing (left out of Schwab's file, same shares): that's the file the
        Dashboard asked for, so they're added right away."""
        todo = [r for r in rec["rows"] if r["status"] != "already_imported"]
        vests = [journal.row_to_txn(r["row"]) for r in todo]
        if not todo or any(r["status"] != "new" for r in todo) or len(
                dedupe.copied_vests(self.fidelity_vests(self.txns())["missing"], vests)) < len(todo):
            return rec
        rec = self.accept(rec["id"], [r["row"] for r in todo])
        n = len(rec["added"])
        lines = [f"RSU vest of {t.qty.normalize():f} {t.symbol} on {t.date:%b} {t.date.day}, {t.date.year}: added."
                 for t in vests if t.source in rec["added"]]
        rec["outcome"] = {"kind": "completed", "title": f"{n} missing vest{'s' if n != 1 else ''} added",
                          "message": "Your Dashboard asked for " + ("them." if n != 1 else "it."), "lines": lines}
        self._write_json(f"staging/{rec['id']}.json", rec)
        self._save_import({k: v for k, v in rec.items() if k not in NOT_IN_SUMMARY} | {"proposed": len(rec["rows"])})
        return rec

    # ---------- files waiting since before their vests had priority ----------
    PRIORITY = ("fidelity-rsu-confirmation", "fidelity-year-end")      # have priority over Schwab's copy (_take_over)

    def may_settle(self) -> bool:
        return any(r.get("format") in self.PRIORITY for r in self.pending_imports())

    def settle_waiting(self) -> dict:
        """Files that wait for a review only because of Schwab's copies or the year-end report: their vests take the place
        of these, as at upload, and a file with nothing else to review is done. What was done is kept until the person has seen it."""
        files, lines = [], []
        for imp in self.pending_imports():
            if imp.get("format") not in self.PRIORITY:
                continue
            rec = self.reclassify(imp["id"])
            txns = [journal.row_to_txn(r["row"]) for r in rec["rows"]]
            replaces, dates = {}, {}
            self._replace_copies([t for t in txns if t.kind == Kind.VEST], self.with_numbers(self.txns()), replaces, dates)
            took = self._take_over(rec["rows"], txns, replaces, dates, rec["doc"], rec["filename"]) if replaces else {}
            if imp["format"] == "fidelity-rsu-confirmation":
                took.update(self._confirm_vests(rec["rows"], txns, rec["doc"], rec["filename"],
                                                {*took, *rec.get("took", [])}))
            if not took:
                continue
            lines += [x["line"] for x in took.values()]
            rec.update(replaces=replaces, copy_dates=dates, took=sorted({*rec.get("took", []), *took}))
            rec["known"] = {**rec.get("known", {}), **{s: x["why"] for s, x in took.items()}}
            rec["known_match"] = {**rec.get("known_match", {}), **{s: [x.get("match", s)] for s, x in took.items()}}
            rec["warnings"] = [w for w in rec["warnings"] if "Schwab's copy" not in w]
            if all(r["status"] == "already_imported" for r in rec["rows"]):
                files.append(rec["filename"])
                rec.update(status="accepted", accepted_at=_now(), already=len(rec["rows"]) + len(rec.get("left_out", [])),
                           outcome=took_over_message(list(took.values())))
            self._write_json(f"staging/{rec['id']}.json", rec)
            self._save_import({k: v for k, v in rec.items() if k not in NOT_IN_SUMMARY} | {
                "proposed": len(rec["rows"]), "note": imp.get("note", "")})
        if lines:
            meta = self._read_json("meta.json", {})
            old = meta.get("settled") or {"files": [], "lines": []}
            meta["settled"] = {"files": old["files"] + files, "lines": old["lines"] + lines}
            self._write_json("meta.json", meta)
        return {"files": files, "lines": lines}

    def settled(self, seen: bool = False) -> dict | None:
        """What settle_waiting did, until the person has seen it."""
        meta = self._read_json("meta.json", {})
        if seen and meta.pop("settled", None):
            self._write_json("meta.json", meta)
        return meta.get("settled")

    # ---------- trades missed because another one had the same values ----------
    def missed_trades(self, txns: list[Txn]) -> list[tuple[Txn, str]]:
        """(transaction, document) for confirmations already imported that hold a transaction no row counts: an earlier
        version took it for another one with the same values. Only when their transaction numbers differ, and the day's
        total is too low (a summary may count it in another row)."""
        groups: dict[tuple, dict[str, tuple[Txn, str]]] = {}
        for t, doc in self._confirmations_read():
            if n := dedupe.number_of(t):
                groups.setdefault((*journal.fingerprint(t), t.lot, t.account), {}).setdefault(n, (t, doc))
        groups = {k: g for k, g in groups.items() if len(g) > 1}
        equal = self._equal_vests_reported()
        if not groups and not equal:
            return []
        said = set(self._read_json("meta.json", {}).get("trades_not_missing", []))
        gone = {tuple(d["fingerprint"]) for d in self.deleted() if not (d.get("reason") or "").startswith(self.COPY_REASON)}
        numbered = self.with_numbers(txns)
        out = self._missed_in_reports(txns, equal, said, gone)
        for key, g in groups.items():
            t0 = next(iter(g.values()))[0]
            if key[:8] in gone:
                continue                                       # deleted by the person: their decision
            if t0.kind == Kind.VEST:                            # counted from this broker or from Schwab's copy
                near = lambda x: (x.kind == Kind.VEST and x.symbol == t0.symbol and dedupe.received(x) == t0.qty
                                  and abs((x.date - t0.date).days) <= dedupe.DAYS)
                conf = {(t.lot, dedupe.number_of(t)) for t, _ in self._confirmations_read() if near(t) and dedupe.number_of(t)}
                missing = len(conf) - sum(map(near, txns))
            else:
                day = lambda x: x.kind == t0.kind and (x.symbol, x.date, x.account) == (t0.symbol, t0.date, t0.account)
                conf = {(journal.fingerprint(t), dedupe.number_of(t)): t.qty for t, _ in self._confirmations_read()
                        if day(t) and dedupe.number_of(t)}
                missing = int((sum(conf.values()) - sum((x.qty for x in txns if day(x)), Decimal(0))) / t0.qty)
            have = {dedupe.number_of(x) for x in numbered if dedupe.same_kind_of_file(x, t0)}
            left = [(n, t, doc) for n, (t, doc) in g.items() if n not in have]
            out += [(replace(t, source=f"{t.source}:{n}"), doc) for n, t, doc in left[:max(0, min(missing, len(g) - 1))]
                    if f"{t.source}:{n}" not in said]
        return out

    def _equal_vests_reported(self) -> list[tuple[list[Txn], str]]:
        """(vests of the same day and shares, document) in the year-end reports imported, without the rows the person left
        out. Remembered until the imports change."""
        stamp = self._stamp("imports.json")
        cached = getattr(self, "_equal_vests", None)
        if not cached or cached[0] != stamp:
            out = []
            for imp in self.imports():
                if imp.get("format") != "fidelity-year-end" or imp["status"] != "accepted":
                    continue
                days: dict[tuple, list[Txn]] = {}
                try:
                    rows = self.staged(imp["id"])["rows"]
                except (KeyError, ValueError):          # a lost or damaged record: nothing to learn from it
                    continue
                for r in rows:
                    if r["row"].get("kind") == "VEST" and r.get("result") in ("added", "already") and r["status"] != "before_opening":
                        t = journal.row_to_txn(r["row"])
                        days.setdefault((t.symbol, t.date, dedupe.received(t)), []).append(t)
                out += [(ts, imp["doc"]) for ts in days.values() if len(ts) > 1]
            cached = self._equal_vests = (stamp, out)
        return cached[1]

    def _missed_in_reports(self, txns: list[Txn], equal: list[tuple[list[Txn], str]], said: set, gone: set) -> list[tuple[Txn, str]]:
        """Vests of a year-end report that an earlier version took for another award of the same size."""
        out, until = {}, self._opened(txns) if equal else {}
        for ts, doc in equal:
            t0 = ts[0]
            there = [x for x in txns if x.kind == Kind.VEST and x.symbol == t0.symbol and dedupe.received(x) == dedupe.received(t0)
                     and abs((x.date - t0.date).days) <= dedupe.DAYS]
            if t0.symbol in until and t0.date <= until[t0.symbol] or journal.fingerprint(t0) in gone:
                continue
            left = [t for t in ts if not any(dedupe.same_grant(t, x) for x in there)]
            for t in left[:max(0, len(ts) - len(there))]:
                if t.source not in said:
                    out[t.source] = (replace(t), doc)
        return list(out.values())

    def add_missed_trades(self, keep_out: bool = False) -> int:
        """Dashboard: add the transactions of missed_trades (or, with keep_out, stop saying they're missing)."""
        found = self.missed_trades(self.txns())
        if keep_out:
            meta = self._read_json("meta.json", {})
            meta["trades_not_missing"] = sorted(set(meta.get("trades_not_missing", [])) | {t.source for t, _ in found})
            self._write_json("meta.json", meta)
            self.log("trades.not_missing", sources=[t.source for t, _ in found])
            return len(found)
        for t, doc in found:
            self.add(journal.txn_to_row(t), "in an imported file, but an earlier version took it for another one")
            if doc in self.documents():
                self.link(doc, [t.source])
        return len(found)

    def note_copies(self, pairs: list[tuple[Txn, date]]) -> None:
        """(vest kept, date on Schwab's copy of it): say on the kept vest when Schwab lists it on another day."""
        changes = [(o.source, {"note": n}, "Schwab's copy of this vest has another date")
                   for o, d in pairs if (n := dedupe.with_copy_note(o.note, o.date, d)) is not None]
        if changes:
            self.update_many(changes)

    @staticmethod
    def _pending_why(name: str, copy: bool) -> str:
        return f"Also in {name}, waiting for review. " + (
            "This row is Schwab's copy of that vest: whichever file you accept second, the copy is left out."
            if copy else "That row is Schwab's copy of this vest: whichever file you accept second, the copy is left out.")

    def _waiting_vests(self) -> list[tuple[str, str, list[Txn]]]:
        """(import, file name, its vests) for each file waiting for review. Each record is read again only when its content
        changed: with many files uploaded at once, every file meets all the earlier ones."""
        now = {}
        for rec in self.pending_imports():
            try:
                data = (self.root / "staging" / f"{rec['id']}.json").read_bytes()
                known = self._waiting.get(rec["id"])
                if not known or known[0] != data:
                    other = json.loads(data)
                    known = (data, other["filename"],
                             [journal.row_to_txn(r["row"]) for r in other.get("rows", []) if r["row"].get("kind") == "VEST"])
                now[rec["id"]] = known
            except Exception:
                continue
        self._waiting = now
        return [(i, name, vests) for i, (_, name, vests) in now.items()]

    def _mark_pending_copies(self, rows: list[dict], txns: list[Txn], warnings: list[str], filename: str) -> None:
        """Vests that another upload waiting for review also has (Schwab's copy on one side, the vest where it
        happened on the other): flagged, since accept leaves the copy out whichever file is accepted second."""
        hits = {}
        mine = [t for t, r in zip(txns, rows) if t.kind == Kind.VEST and r["status"] != "already_imported"]
        ours = {t.source for t in mine}
        for import_id, name, theirs in self._waiting_vests() if mine else []:
            back = {}                             # the same flag on the other upload's row
            for c, o in dedupe.copied_vests(mine, theirs) + dedupe.copied_vests(theirs, mine):
                hits[c.source if c.source in ours else o.source] = (name, c.source in ours)
                back[o.source if c.source in ours else c.source] = c.source not in ours
            if not back:
                continue
            other = self.staged(import_id)
            for r in other.get("rows", []):
                if r["row"].get("source") in back and not r.get("also_pending"):
                    r["why"] = ((r.get("why") + " ") if r.get("why") else "") + self._pending_why(
                        filename, back[r["row"]["source"]])
                    r["also_pending"] = filename
            self._write_json(f"staging/{import_id}.json", other)
        for r, t in zip(rows, txns):
            if t.source in hits:
                name, copy = hits[t.source]
                r["why"] = ((r.get("why") + " ") if r.get("why") else "") + self._pending_why(name, copy)
                r["also_pending"] = name
        if hits:
            names = sorted({n for n, _ in hits.values()})
            warnings.append(f"{len(hits)} vest(s) here are also in {', '.join(names)} (waiting for review): one is "
                            "Schwab's copy of the other. Accept both files in any order: the copy is left out.")

    @staticmethod
    def _copies_to_replace(existing: list[Txn], vests: list[Txn]) -> list[tuple[Txn, Txn]]:
        """(Schwab's copy in the journal, vest of the file). A vest that the journal already has from the broker's other
        files doesn't replace a copy again: that one is another award of the same size."""
        have = {x.source for x in existing}
        fresh = [t for t in vests if t.source not in have]
        there = {t.source for t, _ in fidelity.already_vested(
            fresh, [x for x in existing if not dedupe.is_copy_source(x.source)])}
        return dedupe.copied_vests(existing, [t for t in fresh if t.source not in there])

    @staticmethod
    def _replace_copies(vests: list[Txn], existing: list[Txn], replaces: dict[str, str],
                        copy_dates: dict[str, str]) -> None:
        """Vests from the broker where they happened that Schwab's copy of the plan history already put in the
        journal: the broker's own file has priority (see _take_over)."""
        for c, o in Store._copies_to_replace(existing, vests):
            replaces[o.source] = c.source
            copy_dates[o.source] = c.date.isoformat()

    @staticmethod
    def _takes_over(r: dict, t: Txn, by: dict[str, Txn], replaces: dict[str, str]) -> bool:
        of_schwab = len(r["match"]) == 1 and dedupe.is_copy_source(r["match"][0])
        return replaces.get(t.source, "") in by and t.source not in by and (
            r["status"] == "new" or r["status"] in ("possible_duplicate", "already_imported") and of_schwab)

    def _take_over(self, rows: list[dict], txns: list[Txn], replaces: dict[str, str], copy_dates: dict[str, str],
                   doc: str, filename: str) -> dict[str, dict]:
        """The vest from the broker where it happened takes the place of Schwab's copy right away: it's the same vest, so
        there's nothing to decide. A row with any doubt (deleted earlier, covered by an opening balance, looks like
        another row) stays in the review. Returns {vest: {"line", "why"}} and takes these out of `replaces`."""
        journal_rows = self.txns()
        by = {x.source: x for x in journal_rows}
        out, noted = {}, []
        for r, t in zip(rows, txns):
            if not self._takes_over(r, t, by, replaces):
                continue
            old = by[replaces[t.source]]
            day = lambda d: f"{d:%b} {d.day}, {d.year}"
            changed = [f"{what} corrected to {a} (Schwab's copy said {b})" for what, a, b in (
                ("date", day(t.date), day(old.date)),
                ("market value", f"US${t.price.normalize():,f}", f"US${old.price.normalize():,f}")) if a != b]
            now = " and ".join(changed) if changed else "same date and market value"
            now = now[0].upper() + now[1:] + "."
            head = f"RSU vest of {t.qty.normalize():f} {t.symbol} on {day(t.date)}"
            out[t.source] = {"line": f"{head}: already in from Schwab's copy. {now}", "changed": bool(changed), "over": "Schwab's copy",
                             "why": f"Already there from Schwab's copy of your plan history. {now} Nothing to do."}
            journal_rows.append(t)
            noted.append((t, date.fromisoformat(copy_dates.pop(t.source))))
            r.update(status="already_imported", include=False, why=out[t.source]["why"], match=[t.source])
        if not out:
            return out
        self._save(journal_rows)
        self.link(doc, list(out))
        for s in out:
            self.delete(replaces.pop(s), f"{self.COPY_REASON} another broker: replaced by {filename}")
        self.note_copies(noted)
        self.log("import.take_over", filename=filename, added=list(out))
        return out

    # ---------- a vest in both its confirmation and the year-end report: the confirmation has priority ----------
    def _swap(self, journal_rows: list[Txn], old: Txn, new: Txn, filename: str) -> list[Txn]:
        """`new` in the place of `old`, the same vest from another file, with everything that was linked to it. It isn't a
        deletion: importing the other file again finds the vest there."""
        if (d := dedupe.copy_date(old.note)) and (n := dedupe.with_copy_note(new.note, new.date, d)):
            new.note = n
        new.fx = new.fx if new.fx is not None else old.fx
        docs = [d["sha256"] for d in self.documents_for(old.source)]
        self.log("txn.replace", source=old.source, by=new.source, before=journal.txn_to_row(old), after=journal.txn_to_row(new),
                 reason=f"same vest, from {filename}")
        for d in docs:
            self.link(d, [new.source])
        return [new if x.source == old.source else x for x in journal_rows if x.source != new.source]

    def merge_confirmed(self) -> int:
        """Dashboard: vests counted from both their confirmation and the year-end report keep the confirmation's row."""
        journal_rows = self.txns()
        pairs = fidelity.confirmed_twice(journal_rows)
        for c, y in pairs:
            journal_rows = self._swap(journal_rows, y, c, "its confirmation")
        if pairs:
            self._save(journal_rows)
        return len(pairs)

    @staticmethod
    def choices(r: dict, by: dict[str, Txn]) -> list[str]:
        """What can be done with a row that is already there: keep the transaction there, replace it with this row, or add
        this row too. Replace is offered when it changes something and loses nothing: one transaction, with another value
        that this file does have. A copy from Schwab never comes before the broker where the vest happened."""
        t = journal.row_to_txn(r["row"])
        there = [by[s] for s in r.get("match") or [] if s in by]
        if t.source in by or r.get("fixed"):
            return []
        if t.kind == Kind.VEST and dedupe.is_copy_source(t.source) and any(not dedupe.is_copy_source(x.source) for x in there):
            return []
        x = there[0] if len(there) == 1 else None
        fields = ("qty", "price", "fees", "amount")
        swap = (r["status"] == "already_imported" and x is not None and t.symbol == x.symbol and t.currency == x.currency
                and any(getattr(t, k) != getattr(x, k) for k in ("date", "kind", *fields))
                and all(getattr(t, k) or not getattr(x, k) for k in fields))
        return ["keep", "replace", "add"] if swap else ["keep", "add"]

    def _ask_value(self, rows: list[dict], txns: list[Txn], doc: str) -> list[str]:
        """The confirmation and the year-end report give another market value for the same vest: that changes the ACB, so
        the person chooses. Not asked again for a file already linked to the vest. Returns the vests asked about."""
        at = {t.source: r for r, t in zip(rows, txns)}
        links = self.documents_by_source()
        asked = []
        for t, x in fidelity.in_both_files(txns, self.txns()):
            r = at[t.source]
            if fidelity.same_value(t, x) or self._from(doc, x, links) or r["status"] not in (
                    "new", "possible_duplicate", "already_imported"):
                continue
            conf = "This file" if t.source.startswith(fidelity.RSU_PREFIX) else "The one already there"
            r.update(status="possible_duplicate", include=False, match=[x.source], ask="value",
                     why="It's the same vest, but its confirmation and the year-end report give different market values per share. "
                         f"That changes your ACB. {conf} is the confirmation, usually the better source: check the PDF, then "
                         "choose the value to keep. The vest is counted once either way.")
            asked.append(t.source)
        return asked

    def _confirm_vests(self, rows: list[dict], txns: list[Txn], doc: str, filename: str,
                       settled: set[str] = frozenset()) -> dict[str, dict]:
        """A confirmation whose vests are already in: nothing to decide. It takes the place of the year-end report's row
        (its own date and transaction number) and is linked as proof. `settled`: vests already dealt with. Returns {vest: {"line", "why", ...}}."""
        journal_rows = self.txns()
        by = {x.source: x for x in journal_rows}
        pairs = {t.source: x for t, x in fidelity.in_both_files(txns, journal_rows)}
        day = lambda d: f"{d:%b} {d.day}, {d.year}"
        links = self.documents_by_source()
        out, proof, swapped = {}, [], False
        for r, t in zip(rows, txns):
            if t.kind != Kind.VEST or t.source in settled or r.get("ask") or r["status"] not in ("new", "possible_duplicate", "already_imported"):
                continue
            x = pairs.get(t.source)
            if x is not None and self._from(doc, x, links):      # you chose the report's row over this file: it stays
                out[t.source] = {"line": f"RSU vest of {t.qty.normalize():f} {t.symbol} on {day(x.date)}: kept from the "
                                         "year-end report, as you chose.", "changed": False, "over": "", "match": x.source,
                                 "why": "Already there, from the year-end report as you chose. This confirmation is linked to it "
                                        "as proof. Nothing to do."}
                r.update(status="already_imported", include=False, why=out[t.source]["why"], match=[x.source])
                continue
            if x is not None:
                changed = [f"{what} corrected to {a} (the year-end report said {b})" for what, a, b in (
                    ("date", day(t.date), day(x.date)),
                    ("market value", f"US${t.price.normalize():,f}", f"US${x.price.normalize():,f}")) if a != b]
                journal_rows = self._swap(journal_rows, x, t, filename)
                swapped, src, over = True, t.source, "the year-end report"
            else:
                x = by.get(r["match"][0]) if len(r["match"]) == 1 else None
                if r["status"] != "already_imported" or x is None or dedupe.is_copy_source(x.source) or x.qty != t.qty \
                        or not fidelity.same_value(t, x) or x.lot and dedupe.grant_of(x) != dedupe.grant_of(t):
                    continue
                changed, src, over = [], x.source, ""
            now = " and ".join(changed) if changed else "same date and market value" if x.date == t.date else "nothing changed"
            now = now[0].upper() + now[1:] + "."
            where = " from the year-end report" if over else ""
            out[t.source] = {"line": f"RSU vest of {t.qty.normalize():f} {t.symbol} on {day(t.date)}: already in{where}. {now}",
                             "changed": bool(changed), "over": over, "match": src,
                             "why": f"Already there{where}. {now} This confirmation is linked to it as proof. Nothing to do."}
            proof.append(src)
            r.update(status="already_imported", include=False, why=out[t.source]["why"], match=[src])
        if swapped:
            self._save(journal_rows)
        if proof:
            self.link(doc, proof)
            self.log("import.confirm", filename=filename, vests=proof)
        return out

    def _confirmations_read(self) -> list[tuple[Txn, str]]:
        """(transaction, document) for each one in the confirmations already imported, read again from their text: earlier
        versions didn't note the transaction number. Each file's are remembered: an added file's text doesn't change."""
        stamp = self._stamp("imports.json")
        cached = getattr(self, "_confs_read", None)
        if not cached or cached[0] != stamp:
            before, now = cached[2] if cached else {}, {}
            parsers = {"fidelity-rsu-confirmation": fidelity.parse_rsu_confirmation,
                       "fidelity-trade-confirmation": fidelity.parse_sale_confirmation,
                       "etrade-trade-confirmation": etrade.parse_trade_confirmation}
            out = []
            for imp in self.imports():
                if imp.get("format") in parsers and imp["status"] == "accepted":
                    key = (imp["id"], imp["format"], imp["filename"], imp["doc"])
                    if (found := before.get(key)) is None:
                        try:
                            found = parsers[imp["format"]](self.staged(imp["id"])["text"], imp["filename"])[0]
                        except Exception:       # an old or damaged record: nothing to learn from it
                            continue
                    now[key] = found
                    out += [(t, imp["doc"]) for t in found]
            cached = self._confs_read = (stamp, out, now)
        return cached[1]

    def with_numbers(self, txns: list[Txn]) -> list[Txn]:
        """These transactions with the transaction number of the confirmation they came from in the note (copies: the
        journal isn't changed)."""
        read = {(t.source, doc): dedupe.number_of(t) for t, doc in self._confirmations_read()}
        if not any(read.values()):
            return txns
        links = self.documents_by_source()
        out = []
        for t in txns:
            n = "" if dedupe.number_of(t) else next(
                (n for d in links.get(t.source, []) if (n := read.get((t.source, d["sha256"])))), "")
            out.append(replace(t, note=f"{t.note} | {dedupe.NUMBER_NOTE}{n}" if t.note else dedupe.NUMBER_NOTE + n) if n else t)
        return out

    def _tell_apart(self, txns: list[Txn], existing: list[Txn], doc: str) -> list[Txn]:
        """Rows of a confirmation whose id is taken by another transaction with the same values (its number differs, or
        there's no number and it's another file) get an id of their own. Returns `existing` with its numbers noted."""
        existing = self.with_numbers(existing)
        by = {x.source: x for x in existing}
        links = self.documents_by_source()
        mine: dict[str, Txn] = {}
        for t in txns:
            base, x = t.source, by.get(t.source)
            if x is not None and dedupe.different_event(t, x):
                t.source = f"{base}:{dedupe.number_of(t)}"
            elif x is not None and dedupe.unnumbered(t, x) and not self._from(doc, x, links):
                t.source = f"{base}:{dedupe.number_of(t) or doc[:8]}"
            k = 2
            while t.source in mine:                     # the same values twice in this file
                n = dedupe.number_of(t)
                t.source = f"{base}:{n}" if n and f"{base}:{n}" not in mine else f"{base}:{k}"
                k += 1
            mine[t.source] = t
        return existing

    @staticmethod
    def _from(doc: str, x: Txn, links: dict) -> bool:
        return any(d["sha256"] == doc for d in links.get(x.source, []))

    def classify(self, txns: list[Txn], existing: list[Txn] | None = None, doc: str = "") -> list[dict]:
        """Decide, for each proposed row, whether it's already in the journal. Matching is one-to-one:
        each existing transaction can account for at most one proposed row, so two genuinely identical
        trades on the same day stay two while a re-imported copy is recognised.

        Order: same id (re-import of the same file) > same content (same transaction from another
        export, whatever its formatting) > before the covered history > deleted earlier > looks similar
        (same kind of event, quantity, within 3 days: left for you to decide).

        Two confirmations with different transaction numbers are never the same transaction. When a trade confirmation has
        no number, only its own file (`doc`) proves that it's the same one: otherwise it's left for you to decide."""
        existing = self.txns() if existing is None else existing
        by_source = {x.source: x for x in existing if x.source}
        by_fp: dict[tuple, list[Txn]] = {}
        for x in existing:
            by_fp.setdefault(journal.fingerprint(x), []).append(x)
        used: set[int] = set()
        tomb_src = {d["source"] for d in self.deleted()}
        tomb_fp: dict[tuple, int] = {}
        for d in self.deleted():
            if (d.get("reason") or "").startswith(self.COPY_REASON):
                continue                  # the app left out Schwab's copy: that says nothing about the vest itself
            fp = tuple(d["fingerprint"])
            tomb_fp[fp] = tomb_fp.get(fp, 0) + 1
        locks = self.locks()
        out: list[dict | None] = [None] * len(txns)

        def mark(i, status, why, x=None):
            out[i] = {"row": journal.txn_to_row(txns[i]), "status": status, "why": why, "include": status == "new",
                      "match": [x.source] if x else []}

        for i, t in enumerate(txns):                              # 1) same id
            x = by_source.get(t.source) if t.source else None
            if x is not None and id(x) not in used:
                used.add(id(x))
                mark(i, "already_imported", "Already in your transactions (same row imported before).", x)
        links = self.documents_by_source() if doc else {}
        unsure = lambda t, x: bool(doc) and dedupe.unnumbered(t, x) and not self._from(doc, x, links)
        # (2 and 5: the same award first, so that two awards of one size vesting the same day find their own row)
        passes = [(i, t, own) for own in (True, False) for i, t in enumerate(txns)]
        for i, t, own in passes:                                  # 2) same content
            if out[i] is None:
                x = next((c for c in sorted(by_fp.get(journal.fingerprint(t), []), key=lambda c: unsure(t, c)) if id(c) not in used
                          and not dedupe.different_event(c, t) and (not own or dedupe.same_grant(c, t))), None)
                if x is not None and unsure(t, x):
                    used.add(id(x))
                    mark(i, "possible_duplicate", "Same day, shares, price and fees as a trade already in from another file, and "
                         "no transaction number to tell them apart. Is it the same trade, or a second one?", x)
                    out[i]["unsure"] = True
                elif x is not None:
                    used.add(id(x))
                    mark(i, "already_imported", f"Already in your transactions ({x.date} {x.kind.value} "
                                                f"{x.qty.normalize():f} {x.symbol}, from {x.account or 'an earlier import'}).", x)
        first: dict[tuple, Txn] = {}
        for i, t in enumerate(txns):                              # the same trade twice in this file
            if doc and out[i] is None and t.source.startswith(dedupe.SALE_CONFS):
                x = first.setdefault(journal.fingerprint(t), t)
                if x is not t and not dedupe.different_event(x, t):
                    if dedupe.unnumbered(x, t):
                        mark(i, "possible_duplicate", "This file has two trades with the same day, shares, price and fees, and no "
                             "transaction number to tell them apart. Is it the same trade twice, or a second one?", x)
                        out[i]["unsure"] = True
                    else:
                        mark(i, "already_imported", "This file has the same confirmation twice (same transaction number).", x)
        for i, t in enumerate(txns):                              # 3) covered history / opening balance
            if out[i] is None and t.kind != Kind.OPENING:
                cover = [x.date for x in existing if x.kind == Kind.OPENING and x.symbol == t.symbol]
                if locks.get(t.symbol):
                    cover.append(date.fromisoformat(locks[t.symbol]))
                if cover and t.date <= max(cover):
                    mark(i, "before_opening", f"{t.symbol} history up to {max(cover)} is already in your journal "
                                              "(opening balance or earlier ledger): skipped to avoid double counting.")
        for i, t in enumerate(txns):                              # 4) deleted earlier
            if out[i] is None:
                fp = journal.fingerprint(t)
                if t.source in tomb_src or tomb_fp.get(fp, 0) > 0:
                    if tomb_fp.get(fp, 0) > 0:
                        tomb_fp[fp] -= 1
                    mark(i, "deleted_before", "You deleted this transaction earlier (see the change log). "
                                              "Tick it only if you want it back.")
        fam = lambda k: "ACQ" if k in (Kind.BUY, Kind.VEST, Kind.ESPP, Kind.DRIP) else k.value
        for i, t, own in passes:                                  # 5) similar
            if out[i] is None:
                x = next((c for c in existing if id(c) not in used and c.symbol == t.symbol
                          and not dedupe.different_event(c, t) and (not own or dedupe.same_grant(c, t))
                          and fam(c.kind) == fam(t.kind) and c.qty == t.qty and abs((c.date - t.date).days) <= 3
                          and (t.kind not in (Kind.DIVIDEND, Kind.WITHHOLDING)
                               or abs(c.amount - t.amount) < Decimal("0.02"))), None)
                if x is not None:
                    used.add(id(x))
                    mark(i, "possible_duplicate", f"Looks like {x.date} {x.kind.value} {x.qty.normalize():f} "
                                                  f"{x.symbol} already in your transactions ({x.account}). "
                                                  "Tick only if it's a different transaction.", x)
                elif not own:
                    mark(i, "new", "")
        return out

    def reclassify(self, import_id: str) -> dict:
        """Re-check a waiting import against the journal as it is now (another import may have been
        accepted since). The user's earlier ticks are replaced by the fresh decision."""
        rec = self.staged(import_id)
        if rec["status"] != "staged":
            return rec
        txns = [journal.row_to_txn(r["row"]) for r in rec["rows"]]
        existing = self._tell_apart(txns, self.txns(), rec["doc"]) if "confirmation" in (rec["format"] or "") else self.txns()
        reduced = set(rec.get("reduced", []))          # (a summary row cut down for this file isn't a copy of its rows)
        others = [x for x in existing if x.source not in reduced]
        have = {x.source for x in existing}
        unsure = {t.source for r, t in zip(self.classify(txns, others, rec["doc"]), txns) if r.get("unsure")}
        # Rows that accept will complete, cut down or leave out (shown, not done yet)
        m = _Match(have=have)
        copies = [replace(t) for t in txns if t.source not in unsure]        # (you say first if it's another trade)
        took = set(rec.get("took", []))
        m.known = {s: why for s, why in rec.get("known", {}).items() if s not in have or s in took}
        m.match = dict(rec.get("known_match", {}))
        after = {t.source: t for t in self._match(rec["format"], copies, self._new_since(rec, existing), rec["filename"], m)}
        rows = self._mark_other_securities(self.classify(txns, [x for x in others if x.source not in m.taken()], rec["doc"]),
                                           txns, existing)
        cut_days = {(x.symbol, x.date): (x, m.updates_of(x.source).get("qty")) for x in existing if x.source in m.reduced}
        for r, t in zip(rows, txns):
            now = after.get(t.source)
            if r["status"] in ("before_opening", "deleted_before") or t.source in unsure:
                continue
            if t.source in m.known:
                r.update(status="already_imported", include=False, why=m.known[t.source])
            elif t.source in m.explain or (now is None and (m.updates or m.proof)):
                r.update(status="new", include=True, completes=True,
                         why="This transaction is already there from another file. Leave this row ticked: it only "
                             "completes the one already there (price, fees or market value), and is linked to it as "
                             "proof. Nothing is counted twice.")
            elif now is None:
                r.update(status="already_imported", include=False,
                         why="Already in your transactions from another file.")
            elif t.source not in have and (now.qty != t.qty or (t.symbol, t.date) in cut_days):
                r.update(status="new", include=True, completes=True,
                         why=(f"Another file already has part of the same transaction. Only the other {now.qty.normalize():f} "
                              "shares are added: nothing is counted twice." if now.qty != t.qty else
                              "Part of the {} shares sold that day, already in from another file. When you add this row, that "
                              "one keeps the other {}: nothing is counted twice.".format(*(
                                  f"{Decimal(q).normalize():f}" for q in (cut_days[t.symbol, t.date][0].qty, cut_days[t.symbol, t.date][1])))))
        for r, t in zip(rows, txns):
            r["match"] = r["match"] or m.match.get(t.source, [])
        self._ask_value(rows, txns, rec["doc"])
        self._mark_acbca_copies(rows, txns, existing)
        rec["rows"] = rows
        self._write_json(f"staging/{import_id}.json", rec)
        return rec

    def _mark_other_securities(self, rows: list[dict], txns: list[Txn], existing: list[Txn] | None = None) -> list[dict]:
        """Income from a security you don't track (no shares in your journal or in this file): unticked by default."""
        held = {t.symbol for t in (self.txns() if existing is None else existing)} | {t.symbol for t in txns
                                                                                    if t.acquires_shares}
        for r, t in zip(rows, txns):
            if r["status"] == "new" and t.kind in (Kind.DIVIDEND, Kind.WITHHOLDING) and t.symbol not in held:
                r.update(status="other_security", include=False,
                         why=f"No {t.symbol} shares in your transactions: tick it if you want this income tracked too.")
        return rows

    def staged(self, import_id: str) -> dict:
        p = self.root / "staging" / f"{import_id}.json"
        if not p.exists():
            raise KeyError(import_id)
        return json.loads(p.read_text())

    @staticmethod
    def _paid_for_now(row: dict) -> dict:
        """An ESPP row added without its market value keeps the price paid until a file or the person gives it: a cost of 0
        would be worse. It's shown as missing until then (Txn.fmv)."""
        if row.get("kind") == "ESPP" and not str(row.get("price") or "").strip():
            try:
                row = {**row, "price": str(Decimal(str(row["amount"]).strip()) / Decimal(str(row["qty"]).strip()))}
            except (ArithmeticError, KeyError):
                pass                                    # not a number, or nothing paid: row_to_txn says what's wrong
        return row

    def accept(self, import_id: str, rows: list[dict]) -> dict:
        """rows: the (possibly edited) rows the user ticked."""
        rec = self.staged(import_id)
        if rec["status"] != "staged":
            raise ValueError("This import was already processed.")
        txns = self.txns()
        have = {t.source for t in txns}
        known_before = {t.source for t in self.from_schwabs_copy(txns)}
        added, late_dupes = [], 0
        cleaned = []
        by = {t.source: t for t in txns}
        staged = {r["row"].get("source"): r for r in rec["rows"]}
        swaps: dict[str, str] = {}                # {row of this file: the transaction it replaces}
        for r in rows:
            if r.get("_replace"):
                s = staged.get(r.get("source"))
                if s is None or "replace" not in self.choices(s, by) or s["match"][0] in swaps.values():
                    raise ValueError("This row can't replace the transaction already there. Reload the page and choose again.")
                swaps[r["source"]] = next(x for x in s["match"] if x in by)
            r = {k: v for k, v in dict(r).items() if not k.startswith("_")} | {"_status": r.get("_status", "new")}
            if not r.get("source"):
                r["source"] = f"manual:{uuid.uuid4().hex[:12]}"
            cleaned.append(self._paid_for_now(r))
        # Rows the user accepted as "new" are re-checked against the journal *now*: another import may
        # have added them since this file was staged. Rows the user ticked despite a duplicate warning
        # are an explicit override and are kept.
        # Files accepted since this upload may hold the same events in another form (a summary and its confirmations).
        m = _Match(have=set(have))
        redo = [r for r in cleaned if r["_status"] == "new" or staged.get(r["source"], {}).get("unsure")]
        before = {r["source"] for r in redo}
        since = self._new_since(rec, txns)
        fresh = {x.source for x in since}
        # A vest left out because it's already there still accounts for that one: an equal vest can't be taken for it too.
        idle = [journal.row_to_txn(r["row"]) for r in rec["rows"] if r["row"].get("kind") == "VEST" and fresh & set(r.get("match", []))
                and r["row"].get("source") not in {x["source"] for x in cleaned} and r["status"] in ("already_imported", "possible_duplicate")]
        kept = self._match(rec["format"], idle + [journal.row_to_txn(r) for r in redo], since, rec["filename"], m)
        after = {t.source: journal.txn_to_row(t) for t in kept if t.source in before and t.source not in m.known}
        repeats = {s: x for s, x in m.match.items() if s not in after}     # row left out now -> the rows it repeats
        late_dupes += sum(src not in after for src in before)
        cleaned = [{**r, **after.get(r["source"], {})} for r in cleaned if r["source"] not in before or r["source"] in after]
        if m.updates:
            self.update_many(m.updates)
            txns = self.txns()
        cut = set(rec.get("reduced", [])) | set(m.reduced)
        # Rows left out as already there come first: each one accounts for a transaction, which can't then be taken
        # for a copy of a row that is added (two awards of the same size, one of them already in).
        ticked = {r["source"] for r in cleaned} | before
        claimed = [journal.row_to_txn(r["row"]) for r in rec["rows"] if r["row"].get("source") not in ticked
                   and r["status"] in ("already_imported", "possible_duplicate")]
        fresh = self.classify(claimed + [journal.row_to_txn(r) for r in cleaned],
                              [t for t in self.with_numbers(txns) if t.source not in cut])[len(claimed):]
        self._mark_acbca_copies(fresh, [journal.row_to_txn(r) for r in cleaned], txns)
        for r, f in zip(cleaned, fresh):
            status = r.pop("_status")
            if f.get("match"):
                repeats[r["source"]] = f["match"]
            if status == "new" and f["status"] == "possible_duplicate" and f["why"].startswith("Already counted"):
                late_dupes += 1
                continue
            if r["source"] in have:
                late_dupes += status == "new"
                continue
            if status == "new" and f["status"] in ("already_imported", "before_opening"):
                late_dupes += 1
                continue
            t = journal.row_to_txn(r)
            txns.append(t)
            have.add(t.source)
            added.append(t.source)
        # A vest whose confirmation and year-end report give another value: the one chosen takes the place of the other.
        asked = {r["row"].get("source"): r["match"][0] for r in rec["rows"] if r.get("ask") and r.get("match")}
        by_src = {t.source: t for t in txns}
        replaced = []
        for s, x in {**asked, **swaps}.items():
            if s in added and x in by_src:
                txns = self._swap([t for t in txns if t.source != s], by_src[x], by_src[s], rec["filename"])
                replaced.append(s)
        # Schwab's copy of a vest and the vest where it happened, from two files waiting for review at the same
        # time: each was checked before the other was in. Whichever comes second, the copy is left out.
        new = set(added)
        late_copies, noted = [], []
        out = self.schwab_vests_out(txns)
        if rec["format"] == "schwab-eac":         # and the rows of this file that aren't added
            keys = {dedupe.award_key(t) for t in [*out, *txns] if dedupe.is_copy_source(t.source)}
            out += [t for r, t in ((r, journal.row_to_txn(r["row"])) for r in rec["rows"])
                    if t.kind == Kind.VEST and r["status"] != "before_opening" and dedupe.award_key(t) not in keys]
        for c, o in dedupe.copied_vests(txns, txns, out=out):
            if c.source in new:                   # the copy is in this file: the real vest is already there
                txns.remove(c)
                added.remove(c.source)
                repeats[c.source] = [o.source]
                late_dupes += 1
            elif o.source in new:                 # the real vest is in this file: the copy goes
                late_copies.append((c.source, o.source))
            noted.append((o, c.date))
        self._save(txns)
        if added:
            self.link(rec["doc"], added)
        if m.proof:
            self.link(rec["doc"], [s for s in m.proof if s in have])
        gone = {t.source for t in txns}
        copies = {rec.get("replaces", {}).get(src) for src in added} | {c for c, _ in late_copies}
        for copy in sorted(c for c in copies if c and c in gone):
            self.delete(copy, f"{self.COPY_REASON} another broker: replaced by {rec['filename']}")
        by_src = {t.source: t for t in txns}
        noted += [(by_src[s], date.fromisoformat(d)) for s, d in rec.get("copy_dates", {}).items()
                  if s in added and s in by_src]
        self.note_copies(noted)
        kept = [x for s, x in asked.items() if s not in added and x in by_src]
        if kept:                                  # the value already there was chosen: this file is still proof of the vest
            self.link(rec["doc"], kept)
        rec.pop("seen", None)
        for r in rec["rows"]:                     # what happened to each row, for the import's details
            src = r["row"].get("source")
            there = r["status"] in ("already_imported", "before_opening") or r.get("counted")
            r["replaced"] = src in replaced
            r["result"] = "added" if src in added else "already" if src in ticked or there or r.get("ask") else "skipped"
            if r["result"] == "already":
                r["match"] = repeats.get(src) or r.get("match", [])
        if rec["format"] == "fidelity-rsu-confirmation":      # already in from a file accepted since the upload
            left = [r for r in rec["rows"] if r["result"] == "already"]
            for r in left:
                r["status"] = "already_imported"
            self._confirm_vests(left, [journal.row_to_txn(r["row"]) for r in left], rec["doc"], rec["filename"])
        already = sum(r["result"] == "already" for r in rec["rows"]) + len(rec.get("left_out", []))
        rec.update(already=already, replaced=len(replaced), not_added=sum(r["result"] == "skipped" for r in rec["rows"]))
        rec.update(status="accepted", added=added, skipped=len(rec["rows"]) - len(added), accepted_at=_now(),
                   late_duplicates=late_dupes)
        self._write_json(f"staging/{import_id}.json", rec)
        self._save_import({k: v for k, v in rec.items() if k not in NOT_IN_SUMMARY} | {"proposed": len(rec["rows"])})
        self.log("import.accept", id=import_id, filename=rec["filename"], added=added, replaced=len(replaced))
        if rec["format"] in ("schwab-eac", "schwab-brokerage"):      # with this file, more vests turn out to be Fidelity's
            self._leave_to_fidelity([t for t in self.from_schwabs_copy(self.txns()) if t.source not in known_before])
        return rec

    def remove_upload(self, import_id: str) -> None:
        """Forget a file that brought no transactions: its import record, and the stored file itself unless a
        transaction or another import uses it."""
        rec = self.staged(import_id)
        if rec.get("added"):
            raise ValueError("Transactions were added from this file: delete them first.")
        others = [i for i in self.imports() if i["id"] != import_id]
        self._write_json("imports.json", others)
        (self.root / "staging" / f"{import_id}.json").unlink(missing_ok=True)
        docs = self.documents()
        d = docs.get(rec["doc"])
        if d and not d["links"] and not any(i.get("doc") == rec["doc"] for i in others):
            self.stored_file(d["stored"]).unlink(missing_ok=True)
            del docs[rec["doc"]]
            self._write_json("documents.json", docs)
        self.log("import.remove", id=import_id, filename=rec["filename"])

    def discard(self, import_id: str) -> None:
        rec = self.staged(import_id)
        rec["status"] = "discarded"
        self._write_json(f"staging/{import_id}.json", rec)
        self._save_import({k: v for k, v in rec.items() if k not in NOT_IN_SUMMARY} | {"proposed": len(rec["rows"])})
        self.log("import.discard", id=import_id, filename=rec["filename"])

    # ---------- rows skipped because an opening balance covers them ----------
    NO_ACB_EFFECT = (Kind.DIVIDEND, Kind.WITHHOLDING, Kind.TRANSFER)

    def _stamp(self, *names: str) -> tuple:
        """Changes whenever one of these data files is written (to know when a remembered result is stale)."""
        out = []
        for n in names:
            try:
                st = (self.root / n).stat()
                out.append((st.st_mtime_ns, st.st_size))
            except FileNotFoundError:
                out.append(None)
        return tuple(out)

    def skipped_before_opening(self) -> dict[str, list[dict]]:
        """{symbol: [row, ...]} imported rows that were not added because they're dated on or before that
        symbol's opening balance (rows that don't change ACB, like dividends, are left out). Dismissed
        symbols are excluded. Remembered until the import history or meta.json change: it reads every accepted
        import's staged file, which is slow once there are many."""
        stamp = self._stamp("imports.json", "meta.json")
        cached = getattr(self, "_skipped_cache", None)
        if cached and cached[0] == stamp:
            return {k: [dict(r) for r in v] for k, v in cached[1].items()}
        out = self._skipped_before_opening()
        self._skipped_cache = (stamp, out)
        return {k: [dict(r) for r in v] for k, v in out.items()}

    def _skipped_before_opening(self) -> dict[str, list[dict]]:
        dismissed = set(self._read_json("meta.json", {}).get("dismissed_skips", []))
        out: dict[str, list[dict]] = {}
        for imp in self.imports():
            if imp["status"] != "accepted":
                continue
            try:
                rec = self.staged(imp["id"])
            except KeyError:
                continue
            for r in rec["rows"]:
                row = r["row"]
                if (r["status"] == "before_opening" and row.get("source") not in rec["added"]
                        and row["symbol"] not in dismissed and Kind(row["kind"]) not in self.NO_ACB_EFFECT):
                    out.setdefault(row["symbol"], []).append({**row, "_doc": rec["doc"]})
        return out

    def odd_ok(self) -> set[str]:
        """Odd transactions the person said are correct (see acb/oddities.py)."""
        return set(self._read_json("meta.json", {}).get("odd_ok", []))

    def mark_odd_ok(self, keys: list[str]) -> None:
        meta = self._read_json("meta.json", {})
        meta["odd_ok"] = sorted(set(meta.get("odd_ok", [])) | set(keys))
        self._write_json("meta.json", meta)
        self.log("odd.correct", keys=keys, note="looked odd, marked as correct")

    def dismiss_skipped(self, symbol: str) -> None:
        meta = self._read_json("meta.json", {})
        meta["dismissed_skips"] = sorted(set(meta.get("dismissed_skips", [])) | {symbol})
        self._write_json("meta.json", meta)
        self.log("opening.keep", symbol=symbol, note="kept the opening balance; skipped earlier rows stay out")

    def replace_opening(self, symbol: str) -> int:
        """Use the detailed history instead of the opening balance: remove the symbol's OPENING row(s) and add
        the imported rows that were skipped because of it. Returns the number of rows added."""
        rows = self.skipped_before_opening().get(symbol, [])
        txns = self.txns()
        openings = [t for t in txns if t.symbol == symbol and t.kind == Kind.OPENING]
        if not openings:
            raise ValueError(f"No opening balance for {symbol}.")
        keep = [t for t in txns if t not in openings]
        fresh = self.classify([journal.row_to_txn(r) for r in rows], keep)
        picked = [r for r, f in zip(rows, fresh) if f["status"] in ("new", "possible_duplicate")]
        new = [journal.row_to_txn(r) for r in picked]
        self._save(keep + new)
        for r, t in zip(picked, new):
            self.link(r["_doc"], [t.source])
        for t in openings:
            self.log("txn.delete", source=t.source, before=journal.txn_to_row(t),
                     reason=f"replaced by {len(new)} imported transaction(s) dated before it")
        self.log("opening.replace", symbol=symbol, added=[t.source for t in new])
        return len(new)

    def pending_imports(self) -> list[dict]:
        return [r for r in self.imports() if r["status"] == "staged"]

    # ---------- history locks: "journal already covers SYMBOL up to DATE" ----------
    def locks(self) -> dict:
        return self._read_json("locks.json", {})

    def set_lock(self, symbol: str, until: str | None) -> None:
        locks = self.locks()
        before = locks.get(symbol)
        if until:
            locks[symbol] = until
        else:
            locks.pop(symbol, None)
        self._write_json("locks.json", locks)
        self.log("lock.update", symbol=symbol, before=before, after=until)

    # ---------- dividend reinvestment (DRIP) plans ----------
    def drip(self) -> dict[str, list[dict]]:
        return self._read_json("drip.json", {})

    def set_drip(self, symbol: str, on: bool, start: str) -> None:
        """Record that DRIP was turned on (or off) for SYMBOL from START. Earlier changes are kept."""
        plans = self.drip()
        before = plans.get(symbol, [])
        after = drip_plan.normalize([c for c in before if c["from"] != start] + [{"from": start, "on": on}])
        plans[symbol] = after
        self._write_json("drip.json", plans)
        self.log("drip.update", symbol=symbol, before=before, after=after)

    def replace_drip(self, symbol: str, changes: list[dict]) -> None:
        """Replace SYMBOL's whole plan (e.g. with what the history shows, or to remove one change)."""
        plans = self.drip()
        before = plans.get(symbol, [])
        after = drip_plan.normalize(changes)
        if after:
            plans[symbol] = after
        else:
            plans.pop(symbol, None)
        self._write_json("drip.json", plans)
        self.log("drip.update", symbol=symbol, before=before, after=after)

    # ---------- backup / restore (whole data folder as one zip) ----------
    def backup_zip(self, encrypted: bool = False) -> bytes:
        """The whole data folder as a zip. encrypted=True only records that the page will encrypt it with the
        person's passphrase before saving it (that happens in their browser; the passphrase never reaches Python)."""
        import io
        import zipfile
        buf = io.BytesIO()
        with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as z:
            for p in sorted(self.root.rglob("*")):
                rel = p.relative_to(self.root)
                if p.is_file() and rel.parts[0] not in ("backup", "tmp"):
                    z.write(p, str(rel))
            z.writestr("ACB_BACKUP.txt", f"ACB Tracker backup made {_now()}. Restore it from Settings > Backup.\n")
        meta = self._read_json("meta.json", {})
        meta["last_backup"] = _now()
        self._write_json("meta.json", meta)
        self.log("backup.download", bytes=buf.tell(), encrypted=encrypted)
        return buf.getvalue()

    def last_backup(self) -> str | None:
        return self._read_json("meta.json", {}).get("last_backup")

    def backup_warning(self) -> dict | None:
        """Why the user should download a backup now, or None: transactions added by an import since the last
        backup, never backed up, or the last backup is over 30 days old."""
        if self.is_demo or not self.journal_path.exists() or not self.txns():
            return None
        last = self.last_backup()
        imported = max((i.get("accepted_at", "") for i in self.imports() if i.get("status") == "accepted"), default="")
        days = (date.today() - date.fromisoformat(last[:10])).days if last else None
        if imported and (not last or imported > last):
            return {"reason": "import", "days": days}
        if last is None:
            return {"reason": "never", "days": None}
        if days > 30:
            return {"reason": "old", "days": days}
        return None

    def restore_zip(self, data: bytes) -> int:
        """Replace all data with a backup made by backup_zip(). The current data is kept as a zip in backup/."""
        import io
        import shutil
        import zipfile
        try:
            z = zipfile.ZipFile(io.BytesIO(data))
        except zipfile.BadZipFile:
            raise ValueError("This file is not an ACB Tracker backup (not a zip file).")
        names = z.namelist()
        if "journal.csv" not in names or "ACB_BACKUP.txt" not in names:
            raise ValueError("This zip is not an ACB Tracker backup (journal.csv or ACB_BACKUP.txt missing).")
        for n in names:                                     # refuse paths escaping the data folder
            if n.startswith(("/", "\\")) or ".." in Path(n.replace("\\", "/")).parts:
                raise ValueError(f"Unsafe path in backup: {n}")
        if sum(i.file_size for i in z.infolist()) > MAX_RESTORE_BYTES:
            raise ValueError("This backup unpacks to more than 1 GB: refused (an ACB Tracker backup is much smaller).")
        # Unpack next to the data first: if anything fails, the current data is untouched.
        tmp = self.root / f".restore-{uuid.uuid4().hex[:8]}"
        try:
            z.extractall(tmp)
        except Exception:
            shutil.rmtree(tmp, ignore_errors=True)
            raise ValueError("This backup could not be unpacked; your current data was not changed.")
        try:                                                # a backup whose journal can't be read would lock you out
            journal.read(tmp / "journal.csv")
        except journal.JournalError as e:
            shutil.rmtree(tmp, ignore_errors=True)
            raise ValueError(f"This backup's transactions can't be read ({e}); your current data was not changed.")
        safety = self.root / "backup"
        safety.mkdir(exist_ok=True)
        if self.journal_path.exists():
            (safety / f"before-restore-{datetime.now():%Y%m%d-%H%M%S}.zip").write_bytes(self.backup_zip())
        for p in list(self.root.iterdir()):
            if p.name == "backup" or p == tmp:
                continue
            shutil.rmtree(p) if p.is_dir() else p.unlink()
        for p in list(tmp.iterdir()):
            if p.name == "backup" and (self.root / "backup").exists():
                continue                                    # keep this machine's own safety copies
            p.rename(self.root / p.name)
        shutil.rmtree(tmp, ignore_errors=True)
        for sub in ("staging", "documents"):
            (self.root / sub).mkdir(exist_ok=True)
        self.log("backup.restore", files=len(names))
        return len(self.txns())

    def erase(self, keep_copy: bool) -> None:
        """Start over: delete every transaction, document, import, setting and the change log.
        keep_copy=True first saves a zip of the current data in backup/ (server edition); False leaves nothing
        behind (browser edition, e.g. a shared computer)."""
        import shutil
        if self.is_demo:
            raise ValueError("Demo data can't be erased this way: leave the demo first.")
        if keep_copy and self.journal_path.exists():
            safety = self.root / "backup"
            safety.mkdir(exist_ok=True)
            (safety / f"before-erase-{datetime.now():%Y%m%d-%H%M%S}.zip").write_bytes(self.backup_zip())
        for p in list(self.root.iterdir()):
            if keep_copy and p.name == "backup":
                continue
            shutil.rmtree(p) if p.is_dir() else p.unlink()
        for sub in ("staging", "documents"):
            (self.root / sub).mkdir(exist_ok=True)
        if keep_copy:
            self.log("data.erase", note="all data erased; a copy was kept in backup/")

    # ---------- tax-year status ----------
    def years(self) -> dict:
        """{year: {"status", "notes", "updated", "filed": the numbers when it was filed, "reviewed": {message: day}}}"""
        ys = self._read_json("years.json", {})
        return {y: {**v, "status": _OLD_STATUSES.get(v.get("status"), v.get("status", "Not started"))} for y, v in ys.items()}

    def set_year(self, year: int, status: str | None = None, notes: str | None = None, **extra) -> None:
        """extra: "filed" or "reviewed", saved as they are; None takes them out."""
        ys = self.years()
        cur = ys.get(str(year), {"status": "Not started", "notes": ""})
        new = {**cur, **({"status": status} if status else {}), **({"notes": notes} if notes is not None else {}),
               **extra, "updated": _now()}
        new = {k: v for k, v in new.items() if v is not None}
        ys[str(year)] = new
        self._write_json("years.json", ys)
        self.log("year.update", year=year, before=cur, after=new)
