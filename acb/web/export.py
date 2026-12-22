"""Accountant / audit exports: Excel workbook, PDF summary, and a zip 'audit package'."""
from __future__ import annotations

import csv
import html
import io
import json
import zipfile
from datetime import date, datetime
from decimal import Decimal

from openpyxl import Workbook
from openpyxl.styles import Alignment, Font, PatternFill
from openpyxl.utils import get_column_letter

from .. import journal, provinces
from ..income import merger_tax
from ..engine import fx_date
from ..fx import FIRST_DAILY_SERIES_DATE, FxError
from ..importers import splits
from ..models import Kind
from . import services
from .store import Store

ZERO = Decimal(0)
MONEY = '#,##0.00;[Red]-#,##0.00'
HEAD = PatternFill("solid", fgColor="E8EEF7")


def method_notes(snap, year: int) -> list[str]:
    s = snap.settings
    names = provinces.forms(s["province"])
    notes = [
        "Method: adjusted cost base (ACB) by the average-cost method, identical shares pooled across all of the "
        "taxpayer's non-registered accounts (Income Tax Act s.47).",
        "Currency: each USD amount converted to CAD at the Bank of Canada daily rate (series FXUSDCAD) for the "
        + ("settlement date of purchases and sales (vest, ESPP and dividend dates otherwise)"
           if s["fx_settlement"] else "transaction date (trade date for sales, vest/purchase date for acquisitions)")
        + "; when no rate is published "
        "(weekend/holiday) the previous business day's rate is used. The rate and its date are shown per line."
        + (" Before 2017, when the Bank of Canada published a noon rate instead, its legacy noon rate (series "
           "IEXE0101 for USD) is used the same way." if any(t.date < FIRST_DAILY_SERIES_DATE and t.currency != "CAD"
                                                            and t.fx is None for t in snap.txns) else ""),
        f"RSU vests: cost = fair market value on the vest date (amount included in employment income, {names['t4']}). "
        "Shares withheld for tax are never received; sell-to-cover shares are acquired then sold.",
        f"ESPP purchases: cost = fair market value on the purchase date; the discount is employment income ({names['t4']}).",
        f"Superficial loss rule (s.54): {'applied' if s['superficial_loss'] else 'NOT applied'}; a denied loss is "
        "added to the ACB of the identical shares still held."
        + (" The part denied is the smallest of the shares sold at a loss that day, the shares acquired within 30 days "
           "before or after, and the shares still held 30 days after, divided by the shares sold at a loss that day."
           if s["superficial_loss"] else ""),
        f"Capital gains inclusion rate used: {Decimal(str(s['inclusion_rate'])):.0%}. Tax year of a sale = year of "
        "its settlement date.",
        f"Dividends are reported as (foreign) income from the {names['slips']} slips, not as capital gains; "
        "reinvested dividends (DRIP) add to ACB.",
    ]
    if s["designate_47_3"]:
        disp = services.dispositions(snap, year)
        desig = [(sym, d) for sym, d in disp if d.designated_47_3]
        notes.append("Designation under s.47(3) and s.7(1.31) ITA: securities acquired under the employee plan "
                     "(RSU vest) and sold within 30 days (sell-to-cover), with no other identical security acquired "
                     "or disposed of in between, are identified as the securities disposed of and are not pooled "
                     "with identical securities; their cost is the fair market value on the vest date. The "
                     "securities must be identified in the return for the year of disposition.")
        if desig:
            notes.append("Securities identified for " + str(year) + ": " + "; ".join(
                f"{sym}: {d.qty.normalize():f} sh vested {d.vest_date}, sold {d.trade_date}"
                for sym, d in desig) + ".")
        blocked = [(sym, d) for sym, d in disp if d.blocked_47_3]
        if blocked:
            notes.append("Sell-to-cover sales NOT designated (another identical security was acquired or disposed of "
                         "between the vest and the sale), so their ACB is the average cost: " + "; ".join(
                             f"{sym} {d.qty.normalize():f} sh sold {d.trade_date}" for sym, d in blocked) + ".")
    return notes


def _append(ws, values) -> None:
    """Add a row. Text always stays text: a note or account name starting with "=" (from an imported file, say) must
    not become a formula when your accountant opens the workbook (a formula can fetch a web address or run a link)."""
    ws.append([float(v) if isinstance(v, Decimal) else v for v in values])
    for c in ws[ws.max_row]:
        if c.data_type == "f":
            c.data_type = "s"


def _sheet(wb, title, headers, rows, money_cols=(), widths=None):
    ws = wb.create_sheet(title)
    _append(ws, headers)
    for c in ws[1]:
        c.font, c.fill = Font(bold=True), HEAD
    for r in rows:
        _append(ws, r)
    for col in money_cols:
        for cell in ws.iter_rows(min_row=2, min_col=col, max_col=col):
            cell[0].number_format = MONEY
    for i, h in enumerate(headers, 1):
        ws.column_dimensions[get_column_letter(i)].width = (widths or {}).get(i, max(11, min(len(str(h)) + 4, 40)))
    ws.freeze_panes = "A2"
    return ws


def _docs_by_source(store: Store) -> dict[str, list[str]]:
    return {s: [d["name"] for d in ds] for s, ds in store.documents_by_source().items()}


TRANSACTION_COLUMNS = [
    "Date", "Type", "Security", "Shares", "Price", "Currency", "Share price (USD)", "Fees", "Value (qty × price, or amount)",
    "FX rate (to CAD)", "FX date used", "Price CAD", "Fees CAD", "Value CAD",
    "Foreign tax withheld", "Foreign tax withheld CAD", "Shares held after", "ACB after (CAD)",
    "ACB per share (CAD)", "Gain/(loss) CAD", "Superficial loss denied CAD", "Broker", "Notes"]


TAX_DAYS = 5                        # a broker can date the tax a few days from its dividend
TAX_SHARE = Decimal("0.35")         # a dividend's tax is 15% with form W-8BEN and 30% without


def _taxes_by_dividend(snap) -> dict[str, list]:
    """{dividend's id: the tax withheld from it}, for the export only: nothing is calculated from it.
    Same day: same security, currency and broker; with several dividends, the tax goes with the largest. A few days apart:
    only when there's no doubt, i.e. a single dividend fits, no other tax fits it, it has no tax yet, the amount is plausible
    and both are in the same calendar year (the tax counts in the year of its own date). Otherwise the tax keeps its row."""
    divs = [t for t in snap.txns if t.kind == Kind.DIVIDEND]
    out, left = {}, []

    def fits(tax, d) -> bool:
        return (d.symbol, d.currency) == (tax.symbol, tax.currency) and (d.account == tax.account or not d.account or not tax.account)

    for tax in (t for t in snap.txns if t.kind == Kind.WITHHOLDING and not merger_tax(t)):
        day = [d for d in divs if d.date == tax.date and fits(tax, d)]
        if day:
            out.setdefault(max(day, key=lambda d: (d.account == tax.account, d.amount)).source, []).append(tax)
        else:
            left.append(tax)
    near = {tax.source: [d for d in divs if d.source not in out and fits(tax, d) and d.date.year == tax.date.year
                         and abs((d.date - tax.date).days) <= TAX_DAYS and 0 < tax.amount <= d.amount * TAX_SHARE] for tax in left}
    for tax in left:
        if len(near[tax.source]) == 1:
            d = near[tax.source][0]
            if sum(d in ds for ds in near.values()) == 1:
                out[d.source] = [tax]
    return out


def _type_name(t) -> str:
    if t.kind == Kind.SPLIT:
        if not t.qty:
            return "Split"
        return f"Split {t.qty.normalize():f}-for-1" if t.qty >= 1 else f"Split 1-for-{(1 / t.qty).quantize(Decimal('0.01')).normalize():f}"
    if merger_tax(t):
        return "US tax on the VMware merger cash"
    if t.kind == Kind.WITHHOLDING:
        return "Foreign tax withheld"
    name = services.DAY_LABELS.get(t.kind, t.kind.value.lower())
    return name if t.kind in (Kind.VEST, Kind.ESPP, Kind.DRIP) else name.capitalize()


def transaction_rows(snap, fx, sources: set[str]) -> list[list]:
    """One row per transaction, oldest first, for the Transactions page's export: as calculated, with its CAD amounts, the
    security's running ACB and the gain of each sale. Shares sold are negative. The foreign tax on a dividend is on the
    dividend's row; without a dividend that day it keeps its own."""
    taxes = _taxes_by_dividend(snap)
    on_dividend = {x.source for d, xs in taxes.items() if d in sources for x in xs}
    after, order, sold = {}, {}, {}
    for r in snap.results.values():
        for i, x in enumerate(r.ledger):
            after[x.txn.source], order[x.txn.source] = x, i
        for d in r.dispositions:
            gain, denied = sold.get(d.source, (ZERO, ZERO))
            sold[d.source] = (gain + d.gain, denied + d.denied_loss)
    cents = lambda v: None if v is None else v.quantize(Decimal("0.01"))
    out = []
    for t in sorted((t for t in snap.txns if t.source in sources and t.source not in on_dividend), key=lambda t: (t.date, t.symbol, order.get(t.source, 0))):
        info = services.rate_info(t, fx, snap)
        rate = Decimal(1) if t.currency == "CAD" else info["rate"] if info else None
        usd = None
        if t.price and t.kind not in services.NO_MONEY:
            if t.currency == "USD":
                usd = t.price
            elif rate is not None:
                try:
                    usd = (t.price * rate / fx.rate("USD", t.date)).quantize(Decimal("0.0001"))
                except (FxError, KeyError):
                    pass
        money = t.kind not in services.NO_MONEY
        value = (t.qty * t.price if t.qty and t.price else t.amount) if money and t.kind != Kind.WITHHOLDING else None
        tax = [t] if t.kind == Kind.WITHHOLDING else taxes.get(t.source, [])
        tax_rates = [Decimal(1) if w.currency == "CAD" else (services.rate_info(w, fx, snap) or {}).get("rate") for w in tax]
        tax_cad = sum((w.amount * r for w, r in zip(tax, tax_rates)), ZERO) if tax and None not in tax_rates else None
        cad = lambda v: cents(v * rate) if rate is not None and v else None
        x, (gain, denied) = after.get(t.source), sold.get(t.source, (None, None))
        shares = None if t.kind == Kind.SPLIT or not t.qty else -t.qty if t.kind == Kind.SELL else t.qty
        out.append([t.date, _type_name(t), t.symbol, shares, t.price or None, t.currency, usd, t.fees or None, value or None,
                    rate if money else None, (info["date"] or info["source"]) if info else "",
                    cad(t.price) if money else None, cad(t.fees), cad(value),
                    sum((w.amount for w in tax), ZERO) if tax else None, cents(tax_cad),
                    x.shares_after if x else None, cents(x.acb_after) if x else None,
                    x.acb_per_share.quantize(Decimal("0.0001")) if x and x.shares_after else None,
                    cents(gain), cents(denied) or None, t.account,
                    t.note + "".join(f"{' | ' if t.note else ''}Foreign tax dated {w.date}" for w in tax if w.date != t.date)])
    return out


def transactions_xlsx(rows: list[list]) -> bytes:
    wb = Workbook()
    wb.remove(wb.active)
    ws = _sheet(wb, "Transactions", TRANSACTION_COLUMNS, rows, money_cols=(8, 9, 12, 13, 14, 15, 16, 18, 20, 21), widths={2: 22, 22: 24, 23: 60})
    ws.auto_filter.ref = ws.dimensions
    buf = io.BytesIO()
    wb.save(buf)
    return buf.getvalue()


def transactions_csv(rows: list[list]) -> bytes:
    """Starts with a byte-order mark so Excel reads the accents. Text that a spreadsheet would run as a formula gets a
    leading apostrophe."""
    def cell(v):
        if isinstance(v, Decimal):
            return f"{v.normalize():f}" if v else "0"
        if isinstance(v, str) and v[:1] in ("=", "+", "-", "@", "\t", "\r"):
            return "'" + v
        return "" if v is None else v
    buf = io.StringIO()
    w = csv.writer(buf)
    w.writerow(TRANSACTION_COLUMNS)
    w.writerows([cell(v) for v in r] for r in rows)
    return buf.getvalue().encode("utf-8-sig")


def excel(store: Store, fx, year: int, snap=None) -> bytes:
    snap = snap or services.snapshot(store, fx)
    gby = {g["year"]: g for g in services.gains_by_year(snap)}.get(year)
    inc_lines = services.income(snap, fx, year)
    docs = _docs_by_source(store)
    ystat = store.years().get(str(year), {})
    wb = Workbook()
    ws = wb.active
    ws.title = "Summary"
    rows = [
        (("DEMO — FICTIONAL DATA — " if store.is_demo else "") + f"ACB & capital gains report — tax year {year}", ""),
        ("Prepared", datetime.now().strftime("%Y-%m-%d %H:%M")),
        ("Province", snap.settings["province"]),
        ("Year status", ystat.get("status", "Not started")),
        ("", ""),
        (f"Capital gains ({provinces.forms(snap.settings['province'])['schedule_long']})", ""),
        ("Number of dispositions", gby["sales"] if gby else 0),
        ("Proceeds of disposition (CAD)", gby["proceeds"] if gby else ZERO),
        ("Adjusted cost base (CAD)", gby["acb"] if gby else ZERO),
        ("Outlays and expenses: selling fees (CAD)", gby["outlays"] if gby else ZERO),
        ("Net capital gain / (loss) (CAD)", gby["gain"] if gby else ZERO),
        ("Superficial losses denied (added to ACB)", gby["denied"] if gby else ZERO),
        ("Taxable capital gain (CAD)", gby["taxable"] if gby else ZERO),
        ("", ""),
        ("Dividend income (CAD, payment-date FX)", ""),
    ]
    for l in inc_lines:
        rows.append((f"  {l.symbol} ({l.dividend_type}) gross", l.gross_cad))
        rows.append((f"  {l.symbol} foreign tax withheld", l.withheld_cad))
    if vmw := services.vmware_tax(snap, fx, year):
        rows += [("", ""), (f"{vmw['label']} (CAD): not a dividend", vmw["cad"]), (f"  {vmw['why']}", "")]
    rows += [("", ""), ("Holdings at year end", "")]
    for sym, r in snap.results.items():
        last = [x for x in r.ledger if x.txn.date.year <= year]
        if last:
            rows.append((f"  {sym}: {last[-1].shares_after.normalize():f} shares, ACB/share "
                         f"{last[-1].acb_per_share:,.2f}", last[-1].acb_after))
    cost = services.foreign_cost(snap, year)
    if cost:
        rows += [("", ""), ("Foreign shares: highest total cost in the year (for form T1135)", cost["total"])]
        rows += [(f"  {sym}, on {cost['date']}", v) for sym, v in cost["by"].items()]
    rows += [("", ""), ("Method notes", "")] + [(f"• {n}", "") for n in method_notes(snap, year)]
    if ystat.get("notes"):
        rows += [("", ""), ("Notes", ystat["notes"])]
    for r in rows:
        _append(ws, r)
    ws["A1"].font = Font(bold=True, size=14)
    for c in ("A6", "A15"):
        ws[c].font = Font(bold=True)
    for row in ws.iter_rows(min_col=2, max_col=2):
        row[0].number_format = MONEY
    ws.column_dimensions["A"].width = 70
    ws.column_dimensions["B"].width = 20
    for row in ws.iter_rows(min_col=1, max_col=1):
        row[0].alignment = Alignment(wrap_text=True, vertical="top")

    disp = services.dispositions(snap, year)
    sells = {t.source: t for t in snap.txns if t.kind == Kind.SELL}

    def sale_rate(d):
        t = sells.get(d.source)
        info = services.rate_info(t, fx, snap) if t else None
        if not t or t.currency == "CAD":
            return [t.currency if t else "", 1 if t else None, "", ""]
        return [t.currency, info["rate"] if info else None, info["date"] if info and info["date"] else "",
                info["source"] if info else "no rate"]
    _sheet(wb, provinces.forms(snap.settings["province"])["sheet"],
           ["Security", "Shares", "Shares on broker slip (before split)", "Trade date", "Settlement date", "Proceeds", "ACB", "Outlays (selling fees)", "Gain/(loss) before SL",
            "Superficial loss denied", "Reported gain/(loss)", "s.47(3) designated", "Type", "Notes",
            "Currency", "FX rate (to CAD)", "FX date used", "Rate source"],
           [[s, d.qty, splits.broker_qty(s, d.trade_date, d.qty), d.trade_date, d.settle_date, d.proceeds, d.acb, d.outlays, d.raw_gain, d.denied_loss, d.gain,
             "yes, s.47(3)/s.7(1.31)" if d.designated_47_3 else "", d.kind, " | ".join(d.warnings)] + sale_rate(d)
            for s, d in disp]
           + ([["Total", sum(d.qty for _, d in disp), None, None, None]
               + [sum(getattr(d, a) for _, d in disp) for a in ("proceeds", "acb", "outlays", "raw_gain",
                                                               "denied_loss", "gain")]
               + ["", "", ""]] if disp else []),
           money_cols=(6, 7, 8, 9, 10, 11), widths={3: 20, 14: 60})

    led = []
    estimated = {t.source for t, _ in snap.provisional}
    for sym, r in snap.results.items():
        for x in r.ledger:
            if x.txn.date.year > year:
                continue
            t = x.txn
            fxd = fx.rate_date(t.currency, fx_date(t, bool(snap.settings["fx_settlement"]))) if t.currency != "CAD" and t.fx is None else None
            led.append([sym, t.date, t.kind.value, t.account, x.shares_change, t.price or t.amount or None, t.currency,
                        x.fx, f"{fxd} (estimate: rate not published yet)" if t.source in estimated else fxd or ("override" if t.fx is not None and t.currency != "CAD" else ""), x.acb_change,
                        x.shares_after, x.acb_after, x.acb_per_share, x.gain, x.note, t.note, t.source,
                        "; ".join(docs.get(t.source, []))])
    _sheet(wb, "ACB ledger (all years)",
           ["Security", "Date", "Event", "Account", "Shares Δ", "Price/amount", "Currency", "FX rate", "FX date used",
            "ACB Δ (CAD)", "Shares", "ACB (CAD)", "ACB/share", "Gain/(loss)", "Calculation note", "Source note",
            "Transaction id", "Supporting documents"],
           led, money_cols=(10, 12, 13, 14), widths={15: 40, 16: 50, 17: 28, 18: 40})

    div_rows = []
    for t in snap.txns:
        if t.date.year == year and t.kind in (Kind.DIVIDEND, Kind.WITHHOLDING):
            rate = t.fx if t.fx is not None else fx.rate(t.currency, t.date)
            div_rows.append([t.date, t.symbol, "US tax on the VMware merger cash (not a dividend)" if merger_tax(t) else t.kind.value, t.account, t.amount, t.currency, rate,
                             t.amount * rate, "; ".join(docs.get(t.source, []))])
    _sheet(wb, "Dividends & foreign tax",
           ["Date", "Security", "Type", "Account", "Amount", "Currency", "FX rate", "Amount CAD", "Documents"],
           div_rows, money_cols=(5, 8))

    trows = []
    for t in snap.txns:
        if t.date.year != year:
            continue
        info = services.rate_info(t, fx, snap)
        rate = Decimal(1) if t.currency == "CAD" else info["rate"] if info else None
        value = t.qty * t.price if t.qty and t.price else t.amount
        trows.append(list(journal.txn_to_row(t).values()) + ["; ".join(docs.get(t.source, []))]
                     + [rate, (info["date"] or "") if info else "", info["source"] if info else ("" if t.currency == "CAD" else "no rate"),
                        (value * rate).quantize(Decimal("0.01")) if rate is not None and value else None,
                        (t.fees * rate).quantize(Decimal("0.01")) if rate is not None and t.fees else None])
    _sheet(wb, f"Transactions {year}", journal.COLUMNS + ["documents", "FX rate (to CAD)", "FX date used", "Rate source",
                                                          "Value CAD (qty × price, or amount)", "Fees CAD"], trows)

    _sheet(wb, "Documents", ["File", "SHA-256", "Uploaded", "Size (bytes)", "Linked transactions", "Note"],
           [[d["name"], d["sha256"], d["uploaded_at"], d["size"], len(d["links"]), d.get("note", "")]
            for d in store.documents().values()], widths={2: 66})

    _sheet(wb, "Change log", ["When", "Action", "Details"],
           [[a["at"], a["action"], json.dumps({k: v for k, v in a.items() if k not in ("at", "action")})[:30000]]
            for a in store.audit()], widths={3: 120})

    buf = io.BytesIO()
    wb.save(buf)
    return buf.getvalue()


def summary_html(store: Store, fx, year: int, autoprint: bool = False, snap=None) -> str:
    """The one-page summary as HTML (converted to PDF by `pdf`, or printed by the browser edition)."""
    snap = snap or services.snapshot(store, fx)
    g = {x["year"]: x for x in services.gains_by_year(snap)}.get(year)
    disp = services.dispositions(snap, year)
    inc = services.income(snap, fx, year)
    ystat = store.years().get(str(year), {})
    e = html.escape
    m = lambda v: f"{v:,.2f}"
    rows = "".join(
        f"<tr><td>{e(s)}</td><td>{d.trade_date}</td><td>{d.settle_date}</td><td class=n>{d.qty.normalize():f}"
        + (f"<br><small>{b.normalize():f} before split</small>" if (b := splits.broker_qty(s, d.trade_date, d.qty)) else "")
        + "</td>"
        f"<td class=n>{m(d.proceeds)}</td><td class=n>{m(d.acb)}</td><td class=n>{m(d.outlays)}</td>"
        f"<td class=n>{m(d.denied_loss) if d.denied_loss else ''}</td><td class=n><b>{m(d.gain)}</b></td>"
        f"<td>{'s.47(3) / s.7(1.31)' if d.designated_47_3 else ''}</td></tr>" for s, d in disp)
    divs = "".join(f"<tr><td>{e(l.symbol)}</td><td>{e(l.dividend_type)}</td><td class=n>{m(l.gross_cad)}</td>"
                   f"<td class=n>{m(l.withheld_cad)}</td></tr>" for l in inc)
    v = services.vmware_tax(snap, fx, year)
    vmw = f"<h2>{e(v['label'])}: {m(v['cad'])} CAD</h2><p>{e(v['why'])}</p>" if v else ""
    notes = "".join(f"<li>{e(n)}</li>" for n in method_notes(snap, year))
    tot = (f"<tr class=t><td colspan=3>Total</td><td class=n>{g['shares'].normalize():f}</td><td class=n>{m(g['proceeds'])}</td><td class=n>{m(g['acb'])}</td>"
           f"<td class=n>{m(g['outlays'])}</td><td class=n>{m(g['denied'])}</td><td class=n><b>{m(g['gain'])}</b></td>"
           "<td></td></tr>") if g else ""
    doc = f"""<html><head><style>
      @page {{ size: letter landscape; margin: 14mm; @bottom-right {{ content: "Page " counter(page) " of " counter(pages); font-size: 8pt; color: #666 }} }}
      body {{ font-family: sans-serif; font-size: 9pt; color: #111 }}
      h1 {{ font-size: 15pt; margin: 0 }} h2 {{ font-size: 11pt; margin: 14px 0 4px }}
      .muted {{ color: #555 }} table {{ border-collapse: collapse; width: 100% }}
      th, td {{ border-bottom: 1px solid #ddd; padding: 3px 5px; text-align: left }} th {{ background: #eef2f8 }}
      td.n, th.n {{ text-align: right; font-variant-numeric: tabular-nums }} tr.t td {{ font-weight: bold; border-top: 2px solid #333 }}
      .kpis {{ display: flex; gap: 10px }} .kpi {{ border: 1px solid #ddd; border-radius: 6px; padding: 6px 10px }}
      .kpi b {{ display: block; font-size: 13pt }}
    </style></head><body>
    {'<div style="background:#6250d6;color:#fff;padding:4px 8px;font-weight:bold;margin-bottom:6px">DEMO — fictional companies and numbers</div>' if store.is_demo else ''}
    <h1>Capital gains summary — tax year {year}</h1>
    <div class=muted>Prepared {datetime.now():%Y-%m-%d} · Province: {e(snap.settings['province'])} · Status: {e(ystat.get('status', 'Not started'))}</div>
    <div class=kpis style="margin-top:10px">
      <div class=kpi>Net capital gain (CAD)<b>{m(g['gain']) if g else '0.00'}</b></div>
      <div class=kpi>Taxable ({Decimal(str(snap.settings['inclusion_rate'])):.0%})<b>{m(g['taxable']) if g else '0.00'}</b></div>
      <div class=kpi>Dispositions<b>{g['sales'] if g else 0}</b></div>
      <div class=kpi>Superficial losses denied<b>{m(g['denied']) if g else '0.00'}</b></div>
    </div>
    <h2>Dispositions ({provinces.forms(snap.settings['province'])['schedule_short']})</h2>
    <table><tr><th>Security</th><th>Trade date</th><th>Settled</th><th class=n>Shares</th><th class=n>Proceeds</th>
      <th class=n>ACB</th><th class=n>Outlays (selling fees)</th><th class=n>Superficial denied</th><th class=n>Gain/(loss)</th><th></th></tr>{rows}{tot}</table>
    <h2>Dividend income and foreign tax (CAD)</h2>
    <table><tr><th>Security</th><th>Type</th><th class=n>Gross</th><th class=n>Foreign tax withheld</th></tr>{divs or '<tr><td colspan=4>None</td></tr>'}</table>
    <p class=muted>Only dividends recorded in this tool (imported broker files). Report dividend income from your {provinces.forms(snap.settings['province'])['slips']} slips, which also cover accounts not imported here.</p>
    {vmw}
    <h2>Method</h2><ul>{notes}</ul>
    {'<h2>Notes</h2><p>' + e(ystat['notes']) + '</p>' if ystat.get('notes') else ''}
    <p class=muted>Full detail (ACB ledger with FX rates, every transaction, document index, change log) is in the accompanying Excel workbook.</p>
    </body></html>"""
    if autoprint:
        doc = doc.replace("</body>", "<script>window.addEventListener('load', () => setTimeout(() => window.print(), 300));"
                                     "</script></body>")
    return doc


def pdf(store: Store, fx, year: int, snap=None) -> bytes:
    from weasyprint import HTML
    return HTML(string=summary_html(store, fx, year, snap=snap)).write_pdf()


def package(store: Store, fx, year: int) -> bytes:
    snap = services.snapshot(store, fx)
    year_sources = {t.source for t in snap.txns if t.date.year <= year}
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as z:
        z.writestr(f"ACB_{year}.xlsx", excel(store, fx, year, snap))
        try:
            z.writestr(f"ACB_{year}_summary.pdf", pdf(store, fx, year, snap))
        except ImportError:                      # browser edition: no PDF engine, include the printable page
            z.writestr(f"ACB_{year}_summary.html", summary_html(store, fx, year, snap=snap))
        z.write(store.journal_path, "data/journal.csv")
        if (store.root / "audit.jsonl").exists():
            z.write(store.root / "audit.jsonl", "data/audit.jsonl")
        index = []
        for d in store.documents().values():
            if set(d["links"]) & year_sources or not d["links"]:
                z.write(store.stored_file(d["stored"]), f"documents/{d['stored']}")
                index.append(f"{d['stored']}\tsha256={d['sha256']}\tuploaded={d['uploaded_at']}\tlinks={len(d['links'])}")
        z.writestr("documents/INDEX.txt", "\n".join(index) + "\n")
        z.writestr("README.txt", ("DEMO PACKAGE: FICTIONAL DATA\n\n" if store.is_demo else "") + (
            f"Audit package for tax year {year}, generated {datetime.now():%Y-%m-%d %H:%M}.\n\n"
            f"ACB_{year}.xlsx          summary, sales (Schedule 3/G), full ACB ledger with FX rates and dates,\n"
            "                        dividends, transactions, document index, change log\n"
            f"ACB_{year}_summary.pdf   one-page summary for the return (.html in the browser edition)\n"
            "data/journal.csv        every transaction (source of truth)\n"
            "data/audit.jsonl        every change made, with before/after values\n"
            "documents/              original broker files, unchanged (SHA-256 in INDEX.txt)\n"))
    return buf.getvalue()
