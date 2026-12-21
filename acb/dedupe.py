"""The same real-world event reported by two files.

1. Schwab's copy of an equity plan's history. When a plan moves to Schwab (e.g. Broadcom RSUs from Fidelity), Schwab
   copies the award history into its Equity Awards account: its export then lists the vests that happened at the
   earlier broker too. A vest happens at one broker only, so a Schwab Equity Awards vest matching a vest from another
   source (same stock, within a few days, same shares received after tax) is that copy. The vest is kept from the
   broker where it happened; the copy is left out.

2. A Fidelity summary sale and its trade confirmations. The custom transaction summary adds up the lots sold on a day;
   a trade confirmation is one order. Confirmations of a day that add up to less than the summary's shares are part
   of it: the summary row keeps only the remainder (shares and proceeds), so nothing is counted twice.
"""
from __future__ import annotations

import re
from datetime import date
from decimal import Decimal

from .models import Kind, Txn

COPY_PREFIX = "schwab-eac:"
DAYS = 5
SALE_PREFIX = "fidelity:sale:"              # Fidelity trade confirmations (fidelity.SALE_PREFIX)
SUMMARY_NOTE = "Fidelity sale:"             # Fidelity custom transaction summary sales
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


def copied_vests(candidates: list[Txn], originals: list[Txn], days: int = DAYS) -> list[tuple[Txn, Txn]]:
    """(Schwab copy, vest where it happened) pairs, one to one, closest dates first."""
    copies = [t for t in candidates if t.kind == Kind.VEST and is_copy_source(t.source)]
    real = [t for t in originals if t.kind == Kind.VEST and not is_copy_source(t.source)]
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


def copy_why(original: Txn) -> str:
    d = original.date
    return COPY_WHY.format(broker=broker_of(original), day=f"{d:%b} {d.day}, {d.year}",
                           qty=f"{received(original).normalize():f}")


def is_summary_sale(t: Txn) -> bool:
    return t.kind == Kind.SELL and t.note.startswith(SUMMARY_NOTE) and not t.source.startswith(SALE_PREFIX)


def is_confirmation(t: Txn) -> bool:
    return t.kind == Kind.SELL and t.source.startswith(SALE_PREFIX)


def remainder(summary: Txn, confirmed: list[Txn]) -> dict | None:
    """What a summary sale keeps once these confirmations of the same day are counted: the new quantity and price,
    or None when the confirmations cover all of it (the summary row is then not needed)."""
    q = sum((c.qty for c in confirmed), Decimal(0))
    left = summary.qty - q
    if left <= 0:
        return None
    gross = summary.qty * summary.price - sum((c.qty * c.price for c in confirmed), Decimal(0))
    price = (gross / left).quantize(Decimal("0.000001"))
    note = f"{summary.note} | {q.normalize():f} {REDUCED}, {left.normalize():f} left in this row"
    return {"qty": str(left), "price": str(price), "note": note}


LEFT = re.compile(r" \| ([\d.]+) " + re.escape(REDUCED) + r", ([\d.]+) left in this row")
PROCEEDS = re.compile(r"proceeds US\$([\d,]+(?:\.\d+)?)")


def lost_confirmations(txns: list[Txn]) -> list[tuple[Txn, Decimal, dict]]:
    """Summary sales cut down for trade confirmations that aren't in the journal (left out at import): their shares
    are counted nowhere. (summary sale, shares missing, changes that restore it from the summary's own proceeds)."""
    confs: dict[tuple[str, date], list[Txn]] = {}
    for t in txns:
        if is_confirmation(t):
            confs.setdefault((t.symbol, t.date), []).append(t)
    out = []
    for t in txns:
        m = LEFT.search(t.note) if is_summary_sale(t) else None
        p = PROCEEDS.search(t.note) if m else None
        if not p:
            continue
        cut, left = Decimal(m.group(1)), Decimal(m.group(2))
        have = confs.get((t.symbol, t.date), [])
        missing = cut - sum((c.qty for c in have), Decimal(0))
        if missing <= 0:
            continue
        whole = Txn(date=t.date, kind=t.kind, symbol=t.symbol, qty=cut + left, currency=t.currency,
                    price=Decimal(p.group(1).replace(",", "")) / (cut + left), note=LEFT.sub("", t.note))
        ch = remainder(whole, have) if have else {"qty": str(whole.qty), "price": str(whole.price.quantize(
            Decimal("0.000001"))), "note": whole.note}
        out.append((t, missing, ch))
    return out


def summary_overlaps(txns: list[Txn]) -> list[tuple[Txn, list[Txn]]]:
    """Fidelity summary sales still holding shares that trade confirmations of the same day already count:
    (summary sale, its confirmations). A summary row already reduced isn't listed again."""
    confs: dict[tuple[str, date], list[Txn]] = {}
    for t in txns:
        if is_confirmation(t):
            confs.setdefault((t.symbol, t.date), []).append(t)
    out = []
    for t in txns:
        if is_summary_sale(t) and REDUCED not in t.note and (t.symbol, t.date) in confs:
            out.append((t, confs[(t.symbol, t.date)]))
    return out

