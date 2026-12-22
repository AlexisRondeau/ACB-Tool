"""Dividend income and foreign tax withheld, per tax year, in CAD (payment-date FX)."""
from __future__ import annotations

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
    lines: dict[tuple[str, str, str], IncomeLine] = {}
    # A Canadian company never has foreign tax withheld: with it, or another dividend marked foreign, the company is
    # foreign and its dividends don't get the Canadian dividend tax credit, even paid in Canadian dollars.
    abroad = {t.symbol for t in txns if (t.kind == Kind.WITHHOLDING and t.amount > 0)
              or (t.kind == Kind.DIVIDEND and t.dividend_type == "foreign")}
    for t in txns:
        if t.date.year != year or t.kind not in (Kind.DIVIDEND, Kind.WITHHOLDING):
            continue
        typ = "foreign" if t.kind == Kind.WITHHOLDING or (t.symbol in abroad and not t.dividend_type) else dividend_type(t)
        line = lines.setdefault((t.symbol, typ, t.currency), IncomeLine(t.symbol, typ, currency=t.currency))
        rate = t.fx if t.fx is not None else fx.rate(t.currency, t.date)
        if t.kind == Kind.DIVIDEND:
            line.gross_cad += t.amount * rate
            line.gross_orig += t.amount
        else:
            line.withheld_cad += t.amount * rate
    return sorted(lines.values(), key=lambda l: (l.dividend_type, l.symbol, l.currency))
