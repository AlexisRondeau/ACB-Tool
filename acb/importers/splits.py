"""Known stock splits, used to put broker rows on one split-adjusted basis.

Schwab's Equity Award Center export restates history after a split (quantities x ratio, prices / ratio).
The brokerage export does not: rows before the split keep the original quantities and prices, and a
"Stock Split" row adds the new shares. Mixing both would count shares at two different scales, so
brokerage rows dated before a known split are restated the same way, and the split row is skipped.
The total cost of each trade (quantity x price) is unchanged, so ACB is unaffected.
"""
from __future__ import annotations

from datetime import date
from decimal import Decimal

from ..models import Kind, Txn

# symbol -> [(first trading day on the new basis, new shares per old share)]
KNOWN: dict[str, list[tuple[date, Decimal]]] = {
    "AVGO": [(date(2024, 7, 15), Decimal(10))],
    "NVDA": [(date(2021, 7, 20), Decimal(4)), (date(2024, 6, 10), Decimal(10))],
    "AAPL": [(date(2020, 8, 31), Decimal(4))],
    "TSLA": [(date(2020, 8, 31), Decimal(5)), (date(2022, 8, 25), Decimal(3))],
    "AMZN": [(date(2022, 6, 6), Decimal(20))],
    "GOOGL": [(date(2022, 7, 18), Decimal(20))],
    "GOOG": [(date(2022, 7, 18), Decimal(20))],
    "WMT": [(date(2024, 2, 26), Decimal(3))],
}
RESTATED = (Kind.BUY, Kind.SELL, Kind.DRIP, Kind.TRANSFER)


def factor(symbol: str, day: date) -> Decimal:
    """How many of today's shares one share held on `day` has become."""
    f = Decimal(1)
    for when, ratio in KNOWN.get(symbol, []):
        if day < when:
            f *= ratio
    return f


def restate(t: Txn) -> Txn:
    """Put a pre-split trade on today's basis (same total cost, more shares at a lower price)."""
    f = factor(t.symbol, t.date)
    if f == 1 or t.kind not in RESTATED:
        return t
    t.note = (t.note + " | " if t.note else "") + \
        f"split-adjusted x{f.normalize():f} (broker shows {t.qty.normalize():f}" + \
        (f" @ {t.price.normalize():f})" if t.price else ")")
    t.qty, t.price = t.qty * f, t.price / f
    return t


def broker_qty(symbol: str, day: date, qty: Decimal) -> Decimal | None:
    """The share count the broker showed on `day`, before the later split(s): None when no split came after."""
    f = factor(symbol, day)
    return None if f == 1 or not qty else qty / f


def splits_in(symbol: str, start: date, end: date) -> list[tuple[date, Decimal]]:
    """Known splits of the security between two days (first day on the new basis, ratio)."""
    return [(when, ratio) for when, ratio in KNOWN.get(symbol, []) if start < when <= end]


def is_known_split(symbol: str, day: date, window_days: int = 10) -> bool:
    return any(abs((day - when).days) <= window_days for when, _ in KNOWN.get(symbol, []))
