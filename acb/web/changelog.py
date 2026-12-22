"""The Change log page: audit.jsonl in plain words, one entry for each thing the person did. The file itself stays as it is."""
from __future__ import annotations

import json
from datetime import datetime
from decimal import Decimal, InvalidOperation

from ..models import Kind
from .copies import LABELS, _day, _money

HEADS = ("import.accept", "import.stage", "import.discard", "import.remove", "import.unreadable", "fix.duplicates", "opening.replace")
SUPPORT = ("document.", "txn.", "import.confirm", "import.take_over", "import.unreadable")      # what a head did on the way
FIELDS = {"date": "Date", "kind": "Type", "symbol": "Symbol", "qty": "Shares", "price": "Price", "fees": "Fees", "amount": "Amount",
          "currency": "Currency", "account": "Account", "fx": "Exchange rate", "sell_to_cover_qty": "Shares sold for tax",
          "dividend_type": "Dividend type", "superficial": "Superficial loss"}
SETTINGS = {"designate_47_3": "Section 47(3) designation", "superficial_loss": "Superficial-loss rule",
            "fx_settlement": "Exchange rate on the settlement date", "marginal_rate": "Marginal tax rate",
            "inclusion_rate": "Capital gains inclusion rate", "province": "Province"}               # the ones that change numbers
MAX_LINES = 5


def _value(field: str, v, row: dict) -> str:
    if v in (None, ""):
        return "none"
    if isinstance(v, bool):
        return "on" if v else "off"
    if field == "date":
        return _day(v)
    if field == "kind":
        return _kind(v)
    try:
        if field in ("price", "fees", "amount"):
            return _money(Decimal(str(v)), row.get("currency", "")) or "0"
        if field in ("marginal_rate", "inclusion_rate"):
            return f"{(Decimal(str(v)) * 100).normalize():f}%"
    except InvalidOperation:
        pass
    return str(v)


def _kind(k: str) -> str:
    try:
        return LABELS.get(Kind(k), k.replace("_", " ").capitalize())
    except ValueError:
        return str(k)


def describe(row: dict) -> str:
    """ "RSU vest of 46 AVGO on Mar 14, 2025"."""
    what = f"{row['qty']} {row['symbol']}" if row.get("qty") else " ".join(
        x for x in (_value("amount", row.get("amount"), row) if row.get("amount") else "", row.get("symbol", "")) if x)
    return f"{_kind(row['kind'])} of {what} on {_day(row['date'])}"


def _changes(before: dict, after: dict) -> list[str]:
    out = [f"{name}: {_value(k, before.get(k), before)} → {_value(k, after.get(k), after)}"
           for k, name in FIELDS.items() if (before.get(k) or "") != (after.get(k) or "")]
    return out or (["Note changed"] if before.get("note") != after.get("note") else ["Same values"])


def _line(e: dict) -> tuple[str, str, list[str]] | None:
    """(verb, transaction, what changed) for an entry about a transaction."""
    a = e["action"]
    if a == "txn.add":
        r = e["after"]
        return "Added", describe(r) + (f" at {_value('price', r['price'], r)}" if r.get("price") else ""), []
    if a == "txn.update":
        return "Edited", describe(e["before"]), _changes(e["before"], e["after"])
    if a == "txn.delete":
        return "Deleted", describe(e["before"]), []
    if a == "txn.replace":
        return "Replaced", describe(e["before"]), _changes(e["before"], e["after"]) if e.get("after") else []
    return None


def _groups(entries: list[dict]) -> list[list[dict]]:
    """Oldest first: the entries of one request (`op`) together. Older entries have no `op`: what was written within a
    second before an import or a fix belongs to it, and equal actions of the same second belong together."""
    out: list[list[dict]] = []
    at = lambda e: datetime.fromisoformat(e["at"])
    for e in entries:
        last = out[-1] if out else None
        if last is not None:
            p = last[-1]
            if e.get("op") or p.get("op"):
                same = e.get("op") == p.get("op")
            else:
                near = abs((at(e) - at(p)).total_seconds()) <= 1 and p["action"] not in HEADS[:4] + HEADS[5:]
                alike = (e["action"], e.get("reason")) == (p["action"], p.get("reason"))
                two = e["action"].startswith("txn.") and p["action"].startswith("txn.")          # two edits, not one
                same = near and p["action"].startswith(SUPPORT) and (
                    e["action"] in HEADS or e["action"].startswith(SUPPORT) and (alike or not two))
            if same:
                last.append(e)
                continue
        out.append([e])
    return out


def _entry(g: list[dict], names: dict[str, str]) -> dict:
    by: dict[str, dict] = {e["action"]: e for e in g}
    txns = [(x, e.get("reason") or "") for e in g if (x := _line(e))]
    full = [f"{verb}: {what}" + (f" ({'; '.join(ch)})" if ch else "") for (verb, what, ch), _ in txns]
    numbers, lines = bool(txns), full
    files = list(dict.fromkeys(e["filename"] for e in g if e.get("filename")))
    if e := by.get("import.accept"):
        n, r = len(e.get("added", [])), e.get("replaced", 0)
        verb, title = "Imported", f"{e['filename']}: " + (f"{n - r} added" if n - r or not r else "") + (
            ("" if n == r else ", ") + f"{r} replaced" if r else "")
        numbers = numbers or n > 0
    elif by.get("import.unreadable"):
        verb, title = "Not read", f"{files[0]}: the file couldn't be read"
    elif e := by.get("import.stage"):
        verb, title = ("Imported" if txns else "Uploaded"), e["filename"]
        if not txns and "import.confirm" not in by:
            title += f": {e.get('proposed', 0)} row(s) read, nothing added yet"
    elif e := by.get("import.discard") or by.get("import.remove"):
        verb, title = "Discarded" if "import.discard" in by else "Removed", f"{e['filename']}: nothing was added from it"
    elif e := by.get("fix.duplicates"):
        verb, title = "Fixed", f"{e['count']} transaction(s) counted twice or left out"
    elif e := by.get("opening.replace"):
        verb, title = "Replaced", f"{e['symbol']} opening balance by {len(e['added'])} row(s) from your files"
    elif "import.confirm" in by or "import.take_over" in by:
        verb, title = "Finished", ("Waiting file: " if len(files) == 1 else "Waiting files: ") + ", ".join(files)
    elif len(txns) == 1:
        ((verb, title, lines), reason), = txns
        lines = lines + ([f"Reason: {reason}"] if reason and reason != "manual entry" else [])
    elif txns:
        verbs = {x[0] for x, _ in txns}
        verb, title = (verbs.pop() if len(verbs) == 1 else "Changed"), f"{len(txns)} transactions"
        reasons = {r for _, r in txns}
        if len(reasons) == 1 and (r := reasons.pop()) and r != "manual entry":
            lines = [f"Reason: {r}", *lines]
    else:
        verb, title, lines, numbers = _other(g, names)
    return {"at": g[-1]["at"], "day": _day(g[-1]["at"]), "time": g[-1]["at"][11:16], "verb": verb, "title": title,
            "lines": lines[:MAX_LINES], "more": lines[MAX_LINES:], "numbers": numbers}


def _other(g: list[dict], names: dict[str, str]) -> tuple[str, str, list[str], bool]:
    e = next((x for x in g if not x["action"].startswith("document.")), g[0])
    a = e["action"]
    if a == "settings.update":
        ch = e["changed"]
        known = [f"{name}: {_value(k, ch[k][0], {})} → {_value(k, ch[k][1], {})}" for k, name in SETTINGS.items() if k in ch]
        return "Settings", "Changed how your numbers are calculated" if known else "Display choices", known, bool(known)
    if a == "settings.designate_47_3":
        return "Settings", "Section 47(3) designation turned on", [], True
    if a == "drip.update":
        plan = lambda cs: " · ".join(f"{'on' if c['on'] else 'off'} from {c['from']}" for c in cs) or "not set"
        return "DRIP", f"{e['symbol']} DRIP: {plan(e['before'])} → {plan(e['after'])}", [], True
    if a == "lock.update":
        t = f"{e['symbol']}: " + (f"earlier rows are left out up to {_day(e['after'])}" if e.get("after") else "earlier rows are accepted again")
        return "History", t, [], True
    if a == "year.update":
        status = [d.get("status") or "Not started" for d in (e.get("before") or {}, e["after"])]
        moved = status[0] != status[1]
        notes = e["after"].get("notes")
        return "Tax year", f"{e['year']}: " + (" → ".join(status) if moved else status[1]), [f"Notes: {notes}"] if notes else [], moved
    if a == "backup.restore":
        return "Restored", "All data replaced by a backup", [], True
    if a == "data.erase":
        return "Erased", "All data erased (a copy was kept in the backup folder)", [], True
    if a == "opening.keep":
        return "History", f"{e['symbol']}: opening balance kept, earlier rows stay out", [], False
    if a.startswith("document."):
        files = [x.get("name") or names.get(x.get("sha256"), "a file") for x in g]
        return "Document", ", ".join(dict.fromkeys(files)) + (" linked as proof" if any(x["action"] == "document.link" for x in g) else " stored"), [], False
    if a == "backup.download":
        return "Backup", "Downloaded", [], False
    if a == "export":
        what = e.get("year") or e.get("what", "")
        return "Export", f"{what} ({'printed' if e.get('format') == 'print' else e.get('format', '')})", [], False
    plain = {"odd.correct": ("Checked", "Odd-looking rows marked as correct"), "broker.check": ("Checked", f"{e.get('symbol', '')} shares match your broker"),
             "vests.not_missing": ("Checked", "Vests confirmed as not missing"),
             "vests.fidelity": ("Checked", "Chose between Fidelity's files and Schwab's copy of your Fidelity vests"), "trades.not_missing": ("Checked", "Trades confirmed as not missing"),
             "quickstart.brokers": ("Quick start", "Brokers chosen"), "quickstart.skip": ("Quick start", "Step skipped or reopened")}
    verb, title = plain.get(a, ("Other", a.replace(".", " ").replace("_", " ")))
    return verb, title, [], False


def read(audit: list[dict], documents: dict, everything: bool = False, limit: int = 300) -> dict:
    """audit: newest first. Returns {"days": [(day, entries)], "hidden": how many entries can't change the numbers, "cut"}."""
    names = {h: d["name"] for h, d in documents.items()}
    shown, hidden, cut = [], 0, False
    for g in reversed(_groups(audit[::-1])):
        try:
            x = _entry(g, names)
        except (KeyError, TypeError, ValueError, AttributeError, IndexError):          # written by an older version: still listed
            x = {"at": g[-1].get("at", ""), "day": _day(g[-1]["at"]), "time": g[-1]["at"][11:16], "verb": "Other", "lines": [], "more": [],
                 "title": g[-1]["action"].replace(".", " ").replace("_", " "), "numbers": True}
        if not (x["numbers"] or everything):
            hidden += 1
            continue
        if len(shown) == limit:
            cut = True
            break
        x["raw"] = "\n".join(json.dumps(e, ensure_ascii=False, default=str) for e in g)
        shown.append(x)
    days: list[tuple[str, list[dict]]] = []
    for x in shown:
        if not days or days[-1][0] != x["day"]:
            days.append((x["day"], []))
        days[-1][1].append(x)
    return {"days": days, "hidden": hidden, "cut": cut}
