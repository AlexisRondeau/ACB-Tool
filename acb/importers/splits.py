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
RESTATED = (Kind.BUY, Kind.SELL, Kind.DRIP, Kind.TRANSFER, Kind.VEST, Kind.ESPP)
ADJUSTED = "split-adjusted x"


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
        f"{ADJUSTED}{f.normalize():f} (broker shows {t.qty.normalize():f}" + \
        (f" @ {t.price.normalize():f})" if t.price else ")")
    t.qty, t.price = t.qty * f, t.price / f
    return t


def restate_all(txns: list[Txn]) -> tuple[int, list[Txn]]:
    """Put the US-dollar rows of a file that lists trades as they were on the day on today's basis. Returns how many,
    and the rows left as they are because they're in Canadian dollars: a Canadian depositary receipt (CDR) has the
    US stock's ticker but doesn't split with it."""
    early = [t for t in txns if t.kind in RESTATED and factor(t.symbol, t.date) != 1]
    usd = [restate(t) for t in early if t.currency == "USD"]
    return len(usd), [t for t in early if t.currency != "USD"]


def notes_for(n: int, cad: list[Txn]) -> list[str]:
    """What restate_all did, for the import review."""
    out = []
    if n:
        out.append(f"{n} row(s) dated before a stock split were converted to today's shares (shares x ratio, price / "
                   "ratio), like your other files. Total amounts and ACB are unchanged, and you don't need to add the "
                   "split.")
    if cad:
        out.append(f"{len(cad)} {', '.join(sorted({t.symbol for t in cad}))} row(s) in Canadian dollars are dated before "
                   "that stock's split and were left as they are: a Canadian depositary receipt (CDR) doesn't split "
                   "with the US stock. If they are the US shares, multiply the shares and divide the price by the "
                   "split's ratio.")
    return out


OLD_BASIS = ("questrade:", "td:", "etrade:")     # files that list shares as they were on the day
KEPT = "split-adjusted already (confirmed)"


def old_basis(txns: list[Txn]) -> list[Txn]:
    """Rows imported before the app converted them: dated before a known split and still counted in the old shares."""
    out = []
    for t in txns:
        if (t.currency != "USD" or t.kind not in RESTATED or t.kind == Kind.TRANSFER or factor(t.symbol, t.date) == 1
                or not t.source.startswith(OLD_BASIS) or "split-adjusted" in (t.note or "")):
            continue
        if t.source.startswith("etrade:") and not (t.symbol == "AVGO" and t.kind in (Kind.VEST, Kind.ESPP)
                                                   and not 0 < t.price < 400):
            continue                           # (E*TRADE sales were always converted; under US$400 it's today's basis)
        out.append(t)
    return out


def split_mix(txns: list[Txn]) -> list[tuple[str, list[Txn], list[Txn]]]:
    """Securities whose rows mix shares from before and after a known split: (symbol, rows still in the old shares,
    Split rows to remove). Old shares with a Split row and nothing converted add up, so they're left alone."""
    old: dict[str, list[Txn]] = {}
    for t in old_basis(txns):
        old.setdefault(t.symbol, []).append(t)
    out = []
    for sym, rows in sorted(old.items()):
        split = [t for t in txns if t.kind == Kind.SPLIT and t.symbol == sym and is_known_split(sym, t.date)]
        if not split or any(already_converted(t) for t in txns if t.symbol == sym):
            out.append((sym, rows, split))
    return out


def already_converted(t: Txn) -> bool:
    """A row dated before a known split whose shares are already today's (Schwab restates them, the app converts the
    others)."""
    return factor(t.symbol, t.date) != 1 and t.kind in RESTATED and t.kind != Kind.TRANSFER and (
        "split-adjusted" in (t.note or "") or t.source.startswith(("schwab-", "fidelity:")))


def broker_qty(symbol: str, day: date, qty: Decimal) -> Decimal | None:
    """The share count the broker showed on `day`, before the later split(s): None when no split came after."""
    f = factor(symbol, day)
    return None if f == 1 or not qty else qty / f


def splits_in(symbol: str, start: date, end: date) -> list[tuple[date, Decimal]]:
    """Known splits of the security between two days (first day on the new basis, ratio)."""
    return [(when, ratio) for when, ratio in KNOWN.get(symbol, []) if start < when <= end]


def is_known_split(symbol: str, day: date, window_days: int = 10) -> bool:
    return any(abs((day - when).days) <= window_days for when, _ in KNOWN.get(symbol, []))
