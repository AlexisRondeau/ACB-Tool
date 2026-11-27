"""Dividend income and foreign tax withheld, per tax year, in CAD (payment-date FX)."""
from __future__ import annotations

from collections import defaultdict
from dataclasses import dataclass
from decimal import Decimal

from .fx import FxProvider
from .models import ZERO, Kind, Txn


@dataclass
class IncomeLine:
    symbol: str
    dividend_type: str
    gross_cad: Decimal = ZERO
    withheld_cad: Decimal = ZERO
    gross_orig: Decimal = ZERO
    currency: str = "CAD"


def dividend_type(t: Txn) -> str:
    if t.dividend_type:
        return t.dividend_type
    return "eligible" if t.currency == "CAD" else "foreign"


def summarize(txns: list[Txn], fx: FxProvider, year: int) -> list[IncomeLine]:
    lines: dict[tuple[str, str], IncomeLine] = {}
    # Withholding rows have no type of their own; attribute them to the symbol's dividend type.
    types_by_symbol: dict[str, str] = defaultdict(lambda: "foreign")
    for t in txns:
        if t.kind == Kind.DIVIDEND:
            types_by_symbol[t.symbol] = dividend_type(t)
    for t in txns:
        if t.date.year != year or t.kind not in (Kind.DIVIDEND, Kind.WITHHOLDING):
            continue
        typ = dividend_type(t) if t.kind == Kind.DIVIDEND else types_by_symbol[t.symbol]
        line = lines.setdefault((t.symbol, typ), IncomeLine(t.symbol, typ, currency=t.currency))
        rate = t.fx if t.fx is not None else fx.rate(t.currency, t.date)
        if t.kind == Kind.DIVIDEND:
            line.gross_cad += t.amount * rate
            line.gross_orig += t.amount
        else:
            line.withheld_cad += t.amount * rate
    return sorted(lines.values(), key=lambda l: (l.dividend_type, l.symbol))
