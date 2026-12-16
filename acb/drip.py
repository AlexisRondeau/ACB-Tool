"""Dividend reinvestment (DRIP) plans per security, with the dates they were turned on or off.

A plan is a list of changes, oldest first: [{"from": "2021-03-15", "on": True}, {"from": "2024-06-10", "on": False}].
Before the first change the plan is unknown, so nothing is checked. The plan never changes the calculations:
imported reinvestments (DRIP rows) are what count. It lets the app point out where the two disagree (a dividend
that should have been reinvested but has no DRIP row, or a DRIP row while the plan says off) and warn about
reinvestments that would make a loss superficial.
"""
from __future__ import annotations

from datetime import date, timedelta

from .models import Kind, Txn

# Brokers buy the DRIP shares on the payment date or a few business days later.
BEFORE, AFTER = timedelta(days=3), timedelta(days=10)


def state_on(changes: list[dict], d: date) -> bool | None:
    """True/False if the plan says DRIP was on/off on day d, None before the first recorded change."""
    state = None
    for c in sorted(changes, key=lambda c: c["from"]):
        if c["from"] <= d.isoformat():
            state = bool(c["on"])
    return state


def normalize(changes: list[dict]) -> list[dict]:
    """Oldest first, one change per day, and only real changes (on, on -> on)."""
    by_day = {c["from"]: bool(c["on"]) for c in changes}
    out, last = [], None
    for day in sorted(by_day):
        if by_day[day] != last:
            out.append({"from": day, "on": by_day[day]})
            last = by_day[day]
    return out


def _dividends(txns: list[Txn], symbol: str) -> list[Txn]:
    return sorted((t for t in txns if t.symbol == symbol and t.kind == Kind.DIVIDEND and t.amount > 0),
                  key=lambda t: t.date)


def _drips(txns: list[Txn], symbol: str) -> list[Txn]:
    return sorted((t for t in txns if t.symbol == symbol and t.kind == Kind.DRIP and t.qty > 0), key=lambda t: t.date)


def _reinvested(div: Txn, drips: list[Txn]) -> bool:
    return any(div.date - BEFORE <= r.date <= div.date + AFTER for r in drips)


def _matches_a_dividend(r: Txn, divs: list[Txn]) -> bool:
    return any(d.date - BEFORE <= r.date <= d.date + AFTER for d in divs)


def infer(txns: list[Txn], symbol: str) -> list[dict]:
    """The plan your history shows: on from the first reinvested dividend, off from the first one paid in cash, etc."""
    divs, drips = _dividends(txns, symbol), _drips(txns, symbol)
    seen = [(d.date, _reinvested(d, drips)) for d in divs]
    seen += [(r.date, True) for r in drips if not _matches_a_dividend(r, divs)]
    return normalize([{"from": d.isoformat(), "on": on} for d, on in sorted(seen)])


def mismatches(txns: list[Txn], symbol: str, changes: list[dict], today: date) -> dict:
    """Where the imported history disagrees with the plan.
    missing:    dividends paid while DRIP was on, with no reinvestment (shares and ACB too low)
    unexpected: reinvestments while DRIP was off (the plan is probably out of date)"""
    divs, drips = _dividends(txns, symbol), _drips(txns, symbol)
    missing = [d for d in divs if state_on(changes, d.date) is True and d.date + AFTER < today
               and not _reinvested(d, drips)]
    unexpected = [r for r in drips if state_on(changes, r.date) is False]
    return {"missing": missing, "unexpected": unexpected}


def describe(changes: list[dict]) -> str:
    return " · ".join(f"{'On' if c['on'] else 'Off'} from {c['from']}" for c in changes) or "Not set"
