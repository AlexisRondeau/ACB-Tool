"""The journal: one plain CSV file with every normalized transaction (the source of truth).

Users can open and edit it in Excel. Importers append to it; re-importing the same file is a no-op
because each row carries a stable `source` id.
"""
from __future__ import annotations

import csv
import os
from datetime import date
from decimal import Decimal
from pathlib import Path

from .fx import FIRST_DAILY_SERIES_DATE
from .models import ZERO, Kind, Txn

COLUMNS = ["date", "kind", "symbol", "qty", "price", "fees", "amount", "currency", "fx", "account",
           "lot", "sell_to_cover_qty", "dividend_type", "superficial", "source", "note"]


class JournalError(ValueError):
    """journal.csv has a row the app can't read (e.g. a typo made while editing it in Excel)."""

    def __init__(self, path: Path, line: int, problem: str, row: dict):
        super().__init__(f"{Path(path).name} line {line}: {problem}")
        self.path, self.line, self.problem, self.row = Path(path), line, problem, row


def _dec(r: dict, field: str) -> Decimal:
    s = r.get(field)
    if s in ("", None):
        return ZERO
    try:
        d = Decimal(str(s).strip())
    except ArithmeticError:
        d = None
    if d is None or not d.is_finite():
        raise ValueError(f"{field} '{s}' is not a number (use digits and a dot, e.g. 1234.50)")
    return d


def _text(r: dict, field: str) -> str:
    v = r.get(field)
    return "" if v is None else str(v)


def row_to_txn(r: dict) -> Txn:
    """One journal row as a transaction. Raises ValueError with a plain explanation of the first problem."""
    for f in ("date", "kind", "symbol"):
        if not _text(r, f).strip():
            raise ValueError(f"missing {f}")
    try:
        day = date.fromisoformat(_text(r, "date").strip())
    except ValueError:
        raise ValueError(f"date '{r['date']}' is not a valid date (use YYYY-MM-DD, e.g. 2025-03-14)") from None
    try:
        kind = Kind(_text(r, "kind").strip().upper())
    except ValueError:
        raise ValueError(f"kind '{r['kind']}' is not one of {', '.join(k.value for k in Kind)}") from None
    fx = _dec(r, "fx") if _text(r, "fx").strip() else None
    return Txn(
        date=day, kind=kind, symbol=_text(r, "symbol").strip().upper(),
        qty=_dec(r, "qty"), price=_dec(r, "price"), fees=_dec(r, "fees"), amount=_dec(r, "amount"),
        currency=(_text(r, "currency").strip() or "CAD").upper(), fx=fx,
        account=_text(r, "account"), lot=_text(r, "lot"), sell_to_cover_qty=_dec(r, "sell_to_cover_qty"),
        dividend_type=_text(r, "dividend_type"),
        superficial=_text(r, "superficial").lower() in ("1", "true", "yes"),
        source=_text(r, "source"), note=_text(r, "note"))


HELD_KINDS = (Kind.OPENING, Kind.BUY, Kind.SELL, Kind.VEST, Kind.ESPP, Kind.DRIP)


def problems(t: Txn) -> list[str]:
    """Values that can't be right (a minus sign or a zero typed by mistake), in plain words. Checked when a
    transaction is entered or edited by hand; imported rows and rows already saved aren't refused."""
    out = []
    if t.kind in HELD_KINDS and t.qty <= 0:
        out.append("Quantity must be more than 0" + (" (enter the shares sold without a minus sign)."
                                                       if t.kind == Kind.SELL else "."))
    if t.kind == Kind.SPLIT and t.qty <= 0:
        out.append("The split ratio (Quantity) must be more than 0: 10 for a 10-for-1 split, 0.1 for a 1-for-10 "
                   "consolidation.")
    if t.price < 0:
        out.append("Price per share can't be negative.")
    if t.fees < 0:
        out.append("Fees can't be negative.")
    if t.fx is not None and t.fx <= 0:
        out.append("The exchange rate must be more than 0, or blank to use the Bank of Canada rate.")
    if (t.fx is None and (t.currency or "CAD").upper() != "CAD" and t.date < FIRST_DAILY_SERIES_DATE
            and t.kind not in (Kind.TRANSFER, Kind.SPLIT)):
        out.append(f"Enter the exchange rate (FX): the Bank of Canada publishes daily rates from 2017 only. Use the "
                   f"{t.currency.upper()}/CAD rate of {t.date} from your broker's confirmation, or the Bank of "
                   "Canada's noon rate for that day.")
    return out


def txn_to_row(t: Txn) -> dict[str, str]:
    return {c: (t.date.isoformat() if c == "date" else _fmt(getattr(t, c))) for c in COLUMNS}


def fingerprint(t: Txn) -> tuple:
    """What a transaction *is*, independent of file formatting, notes, account labels or ids.

    Two rows with the same fingerprint are the same transaction (or genuinely identical trades, which
    callers handle by counting occurrences)."""
    q = lambda v, places: str(Decimal(v).quantize(Decimal(1).scaleb(-places))) if v else "0"
    return (t.kind.value, t.date.isoformat(), t.symbol.upper(), q(t.qty, 6), q(t.price, 4), q(t.fees, 2),
            q(t.amount, 2), (t.currency or "CAD").upper())


def read(path: Path | str) -> list[Txn]:
    path = Path(path)
    if not path.exists():
        return []
    out = []
    with path.open(newline="", encoding="utf-8") as f:
        rows = csv.DictReader(f)
        for r in rows:
            if not (r.get("date") or "").strip() or r["date"].startswith("#"):
                continue
            try:
                out.append(row_to_txn(r))
            except ValueError as e:
                raise JournalError(path, rows.line_num, str(e), r) from None
    return out


def _fmt(v) -> str:
    if v is None:
        return ""
    if isinstance(v, Decimal):
        return "" if v == 0 else format(v.normalize(), "f")
    if isinstance(v, bool):
        return "yes" if v else ""
    if isinstance(v, Kind):
        return v.value
    return str(v)


def write(path: Path | str, txns: list[Txn]) -> None:
    """Save safely: write a temporary file next to it, then swap it in, so an interrupted save (tab closed,
    power cut) leaves the previous journal intact instead of a half-written one."""
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(path.name + ".tmp")
    with tmp.open("w", newline="", encoding="utf-8") as f:
        w = csv.writer(f)
        w.writerow(COLUMNS)
        for t in sorted(txns, key=lambda t: (t.date, t.symbol, t.kind.value)):
            w.writerow(list(txn_to_row(t).values()))
    os.replace(tmp, path)


def merge(existing: list[Txn], new: list[Txn]) -> tuple[list[Txn], int]:
    seen = {t.source for t in existing if t.source}
    added = [t for t in new if not t.source or t.source not in seen]
    return existing + added, len(added)
