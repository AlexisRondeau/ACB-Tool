"""Human-level view of the journal.

events():  groups raw broker rows into one line per real-world event (an RSU vest with its
           sell-to-cover sale and share deposits, a sale order split into fills, a dividend with
           its withholding...), with the ACB effect taken from the engine's ledger.
compare(): side-by-side reconciliation with AdjustedCostBase.ca exports, date by date, with
           running shares and ACB on both sides.
"""
from __future__ import annotations

import csv
import re
from collections import defaultdict
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta
from decimal import Decimal
from pathlib import Path

from ..models import Kind, Txn

ZERO = Decimal(0)


@dataclass
class Event:
    date: date
    symbol: str
    kind: str                     # vest, espp, sale, buy, dividend, drip, transfer, opening, split, roc, rcgd, other
    title: str
    summary: str
    accounts: list[str]
    children: list[Txn] = field(default_factory=list)
    shares_delta: Decimal = ZERO
    acb_delta: Decimal = ZERO
    gain: Decimal | None = None
    stc: bool = False
    notes: list[str] = field(default_factory=list)
    rates: str = ""               # the exchange rate(s) used, filled in by the page

    @property
    def sources(self) -> list[str]:
        return [t.source for t in self.children]


def _q(v: Decimal) -> str:
    return format(v.normalize(), "f") if v else "0"


def _usd(v: Decimal, cur: str = "USD") -> str:
    sign = "US$" if cur == "USD" else ("C$" if cur == "CAD" else cur + " ")
    return f"{sign}{v:,.2f}"


def events(snap) -> list[Event]:
    """snap: services.Snapshot (its txns are already linked for sell-to-cover)."""
    ledger = {}
    for r in snap.results.values():
        for row in r.ledger:
            ledger[row.txn.source] = row
    txns = sorted(snap.txns, key=lambda t: (t.date, t.symbol))
    used: set[str] = set()
    out: list[Event] = []

    def ev(kind, title, summary, rows, **kw):
        e = Event(rows[0].date, rows[0].symbol, kind, title, summary,
                  sorted({t.account for t in rows if t.account}), list(rows), **kw)
        for t in rows:
            used.add(t.source)
            lr = ledger.get(t.source)
            if lr is not None:
                e.shares_delta += lr.shares_change
                e.acb_delta += lr.acb_change
                if lr.gain is not None:
                    e.gain = (e.gain or ZERO) + lr.gain
                if lr.note and "superficial loss" in lr.note:
                    e.notes.append(lr.note)
        out.append(e)
        return e

    by_lot = defaultdict(list)
    for t in txns:
        if t.kind == Kind.SELL and t.lot:
            by_lot[t.lot].append(t)

    # 1) RSU vests (all grants vesting the same day), their sell-to-cover sales and share deposits
    vest_days = defaultdict(list)
    for t in txns:
        if t.kind == Kind.VEST:
            vest_days[(t.symbol, t.date)].append(t)
    for (sym, d), vests in sorted(vest_days.items(), key=lambda kv: kv[0][1]):
        sells = [s for v in vests for s in by_lot.get(v.lot, [])] if any(v.lot for v in vests) else []
        deposits = [t for t in txns if t.kind == Kind.TRANSFER and t.symbol == sym and t.source not in used
                    and d <= t.date <= d + timedelta(days=5) and "Equity Award" in t.note]
        vested = sum((v.qty for v in vests), ZERO)
        withheld = sum((Decimal(m.group(1)) for v in vests for m in [re.search(r"(\d+(?:\.\d+)?) (?:sh )?withheld", v.note)] if m),
                       ZERO)
        sold = sum((s.qty for s in sells), ZERO)
        fmvs = sorted({v.price for v in vests})
        fmv = _usd(fmvs[0], vests[0].currency) if len(fmvs) == 1 else "various prices"
        grants = f" ({len(vests)} grants)" if len(vests) > 1 else ""
        parts = []
        if withheld:
            parts.append(f"{_q(vested + withheld)} shares vested at {fmv}{grants}")
            parts.append(f"{_q(withheld)} withheld for tax")
        else:
            parts.append(f"{_q(vested)} shares vested at {fmv}{grants}")
        if sells:
            px = sorted({s.price for s in sells})
            parts.append(f"{_q(sold)} sold to cover on {min(s.date for s in sells):%b} {min(s.date for s in sells).day}"
                         + (f" at {_usd(px[0])}" if len(px) == 1 else ""))
        parts.append(f"{_q(vested - sold)} kept")
        e = ev("vest", "RSU vest", " · ".join(parts), vests + sells + deposits, stc=bool(sells))
        e.notes = list(dict.fromkeys(e.notes))

    # 2) ESPP purchases
    for t in txns:
        if t.kind == Kind.ESPP and t.source not in used:
            paid = f" (paid {_usd(t.amount / t.qty)}/share)" if t.amount and t.qty else ""
            ev("espp", "ESPP purchase", f"{_q(t.qty)} shares at market value {_usd(t.price, t.currency)}{paid}", [t])

    # 3) dividends: gross + withholding (+ DRIP) per day and account
    div = defaultdict(list)
    for t in txns:
        if t.kind in (Kind.DIVIDEND, Kind.WITHHOLDING, Kind.DRIP) and t.source not in used:
            div[(t.symbol, t.date, t.account)].append(t)
    for (sym, d, acct), rows in sorted(div.items(), key=lambda kv: kv[0][1]):
        gross = sum((t.amount for t in rows if t.kind == Kind.DIVIDEND), ZERO)
        wh = sum((t.amount for t in rows if t.kind == Kind.WITHHOLDING), ZERO)
        drip = [t for t in rows if t.kind == Kind.DRIP]
        cur = rows[0].currency
        bits = []
        if gross:
            bits.append(f"gross {_usd(gross, cur)}")
        if wh:
            bits.append(f"tax withheld {_usd(wh, cur)}")
        if drip:
            bits.append(f"reinvested in {_q(sum((t.qty for t in drip), ZERO))} shares")
        kind = "drip" if drip and not gross else "dividend"
        ev(kind, "Dividend reinvested" if kind == "drip" else "Dividend", " · ".join(bits) or "—", rows)

    # 4) sales and purchases: one line per day, account and side (an order filled in parts)
    for side, label in ((Kind.SELL, "Sale"), (Kind.BUY, "Purchase")):
        groups = defaultdict(list)
        for t in txns:
            if t.kind == side and t.source not in used:
                groups[(t.symbol, t.date, t.account)].append(t)
        for (sym, d, acct), rows in sorted(groups.items(), key=lambda kv: kv[0][1]):
            q = sum((t.qty for t in rows), ZERO)
            value = sum((t.qty * t.price for t in rows), ZERO)
            fees = sum((t.fees for t in rows), ZERO)
            cur = rows[0].currency
            fills = f" in {len(rows)} fills" if len(rows) > 1 else ""
            s = f"{_q(q)} shares{fills} at avg {_usd(value / q, cur)} = {_usd(value, cur)}"
            if fees:
                s += f", fees {_usd(fees, cur)}"
            e = ev("sale" if side == Kind.SELL else "buy", label, s, rows)
            if side == Kind.SELL and any(t.superficial for t in rows):
                e.notes.append("marked superficial loss")

    # 5) transfers between own accounts (no ACB effect)
    tr = defaultdict(list)
    for t in txns:
        if t.kind == Kind.TRANSFER and t.source not in used:
            tr[(t.symbol, t.date, t.account)].append(t)
    for (sym, d, acct), rows in sorted(tr.items(), key=lambda kv: kv[0][1]):
        q = sum((t.qty for t in rows), ZERO)
        what = rows[0].note.replace("Schwab: ", "").split(":")[0] if rows[0].note else "Transfer"
        ev("transfer", "Transfer between your accounts", f"{_q(abs(q))} shares {'out' if q < 0 else 'moved'} · {what}",
           rows)

    # 6) everything else, one line each
    titles = {Kind.OPENING: "Opening balance", Kind.SPLIT: "Split", Kind.ROC: "Return of capital",
              Kind.RCGD: "Reinvested capital gains distribution"}
    for t in txns:
        if t.source in used:
            continue
        if t.kind == Kind.SPLIT:
            s = f"{_q(t.qty)}-for-1 split: share count × {_q(t.qty)}, total ACB unchanged"
        elif t.kind == Kind.OPENING:
            total = t.amount if t.amount else t.qty * t.price + t.fees
            s = f"{_q(t.qty)} shares, total ACB {_usd(total, t.currency)}"
            if not t.amount and t.price:
                s += f" ({_q(t.qty)} × {_usd(t.price, t.currency)})"
        else:
            s = f"{_usd(t.amount, t.currency)}" if t.amount else ""
        ev(t.kind.value.lower(), titles.get(t.kind, t.kind.value.title()), s, [t])

    out.sort(key=lambda e: (e.date, e.symbol, e.kind))
    return out


# ---------------------------------------------------------------- AdjustedCostBase.ca comparison
def _acbca_rows(path: Path) -> tuple[str, str, list[dict]] | None:
    """(name, ticker, rows) of a one-security AdjustedCostBase.ca export; None for another layout (a whole-portfolio
    export has no running share balance or ACB to compare with)."""
    with path.open(newline="", encoding="utf-8-sig") as f:
        rows = list(csv.reader(f))
    name = next((r[1] for r in rows if r[:1] == ["Name"] and len(r) > 1), path.stem)
    ticker = next((r[1] for r in rows if r[:1] == ["Ticker"] and len(r) > 1), "").strip().upper()
    start = next((i for i, r in enumerate(rows) if r[:2] == ["Date", "Transaction"]), None)
    if start is None or "Share Balance" not in rows[start]:
        return None
    hdr = rows[start]
    out = []
    for raw in rows[start + 1:]:
        if not raw or not raw[0]:
            continue
        r = dict(zip(hdr, raw))
        num = lambda k: Decimal(r.get(k, "").replace(",", "").replace("$", "") or 0) if "->" not in r.get(k, "") else ZERO
        out.append({"date": datetime.strptime(r["Date"], "%Y-%b-%d").date(), "security": name,
                    "type": r["Transaction"], "shares": r["Shares"], "amount": num("Amount"),
                    "gain": r.get("Capital Gain (Loss)", ""), "balance": num("Share Balance"),
                    "acb": num("New ACB"), "memo": r.get("Memo", "")})
    return name, ticker, out


def _word(needle: str, text: str) -> bool:
    return bool(needle) and re.search(rf"(?<![A-Z0-9]){re.escape(needle.upper())}(?![A-Z0-9])", text.upper()) is not None


def acbca_securities(files: list[Path], symbols) -> dict[str, dict[str, list[dict]]]:
    """{symbol: {AdjustedCostBase.ca security name: rows}}. A security belongs to a symbol by its ticker; one with
    another ticker (e.g. a separate "sell-to-cover" security) belongs to the symbol, or to the name of a security
    with that ticker, that its name or ticker contains as a word."""
    secs = [s for s in (_acbca_rows(p) for p in files) if s]
    symbols = sorted(symbols, key=len, reverse=True)           # the longest match wins (AVGO before AV)
    out: dict[str, dict[str, list[dict]]] = {}
    main_names = {}
    for name, ticker, rows in secs:
        if ticker in symbols:
            out.setdefault(ticker, {})[name] = rows
            main_names[name] = ticker
    for name, ticker, rows in secs:
        if ticker in symbols:
            continue
        sym = next((s for s in symbols if _word(s, ticker) or _word(s, name)), None) or next(
            (s for n, s in sorted(main_names.items(), key=lambda kv: -len(kv[0])) if _word(n, name)), None)
        if sym:
            out.setdefault(sym, {})[name] = rows
    return out


def latest_acbca_documents(store) -> list[Path]:
    """Newest stored AdjustedCostBase.ca export per security."""
    best = {}
    for d in store.documents().values():
        n = d["name"]
        if not n.startswith("AdjustedCostBase.ca."):
            continue
        sec = n.split(".")[2]
        if sec not in best or d["uploaded_at"] > best[sec]["uploaded_at"]:
            best[sec] = d
    return [store.stored_file(d["stored"]) for d in best.values()]


@dataclass
class CompareRow:
    date: date
    theirs: list[dict]
    ours: list[Event]
    their_shares: Decimal
    their_acb: Decimal
    our_shares: Decimal
    our_acb: Decimal
    flag: str = ""          # "", "timing", "shares", "acb"

    @property
    def share_diff(self) -> Decimal:
        return self.our_shares - self.their_shares

    @property
    def acb_diff(self) -> Decimal:
        return self.our_acb - self.their_acb


def compare(snap, evs: list[Event], files: list[Path], symbol: str = "") -> list[CompareRow]:
    if not symbol:
        symbol = max(snap.results, key=lambda k: snap.results[k].shares, default="")
    # only the AdjustedCostBase.ca securities of this symbol: adding up other stocks' shares would be meaningless
    theirs_by_sec = acbca_securities(files, {t.symbol for t in snap.txns}).get(symbol, {})
    their_by_day = defaultdict(list)
    for rows in theirs_by_sec.values():
        for r in rows:
            their_by_day[r["date"]].append(r)
    our_by_day = defaultdict(list)
    for e in evs:
        if e.symbol == symbol and e.kind != "transfer":
            our_by_day[e.date].append(e)
    res = snap.results.get(symbol)
    our_state = {}
    if res:
        for row in res.ledger:
            our_state[row.txn.date] = (row.shares_after, row.acb_after)
    days = sorted(set(their_by_day) | set(our_by_day) | set(our_state))
    last = {sec: (ZERO, ZERO) for sec in theirs_by_sec}
    ours = (ZERO, ZERO)
    out = []
    for d in days:
        for r in their_by_day.get(d, []):
            last[r["security"]] = (r["balance"], r["acb"])
        ours = our_state.get(d, ours)
        ts = sum((b for b, _ in last.values()), ZERO)
        # leftover ACB on a security with 0 shares (moved elsewhere by an RCGD row) is not counted
        ta = sum((a for b, a in last.values() if b > 0), ZERO)
        if their_by_day.get(d) or our_by_day.get(d):
            out.append(CompareRow(d, their_by_day.get(d, []), our_by_day.get(d, []), ts, ta, ours[0], ours[1]))
    # flags: a share mismatch that resolves within 5 days is just trade vs settlement dates
    for i, row in enumerate(out):
        if abs(row.share_diff) > Decimal("0.0001"):
            later = [r for r in out[i + 1:] if r.date <= row.date + timedelta(days=5)]
            row.flag = "timing" if any(abs(r.share_diff) <= Decimal("0.0001") for r in later) else "shares"
        else:
            prev = next((r for r in reversed(out[:i]) if abs(r.share_diff) <= Decimal("0.0001")), None)
            if prev is not None and abs(row.acb_diff - prev.acb_diff) > 25:
                row.flag = "acb"
    return out
