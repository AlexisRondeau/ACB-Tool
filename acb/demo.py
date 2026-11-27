"""Fictional demo portfolio for presentations: no real person's data, fully deterministic.

Covers every feature: RSU vests (sell-to-cover, then net withholding), ESPP with lookback, a 10:1 split,
USD and CAD securities, DRIP, cash dividends with 15% US withholding, ETF return of capital and phantom
distribution, transfers between accounts, ordinary sales, a superficial loss, and s.47(3) lots.
Companies and tickers are made up: ACMX (Acme Exa Corp, US), MPLB (Maple Bank, CA), NRTH (North ETF, CA).
"""
from __future__ import annotations

import math
from datetime import date, timedelta
from decimal import ROUND_HALF_UP, Decimal
from pathlib import Path

from . import journal
from .models import Kind, Txn

D = Decimal
SPLIT = date(2024, 7, 15)
START = date(2023, 12, 1)
PLAN, BROKER, CAD_BROKER = "Demo Equity Plan", "Demo Brokerage (USD)", "Demo Brokerage (CAD)"


def _r(x, q="0.01") -> Decimal:
    return D(str(x)).quantize(D(q), rounding=ROUND_HALF_UP)


def acmx_price(d: date) -> Decimal:
    """Made-up USD price, split-adjusted after SPLIT (×10 before it)."""
    t = (d - START).days / 365
    p = 110 * math.exp(0.40 * t) * (1 + 0.07 * math.sin(t * 6.5))
    if date(2025, 3, 25) <= d <= date(2025, 4, 30):      # a market dip
        p *= 0.74
    if d >= date(2026, 10, 20):                          # a recent pull-back
        p *= 0.83
    return _r(p * 10 if d < SPLIT else p)


def quarter_days(first: date, last: date, day: int):
    y, m = first.year, first.month
    while True:
        d = date(y, m, day)
        if d > last:
            return
        if d >= first:
            yield d
        m += 3
        if m > 12:
            m, y = m - 12, y + 1


def generate(today: date = date(2026, 11, 27)) -> list[Txn]:
    tx: list[Txn] = []
    n = 0

    def add(**kw):
        nonlocal n
        n += 1
        kw.setdefault("source", f"demo:{n:04d}")
        tx.append(Txn(**kw))
        return tx[-1]

    # ---- ACMX: RSU vests every quarter (sell-to-cover until June 2026, then net withholding) ----
    for i, vd in enumerate(quarter_days(date(2023, 12, 15), date(2026, 9, 15), 15)):
        fmv = acmx_price(vd)
        gross = 120 + 10 * i                     # post-split shares
        if vd < SPLIT:
            gross //= 10                         # pre-split share counts
        tax = int(gross * 0.53 + 0.5)
        if vd < date(2026, 9, 1):
            lot = f"DEMO-AWARD-{i + 1:02d}@{vd}"
            add(date=vd, kind=Kind.VEST, symbol="ACMX", qty=D(gross), price=fmv, currency="USD", account=PLAN,
                lot=lot, sell_to_cover_qty=D(tax), note=f"Demo RSU vest: {gross} vested at FMV {fmv}, {tax} sold to cover")
            sd = vd + timedelta(days=2)
            add(date=sd, kind=Kind.SELL, symbol="ACMX", qty=D(tax), price=_r(fmv * D("0.988")), fees=D("0.12"),
                currency="USD", account=BROKER, note="Demo sell-to-cover")
        else:
            add(date=vd, kind=Kind.VEST, symbol="ACMX", qty=D(gross - tax), price=fmv, currency="USD", account=PLAN,
                note=f"Demo RSU vest: {gross} vested at FMV {fmv}, {tax} withheld for tax, {gross - tax} received")
    add(date=SPLIT, kind=Kind.SPLIT, symbol="ACMX", qty=D(10), currency="USD", account=PLAN, note="Demo 10-for-1 split")

    # ---- ACMX: ESPP purchases (15% discount with lookback) ----
    for pd_, start in [(date(2024, 9, 13), date(2024, 3, 15)), (date(2025, 3, 13), date(2024, 9, 13)),
                       (date(2025, 9, 12), date(2025, 3, 13)), (date(2026, 3, 13), date(2025, 9, 12)),
                       (date(2026, 9, 14), date(2026, 3, 13))]:
        fmv_end = acmx_price(pd_)
        fmv_start = acmx_price(start) / (10 if start < SPLIT else 1)
        paid = _r(min(fmv_start, fmv_end) * D("0.85"))
        q = D(30)
        add(date=pd_, kind=Kind.ESPP, symbol="ACMX", qty=q, price=fmv_end, amount=paid * q, currency="USD", account=PLAN,
            note=f"Demo ESPP: paid {paid}/sh, FMV {fmv_end} at purchase")

    # ---- ACMX: discretionary sales (one at a loss right after an ESPP purchase -> superficial) ----
    for d_, q in [(date(2024, 8, 14), 40), (date(2024, 12, 19), 60), (date(2025, 4, 8), 25),
                  (date(2025, 7, 21), 90), (date(2026, 2, 17), 120), (date(2026, 8, 10), 25), (date(2026, 11, 19), 15)]:
        add(date=d_, kind=Kind.SELL, symbol="ACMX", qty=D(q), price=acmx_price(d_), fees=D("0.25"), currency="USD",
            account=BROKER, note="Demo sale")
    add(date=date(2025, 8, 7), kind=Kind.TRANSFER, symbol="ACMX", qty=D(100), currency="USD",
        account=f"{BROKER} -> {CAD_BROKER}", note="Demo transfer in kind: no ACB effect")

    # ---- ACMX: quarterly dividends with 15% US withholding (on shares held at quarter end) ----
    tx.sort(key=lambda t: (t.date, t.kind != Kind.SPLIT))
    for qd in quarter_days(date(2024, 3, 30), today, 30):
        qd = date(qd.year, qd.month, 31 if qd.month in (3, 12) else 30)
        held = D(0)
        for t in sorted(tx, key=lambda t: t.date):
            if t.symbol != "ACMX" or t.date > qd:
                continue
            if t.kind in (Kind.VEST, Kind.ESPP, Kind.DRIP, Kind.BUY):
                held += t.qty
            elif t.kind == Kind.SELL:
                held -= t.qty
            elif t.kind == Kind.SPLIT:
                held *= t.qty
        per_share = D("0.53") if qd >= SPLIT else D("5.30")
        if held > 0:
            gross = _r(held * per_share)
            add(date=qd, kind=Kind.DIVIDEND, symbol="ACMX", amount=gross, currency="USD", account=BROKER,
                dividend_type="foreign", note="Demo dividend")
            add(date=qd, kind=Kind.WITHHOLDING, symbol="ACMX", amount=_r(gross * D("0.15")), currency="USD",
                account=BROKER, note="Demo US withholding 15%")

    # ---- MPLB: Canadian bank, CAD, eligible dividends, DRIP ----
    mp = [(date(2024, 2, 5), 50, "68.20"), (date(2024, 10, 3), 40, "74.10"), (date(2025, 6, 2), 30, "81.55")]
    for d_, q, p in mp:
        add(date=d_, kind=Kind.BUY, symbol="MPLB", qty=D(q), price=D(p), fees=D("9.99"), currency="CAD",
            account=CAD_BROKER, note="Demo purchase")
    shares = D(0)
    for qd in quarter_days(date(2024, 4, 28), today, 28):
        shares = sum((t.qty for t in tx if t.symbol == "MPLB" and t.kind in (Kind.BUY, Kind.DRIP) and t.date <= qd), D(0)) \
            - sum((t.qty for t in tx if t.symbol == "MPLB" and t.kind == Kind.SELL and t.date <= qd), D(0))
        div = _r(shares * D("1.06"))
        price = _r(70 + (qd - date(2024, 1, 1)).days * 0.012)
        add(date=qd, kind=Kind.DIVIDEND, symbol="MPLB", amount=div, currency="CAD", account=CAD_BROKER,
            dividend_type="eligible", note="Demo eligible dividend")
        add(date=qd, kind=Kind.DRIP, symbol="MPLB", qty=_r(div / price, "0.0001"), price=price, currency="CAD",
            account=CAD_BROKER, note="Demo DRIP")
    add(date=date(2026, 5, 12), kind=Kind.SELL, symbol="MPLB", qty=D(35), price=D("86.40"), fees=D("9.99"),
        currency="CAD", account=CAD_BROKER, note="Demo sale")

    # ---- NRTH: Canadian ETF with return of capital and a phantom (reinvested) distribution ----
    for d_, q, p in [(date(2024, 1, 15), 200, "31.40"), (date(2025, 1, 14), 150, "34.05")]:
        add(date=d_, kind=Kind.BUY, symbol="NRTH", qty=D(q), price=D(p), fees=D("9.99"), currency="CAD",
            account=CAD_BROKER, note="Demo purchase")
    for y, roc, rcgd in [(2024, "41.80", "55.20"), (2025, "63.35", "88.10")]:
        add(date=date(y, 12, 31), kind=Kind.ROC, symbol="NRTH", amount=D(roc), currency="CAD", account=CAD_BROKER,
            note="Demo return of capital (from the year-end tax breakdown)")
        add(date=date(y, 12, 31), kind=Kind.RCGD, symbol="NRTH", amount=D(rcgd), currency="CAD", account=CAD_BROKER,
            note="Demo reinvested capital gains distribution (phantom)")
    add(date=date(2026, 3, 4), kind=Kind.SELL, symbol="NRTH", qty=D(120), price=D("36.80"), fees=D("9.99"),
        currency="CAD", account=CAD_BROKER, note="Demo sale")

    return sorted(tx, key=lambda t: (t.date, t.symbol))


def build(root: Path | str = "demo-data", fx=None) -> Path:
    """(Re)create the demo data folder: journal, documents, imports, year statuses, change log."""
    import shutil

    from .web.store import Store
    root = Path(root)
    if root.exists():
        if not (root / "DEMO").exists():
            raise SystemExit(f"{root} exists and is not a demo folder; refusing to overwrite it.")
        cache = root / "fx_cache.json"
        keep = cache.read_bytes() if cache.exists() else None
        shutil.rmtree(root)
        root.mkdir(parents=True)
        if keep:
            cache.write_bytes(keep)
    root.mkdir(parents=True, exist_ok=True)
    (root / "DEMO").write_text("This folder holds fictional demo data generated by acb.demo.\n")
    store = Store(root)
    txns = generate()
    journal.write(store.journal_path, txns)
    store.save_settings({"designate_47_3": True, "superficial_loss": True})
    store.log("demo.generate", rows=len(txns), note="Fictional portfolio for presentations")

    # A fictional broker export and a fictional release confirmation, stored as evidence.
    csv_lines = ["Date,Action,Symbol,Quantity,Price,Fees,Amount (DEMO DATA)"]
    for t in txns:
        if t.account == BROKER and t.kind == Kind.SELL:
            csv_lines.append(f"{t.date},Sell,{t.symbol},{t.qty},{t.price},{t.fees},{_r(t.qty * t.price - t.fees)}")
    h1 = store.store_document("DEMO_brokerage_export.csv", "\n".join(csv_lines).encode(), note="Fictional demo file")
    store.link(h1, [t.source for t in txns if t.account == BROKER])
    h2 = store.store_document("DEMO_plan_activity.csv", "\n".join(
        ["Date,Type,Symbol,Shares,FMV (DEMO DATA)"] +
        [f"{t.date},{t.kind.value},{t.symbol},{t.qty},{t.price}" for t in txns if t.account == PLAN]).encode(),
        note="Fictional demo file")
    store.link(h2, [t.source for t in txns if t.account == PLAN])
    h3 = store.store_document("DEMO_cad_brokerage_statement.csv", "\n".join(
        ["Date,Type,Symbol,Shares,Price,Amount (DEMO DATA)"] +
        [f"{t.date},{t.kind.value},{t.symbol},{t.qty},{t.price},{t.amount}" for t in txns if t.account == CAD_BROKER]).encode(),
        note="Fictional demo file")
    store.link(h3, [t.source for t in txns if t.account == CAD_BROKER])
    for name, h, fmt in [("DEMO_plan_activity.csv", h2, "demo"), ("DEMO_brokerage_export.csv", h1, "demo"),
                         ("DEMO_cad_brokerage_statement.csv", h3, "demo")]:
        links = store.documents()[h]["links"]
        store._save_import({"id": f"demo-{h[:8]}", "filename": name, "doc": h, "format": fmt,
                            "created": "2026-11-27T09:00:00", "status": "accepted", "warnings": [],
                            "added": links, "skipped": 0, "proposed": len(links)})
    store.set_year(2024, "Filed", "Demo: filed in April 2025.")
    store.set_year(2025, "Sent to accountant", "Demo: package sent with the s.47(3) designation note.")
    store.set_year(2026, "In progress")
    return root
