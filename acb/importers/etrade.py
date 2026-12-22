"""E*TRADE (Morgan Stanley at Work) stock plan files, and the VMware -> Broadcom merger.

Files (all from E*TRADE Stock Plan -> My Account / Documents):
- Benefit History, expanded (.xlsx): ESPP purchases (with the market value on the purchase date) and RSU
  releases (net shares; the market value at release is on each release confirmation, not in this file).
- Gains & Losses, expanded (.xlsx), one per year: every sale, lot by lot.
- The client statement covering the merger (Oct-Nov 2023, PDF): which VMware shares became cash and which
  became Broadcom shares, fees and US tax withheld.

After the merger E*TRADE relabels the old VMware rows as AVGO. Rows dated before the merger closed are
VMware (VMW) and are imported as such; AVGO rows after it are put on today's post-split basis.
"""
from __future__ import annotations

import hashlib
import re
from datetime import date, datetime, timedelta
from decimal import Decimal
from pathlib import Path

from ..engine import CASH_IN_LIEU
from ..models import Kind, Txn
from . import splits

MERGER_CLOSE = date(2023, 11, 22)          # Broadcom completed the VMware acquisition
STOCK_RATIO = Decimal("0.2520")            # AVGO shares per VMware share (stock consideration, pre-split)
CASH_PER_SHARE = Decimal("142.50")         # USD per VMware share (cash consideration)
AVGO_FMV_AT_CLOSE = Decimal("979.50")      # USD per pre-split AVGO share used in Broadcom's Form 8937 (check it)
ACCOUNT = "E*TRADE Stock Plan"
RELEASE_FMV_NOTE = "market value at release needed"
GAIN_FMV_NOTE = "from the taxable gain in Benefit History"   # replaced by a release confirmation's exact value

# VMware special dividends (US$ per share). The US treated part of each as a return of capital; in Canada a distribution
# from a US company is normally a dividend in full (no ACB change). Sources: VMware 8-K filings.
SPECIAL_DIVIDENDS = [
    {"paid": date(2018, 12, 28), "record": date(2018, 12, 27), "per_share": Decimal("26.81"), "us_roc": "39.61%"},
    {"paid": date(2021, 11, 1), "record": date(2021, 10, 29), "per_share": Decimal("27.40"), "us_roc": "about 60%"},
]


def special_dividend_source(d: dict) -> str:
    return f"vmw-special-div:{d['paid'].isoformat()}"


def _d(v) -> date | None:
    if isinstance(v, datetime):
        return v.date()
    if isinstance(v, date):
        return v
    s = str(v or "").strip()
    for fmt in ("%m/%d/%Y", "%d-%b-%Y", "%Y-%m-%d"):
        try:
            return datetime.strptime(s, fmt).date()
        except ValueError:
            pass
    return None


def _n(v) -> Decimal:
    s = str(v if v is not None else "").replace("$", "").replace(",", "").strip()
    try:
        return Decimal(s) if s and s != "--" else Decimal(0)
    except ArithmeticError:
        return Decimal(0)


# Between the merger and the July 2024 split a Broadcom share cost US$900 to 1,900, so US$90 to 190 on today's basis:
# a row priced below this was downloaded after the split and already restated by E*TRADE.
_AVGO_RESTATED_BELOW = Decimal(400)


def _today_basis(t: Txn) -> bool:
    """Put a row dated before a split on today's shares. False if there was nothing to change."""
    if splits.factor(t.symbol, t.date) == 1 or (t.symbol == "AVGO" and 0 < t.price < _AVGO_RESTATED_BELOW):
        return False
    splits.restate(t)
    return True


def _symbol(sym: str, d: date) -> str:
    sym = (sym or "").strip().upper()
    return "VMW" if sym in ("AVGO", "VMW") and d < MERGER_CLOSE else sym


def _src(*parts) -> str:
    return "etrade:" + hashlib.sha1("|".join(map(str, parts)).encode()).hexdigest()[:16]


def _rsu_src(grant: str, d: date, qty: Decimal) -> str:
    """Same id for a release whether it comes from Benefit History or from its release confirmation."""
    return _src("rsu", grant, d, f"{Decimal(qty).normalize():f}")


def _sheets(path: Path) -> dict[str, list[tuple]]:
    import openpyxl
    wb = openpyxl.load_workbook(path, read_only=True, data_only=True)
    try:
        return {ws.title: [tuple(r) for r in ws.iter_rows(values_only=True)] for ws in wb.worksheets}
    finally:
        wb.close()


def detect_xlsx(path: Path) -> str | None:
    try:
        sheets = _sheets(path)
    except Exception:
        return None
    first = {name: (rows[0] if rows else ()) for name, rows in sheets.items()}
    if any(r[:2] == ("Record Type", "Symbol") and "Date Sold" in r for r in first.values()):
        return "etrade-gains-losses"
    if {"ESPP", "Restricted Stock"} & set(sheets) and any(r[:1] == ("Record Type",) for r in first.values()):
        return "etrade-benefit-history"
    return None


def parse_xlsx(path: Path) -> tuple[list[Txn], list[str]]:
    kind = detect_xlsx(path)
    if kind == "etrade-gains-losses":
        return parse_gains_losses(path)
    if kind == "etrade-benefit-history":
        return parse_benefit_history(path)
    return [], [f"{path.name}: not a recognised E*TRADE spreadsheet."]


def parse_gains_losses(path: Path) -> tuple[list[Txn], list[str]]:
    rows = next(iter(_sheets(path).values()))
    head = list(rows[0])
    col = {name: head.index(name) for name in ("Record Type", "Symbol", "Quantity", "Date Sold", "Total Proceeds")}
    sales: dict[tuple, list] = {}
    for r in rows[1:]:
        if not r or r[col["Record Type"]] != "Sell":
            continue
        d = _d(r[col["Date Sold"]])
        if not d:
            continue
        sym = _symbol(str(r[col["Symbol"]]), d)
        s = sales.setdefault((sym, d), [Decimal(0), Decimal(0), 0])
        s[0] += _n(r[col["Quantity"]])
        s[1] += _n(r[col["Total Proceeds"]])
        s[2] += 1
    txns, adjusted = [], 0
    for (sym, d), (qty, proceeds, lots) in sorted(sales.items(), key=lambda kv: kv[0][1]):
        t = Txn(date=d, kind=Kind.SELL, symbol=sym, qty=qty.quantize(Decimal("0.0001")),
                price=(proceeds / qty).quantize(Decimal("0.000001")) if qty else Decimal(0), currency="USD",
                account=ACCOUNT, source=_src("gl", sym, d, qty, proceeds),
                note=f"E*TRADE sale: {lots} lot(s), proceeds US${proceeds:,.2f}"
                     + (" (VMware shares; E*TRADE now shows them as AVGO)" if sym == "VMW" else ""))
        if sym == "AVGO" and MERGER_CLOSE <= d <= MERGER_CLOSE + timedelta(days=10) and qty < 1:
            t.note += " " + CASH_IN_LIEU
        adjusted += _today_basis(t)
        txns.append(t)
    warnings = [f"{path.name}: {len(txns)} sale(s) read (lots of the same day added together)."]
    if any(t.symbol == "VMW" for t in txns):
        warnings.append("Sales before the Broadcom merger (Nov 22, 2023) are VMware (VMW) shares, though E*TRADE "
                        "now labels them AVGO.")
    if adjusted:
        warnings.append(f"{adjusted} AVGO sale(s) before the 2024 10-for-1 split were converted to today's share basis.")
    return txns, warnings


def _release_values(rs: list[tuple]) -> dict[tuple[str, date], Decimal]:
    """{(grant, release date): market value per share} from the Restricted Stock sheet's tax rows: each vest period's
    taxable gain (all jurisdictions' rows are the same gain, so one is used) divided by the shares vested that day.
    The sheet repeats some column names, so the vest-schedule columns are found after "Vest Date"."""
    h = list(rs[0])
    try:
        kind, grant_c, period_c, date_c = h.index("Record Type"), h.index("Grant Number"), h.index("Vest Period"), \
            h.index("Vest Date")
        vested_c, gain_c = h.index("Vested Qty.", date_c), h.index("Taxable Gain")
        ev_date, ev_type, ev_qty = h.index("Date"), h.index("Event Type"), h.index("Qty. or Amount")
    except ValueError:
        return {}
    when, gain, vested = {}, {}, {}
    for r in rs[1:]:
        if not r:
            continue
        g = str(r[grant_c] or "")
        if r[kind] == "Vest Schedule":
            when[(g, r[period_c])] = (_d(r[date_c]), _n(r[vested_c]))
        elif r[kind] == "Tax Withholding" and (g, r[period_c]) not in gain:
            gain[(g, r[period_c])] = _n(r[gain_c])
        elif r[kind] == "Event" and str(r[ev_type]).strip().lower() == "shares vested":
            vested[(g, _d(r[ev_date]))] = _n(r[ev_qty])
    out = {}
    for (g, period), total in gain.items():
        d, sched_qty = when.get((g, period), (None, Decimal(0)))
        qty = vested.get((g, d)) or sched_qty
        if d and qty and total > 0:
            out[(g, d)] = (total / qty).quantize(Decimal("0.0001"))
    return out


def parse_benefit_history(path: Path) -> tuple[list[Txn], list[str]]:
    sheets = _sheets(path)
    txns, warnings = [], []
    espp = sheets.get("ESPP", [])
    if espp:
        h = list(espp[0])
        c = {k: h.index(k) for k in ("Record Type", "Symbol", "Purchase Date", "Purchase Price", "Purchased Qty.",
                                     "Net Shares", "Purchase Date FMV")}
        for r in espp[1:]:
            if not r or r[c["Record Type"]] != "Purchase":
                continue
            d = _d(r[c["Purchase Date"]])
            qty, paid, fmv = _n(r[c["Net Shares"]]) or _n(r[c["Purchased Qty."]]), _n(r[c["Purchase Price"]]), \
                _n(r[c["Purchase Date FMV"]])
            if not d or not qty:
                continue
            sym = _symbol(str(r[c["Symbol"]]), d)
            txns.append(Txn(date=d, kind=Kind.ESPP, symbol=sym, qty=qty, price=fmv, amount=(paid * qty).quantize(Decimal("0.01")),
                            currency="USD", account=ACCOUNT, source=_src("espp", sym, d, qty, paid),
                            note=f"E*TRADE ESPP purchase: paid US${paid}/sh, market value US${fmv}/sh"))
    rs = sheets.get("Restricted Stock", [])
    releases = priced = 0
    if rs:
        h = list(rs[0])
        c = {k: h.index(k) for k in ("Record Type", "Symbol", "Grant Number", "Date", "Event Type", "Qty. or Amount")}
        fmv = _release_values(rs)
        sym_raw = ""
        for r in rs[1:]:
            if not r:
                continue
            if r[c["Record Type"]] == "Grant":
                sym_raw = str(r[c["Symbol"]] or "")
            elif r[c["Record Type"]] == "Event" and str(r[c["Event Type"]]).strip().lower() == "shares released":
                d, qty, grant = _d(r[c["Date"]]), _n(r[c["Qty. or Amount"]]), str(r[c["Grant Number"]] or "")
                if not d or not qty:
                    continue
                sym = _symbol(sym_raw, d)
                releases += 1
                value = fmv.get((grant, d), Decimal(0))
                priced += bool(value)
                txns.append(Txn(date=d, kind=Kind.VEST, symbol=sym, qty=qty, price=value, currency="USD",
                                account=ACCOUNT, lot=f"{grant}@{d.isoformat()}", source=_rsu_src(grant, d, qty),
                                note=f"E*TRADE RSU release, grant {grant}: {qty} net shares; " + (
                                    f"market value US${value.normalize():f}/sh {GAIN_FMV_NOTE} (taxable gain / shares "
                                    "vested; a release confirmation gives the exact value)" if value else
                                    f"{RELEASE_FMV_NOTE} (on the release confirmation)")))
    adjusted = [t for t in txns if _today_basis(t)]
    if adjusted:
        blank = sum(not t.price for t in adjusted)
        warnings.append(f"{len(adjusted)} Broadcom row(s) before the 2024 10-for-1 split were converted to today's shares "
                        "(e.g. 6 shares at US$1,300 become 60 at US$130)."
                        + (f" {blank} of them have no price to confirm which shares the file uses: compare them with your "
                           "release confirmations." if blank else ""))
    if txns:
        warnings.append(f"{path.name}: {sum(t.kind == Kind.ESPP for t in txns)} ESPP purchase(s) and {releases} RSU "
                        "release(s) read. Sales come from the Gains & Losses files, not from this one.")
    if priced:
        warnings.append(f"{priced} RSU release(s) got their market value from the taxable gain in this file (taxable gain "
                        "/ shares vested). Release confirmations (PDF) are optional: they give the exact value and "
                        "replace it.")
    if releases > priced:
        warnings.append(f"{releases - priced} RSU release(s) have no market value in this file: enter the price per "
                        "share on the release date (from each release confirmation) in Price, or import the release "
                        "confirmations.")
    if any(t.symbol == "VMW" for t in txns):
        warnings.append("Rows before the Broadcom merger (Nov 22, 2023) are VMware (VMW) shares, though E*TRADE now "
                        "labels them AVGO. Their conversion to Broadcom is added with the merger statement or the "
                        "VMware merger page.")
    if "OSPS" in sheets:
        warnings.append("The OSPS sheet (Broadcom shares received in the merger) isn't imported: the merger statement "
                        "or the VMware merger page records them.")
    return txns, warnings


# ------------------------------------------------------------------ the merger itself
def merger_rows(cash_shares: Decimal, stock_shares: Decimal, avgo_fmv: Decimal = AVGO_FMV_AT_CLOSE,
                fees: Decimal = Decimal(0), us_tax: Decimal = Decimal(0), cash: Decimal | None = None,
                day: date = MERGER_CLOSE, account: str = ACCOUNT) -> list[Txn]:
    """Canadian view of the merger (taxable exchange): all VMware shares are disposed of for the cash plus the
    market value of the Broadcom shares received; those Broadcom shares start with that value as their ACB."""
    vmw = cash_shares + stock_shares
    cash = cash if cash is not None else cash_shares * CASH_PER_SHARE
    avgo = stock_shares * STOCK_RATIO                       # pre-split, including the fraction paid in cash
    proceeds = cash + avgo * avgo_fmv
    key = f"{day}|{cash_shares}|{stock_shares}"
    rows = [Txn(date=day, kind=Kind.SELL, symbol="VMW", qty=vmw, price=(proceeds / vmw).quantize(Decimal("0.000001")),
                fees=fees, currency="USD", account=account, source=_src("merger-vmw", key),
                note=(f"VMware merger: {cash_shares.normalize():f} sh for cash (US${cash:,.2f}) + "
                      f"{stock_shares.normalize():f} sh for {avgo.normalize():f} AVGO at US${avgo_fmv}: taxable "
                      "exchange in Canada (confirm with your accountant)")),
            Txn(date=day, kind=Kind.BUY, symbol="AVGO", qty=avgo, price=avgo_fmv, currency="USD", account=account,
                source=_src("merger-avgo", key),
                note=f"Received in the VMware merger ({stock_shares.normalize():f} VMW x {STOCK_RATIO}); ACB = market "
                     f"value at closing US${avgo_fmv}")]
    splits.restate(rows[1])
    if us_tax:
        rows.append(Txn(date=day, kind=Kind.WITHHOLDING, symbol="VMW", amount=us_tax, currency="USD", account=account,
                        source=_src("merger-tax", key),
                        note="US tax withheld on the merger cash (treated by the US as a dividend). In Canada the cash "
                             "is sale proceeds: ask your accountant about a foreign tax credit or an IRS refund."))
    return rows


def detect_merger_statement(text: str) -> bool:
    return "VMW" in text and ("TENDER PAYMENT" in text or "UNACCEPTED SHARES" in text) and "BROADCOM" in text


def parse_merger_statement(text: str, filename: str = "") -> tuple[list[Txn], list[str]]:
    flat = re.sub(r"\s+", " ", text)
    num = r"\(?([\d,]+(?:\.\d+)?)\)?"
    cash_m = re.search(rf"UNACCEPTED SHARES {num}", flat)
    stock_m = re.search(rf"PRORATED\s+([\d.]+)%\s*{num}", flat)
    if not (cash_m and stock_m):
        return [], [f"{filename}: the merger lines (unaccepted / prorated VMware shares) weren't found."]
    cash_shares, stock_shares = _n(cash_m.group(1)), _n(stock_m.group(2))
    cash_m2 = re.search(rf"EXCHANGE FOR CASH (?:SUBJECT TO SECTION 302 )?(?:CUSIP: \S+ )?{num} 142\.5000 {num}", flat)
    cash = _n(cash_m2.group(2)) if cash_m2 else None
    tax_m = re.search(rf"Tax Withholding CONTRA VMWARE, INC {num}", flat)
    fees = sum((_n(m.group(1)) for m in re.finditer(rf"VOLUNTARY REORG FEE (?:VMW SHARES \S+ )?\$?{num}", flat)),
               Decimal(0))
    rows = merger_rows(cash_shares, stock_shares, fees=fees, us_tax=_n(tax_m.group(1)) if tax_m else Decimal(0),
                       cash=cash)
    avgo = stock_shares * STOCK_RATIO
    warnings = [] if tax_m else [
        "The US tax withheld on the merger cash isn't in this document (a yearly recap doesn't show it). It's on the "
        "Oct–Nov 2023 statement: import that too, or add a Withholding row for VMW on 2023-11-22."]
    warnings += [
        f"VMware merger: {cash_shares.normalize():f} VMware shares were paid in cash and {stock_shares.normalize():f} "
        f"were exchanged for {avgo.normalize():f} Broadcom shares (prorated {stock_m.group(1)}%).",
        f"The Broadcom shares are valued at US${AVGO_FMV_AT_CLOSE} each at closing (Nov 22, 2023; US$97.95 after the "
        "2024 split), the figure in Broadcom's Form 8937 per published summaries: check it, and edit the Price if your "
        "accountant uses another value.",
        "The fraction of a Broadcom share paid in cash shows up as a small sale in your 2023 Gains & Losses file.",
        "The app treats the whole exchange as taxable in Canada. A tax deferral (rollover, subsection 85.1(5) of the "
        "Income Tax Act) might be possible for the VMware shares exchanged only for Broadcom shares: ask a tax "
        "professional before filing. With a deferral, that part's gain is reported when the Broadcom shares are sold, "
        "and they keep the cost of the VMware shares. Your VMware ACB comes from your VMware history (Benefit History + Gains & Losses, or an "
        "opening balance).",
    ]
    return rows, warnings


# ------------------------------------------------------------------ trade confirmations
CONF_PREFIX = "etrade:conf:"
_TRADE = re.compile(r"(\d{2}/\d{2}/\d{2}) (\d{2}/\d{2}/\d{2}) (?:\d+ ){0,3}([A-Z][A-Z.]{0,5}) (BUY|SELL) "
                    r"([\d,]+(?:\.\d+)?) \$([\d,]+(?:\.\d+)?)")
_CHARGE = re.compile(r"\b(COMMISSION|(?:[A-Z]+ )?FEE)S? \$([\d,]+\.\d{2})")


# Newer layout (E*TRADE from Morgan Stanley, late 2023 on): a table per trade, then its details.
_TRADE_MS = re.compile(r"Trade Date Settlement Date Quantity Price Settlement Amount (\d{2}/\d{2}/\d{4}) ?(\d{2}/\d{2}/\d{4}) ?"
                       r"([\d,]+(?:\.\d+)?) ([\d,]+\.\d+) .*?Transaction Type: ?(Sold|Bought|Sell|Buy)\b.*?"
                       r"Symbol / CUSIP / ISIN: ?([A-Z][A-Z.]{0,6}) ?/")
_MS_PRINCIPAL = re.compile(r"Principal \$?([\d,]+\.\d{2})")
_MS_NET = re.compile(r"Net Amount \$?([\d,]+\.\d{2})")
_MS_CHARGE = re.compile(r"((?:Supplemental )?(?:Transaction |Service |Handling |Regulatory )?(?:Commission|Fee)) "
                        r"\$([\d,]+\.\d{2})")


def detect_trade_confirmation(text: str) -> bool:
    flat = re.sub(r"\s+", " ", text)
    up = flat.upper()
    old = "TRADE CONFIRMATION" in up and "NET AMOUNT" in up and "E*TRADE" in up and bool(_TRADE.search(flat))
    return old or ("E*TRADE" in up and "NET AMOUNT" in up and bool(_TRADE_MS.search(flat)))


def _parse_ms(flat: str, plan: bool) -> list[Txn]:
    """The newer layout: fees = the difference between principal and net amount (commission and every fee)."""
    found = list(_TRADE_MS.finditer(flat))
    txns = []
    for i, m in enumerate(found):
        block = flat[m.end(): found[i + 1].start() if i + 1 < len(found) else len(flat)]
        d = datetime.strptime(m.group(1), "%m/%d/%Y").date()
        settle = datetime.strptime(m.group(2), "%m/%d/%Y").date()
        qty, price = _n(m.group(3)), _n(m.group(4))
        kind = Kind.SELL if m.group(5) in ("Sold", "Sell") else Kind.BUY
        principal = _n(p.group(1)) if (p := _MS_PRINCIPAL.search(block)) else (qty * price).quantize(Decimal("0.01"))
        net = _n(n.group(1)) if (n := _MS_NET.search(block.split("Trade Date Settlement Date", 1)[0])) else principal
        fees = abs(principal - net)
        charges = [(name, _n(v)) for name, v in _MS_CHARGE.findall(block.split("Net Amount", 1)[0])]
        sym = _symbol(m.group(6), d)
        t = Txn(date=d, kind=kind, symbol=sym, qty=qty, price=price, fees=fees, currency="USD",
                account=ACCOUNT if plan else "E*TRADE",
                source=CONF_PREFIX + _src("conf", sym, d, kind.value, qty, price, fees)[len("etrade:"):],
                note=f"E*TRADE trade confirmation: {kind.value.lower()} {qty.normalize():f} @ US${price.normalize():f}, "
                     f"settled {settle}" + "".join(f", {n.lower()} US${v:,.2f}" for n, v in charges))
        _today_basis(t)
        txns.append(t)
    return txns


def parse_trade_confirmation(text: str, filename: str = "") -> tuple[list[Txn], list[str]]:
    """E*TRADE trade confirmations (one trade or several in one PDF): trade date, buy/sell, shares, price per
    share, and the commission and fees, which the Gains & Losses file doesn't give."""
    flat = re.sub(r"\s+", " ", text)
    found = list(_TRADE.finditer(flat))
    txns = []
    for i, m in enumerate(found):
        block = flat[m.end(): found[i + 1].start() if i + 1 < len(found) else len(flat)]
        block = block.split("NET AMOUNT", 1)[0] + "NET AMOUNT"
        d = datetime.strptime(m.group(1), "%m/%d/%y").date()
        settle = datetime.strptime(m.group(2), "%m/%d/%y").date()
        qty, price = _n(m.group(5)), _n(m.group(6))
        charges = [(name, _n(v)) for name, v in _CHARGE.findall(block)]
        fees = sum((v for _, v in charges), Decimal(0))
        sym = _symbol(m.group(3), d)
        kind = Kind.SELL if m.group(4) == "SELL" else Kind.BUY
        plan = "Stock Plan" in block[:40]
        t = Txn(date=d, kind=kind, symbol=sym, qty=qty, price=price, fees=fees, currency="USD",
                account=ACCOUNT if plan else "E*TRADE", source=CONF_PREFIX + _src("conf", sym, d, kind.value, qty, price,
                                                                               fees)[len("etrade:"):],
                note=f"E*TRADE trade confirmation: {kind.value.lower()} {qty.normalize():f} @ US${price.normalize():f}, "
                     f"settled {settle}" + "".join(f", {n.lower()} US${v:,.2f}" for n, v in charges))
        _today_basis(t)
        txns.append(t)
    if not found:
        txns = _parse_ms(flat, True)               # the E*TRADE files the app reads are the stock plan account's
    warnings = [f"{filename}: {len(txns)} trade(s) read." if txns else
                f"{filename}: no trade found in this confirmation."]
    return txns, warnings


def match_confirmations(found: list[Txn], existing: list[Txn], prefix: str = CONF_PREFIX,
                        account: str | None = None) -> list[tuple[Txn, list[Txn]]]:
    """Sales already imported from Gains & Losses that these confirmations describe: (existing sale, its trades).
    Gains & Losses adds up the trades of one day, so the trades of a day are matched together first, then one by one.
    `account` limits the match to sales of that account (another broker's sale is never completed by mistake)."""
    pool = [x for x in existing if x.kind == Kind.SELL and not x.source.startswith(prefix)
            and (account is None or x.account == account)]
    used: set[int] = set()
    out = []
    groups: dict[tuple, list[Txn]] = {}
    for t in found:
        if t.kind == Kind.SELL:
            groups.setdefault((t.symbol, t.date), []).append(t)
    for (sym, d), ts in groups.items():
        total = sum((t.qty for t in ts), Decimal(0))
        x = next((x for x in pool if id(x) not in used and x.symbol == sym and x.date == d and x.qty == total), None)
        if x is not None:
            used.add(id(x)); out.append((x, ts)); continue
        for t in ts:
            x = next((x for x in pool if id(x) not in used and x.symbol == sym and x.date == d and x.qty == t.qty), None)
            if x is not None:
                used.add(id(x)); out.append((x, [t]))
    return out


def covered_by_confirmations(sales: list[Txn], existing: list[Txn], prefix: str = CONF_PREFIX) -> list[Txn]:
    """Gains & Losses sales whose trades are already in from confirmations (same stock, day and total shares)."""
    conf: dict[tuple, Decimal] = {}
    for x in existing:
        if x.kind == Kind.SELL and x.source.startswith(prefix):
            conf[(x.symbol, x.date)] = conf.get((x.symbol, x.date), Decimal(0)) + x.qty
    return [t for t in sales if t.kind == Kind.SELL and conf.get((t.symbol, t.date)) == t.qty]


# ------------------------------------------------------------------ RSU release confirmations
def detect_release(text: str) -> bool:
    return "RELEASE CONFIRMATION" in text.upper() and "Market Value Per Share" in text and "Release Date" in text


def parse_release(text: str, filename: str = "") -> tuple[list[Txn], list[str]]:
    """One or more "Employee Stock Plan Release Confirmation"s: release date, shares issued (after the shares
    withheld for tax) and the market value per share, which is the ACB of the shares received."""
    flat = re.sub(r"\s+", " ", text)
    txns = []
    for block in re.split(r"Release Summary", flat)[1:]:
        g = lambda rx: (m.group(1) if (m := re.search(rx, block)) else "")
        d = _d(g(r"Release Date (\d{2}-\d{2}-\d{4})").replace("-", "/"))
        fmv = _n(g(r"Market Value Per Share \$?([\d,.]+)"))
        issued = _n(g(r"Shares Issued ([\d,.]+)")) or _n(g(r"Shares Released ([\d,.]+)"))
        released = _n(g(r"Shares Released ([\d,.]+)"))
        grant = g(r"Award Number (\S+)")
        sym = g(r"\(([A-Z.]{1,6})\) Award Number") or "AVGO"
        if not (d and fmv and issued):
            continue
        sym = _symbol(sym, d)
        t = Txn(date=d, kind=Kind.VEST, symbol=sym, qty=issued, price=fmv, currency="USD", account=ACCOUNT,
                lot=f"{grant}@{d.isoformat()}", source=_rsu_src(grant, d, issued),
                note=f"E*TRADE RSU release, grant {grant}: {released.normalize():f} released, "
                     f"{issued.normalize():f} received after tax, market value US${fmv.normalize():f}/sh "
                     "(release confirmation)")
        _today_basis(t)
        txns.append(t)
    warnings = [f"{filename}: {len(txns)} release(s) read." if txns else
                f"{filename}: no release found in this confirmation."]
    return txns, warnings


def fill_release_values(found: list[Txn], existing: list[Txn], exact: bool = True) -> list[tuple[Txn, Txn]]:
    """Releases already in the journal (from Benefit History) to give a value: (existing row, the release holding the
    value to set). Those without a value always; with exact=True (a release confirmation), also those valued from the
    taxable gain. The release is on today's split basis: its shares are set with its price."""
    by_src = {t.source: t for t in existing if t.kind == Kind.VEST}
    out = []
    for f in found:
        x = by_src.get(f.source)
        if x is None or not f.price:
            continue
        if not x.price or (exact and GAIN_FMV_NOTE in (x.note or "") and x.price != f.price):
            out.append((x, f))
    return out
