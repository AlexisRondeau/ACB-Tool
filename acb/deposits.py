"""Schwab "Stock Plan Activity": shares moved from the Equity Awards account to the Individual (brokerage) account
after a vest or an ESPP purchase. They change nothing in the ACB (TRANSFER), but they show what really arrived, so
they're shown with the vest or purchase they come from, and used to check it."""
from __future__ import annotations

from datetime import date, timedelta
from decimal import Decimal

from .dedupe import received
from .models import Kind, Txn

DAYS = 5
EAC_PREFIX = "schwab-eac:"
BROKERAGE_PREFIX = "schwab-brk:"
# Plans whose move from Fidelity to Schwab is known: the last vest day at Fidelity. Later vests are only at Schwab.
LAST_AT_FIDELITY = {"AVGO": date(2025, 3, 15)}


def is_deposit(t: Txn) -> bool:
    return t.kind == Kind.TRANSFER and t.qty > 0 and "Equity Award" in (t.note or "")


def match(txns: list[Txn]) -> tuple[dict[tuple[str, date], list[Txn]], dict[str, Txn]]:
    """({(symbol, vest day): its deposits}, {ESPP purchase source: its deposit}). An ESPP purchase takes the deposit
    of exactly its shares within 5 days; the other deposits go to the latest vest day up to 5 days before them."""
    deps = sorted((t for t in txns if is_deposit(t)), key=lambda t: t.date)
    claimed: set[str] = set()
    espp: dict[str, Txn] = {}
    for p in sorted((t for t in txns if t.kind == Kind.ESPP), key=lambda t: t.date):
        d = next((x for x in deps if x.source not in claimed and x.symbol == p.symbol and x.qty == p.qty
                  and timedelta(0) <= x.date - p.date <= timedelta(days=DAYS)), None)
        if d is not None:
            claimed.add(d.source)
            espp[p.source] = d
    days = sorted({(t.symbol, t.date) for t in txns if t.kind == Kind.VEST}, key=lambda k: k[1], reverse=True)
    vests: dict[tuple[str, date], list[Txn]] = {}
    for x in deps:
        if x.source in claimed:
            continue
        k = next((k for k in days if k[0] == x.symbol and timedelta(0) <= x.date - k[1] <= timedelta(days=DAYS)), None)
        if k is not None:
            claimed.add(x.source)
            vests.setdefault(k, []).append(x)
    return vests, espp


def from_before_schwab(txns: list[Txn]) -> list[Txn] | None:
    """Schwab Equity Awards vests that happened before the plan moved to Schwab (its copy of another broker's history): up to
    the plan's last vest at Fidelity when it's known, else those before the first deposit to the Individual account. None when
    neither is known: they can't be told apart."""
    first = min((t.date for t in txns if is_deposit(t)), default=None)
    vests = [t for t in txns if t.kind == Kind.VEST and t.source.startswith(EAC_PREFIX)]
    if first is None and not any(t.symbol in LAST_AT_FIDELITY for t in vests):
        return None
    return [t for t in vests if (t.date <= LAST_AT_FIDELITY[t.symbol] + timedelta(days=DAYS) if t.symbol in LAST_AT_FIDELITY
                                 else first is not None and t.date < first - timedelta(days=DAYS))]


def etrade_until(txns: list[Txn]) -> date:
    """The day up to which vests happened at E*TRADE (the last one there, plus a few days)."""
    last = max((t.date for t in txns if t.kind in (Kind.VEST, Kind.ESPP) and t.source.startswith("etrade:")), default=None)
    return last + timedelta(days=DAYS) if last else date.min


def happened_at_fidelity(vests: list[Txn], txns: list[Txn]) -> list[Txn]:
    """The Schwab Equity Awards vests that Fidelity's own files should have, for someone with RSU vests from Fidelity's files
    in `txns`: up to the plan's last vest at Fidelity when it's known. Else, those before the first deposit to the Individual
    account and not after the last RSU vest of the Fidelity files. Both, because an Individual file that starts too late would
    make Schwab's own vests look like Fidelity's. (Not ESPP purchases: they may have gone on at Fidelity after the move.)"""
    first = min((t.date for t in txns if is_deposit(t)), default=None)
    last = {}
    for t in txns:
        if t.kind == Kind.VEST and t.source.startswith("fidelity:"):
            last[t.symbol] = max(t.date, last.get(t.symbol, t.date))
    days, start = timedelta(days=DAYS), etrade_until(txns)
    def theirs(t: Txn) -> bool:
        if t.symbol in LAST_AT_FIDELITY:
            return t.date <= LAST_AT_FIDELITY[t.symbol] + days
        return first is not None and t.date < first - days and t.date <= last[t.symbol] + days
    return [t for t in vests if t.kind == Kind.VEST and t.source.startswith(EAC_PREFIX) and t.symbol in last and t.date > start
            and theirs(t)]


def deposited_text(deps: list[Txn]) -> str:
    """"46 deposited to Schwab Individual on Dec 16"."""
    if not deps:
        return ""
    q = sum((d.qty for d in deps), Decimal(0))
    first = min(d.date for d in deps)
    acct = deps[0].account or "your brokerage account"
    return f"{q.normalize():f} deposited to {acct} on {first:%b} {first.day}"


def unmatched_vests(txns: list[Txn]) -> list[tuple[str, date, Decimal, Decimal]]:
    """Schwab Equity Awards vest days whose shares received don't match what arrived in the Individual account:
    (symbol, day, shares kept, shares deposited). With sell-to-cover Schwab deposits all the shares vested and sells
    the tax part from the Individual account, so either count is right. Only days the Individual history covers are
    checked."""
    brk = [t.date for t in txns if t.source.startswith(BROKERAGE_PREFIX)]
    first = min((t.date for t in txns if is_deposit(t)), default=None)
    if not brk or first is None:
        return []
    start, end = first - timedelta(days=DAYS), max(brk) - timedelta(days=DAYS)
    vests, _ = match(txns)
    days: dict[tuple[str, date], list[Decimal]] = {}
    for t in txns:
        if t.kind == Kind.VEST and t.source.startswith(EAC_PREFIX) and start <= t.date <= end:
            net_gross = days.setdefault((t.symbol, t.date), [Decimal(0), Decimal(0)])
            net_gross[0] += received(t)
            net_gross[1] += t.qty
    out = []
    for (sym, d), (net, gross) in sorted(days.items(), key=lambda kv: kv[0][1]):
        dep = sum((x.qty for x in vests.get((sym, d), [])), Decimal(0))
        if not dep and any(t.kind == Kind.SELL and t.symbol == sym and t.date >= d and t.source.startswith(EAC_PREFIX)
                           for t in txns):
            continue                               # sold directly from Equity Awards, so never deposited
        if net > 0 and dep not in (net, gross):    # sell-to-cover: all shares are deposited, the tax part sold there
            out.append((sym, d, net, dep))
    return out
