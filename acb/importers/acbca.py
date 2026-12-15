"""AdjustedCostBase.ca security export ("AdjustedCostBase.ca.<Name>.<date>.csv").

Amounts in that export are already in CAD (with the user's own FX rate), so rows are imported as
CAD with fx=1: the engine then reproduces the site's numbers exactly, which makes comparison easy.
"""
from __future__ import annotations

import csv
import hashlib
import re
from datetime import datetime
from decimal import Decimal
from pathlib import Path

from ..models import ZERO, Kind, Txn


def detect(path: Path) -> bool:
    with path.open(encoding="utf-8-sig") as f:
        head = f.read(300)
    return "AdjustedCostBase.ca" in head


def _dec(s: str) -> Decimal:
    s = (s or "").replace("$", "").replace(",", "").strip()
    return Decimal(s) if s else ZERO


def parse(path: Path) -> tuple[list[Txn], list[str]]:
    with path.open(newline="", encoding="utf-8-sig") as f:
        rows = list(csv.reader(f))
    ticker = next((r[1] for r in rows if r[:1] == ["Ticker"]), path.stem).upper()
    # Single-security export: "Date","Transaction",...; whole-portfolio export: "Security","Date","Transaction",...
    # with a summary table ("Name","Ticker",...) giving each security's ticker.
    start = next(i for i, r in enumerate(rows) if r[:2] == ["Date", "Transaction"] or r[:3] == ["Security", "Date", "Transaction"])
    header = rows[start]
    tickers = {}
    if header[0] == "Security":
        h = next((i for i, r in enumerate(rows) if r[:2] == ["Name", "Ticker"]), None)
        for r in rows[h + 1:start] if h is not None else []:
            if len(r) >= 2 and r[0]:
                tickers[r[0]] = (r[1] or r[0]).strip().upper()
    txns, warnings, seen = [], [], {}
    for raw in rows[start + 1:]:
        if not raw or not raw[0]:
            continue
        r = dict(zip(header, raw))
        if "Security" in r:
            if not r.get("Date") or not r["Date"][:4].isdigit():
                continue                                   # "Grand Total" and other summary lines
            ticker = tickers.get(r["Security"], r["Security"].strip().upper())
        d = datetime.strptime(r["Date"], "%Y-%b-%d").date()
        typ = r["Transaction"].strip()
        qty = ZERO if "->" in r["Shares"] else _dec(r["Shares"])  # split rows: "26 -> 260"
        amount, fees = _dec(r["Amount"]), _dec(r["Commission"])
        key = hashlib.sha1("|".join(raw).encode()).hexdigest()[:12]
        seen[key] = seen.get(key, 0) + 1
        common = dict(date=d, symbol=ticker, currency="CAD", fx=Decimal(1), account="AdjustedCostBase.ca",
                      source=f"acbca:{key}:{seen[key] - 1}", note=f"ACB.ca {typ}: {r.get('Memo', '')}".strip())
        t = typ.lower()
        if t == "buy":
            txns.append(Txn(kind=Kind.BUY, qty=qty, price=amount / qty, fees=fees, **common))
        elif t == "sell":
            # The site exports a superficial-loss sale with a blank gain; keep that flag so the loss is
            # denied even when the replacement shares live in another security (e.g. s.47(3) lots).
            flagged = not r.get("Capital Gain (Loss)", "").strip()
            if flagged:
                common["note"] += " [marked superficial loss on ACB.ca]"
            txns.append(Txn(kind=Kind.SELL, qty=qty, price=amount / qty, fees=fees, superficial=flagged, **common))
        elif t.startswith("split"):
            m = re.search(r"(\d+)-for-(\d+)", typ)
            txns.append(Txn(kind=Kind.SPLIT, qty=Decimal(m.group(1)) / Decimal(m.group(2)), **common))
        elif t == "reinvested dividend":
            txns.append(Txn(kind=Kind.DRIP, qty=qty, price=amount / qty, fees=fees, **common))
        elif t == "return of capital":
            txns.append(Txn(kind=Kind.ROC, amount=amount, **common))
        elif t in ("reinvested capital gains distribution", "reinvested cap. gain dist.",
                   "capital gains distribution (reinvested)"):
            txns.append(Txn(kind=Kind.RCGD, amount=amount, **common))
        elif t in ("capital gains dividend", "dividend"):
            if t == "capital gains dividend":
                warnings.append(f"{d}: recorded as 'Capital Gains Dividend' ({amount} CAD). A regular stock dividend "
                                "is dividend income, not a capital gain; imported as a dividend.")
            txns.append(Txn(kind=Kind.DIVIDEND, amount=amount, dividend_type="foreign", **common))
        else:
            warnings.append(f"{d}: unsupported ACB.ca transaction type '{typ}', skipped.")
    return txns, warnings
