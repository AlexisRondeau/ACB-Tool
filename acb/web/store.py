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
"""
from __future__ import annotations

import hashlib
import json
import re
import tomllib
import uuid
from datetime import date, datetime, timedelta
from decimal import Decimal
from pathlib import Path

from .. import journal
from ..importers import PARSERS, acbca, schwab
from ..importers import pdf_text
from ..models import Kind, Txn

DEFAULT_SETTINGS = {"designate_47_3": False, "superficial_loss": True, "marginal_rate": "0.5331",
                    "province": "QC", "inclusion_rate": "0.5"}
IMAGE_EXT = {".png", ".jpg", ".jpeg", ".gif", ".webp", ".heic"}
YEAR_STATUSES = ["Not started", "In progress", "Ready for accountant", "Sent to accountant", "Filed", "Amended"]


def _now() -> str:
    return datetime.now().isoformat(timespec="seconds")


def _safe_name(name: str) -> str:
    return re.sub(r"[^A-Za-z0-9._ ()-]", "_", Path(name).name)[:120] or "file"


class Store:
    def __init__(self, root: Path | str = "data"):
        self.root = Path(root)
        for sub in ("staging", "documents"):
            (self.root / sub).mkdir(parents=True, exist_ok=True)
        self.journal_path = self.root / "journal.csv"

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
            f.write(json.dumps({"at": _now(), "action": action, **details}, default=str) + "\n")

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
        return s

    def save_settings(self, new: dict) -> None:
        old = self.settings()
        merged = {**old, **{k: v for k, v in new.items() if k in DEFAULT_SETTINGS}}
        lines = ["# Personal defaults (private). Edited from the web app."]
        for k, v in merged.items():
            lines.append(f"{k} = {str(v).lower() if isinstance(v, bool) else json.dumps(str(v))}")
        (self.root / "settings.toml").write_text("\n".join(lines) + "\n")
        changed = {k: [old.get(k), merged[k]] for k in merged if old.get(k) != merged[k]}
        if changed:
            self.log("settings.update", changed=changed)

    # ---------- journal ----------
    def txns(self) -> list[Txn]:
        return journal.read(self.journal_path)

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
        txns = self.txns()
        for i, t in enumerate(txns):
            if t.source == source:
                new = journal.row_to_txn({**journal.txn_to_row(t), **row, "source": source})
                txns[i] = new
                self._save(txns)
                self.log("txn.update", source=source, before=journal.txn_to_row(t),
                         after=journal.txn_to_row(new), reason=reason)
                return new
        raise KeyError(source)

    def delete(self, source: str, reason: str = "") -> None:
        txns = self.txns()
        keep = [t for t in txns if t.source != source]
        if len(keep) == len(txns):
            raise KeyError(source)
        gone = next(t for t in txns if t.source == source)
        self._save(keep)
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

    def document_path(self, doc_hash: str) -> Path:
        return self.root / "documents" / self.documents()[doc_hash]["stored"]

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
        if ext == ".csv":
            fmt = "adjustedcostbase.ca" if acbca.detect(path) else schwab.detect(path)
            if fmt:
                txns, warnings = PARSERS[fmt](path)
            else:
                warnings.append("Unrecognized CSV layout. Supported: Schwab brokerage, Schwab Equity Awards, "
                                "AdjustedCostBase.ca. Use manual entry with the file open beside it.")
        elif ext == ".pdf":
            fmt = "pdf-text"
            text = pdf_text.extract_text(path)
            if not text.strip():
                warnings.append("This PDF has no text layer (it's a scan). OCR is not enabled: enter the rows "
                                "manually; the PDF is kept as supporting evidence.")
            else:
                txns = pdf_text.propose(text, default_symbol)
                warnings.append(f"{len(txns)} row(s) proposed from the PDF text. Check every value against "
                                "the document before accepting.")
        elif ext in IMAGE_EXT:
            fmt = "image"
            warnings.append("Screenshot stored as evidence. OCR is not enabled: add the transactions manually "
                            "(the image is shown beside the form) and they will be linked to it.")
        else:
            warnings.append(f"Unsupported file type {ext}; the file is stored as evidence only.")
            fmt = "other"

        existing = self.txns()
        rows = [self._classify(t, existing) for t in txns]
        rec = {"id": uuid.uuid4().hex[:10], "filename": _safe_name(filename), "doc": doc_hash, "format": fmt,
               "created": _now(), "status": "staged", "warnings": warnings, "text": text[:200000],
               "rows": rows, "added": [], "skipped": 0}
        self._write_json(f"staging/{rec['id']}.json", rec)
        summary = {k: v for k, v in rec.items() if k not in ("rows", "text")}
        summary["proposed"] = len(rows)
        self._save_import(summary)
        self.log("import.stage", id=rec["id"], filename=filename, format=fmt, proposed=len(rows))
        return rec

    def _classify(self, t: Txn, existing: list[Txn]) -> dict:
        row = journal.txn_to_row(t)
        status, why = "new", ""
        cover = [x.date for x in existing if x.kind == Kind.OPENING and x.symbol == t.symbol]
        lock = self.locks().get(t.symbol)
        if lock:
            cover.append(date.fromisoformat(lock))
        if t.source and any(x.source == t.source for x in existing):
            status, why = "already_imported", "Same row already in the journal (re-import)."
        elif cover and t.date <= max(cover) and t.kind != Kind.OPENING:
            status, why = "before_opening", (f"{t.symbol} history up to {max(cover)} is already in the journal "
                                             "(opening balance or earlier ledger): skipped to avoid double counting.")
        else:
            fam = lambda k: "ACQ" if k in (Kind.BUY, Kind.VEST, Kind.ESPP, Kind.DRIP) else k.value
            for x in existing:
                if (x.symbol == t.symbol and fam(x.kind) == fam(t.kind) and x.qty == t.qty
                        and abs((x.date - t.date).days) <= 3 and (t.kind not in (Kind.DIVIDEND, Kind.WITHHOLDING)
                                                                  or abs(x.amount - t.amount) < Decimal("0.02"))):
                    status, why = "possible_duplicate", f"Looks like {x.date} {x.kind.value} {x.qty} ({x.source})."
                    break
        return {"row": row, "status": status, "why": why, "include": status == "new"}

    def staged(self, import_id: str) -> dict:
        p = self.root / "staging" / f"{import_id}.json"
        if not p.exists():
            raise KeyError(import_id)
        return json.loads(p.read_text())

    def accept(self, import_id: str, rows: list[dict]) -> dict:
        """rows: the (possibly edited) rows the user ticked."""
        rec = self.staged(import_id)
        if rec["status"] != "staged":
            raise ValueError("This import was already processed.")
        txns = self.txns()
        have = {t.source for t in txns}
        added = []
        for r in rows:
            r = dict(r)
            if not r.get("source"):
                r["source"] = f"manual:{uuid.uuid4().hex[:12]}"
            if r["source"] in have:
                continue
            t = journal.row_to_txn(r)
            txns.append(t)
            have.add(t.source)
            added.append(t.source)
        self._save(txns)
        if added:
            self.link(rec["doc"], added)
        rec.update(status="accepted", added=added, skipped=len(rec["rows"]) - len(added), accepted_at=_now())
        self._write_json(f"staging/{import_id}.json", rec)
        self._save_import({k: v for k, v in rec.items() if k not in ("rows", "text")} | {"proposed": len(rec["rows"])})
        self.log("import.accept", id=import_id, filename=rec["filename"], added=added)
        return rec

    def discard(self, import_id: str) -> None:
        rec = self.staged(import_id)
        rec["status"] = "discarded"
        self._write_json(f"staging/{import_id}.json", rec)
        self._save_import({k: v for k, v in rec.items() if k not in ("rows", "text")} | {"proposed": len(rec["rows"])})
        self.log("import.discard", id=import_id, filename=rec["filename"])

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

    # ---------- tax-year status ----------
    def years(self) -> dict:
        return self._read_json("years.json", {})

    def set_year(self, year: int, status: str | None = None, notes: str | None = None) -> None:
        ys = self.years()
        cur = ys.get(str(year), {"status": "Not started", "notes": ""})
        new = {**cur, **({"status": status} if status else {}), **({"notes": notes} if notes is not None else {}),
               "updated": _now()}
        ys[str(year)] = new
        self._write_json("years.json", ys)
        self.log("year.update", year=year, before=cur, after=new)
