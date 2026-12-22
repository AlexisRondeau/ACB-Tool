"""ACB engine: average-cost pooling per security, in CAD.

Rules implemented (see SPEC.md §2):
- Pooled average cost across all of the taxpayer's non-registered accounts.
- Each transaction converted to CAD at its own date's FX rate.
- Superficial loss (s.54): denied = loss x min(S, P, B) / S, added to the pool's ACB. Loss sales of one day count as
  one sale (S = all their shares), so the result doesn't depend on how the broker filled the order.
- Optional s.47(3) designation for sell-to-cover shares sold within 30 days of vesting.
- ROC lowers ACB; any excess below zero becomes an immediate capital gain.
- Splits change share count only.
"""
from __future__ import annotations

import re
from collections import defaultdict
from itertools import combinations
from dataclasses import dataclass, field
from datetime import date, timedelta
from decimal import Decimal

from .fx import FxError, FxProvider
from .models import ZERO, Disposition, Kind, LedgerRow, Txn

EPS = Decimal("0.000001")
WINDOW = timedelta(days=30)
T1_START = date(2024, 5, 28)  # North American markets moved from T+2 to T+1

# Same-day processing order: corporate actions, then acquisitions, then dispositions.
ORDER = {
    Kind.OPENING: 0, Kind.SPLIT: 1,
    Kind.BUY: 2, Kind.VEST: 2, Kind.ESPP: 2, Kind.DRIP: 2,
    Kind.ROC: 3, Kind.RCGD: 3,
    Kind.SELL: 4,
    Kind.DIVIDEND: 5, Kind.WITHHOLDING: 5, Kind.TRANSFER: 5,
}


@dataclass
class Options:
    superficial_loss: bool = True
    designate_47_3: bool = False
    today: date = field(default_factory=date.today)
    fx_settlement: bool = False      # convert purchases and sales at the settlement-date rate instead of trade date


CASH_IN_LIEU = "[cash in lieu of a fractional share]"


def fx_date(t: Txn, settlement: bool = False) -> date:
    """Date whose Bank of Canada rate converts this transaction. Only market trades (BUY/SELL) settle later;
    vests, ESPP purchases, DRIP and dividends always use their own date."""
    return settle_date(t.date) if settlement and t.kind in (Kind.BUY, Kind.SELL) else t.date


@dataclass
class SecurityResult:
    symbol: str
    ledger: list[LedgerRow] = field(default_factory=list)
    dispositions: list[Disposition] = field(default_factory=list)
    warnings: list[str] = field(default_factory=list)
    shares: Decimal = ZERO
    acb: Decimal = ZERO
    missing_shares: Decimal = ZERO          # sold beyond recorded holdings (history is incomplete)
    first_missing: date | None = None       # first sale that exceeded holdings

    @property
    def net_shares(self) -> Decimal:
        """Recorded shares minus shares sold without a known purchase: negative when history is missing."""
        return self.shares - self.missing_shares

    @property
    def acb_per_share(self) -> Decimal:
        return self.acb / self.shares if self.shares else ZERO


def settle_date(trade: date) -> date:
    """Business-day settlement (T+1 since 2024-05-28, T+2 before). Holidays are ignored."""
    days = 1 if trade >= T1_START else 2
    d, n = trade, 0
    while n < days:
        d += timedelta(days=1)
        if d.weekday() < 5:
            n += 1
    return d


def link_sell_to_cover(txns: list[Txn], max_days: int = 7) -> list[Txn]:
    """Attach each sell-to-cover VEST to the brokerage SELL(s) of its tax shares a few days later.

    The equity-plan export tells us how many shares were sold at vest; the brokerage export has
    the actual sale. Linking them lets the engine apply the s.47(3) designation to those shares.
    A broker may sell one award in several fills, or several awards in one order: those are matched on their
    totals (awards sold together then share one lot).

    If no matching sale exists (the brokerage export doesn't go back that far, or the plan withheld
    the shares), only the net shares are treated as acquired, which is equivalent to selling the
    withheld shares at the vest FMV with no gain. Returns a list of such fallbacks.
    """
    fallbacks = []
    linked = {s.lot for s in txns if s.kind == Kind.SELL and s.lot}
    sells = sorted((t for t in txns if t.kind == Kind.SELL and not t.lot), key=lambda t: t.date)
    window = timedelta(days=max_days)
    left = []
    for vest in sorted((t for t in txns if t.kind == Kind.VEST and t.sell_to_cover_qty > 0), key=lambda t: t.date):
        if vest.lot and vest.lot in linked:
            continue
        for s in sells:
            if (not s.lot and s.symbol == vest.symbol and s.qty == vest.sell_to_cover_qty
                    and vest.date <= s.date <= vest.date + window):
                s.lot = vest.lot
                break
        else:
            left.append(vest)
    days: dict[tuple[str, date], list[Txn]] = defaultdict(list)
    for vest in left:
        if vest.lot:
            days[(vest.symbol, vest.date)].append(vest)
    done = {id(v) for (sym, day), vests in days.items()
            for v in _link_by_total(vests, [s for s in sells if s.symbol == sym and day <= s.date <= day + window])}
    spare = {id(s): s.qty for s in sells if not s.lot}
    for vest in left:
        if id(vest) in done or _part_of_larger_sale(vest, sells, spare, window):
            continue
        vest.qty -= vest.sell_to_cover_qty
        if _withheld_at_fmv(vest):
            # Schwab reports withheld shares with a "sale price" equal to the vest FMV and no brokerage sale:
            # nothing was sold, so this is expected, not a gap in the history.
            vest.note += f" | {vest.sell_to_cover_qty} sh withheld for tax at FMV (no sale)"
        else:
            vest.note += f" | sell-to-cover sale not found: treated as {vest.sell_to_cover_qty} sh withheld"
            fallbacks.append(vest)
        vest.sell_to_cover_qty = Decimal(0)
    return fallbacks


def _link_by_total(vests: list[Txn], sells: list[Txn]) -> list[Txn]:
    """Link the vests of one day to sales of one later day with the same total: one award sold in several fills, or
    several awards sold in one order (or both). Fewest awards first, then fewest sales. Returns the linked vests."""
    done: list[Txn] = []
    size = 1
    while size <= len(vests) <= 8:
        found = None
        for day in sorted({s.date for s in sells if not s.lot}):
            free = [s for s in sells if not s.lot and s.date == day][:12]
            totals: dict[Decimal, tuple[Txn, ...]] = {}
            for n in range(1, len(free) + 1):
                for c in combinations(free, n):
                    totals.setdefault(sum((s.qty for s in c), ZERO), c)
            found = next(((vs, totals[q]) for vs in combinations(vests, size)
                          if (q := sum((v.sell_to_cover_qty for v in vs), ZERO)) in totals), None)
            if found:
                break
        if not found:
            size += 1
            continue
        vs, ss = found
        lot = vs[0].lot if len(vs) == 1 else "+".join(v.lot.split("@")[0] for v in vs) + f"@{vs[0].date}"
        for t in (*vs, *ss):
            t.lot = lot
        done += vs
        vests = [v for v in vests if not any(v is x for x in vs)]
        size = 1
    return done


def _part_of_larger_sale(vest: Txn, sells: list[Txn], spare: dict[int, Decimal], window: timedelta) -> bool:
    """The tax shares were sold inside a larger order: a sale in the window, at the sale price the vest gives, with
    enough shares left. The sale already counts them, so they aren't taken off the vest as well."""
    m = _STC_PRICE.search(vest.note or "")
    if not m or _withheld_at_fmv(vest):
        return False
    price = Decimal(m.group(1).replace(",", ""))
    same = [s for s in sells if id(s) in spare and s.symbol == vest.symbol
            and vest.date <= s.date <= vest.date + window and abs(s.price - price) <= Decimal("0.01")]
    need = vest.sell_to_cover_qty
    if sum((spare[id(s)] for s in same), ZERO) < need:
        return False
    for s in same:
        used = min(need, spare[id(s)])
        spare[id(s)] -= used
        need -= used
    vest.note += f" | the {vest.sell_to_cover_qty} sh sold to cover are part of a larger sale"
    return True


_STC_PRICE = re.compile(r"sold to cover at \$?([\d,]+(?:\.\d+)?)")


def _withheld_at_fmv(vest: Txn) -> bool:
    m = _STC_PRICE.search(vest.note or "")
    return bool(m) and Decimal(m.group(1).replace(",", "")) == vest.price


def compute(txns: list[Txn], fx: FxProvider, options: Options | None = None,
            errors: list[FxError] | None = None) -> dict[str, SecurityResult]:
    """ACB of every security. A missing exchange rate raises FxError (its .txn is the transaction that needs it);
    with an `errors` list, the error is added to it instead and only that security is left out of the result."""
    options = options or Options()
    by_symbol: dict[str, list[Txn]] = defaultdict(list)
    for t in txns:
        by_symbol[t.symbol].append(t)
    out = {}
    for sym, ts in sorted(by_symbol.items()):
        try:
            out[sym] = _compute_symbol(sym, ts, fx, options)
        except FxError as e:
            if errors is None:
                raise
            errors.append(e)
    return out


@dataclass
class _Sale:
    """One sale while the sales of its day are worked out."""
    txn: Txn
    rate: Decimal
    proceeds: Decimal
    outlays: Decimal
    acb_out: Decimal = ZERO
    raw: Decimal = ZERO
    designated: bool = False
    after: tuple[Decimal, Decimal] = (ZERO, ZERO)      # shares and ACB right after it
    warnings: list[str] = field(default_factory=list)


def _share_delta(t: Txn, before: Decimal) -> Decimal:
    if t.kind in (Kind.OPENING, Kind.BUY, Kind.VEST, Kind.ESPP, Kind.DRIP):
        return t.qty
    if t.kind == Kind.SELL:
        return -t.qty
    if t.kind == Kind.SPLIT:
        return before * (t.qty - 1)
    return ZERO


def _compute_symbol(symbol: str, txns: list[Txn], fx: FxProvider, opt: Options) -> SecurityResult:
    txns = sorted(txns, key=lambda t: (t.date, ORDER[t.kind]))
    res = SecurityResult(symbol)

    # Pass 1: share-count timeline (independent of cost) for the superficial-loss test.
    timeline: list[tuple[date, Decimal]] = []
    q = ZERO
    for t in txns:
        q += _share_delta(t, q)
        timeline.append((t.date, q))

    def held_at(day: date) -> Decimal:
        held = ZERO
        for d, qty in timeline:
            if d > day:
                break
            held = qty
        return max(held, ZERO)

    splits = [t for t in txns if t.kind == Kind.SPLIT and t.qty > 0]

    def in_units_of(day: date, qty: Decimal, other: date) -> Decimal:
        """QTY shares counted on OTHER, in the share units of DAY: a split in between changes the count (a split is
        applied before the day's trades, so a trade on the split day is already in the new units)."""
        for s in splits:
            if other < s.date <= day:
                qty *= s.qty
            elif day < s.date <= other:
                qty /= s.qty
        return qty

    def acquired_between(start: date, end: date, day: date) -> Decimal:
        return sum((in_units_of(day, t.qty, t.date) for t in txns if t.acquires_shares and start <= t.date <= end),
                   ZERO)

    # s.47(3) and s.7(1.31): a sell-to-cover sale can be designated if it is within 30 days of its vest and
    # no other identical share was acquired or disposed of in between. Dates have no times, so trades on the
    # vest or sale day itself can't be placed: other plan vests and their sell-to-cover sales that day are the
    # same payroll event and pass; anything else that day passes with a caution to check the trade times.
    designated_qty: dict[str, Decimal] = {}
    blocked: dict[int, str] = {}    # id(sale) -> why it can't be designated
    caution: dict[int, str] = {}    # id(sale) -> same-day trade to confirm
    lot_vests: dict[str, list[Txn]] = defaultdict(list)     # awards sold in one order share a lot
    for t in txns:
        if t.kind == Kind.VEST and t.lot:
            lot_vests[t.lot].append(t)
    vests = {lot: vs[0] for lot, vs in lot_vests.items()}
    vest_of = {id(s): vests[s.lot] for s in txns if s.kind == Kind.SELL and s.lot in vests}
    plan_lots = set(vests)
    if opt.designate_47_3:
        for s in txns:
            v = vest_of.get(id(s))
            if not v or not v.date <= s.date <= v.date + WINDOW:
                continue
            others = [t for t in txns if t is not s and not (t.kind == Kind.VEST and t.lot == s.lot) and (t.acquires_shares or t.kind == Kind.SELL)
                      and not (t.kind == Kind.SELL and t.lot == s.lot) and v.date <= t.date <= s.date]
            between = [t for t in others if v.date < t.date < s.date]
            if between:
                t = between[0]
                more = f" and {len(between) - 1} more" if len(between) > 1 else ""
                blocked[id(s)] = (f"not designated under s.47(3)/s.7(1.31): {t.kind.value} of {t.qty.normalize():f} "
                                  f"on {t.date}{more}, between the vest on {v.date} and this sale")
                continue
            same_day = [t for t in others if not (t.kind in (Kind.VEST, Kind.ESPP)
                                                 or (t.kind == Kind.SELL and t.lot in plan_lots))]
            if same_day:
                t = same_day[0]
                caution[id(s)] = (f"{t.kind.value} of {t.qty.normalize():f} on {t.date}, the same day as the "
                                  f"{'vest' if t.date == v.date else 'sale'}: the designation needs it to come "
                                  "before the vest or after this sale; check the trade times")
            designated_qty[s.lot] = min(designated_qty.get(s.lot, ZERO) + s.qty,
                                        sum((x.qty for x in lot_vests[s.lot]), ZERO))
    plan_acquisitions = [t for t in txns if t.kind in (Kind.VEST, Kind.ESPP)]

    pool_q, pool_acb = ZERO, ZERO
    lots: dict[str, list[Decimal]] = {}  # lot -> [qty, cost] kept outside the pool
    pending_denied = ZERO

    def row(t, rate, dq, dacb, gain=None, note=""):
        res.ledger.append(LedgerRow(t, rate, dq, pool_q + sum((l[0] for l in lots.values()), ZERO),
                                    dacb, pool_acb + sum((l[1] for l in lots.values()), ZERO), gain, note))

    def rate_of(t: Txn) -> Decimal:
        try:
            return t.fx if t.fx is not None else fx.rate(t.currency, fx_date(t, opt.fx_settlement))
        except FxError as e:
            e.txn = t                       # so the message can point at the transaction to fix
            raise

    def sell(t: Txn) -> _Sale:
        """Take the shares out of the pool (or their designated lot) at their cost, before the superficial-loss rule."""
        nonlocal pool_q, pool_acb
        rate = rate_of(t)
        x = _Sale(t, rate, proceeds=t.qty * t.price * rate, outlays=t.fees * rate)
        lot = lots.get(t.lot)
        if lot and lot[0] + EPS >= t.qty:
            x.designated = True
            x.acb_out = lot[1] * t.qty / lot[0]
            lot[0] -= t.qty
            lot[1] -= x.acb_out
            if lot[0] <= EPS:
                del lots[t.lot]
        else:
            take = t.qty
            if t.qty > pool_q + EPS:
                x.warnings.append(
                    f"Sold {t.qty} but only {pool_q} held in the pool: history before this date is "
                    f"missing. Add an OPENING balance or import older statements.")
                take = pool_q
                res.missing_shares += t.qty - max(pool_q, ZERO)
                res.first_missing = res.first_missing or t.date
            x.acb_out = pool_acb * take / pool_q if pool_q > 0 else ZERO
            pool_q -= take
            pool_acb -= x.acb_out
        x.raw = x.proceeds - x.outlays - x.acb_out
        x.after = (pool_q + sum((l[0] for l in lots.values()), ZERO), pool_acb + sum((l[1] for l in lots.values()), ZERO))
        return x

    def record(x: _Sale, denied: Decimal, added: Decimal) -> None:
        """The sale's disposition and ledger row. `added`: loss denied so far that day, now in the ACB."""
        t, warnings = x.txn, x.warnings
        eligible = any(a.date <= t.date <= a.date + WINDOW for a in plan_acquisitions)
        if id(t) in blocked:
            warnings.append(blocked[id(t)])
        if x.designated and id(t) in caution:
            warnings.append(caution[id(t)])
        v = vest_of.get(id(t))
        disp = Disposition(t.date, settle_date(t.date), symbol, t.qty, x.proceeds, x.outlays, x.acb_out,
                           x.raw, denied, x.designated, eligible, warnings,
                           vest_date=v.date if v else None, blocked_47_3=blocked.get(id(t), ""), source=t.source)
        res.dispositions.append(disp)
        res.warnings.extend(f"{t.date} SELL {t.qty}: {w}" for w in warnings)
        note = "s.47(3)/s.7(1.31) designated" if x.designated else ("s.47(3) blocked: trade in between" if id(t) in blocked else "")
        if denied:
            note = (note + "; " if note else "") + f"superficial loss {denied:.2f} denied, added to ACB"
        res.ledger.append(LedgerRow(t, x.rate, -t.qty, x.after[0], -x.acb_out + denied, x.after[1] + added,
                                    disp.gain, note))

    sold: set[int] = set()
    for t in txns:
        if t.kind in (Kind.DIVIDEND, Kind.WITHHOLDING, Kind.TRANSFER):
            continue
        rate = rate_of(t)

        if t.kind == Kind.OPENING:
            # Total ACB in Amount; if only an ACB per share was entered (Price), use shares x price.
            total = t.amount if t.amount else t.qty * t.price + t.fees
            cost = total * rate
            pool_q += t.qty
            pool_acb += cost
            note = "opening balance" if t.amount else "opening balance (shares x ACB per share)"
            if not cost and t.qty:
                note += ": no ACB entered, counted as $0"
                res.warnings.append(f"{t.date} OPENING {t.qty}: no ACB entered, the shares count as costing $0")
            row(t, rate, t.qty, cost, note=note)

        elif t.acquires_shares:
            cost = (t.qty * t.price + t.fees) * rate
            note = ""
            desig = designated_qty.get(t.lot, ZERO) if t.kind == Kind.VEST else ZERO
            if desig and len(lot_vests[t.lot]) > 1:      # awards sold together: each gives its own tax shares
                desig = min(desig, t.sell_to_cover_qty)
                designated_qty[t.lot] -= desig
            if desig:
                lot_cost = cost * desig / t.qty
                kept = lots.setdefault(t.lot, [ZERO, ZERO])
                kept[0] += desig
                kept[1] += lot_cost
                pool_q += t.qty - desig
                pool_acb += cost - lot_cost
                note = f"{desig} sh designated s.47(3)/s.7(1.31), kept out of pool"
            else:
                pool_q += t.qty
                pool_acb += cost
            if pending_denied and pool_q > 0:
                pool_acb += pending_denied
                cost += pending_denied
                note = (note + "; " if note else "") + f"+{pending_denied:.2f} deferred superficial loss"
                pending_denied = ZERO
            row(t, rate, t.qty, cost, note=note)

        elif t.kind == Kind.SELL:
            if id(t) in sold:                           # already counted with the day's first sale
                continue
            # The sales of one day are one disposition for the superficial-loss rule: all use the ACB at the start of
            # the day, and the denied loss goes to the ACB after the last one. A broker filling an order in ten parts
            # then gives the same result as in one. (A loss flagged by hand or by ACB.ca is counted on its own.)
            day = [t] if t.superficial else [x for x in txns if x.kind == Kind.SELL and x.date == t.date
                                             and not x.superficial]
            sold.update(id(x) for x in day)
            sales = [sell(x) for x in day]
            held_after = pool_q
            losses = [x for x in sales if x.raw < 0 and opt.superficial_loss and not x.txn.superficial
                      and CASH_IN_LIEU not in (x.txn.note or "")]
            # (cash paid for a fraction of a share in a merger isn't a sale you chose: never superficial)
            frac = ZERO
            if losses:
                start, end = t.date - WINDOW, t.date + WINDOW
                # S, P and B in the same share units as the sale, even if a split falls inside the window
                s_, p_, b_ = (sum((x.txn.qty for x in losses), ZERO), acquired_between(start, end, t.date),
                              in_units_of(t.date, held_at(end), end))
                frac = min(s_, p_, b_) / s_ if s_ else ZERO
            total_denied = ZERO
            for x in sales:
                denied = ZERO
                if x.raw < 0 and opt.superficial_loss and x.txn.superficial:
                    # Explicitly flagged (e.g. the replacement shares are tracked in another security): deny it all.
                    denied = -x.raw
                elif any(x is y for y in losses):
                    denied = -x.raw * max(frac, ZERO)
                    if t.date + WINDOW > opt.today:
                        x.warnings.append(f"Superficial-loss window is open until {t.date + WINDOW}: an acquisition "
                                          "before then (e.g. a vest, ESPP purchase or DRIP) would deny this loss.")
                total_denied += denied
                record(x, denied, total_denied if held_after > 0 else ZERO)
            if held_after > 0:
                pool_acb += total_denied
            else:
                pending_denied += total_denied

        elif t.kind == Kind.ROC:
            reduction = t.amount * rate
            pool_acb -= reduction
            note, gain = "", None
            if pool_acb < 0:
                gain = -pool_acb
                res.dispositions.append(Disposition(t.date, t.date, symbol, ZERO, gain, ZERO, ZERO, gain,
                                                    kind="ROC_EXCESS"))
                note = f"ACB below zero: {gain:.2f} deemed capital gain, ACB reset to 0"
                pool_acb = ZERO
            row(t, rate, ZERO, -reduction, gain=gain, note=note)

        elif t.kind == Kind.RCGD:
            pool_acb += t.amount * rate
            row(t, rate, ZERO, t.amount * rate, note="reinvested distribution")

        elif t.kind == Kind.SPLIT:
            before = pool_q
            pool_q *= t.qty
            for l in lots.values():
                l[0] *= t.qty
            row(t, Decimal(1), pool_q - before, ZERO, note=f"split {t.qty}:1, ACB unchanged")

    res.shares = pool_q + sum((l[0] for l in lots.values()), ZERO)
    res.acb = pool_acb + sum((l[1] for l in lots.values()), ZERO)
    if pending_denied:
        res.warnings.append(f"{pending_denied:.2f} of denied superficial loss could not be added to any shares.")
    return res
