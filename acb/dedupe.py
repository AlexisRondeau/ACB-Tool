"""The same real-world event reported by two files.

1. Schwab's copy of an equity plan's history. When a plan moves to Schwab (e.g. Broadcom RSUs from Fidelity), Schwab
   copies the award history into its Equity Awards account: its export then lists the vests that happened at the
   earlier broker too. A vest happens at one broker only, so a Schwab Equity Awards vest matching a vest from another
   source (same stock, within a few days, same shares received after tax) is that copy. The vest is kept from the
   broker where it happened; the copy is left out.

2. A summary sale and its trade confirmations. Fidelity's custom transaction summary and E*TRADE's Gains & Losses add
   up the lots sold on a day; a trade confirmation is one order. Confirmations of a day that add up to less than the
   summary's shares are part of it: the summary row keeps only the remainder (shares and proceeds), so nothing is
   counted twice.

3. An AdjustedCostBase.ca export and the broker files it was typed from: the same purchases, vests and sales, often with
   several vests of a day added together.
"""
from __future__ import annotations

import re
from collections import Counter
from datetime import date, datetime
from decimal import Decimal
from itertools import combinations

from .models import ACQUISITIONS, Kind, Txn

COPY_PREFIX = "schwab-eac:"
DAYS = 5
# (note of a day's summary sale, id prefix of the trade confirmations of the same broker, name of the summary)
SALES = (("Fidelity sale:", "fidelity:sale:", "Fidelity summary"),
         ("E*TRADE sale:", "etrade:conf:", "E*TRADE Gains & Losses file"))
ACBCA_PREFIX = "acbca:"
_ID = re.compile(r"[0-9a-f]{12,}")            # the part of a source id that identifies the row
NOT_A_COPY = "confirmed: not a copy of a broker row"
REDUCED = "shares of this day are in trade confirmations"
COPY_WHY = ("History copied by Schwab: when your plan moved to Schwab, it copied your earlier vests into its Equity "
            "Awards account. This vest happened at {broker} on {day} ({qty} shares received) and is already in your "
            "transactions from there, so the copy isn't added.")


def received(t: Txn) -> Decimal:
    """Shares a vest actually put in the account: the shares vested less those sold to cover the tax (Schwab lists
    the full vest with the shares sold; other brokers list the net shares)."""
    return t.qty - t.sell_to_cover_qty if t.sell_to_cover_qty > 0 else t.qty


def is_copy_source(src: str) -> bool:
    return src.startswith(COPY_PREFIX)


def broker_of(t: Txn) -> str:
    return t.account or t.source.split(":")[0]


def copied_vests(candidates: list[Txn], originals: list[Txn], days: int = DAYS, out: list[Txn] | None = None
                 ) -> list[tuple[Txn, Txn]]:
    """(Schwab copy, vest where it happened) pairs, one to one, closest dates first.

    `out`: Schwab's vests that aren't in the transactions (Store.schwab_vests_out). Each one already answers for a vest
    from another broker, which then can't make a second one a copy: two awards of the same size often vest the same day."""
    copies = [t for t in candidates if t.kind == Kind.VEST and is_copy_source(t.source)]
    real = [t for t in originals if t.kind == Kind.VEST and not is_copy_source(t.source)]
    if out:
        taken = {id(o) for _, o in copied_vests(out, real, days)}
        real = [o for o in real if id(o) not in taken]
    options = sorted(((abs((c.date - o.date).days), i, j) for i, c in enumerate(copies) for j, o in enumerate(real)
                      if c.symbol == o.symbol and abs((c.date - o.date).days) <= days and received(c) == received(o)
                      and received(c) > 0), key=lambda x: x[0])
    used_c, used_o, out = set(), set(), []
    for _, i, j in options:
        if i in used_c or j in used_o:
            continue
        used_c.add(i)
        used_o.add(j)
        out.append((copies[i], real[j]))
    return out


def award_key(t: Txn) -> str:
    """One Schwab vest, whichever export it was read from: its award and day, or its row when there's no award number."""
    return t.lot if t.lot and not t.lot.startswith("@") else t.source


def removed_by_mistake(txns: list[Txn], out: list[tuple[Txn, bool]], days: int = DAYS) -> list[tuple[Txn, int, int]]:
    """Schwab vests that the app left out as copies although no vest from another broker is left for them to be a copy of:
    (vest, how many like it Schwab lists, how many are counted). `out`: (vest not in the transactions, left out by the app).
    Only when another vest like it is counted: if none is, the vest it was a copy of was deleted or corrected since."""
    gone = [t for t, _ in out]
    paired = {id(c) for c, _ in copied_vests(gone, txns, days)}
    like = lambda a, b: (a.kind == Kind.VEST and a.symbol == b.symbol and received(a) == received(b)
                         and abs((a.date - b.date).days) <= days)
    found = []
    for t, by_app in out:
        counted = sum(like(x, t) for x in txns)
        listed = sum(like(x, t) for x in gone) + sum(like(x, t) and is_copy_source(x.source) for x in txns)
        if by_app and id(t) not in paired and 0 < counted < listed:
            found.append((t, listed, counted))
    return found


COPY_NOTE = "Schwab lists this vest on"


def copy_note(kept: date, copy: date) -> str:
    """Note for the vest kept when Schwab's copy has another date (Fidelity dates a weekend vest on the day itself,
    Schwab on the next business day). Empty when the dates are the same."""
    if kept == copy:
        return ""
    why = ", the next business day" if kept.weekday() >= 5 and 0 < (copy - kept).days <= 2 else ""
    return (f"{COPY_NOTE} {copy:%b} {copy.day}, {copy.year} ({copy:%A}{why}): same vest, counted once from here, "
            "Schwab's copy left out")


def with_copy_note(note: str, kept: date, copy: date) -> str | None:
    """The kept vest's note with copy_note added, or None if there's nothing to add."""
    extra = copy_note(kept, copy)
    if not extra or COPY_NOTE in (note or ""):
        return None
    return f"{note} | {extra}" if note else extra


def copy_date(note: str) -> date | None:
    """The date on Schwab's copy that copy_note wrote in a vest's note."""
    m = re.search(re.escape(COPY_NOTE) + r" ([A-Z][a-z]{2} \d{1,2}, \d{4})", note or "")
    return datetime.strptime(m.group(1), "%b %d, %Y").date() if m else None


def copy_why(original: Txn) -> str:
    d = original.date
    return COPY_WHY.format(broker=broker_of(original), day=f"{d:%b} {d.day}, {d.year}",
                           qty=f"{received(original).normalize():f}")


NUMBER_NOTE = "trans. no. "
_NUMBER = re.compile(re.escape(NUMBER_NOTE) + r"([A-Z0-9]+)")
SALE_CONFS = tuple(p for _, p, _ in SALES)


def number_of(t: Txn) -> str:
    """The broker's transaction number, noted from its confirmation."""
    m = _NUMBER.search(t.note or "")
    return m.group(1) if m else ""


def same_kind_of_file(a: Txn, b: Txn) -> bool:
    return bool(a.source and b.source) and _ID.split(a.source)[0] == _ID.split(b.source)[0]


def unnumbered(a: Txn, b: Txn) -> bool:
    """Two trade confirmations that nothing tells apart if their values are equal: at least one has no transaction number."""
    return a.source.startswith(SALE_CONFS) and same_kind_of_file(a, b) and not (number_of(a) and number_of(b))


def different_event(a: Txn, b: Txn) -> bool:
    """From the same kind of file, with different transaction numbers or awards: never the same transaction, even when
    every value is equal."""
    x, y = number_of(a), number_of(b)
    return bool(x and y and x != y and same_kind_of_file(a, b)) or different_grant(a, b)


def grant_of(t: Txn) -> str:
    """The award's number, without the day of the vest."""
    return t.lot.split("@")[0]


def same_grant(a: Txn, b: Txn) -> bool:
    return bool(grant_of(a)) and grant_of(a) == grant_of(b)


FIDELITY_VESTS = ("fidelity:rsu:", "fidelity:ye:rsu:")      # both write an award's number the same way


def different_grant(a: Txn, b: Txn) -> bool:
    """Two vests of different awards from the same kind of file, or from Fidelity's confirmations and year-end report:
    never the same vest, even with the same shares and date. (Other files may write an award's number differently, so there
    only the shares are compared.)"""
    if not (a.kind == b.kind == Kind.VEST and "@" in a.lot and "@" in b.lot) or grant_of(a) == grant_of(b):
        return False
    return _ID.split(a.source)[0] == _ID.split(b.source)[0] or (
        a.source.startswith(FIDELITY_VESTS) and b.source.startswith(FIDELITY_VESTS) and len(grant_of(a)) == len(grant_of(b)))


def is_summary_sale(t: Txn) -> bool:
    return t.kind == Kind.SELL and any(t.note.startswith(n) and not t.source.startswith(p) for n, p, _ in SALES)


def is_confirmation(t: Txn) -> bool:
    return t.kind == Kind.SELL and t.source.startswith(tuple(p for _, p, _ in SALES))


def summary_name(t: Txn) -> str:
    return next((name for n, _, name in SALES if t.note.startswith(n)), "summary")


def _sale_key(t: Txn) -> tuple:
    """Stock, day and broker account of a summary sale or a trade confirmation (they pair up when equal)."""
    return t.symbol, t.date, t.account


def remainder(summary: Txn, confirmed: list[Txn]) -> dict | None:
    """What a summary sale keeps once these confirmations of the same day are counted: the new quantity and price,
    or None when the confirmations cover all of it (the summary row is then not needed)."""
    q = sum((c.qty for c in confirmed), Decimal(0))
    left = summary.qty - q
    if left <= 0:
        return None
    gross = summary.qty * summary.price - sum((c.qty * c.price for c in confirmed), Decimal(0))
    price = (gross / left).quantize(Decimal("0.000001"))
    before = LEFT.search(summary.note)               # already cut down for another confirmation: one total
    q += Decimal(before.group(1)) if before else 0
    note = f"{LEFT.sub('', summary.note)} | {q.normalize():f} {REDUCED}, {left.normalize():f} left in this row"
    return {"qty": str(left), "price": str(price), "note": note}


FROM_CONFIRMATION = "from the trade confirmation"           # in the note of a summary sale completed by its confirmation


def completed_by(sales: list[Txn], confirmed: list[Txn]) -> list[tuple[Txn, Txn]]:
    """(confirmation, summary sale of that day that another confirmation already completed): its trades, with their fees,
    are all counted there. A confirmation of one of them (some brokers send both) has nothing to add."""
    room = {id(s): s.qty for s in sales if is_summary_sale(s) and FROM_CONFIRMATION in (s.note or "")}
    out = []
    for t in confirmed:
        s = next((s for s in sales if _sale_key(s) == _sale_key(t) and room.get(id(s), 0) >= t.qty), None)
        if s is not None:
            room[id(s)] -= t.qty
            out.append((t, s))
    return out


LEFT = re.compile(r" \| ([\d.]+) " + re.escape(REDUCED) + r", ([\d.]+) left in this row")
PROCEEDS = re.compile(r"proceeds US\$([\d,]+(?:\.\d+)?)")


def lost_confirmations(txns: list[Txn]) -> list[tuple[Txn, Decimal, dict | None]]:
    """Summary sales cut down for other shares than those of the trade confirmations in the journal: (summary sale, shares
    counted nowhere, or counted twice if negative, changes that restore it from the summary's own proceeds, or None when
    the confirmations cover all of it). Versions before December 2026 cut them down at upload, even for a file then
    left out or uploaded twice."""
    confs = _confirmations(txns)
    out = []
    alone = Counter(_sale_key(t) for t in txns if is_summary_sale(t))
    for t in txns:
        cuts = list(LEFT.finditer(t.note)) if is_summary_sale(t) else []
        p = PROCEEDS.search(t.note) if cuts else None
        if not p:
            continue
        left = Decimal(cuts[-1].group(2))
        cut = Decimal(cuts[0].group(1)) + Decimal(cuts[0].group(2)) - left
        have = confs.get(_sale_key(t), [])
        missing = cut - sum((c.qty for c in have), Decimal(0))
        if missing == 0 or missing < 0 and alone[_sale_key(t)] > 1:     # (the others may hold these confirmations)
            continue
        whole = Txn(date=t.date, kind=t.kind, symbol=t.symbol, qty=cut + left, currency=t.currency,
                    price=Decimal(p.group(1).replace(",", "")) / (cut + left), note=LEFT.sub("", t.note))
        ch = remainder(whole, have) if have else {"qty": str(whole.qty), "price": str(whole.price.quantize(
            Decimal("0.000001"))), "note": whole.note}
        out.append((t, missing, ch))
    return out


def _confirmations(txns: list[Txn]) -> dict[tuple, list[Txn]]:
    confs: dict[tuple, list[Txn]] = {}
    for t in txns:
        if is_confirmation(t):
            confs.setdefault(_sale_key(t), []).append(t)
    return confs


def summary_overlaps(txns: list[Txn], again: bool = False) -> list[tuple[Txn, list[Txn]]]:
    """Summary sales still holding shares that trade confirmations of the same day already count:
    (summary sale, its confirmations). A summary row already reduced isn't listed again, unless `again` (when the
    confirmations given are known to be new to it)."""
    confs = _confirmations(txns)
    return [(t, confs[_sale_key(t)]) for t in txns
            if is_summary_sale(t) and (again or REDUCED not in t.note) and _sale_key(t) in confs]


def acbca_copies(txns: list[Txn], days: int = 3) -> list[tuple[Txn, list[Txn]]]:
    """AdjustedCostBase.ca rows that repeat broker rows: (its row, the broker rows of one day that add up to the same
    shares). People add the vests of a day together there, and record them before or after the shares sold for tax, and
    before or after a later split. One to one: single rows first, then the closest day."""
    from .importers import splits
    theirs = [t for t in txns if t.source.startswith(ACBCA_PREFIX) and NOT_A_COPY not in (t.note or "")
              and (t.kind in ACQUISITIONS or t.kind == Kind.SELL) and t.qty > 0]
    if not theirs:
        return []
    symbols = {t.symbol for t in theirs}
    ours: dict[tuple, list[Txn]] = {}
    for t in txns:
        if (t.symbol in symbols and t.account and not t.source.startswith((ACBCA_PREFIX, "manual:"))
                and (t.kind in ACQUISITIONS or t.kind == Kind.SELL)):
            ours.setdefault((t.symbol, t.kind == Kind.SELL, t.date), []).append(t)
    used: set[int] = set()
    out: list[tuple[Txn, list[Txn]]] = []

    def find(a: Txn, sizes) -> list[Txn] | None:
        want = {a.qty, a.qty * splits.factor(a.symbol, a.date)}
        near = sorted((k for k in ours if k[:2] == (a.symbol, a.kind == Kind.SELL) and abs((k[2] - a.date).days) <= days),
                      key=lambda k: abs((k[2] - a.date).days))
        for k in near:
            free = [t for t in ours[k] if id(t) not in used][:10]
            for n in sizes(len(free)):
                for c in combinations(free, n):
                    if sum(t.qty for t in c) in want or sum(received(t) for t in c) in want:
                        return list(c)
        return None
    left = []
    for sizes, rows in ((lambda n: range(1, min(n, 1) + 1), theirs), (lambda n: range(2, n + 1), left)):
        for a in rows:
            c = find(a, sizes)
            if c:
                used.update(id(t) for t in c)
                out.append((a, c))
            elif rows is theirs:
                left.append(a)
    return out

