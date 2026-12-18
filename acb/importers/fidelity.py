"""Fidelity NetBenefits "Custom transaction summary" PDF (Fidelity Stock Plan Services).

The summary lists each sale lot by lot: date sold, date acquired, quantity, cost basis (US), proceeds,
gain and the stock source (SP = ESPP, RS = RSU...). From it we take:
- the sales, one SELL per security and sale date (lots of the same order added together);
- the ESPP purchases (source SP), rebuilt from the lots sold: date acquired, shares, price paid.
  Canadian ACB uses the fair market value on the purchase date, which the summary doesn't show:
  the app fills it from an RSU vest of the same security within a few days (same market price),
  otherwise the user enters it.
RSU lots are not added: the vests come from the equity plan export (e.g. Schwab Equity Awards).
Dividends and US withholding in the summary are reported as totals only (mostly cash-fund pennies).
"""
from __future__ import annotations

import hashlib
import re
from collections import defaultdict
from datetime import date, datetime
from decimal import Decimal

from ..models import Kind, Txn

D = r"[A-Z][a-z]{2}-\d{2}-\d{4}"
MONEY = r"\$([\d,]+\.\d{2})"
LOT = re.compile(rf"({D})\s*({D})\s*([\d,]+\.\d+)\s*{MONEY}\s*{MONEY}\s*([+-])\s*{MONEY}\s*USD\s*([A-Z]{{2,3}})")
SYMBOL = re.compile(r"\b([A-Z][A-Z.]{0,5}):\s*[A-Z]")
ESPP_FMV_NOTE = "FMV not in the Fidelity summary"
CHECK_FMV = "check it against your purchase confirmation"
CONFIRMED_FMV = "confirmed against the purchase confirmation"
BORROWED = re.compile(r"FMV US\$([\d.]+) taken from the RSU vest of (\d{4}-\d{2}-\d{2}): " + re.escape(CHECK_FMV))


def borrowed_fmv(t: Txn) -> date | None:
    """The vest date, if this ESPP purchase still uses the market value borrowed from that vest (not confirmed
    against the purchase confirmation, and not changed since)."""
    m = BORROWED.search(t.note or "") if t.kind == Kind.ESPP else None
    return date.fromisoformat(m.group(2)) if m and Decimal(m.group(1)) == t.price else None


def detect(text: str) -> bool:
    return "Fidelity" in text and "Custom transaction summary" in text and "Stock sales" in text


def _d(s: str) -> date:
    return datetime.strptime(s, "%b-%d-%Y").date()


def _m(s: str) -> Decimal:
    return Decimal(s.replace(",", ""))


def parse_text(text: str, filename: str = "") -> tuple[list[Txn], list[str]]:
    sales: dict[tuple, list] = defaultdict(lambda: [Decimal(0), Decimal(0), 0])
    espp: dict[tuple, list] = defaultdict(lambda: [Decimal(0), Decimal(0)])
    rs_lots = 0
    for m in LOT.finditer(text):
        sym_m = None
        for sym_m in SYMBOL.finditer(text, 0, m.start()):
            pass
        sym = sym_m.group(1) if sym_m else "?"
        sold, acquired, qty, cost, proceeds, _sign, _gain, src = m.groups()
        s = sales[(sym, _d(sold))]
        s[0] += _m(qty)
        s[1] += _m(proceeds)
        s[2] += 1
        if src == "SP":
            e = espp[(sym, _d(acquired))]
            e[0] += _m(qty)
            e[1] += _m(cost)
        else:
            rs_lots += 1
    account = "Fidelity Stock Plan"
    ids = defaultdict(int)

    def src_id(*parts):
        key = hashlib.sha1("|".join(map(str, parts)).encode()).hexdigest()[:12]
        ids[key] += 1
        return f"fidelity:{key}:{ids[key] - 1}"
    txns = []
    for (sym, d), (qty, proceeds, n) in sorted(sales.items(), key=lambda kv: kv[0][1]):
        txns.append(Txn(date=d, kind=Kind.SELL, symbol=sym, qty=qty, price=proceeds / qty, currency="USD",
                        account=account, source=src_id("sell", sym, d, qty, proceeds),
                        note=f"Fidelity sale: {n} lot(s), proceeds US${proceeds:,.2f}"))
    for (sym, d), (qty, paid) in sorted(espp.items(), key=lambda kv: kv[0][1]):
        txns.append(Txn(date=d, kind=Kind.ESPP, symbol=sym, qty=qty, price=paid / qty, amount=paid, currency="USD",
                        account=account, source=src_id("espp", sym, d, qty, paid),
                        note=f"ESPP purchase rebuilt from Fidelity sale lots: paid US${paid / qty:,.2f}/sh; "
                             f"{ESPP_FMV_NOTE}"))
    warnings = []
    if txns:
        warnings.append(f"{filename}: {len(sales)} sale(s) and {len(espp)} ESPP purchase(s) read from the Fidelity "
                        f"summary. {rs_lots} RSU lot(s) sold aren't added as purchases: their vests come from your "
                        "equity plan export (Schwab Equity Awards).")
    if espp:
        warnings.append("ESPP purchases are rebuilt from the shares sold through Fidelity. If some of those shares "
                        "were moved elsewhere instead, raise the quantity. Their cost must be the fair market value "
                        "on the purchase date (in Price); the amount you paid stays in Amount.")
    if txns and "Dividend income" in text:
        warnings.append("Dividends and US withholding in this summary aren't imported (mostly cash-fund pennies). "
                        "If you report them, add one Dividend and one Withholding per year from Fidelity's 1042-S.")
    return txns, warnings


def fill_espp_fmv(txns: list[Txn], existing: list[Txn], days: int = 4) -> list[str]:
    """Use the FMV of an RSU vest a few days away (same market price) for ESPP rows missing it."""
    notes = []
    vests = [t for t in existing + txns if t.kind == Kind.VEST and t.price]
    for t in txns:
        if t.kind != Kind.ESPP or ESPP_FMV_NOTE not in t.note:
            continue
        near = sorted((v for v in vests if v.symbol == t.symbol and abs((v.date - t.date).days) <= days),
                      key=lambda v: abs((v.date - t.date).days))
        if near:
            v = near[0]
            t.price = v.price
            t.note = t.note.replace(ESPP_FMV_NOTE, f"FMV US${v.price} taken from the RSU vest of {v.date}: {CHECK_FMV}")
        else:
            notes.append(f"ESPP purchase of {t.qty.normalize():f} {t.symbol} on {t.date}: enter the fair market "
                         "value per share on the purchase date in Price (it's on your purchase confirmation).")
    return notes
