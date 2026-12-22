"""Transactions that don't fit with the others: a price far from the security's other prices around that date, information
the same broker gives for its other transactions, or a vest missing from the usual dates. Hints to check, never changes."""
from __future__ import annotations

import re
from collections import defaultdict
from dataclasses import dataclass
from datetime import date, timedelta
from decimal import Decimal

from .fx import FxError
from .importers import splits
from .models import Kind, Txn

PRICED = (Kind.BUY, Kind.SELL, Kind.VEST, Kind.ESPP, Kind.DRIP)
NAMES = {Kind.BUY: "purchase", Kind.SELL: "sale", Kind.VEST: "vest", Kind.ESPP: "ESPP purchase", Kind.DRIP: "reinvested dividend"}
# How far apart two prices of a security can be: (days between them, highest price / lowest price). Wide on purpose:
# shares can move 25% in a day after quarterly results, and double in a few months.
PRICE_STEPS = ((0, Decimal("1.25")), (7, Decimal("1.5")), (45, Decimal("1.8")), (200, Decimal(3)))
HAND_RATE = Decimal("0.05")             # a typed exchange rate this far from the Bank of Canada's
# Usual vest days of plans we know: (month, day) of the RSU vests, and the months that are also ESPP purchases.
PLAN_DATES = {"AVGO": ([(3, 15), (6, 15), (9, 15), (12, 15)], (3, 9))}


@dataclass
class Odd:
    key: str                    # remembered when the person says it's correct; changes with the values it's about
    title: str
    detail: str
    day: date
    symbol: str
    txn: Txn | None = None      # None: a transaction that's missing


def day_text(d: date) -> str:
    return f"{d:%b} {d.day}, {d.year}"


def _money(t: Txn, v: Decimal) -> str:
    return f"{'C$' if t.currency == 'CAD' else 'US$' if t.currency == 'USD' else t.currency + ' '}{v:,.2f}"


# The largest normal ratio between two prices, by the days between them.
_LIMITS = [next(r for d, r in PRICE_STEPS if days <= d) for days in range(PRICE_STEPS[-1][0] + 1)]


def odd_prices(txns: list[Txn], new: set[str]) -> list[Odd]:
    """Prices that disagree with most of the security's other prices around the same date, at any broker. When only two
    prices disagree, the one being imported (new), else the later one, is shown."""
    unconverted = {id(t) for _, rows, _ in splits.split_mix(txns) for t in rows}     # these have their own message
    by = defaultdict(list)
    for t in txns:
        if t.kind in PRICED and t.price > 0 and id(t) not in unconverted and not (t.kind == Kind.ESPP and t.fmv is None):
            by[(t.symbol, t.currency)].append(t)
    ratios = defaultdict(list)
    for t in txns:
        if t.kind == Kind.SPLIT and t.qty > 0:
            ratios[t.symbol].append((t.date, t.qty))
    out = []
    for (sym, _), rows in by.items():
        points = defaultdict(list)          # a vest's grants on one day at one price count as one price
        for t in rows:
            price = t.price
            for when, ratio in ratios[sym]:
                if t.date < when and not splits.already_converted(t):
                    price /= ratio
            points[(t.date, price, t.kind)].append(t)
        pts = sorted(points, key=lambda p: (p[0], p[1]))
        days, prices = [p[0].toordinal() for p in pts], [p[1] for p in pts]
        clash, near = {}, defaultdict(set)      # the places in pts, not the points: every pair of close dates is compared
        for i, price in enumerate(prices):
            for j in range(i + 1, len(pts)):
                apart = days[j] - days[i]
                if apart >= len(_LIMITS):
                    break
                near[i].add(j)
                near[j].add(i)
                other = prices[j]
                if (price / other if price > other else other / price) > _LIMITS[apart]:
                    clash.setdefault(i, set()).add(j)
                    clash.setdefault(j, set()).add(i)
        while any(clash.values()):
            worst = max(clash, key=lambda k: (len(clash[k]) / len(near[k]) if clash[k] else -1, len(clash[k]),
                                              any(t.source in new for t in points[pts[k]]), days[k]))
            against = sorted(near[worst], key=lambda k: (abs(days[k] - days[worst]), k))[:3]
            for t in points[pts[worst]]:
                usual = sorted(prices[k] for k in against)[len(against) // 2] * t.price / prices[worst]
                hint = (" If this is the discounted price you paid, use the market value on the purchase date."
                        if t.kind == Kind.ESPP and t.price < usual else "")
                out.append(Odd(f"price|{t.source}|{t.price.normalize():f}|{t.currency}",
                               f"{sym}: price of the {day_text(t.date)} {NAMES[t.kind]} looks odd",
                               f"It's {_money(t, t.price)}, but {sym} was about {_money(t, usual)} around that date in your "
                               f"other transactions.{hint}", t.date, sym, t))
            for k in near.pop(worst):
                near[k].discard(worst)
                if k in clash:
                    clash[k].discard(worst)
            clash.pop(worst)
    return out


_TAXED = re.compile(r"([\d,.]+) (?:withheld|netted) for tax|([\d,.]+) sold to cover")
_RELEASED = re.compile(r"([\d,.]+) released, ([\d,.]+) received after tax")


def tax_shares(t: Txn) -> Decimal | None:
    """Shares of a vest withheld or sold for tax. None when the record doesn't say."""
    if t.sell_to_cover_qty > 0:
        return t.sell_to_cover_qty
    num = lambda s: Decimal(s.replace(",", "").rstrip(".") or 0)
    if m := _TAXED.search(t.note or ""):
        return num(m.group(1) or m.group(2))
    if m := _RELEASED.search(t.note or ""):
        return num(m.group(1)) - num(m.group(2))
    return None


def missing_information(txns: list[Txn], fx) -> list[Odd]:
    out = []
    vests = defaultdict(list)
    for t in txns:
        if t.kind == Kind.VEST and "net shares" not in (t.note or ""):       # (E*TRADE's history gives only net shares)
            vests[t.account].append(t)
    for account, rows in vests.items():
        with_tax = [t for t in rows if (tax_shares(t) or 0) > 0]
        if len(with_tax) < 3 or len(with_tax) < 0.75 * len(rows):
            continue
        for t in rows:
            if not (tax_shares(t) or 0) > 0:
                out.append(Odd(f"tax|{t.source}|{t.qty.normalize():f}",
                               f"{t.symbol}: no shares withheld for tax on the {day_text(t.date)} vest",
                               f"Your other {len(with_tax)} vests{f' in {account}' if account else ''} have shares withheld or sold "
                               f"for tax, but this one of {t.qty.normalize():f} shares doesn't. Check that only the shares you "
                               "received are counted.", t.date, t.symbol, t))
    money = defaultdict(list)
    for t in txns:
        if t.kind in PRICED and t.price > 0:
            money[(t.symbol, t.account)].append(t)
    for (sym, account), rows in money.items():
        for t in rows:
            others = [x for x in rows if x is not t]
            if len(others) >= 5 and all(x.currency != t.currency for x in others) and len({x.currency for x in others}) == 1:
                out.append(Odd(f"currency|{t.source}|{t.currency}",
                               f"{sym}: the {day_text(t.date)} {NAMES[t.kind]} is in {t.currency}",
                               f"Your other {len(others)} {sym} transactions{f' in {account}' if account else ''} are in "
                               f"{others[0].currency}. A wrong currency changes its value in Canadian dollars.",
                               t.date, sym, t))
    typed = [t for t in txns if t.fx is not None]
    for cur in {t.currency for t in typed} - {"CAD"}:           # one download for all of them
        days = [t.date for t in typed if t.currency == cur]
        try:
            fx.prefetch(cur, min(days), max(days))
        except FxError:
            pass
    for t in typed:
        if t.currency == "CAD" or t.fx <= 0 or t.kind in (Kind.TRANSFER, Kind.SPLIT):
            continue
        try:
            bank = fx.rate(t.currency, t.date)
        except (FxError, KeyError):
            continue
        if abs(t.fx - bank) / bank > HAND_RATE:
            out.append(Odd(f"fx|{t.source}|{t.fx.normalize():f}",
                           f"{t.symbol}: exchange rate of the {day_text(t.date)} transaction looks odd",
                           f"It uses {t.fx.normalize():f}, but the Bank of Canada's rate was {bank:.4f}. Clear the rate to use "
                           "the Bank of Canada's.", t.date, t.symbol, t))
    return out


def plan_day(symbol: str, year: int, month: int) -> date:
    """The plan's vest day of that month; on a weekend, the Friday before."""
    day = next(d for m, d in PLAN_DATES[symbol][0] if m == month)
    d = date(year, month, day)
    return d - timedelta(days=max(0, d.weekday() - 4))


def missing_vests(txns: list[Txn]) -> list[Odd]:
    """Usual vest or ESPP dates with nothing recorded, although the dates just before and after have something. Never
    after the last one: the person may have left the plan."""
    out = []
    for sym in sorted({t.symbol for t in txns if t.kind in (Kind.VEST, Kind.ESPP)}):
        mine = [t for t in txns if t.symbol == sym]
        opened = max((t.date for t in mine if t.kind == Kind.OPENING), default=date.min)
        any_kind = {t.date for t in mine if t.kind in (Kind.VEST, Kind.ESPP, Kind.BUY)}   # (AdjustedCostBase.ca: vest = buy)
        for kind in (Kind.VEST, Kind.ESPP):
            days = sorted({t.date for t in mine if t.kind == kind})
            if len(days) < 2:
                continue
            if sym in PLAN_DATES:
                months = [m for m, _ in PLAN_DATES[sym][0]] if kind == Kind.VEST else list(PLAN_DATES[sym][1])
                slots = [plan_day(sym, y, m) for y in range(days[0].year, days[-1].year + 1) for m in sorted(months)]
                has = [any(abs((d - s).days) <= 10 for d in days) for s in slots]
                gaps = [s for i, s in enumerate(slots) if 0 < i < len(slots) - 1 and not has[i] and has[i - 1] and has[i + 1]]
                # a month without a vest year after year isn't one of this person's dates
                seen = {s.month for s, h in zip(slots, has) if h}
                gaps = [s for s in gaps if s.month in seen or sum(g.month == s.month for g in gaps) == 1]
            else:
                steps = [(b - a).days for a, b in zip(days, days[1:])]
                usual = sorted(steps)[len(steps) // 2]
                regular = [x for x in steps if abs(x - usual) <= max(5, usual * 0.15)]
                if len(steps) < 4 or usual < 25 or len(regular) < 0.7 * len(steps):
                    continue
                gaps = [a + timedelta(days=usual) for a, x in zip(days, steps) if abs(x - 2 * usual) <= max(10, usual * 0.3)]
            what = "vest" if kind == Kind.VEST else "ESPP purchase"
            for s in gaps:
                if s <= opened or any(abs((d - s).days) <= 10 for d in any_kind):
                    continue
                usual_day = s
                if sym in PLAN_DATES:                   # the date people know, not the Friday before
                    usual_day = date(s.year, s.month, dict(PLAN_DATES[sym][0])[s.month])
                out.append(Odd(f"gap|{sym}|{kind.value}|{s}", f"{sym}: no {what} around {day_text(usual_day)}",
                               f"You have one on the usual dates before and after. If you had a {what} then, import the file "
                               "that covers it: without it your ACB is wrong.", s, sym))
    return out


def find(txns: list[Txn], fx, new: list[Txn] = (), ok: set[str] = frozenset()) -> list[Odd]:
    """Everything odd, oldest first, except what the person said is correct. new: rows being imported; then only those
    are reported, compared with the transactions already in."""
    fresh = {t.source for t in new}
    every = [t for t in txns if t.source not in fresh] + list(new)
    found = odd_prices(every, fresh) + missing_information(every, fx)
    found = [o for o in found if o.txn.source in fresh] if new else found + missing_vests(every)
    return sorted((o for o in found if o.key not in ok), key=lambda o: (o.day, o.symbol))
