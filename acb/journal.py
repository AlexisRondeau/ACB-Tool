"""The journal: one plain CSV file with every normalized transaction (the source of truth).

Users can open and edit it in Excel. Importers append to it; re-importing the same file is a no-op
because each row carries a stable `source` id.
"""
from __future__ import annotations

import csv
from datetime import date
from decimal import Decimal
from pathlib import Path

from .models import ZERO, Kind, Txn

COLUMNS = ["date", "kind", "symbol", "qty", "price", "fees", "amount", "currency", "fx", "account",
           "lot", "sell_to_cover_qty", "dividend_type", "superficial", "source", "note"]


def _dec(s) -> Decimal:
    return Decimal(str(s)) if s not in ("", None) else ZERO


def row_to_txn(r: dict) -> Txn:
    return Txn(
        date=date.fromisoformat(r["date"]), kind=Kind(r["kind"].upper()), symbol=r["symbol"].strip().upper(),
        qty=_dec(r.get("qty")), price=_dec(r.get("price")), fees=_dec(r.get("fees")), amount=_dec(r.get("amount")),
        currency=(r.get("currency") or "CAD").upper(), fx=Decimal(r["fx"]) if r.get("fx") else None,
        account=r.get("account", ""), lot=r.get("lot", ""), sell_to_cover_qty=_dec(r.get("sell_to_cover_qty")),
        dividend_type=r.get("dividend_type", ""),
        superficial=str(r.get("superficial", "")).lower() in ("1", "true", "yes"),
        source=r.get("source", ""), note=r.get("note", ""))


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
    with path.open(newline="", encoding="utf-8") as f:
        return [row_to_txn(r) for r in csv.DictReader(f) if r.get("date") and not r["date"].startswith("#")]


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
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("w", newline="", encoding="utf-8") as f:
        w = csv.writer(f)
        w.writerow(COLUMNS)
        for t in sorted(txns, key=lambda t: (t.date, t.symbol, t.kind.value)):
            w.writerow(list(txn_to_row(t).values()))


def merge(existing: list[Txn], new: list[Txn]) -> tuple[list[Txn], int]:
    seen = {t.source for t in existing if t.source}
    added = [t for t in new if not t.source or t.source not in seen]
    return existing + added, len(added)
