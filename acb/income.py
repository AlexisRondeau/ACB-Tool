"""Dividend income and foreign tax withheld, per tax year, in CAD (payment-date FX)."""
from __future__ import annotations

from dataclasses import dataclass
from datetime import date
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


MERGER = date(2023, 11, 22)             # Broadcom bought VMware


def merger_tax(t: Txn) -> bool:
    """US tax withheld on the cash of the VMware merger. E*TRADE treated that cash as a dividend for US tax; in Canada it's
    sale proceeds, so this tax isn't tax on a dividend. (VMware paid no dividend after its last one, in 2021.)"""
    return t.kind == Kind.WITHHOLDING and t.symbol == "VMW" and t.date >= MERGER


def summarize_merger_tax(txns: list[Txn], fx: FxProvider, year: int) -> dict | None:
    """The year's US tax on the VMware merger cash (less any refund recorded): {"usd", "cad", "etrade"}, or None."""
    found = [t for t in txns if merger_tax(t) and t.date.year == year]
    if not found:
        return None
    return {"usd": sum((t.amount for t in found), ZERO), "currency": found[0].currency,
            "cad": sum((t.amount * (t.fx if t.fx is not None else fx.rate(t.currency, t.date)) for t in found), ZERO),
            "broker": "E*TRADE" if any("E*TRADE" in t.account for t in found) else "Your broker"}


def summarize(txns: list[Txn], fx: FxProvider, year: int) -> list[IncomeLine]:
    lines: dict[tuple[str, str, str], IncomeLine] = {}
    # A Canadian company never has foreign tax withheld: with it, or another dividend marked foreign, the company is
    # foreign and its dividends don't get the Canadian dividend tax credit, even paid in Canadian dollars.
    abroad = {t.symbol for t in txns if (t.kind == Kind.WITHHOLDING and t.amount > 0)
              or (t.kind == Kind.DIVIDEND and t.dividend_type == "foreign")}
    for t in txns:
        if t.date.year != year or t.kind not in (Kind.DIVIDEND, Kind.WITHHOLDING) or merger_tax(t):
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
