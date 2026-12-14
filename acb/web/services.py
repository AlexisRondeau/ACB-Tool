"""Read-only calculations for the web pages and exports (nothing here writes data)."""
from __future__ import annotations

from collections import defaultdict
from dataclasses import dataclass, field
from datetime import date, timedelta
from decimal import Decimal

from ..engine import Options, SecurityResult, compute, link_sell_to_cover
from ..fx import BankOfCanadaFx, FxError
from ..income import summarize as income_summary
from ..models import Kind, Txn
from .store import Store

ZERO = Decimal(0)


@dataclass
class Snapshot:
    txns: list[Txn]
    results: dict[str, SecurityResult]
    fallbacks: list[Txn]
    settings: dict
    errors: list[str] = field(default_factory=list)


def snapshot(store: Store, fx: BankOfCanadaFx) -> Snapshot:
    s = store.settings()
    txns = store.txns()
    fallbacks = link_sell_to_cover(txns)
    errors = []
    for cur in {t.currency for t in txns if t.fx is None} - {"CAD"}:
        dates = [t.date for t in txns if t.currency == cur and t.fx is None]
        try:
            fx.prefetch(cur, min(dates), max(dates))
        except FxError as e:
            errors.append(str(e))
    opt = Options(superficial_loss=bool(s["superficial_loss"]), designate_47_3=bool(s["designate_47_3"]))
    try:
        results = compute(txns, fx, opt)
    except FxError as e:
        errors.append(str(e))
        results = {}
    return Snapshot(txns, results, fallbacks, s, errors)


def years_in(snap: Snapshot) -> list[int]:
    ys = {t.date.year for t in snap.txns} | {d.tax_year for r in snap.results.values() for d in r.dispositions}
    return sorted(ys, reverse=True)


def gains_by_year(snap: Snapshot) -> list[dict]:
    inc, rate = Decimal(str(snap.settings["inclusion_rate"])), Decimal(str(snap.settings["marginal_rate"]))
    by = defaultdict(lambda: dict(proceeds=ZERO, acb=ZERO, outlays=ZERO, gain=ZERO, denied=ZERO, sales=0,
                                   shares=ZERO, shares_by={}))
    for sym, r in snap.results.items():
        for d in r.dispositions:
            y = by[d.tax_year]
            y["shares"] += d.qty
            y["shares_by"][sym] = y["shares_by"].get(sym, ZERO) + d.qty
            y["proceeds"] += d.proceeds
            y["acb"] += d.acb
            y["outlays"] += d.outlays
            y["gain"] += d.gain
            y["denied"] += d.denied_loss
            y["sales"] += 1
    out = []
    for year in sorted(by, reverse=True):
        y = by[year]
        taxable = y["gain"] * inc
        out.append({"year": year, **y, "taxable": taxable, "est_tax": max(taxable, ZERO) * rate})
    return out


def dispositions(snap: Snapshot, year: int) -> list[tuple[str, object]]:
    return [(sym, d) for sym, r in snap.results.items() for d in r.dispositions if d.tax_year == year]


def income(snap: Snapshot, fx, year: int):
    return income_summary(snap.txns, fx, year)


def series(snap: Snapshot) -> dict[str, list[dict]]:
    """Per security: one point per day with ledger activity (step line): shares and ACB/share at the end of
    that day, plus a plain-language list of what happened (for the chart tooltips)."""
    from .events import events as build_events

    happened: dict[tuple[str, str], list[dict]] = defaultdict(list)
    for e in build_events(snap):
        if e.kind == "transfer" or (not e.shares_delta and not e.acb_delta):
            continue                                  # no effect on the charts (e.g. a cash dividend)
        head = e.title
        if e.shares_delta:
            head += f": {'+' if e.shares_delta > 0 else '−'}{abs(e.shares_delta).normalize():f} shares"
        detail = e.summary
        if e.gain is not None and e.gain.quantize(Decimal("0.01")) != 0:
            detail += f" · {'gain' if e.gain > 0 else 'loss'} C${abs(e.gain):,.2f}"
        if e.notes:
            detail += " · denied superficial loss added to ACB"
        happened[(e.symbol, e.date.isoformat())].append({"head": head, "detail": detail})
    out = {}
    for sym, r in snap.results.items():
        pts = []
        for row in r.ledger:
            d = row.txn.date.isoformat()
            p = {"date": d, "shares": float(row.shares_after), "acb_per_share": float(row.acb_per_share),
                 "acb": float(row.acb_after), "events": happened.get((sym, d), [])}
            if pts and pts[-1]["date"] == d:
                pts[-1] = p          # keep the end-of-day state
            else:
                pts.append(p)
        out[sym] = pts
    return out


def missing_actions(snap: Snapshot, symbols) -> list[dict]:
    """Buttons that fix missing history: import files, or add an OPENING row the day before the first oversale."""
    acts = [{"label": "Import files", "href": "/import"}]
    for sym in sorted(symbols):
        r = snap.results.get(sym)
        day = (r.first_missing if r and r.first_missing else date.today()) - timedelta(days=1)
        acts.append({"label": f"Add {sym} opening balance",
                     "preset": {"kind": "OPENING", "symbol": sym, "date": day.isoformat(), "currency": "CAD",
                                "qty": f"{r.missing_shares.normalize():f}" if r else ""}})
    acts.append({"label": "View transactions", "href": "/transactions"})
    return acts


ACQUIRE_NAMES = {Kind.OPENING: "opening balance", Kind.BUY: "purchase", Kind.VEST: "RSU vest",
                 Kind.ESPP: "ESPP purchase", Kind.DRIP: "reinvested dividend"}


def health(store: Store, snap: Snapshot) -> list[dict]:
    """Whole-history data problems, each with a way to fix it. Empty list = healthy."""
    out = []

    def add(level, title, detail, actions=()):
        out.append({"level": level, "title": title, "detail": detail, "actions": list(actions)})

    for e in snap.errors:
        add("error", "Exchange rates unavailable", e + " Check your internet connection, or enter the rate in the "
            "transaction's FX field.", [{"label": "View transactions", "href": "/transactions?view=rows"}])
    for sym, r in snap.results.items():
        if r.missing_shares:
            add("error", f"{sym}: {r.missing_shares.normalize():f} share(s) sold that were never bought",
                f"First short sale on {r.first_missing}. Their ACB counts as $0, so gains are overstated.",
                missing_actions(snap, [sym]))
        free = [x for x in r.ledger if x.txn.kind in ACQUIRE_NAMES and x.shares_change > 0 and not x.acb_change]
        for x in free[:5]:
            t = x.txn
            add("error", f"{sym}: {ACQUIRE_NAMES[t.kind]} of {t.qty.normalize():f} share(s) on {t.date} has no cost",
                "These shares count as costing $0, which overstates your gain when they're sold. "
                + ("Enter the total ACB in Amount, or the ACB per share in Price." if t.kind == Kind.OPENING
                   else "Enter the price per share."),
                [{"label": "Fix this transaction", "edit": t.source}])
        if len(free) > 5:
            add("error", f"{sym}: {len(free) - 5} more acquisition(s) with no cost", "Check the ACB ledger.",
                [{"label": "Open ACB ledger", "href": f"/ledger/{sym}"}])
    if snap.fallbacks:
        add("warn", f"{len(snap.fallbacks)} sell-to-cover vest(s) without a matching brokerage sale",
            "Treated as shares withheld for tax. If the shares were really sold, import the brokerage export "
            "covering those dates.", [{"label": "Import files", "href": "/import"},
                                      {"label": "View those vests", "href": "/transactions?view=rows&kind=VEST"}])
    pend = store.pending_imports()
    if pend:
        add("warn", f"{len(pend)} import(s) waiting for review", ", ".join(p["filename"] for p in pend),
            [{"label": "Review imports", "href": "/import"}])
    return out


def checklist(store: Store, snap: Snapshot, year: int) -> list[dict]:
    """Items to resolve before the year goes to the accountant. level: error | warn | info | ok."""
    items = []

    def add(level, title, detail="", link="", actions=()):
        items.append({"level": level, "title": title, "detail": detail, "link": link, "actions": list(actions)})

    for e in snap.errors:
        add("error", "Exchange rates unavailable", e)
    pend = store.pending_imports()
    if pend:
        add("warn", f"{len(pend)} import(s) waiting for review", ", ".join(p["filename"] for p in pend), "/import")
    disp = dispositions(snap, year)
    missing = [(s, d) for s, d in disp if any("missing" in w for w in d.warnings)]
    if missing:
        add("error", f"{len(missing)} sale(s) exceed known holdings",
            "History before these sales is missing, so their ACB counts as 0 and the gain is overstated. "
            "Import the files that hold your purchases and vests (for Schwab, the Equity Awards export too, "
            "plus older broker statements), or add an opening balance.",
            f"/years/{year}#sales", missing_actions(snap, {s for s, _ in missing}))
    open_w = [(s, d) for s, d in disp if any("window is open" in w for w in d.warnings)]
    if open_w:
        add("warn", f"{len(open_w)} loss sale(s) still inside the 30-day superficial-loss window",
            "A purchase, vest, ESPP or DRIP before the window closes would deny the loss.", f"/years/{year}#sales")
    fb = [t for t in snap.fallbacks if t.date.year == year]
    if fb:
        add("warn", f"{len(fb)} sell-to-cover vest(s) without a matching brokerage sale",
            "Treated as shares withheld. Import the brokerage export covering these dates if they were sold.",
            "/transactions?year=%d&kind=VEST" % year)
    designated = [(s, d) for s, d in disp if d.designated_47_3]
    if designated:
        add("info", f"{len(designated)} sale(s) use the s.47(3) designation",
            "The designation must be made in the return for this year: include the note from the export.")
    denied = [(s, d) for s, d in disp if d.denied_loss]
    if denied:
        add("info", f"{len(denied)} superficial loss(es) denied this year",
            f"Total {sum((d.denied_loss for _, d in denied), ZERO):,.2f} CAD added to the ACB of the shares kept.")
    linked = {src for doc in store.documents().values() for src in doc["links"]}
    year_txns = [t for t in snap.txns if t.date.year == year and t.kind not in (Kind.TRANSFER,)]
    undocumented = [t for t in year_txns if t.source not in linked]
    if undocumented:
        add("info", f"{len(undocumented)} of {len(year_txns)} transaction(s) have no supporting document",
            "Attach broker confirmations or statements so each figure can be traced in an audit.",
            f"/transactions?year={year}&undocumented=1")
    elif year_txns:
        add("ok", "Every transaction this year is backed by a stored document")
    divs = [t for t in snap.txns if t.date.year == year and t.kind == Kind.DIVIDEND]
    if divs:
        add("info", "Dividends: compare with your slips",
            "Check the income report against your T5 / RL-3 / 1042-S slips; dividends are income, not capital gains.",
            f"/years/{year}#income")
    if not any(i["level"] in ("error", "warn") for i in items):
        add("ok", "No blocking issues found")
    return items


def year_level(items: list[dict]) -> str:
    for lvl in ("error", "warn"):
        if any(i["level"] == lvl for i in items):
            return lvl
    return "ok"
