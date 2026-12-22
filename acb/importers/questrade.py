"""Questrade account activities export (Excel): "Questrade_Activities_for_<from>_to_<to>.xlsx".

One sheet, one row per activity: Transaction Date, Settlement Date, Action, Symbol, Description, Quantity, Price,
Gross Amount, Commission, Net Amount, Currency, Account #, Activity Type, Account Type.

- Trades (Buy / Sell): dated on the trade date, commission as fees. TSX symbols keep Questrade's ".TO" (ATD.TO).
- Dividends: Questrade puts an internal code in the Symbol column (N003056, .ATD): the ticker is found from the
  trades of the same security in the file, by name ("NVIDIA CORP CASH DIV ON …" ↔ "NVIDIA CORP NOUS AVONS …").
  US dividends are shown after the US tax only: the gross is rebuilt at the 15% treaty rate (net ÷ 0.85) with the
  tax as a withholding row, so the income and the foreign tax credit are right. Check it against the T5.
- Registered accounts (TFSA, RRSP, FHSA, RESP, RRIF, LIRA…) are skipped: no ACB or capital gains there.
- Deposits, withdrawals, currency conversions and interest have no ACB effect and are skipped.
"""
from __future__ import annotations

import hashlib
import re
from datetime import date, datetime
from decimal import Decimal, InvalidOperation
from pathlib import Path

from ..models import Kind, Txn
from . import splits

HEADER = ("Transaction Date", "Action", "Symbol", "Description", "Quantity", "Price", "Commission", "Net Amount",
          "Currency", "Activity Type", "Account Type")
REGISTERED = re.compile(r"\b(TFSA|RRSP|SRRSP|FHSA|RESP|RRIF|RIF|LIRA|LIF|RDSP|LRSP|PRPP|registered)\b", re.I)
TREATY = Decimal("0.15")
TREATY_NOTE = "gross rebuilt at the 15% US treaty rate (Questrade shows the dividend after US tax): check your T5"
_AGENT = re.compile(r"\s+(NOUS AVONS AGI|WE ACTED AS)\b.*$", re.I)
_DIV = re.compile(r"\s+(CASH DIV|DIV ON|DIVIDEND)\b.*$", re.I)
CENT = Decimal("0.01")


def _sheet(path: Path) -> list[tuple]:
    import openpyxl
    wb = openpyxl.load_workbook(path, read_only=True, data_only=True)
    try:
        return [tuple(r) for r in wb.worksheets[0].iter_rows(values_only=True)]
    finally:
        wb.close()


def detect_xlsx(path: Path) -> str | None:
    try:
        rows = _sheet(path)
    except Exception:
        return None
    head = tuple(str(c or "").strip() for c in (rows[0] if rows else ()))
    return "questrade-activities" if all(h in head for h in HEADER) else None


def _dec(v) -> Decimal:
    try:
        return Decimal(str(v).replace(",", "").replace("$", "").strip() or "0")
    except InvalidOperation:
        return Decimal(0)


def _day(v) -> date | None:
    if isinstance(v, datetime):
        return v.date()
    if isinstance(v, date):
        return v
    m = re.match(r"(\d{4})-(\d{2})-(\d{2})", str(v or "").strip())
    return date(int(m[1]), int(m[2]), int(m[3])) if m else None


def _name(desc: str, pattern: re.Pattern) -> str:
    return " ".join(pattern.sub("", desc or "").upper().split())


def parse_xlsx(path: Path) -> tuple[list[Txn], list[str]]:
    rows = _sheet(path)
    if not rows:
        return [], [f"{path.name}: the spreadsheet is empty."]
    head = [str(c or "").strip() for c in rows[0]]
    col = {h: head.index(h) for h in HEADER}
    recs = [{h: r[i] if i < len(r) else None for h, i in col.items()} for r in rows[1:] if any(c is not None for c in r)]

    names = {}                               # security name -> ticker, from the trades in this file
    for r in recs:
        if str(r["Action"] or "").strip().lower() in ("buy", "sell") and r["Symbol"]:
            names.setdefault(_name(str(r["Description"] or ""), _AGENT), str(r["Symbol"]).strip())

    txns: list[Txn] = []
    warnings: list[str] = []
    registered: dict[str, int] = {}
    skipped: dict[str, int] = {}
    unknown: list[str] = []
    seen: dict[str, int] = {}
    grossed = 0
    for r in recs:
        acct_type = str(r["Account Type"] or "").strip()
        if REGISTERED.search(acct_type):
            registered[acct_type] = registered.get(acct_type, 0) + 1
            continue
        d = _day(r["Transaction Date"])
        action = str(r["Action"] or "").strip()
        activity = str(r["Activity Type"] or "").strip()
        desc = " ".join(str(r["Description"] or "").split())
        cur = str(r["Currency"] or "CAD").strip().upper() or "CAD"
        if d is None:
            continue
        key = hashlib.sha1(f"{d}|{action}|{r['Symbol']}|{desc}|{r['Quantity']}|{r['Net Amount']}|{cur}|{acct_type}"
                           .encode()).hexdigest()[:12]
        seen[key] = seen.get(key, 0) + 1
        common = dict(date=d, currency=cur, account=f"Questrade {acct_type}".strip(),
                      source=f"questrade:{key}:{seen[key] - 1}")
        act = action.lower()
        if act in ("buy", "sell"):
            qty, price = abs(_dec(r["Quantity"])), _dec(r["Price"])
            sym = str(r["Symbol"] or "").strip()
            if not qty or not sym:
                unknown.append(f"{d}: {action} {desc[:50]}")
                continue
            txns.append(Txn(kind=Kind.BUY if act == "buy" else Kind.SELL, symbol=sym, qty=qty, price=price,
                            fees=abs(_dec(r["Commission"])), note=f"Questrade: {_name(desc, _AGENT).title()}",
                            **common))
        elif activity.lower() == "dividends" or act == "div":
            net = _dec(r["Net Amount"])
            name = _name(desc, _DIV)
            sym = names.get(name) or next((s for n, s in names.items() if n and (n.startswith(name) or name.startswith(n))),
                                          "")
            if not sym:
                code = str(r["Symbol"] or "").strip()
                sym = code.lstrip(".") + ".TO" if code.startswith(".") else code
                warnings.append(f"{d}: dividend of '{name.title()}' recorded under {sym or '?'}, Questrade's own code: "
                                "no trade of it in this file gives the ticker. Check the Symbol.")
            if net <= 0:
                unknown.append(f"{d}: dividend adjustment {net} {cur} ({name.title()})")
                continue
            if cur == "USD":
                gross = (net / (1 - TREATY)).quantize(CENT)
                tax = gross - net
                note = f"Questrade: {desc[:80]} — {TREATY_NOTE}"
                txns.append(Txn(kind=Kind.DIVIDEND, symbol=sym, amount=gross, dividend_type="foreign", note=note,
                                **common))
                if tax > 0:
                    txns.append(Txn(kind=Kind.WITHHOLDING, symbol=sym, amount=tax, note=note,
                                    **dict(common, source=common["source"] + ":tax")))
                    grossed += 1
            else:
                txns.append(Txn(kind=Kind.DIVIDEND, symbol=sym, amount=net, note=f"Questrade: {desc[:80]}", **common))
        elif _dec(r["Quantity"]) and "split" in f"{action} {activity} {desc}".lower() and splits.is_known_split(
                str(r["Symbol"] or "").strip() if str(r["Symbol"] or "").strip() in splits.KNOWN else
                next((s for n, s in names.items() if n and desc.upper().startswith(n)), ""), d):
            continue                         # the rows before a known split are restated below, so it adds nothing
        elif _dec(r["Quantity"]):            # shares moved by something not read here (transfer, DRIP, split…)
            unknown.append(f"{d}: {action or activity} {r['Symbol'] or ''} {r['Quantity']}")
        else:
            label = activity or action or "other"
            skipped[label] = skipped.get(label, 0) + 1

    warnings += splits.notes_for(*splits.restate_all(txns))
    if grossed:
        warnings.append(f"{grossed} US dividend(s): Questrade shows them after the 15% US tax, so the app rebuilt "
                        "the gross and the tax withheld (net ÷ 0.85). Compare with your Questrade T5 and edit if "
                        "it differs.")
    if registered:
        warnings.append("Registered account rows skipped (no ACB or capital gains there): "
                        + ", ".join(f"{n} {t}" for t, n in registered.items()) + ".")
    if skipped:
        warnings.append("Not imported, no effect on ACB: " + ", ".join(f"{t.lower()} ({n})" for t, n in skipped.items())
                        + ".")
    if unknown:
        warnings.append("Rows to check and add by hand if they matter: " + "; ".join(unknown[:8])
                        + (" …" if len(unknown) > 8 else ""))
    return txns, warnings
