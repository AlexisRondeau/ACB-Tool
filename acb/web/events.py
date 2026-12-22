"""Human-level view of the journal.

events():  groups raw broker rows into one line per real-world event (an RSU vest with its
           sell-to-cover sale and share deposits, a sale order split into fills, a dividend with
           its withholding...), with the ACB effect taken from the engine's ledger.
compare(): side-by-side reconciliation with AdjustedCostBase.ca exports, date by date, with
           running shares and ACB on both sides.
reconcile(): row by row: each AdjustedCostBase.ca row paired with the app's transaction, and why they differ.
"""
from __future__ import annotations

import csv
import re
from collections import defaultdict
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta
from decimal import Decimal
from pathlib import Path

from .. import deposits as deposits_mod
from ..income import merger_tax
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
    holding: Decimal | None = None  # shares of the security after the event, as the calculation counts them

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
    ledger, order = {}, {}
    for r in snap.results.values():
        for i, row in enumerate(r.ledger):
            ledger[row.txn.source] = row
            order[row.txn.source] = i
    txns = sorted(snap.txns, key=lambda t: (t.date, t.symbol))
    used: set[str] = set()
    out: list[Event] = []

    def ev(kind, title, summary, rows, **kw):
        e = Event(rows[0].date, rows[0].symbol, kind, title, summary,
                  sorted({t.account for t in rows if t.account}), list(rows), **kw)
        last = max((t.source for t in rows if t.source in order), key=order.get, default=None)
        if last is not None:
            e.holding = ledger[last].shares_after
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

    vest_deps, espp_deps = deposits_mod.match(txns)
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
        sells = [s for lot in dict.fromkeys(v.lot for v in vests) for s in by_lot.get(lot, [])]
        deposits = vest_deps.get((sym, d), [])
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
        if deposits:
            parts.append(deposits_mod.deposited_text(deposits))
        e = ev("vest", "RSU vest", " · ".join(parts), vests + sells + deposits, stc=bool(sells))
        e.notes = list(dict.fromkeys(e.notes))

    # 2) ESPP purchases
    for t in txns:
        if t.kind == Kind.ESPP and t.source not in used:
            paid = f" (paid {_usd(t.amount / t.qty)}/share)" if t.amount and t.qty else ""
            dep = espp_deps.get(t.source)
            moved = f" · {deposits_mod.deposited_text([dep])}" if dep else ""
            ev("espp", "ESPP purchase", f"{_q(t.qty)} shares at market value {_usd(t.price, t.currency)}{paid}{moved}",
               [t] + ([dep] if dep else []))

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
        if all(map(merger_tax, rows)):
            ev("tax", "US tax on the VMware merger cash", f"{_usd(abs(wh), cur)} {'refunded' if wh < 0 else 'withheld'} · not a dividend", rows)
            continue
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
        rate = num("Exchange Rate")              # foreign currency per CAD (0.7494 = US$0.7494 per C$1)
        out.append({"date": datetime.strptime(r["Date"], "%Y-%b-%d").date(), "security": name,
                    "type": r["Transaction"], "shares": r["Shares"], "amount": num("Amount"),
                    "gain": r.get("Capital Gain (Loss)", ""), "balance": num("Share Balance"),
                    "acb": num("New ACB"), "memo": r.get("Memo", ""),
                    "qty": num("Shares"), "commission": num("Commission"), "acb_change": num("Change in ACB"),
                    "fx": (1 / rate) if rate else None, "foreign": num("Amount in Foreign Currency"),
                    "foreign_commission": num("Commission in Foreign Currency")})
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


# ---------------------------------------------------------------- row-by-row reconciliation
THEIR_KIND = {"buy": "acquire", "reinvested dividend": "acquire", "sell": "sell", "split": "split",
              "reverse split": "split", "reinvested cap. gain dist.": "rcgd", "return of capital": "roc"}
OUR_KIND = {Kind.BUY: "acquire", Kind.VEST: "acquire", Kind.ESPP: "acquire", Kind.DRIP: "acquire",
            Kind.SELL: "sell", Kind.SPLIT: "split", Kind.RCGD: "rcgd", Kind.ROC: "roc", Kind.OPENING: "acquire"}
DAYS = 7                                    # rows up to a week apart can be the same event (trade vs settlement…)
SAME = Decimal("0.0005")
PRICE_SAME = Decimal("0.005")               # prices within 0.5% are the same price (rounding, cents)
# AdjustedCostBase.ca calls every acquisition "Buy": words in its Memo say which kind it was
MEMO_KINDS = [(re.compile(r"\bespp\b|employee (stock|share) purchase", re.I), Kind.ESPP),
              (re.compile(r"\brsus?\b|\bvest(ed|ing)?\b|\brelease[ds]?\b|\blapse[ds]?\b|restricted", re.I), Kind.VEST),
              (re.compile(r"\bdrip\b|reinvest", re.I), Kind.DRIP)]
KIND_NAMES = {Kind.ESPP: "an ESPP purchase", Kind.VEST: "an RSU vest", Kind.DRIP: "a dividend reinvestment",
              Kind.BUY: "a purchase", Kind.OPENING: "an opening balance"}


def memo_kind(r: dict) -> Kind | None:
    """The kind of acquisition their Memo names (RSU/vest, ESPP, DRIP), if any."""
    for rx, k in MEMO_KINDS:
        if rx.search(r.get("memo") or ""):
            return k
    return None


def their_price(r: dict, currency: str) -> Decimal | None:
    """Their price per share in the transaction's currency: the foreign amount for a foreign-currency row, else
    the CAD amount. None when it can't be compared (no shares, or not the same currency)."""
    if not r.get("qty"):
        return None
    if r.get("fx"):
        return r["foreign"] / r["qty"] if currency != "CAD" and r.get("foreign") else None
    return r["amount"] / r["qty"] if currency == "CAD" and r.get("amount") else None


def price_score(r: dict, t: Txn) -> int:
    """0 = same price per share, 1 = can't tell, 2 = another price."""
    p = their_price(r, t.currency)
    if p is None or not t.price:
        return 1
    return 0 if abs(p - t.price) / t.price <= PRICE_SAME else 2


def memo_score(r: dict, t: Txn) -> int:
    """0 = their Memo names this kind, 1 = it names none, 2 = it names another kind."""
    k = memo_kind(r)
    return 1 if k is None else 0 if k == t.kind else 2


@dataclass
class Pair:
    theirs: list[dict]
    ours: list[Txn]
    status: str                             # match | differs | theirs_only | ours_only | info
    reasons: list[str] = field(default_factory=list)
    stc: list[Txn] = field(default_factory=list)   # the vests' sell-to-cover sales, shown on the same line

    @property
    def date(self) -> date:
        return min([r["date"] for r in self.theirs] + [t.date for t in self.ours])

    @property
    def their_qty(self) -> Decimal:
        return sum((r["qty"] for r in self.theirs), ZERO)

    @property
    def our_qty(self) -> Decimal:
        return sum((t.qty for t in self.ours), ZERO)


@dataclass
class Reconciliation:
    pairs: list[Pair]
    their_shares: Decimal
    their_acb: Decimal
    our_shares: Decimal
    our_acb: Decimal
    first: date | None

    def count(self, status: str) -> int:
        return sum(1 for p in self.pairs if p.status == status)


def _day(d: date) -> str:
    return f"{d:%b} {d.day}, {d.year}"


def _cur(t: Txn) -> str:
    return "US$" if t.currency == "USD" else "C$" if t.currency == "CAD" else t.currency + " "


def reconcile(snap, files: list[Path], symbol: str) -> Reconciliation:
    """Pair each AdjustedCostBase.ca row of this symbol with the app's transaction(s) for the same event, and say
    why a pair differs. Matching: same kind of event (acquisition, sale, split…), up to a week apart, same shares
    (a vest may be matched on the shares kept after its sell-to-cover sale). Rows that don't pair one-to-one are
    then grouped by day (several grants against one Buy, or the other way round)."""
    secs = acbca_securities(files, {t.symbol for t in snap.txns}).get(symbol, {})
    theirs = sorted((r for rows in secs.values() for r in rows), key=lambda r: r["date"])
    first = theirs[0]["date"] if theirs else None
    ledger = {}
    res = snap.results.get(symbol)
    if res:
        for row in res.ledger:
            ledger[row.txn.source] = row
    ours = [t for t in snap.txns if t.symbol == symbol and t.kind in OUR_KIND]
    stc = defaultdict(lambda: ZERO)         # vest lot -> shares sold to cover
    for t in ours:
        if t.kind == Kind.SELL and t.lot:
            stc[t.lot] += t.qty

    def qtys(t: Txn) -> list[Decimal]:
        if t.kind == Kind.VEST and t.lot and stc.get(t.lot):
            return [t.qty, t.qty - (t.sell_to_cover_qty or stc[t.lot])]    # (awards sold together share a lot)
        return [t.qty]

    def kind_of(r: dict) -> str:
        name = r["type"].strip().lower()
        return THEIR_KIND.get(name) or THEIR_KIND.get(name.split(" (")[0].strip(), "other")

    def split_ratio(r: dict) -> Decimal:
        m = re.match(r"\s*([\d.,]+)\s*->\s*([\d.,]+)", r["shares"] or "")
        if m:
            a, b = (Decimal(x.replace(",", "")) for x in m.groups())
            return b / a if a else ZERO
        m = re.search(r"(\d+)-for-(\d+)", r["type"])
        return Decimal(m[1]) / Decimal(m[2]) if m else ZERO

    pairs: list[Pair] = []
    used_t: set[int] = set()
    used_o: set[str] = set()

    # 1) one-to-one: closest dates first
    cands = []
    for i, r in enumerate(theirs):
        k = kind_of(r)
        for t in ours:
            if OUR_KIND[t.kind] != k or abs((t.date - r["date"]).days) > DAYS:
                continue
            if k == "split":
                ok = abs(t.qty - split_ratio(r)) <= SAME
            elif k in ("rcgd", "roc"):
                ok = abs(t.amount * (ledger[t.source].fx if t.source in ledger else 1) - r["amount"]) <= 1
            else:
                ok = any(abs(q - r["qty"]) <= SAME for q in qtys(t))
            if ok:
                rank = (price_score(r, t), memo_score(r, t), abs((t.date - r["date"]).days), 0 if t.qty == r["qty"] else 1)
                cands.append((rank, i, t.source, t))
    # as many pairs as possible (a vest's gross count can equal another grant's net count the same day). Among the
    # rows that fit (same kind of event, shares, within a week), prefer the same price per share (a "Buy" at the
    # vest's market value is the vest, at the price paid a purchase), then the kind their Memo names, then the
    # closest date: augmenting paths over the candidates in order of preference
    options = defaultdict(list)
    by_src = {}
    for c in sorted(cands, key=lambda c: c[0]):
        options[c[1]].append(c[2])
        by_src[c[2]] = c[3]
    owner: dict[str, int] = {}

    def augment(i: int, seen: set) -> bool:
        for src in options[i]:
            if src in seen:
                continue
            seen.add(src)
            if src not in owner or augment(owner[src], seen):
                owner[src] = i
                return True
        return False
    for i in sorted(options, key=lambda i: theirs[i]["date"]):
        augment(i, set())
    for src, i in owner.items():
        used_t.add(i)
        used_o.add(src)
        pairs.append(Pair([theirs[i]], [by_src[src]], "match"))

    # 2) the rest, grouped by day and kind: several rows on one side for one row (or more) on the other
    left_t = defaultdict(list)
    for i, r in enumerate(theirs):
        if i not in used_t and kind_of(r) in ("acquire", "sell"):
            left_t[(r["date"], kind_of(r))].append(i)
    left_o = defaultdict(list)
    for t in ours:
        if t.source not in used_o and OUR_KIND[t.kind] in ("acquire", "sell") and not (t.kind == Kind.SELL and t.lot):
            left_o[(t.date, OUR_KIND[t.kind])].append(t)
    for (d, k), idx in sorted(left_t.items()):
        want = sum((theirs[i]["qty"] for i in idx), ZERO)
        best = None
        for (od, ok_), ts in left_o.items():
            if ok_ != k or abs((od - d).days) > DAYS or any(t.source in used_o for t in ts):
                continue
            gross = sum((t.qty for t in ts), ZERO)
            net = sum((qtys(t)[-1] for t in ts), ZERO)
            if abs(gross - want) <= SAME or abs(net - want) <= SAME:
                if best is None or abs((od - d).days) < abs((best[0] - d).days):
                    best = (od, ts)
        if best:
            for t in best[1]:
                used_o.add(t.source)
            used_t.update(idx)
            pairs.append(Pair([theirs[i] for i in idx], list(best[1]), "match"))

    # 3) a matched vest carries its sell-to-cover sales; explain each pair
    for p in pairs:
        lots = {t.lot for t in p.ours if t.kind == Kind.VEST and t.lot}
        p.stc = [t for t in ours if t.kind == Kind.SELL and t.lot in lots and t.source not in used_o]
        used_o.update(t.source for t in p.stc)
        _explain(p, ledger, stc, qtys)
    for i, r in enumerate(theirs):
        if i in used_t:
            continue
        k = kind_of(r)
        p = Pair([r], [], "theirs_only")
        if k == "other" and not r["acb_change"] and not r["qty"] or r["type"].strip().lower() in (
                "capital gains dividend", "dividend", "interest"):
            p.status = "info"
            p.reasons.append("Income with no effect on shares or ACB: nothing to match. The app keeps dividends "
                             "with your income.")
        elif k == "rcgd":
            p.status = "info"
            p.reasons.append("AdjustedCostBase.ca bookkeeping with no row in the app: it moves ACB in from another of "
                             "its securities (e.g. a separate sell-to-cover security). The app keeps the sell-to-cover "
                             "sale with its vest instead. Compare the total ACB rather than this row.")
        else:
            near = [t for t in ours if OUR_KIND[t.kind] == k and abs((t.date - r["date"]).days) <= DAYS
                    and t.source not in used_o]
            p.reasons.append("Not in the app: a file not imported yet, or recorded differently."
                             + (" Closest app row: " + ", ".join(f"{t.kind.value.lower()} of {t.qty.normalize():f} on "
                                                                  f"{_day(t.date)}" for t in near[:2]) + "."
                                if near else ""))
        pairs.append(p)
    for t in ours:
        if t.source in used_o:
            continue
        p = Pair([], [t], "ours_only")
        if t.kind == Kind.SELL and t.lot:
            p.status = "info"
            p.reasons.append("Sell-to-cover sale: AdjustedCostBase.ca usually keeps these in a separate security. "
                             "Upload that security's export too (e.g. \"Broadcom STC\") to compare it.")
        elif first and t.date < first:
            p.status = "info"
            p.reasons.append(f"Before the AdjustedCostBase.ca history starts ({_day(first)}): e.g. shares from a "
                             "merger or an earlier opening balance, tracked there in another security.")
        else:
            p.reasons.append("Not in AdjustedCostBase.ca: missing there, or imported twice in the app.")
        pairs.append(p)
    pairs.sort(key=lambda p: (p.date, p.status))

    last = {}
    for r in theirs:
        last[r["security"]] = (r["balance"], r["acb"])
    ts = sum((b for b, _ in last.values()), ZERO)
    ta = sum((a for b, a in last.values() if b > 0), ZERO)
    return Reconciliation(pairs, ts, ta, res.shares if res else ZERO, res.acb if res else ZERO, first)


def _explain(p: Pair, ledger: dict, stc: dict, qtys) -> None:
    """Why a matched pair differs (or the notes that are normal, like a vest counted gross vs net)."""
    r0, t0 = p.theirs[0], p.ours[0]
    kind = OUR_KIND[t0.kind]
    tdates = sorted({r["date"] for r in p.theirs})
    odates = sorted({t.date for t in p.ours})
    if tdates != odates:
        gap = abs((odates[0] - tdates[0]).days)
        p.reasons.append(f"Dated {gap} day{'s' if gap != 1 else ''} apart (AdjustedCostBase.ca {_day(tdates[0])}, app "
                         f"{_day(odates[0])}): usually settlement or deposit date vs trade or vest date. Normal.")
    if kind == "split" or kind in ("rcgd", "roc"):
        return
    named = {memo_kind(r) for r in p.theirs} - {None}
    kinds = {t.kind for t in p.ours}
    if named and not named & kinds:
        p.status = "differs"
        p.reasons.append(f"Their memo says {KIND_NAMES.get(next(iter(named)), 'another kind')}, but this row pairs "
                         f"with {' and '.join(sorted(KIND_NAMES.get(k, k.value.lower()) for k in kinds))} in the app "
                         "(same day and shares). Check which it is: AdjustedCostBase.ca records every acquisition "
                         "as \"Buy\".")
    if len(p.ours) > 1 or len(p.theirs) > 1:
        p.reasons.append(f"{len(p.theirs)} AdjustedCostBase.ca row{'s' if len(p.theirs) != 1 else ''} for "
                         f"{len(p.ours)} app row{'s' if len(p.ours) != 1 else ''} (e.g. grants recorded together).")
    if abs(p.our_qty - p.their_qty) > SAME and any(t.kind == Kind.VEST for t in p.ours):
        sold = sum((stc.get(lot, ZERO) for lot in {t.lot for t in p.ours if t.kind == Kind.VEST}), ZERO)
        p.reasons.append(f"The app records the full vest ({p.our_qty.normalize():f} shares) and the "
                         f"{sold.normalize():f} sold to cover as a sale; AdjustedCostBase.ca records the "
                         f"{p.their_qty.normalize():f} kept. Normal.")
    # value per share in CAD, and what makes it differ: the price or the exchange rate
    lr = ledger.get(t0.source)
    our_fx = lr.fx if lr is not None else (Decimal(1) if t0.currency == "CAD" else None)
    their_qty = p.their_qty
    if not their_qty or our_fx is None:
        return
    their_ps = sum((r["amount"] for r in p.theirs), ZERO) / their_qty
    price = t0.price if t0.kind != Kind.OPENING else (t0.amount / t0.qty if t0.qty else ZERO)
    our_ps = price * our_fx
    problems = []
    if their_ps and abs(our_ps - their_ps) / their_ps > Decimal("0.001"):
        their_fx = r0.get("fx")
        their_px = (sum((r["foreign"] for r in p.theirs), ZERO) / their_qty) if their_fx else their_ps
        if t0.currency != "CAD" and their_fx and abs(their_fx - our_fx) / our_fx > Decimal("0.0005"):
            problems.append(f"Exchange rate: AdjustedCostBase.ca {their_fx:.4f}, app {our_fx:.4f}"
                            + (" (your override)" if t0.fx is not None else " (Bank of Canada)") + ".")
        if their_px and abs(their_px - price) / price > Decimal("0.001") if price else False:
            problems.append(f"Price per share: AdjustedCostBase.ca {_cur(t0)}{their_px:,.4f}, app "
                            f"{_cur(t0)}{price:,.4f}.")
        if not problems:
            problems.append(f"Value per share: AdjustedCostBase.ca C${their_ps:,.4f}, app C${our_ps:,.4f}.")
        diff = (our_ps - their_ps) * their_qty
        problems[-1] += f" Effect: C${diff:+,.2f} on {'the ACB' if kind == 'acquire' else 'the proceeds'}."
    their_fee = sum((r["commission"] for r in p.theirs), ZERO)
    our_fee = sum((t.fees for t in p.ours), ZERO) * our_fx
    if abs(their_fee - our_fee) > Decimal("0.05"):
        problems.append(f"Fees: AdjustedCostBase.ca C${their_fee:,.2f}, app C${our_fee:,.2f}.")
    if problems:
        p.status = "differs"
        p.reasons += problems
