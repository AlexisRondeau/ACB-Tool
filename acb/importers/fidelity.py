"""Fidelity NetBenefits "Custom transaction summary" PDF (Fidelity Stock Plan Services).

The summary lists each sale lot by lot: date sold, date acquired, quantity, cost basis (US), proceeds,
gain and the stock source (SP = ESPP, RS = RSU...). From it we take:
- the sales, one SELL per security and sale date (lots of the same order added together);
- the ESPP purchases (source SP), rebuilt from the lots sold: date acquired, shares, price paid.
  Canadian ACB uses the fair market value on the purchase date, which the summary doesn't show:
  the app fills it from an RSU vest of the same security within a few days (same market price),
  otherwise the user enters it.
RSU lots are not added: the vests come from the RSU distribution confirmations or another equity plan export.
Dividends and US withholding in the summary are reported as totals only (mostly cash-fund pennies).

The "Year-end investment report" PDF lists each ESPP purchase of the year with the market value on the purchase
date and the full number of shares bought (parse_year_end), and the RSU units distributed per grant:
- it fills the market value of ESPP purchases rebuilt from sale lots, and adds the shares not sold yet
  (match_year_end); its purchases are then complete, so later summaries don't rebuild them again;
- the RSU units are compared with the vests in the app; newer reports (2025 on) list each vest with its market
  value and the shares withheld for tax, and those vests are added (parse_year_end_vests).

A trade confirmation of a sale ("You sold N at P") gives the exact price and fees of a sale: it completes the sale
from the summary, or adds it if it isn't there (parse_sale_confirmation).
An "RSU distribution confirmation" PDF (one per vest) gives the distribution date, the shares distributed, the
shares netted to cover the tax and the fair market value: one VEST of the net shares (parse_rsu_confirmation).
"""
from __future__ import annotations

import hashlib
import re
from collections import defaultdict
from datetime import date, datetime
from decimal import Decimal

from ..dedupe import NUMBER_NOTE, different_event
from ..models import Kind, Txn
from . import splits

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


# ---------------------------------------------------------------- year-end investment report
YEAR_END = "Fidelity year-end report"            # in the note of every ESPP row it completed
YE_PREFIX = "fidelity:ye:"
_MON = r"[A-Z][a-z]+ \d{1,2}, \d{4}"
_PERIOD = re.compile(rf"YEAR-END INVESTMENT REPORT ({_MON}) - ({_MON})")
_US = r"(\d{2}/\d{2}/\d{4})"
_PURCHASE = re.compile(rf"{_US} ?- ?{_US} ?(\D.+?) {_US} \$([\d,]+\.\d+) \$([\d,]+\.\d+) ([\d,]+\.\d+)")
_HOLDING = re.compile(r"([A-Z][A-Z0-9&.,'/ -]+?) \(([A-Z][A-Z.]{0,6})\)")
_UNITS_TOTAL = re.compile(r"Total ([\d,]+\.\d+) ([\d,]+\.\d+) ([\d,]+\.\d+)")


def detect_year_end(text: str) -> bool:
    flat = " ".join(text.split())
    return bool(_PERIOD.search(flat)) and "Stock Plan" in flat and ("Fidelity" in flat or "netbenefits" in flat)


def _us(s: str) -> date:
    return datetime.strptime(s, "%m/%d/%Y").date()


def _ticker(company: str, holdings: list[tuple[str, str]]) -> str:
    """Ticker of a plan's company ("BROADCOM INC") from the holdings table ("BROADCOM INC COM (AVGO)")."""
    for name, sym in holdings:
        if name.strip().upper().startswith(company.strip().upper()):
            return sym
    stocks = {sym for _, sym in holdings if not sym.endswith("XX")}     # FDRXX etc.: the cash fund
    return stocks.pop() if len(stocks) == 1 else "?"


def year_end_year(text: str) -> int | None:
    period = _PERIOD.search(" ".join(text.split()))
    return int(period.group(2)[-4:]) if period else None


def parse_year_end(text: str, filename: str = "") -> tuple[list[Txn], list[str], list[dict]]:
    """ESPP purchases of the year (market value and all shares bought), warnings, and the RSU units distributed
    per company: [{"company", "symbol", "year", "units"}]. Quantities and prices are put on today's split basis."""
    flat = " ".join(text.split())
    period = _PERIOD.search(flat)
    end = datetime.strptime(period.group(2), "%B %d, %Y").date() if period else date.today()
    holdings = _HOLDING.findall(flat)
    txns, warnings, rsu = [], [], []
    for m in re.finditer(r"Employee Stock Purchase Summary", flat):
        heads = list(re.finditer(r"Employee Stock Purchase - (.+?) ESPP", flat[:m.start()]))
        company = heads[-1].group(1) if heads else ""
        stop = flat.find("Total for all Offering Periods", m.end())
        for p in _PURCHASE.finditer(flat[m.end():stop if stop > 0 else None]):
            _start, _end, desc, bought, paid, fmv, qty = p.groups()
            sym = _ticker(company, holdings)
            d, paid, fmv, qty = _us(bought), _m(paid), _m(fmv), _m(qty)
            f = splits.factor(sym, end)                # the report shows the share basis of its own date
            key = hashlib.sha1(f"ye|{sym}|{d}|{qty}|{fmv}".encode()).hexdigest()[:12]
            note = (f"ESPP purchase, {YEAR_END} {end.year}: {qty.normalize():f} sh bought, paid "
                    f"US${paid.normalize():f}/sh, market value US${fmv.normalize():f}/sh on the purchase date")
            if f != 1:
                note += f" (split-adjusted x{f.normalize():f})"
            txns.append(Txn(date=d, kind=Kind.ESPP, symbol=sym, qty=qty * f, price=fmv / f, amount=(qty * paid).quantize(Decimal("0.01")),
                            currency="USD", account="Fidelity Stock Plan", source=f"{YE_PREFIX}{key}:0", note=note))
            if sym == "?":
                warnings.append(f"No ticker found for {company or 'the ESPP'}: enter the Symbol of the purchase on {d}.")
    for m in re.finditer(r"Unit Distributions and Deferrals", flat):
        heads = list(re.finditer(r"Restricted Stock Units - (.+?) RSU", flat[:m.start()]))
        company = heads[-1].group(1) if heads else ""
        tot = _UNITS_TOTAL.search(flat, m.end())
        if tot and _m(tot.group(2)):
            rsu.append({"company": company, "symbol": _ticker(company, holdings), "year": end.year,
                        "units": _m(tot.group(2))})
    if not txns:
        warnings.append(f"{filename}: {NO_ESPP}")
    return txns, warnings, rsu


NO_ESPP = "no ESPP purchase in this year-end report."
_GRANT_TXN = re.compile(r"(\d{2}/\d{2}/\d{4}) ?(\d{2}/\d{2}/\d{4}) ?([A-Z0-9]+) ?RSU (Vesting|Distribution) ?([\d,]+\.\d+) "
                        r"\$?([\d,]+\.\d+) ([\d,]+\.\d+) ([\d,]+\.\d+)")


def parse_year_end_vests(text: str, filename: str = "") -> list[Txn]:
    """RSU vests from the "Grant Transaction Details" table of newer year-end reports (2025 on): each "RSU
    Distribution" row gives the units distributed, the market value per share, the net shares received and the units
    withheld for tax. One VEST of the net shares per distribution, dated on its "RSU Vesting" row (the day of the
    market value), like an RSU distribution confirmation. Older reports only give a yearly total (see rsu_check)."""
    flat = " ".join(text.split())
    if "Grant Transaction Details" not in flat:
        return []
    period = _PERIOD.search(flat)
    end = datetime.strptime(period.group(2), "%B %d, %Y").date() if period else date.today()
    holdings = _HOLDING.findall(flat)
    rows = list(_GRANT_TXN.finditer(flat))
    vesting = [(_us(m.group(1)), m.group(3), _m(m.group(5))) for m in rows if m.group(4) == "Vesting"]
    out = []
    for m in rows:
        if m.group(4) != "Distribution":
            continue
        day, grant, qty, fmv, net, withheld = (_us(m.group(1)), m.group(3), _m(m.group(5)), _m(m.group(6)),
                                               _m(m.group(7)), _m(m.group(8)))
        if net + withheld != qty or not fmv:
            continue
        heads = list(re.finditer(r"Restricted Stock Units - (.+?) RSU", flat[:m.start()]))
        sym = _ticker(heads[-1].group(1) if heads else "", holdings)
        vested = max((d for d, g, q in vesting if g == grant and q == qty and d <= day), default=day)
        f = splits.factor(sym, end)                    # the report shows the share basis of its own date
        note = (f"{YEAR_END} {end.year}, RSU grant {grant}: {qty.normalize():f} distributed, {withheld.normalize():f} "
                f"netted for tax at the market value, {net.normalize():f} received (vested {vested}, distributed {day})")
        if f != 1:
            note += f" | split-adjusted x{f.normalize():f}"
        key = hashlib.sha1(f"ye-rsu|{grant}|{vested}|{qty}|{fmv}".encode()).hexdigest()[:12]
        out.append(Txn(date=vested, kind=Kind.VEST, symbol=sym, qty=net * f, price=fmv / f, currency="USD",
                       account="Fidelity Stock Plan", lot=f"{grant}@{vested.isoformat()}",
                       source=f"{YE_PREFIX}rsu:{key}", note=note))
    return out


def _completed(t: Txn) -> bool:
    """An ESPP purchase already complete (all shares bought, market value) from a year-end report or a purchase
    confirmation."""
    note = t.note or ""
    return t.source.startswith((YE_PREFIX, ESPP_PREFIX)) or YEAR_END in note or ESPP_CONF in note


def match_year_end(found: list[Txn], existing: list[Txn], label: str = YEAR_END
                   ) -> tuple[list[tuple[str, dict, str]], list[Txn], list[str], list[str]]:
    """How the ESPP purchases of a year-end report (or purchase confirmation: `label`) meet the transactions already
    there. Returns (updates to existing rows, rows still to add, sources of rows it confirms, notes for the review)."""
    updates, add, proof, notes = [], [], [], []
    for t in found:
        rows = [x for x in existing if x.kind == Kind.ESPP and x.symbol == t.symbol and x.date == t.date]
        mine = f"{label}: {t.qty.normalize():f} sh bought, market value US${t.price.normalize():f}/sh"
        if any(_completed(x) for x in rows):
            proof += [x.source for x in rows]
            notes.append(f"ESPP purchase of {t.date}: already complete in your transactions.")
            continue
        have = sum((x.qty for x in rows), Decimal(0))
        for x in rows:                                  # rebuilt from the shares sold: right market value now
            note = BORROWED.sub("", x.note or "").replace(ESPP_FMV_NOTE, "").strip().rstrip(";:").strip()
            updates.append((x.source, {"price": str(t.price), "note": note.rstrip("; ") + f" | {mine}"},
                            f"market value from the {label}"))
            proof.append(x.source)
        if rows and have >= t.qty:
            notes.append(f"ESPP purchase of {t.date}: market value US${t.price.normalize():f}/sh filled in on the "
                         f"{have.normalize():f} share(s) already there."
                         + (f" Fidelity says {t.qty.normalize():f} were bought: check for a duplicate." if have > t.qty
                            else ""))
            continue
        if rows:
            rest = t.qty - have
            paid = t.amount / t.qty
            notes.append(f"ESPP purchase of {t.date}: market value filled in on the {have.normalize():f} share(s) "
                         f"rebuilt from your sales, and the other {rest.normalize():f} of the {t.qty.normalize():f} "
                         "bought are added below.")
            t.note = t.note + f" | the {rest.normalize():f} share(s) not in your sales (the other " \
                              f"{have.normalize():f} are on the row(s) rebuilt from them)"
            t.qty, t.amount = rest, (rest * paid).quantize(Decimal("0.01"))
        add.append(t)
    return updates, add, proof, notes


# ---------------------------------------------------------------- ESPP purchase confirmation
ESPP_CONF = "Fidelity ESPP purchase confirmation"
ESPP_PREFIX = "fidelity:espp:"
_ESPP_START = "Confirmation of purchase made through your"
_ESPP_DATE = re.compile(r"ESPP on ([A-Z]{3}/\d{2}/\d{4})")
_ESPP_BOUGHT = re.compile(r"YOU PURCHASED ([\d,]+(?:\.\d+)?) AT \$([\d,]+\.\d+) PURCHASE PRICE")
_ESPP_PERIOD = re.compile(r"Offering period: ?([A-Z]{3}/\d{2}/\d{4}) ?- ?([A-Z]{3}/\d{2}/\d{4})")
_AMOUNT = re.compile(r"\$([\d,]+\.\d{2})")


def _mon(s: str) -> date:
    """"MAR/14/2025" -> date."""
    return datetime.strptime(s.title(), "%b/%d/%Y").date()


def detect_espp_confirmation(text: str) -> bool:
    flat = " ".join(text.split())
    return _ESPP_START in flat and bool(_ESPP_BOUGHT.search(flat)) and "FIDELITY STOCK PLAN SERVICES" in flat


def parse_espp_confirmation(text: str, filename: str = "") -> tuple[list[Txn], list[str]]:
    """One ESPP purchase per confirmation: date, shares, price paid, and the market value at purchase (the ACB in
    Canada: the discount is taxed as employment income). The market value is the largest amount of the "Purchase
    information" box, checked against price paid + gain. Shares and prices are put on today's split basis."""
    flat = " ".join(text.split())
    starts = [m.start() for m in re.finditer(re.escape(_ESPP_START), flat)] + [len(flat)]
    txns, warnings = [], []
    for a, b in zip(starts, starts[1:]):
        block = flat[a:b]
        d, bought, sym = _ESPP_DATE.search(block), _ESPP_BOUGHT.search(block), _RSU_SYMBOL.search(block)
        if not (d and bought and sym):
            warnings.append(f"{filename}: an ESPP purchase couldn't be read in full (date, shares or symbol): enter it "
                            "by hand.")
            continue
        day, symbol = _mon(d.group(1)), sym.group(1)
        qty, paid = _m(bought.group(1)), _m(bought.group(2))
        contributions = (qty * paid).quantize(Decimal("0.01"))
        amounts = sorted({_m(x) for x in _AMOUNT.findall(block)})
        market = amounts[-1] if amounts else Decimal(0)
        if not market or market < contributions or not any(abs(market - contributions - g) <= Decimal("0.02")
                                                            for g in amounts + [Decimal(0)]):
            warnings.append(f"{filename}: the market value of the ESPP purchase of {day} wasn't found: enter it by hand "
                            "(Market Value at Purchase ÷ shares).")
            continue
        fmv = (market / qty).quantize(Decimal("0.0001"))
        period = _ESPP_PERIOD.search(block)
        f = splits.factor(symbol, day)
        note = (f"{ESPP_CONF}: {qty.normalize():f} sh bought, paid US${paid.normalize():f}/sh, market value "
                f"US${fmv.normalize():f}/sh on the purchase date"
                + (f"; offering period {_mon(period.group(1))} to {_mon(period.group(2))}" if period else ""))
        if f != 1:
            note += f" (split-adjusted x{f.normalize():f})"
        key = hashlib.sha1(f"espp|{symbol}|{day}|{qty}|{fmv}".encode()).hexdigest()[:12]
        txns.append(Txn(date=day, kind=Kind.ESPP, symbol=symbol, qty=qty * f, price=fmv / f, amount=contributions,
                        currency="USD", account="Fidelity Stock Plan", source=f"{ESPP_PREFIX}{key}", note=note))
    return txns, warnings


def covered_by_year_end(txns: list[Txn], existing: list[Txn]) -> list[Txn]:
    """ESPP purchases a custom summary rebuilds from sale lots that a year-end report already completed."""
    done = {(x.symbol, x.date) for x in existing if x.kind == Kind.ESPP and _completed(x)}
    return [t for t in txns if t.kind == Kind.ESPP and (t.symbol, t.date) in done]


def rsu_check(rsu: list[dict], existing: list[Txn]) -> list[str]:
    """Compare the RSU units Fidelity distributed with the vests in the app (the report has no date per vest)."""
    out = []
    for r in rsu:
        vests = [t for t in existing if t.kind == Kind.VEST and t.symbol == r["symbol"] and t.date.year == r["year"]]
        by_acct: dict[str, Decimal] = defaultdict(Decimal)
        for t in vests:
            by_acct[t.account or "entered by hand"] += _distributed(t)
        have = sum(by_acct.values(), Decimal(0))
        where = "; ".join(f"{q.normalize():f} from {a}" for a, q in sorted(by_acct.items()))
        split = [w for w, _ in splits.KNOWN.get(r["symbol"], []) if w.year == r["year"]]
        out.append(f"RSU check for {r['year']}: Fidelity distributed {r['units'].normalize():f} {r['company']} RSU "
                   f"units (including those withheld for tax). Your transactions have {have.normalize():f} "
                   f"{r['symbol']} shares from RSU vests that year" + (f" ({where})" if where else "") + ". "
                   + ("If Fidelity's number is higher, vests are missing: add each one from its vest confirmation "
                      "(date, shares, market value per share). Vests at another broker add to the app's number, and "
                      "vests recorded without the shares withheld for tax lower it."
                      + (f" Fidelity's {r['year']} figures may mix shares from before and after the "
                         f"{splits.KNOWN[r['symbol']][0][1].normalize():f}-for-1 split of {split[0]}." if split else "")))
    return out


RSU_CONF = "Fidelity RSU distribution confirmation"
RSU_PREFIX = "fidelity:rsu:"
_RSU_START = re.compile(r"([\d,]+) SHARES WERE DISTRIBUTED")
_RSU_NETTED = re.compile(r"([\d,]+) SHARES WERE NETTED")
_RSU_SYMBOL = re.compile(r"SYMBOL: ?([A-Z][A-Z.]{0,6})\b")
_RSU_DIST = re.compile(r"Date of Distribution: ?([A-Z]{3}/\d{2}/\d{4})")
_RSU_GRANT = re.compile(r"Grant ID: ?([A-Z0-9]+)")
_RSU_FMV = re.compile(r"Fair Market Value: ?\$([\d,]+\.\d+)")


# "REF # 24260-1X2ABC": the part after the dash is the TRANS NO. of the confirmation.
_REF = re.compile(r"REF ?# ?(?:\d+-)?([A-Z0-9]*\d[A-Z0-9]*)\b")


def _number(block: str) -> str:
    m = _REF.search(block)
    return f" | {NUMBER_NOTE}{m.group(1)}" if m else ""


def detect_rsu_confirmation(text: str) -> bool:
    flat = " ".join(text.split())
    return ("FIDELITY STOCK PLAN SERVICES" in flat and "TRANSACTION CONFIRMATION" in flat
            and bool(_RSU_START.search(flat)) and "Grant Type: RSU" in flat)


def parse_rsu_confirmation(text: str, filename: str = "") -> tuple[list[Txn], list[str]]:
    """One VEST per distribution: the net shares deposited, at the fair market value of the distribution.

    Fidelity nets shares at that same value to cover the tax (net share withholding), so the withheld shares are
    never received: only the net shares are acquired, as for Schwab's net withholding."""
    flat = " ".join(text.split())
    starts = [m.start() for m in _RSU_START.finditer(flat)] + [len(flat)]
    txns, warnings = [], []
    for a, b in zip(starts, starts[1:]):
        block = flat[a:b]
        got = [r.search(block) for r in (_RSU_START, _RSU_SYMBOL, _RSU_DIST, _RSU_FMV)]
        if not all(got):
            warnings.append(f"{filename}: an RSU distribution couldn't be read in full (shares, symbol, date or "
                            "market value missing): add it by hand from the confirmation.")
            continue
        shares, sym, day, fmv = (_m(got[0].group(1)), got[1].group(1), datetime.strptime(got[2].group(1).title(),
                                 "%b/%d/%Y").date(), _m(got[3].group(1)))
        netted = _m(m.group(1)) if (m := _RSU_NETTED.search(block)) else Decimal(0)
        grant = m.group(1) if (m := _RSU_GRANT.search(block)) else ""
        net = shares - netted
        f = splits.factor(sym, day)
        note = (f"{RSU_CONF}{', grant ' + grant if grant else ''}: {shares.normalize():f} distributed, "
                f"{netted.normalize():f} netted for tax at the market value, {net.normalize():f} received")
        if f != 1:
            note += f" | split-adjusted x{f.normalize():f}"
        note += _number(block)
        key = hashlib.sha1(f"{grant}|{sym}|{day}|{shares}|{fmv}".encode()).hexdigest()[:12]
        txns.append(Txn(date=day, kind=Kind.VEST, symbol=sym, qty=net * f, price=fmv / f, currency="USD",
                        account="Fidelity Stock Plan", lot=f"{grant}@{day.isoformat()}" if grant else "",
                        source=f"{RSU_PREFIX}{key}", note=note))
    return txns, warnings


SALE_CONF = "Fidelity trade confirmation"
SALE_PREFIX = "fidelity:sale:"
_SOLD = re.compile(r"YOU SOLD ([\d,]+(?:\.\d+)?) AT ([\d,]+\.\d+)")
_SALE_DATE = re.compile(r"Sale Date: ?([A-Z]{3}/\d{2}/\d{4})")
_NET = re.compile(r"-\$([\d,]+\.\d{2})")


def detect_sale_confirmation(text: str) -> bool:
    flat = " ".join(text.split())
    return "FIDELITY STOCK PLAN SERVICES" in flat and bool(_SOLD.search(flat)) and bool(_SALE_DATE.search(flat))


def parse_sale_confirmation(text: str, filename: str = "") -> tuple[list[Txn], list[str]]:
    """One SELL per "You sold N at P": sale date, shares, price per share and the fees (sale proceeds minus the net
    cash proceeds), which the custom transaction summary doesn't give."""
    flat = " ".join(text.split())
    starts = [m.start() for m in _SOLD.finditer(flat)] + [len(flat)]
    txns, warnings = [], []
    for a, b in zip(starts, starts[1:]):
        block = flat[a:b]
        sold, sym, day = _SOLD.search(block), _RSU_SYMBOL.search(block), _SALE_DATE.search(block)
        if not (sym and day):
            warnings.append(f"{filename}: a sale couldn't be read in full (symbol or sale date missing): add it by hand "
                            "from the confirmation.")
            continue
        qty, price = _m(sold.group(1)), _m(sold.group(2))
        d = datetime.strptime(day.group(1).title(), "%b/%d/%Y").date()
        gross = (qty * price).quantize(Decimal("0.01"))
        net = _m(m.group(1)) if (m := _NET.search(block)) else None
        fees = gross - net if net is not None and Decimal(0) <= gross - net < gross else Decimal(0)
        if net is None:
            warnings.append(f"{filename}: the net proceeds of the sale of {d} weren't found, so its fees are left at 0: "
                            "check them against the confirmation.")
        f = splits.factor(sym.group(1), d)
        note = f"{SALE_CONF}: sold {qty.normalize():f} at US${price.normalize():f}, fees US${fees:,.2f}"
        if f != 1:
            note += f" | split-adjusted x{f.normalize():f}"
        note += _number(block)
        key = hashlib.sha1(f"{sym.group(1)}|{d}|{qty}|{price}|{fees}|{a}".encode()).hexdigest()[:12]
        txns.append(Txn(date=d, kind=Kind.SELL, symbol=sym.group(1), qty=qty * f, price=price / f, fees=fees,
                        currency="USD", account="Fidelity Stock Plan", source=f"{SALE_PREFIX}{key}", note=note))
    return txns, warnings


def _distributed(t: Txn) -> Decimal:
    """Shares of a vest before the tax withholding, when its note comes from an RSU distribution confirmation."""
    m = re.search(r"([\d,.]+) netted for tax", t.note) if t.note.startswith((RSU_CONF, YEAR_END)) else None
    return t.qty + _m(m.group(1)) * splits.factor(t.symbol, t.date) if m else t.qty


def already_vested(found: list[Txn], existing: list[Txn], days: int = 3) -> list[tuple[Txn, Txn]]:
    """(vest of `found`, the same vest already in the app) from another source (typed by hand, another export): same security,
    a date within a few days (distribution vs trade date) and the same shares, net or before withholding."""
    # One to one: two awards of the same size vesting the same day are two vests.
    out, used = [], set()
    ids = {t.source for t in found}
    for t in sorted(found, key=lambda t: t.lot not in {x.lot for x in existing if x.lot}):    # same award first
        distributed = _distributed(t)
        x = next((x for x in sorted(existing, key=lambda x: x.lot != t.lot) if id(x) not in used and x.kind == Kind.VEST and x.symbol == t.symbol
                  and x.source not in ids and abs((x.date - t.date).days) <= days
                  and x.qty in (t.qty, distributed) and not different_event(x, t)), None)
        if x is not None:
            used.add(id(x))
            out.append((t, x))
    return out


YE_RSU_PREFIX = YE_PREFIX + "rsu:"


def grant_of(t: Txn) -> str:
    return t.lot.split("@")[0]


def same_value(a: Txn, b: Txn) -> bool:
    """The same market value per share but for rounding: less than a cent apart, on the basis of the vest's date."""
    return abs(a.price - b.price) * splits.factor(a.symbol, a.date) < Decimal("0.01")


def in_both_files(found: list[Txn], existing: list[Txn], days: int = 3) -> list[tuple[Txn, Txn]]:
    """(vest of `found`, the same vest in the app) when one is from its confirmation and the other from the year-end
    report: same award and shares, dated within a few days (the report uses the business day before a weekend)."""
    have = {x.source for x in existing}
    kinds = lambda a, b: a.startswith(RSU_PREFIX) and b.startswith(YE_RSU_PREFIX)
    pairs = sorted(((abs((x.date - t.date).days), i, j) for i, t in enumerate(found) for j, x in enumerate(existing)
                    if t.kind == x.kind == Kind.VEST and t.source not in have
                    and (kinds(t.source, x.source) or kinds(x.source, t.source))
                    and (t.symbol, t.qty) == (x.symbol, x.qty) and grant_of(t) and grant_of(t) == grant_of(x)
                    and abs((x.date - t.date).days) <= days))
    out, mine, theirs = [], set(), set()
    for _, i, j in pairs:
        if i not in mine and j not in theirs:
            mine.add(i)
            theirs.add(j)
            out.append((found[i], existing[j]))
    return out


def confirmed_twice(txns: list[Txn]) -> list[tuple[Txn, Txn]]:
    """(confirmation's row, year-end report's row) for each vest that both count."""
    ye = [t for t in txns if t.source.startswith(YE_RSU_PREFIX)]
    return in_both_files([t for t in txns if t.source.startswith(RSU_PREFIX)], ye)


REBUILT = "ESPP purchase rebuilt from Fidelity sale lots"


def rebuilt_twice(txns: list[Txn]) -> list[tuple[Txn, Txn]]:
    """ESPP purchases rebuilt from the sales of a summary although a year-end report or purchase confirmation already
    has the whole purchase: (rebuilt row to remove, complete row)."""
    whole = {(t.symbol, t.date): t for t in txns if t.kind == Kind.ESPP and _completed(t)}
    return [(t, whole[(t.symbol, t.date)]) for t in txns if t.kind == Kind.ESPP and (t.symbol, t.date) in whole
            and (t.note or "").startswith(REBUILT) and not _completed(t)]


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
                        note=f"{REBUILT}: paid US${paid / qty:,.2f}/sh; "
                             f"{ESPP_FMV_NOTE}"))
    warnings = []
    if txns:
        warnings.append(f"{filename}: {len(sales)} sale(s) and {len(espp)} ESPP purchase(s) read from the Fidelity "
                        f"summary. {rs_lots} RSU lot(s) sold aren't added as purchases: their vests come from the "
                        "Fidelity RSU distribution confirmations (one PDF per vest) or another equity plan export.")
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
            notes.append(f"ESPP purchase of {t.qty.normalize():f} {t.symbol} on {t.date}: import the Fidelity "
                         f"year-end report of {t.date.year}, which fills in the market value per share on the purchase "
                         "date (and adds the shares not sold yet), or enter it in Price from your purchase confirmation.")
    return notes
