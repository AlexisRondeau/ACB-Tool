"""Charles Schwab CSV importers.

Two exports exist and both are needed:
- Brokerage account ("Individual_XXX123_Transactions_*.csv"): sales, dividends, and "Stock Plan
  Activity" share deposits. The deposits have no price, so they are TRANSFERs (no ACB effect).
- Equity Award Center ("EquityAwardsCenter_Transactions_*.csv"): RSU lapses with fair market
  value, sell-to-cover / withheld share counts, ESPP purchases. These are the acquisitions, plus any
  sale made directly from that account.
"""
from __future__ import annotations

import csv
import hashlib
import re
from datetime import date, datetime
from decimal import Decimal
from pathlib import Path

from ..models import ZERO, Kind, Txn
from . import splits

BROKERAGE_HEADER = ["Date", "Action", "Symbol", "Description", "Quantity", "Price", "Fees & Comm", "Amount"]
EAC_HEADER_START = ["Date", "Action", "Symbol", "Description", "Quantity", "FeesAndCommissions"]

# Brokerage actions that only move cash and never affect ACB or income.
CASH_ONLY = {"wire sent", "wire received", "journal", "moneylink transfer", "moneylink deposit",
             "funds received", "service fee"}
EAC_SALES = {"sale", "sell", "quick sale", "forced quick sell"}      # sold directly from the Equity Awards account


def money(s: str) -> Decimal:
    s = (s or "").replace("$", "").replace(",", "").strip()
    if not s:
        return ZERO
    neg = s.startswith("(") and s.endswith(")")
    return -Decimal(s.strip("()")) if neg else Decimal(s)


def parse_date(s: str) -> date:
    """Schwab dates look like '06/18/2026' or '06/18/2026 as of 06/17/2026'; the 'as of' date is the real one."""
    m = re.search(r"as of (\d{2}/\d{2}/\d{4})", s)
    return datetime.strptime(m.group(1) if m else s.strip()[:10], "%m/%d/%Y").date()


def detect(path: Path) -> str | None:
    with path.open(newline="", encoding="utf-8-sig") as f:
        header = next(csv.reader(f), [])
    if header[:len(BROKERAGE_HEADER)] == BROKERAGE_HEADER:
        return "schwab-brokerage"
    if header[:len(EAC_HEADER_START)] == EAC_HEADER_START:
        return "schwab-eac"
    return None


class _Ids:
    """Stable ids: hash of the raw row + occurrence count (Schwab can emit identical rows)."""

    def __init__(self, prefix: str):
        self.prefix, self.seen = prefix, {}

    def __call__(self, *parts: object) -> str:
        key = hashlib.sha1("|".join(map(str, parts)).encode()).hexdigest()[:12]
        n = self.seen.get(key, 0)
        self.seen[key] = n + 1
        return f"{self.prefix}:{key}:{n}"


def _account_name(path: Path) -> str:
    name = re.sub(r"^[0-9a-f]{16}-", "", path.name)          # stored copies carry a hash prefix
    m = re.match(r"(.+?)_(XXX\d+)_Transactions", name)
    return f"Schwab {m.group(1)} {m.group(2)}" if m else "Schwab"


def parse_brokerage(path: Path) -> tuple[list[Txn], list[str]]:
    account = _account_name(path)
    ids = _Ids("schwab-brk")
    txns, warnings, cash_only = [], [], {}
    with path.open(newline="", encoding="utf-8-sig") as f:
        for r in csv.DictReader(f):
            if not r.get("Date") or not r["Date"][:1].isdigit():
                continue
            action = r["Action"].strip()
            a = action.lower()
            d, sym = parse_date(r["Date"]), r["Symbol"].strip().upper()
            qty, price, fees, amount = (money(r["Quantity"]), money(r["Price"]),
                                        money(r["Fees & Comm"]), money(r["Amount"]))
            common = dict(date=d, symbol=sym, currency="USD", account=account,
                          source=ids(*r.values()), note=f"Schwab: {action}")
            if a in ("sell", "sell short"):
                txns.append(Txn(kind=Kind.SELL, qty=qty, price=price, fees=fees, **common))
            elif a == "buy":
                txns.append(Txn(kind=Kind.BUY, qty=qty, price=price, fees=fees, **common))
            elif a == "reinvest shares":
                txns.append(Txn(kind=Kind.DRIP, qty=qty, price=price, fees=fees, **common))
            elif "dividend" in a or re.search(r"\bdiv\b", a):   # Qualified Dividend, Pr Yr Cash Div, Special Qual Div...
                txns.append(Txn(kind=Kind.DIVIDEND, amount=amount, dividend_type="foreign", **common))
            elif "nra tax" in a or a == "foreign tax paid":                 # NRA Tax Adj, Pr Yr NRA Tax

                txns.append(Txn(kind=Kind.WITHHOLDING, amount=-amount, **common))
            elif a == "stock plan activity":
                txns.append(Txn(kind=Kind.TRANSFER, qty=qty,
                                **{**common, "note": "Shares deposited from Equity Award Center"}))
            elif a == "security transfer":
                txns.append(Txn(kind=Kind.TRANSFER, qty=qty,
                                **{**common, "note": "Shares moved between own accounts (e.g. to another broker): no ACB effect"}))
            elif "split" in a and splits.is_known_split(sym, d):
                warnings.append(f"{path.name}: {action} on {d} ({sym}): earlier rows were converted to the "
                                "post-split basis (shares x ratio, price / ratio), like the Equity Awards export, so "
                                "this row isn't needed. Your ACB doesn't change.")
            elif "split" in a:
                warnings.append(f"{path.name}: {action} on {d} ({sym} qty={qty}) isn't in the app's list of known "
                                "splits. Add it by hand as a Split transaction (ratio in Quantity, e.g. 10), and check "
                                "that earlier rows from all your files use the same basis.")
            elif a in CASH_ONLY:
                cash_only[action] = cash_only.get(action, 0) + 1
                continue
            else:
                warnings.append(f"{path.name}: skipped unrecognized action '{action}' on {d} "
                                f"({sym} qty={qty} amount={amount}); enter it manually if it matters.")
    adjusted = [splits.restate(t) for t in txns if splits.factor(t.symbol, t.date) != 1]
    if adjusted:
        warnings.append(f"{len(adjusted)} row(s) dated before a stock split were converted to today's share basis "
                        "(e.g. AVGO 10-for-1 on 2024-07-15: 20 shares at $1,400 become 200 at $140), matching the "
                        "Equity Awards export. Total amounts and ACB are unchanged.")
    if cash_only:
        warnings.append("Cash-only rows not imported (no effect on ACB): "
                        + ", ".join(f"{n} × {a}" for a, n in cash_only.items())
                        + (". 'Journal' rows such as \"Gencash transaction for SPS RS Lapse Tool\" are the tax "
                           "paid from sell-to-cover proceeds; the sales themselves are the 'Sell' rows, matched to "
                           "their vests automatically." if "Journal" in cash_only else "."))
    return txns, warnings


def parse_eac(path: Path) -> tuple[list[Txn], list[str]]:
    ids = _Ids("schwab-eac")
    account = "Schwab Equity Awards"
    txns, warnings, sales = [], [], 0
    with path.open(newline="", encoding="utf-8-sig") as f:
        rows = list(csv.DictReader(f))
    i = 0
    while i < len(rows):
        r = rows[i]
        j = i + 1
        while j < len(rows) and not rows[j]["Date"]:
            j += 1
        details = rows[i + 1:j]                    # one line, or one per lot sold
        detail = details[0] if details else None
        i = j
        if not r["Date"]:
            continue
        action = r["Action"].strip()
        a = action.lower()
        d, sym = parse_date(r["Date"]), r["Symbol"].strip().upper()
        qty, amount = money(r["Quantity"]), money(r["Amount"])
        src = ids(*r.values(), *(v for x in details for v in x.values()))
        common = dict(date=d, symbol=sym, currency="USD", account=account, source=src)

        if a == "lapse" and detail:
            fmv = money(detail["FairMarketValuePrice"])
            sold_or_withheld = money(detail["SharesSoldWithheldForTaxes"])
            net = money(detail["NetSharesDeposited"])
            award = detail["AwardId"]
            info = (f"RSU award {award} (granted {detail['AwardDate']}): {qty} vested at FMV {fmv}, "
                    f"tax {detail['Taxes']}")
            if detail["SalePrice"]:
                # Sell-to-cover: all vested shares were acquired; some were then sold in the brokerage account.
                txns.append(Txn(kind=Kind.VEST, qty=qty, price=fmv, lot=f"{award}@{d.isoformat()}",
                                sell_to_cover_qty=sold_or_withheld,
                                note=f"{info}; {sold_or_withheld} sold to cover at {detail['SalePrice']}",
                                **common))
            else:
                # Net share withholding: withheld shares were never received, only net shares are acquired.
                if not (detail["NetSharesDeposited"] or "").strip():
                    net = qty - sold_or_withheld       # (an empty cell isn't 0 shares received)
                if qty and net + sold_or_withheld != qty:
                    warnings.append(f"The {sym} vest of {d} (award {award}) doesn't add up: {qty.normalize():f} vested, "
                                    f"{sold_or_withheld.normalize():f} withheld for tax, {net.normalize():f} received. Compare "
                                    "it with your broker's statement.")
                txns.append(Txn(kind=Kind.VEST, qty=net, price=fmv, lot=f"{award}@{d.isoformat()}",
                                note=f"{info}; {sold_or_withheld} withheld for tax, {net} received", **common))
        elif a == "deposit" and r["Description"].strip().upper() == "ESPP" and detail:
            fmv = money(detail["PurchaseFairMarketValue"])
            paid = money(detail["PurchasePrice"])
            txns.append(Txn(kind=Kind.ESPP, qty=qty, price=fmv, amount=paid * qty, **{**common,
                            "date": parse_date(detail["PurchaseDate"]) if detail["PurchaseDate"] else d},
                            note=(f"ESPP: paid {paid}/sh, FMV {fmv} at purchase, {detail['SubscriptionFairMarketValue']}"
                                  f" at offering start {detail['SubscriptionDate']}; taxable benefit "
                                  f"{(fmv - paid) * qty:.2f} USD should be on T4/RL-1")))
        elif a == "deposit" and r["Description"].strip().lower() == "div reinv" and detail:
            txns.append(Txn(kind=Kind.DRIP, qty=qty, price=money(detail["PurchasePrice"]),
                            note="Schwab EAC dividend reinvestment", **common))
        elif a in EAC_SALES and qty:
            fees = abs(money(r["FeesAndCommissions"]))
            lots = [(money(x.get("Shares") or ""), money(x.get("SalePrice") or "")) for x in details]
            prices = {p for _, p in lots if p}
            if all(q and p for q, p in lots) and lots and sum(q for q, _ in lots) == abs(qty):
                price = (sum(q * p for q, p in lots) / abs(qty)).quantize(Decimal("0.000001"))
            elif len(prices) == 1:
                price = prices.pop()
            else:
                price = ((abs(amount) + fees) / abs(qty)).quantize(Decimal("0.000001"))
            txns.append(Txn(kind=Kind.SELL, qty=abs(qty), price=price, fees=fees,
                            note=f"Schwab EAC {action}: sold directly from Equity Awards, proceeds US${abs(amount):,.2f}",
                            **common))
            sales += 1
            if not price:
                warnings.append(f"{path.name}: no price found for the sale of {abs(qty).normalize():f} {sym} on {d}: enter "
                                "it in Price before adding the row.")
        elif a == "dividend reinvestment":
            continue  # cash debit paying for the DRIP shares (the Div Reinv deposit row)
        elif a == "dividend":
            txns.append(Txn(kind=Kind.DIVIDEND, amount=amount, dividend_type="foreign",
                            note="Schwab EAC dividend", **common))
        elif a == "tax withholding":
            txns.append(Txn(kind=Kind.WITHHOLDING, amount=-amount, note="Schwab EAC US withholding", **common))
        elif a in ("transfer", "journal") and qty:
            txns.append(Txn(kind=Kind.TRANSFER, qty=qty, note=f"Schwab EAC {action}", **common))
        else:
            warnings.append(f"{path.name}: skipped unrecognized action '{action}' on {d} "
                            f"({sym} qty={qty} amount={amount}); send a sample so it can be supported.")
    if sales:
        warnings.append(f"{sales} sale(s) made directly from your Equity Awards account were read: compare the shares, "
                        "price and fees with your Schwab confirmations.")
    return txns, warnings
