"""Read-only calculations for the web pages and exports (nothing here writes data)."""
from __future__ import annotations

import hashlib
import re
from collections import defaultdict
from dataclasses import dataclass, field, replace
from functools import cached_property
from urllib.parse import urlencode
from datetime import date, timedelta
from decimal import Decimal

from .. import dedupe, deposits, journal, oddities, provinces
from .. import drip as drip_plan
from ..engine import Options, SecurityResult, compute, fx_date, link_sell_to_cover
from ..fx import FIRST_DAILY_SERIES_DATE, BankOfCanadaFx, FxError
from ..importers import etrade, fidelity, splits
from ..income import merger_tax, summarize as income_summary, summarize_merger_tax
from ..models import ACQUISITIONS, Kind, Txn
from ..oddities import PLAN_DATES
from ..oddities import day_text as _day
from .store import DONE_STATUSES, Store

ZERO = Decimal(0)


@dataclass
class Snapshot:
    txns: list[Txn]
    results: dict[str, SecurityResult]
    fallbacks: list[Txn]
    settings: dict
    errors: list[str] = field(default_factory=list)
    designation_effect: list[dict] = field(default_factory=list)   # per tax year, gains without vs with s.47(3)
    provisional: list[tuple[Txn, date]] = field(default_factory=list)  # converted at an estimated rate (not published yet)
    rate_errors: list[tuple[Txn | None, str]] = field(default_factory=list)  # (transaction, why): its security is left out
    fx: object = None                                               # the rates it was calculated with


SYMBOLS = {"USD": "US$", "CAD": "C$", "EUR": "€", "GBP": "£"}


def rate_info(t: Txn, fx, snap: Snapshot) -> dict | None:
    """The exchange rate that converts this transaction to CAD: rate, the day it was published, and where it came
    from (Bank of Canada daily rate, its legacy noon rate before 2017, your override, or an estimate while the day's
    rate isn't published yet). None for CAD rows, or if no rate is known."""
    if t.currency == "CAD" or t.kind in NO_MONEY:       # a transfer or split moves shares, not money
        return None
    if t.fx is not None:
        return {"rate": t.fx, "date": None, "source": "your override"}
    d = fx_date(t, bool(snap.settings.get("fx_settlement")))
    try:
        rate = fx.rate(t.currency, d)
        used = fx.rate_date(t.currency, d) or d
    except (FxError, KeyError, ValueError):
        return None
    if any(p.source == t.source for p, _ in snap.provisional):
        source = "estimate, rate not published yet"
    elif d < FIRST_DAILY_SERIES_DATE:
        source = "Bank of Canada noon rate"
    else:
        source = "Bank of Canada"
    return {"rate": rate, "date": used, "source": source}


def rate_text(t: Txn, info: dict | None) -> str:
    """"US$1 = C$1.3642 · Bank of Canada, Mar 3, 2025"."""
    if not info:
        return ""
    when = f", {info['date']:%b} {info['date'].day}, {info['date'].year}" if info["date"] else ""
    return f"{SYMBOLS.get(t.currency, t.currency + ' ')}1 = C${info['rate']:.4f} · {info['source']}{when}"


def event_rates(e, fx, snap: Snapshot) -> str:
    """The rate(s) an event's rows were converted at, one per distinct rate and day."""
    seen = {}
    for t in e.children:
        txt = rate_text(t, rate_info(t, fx, snap))
        if txt:
            seen.setdefault(txt, None)
    return " | ".join(seen)


def snapshot(store: Store, fx: BankOfCanadaFx) -> Snapshot:
    s = store.settings()
    txns = store.txns()
    fallbacks = link_sell_to_cover(txns)
    for cur in {t.currency for t in txns if t.fx is None} - {"CAD"}:
        dates = [t.date for t in txns if t.currency == cur and t.fx is None]
        try:
            fx.prefetch(cur, min(dates), max(dates) + timedelta(days=5))   # settlement dates come later
        except FxError:
            pass    # offline: the saved rates still work, and a rate that's really missing stops `compute` below
    opt = Options(superficial_loss=bool(s["superficial_loss"]), designate_47_3=bool(s["designate_47_3"]),
                  fx_settlement=bool(s["fx_settlement"]))
    failed: list[FxError] = []
    results = compute(txns, fx, opt, errors=failed)     # a missing rate leaves out only its own security
    rate_errors = [(getattr(e, "txn", None), str(e)) for e in failed]
    effect = []
    if results and not opt.designate_47_3 and not s.get("hide_47_3_hint"):
        vest_lots = {t.lot for t in txns if t.kind == Kind.VEST and t.lot}
        if any(t.kind == Kind.SELL and t.lot in vest_lots for t in txns):
            alt = compute(txns, fx, replace(opt, designate_47_3=True), errors=[])

            def by_year(res):
                out = defaultdict(lambda: ZERO)
                for r in res.values():
                    for d in r.dispositions:
                        out[d.tax_year] += d.gain
                return out
            now, then = by_year(results), by_year(alt)
            effect = [{"year": y, "now": now[y], "designated": then[y]}
                      for y in sorted(set(now) | set(then), reverse=True) if alt and abs(now[y] - then[y]) >= 1]
    return Snapshot(txns, results, fallbacks, s, [m for _, m in rate_errors], effect,
                    provisional_rates(txns, fx, opt.fx_settlement), rate_errors, fx)


def rate_problems(snap: Snapshot, year: int | None = None) -> list[dict]:
    """One item per security that can't be calculated for want of an exchange rate, pointing at the transaction to
    fix. year: only securities with a transaction that year (for that year's checklist)."""
    out = []
    for t, msg in snap.rate_errors:
        if t is None:
            out.append({"title": "Exchange rates unavailable", "detail": msg + " Check your internet connection, or "
                        "enter the rate in the transaction's FX field.",
                        "actions": [{"label": "View transactions", "href": "/transactions?view=rows"}]})
            continue
        if year is not None and not any(x.symbol == t.symbol and x.date.year == year for x in snap.txns):
            continue
        early = t.date < FIRST_DAILY_SERIES_DATE
        what = ACQUIRE_NAMES.get(t.kind) or {Kind.SELL: "sale", Kind.ROC: "return of capital",
                                             Kind.RCGD: "reinvested capital gain"}.get(t.kind, t.kind.value.lower())
        why = (msg if early else
               f"{msg} Check your internet connection and refresh the rates, or type the rate in the transaction's "
               "FX field.")
        out.append({"title": f"{t.symbol}: no exchange rate for the {what} on {t.date}",
                    "detail": why + f" Until then {t.symbol}'s holdings and gains can't be calculated; your other "
                              "securities aren't affected.",
                    "actions": [{"label": "Fix this transaction", "edit": t.source, "primary": True}]
                               + ([] if early else [{"label": "Refresh rates", "post": "/api/fx/refresh"}])})
    return out


NO_MONEY = (Kind.TRANSFER, Kind.SPLIT)   # share movements only: no amount to convert, so no rate needed


def provisional_rates(txns: list[Txn], fx, settlement: bool) -> list[tuple[Txn, date]]:
    """Transactions whose Bank of Canada rate isn't published yet (dated today, or settling later): they use the
    latest published rate until the real one comes out, then update by themselves."""
    check = getattr(fx, "is_provisional", None)
    if check is None:
        return []
    out = []
    for t in txns:
        if t.currency != "CAD" and t.fx is None and t.kind not in NO_MONEY:
            d = fx_date(t, settlement)
            if check(t.currency, d):
                out.append((t, d))
    return out


def provisional_detail(items: list[tuple[Txn, date]]) -> str:
    shown = ", ".join(f"{t.date} {t.kind.value} {t.symbol}" + (f" (settles {d})" if d != t.date else "")
                      for t, d in items[:5]) + (f" and {len(items) - 5} more" if len(items) > 5 else "")
    return (f"{shown}. The Bank of Canada publishes each business day's rate around 4:30 pm Eastern, so these use "
            "the latest published rate as an estimate for now. Nothing to do: the real rate replaces it automatically "
            "the next time the app opens after it's published. Wait for it before sending the year to your "
            "accountant, or enter the exact rate in the transaction's FX field if you have it.")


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


def vmware_tax(snap: Snapshot, fx, year: int) -> dict | None:
    """US tax withheld on the VMware merger cash, with its explanation for the tax page and the exports."""
    tax = summarize_merger_tax(snap.txns, fx, year)
    if tax:
        tax["label"] = "US tax withheld on the VMware merger cash"
        tax["why"] = (f"{tax['broker']} treated the cash as a dividend for US tax. In Canada it's sale proceeds, already in your "
                      "capital gain: don't report it as a dividend too. Ask a cross-border tax professional whether to claim "
                      "this tax back from the IRS or as a foreign tax credit in Canada. The credit may be refused if the "
                      "tax treaty doesn't let the US tax this gain.")
        if tax["usd"] < 0:
            tax["label"] = "US tax on the VMware merger cash: refunded"
            tax["why"] = ("A refund isn't income. If you claimed this tax as a foreign tax credit in Canada, ask your accountant "
                          "whether that return has to be corrected.")
    return tax


MERGER_REFUND_UNTIL = date(2028, 1, 1)      # a refund of tax withheld in November 2023 is surely too late by then

DAY_LABELS = {Kind.OPENING: "opening balance", Kind.BUY: "purchase", Kind.VEST: "RSU vest", Kind.ESPP: "ESPP",
              Kind.DRIP: "DRIP", Kind.SELL: "sale", Kind.ROC: "return of capital", Kind.RCGD: "reinvested distribution",
              Kind.SPLIT: "split"}


def daily_ledger(snap: Snapshot, symbol: str) -> list[dict]:
    """A security's ledger with one row per day, newest first: what happened that day (e.g. "RSU vest +230 · sold to
    cover −122"), the net change in shares, and shares / ACB / ACB per share at the end of the day (the chart's points)."""
    r = snap.results.get(symbol)
    if not r:
        return []
    vest_lots = {t.lot for t in snap.txns if t.kind == Kind.VEST and t.lot}
    days: dict[date, dict] = {}
    for row in r.ledger:
        t = row.txn
        d = days.setdefault(t.date, {"date": t.date, "parts": [], "change": ZERO})
        if t.kind == Kind.SPLIT:
            part = f"split {t.qty.normalize():f}:1"
        elif t.kind in (Kind.ROC, Kind.RCGD):
            part = DAY_LABELS[t.kind]
        else:
            label = "sold to cover" if t.kind == Kind.SELL and t.lot in vest_lots else DAY_LABELS.get(t.kind, t.kind.value.lower())
            q = row.shares_change
            part = f"{label} {'+' if q > 0 else '−' if q < 0 else ''}{abs(q).normalize():f}"
        d["parts"].append(part)
        d["change"] += row.shares_change
        d.update(shares=row.shares_after, acb=row.acb_after, acb_per_share=row.acb_per_share)
    out = [dict(d, what=" · ".join(d.pop("parts"))) for d in days.values()]
    return sorted(out, key=lambda d: d["date"], reverse=True)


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
        qty = f"{r.missing_shares.normalize():f}" if r else ""
        acts.append({"label": f"Add {sym} opening balance", "primary": True,
                     "href": f"/opening?symbol={sym}&date={day.isoformat()}&shares={qty}"})
    acts.append({"label": "View transactions", "href": "/transactions"})
    return acts


ACQUIRE_NAMES = {Kind.OPENING: "opening balance", Kind.BUY: "purchase", Kind.VEST: "RSU vest",
                 Kind.ESPP: "ESPP purchase", Kind.DRIP: "reinvested dividend"}


def issue_counts(items: list[dict]) -> dict:
    """{'error': n, 'warn': n} for the side-menu badge: things to fix, not tips."""
    return {lvl: sum(1 for i in items if i["level"] == lvl) for lvl in ("error", "warn")}


_DATA_FILES = ("journal.csv", "imports.json", "quickstart.json", "drip.json", "meta.json", "settings.toml",
               "locks.json", "years.json", "deleted.json", "documents.json",
               "fx_cache.json")     # saved only when new rates arrive: a rate error or estimate clears with it


class PageData:
    """Data-folder reads that the health check and the year checklists of one page share, each done at most once
    (the dashboard builds up to six checklists)."""

    def __init__(self, store: Store, snap: Snapshot):
        self.store, self.snap = store, snap

    @cached_property
    def imports(self) -> list[dict]:
        return self.store.imports()

    @cached_property
    def pending(self) -> list[dict]:
        return [r for r in self.imports if r["status"] == "staged"]

    @cached_property
    def drip(self) -> dict[str, dict]:
        """{symbol: DRIP mismatches over the whole history}"""
        return {sym: drip_plan.mismatches(self.snap.txns, sym, changes, date.today())
                for sym, changes in sorted(self.store.drip().items())}

    @cached_property
    def fidelity_vests(self) -> dict[str, list]:
        return self.store.fidelity_vests(self.snap.txns)

    @cached_property
    def linked(self) -> set[str]:
        return {src for doc in self.store.documents().values() for src in doc["links"]}


def issue_badge(store: Store, snap_fn, items: list[dict] | None = None) -> dict:
    """Dashboard issue counts, remembered until a data file changes (or the day does: some checks depend on today),
    so pages other than the dashboard don't recompute the health check for the badge. items: the dashboard's own
    health check, remembered as is."""
    if items is None:
        cached = getattr(store, "_issue_cache", None)
        if cached and cached[0] == (store._stamp(*_DATA_FILES), date.today()):
            return cached[1]
        items = health(store, snap_fn())
    counts = issue_counts(items)
    store._issue_cache = ((store._stamp(*_DATA_FILES), date.today()), counts)   # after any rates it downloaded
    return counts


def health(store: Store, snap: Snapshot, data: PageData | None = None) -> list[dict]:
    """Whole-history data problems, each with a way to fix it. Empty list = healthy."""
    data = data or PageData(store, snap)
    out = []

    def add(level, title, detail, actions=()):
        out.append({"level": level, "title": title, "detail": detail, "actions": list(actions)})

    for p in rate_problems(snap):
        add("error", p["title"], p["detail"], p["actions"])
    rows_now = store.txns()
    dup = duplicate_items(rows_now, store.schwab_vests_out(rows_now))
    copies = dedupe.acbca_copies(store.txns())
    if copies:
        shown = "; ".join(f"{a.symbol} {_q(a.qty)} on {a.date} (from {dedupe.broker_of(b[0])}: "
                          f"{' + '.join(_q(x.qty) for x in b)} on {b[0].date})" for a, b in copies[:5])
        add("error", f"{len(copies)} AdjustedCostBase.ca transaction(s) probably counted twice",
            f"They have the same shares and day as transactions from your broker files: {shown}"
            + (f" and {len(copies) - 5} more" if len(copies) > 5 else "") + ". Keep one source per account: the broker "
            "file is the better one. The AdjustedCostBase.ca export stays stored, so you can still compare it.",
            [{"label": "Remove the AdjustedCostBase.ca copies", "post": "/api/acbca-copies/remove", "primary": True,
              "confirm": f"Remove these {len(copies)} AdjustedCostBase.ca transaction(s)? The broker's stay. Each change is "
                         "kept in the change log."},
             {"label": "They're different transactions", "post": "/api/acbca-copies/keep",
              "confirm": "Keep both, and stop showing this?"},
             {"label": "View transactions", "href": rows_link([t for a, b in copies for t in (a, *b)], dup=1)}])
    for sym, rows, split in splits.split_mix(store.txns()):
        ratio = splits.factor(sym, rows[0].date).normalize()
        add("error", f"{sym}: {len(rows)} transaction(s) still count shares from before the stock split",
            f"One share on {rows[0].date} is {ratio:f} today, but these rows have the shares as they were that day, "
            "so they don't add up with the rest"
            + (", and a Split transaction multiplies the others again" if split else "")
            + ". Converting them multiplies the shares and divides the price: the total cost doesn't change.",
            [{"label": "Convert them" + (" and remove the Split" if split else ""), "post": f"/api/split-basis/{sym}/convert",
              "primary": True, "confirm": f"Convert {len(rows)} {sym} transaction(s) to today's shares"
              + (" and delete the Split transaction" if split else "") + "? Each change is kept in the change log."},
             {"label": "The shares are right", "post": f"/api/split-basis/{sym}/keep",
              "confirm": f"Mark the shares of these {len(rows)} {sym} transaction(s) as already counted after the split?"},
             {"label": "View them", "href": f"/transactions?view=rows&symbol={sym}&until={rows[-1].date}"}])
    # Repairs for data imported with versions before 2026-12-22: skipped_eac_sales, vests_to_restore, missed_trades,
    # dedupe.lost_confirmations and Store.settle_waiting. Kept through the 2026 tax season; to be looked at again in May 2027.
    sold = skipped_eac_sales(store)
    if sold:
        add("error", "Sales made from your Schwab Equity Awards account are missing",
            f"{sold} had sales that an earlier version of the app couldn't read, so those shares still count as yours and "
            "the gain isn't reported. Import the same file again: only the missing rows are added.",
            [{"label": "Import it again", "href": "/import?broker=schwab", "primary": True}])
    if dup:
        add("error", f"{len(dup)} transaction(s) counted twice or left out", " ".join(x["text"] for x in dup)
            + " Each one adds or removes shares (and cost) or sales, which makes your gains wrong.",
            [{"label": "Fix: remove the duplicates", "post": "/api/fix-duplicates", "primary": True,
              "confirm": f"Fix these {len(dup)} duplicate(s)? Each change is kept in the change log."},
             {"label": "View transactions", "href": rows_link([t for x in dup for t in x["rows"]], dup=1)}])
    lost = store.vests_to_restore(rows_now)
    if lost:
        n = len(lost)
        kinds = {(t.symbol, t.date, dedupe.received(t)): (a, b) for t, a, b in lost}
        add("error", f"{n} vest{'s were' if n > 1 else ' was'} removed by mistake",
            " ".join(f"{sym}: Schwab lists {a} vests of {_q(q)} shares on {d}, but only {b} {'is' if b == 1 else 'are'} "
                     "counted." for (sym, d, q), (a, b) in kinds.items())
            + " They're separate awards of the same size, and the app took one for a copy of the other. Your share count is "
            "too low until you restore it.",
            [{"label": "Restore the vest" + ("s" if n > 1 else ""), "post": "/api/restore-vests/restore", "primary": True,
              "confirm": "Put back " + ", ".join(f"{_q(dedupe.received(t))} {t.symbol} shares ({t.date})" for t, _, _ in lost)
              + "? Your share count, ACB and gains are recalculated. It's kept in the change log."},
             {"label": "View transactions", "href": rows_link([t for t, _, _ in lost])},
             {"label": "It's not missing", "post": "/api/restore-vests/keep-out",
              "confirm": "Leave your transactions as they are, and stop showing this?"}])
    missed = [t for t, _ in store.missed_trades(rows_now)]
    if missed:
        n = len(missed)
        what = lambda t: f"{'vest' if t.kind == Kind.VEST else 'sale' if t.kind == Kind.SELL else 'purchase'}"
        number = lambda t: f", transaction number {dedupe.number_of(t)}" if dedupe.number_of(t) else ""
        add("error", f"{n} imported transaction{'s are' if n > 1 else ' is'} not counted",
            " ".join(f"{t.symbol} {what(t)} of {_q(t.qty)} shares on {t.date} ({dedupe.broker_of(t)}"
                     f"{number(t)})." for t in missed[:10]) + (f" And {n - 10} more." if n > 10 else "")
            + f" An earlier version of the app took {'each' if n > 1 else 'it'} for another one of the same day and shares. "
            "Your share count and gains are wrong until you add "
            + ("them." if n > 1 else "it."),
            [{"label": "Add " + ("them" if n > 1 else "it"), "post": "/api/missed-trades/add", "primary": True,
              "confirm": f"Add {n} transaction(s) from your imported files? Your share count, ACB and gains are "
                         "recalculated. It's kept in the change log."},
             {"label": "View transactions", "href": rows_link(missed)},
             {"label": "It's not missing", "post": "/api/missed-trades/keep-out",
              "confirm": "Leave your transactions as they are, and stop showing this?"}])
    for level, title, detail, actions in schwab_checks(snap.txns):
        add(level, title, detail, actions)
    for level, title, detail, actions, _ in fidelity_vest_checks(data.fidelity_vests):
        add(level, title, detail, actions)
    gaps = [g for g in coverage(snap.txns) if g["espp"]]
    if gaps:
        title, detail, _, actions = espp_gaps(gaps)
        add("error", title, detail, actions)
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
                   else "Import its E*TRADE release confirmation (PDF): it fills in the market value per share. "
                        "Or enter the price per share yourself." if etrade.RELEASE_FMV_NOTE in (t.note or "")
                   else "Enter the price per share."),
                [{"label": "Fix this transaction", "edit": t.source, "primary": True}]
                + ([{"label": "Import release confirmation", "href": "/import?broker=etrade"}]
                   if etrade.RELEASE_FMV_NOTE in (t.note or "") else []))
        if len(free) > 5:
            add("error", f"{sym}: {len(free) - 5} more acquisition(s) with no cost", "Check the ACB ledger.",
                [{"label": "Open ACB ledger", "href": f"/ledger/{sym}"}])
    openings = {}
    for t in snap.txns:
        if t.kind == Kind.OPENING and (t.symbol not in openings or t.date > openings[t.symbol].date):
            openings[t.symbol] = t
    for sym, rows in store.skipped_before_opening().items():
        o = openings.get(sym)
        if not o:
            continue
        add("warn", f"{sym}: {len(rows)} imported transaction(s) dated before your opening balance were skipped",
            f"Your opening balance on {o.date} should already include them, so they weren't added (that would count "
            "them twice). If the opening balance is right, keep it. If you'd rather use the detailed history, "
            "replace the opening balance with these transactions.",
            [{"label": "Keep opening balance", "post": f"/api/opening/{sym}/keep", "primary": True},
             {"label": f"Use the {len(rows)} transactions instead", "post": f"/api/opening/{sym}/replace",
              "confirm": f"Remove the {sym} opening balance and add the {len(rows)} skipped transactions?"},
             {"label": "Edit opening balance", "edit": o.source}])
    for sym, o in openings.items():
        before = [t for t in snap.txns if t.symbol == sym and t.date <= o.date and t.kind != Kind.OPENING
                  and t.kind not in Store.NO_ACB_EFFECT]
        if before:
            add("error", f"{sym}: {len(before)} transaction(s) on or before the opening balance ({o.date}) also count",
                "The opening balance should already include them, so they're probably counted twice. Delete them, "
                "or move the opening balance to a date before them.",
                [{"label": "View them", "href": f"/transactions?view=rows&symbol={sym}&until={o.date}", "primary": True},
                 {"label": "Edit opening balance", "edit": o.source}])
    if snap.fallbacks:
        add("warn", f"{len(snap.fallbacks)} sell-to-cover vest(s) without a matching brokerage sale",
            "Treated as shares withheld for tax. If the shares were really sold, import the brokerage export "
            "covering those dates.", [{"label": "Import files", "href": "/import"},
                                      {"label": "View those vests", "href": "/transactions?view=rows&kind=VEST"}])
    for t in snap.txns:
        if t.kind == Kind.SPLIT and splits.is_known_split(t.symbol, t.date) and any(
                x.symbol == t.symbol and x.date < t.date and (x.account.startswith("Schwab") or splits.already_converted(x))
                for x in snap.txns) and not any(s == t.symbol for s, _, _ in splits.split_mix(snap.txns)):
            add("error", f"{t.symbol}: split on {t.date} is probably counted twice",
                "Your imported rows are already on the post-split basis (earlier quantities x ratio), so this Split "
                "transaction multiplies your shares again. Delete it unless your other rows use pre-split numbers.",
                [{"label": "Fix this transaction", "edit": t.source, "primary": True}])
    vmw = snap.results.get("VMW")
    if vmw and vmw.shares > 0:
        merged = any(t.symbol == "VMW" and t.kind == Kind.SELL and t.date == date(2023, 11, 22) for t in snap.txns)
        if merged:
            add("warn", f"VMware: {vmw.shares.normalize():f} share(s) left after the Broadcom merger",
                "Every VMware share was paid in cash or exchanged on Nov 22, 2023, so the app has more VMware shares "
                "than the merger paid out. Usual causes: a VMware sale before the merger is missing (a year of E*TRADE "
                "Gains & Losses not imported), a vest or purchase counted twice (two files, or an opening balance plus "
                "the history it covers), VMware rows dated after the merger, or shares held at another broker. The "
                "share check on the VMware page shows which.",
                [{"label": "Open the share check", "href": "/vmware#share-check", "primary": True},
                 {"label": "View VMware rows", "href": "/transactions?view=rows&symbol=VMW"}])
        else:
            add("warn", f"VMware: {vmw.shares.normalize():f} share(s) still held after the Broadcom merger",
                "VMware shares were paid in cash or exchanged for Broadcom shares on Nov 22, 2023. Import the E*TRADE "
                "statement covering the merger, or record it on the VMware merger page.",
                [{"label": "Record the merger", "href": "/vmware", "primary": True},
                 {"label": "Import files", "href": "/import"}])
    for sym, found in data.drip.items():
        miss, extra = found["missing"], found["unexpected"]
        if miss:
            days = ", ".join(str(t.date) for t in miss[:5]) + (f" and {len(miss) - 5} more" if len(miss) > 5 else "")
            add("warn", f"{sym}: {len(miss)} dividend(s) paid while DRIP was on, but not reinvested",
                f"{days}. Your DRIP setting says these should have bought shares, but no reinvestment was imported, "
                "so your share count and ACB may be too low. Import the statement that shows the reinvestment, or, "
                f"if you had turned DRIP off by then, record that.",
                [{"label": "Import files", "href": "/import"},
                 {"label": f"DRIP was off from {miss[0].date}", "post": f"/api/drip/{sym}",
                  "body": {"on": False, "from": miss[0].date.isoformat()}, "primary": True},
                 {"label": "DRIP settings", "href": "/settings#drip"}])
        if extra:
            days = ", ".join(str(t.date) for t in extra[:5]) + (f" and {len(extra) - 5} more" if len(extra) > 5 else "")
            add("warn", f"{sym}: {len(extra)} reinvested dividend(s) while DRIP was off",
                f"{days}. Your DRIP setting says it was off, but your broker reinvested these dividends. If you "
                "turned DRIP back on, record the date: the reinvestments are already counted either way.",
                [{"label": f"DRIP was on from {extra[0].date}", "post": f"/api/drip/{sym}",
                  "body": {"on": True, "from": extra[0].date.isoformat()}, "primary": True},
                 {"label": "View them", "href": f"/transactions?view=rows&symbol={sym}&kind=DRIP"},
                 {"label": "DRIP settings", "href": "/settings#drip"}])
    if snap.designation_effect:
        lines = "; ".join(f"{e['year']}: C${e['now']:,.0f} now, C${e['designated']:,.0f} with it"
                          for e in snap.designation_effect)
        add("info", "Sell-to-cover sales: the s.47(3) / s.7(1.31) designation would change your capital gains",
            f"{lines}. With the designation, shares sold within 30 days of vesting use their vest-date value "
            "instead of your average cost. You must also designate them in your tax return: confirm with your "
            "accountant before relying on it.",
            [{"label": "Turn it on", "post": "/api/settings/designate-47-3", "primary": True},
             {"label": "Keep it off", "post": "/api/settings/hide-47-3-hint"},
             {"label": "Settings", "href": "/settings"}])
    withheld = sum((t.amount for t in snap.txns if merger_tax(t)), ZERO)
    if withheld > 0 and not snap.settings.get("hide_merger_refund") and date.today() < MERGER_REFUND_UNTIL:
        add("info", f"VMware merger: you may be able to get US${withheld:,.2f} of US tax back",
            "It was withheld on the merger cash as if it were a dividend. In Canada that cash is part of the sale. US refund "
            "claims have a time limit, usually about three years, so aim to act before April 2027. Ask a cross-border tax professional "
            "whether a refund applies to you (Form 1040-NR) and what your exact deadline is.",
            [{"label": "See the details", "href": "/years/2023#merger-tax", "primary": True},
             {"label": "Don't show again", "post": "/api/settings/hide-merger-refund"}])
    odd = oddities.find(store.txns(), snap.fx, ok=store.odd_ok())
    for o in odd[:5]:
        fix = ({"label": "Fix it", "edit": o.txn.source, "primary": True} if o.txn else
               {"label": "Import a file", "href": "/import", "primary": True})
        add("warn", o.title, o.detail, [fix, {"label": "It's correct" if o.txn else "Nothing that day",
                                              "post": "/api/odd/ok", "body": {"keys": [o.key]}}])
    if len(odd) > 5:
        add("warn", f"{len(odd) - 5} more transaction(s) look odd", "; ".join(o.title for o in odd[5:25])
            + (f"; and {len(odd) - 25} more" if len(odd) > 25 else "") + ". They show here one by one as you go through the "
            "others.", [{"label": "View transactions", "href": "/transactions?view=rows"},
                        {"label": "They're all correct", "post": "/api/odd/ok", "body": {"keys": [o.key for o in odd[5:]]},
                         "confirm": f"Mark these {len(odd) - 5} as correct without opening them?"}])
    if snap.provisional:
        add("warn", f"{len(snap.provisional)} transaction(s) use an estimated exchange rate",
            provisional_detail(snap.provisional), [{"label": "View transactions", "href": "/transactions?view=rows"}])
    pend = data.pending
    if pend:
        add("warn", f"{len(pend)} import(s) waiting for review", ", ".join(p["filename"] for p in pend),
            [{"label": "Review imports", "href": "/import#to-review"}])
    return out


def _q(x: Decimal) -> str:
    return f"{x.normalize():f}"


REMOVES, STAYS = "Counted twice: the fix removes this", "Counted twice: this one stays"


def duplicate_items(txns: list[Txn], out: list[Txn] = ()) -> list[dict]:
    """The real-world events that the journal holds twice: Schwab's copy of a vest from another broker, summary sales that
    still count shares their trade confirmations count too, and ESPP purchases rebuilt from sales next to the full
    purchase. Each: what to say about it, and its rows with a label for each. `out`: see dedupe.copied_vests."""
    items = []

    def add(text, *rows):
        items.append({"text": text, "rows": [t for t, _ in rows], "labels": {t.source: label for t, label in rows}})

    for c, o in dedupe.copied_vests(txns, txns, out=out):
        add(f"{c.symbol} vest of {_q(dedupe.received(c))} shares on {o.date}: in from {dedupe.broker_of(o)} and again "
            f"from Schwab's copy of the plan history ({c.date}).", (c, REMOVES), (o, STAYS))
    for c, y in fidelity.confirmed_twice(txns):
        value = "" if fidelity.same_value(c, y) else (f" They give different market values: US${_q(c.price)} on the confirmation, "
                                                      f"US${_q(y.price)} in the report. The fix keeps the confirmation's.")
        add(f"{c.symbol} vest of {_q(c.qty)} shares on {c.date}: in from its Fidelity confirmation and again from the "
            f"year-end report ({y.date}).{value}", (y, REMOVES), (c, STAYS))
    for s, confs in dedupe.summary_overlaps(txns):
        q = sum((c.qty for c in confs), Decimal(0))
        add(f"{s.symbol} sale on {s.date}: the {dedupe.summary_name(s)}'s {_q(s.qty)} shares and trade confirmation(s) "
            f"for {_q(q)} of them are both counted.",
            (s, REMOVES if dedupe.remainder(s, confs) is None else f"Counted twice: the fix keeps {_q(s.qty - q)} shares here"),
            *((c, STAYS) for c in confs))
    for s, missing, ch in dedupe.lost_confirmations(txns):
        if missing < 0:
            add(f"{s.symbol} sale on {s.date}: {_q(-missing)} sold shares are counted twice, in the {dedupe.summary_name(s)} "
                "row and in the trade confirmations of that day.",
                (s, REMOVES if ch is None else f"Counted twice: the fix keeps {_q(Decimal(ch['qty']))} shares here"))
            continue
        add(f"{s.symbol} sale on {s.date}: {_q(missing)} sold shares are counted nowhere (the "
            f"{dedupe.summary_name(s)} row was cut down for a trade confirmation that isn't in your transactions).",
            (s, f"{_q(missing)} shares left out: the fix puts them back"))
    for r, whole in fidelity.rebuilt_twice(txns):
        add(f"{r.symbol} ESPP purchase of {r.date}: {_q(r.qty)} shares rebuilt from your sales are counted on top of "
            "the full purchase from the year-end report or purchase confirmation.", (r, REMOVES), (whole, STAYS))
    return items


def duplicates(txns: list[Txn], out: list[Txn] = ()) -> list[str]:
    """One line per event of duplicate_items."""
    return [x["text"] for x in duplicate_items(txns, out)]


def duplicate_labels(store: Store) -> dict[str, str]:
    """{source: label} of the rows that the dashboard says are counted twice, for the Transactions pages."""
    txns = store.txns()
    labels = {}
    for a, b in dedupe.acbca_copies(txns):
        labels[a.source] = "Probably counted twice: the dashboard can remove this"
        labels.update({x.source: STAYS for x in b})
    for x in duplicate_items(txns, store.schwab_vests_out(txns)):
        labels.update(x["labels"])
    return labels


def rows_link(rows: list[Txn], **extra) -> str:
    """The Transactions page with the filters these rows have in common: security, year and month."""
    same = {"symbol": {t.symbol for t in rows}, "year": {t.date.year for t in rows},
            "month": {t.date.month for t in rows}}
    if len(same["year"]) > 1:
        del same["month"]
    return "/transactions?" + urlencode({k: v.pop() for k, v in same.items() if len(v) == 1} | extra)


def skipped_eac_sales(store: Store) -> str:
    """Names of the Equity Awards files imported before the app read the sales made from that account."""
    if any(t.kind == Kind.SELL and t.source.startswith(deposits.EAC_PREFIX) for t in store.txns()):
        return ""
    imports = [r for r in store.imports() if r.get("format") == "schwab-eac" and r.get("status") == "accepted"]
    names = [r["filename"] for r in imports if any(
        re.search(r"skipped unrecognized action '(forced quick sell|quick sale|sale|sell)'", w, re.I)
        for w in r.get("warnings", []))]
    return ", ".join(dict.fromkeys(names))


def convert_split_rows(store: Store, symbol: str, keep: bool = False) -> int:
    """Dashboard: put the rows of `symbol` still counted in shares from before a split on today's basis and remove the
    Split rows (or, with keep, mark their shares as right)."""
    n = 0
    for sym, rows, split in splits.split_mix(store.txns()):
        if sym != symbol:
            continue
        if keep:
            store.update_many([(t.source, {"note": (t.note + " | " if t.note else "") + splits.KEPT},
                                "shares confirmed as after the split, from the dashboard") for t in rows])
            return len(rows)
        store.update_many([(t.source, {"qty": str(t.qty), "price": str(t.price), "note": t.note},
                            "converted to today's shares (stock split)") for t in map(splits.restate, rows)])
        for t in split:
            store.delete(t.source, "the other rows are already counted in shares after this split")
        n += len(rows)
    return n


def acbca_copies(store: Store, keep: bool = False) -> int:
    """Dashboard: remove the AdjustedCostBase.ca rows that repeat broker rows (or mark them as different)."""
    pairs = dedupe.acbca_copies(store.txns())
    if keep:
        store.update_many([(a.source, {"note": (a.note + " | " if a.note else "") + dedupe.NOT_A_COPY},
                            "kept: not a copy of a broker row") for a, _ in pairs])
    else:
        for a, b in pairs:
            store.delete(a.source, f"copy of {len(b)} transaction(s) from {dedupe.broker_of(b[0])} on {b[0].date}")
    return len(pairs)


def schwab_checks(txns: list[Txn]) -> list[tuple]:
    """Schwab needs two files (Equity Awards: the cost of vested and ESPP shares; Individual: your sales and
    dividends), and each vest's shares should arrive in the Individual account."""
    out = []
    eac = any(t.source.startswith(deposits.EAC_PREFIX) for t in txns)
    brk = any(t.source.startswith(deposits.BROKERAGE_PREFIX) for t in txns)
    imp = [{"label": "Import Schwab files", "href": "/import?broker=schwab", "primary": True}]
    if brk and not eac and any(deposits.is_deposit(t) for t in txns):
        out.append(("warn", "Schwab Equity Awards file missing",
                    "Your Schwab Individual account received shares from Equity Awards, but the Equity Awards file isn't "
                    "imported. It holds what those shares cost (market value at vest, ESPP purchase price): without it "
                    "they aren't counted, and their cost is unknown when you sell them.", imp))
    if eac and not brk:
        out.append(("warn", "Schwab Individual account file missing",
                    "Your Schwab Equity Awards file is imported, but not the Individual (brokerage) account file. Vested "
                    "and ESPP shares go to that account and are sold from there: without it your Schwab sales and "
                    "dividends are missing.", imp))
    bad = deposits.unmatched_vests(txns)
    if bad:
        lines = [f"{sym} vest of {d:%b} {d.day}, {d.year}: {_q(got)} shares received, "
                 + (f"{_q(dep)} deposited." if dep else "nothing deposited.") for sym, d, got, dep in bad[:5]]
        more = f" And {len(bad) - 5} more." if len(bad) > 5 else ""
        out.append(("warn", f"{len(bad)} Schwab vest(s) don't match what arrived in your Individual account",
                    " ".join(lines) + more + " Each vest's shares should be deposited to your Individual account within "
                    "a few days. A vest with nothing deposited may be Schwab's copy of a vest that happened at another "
                    "broker, or the Individual file may not cover that date; different shares may mean sold-to-cover "
                    "shares are missing.",
                    [{"label": "View Schwab vests", "href": "/transactions?view=rows&kind=VEST"}]))
    return out


def fidelity_vest_checks(found: dict[str, list]) -> list[tuple]:
    """Fidelity's vests come from Fidelity's files, not from Schwab's copy of them: what's left to settle (see
    Store.fidelity_vests), as (level, title, detail, actions, Schwab's vests)."""
    out = []
    shares = lambda t: f"{_q(dedupe.received(t))} {t.symbol} share{'s' if dedupe.received(t) != 1 else ''}"
    def lines(vests, text):
        return " ".join(map(text, vests[:6])) + (f" And {len(vests) - 6} more." if len(vests) > 6 else "")
    def button(what, answer, label, confirm, primary=False):
        return {"label": label, "post": f"/api/fidelity-vests/{what}/{answer}", "confirm": confirm, "primary": primary}
    if ts := found["missing"]:
        n, one = len(ts), len(ts) == 1
        out.append(("error", f"{n} Fidelity vest{' is' if one else 's are'} missing",
                    lines(ts, lambda t: f"{_day(t.date)}: {shares(t)}.") + f" Schwab's file lists {'it' if one else 'them'}, but your "
                    f"Fidelity files don't, so {'it isn' if one else 'they aren'}'t counted yet: your share count, ACB and gains are "
                    f"wrong until you add {'it' if one else 'them'}. Each one is in its Fidelity trade confirmation (from 2025, also in "
                    "the year-end report). Schwab's dates can be a day or two off.",
                    [{"label": "Add " + ("its confirmation" if one else "the confirmations"), "href": "/import?broker=fidelity", "primary": True},
                     button("missing", "schwab", "Can't get " + ("it" if one else "them") + ": use Schwab's",
                            "Count " + ", ".join(f"{shares(t)} ({t.date})" for t in ts) + " from Schwab's copy? Your share count, ACB and "
                            "gains are recalculated. It's kept in the change log."),
                     button("missing", "fidelity", "Nothing is missing", "Leave your transactions as they are, and stop showing this?")], ts))
    if pairs := found["differ"]:
        n = len(pairs)
        out.append(("error", f"Fidelity and Schwab don't agree on {n} vest{'s' if n > 1 else ''}",
                    lines(pairs, lambda p: f"Schwab: {shares(p[0])} on {_day(p[0].date)}. Fidelity: "
                          + ", ".join(f"{shares(x)} on {_day(x.date)}" for x in p[1]) + ".")
                    + " Only Fidelity's are counted. If it's the same vest, that's right. If it's another grant, its shares are "
                    "missing: compare with your Fidelity confirmations.",
                    [button("differ", "fidelity", "Same vest: keep Fidelity's", "Keep only Fidelity's, and stop showing this?", True),
                     button("differ", "schwab", "Another grant: add Schwab's", "Count " + ", ".join(
                         f"{shares(t)} ({t.date})" for t, _ in pairs) + " from Schwab's copy as well?"),
                     {"label": "View transactions", "href": rows_link([x for _, xs in pairs for x in xs], view="rows", kind="VEST")}],
                    [t for t, _ in pairs]))
    if ts := found["counted"]:
        n, one = len(ts), len(ts) == 1
        out.append(("warn", f"{n} Fidelity vest{' comes' if one else 's come'} from Schwab's copy", lines(ts, lambda t: f"{_day(t.date)}: {shares(t)}.")
                    + " Schwab copied your Fidelity history when the plan moved, and its dates can be a day or two off. "
                    "Leave them out, and the Dashboard asks for the Fidelity confirmations you don't have yet.",
                    [button("counted", "fidelity", "Leave " + ("it" if one else "them") + " out: use Fidelity's files",
                            "These shares aren't counted until you add their Fidelity confirmation: "
                            + ", ".join(f"{shares(t)} ({t.date})" for t in ts) + ". Go on?", True),
                     button("counted", "schwab", "Keep Schwab's", "Keep Schwab's copy, and stop showing this?"),
                     {"label": "View transactions", "href": rows_link(ts, view="rows", kind="VEST")}], ts))
    if pairs := found["empty"]:
        ts, one = [t for t, _ in pairs], len(pairs) == 1
        def text(t):
            m = re.search(r"([\d.]+) vested", t.note or "")
            return (f"{_day(t.date)}: {_q(Decimal(m.group(1)))} {t.symbol} vested, all withheld for tax, 0 received." if m else
                    f"{_day(t.date)}: {t.symbol}, 0 shares received.")
        out.append(("info", (f"Schwab lists {'a grant' if one else f'{len(ts)} grants'} that your Fidelity files don't have"
                             if not any(f for _, f in pairs) else f"Schwab lists {'a grant' if one else f'{len(ts)} grants'} with 0 shares received"),
                    lines(ts, text) + f" You received nothing from {'it' if one else 'them'}, so your shares, ACB and gains are the "
                    "same with or without " + ("it" if one else "them") + ".",
                    [button("empty", "fidelity", "Remove " + ("it" if one else "them"),
                            f"Remove {'this row' if one else f'these {len(ts)} rows'} from your transactions? No share, cost or gain "
                            "changes. It's kept in the change log.", True),
                     button("empty", "schwab", "Keep " + ("it" if one else "them"), "Keep " + ("it" if one else "them") + ", and stop showing this?"),
                     {"label": "View transactions", "href": rows_link(ts, view="rows", kind="VEST")}], ts))
    return out


def fix_duplicates(store: Store) -> int:
    """Remove what duplicates() lists: Schwab's copies go, summary sales keep only the shares no confirmation has."""
    txns = store.txns()
    n = store.merge_confirmed()
    txns = store.txns()
    pairs = dedupe.copied_vests(txns, txns, out=store.schwab_vests_out(txns))
    for c, o in pairs:
        store.delete(c.source, f"{store.COPY_REASON} {dedupe.broker_of(o)} ({o.source})")
        n += 1
    store.note_copies([(o, c.date) for c, o in pairs])
    changes = []
    for s, confs in dedupe.summary_overlaps(txns):
        ch = dedupe.remainder(s, confs)
        if ch is None:
            store.delete(s.source, "Summary sale fully covered by trade confirmations of the same day")
        else:
            changes.append((s.source, ch, "Part of this summary sale is in trade confirmations of the same day"))
        n += 1
    for s, _, ch in dedupe.lost_confirmations(txns):
        if ch is None:
            store.delete(s.source, "Summary sale fully covered by trade confirmations of the same day")
        else:
            changes.append((s.source, ch, "Match the shares left in this summary sale to the trade confirmations of that day"))
        n += 1
    store.update_many(changes)
    for r, whole in fidelity.rebuilt_twice(store.txns()):
        store.delete(r.source, f"Rebuilt from sales, but the full purchase is already there ({whole.source})")
        n += 1
    if n:
        store.log("fix.duplicates", count=n)
    return n


def _broker(t: Txn) -> str:
    a, s = (t.account or "").lower(), t.source.lower()
    return ("fidelity" if "fidelity" in a or s.startswith("fidelity") else "schwab" if "schwab" in a or s.startswith("schwab")
            else "etrade" if "e*trade" in a or s.startswith("etrade") else "")


def _fix(t: Txn, what: str) -> tuple[str, str]:
    """(the one file that fixes this ESPP purchase or vest, where to import it)."""
    b, y = _broker(t), t.date.year
    if b == "fidelity":
        if t.kind == Kind.VEST and y < 2025:
            return ("Import this vest's Fidelity trade confirmation, or Schwab's Equity Awards file (it has a copy of your "
                    "Fidelity vests)", "/import?broker=fidelity")
        conf = "ESPP purchase confirmation" if t.kind == Kind.ESPP else "RSU trade confirmation"
        if y >= date.today().year:
            return f"Import its Fidelity {conf}", "/import?broker=fidelity"           # no year-end report yet
        return f"Import the Fidelity year-end investment report for {y}, or its {conf}", "/import?broker=fidelity"
    if b == "schwab":
        return "Import the Schwab Equity Award Center file", "/import?broker=schwab"
    if b == "etrade":
        if t.kind == Kind.VEST:
            return "Import the E*TRADE release confirmation (PDF) for this vest", "/import?broker=etrade"
        return "Import the E*TRADE Benefit History (Excel)", "/import?broker=etrade"
    return f"Enter the {what} in Price (Edit the transaction)", ""


def coverage(txns: list[Txn]) -> list[dict]:
    """Every ESPP purchase and RSU vest without its market value (your cost), with the one file that fixes it:
    [{"year", "date", "text", "fix", "href", "source", "espp"}], oldest first."""
    out = []
    for t in sorted(txns, key=lambda t: t.date):
        text = ""
        if t.kind == Kind.ESPP:
            if (v := fidelity.borrowed_fmv(t)):
                text = (f"ESPP purchase of {t.date}: an earlier version of the app used the price of the RSU vest of {v}, which can "
                        "differ from the market value on the purchase date.")
            elif t.fmv is None and not t.price:
                text = f"ESPP purchase of {t.date}: no market value, so these shares count as costing $0."
            elif t.fmv is None and fidelity.ESPP_FMV_NOTE in (t.note or ""):
                text = f"ESPP purchase of {t.date}: no market value, only the price paid (rebuilt from your sales)."
            elif t.fmv is None:
                text = (f"ESPP purchase of {t.date}: valued at the price paid (${t.paid:.2f}/share), not the market value "
                        "on the purchase date. The discount is taxed as salary, so your cost is the market value.")
        elif t.kind == Kind.VEST and (not t.price or etrade.RELEASE_FMV_NOTE in (t.note or "")):
            text = f"RSU vest of {t.date} ({_q(t.qty)} shares): no market value, so these shares count as costing $0."
        if text:
            fix, href = _fix(t, "market value per share on that day")
            out.append({"year": t.date.year, "date": t.date, "text": text, "fix": fix, "href": href,
                        "source": t.source, "espp": t.kind == Kind.ESPP, "symbol": t.symbol,
                        "borrowed": bool(fidelity.borrowed_fmv(t))})
    return out


def borrowed_espp(txns: list[Txn]) -> list[tuple[Txn, date]]:
    """ESPP purchases still using the market value of a nearby RSU vest (Fidelity summary), with the vest date."""
    return [(t, v) for t in txns if t.kind == Kind.ESPP and (v := fidelity.borrowed_fmv(t))]


def espp_gaps(gaps: list[dict]) -> tuple[str, str, str, list[dict]]:
    """(title, detail, link, actions) asking for the files that hold the market value of these ESPP purchases."""
    n, borrowed = len(gaps), [g for g in gaps if g["borrowed"]]
    detail = (" ".join(f"{g['text']} {g['fix']}." for g in gaps[:5]) + (f" And {n - 5} more." if n > 5 else "")
              + " The file fills in the market value by itself. Until then your ACB and gains aren't final"
              + ("." if borrowed else ": using the price paid as the cost reports the discount twice, once as salary, again as "
                 "a capital gain."))
    href = next((g["href"] for g in gaps if g["href"]), "")
    actions = [{"label": "Upload the file", "href": href, "primary": True}] if href else []
    if n > 1:
        actions.append({"label": "See the list", "href": "/start#missing"})
    elif not href:
        actions.append({"label": "Fix this transaction", "edit": gaps[0]["source"], "primary": True})
    if len(borrowed) == n:
        actions.append({"label": "I checked: it's right" if n == 1 else "I checked: they're right", "post": "/api/espp-values/confirm",
                        "confirm": "Only if you compared the market value with your ESPP purchase confirmation. Mark "
                                   f"{'it' if n == 1 else f'these {n}'} as checked?"})
    return f"{n} ESPP purchase(s) without their market value", detail, "", actions


def event_matches(e, q: str) -> bool:
    """Transactions search: the symbol, title, summary, accounts and notes, or an amount (shares, price, amount, fees,
    total, ACB change, gain) typed with or without "$" and thousands separators."""
    ql = q.strip().lower()
    text = " ".join([e.symbol, e.title, e.summary, *e.accounts, *e.notes, *(t.note for t in e.children),
                     *(t.account for t in e.children)]).lower()
    if ql in text:
        return True
    num = ql.replace("$", "").replace(",", "").replace("us", "").replace("c", "").strip()
    try:
        want = Decimal(num)
    except ArithmeticError:
        return False
    values = [e.shares_delta, e.acb_delta, e.gain or Decimal(0)]
    for t in e.children:
        values += [t.qty, t.price, t.amount, t.fees, t.qty * t.price]
    places = -want.as_tuple().exponent if want.as_tuple().exponent < 0 else 0
    return any(v and abs(v).quantize(Decimal(1).scaleb(-places)) == abs(want) for v in values)


def vmware_check(snap: Snapshot) -> dict | None:
    """Do the VMware shares add up at the merger? Shares held just before it, shares the merger paid out (cash or
    Broadcom), the difference, where the shares came from per account, and the usual causes of a gap."""
    vmw = [t for t in snap.txns if t.symbol == "VMW"]
    if not vmw:
        return None
    close = etrade.MERGER_CLOSE
    res = snap.results.get("VMW")
    merger = [t for t in vmw if t.kind == Kind.SELL and t.date == close]
    ids = {id(t) for t in merger}
    held = Decimal(0)
    for x in (res.ledger if res else []):
        if id(x.txn) in ids:
            break
        held = x.shares_after
    covered = sum((t.qty for t in merger), Decimal(0))
    adds = (Kind.OPENING, Kind.BUY, Kind.VEST, Kind.ESPP, Kind.DRIP)
    accounts: dict[str, dict] = {}
    for t in vmw:
        if t.date > close or id(t) in ids or t.kind not in adds + (Kind.SELL,):
            continue
        a = accounts.setdefault(t.account or "Entered by hand", {"added": Decimal(0), "sold": Decimal(0), "rows": 0})
        a["added" if t.kind in adds else "sold"] += t.qty
        a["rows"] += 1
    causes = []
    acq = sorted((t for t in vmw if t.kind in adds[1:] and t.date <= close), key=lambda t: t.date)
    dups = [(a, b) for i, a in enumerate(acq) for b in acq[i + 1:]
            if a.qty == b.qty and abs((b.date - a.date).days) <= 3 and a.source != b.source]
    what = {Kind.VEST: "vest", Kind.ESPP: "ESPP purchase", Kind.BUY: "purchase", Kind.DRIP: "reinvested dividend"}
    for a, b in dups[:5]:
        causes.append({"kind": "duplicate", "text": f"Maybe counted twice: {what[a.kind]} of {a.qty.normalize():f} shares on "
                       f"{a.date} ({a.account or 'entered by hand'}) and {what[b.kind]} of {b.qty.normalize():f} on {b.date} "
                       f"({b.account or 'entered by hand'}).", "edit": b.source})
    for o in (t for t in vmw if t.kind == Kind.OPENING):
        earlier = [t for t in acq if t.date < o.date]
        if earlier:
            n = sum((t.qty for t in earlier), Decimal(0))
            causes.append({"kind": "opening", "text": f"Opening balance of {o.qty.normalize():f} shares on {o.date}, plus "
                           f"{n.normalize():f} shares from {len(earlier)} vest(s) or purchase(s) dated before it: the "
                           "opening balance already includes those, so they count twice.", "edit": o.source})
    late = [t for t in vmw if t.date > close]
    if late:
        causes.append({"kind": "after", "text": f"{len(late)} VMware row(s) dated after the merger (from {late[0].date}): "
                       "after Nov 22, 2023 these shares are Broadcom (AVGO). Change their symbol or delete them.",
                       "edit": late[0].source})
    gap = held - covered if merger else held
    if merger and gap > 0:
        causes.append({"kind": "sale", "text": "A VMware sale before the merger may be missing: import the E*TRADE Gains "
                       "& Losses file of each year you sold VMware shares (the steps above list the years already in)."})
        causes.append({"kind": "elsewhere", "text": "VMware shares held at another broker (moved out of E*TRADE) aren't in "
                       "the E*TRADE merger statement: their merger must be added by hand on the Transactions page "
                       "(a VMware sale on Nov 22, 2023 and the Broadcom shares received)."})
    elif merger and gap < 0:
        causes.append({"kind": "missing", "text": f"The merger paid out {(-gap).normalize():f} more shares than the app "
                       "had: a vest, ESPP purchase or transfer in is missing (Benefit History, or an opening balance)."})
    return {"held": held, "covered": covered, "merged": bool(merger), "gap": gap,
            "left": res.shares if res else Decimal(0), "accounts": accounts, "causes": causes}


def checklist(store: Store, snap: Snapshot, year: int, data: PageData | None = None) -> list[dict]:
    """Items to resolve before the year is filed. level: error | warn | info | ok, or reviewed (a warning ticked off)."""
    data = data or PageData(store, snap)
    items = []
    reviewed = store.years().get(str(year), {}).get("reviewed", {})

    def add(level, title, detail="", link="", actions=(), key="", about=()):
        """key and about (what the message is about: the sales, vests...) let a warning be marked as reviewed. It comes
        back when what it's about changes, not when its wording does."""
        item = {"level": level, "title": title, "detail": detail, "link": link, "actions": list(actions)}
        if level == "warn" and key:
            item["key"] = f"{key}-" + hashlib.sha256("|".join(sorted(map(str, about))).encode()).hexdigest()[:12]
            if item["key"] in reviewed:
                item.update(level="reviewed", reviewed=_day(date.fromisoformat(reviewed[item["key"]])))
        items.append(item)

    def sales(found):
        return [f"{s} {d.trade_date} {d.qty.normalize():f} {d.proceeds:.2f} {d.gain:.2f}" for s, d in found]

    def rows(found):
        return [f"{t.kind.value} {t.symbol} {t.date} {t.qty.normalize():f} {t.price.normalize():f} {t.amount.normalize():f}" for t in found]

    for p in rate_problems(snap, year):
        add("error", p["title"], p["detail"], actions=p["actions"])
    prov = [(t, d) for t, d in snap.provisional if t.date.year == year]
    if prov:
        add("warn", f"{len(prov)} transaction(s) use an estimated exchange rate", provisional_detail(prov),
            "/transactions?year=%d&view=rows" % year, key="rates", about=rows(t for t, _ in prov))
    pend = data.pending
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
            "A purchase, vest, ESPP or DRIP before the window closes would deny the loss.", f"/years/{year}#sales",
            key="window", about=sales(open_w))
    fb = [t for t in snap.fallbacks if t.date.year == year]
    if fb:
        add("warn", f"{len(fb)} sell-to-cover vest(s) without a matching brokerage sale",
            "Treated as shares withheld. Import the brokerage export covering these dates if they were sold.",
            "/transactions?year=%d&kind=VEST" % year, key="withheld", about=rows(fb))
    blocked = [(s, d) for s, d in disp if d.blocked_47_3]
    if blocked:
        add("warn", f"{len(blocked)} sell-to-cover sale(s) can't use the s.47(3) designation",
            "Other shares of the same security were bought, sold or received between the vest and the sale, so "
            "these use your average cost: " + "; ".join(f"{s} sold {d.trade_date}: {d.blocked_47_3.split(': ', 1)[1]}"
                                                         for s, d in blocked[:5])
            + ". If a date is wrong in your records, fix the transaction.", f"/years/{year}#sales",
            key="blocked", about=sales(blocked))
    designated = [(s, d) for s, d in disp if d.designated_47_3]
    if designated:
        same_day = [d for _, d in designated if any("check the trade times" in w for w in d.warnings)]
        add("warn" if same_day else "info",
            f"{len(designated)} sale(s) use the s.47(3) / s.7(1.31) designation",
            "The shares must be identified in the return for this year: give your accountant the method note "
            "from the export, which cites both sections and lists each sale."
            + (f" {len(same_day)} of them had another trade the same day as the vest or sale: check its time "
               "against your broker's confirmation." if same_day else ""), f"/years/{year}#sales",
            key="designated", about=sales(designated))
    sold = {s for s, _ in disp}
    gaps = [g for g in coverage(snap.txns) if g["espp"] and (g["year"] == year or g["year"] < year and g["symbol"] in sold)]
    if gaps:
        add("error", *espp_gaps(gaps))
    for level, title, detail, actions, about in fidelity_vest_checks(data.fidelity_vests):
        if level == "error" and any(t.date.year == year or t.date.year < year and t.symbol in sold for t in about):
            add("error", title, detail, actions=actions)
    denied = [(s, d) for s, d in disp if d.denied_loss]
    if denied:
        add("info", f"{len(denied)} superficial loss(es) denied this year",
            f"Total {sum((d.denied_loss for _, d in denied), ZERO):,.2f} CAD added to the ACB of the shares kept.")
    for sym, found in data.drip.items():
        miss = [t for t in found["missing"] if t.date.year == year]
        extra = [t for t in found["unexpected"] if t.date.year == year]
        if miss:
            add("warn", f"{sym}: {len(miss)} dividend(s) paid while DRIP was on, but not reinvested",
                "Import the statement showing the reinvestment, or record when DRIP was turned off.", "/settings#drip",
                key="drip-missing", about=rows(miss))
        if extra:
            add("warn", f"{sym}: {len(extra)} reinvested dividend(s) while DRIP was off",
                "Record when DRIP was turned back on.", "/settings#drip", key="drip-extra", about=rows(extra))
    linked = data.linked
    year_txns = [t for t in snap.txns if t.date.year == year and t.kind not in (Kind.TRANSFER,)]
    undocumented = [t for t in year_txns if t.source not in linked]
    if undocumented:
        add("info", f"{len(undocumented)} of {len(year_txns)} transaction(s) have no supporting document",
            "Attach broker confirmations or statements so each figure can be traced in an audit.",
            f"/transactions?year={year}&undocumented=1")
    elif year_txns:
        add("ok", "Every transaction this year is backed by a stored document")
    cost = foreign_cost(snap, year)
    if cost and cost["total"] > T1135_LIMIT:
        add("info", "Form T1135 is probably required",
            f"Your foreign shares cost C${cost['total']:,.0f} on {cost['date']} ("
            + ", ".join(f"{s} C${v:,.0f}" for s, v in cost["by"].items())
            + "). Form T1135 (Foreign Income Verification Statement) is due with your return for a year when all your "
            "foreign property cost more than C$100,000 in total at any time, and there's a penalty for filing it late. The "
            "app sees only the shares in it: add your other foreign property, such as cash in a US account. Shares in an "
            "RRSP, TFSA or other registered account don't count, nor do shares of Canadian companies.",
            actions=[{"label": "About form T1135 (CRA)", "href": T1135_URL, "external": True}])
    divs = [t for t in snap.txns if t.date.year == year and t.kind == Kind.DIVIDEND]
    if divs:
        add("info", "Dividends: compare with your slips",
            f"Check the income report against your {provinces.forms(snap.settings['province'])['slips']} slips; dividends are income, not capital gains.",
            f"/years/{year}#income")
    merger = [t for t in snap.txns if merger_tax(t) and t.date.year == year]
    if sum((t.amount for t in merger), ZERO) > 0:
        add("warn", "VMware merger: don't report the cash as a dividend",
            "US tax was withheld on it as if it were a dividend, and your US slip (1042-S) may show it as one. In Canada it's "
            "sale proceeds, already in your capital gain: reporting it as a dividend too would tax it twice.",
            f"/years/{year}#merger-tax", key="merger-tax", about=rows(merger))
    if not any(i["level"] in ("error", "warn") for i in items):
        add("ok", "No blocking issues found")
    return items


FILED_LABELS = {"gain": "Capital gain/(loss)", "proceeds": "Proceeds", "acb": "ACB", "outlays": "Selling fees",
                "income": "Dividends", "withheld": "Foreign tax withheld"}


def year_numbers(snap: Snapshot, fx, year: int) -> dict[str, str]:
    """The numbers of the year that go in the tax return, to compare with those that were filed."""
    g = next((g for g in gains_by_year(snap) if g["year"] == year), {})
    out = {k: g.get(k, ZERO) for k in ("gain", "proceeds", "acb", "outlays")}
    lines = income(snap, fx, year)
    out["income"] = sum((x.gross_cad for x in lines), ZERO)
    out["withheld"] = sum((x.withheld_cad for x in lines), ZERO) + (summarize_merger_tax(snap.txns, fx, year) or {}).get("cad", ZERO)
    return {k: f"{v:.2f}" for k, v in out.items()}


def set_year(store: Store, fx, year: int, status: str | None = None, notes: str | None = None,
             filed_on: str | None = None, keep: bool = False) -> None:
    """Save a year's status and notes. Marking it Filed or Amended remembers its numbers, so the app can tell when they
    change later; saving other notes doesn't replace them. keep: take today's numbers as the filed ones."""
    cur = store.years().get(str(year), {})
    before = cur.get("status", "Not started")
    now = status or before
    extra = {}
    if now not in DONE_STATUSES:
        if keep or filed_on:
            raise ValueError("Mark the year as filed first")
        if "filed" in cur:
            extra["filed"] = None
    elif now != before or filed_on or keep:
        on = date.fromisoformat(filed_on) if filed_on else date.today()
        if on > date.today() + timedelta(days=1):
            raise ValueError("The filing date can't be in the future")
        if on.year < year:
            raise ValueError(f"The filing date can't be before {year}")
        old = cur.get("filed", {}).get("date")
        extra["filed"] = {"date": old if keep and old else on.isoformat(), **year_numbers(snapshot(store, fx), fx, year)}
    store.set_year(year, status, notes, **extra)


def filed_state(store: Store, snap: Snapshot, fx, year: int) -> dict | None:
    """For a filed year: {"status", "date", "watched", "changes": [{"label", "filed", "now"}]}; None if it isn't filed.
    A difference under a dollar isn't reported."""
    y = store.years().get(str(year), {})
    if y.get("status") not in DONE_STATUSES:
        return None
    filed = y.get("filed")
    out = {"status": y["status"], "date": _day(date.fromisoformat(filed["date"])) if filed else "",
           "watched": bool(filed), "changes": []}
    if filed:
        try:
            now = year_numbers(snap, fx, year)
        except FxError:             # a missing rate has its own message
            return out
        out["changes"] = [{"label": label, "filed": Decimal(filed[k]), "now": Decimal(now[k])}
                          for k, label in FILED_LABELS.items() if k in filed and abs(Decimal(filed[k]) - Decimal(now[k])) >= 1]
    return out


def review(store: Store, fx, year: int, key: str, undo: bool = False) -> None:
    """Tick off one warning of the year's checklist, or bring it back."""
    marks = dict(store.years().get(str(year), {}).get("reviewed", {}))
    if undo:
        marks.pop(key, None)
    else:
        if not any(i.get("key") == key and i["level"] == "warn" for i in checklist(store, snapshot(store, fx), year)):
            raise ValueError("This message has changed: reload the page")
        marks[key] = date.today().isoformat()
    store.set_year(year, reviewed=marks or None)


def nothing_to_report(snap: Snapshot, year: int, items: list[dict]) -> str:
    """What to say of a year without sales or dividends, or "" if it has some."""
    if dispositions(snap, year) or any(t.date.year == year and t.kind in (
            Kind.SELL, Kind.DIVIDEND, Kind.WITHHOLDING, Kind.RCGD, Kind.ROC, Kind.DRIP) for t in snap.txns):
        return ""
    if any("T1135" in i["title"] for i in items):
        return "No sales or dividends, but form T1135 is probably required"
    return "Nothing to report so far" if year >= date.today().year else "Nothing to report"


def t1135(store: Store, snap: Snapshot, year: int) -> dict | None:
    """Form T1135 for the year, when the foreign shares in the app cost more than the limit: the cost, and what the
    person said of it ("filed", "not needed" or "")."""
    cost = foreign_cost(snap, year)
    if not cost or cost["total"] <= T1135_LIMIT:
        return None
    said = store.years().get(str(year), {}).get("t1135", {})
    return {**cost, "limit": T1135_LIMIT, "url": T1135_URL, "day": _day(cost["date"]), "said": said.get("said", ""),
            "on": _day(date.fromisoformat(said["on"])) if said else ""}


def set_t1135(store: Store, year: int, said: str) -> None:
    if said not in ("filed", "not needed", ""):
        raise ValueError("Unknown answer")
    store.set_year(year, t1135={"said": said, "on": date.today().isoformat()} if said else None)


def mark_odd_rows(store: Store, fx, rec: dict) -> int:
    """Before an import: add what looks odd to its new rows ("odd": texts). Returns how many rows have something."""
    rows = {}
    for r in rec["rows"]:
        if r["status"] in ("new", "possible_duplicate"):
            try:
                t = journal.row_to_txn(r["row"])
            except (ValueError, ArithmeticError):
                continue                        # refused with its own message when it's added
            rows[t.source] = (t, r)
    if rec["status"] != "staged" or not rows:
        return 0
    new = [t for t, _ in rows.values()]
    for o in oddities.find(store.txns(), fx, new=new, ok=store.odd_ok()):
        rows[o.txn.source][1].setdefault("odd", []).append(o.detail)
    return sum(1 for _, r in rows.values() if r.get("odd"))


def year_level(items: list[dict]) -> str:
    for lvl in ("error", "warn"):
        if any(i["level"] == lvl for i in items):
            return lvl
    return "ok"


def latest_rate(fx, currency: str = "USD") -> dict:
    """Most recent Bank of Canada rate available today (falls back to the last business day)."""
    today = date.today()
    try:
        r = fx.rate(currency, today)
        d = fx.rate_date(currency, today) or today
        return {"rate": f"{r:.4f}", "date": d.isoformat()}
    except FxError as e:
        return {"rate": "", "date": "", "error": str(e)}


def rate_status(fx) -> list[dict]:
    """Settings: the newest saved Bank of Canada rate per currency, and when rates were last downloaded."""
    return fx.status() if hasattr(fx, "status") else []


def refresh_rates(fx) -> str:
    """Look for newly published rates now. Returns what happened, in a sentence; raises FxError when offline."""
    curs = fx.currencies() if hasattr(fx, "currencies") else []
    if not curs:
        return "No rates saved yet: they're downloaded when you add transactions in another currency."
    added = sum(fx.refresh(cur, force=True) for cur in curs)
    newest = max(s["date"] for s in fx.status())
    day = f"{newest:%b} {newest.day}, {newest.year}"
    return (f"{added} new rate{'s' if added != 1 else ''} saved. Newest: {day}." if added
            else f"Rates are up to date. Newest: {day}.")


WINDOW = timedelta(days=30)             # superficial loss: acquired from 30 days before to 30 days after the sale


def plan_dates(txns: list[Txn], symbol: str, today: date) -> list[date]:
    """The expected vest and ESPP dates, from a month ago to a year from now: the plan's usual days, or for another
    company the usual gap between the last ones. Empty once nothing has vested for over a year (they left the plan)."""
    past = sorted({t.date for t in txns if t.symbol == symbol and t.kind in (Kind.VEST, Kind.ESPP)})
    if not past or (today - past[-1]).days > 370:
        return []
    out = []
    if symbol in PLAN_DATES:
        days, espp = PLAN_DATES[symbol]
        if not any(t.symbol == symbol and t.kind == Kind.VEST for t in txns):
            days = [d for d in days if d[0] in espp]
        for y in (today.year - 1, today.year, today.year + 1):
            for m, day in days:
                d = date(y, m, day)
                out.append(d - timedelta(days=max(0, d.weekday() - 4)))     # a weekend: the Friday before
    else:
        gaps = sorted((b - a).days for a, b in zip(past, past[1:]) if (b - a).days >= 20)[-6:]
        if gaps:
            d, gap = past[-1], timedelta(days=gaps[len(gaps) // 2])
            while (d := d + gap) <= today + timedelta(days=370):
                out.append(d)
    return [d for d in out if today - WINDOW <= d <= today + timedelta(days=370)]


def full_loss_dates(acquired: list[date], expected: list[date], today: date) -> tuple[date, date | None, date | None]:
    """The next days when a loss would count in full: (from, until, next vest). No share is acquired in the 30 days
    before or after any of them. until is None when no later vest is known."""
    start = max([today] + [d + WINDOW + timedelta(days=1) for d in acquired])
    for d in sorted(expected):
        if start <= (end := d - WINDOW - timedelta(days=1)):
            return start, end, d
        start = max(start, d + WINDOW + timedelta(days=1))
    return start, None, None


def _loss_notes(store: Store, txns: list[Txn], symbol: str, today: date, denied: Decimal, sells_all: bool) -> list:
    """Why part of a loss is denied, and when it would count in full."""
    acquired = sorted({t.date for t in txns if t.symbol == symbol and t.kind in ACQUISITIONS and today - WINDOW <= t.date <= today})
    expected = plan_dates(txns, symbol, today)
    # a vest that should have happened by now, but isn't in the app (or was, on a slightly different day)
    late = [d for d in expected if d <= today
            and not any(t.symbol == symbol and t.kind in ACQUISITIONS and abs((t.date - d).days) <= 7 for t in txns)]
    ahead = [d for d in expected if d > today and not any(abs((a - d).days) <= 7 for a in acquired)]
    soon = [d for d in ahead if d <= today + WINDOW]
    notes = []
    if denied:
        notes.append(("warn", f"C${denied:,.2f} of the loss is denied for now: you acquired {symbol} shares on "
                              f"{' and '.join(_day(d) for d in acquired)}, within 30 days of this sale (superficial loss). "
                              "It isn't lost: it's added to the ACB of the shares you keep."))
    for d in late:
        notes.append(("warn", f"The vest or ESPP purchase expected around {_day(d)} isn't in the app yet, and it can deny "
                              "part of this loss. Import it first for the right amount."))
    if soon:
        notes.append(("warn", f"The next vest or ESPP purchase is expected around {_day(soon[0])}, within 30 days after "
                              "this sale: more of the loss would be denied if you keep those shares."))
    start, end, nxt = full_loss_dates(acquired + late, ahead, today)
    then = f" (next vest or ESPP expected around {_day(nxt)})" if nxt else ""
    if start == today:
        if end:
            notes.append(("info", f"The full loss counts if you sell by {_day(end)}{then}."))
    elif sells_all and not denied and not soon and not late:
        notes.append(("info", f"You'd keep no {symbol} shares, so the full loss counts as long as you acquire none until "
                              f"{_day(today + WINDOW)}."))
    elif end:
        notes.append(("tip", f"To claim the full loss, sell between {_day(start)} and {_day(end)}{then}."))
    else:
        notes.append(("tip", f"To claim the full loss, sell on {_day(start)} or later."))
    if drip_plan.state_on(store.drip().get(symbol, []), today):
        notes.append(("warn", f"DRIP is on for {symbol}: a dividend reinvested in the 30 days before or after the sale "
                              "also denies part of the loss. To avoid it, turn DRIP off at your broker first and record "
                              "it in Settings."))
    notes.append(("info", f"{symbol} shares bought in those 30 days by your spouse, or in your RRSP or TFSA, also count, "
                          "and so do reinvested dividends. The app can't see purchases in those accounts."))
    return notes


def sellable(snap: Snapshot) -> list[dict]:
    """The securities that can be sold, with the shares held and the currency they trade in."""
    usd = {t.symbol for t in snap.txns if t.currency == "USD"} | set(PLAN_DATES)
    return [{"symbol": s, "held": f"{r.shares.normalize():f}", "currency": "USD" if s in usd else "CAD"}
            for s, r in snap.results.items() if r.shares > 0]


def whatif(store: Store, fx, symbol: str, qty: Decimal, price: Decimal, currency: str, rate: Decimal | None,
           today: date | None = None) -> dict:
    """Estimate a sale today without saving anything: same rules as the real calculation. Fees aren't counted."""
    s = store.settings()
    today = today or date.today()
    symbol = symbol.upper()
    txns = store.txns()
    link_sell_to_cover(txns)
    opt = Options(superficial_loss=bool(s["superficial_loss"]), designate_47_3=bool(s["designate_47_3"]),
                  fx_settlement=bool(s["fx_settlement"]))
    mine = [t for t in txns if t.symbol == symbol]
    held = compute(mine, fx, opt)
    held = held[symbol].shares if symbol in held else ZERO
    sale = Txn(today, Kind.SELL, symbol, qty=qty, price=price, currency=currency.upper(),
               fx=rate if currency.upper() != "CAD" else None, source="whatif", note="what-if")
    res = compute(mine + [sale], fx, opt)[symbol]
    d = next(x for x in res.dispositions if x.source == "whatif")
    inc, mr = Decimal(str(s["inclusion_rate"])), Decimal(str(s["marginal_rate"]))
    taxable = d.gain * inc
    notes = []
    if qty > held:
        notes.append(("error", f"You hold {held.normalize():f} {symbol} shares; selling {qty.normalize():f} is more than that."))
    if d.raw_gain < 0:
        if s["superficial_loss"]:
            notes += _loss_notes(store, txns, symbol, today, d.denied_loss, qty >= held)
        notes.append(("info", "A capital loss only offsets capital gains: this year's, those of the 3 previous years "
                              f"({provinces.forms(s['province'])['carry_back']}) or future ones. It doesn't reduce tax on your salary."))
    return {"symbol": symbol, "held": f"{held.normalize():f}", "proceeds": f"{d.proceeds:,.2f}",
            "acb": f"{d.acb:,.2f}", "gain": f"{d.gain:,.2f}", "loss": d.raw_gain < 0,
            "denied": f"{d.denied_loss:,.2f}", "taxable": f"{taxable:,.2f}",
            "tax": f"{max(taxable, ZERO) * mr:,.2f}", "marginal_rate": f"{mr:.2%}", "inclusion": f"{inc:.0%}",
            "acb_per_share": f"{(d.acb / qty) if qty else ZERO:,.2f}", "negative": d.gain < 0,
            "tax_year": d.settle_date.year,
            "notes": [{"level": lv, "text": t} for lv, t in notes]}


_WITHHELD = re.compile(r"(\d+(?:\.\d+)?) (?:sh )?withheld")


def reconcile(snap: Snapshot, symbol: str, broker_qty: Decimal | None = None) -> dict | None:
    """Where the app's share count comes from, line by line, and how it compares with the broker's."""
    r = snap.results.get(symbol)
    if not r:
        return None
    vest_lots = {t.lot for t in snap.txns if t.kind == Kind.VEST and t.lot}
    lines: dict[str, list] = {}

    def add(key, label, qty, n=1):
        row = lines.setdefault(key, [label, ZERO, 0])
        row[1] += qty
        row[2] += n
    withheld = ZERO
    for x in r.ledger:
        t = x.txn
        if t.kind == Kind.VEST:
            m = _WITHHELD.search(t.note or "")
            if m:
                withheld += Decimal(m.group(1))
            add("vest", "RSU vests", x.shares_change)
        elif t.kind == Kind.SELL and t.lot in vest_lots:
            add("stc", "Sold to cover tax at vest", x.shares_change)
        elif t.kind == Kind.SELL:
            add("sell", "Your own sales", x.shares_change)
        elif x.shares_change:
            label = {Kind.ESPP: "ESPP purchases", Kind.DRIP: "Dividend reinvestments", Kind.BUY: "Purchases",
                     Kind.OPENING: "Opening balance", Kind.SPLIT: "Stock splits"}.get(t.kind, t.kind.value.title())
            add(t.kind.value, label, x.shares_change)
    order = ["opening", "vest", "stc", "espp", "drip", "buy", "split", "sell"]
    rows = sorted(lines.items(), key=lambda kv: order.index(kv[0].lower()) if kv[0].lower() in order else 50)
    moved_out = [t for t in snap.txns if t.symbol == symbol and t.kind == Kind.TRANSFER and t.qty < 0]
    transfers = sum(1 for t in snap.txns if t.symbol == symbol and t.kind == Kind.TRANSFER)
    out = {"symbol": symbol, "rows": [{"label": v[0], "qty": v[1], "count": v[2]} for _, v in rows],
           "withheld": withheld, "transfers": transfers, "total": r.shares, "moved_out": moved_out, "broker": broker_qty,
           "diff": None, "hints": []}
    if broker_qty is not None:
        diff = broker_qty - r.shares
        out["diff"] = diff
        moved = -sum((t.qty for t in moved_out), ZERO)
        if diff == 0:
            pass
        elif moved and diff == -moved:
            out["hints"].append(f"The difference is exactly the {moved.normalize():f} share(s) moved out of this broker "
                                "(Security Transfer). The app still counts them because they're still yours in another "
                                "account. If you gave or sold them to someone, record that instead.")
        elif diff < 0:
            out["hints"].append("The app counts more shares than your broker. Check: shares moved to another account "
                                "(still yours, still counted); sales missing because the brokerage file doesn't go back "
                                "far enough; or an import added twice (see Transactions).")
        else:
            out["hints"].append("Your broker shows more shares than the app. Usually a vest, ESPP purchase or transfer in "
                                "is missing: import both Schwab files (Equity Awards and brokerage) from your first vest "
                                "to today.")
        if diff < 0:
            # Sales come from the brokerage files: shares received before the earliest of them may have been sold unseen.
            sale_accounts = {t.account for t in snap.txns if t.symbol == symbol and t.kind == Kind.SELL}
            dates = [t.date for t in snap.txns if t.account in sale_accounts]
            start = min(dates) if dates else None
            early = sum((x.shares_change for x in r.ledger if x.shares_change > 0 and (start is None or x.txn.date < start)),
                        ZERO)
            if early > 0:
                out["hints"].append(
                    f"{early.normalize():f} share(s) were received before your brokerage history starts"
                    + (f" ({start})" if start else "") + ". Any sale before that date is missing: export the brokerage "
                    "history from your first vest onwards (choose the widest date range) and import it. Also import the "
                    "history of any other account your shares were moved to (sales and reinvested dividends there).")
        if snap.fallbacks:
            out["hints"].append(f"{len(snap.fallbacks)} sell-to-cover sale(s) weren't found in the brokerage file.")
    return out



T1135_LIMIT = Decimal(100000)
_CANADIAN = (".TO", ".V", ".NE", ".CN")
T1135_URL = "https://www.canada.ca/cra-foreign-income-verification"


def foreign_cost(snap: Snapshot, year: int) -> dict | None:
    """The highest total cost (ACB) of foreign shares held at the end of any day of the year: {"total", "date", "by":
    {symbol: cost that day}}, or None without any. A security counts as foreign when it has transactions in another
    currency, foreign tax withheld or a foreign dividend, unless its ticker is Canadian."""
    foreign = {t.symbol for t in snap.txns if not t.symbol.upper().endswith(_CANADIAN)
               and (t.currency != "CAD" or t.dividend_type == "foreign" or (t.kind == Kind.WITHHOLDING and t.amount > 0))}
    start, days = {}, defaultdict(dict)
    for sym in foreign & set(snap.results):
        for row in snap.results[sym].ledger:
            if row.txn.date.year < year:
                start[sym] = row.acb_after
            elif row.txn.date.year == year:
                days[row.txn.date][sym] = row.acb_after
    now = dict(start)
    best = (sum(now.values(), ZERO), date(year, 1, 1), dict(now))
    for d in sorted(days):
        now.update(days[d])
        total = sum(now.values(), ZERO)
        if total > best[0]:
            best = (total, d, dict(now))
    return {"total": best[0], "date": best[1], "by": {s: v for s, v in sorted(best[2].items()) if v}} if best[0] > 0 else None


def usd_view(snap: Snapshot, fx) -> dict[str, dict]:
    """ACB per share in USD at the latest Bank of Canada rate, to compare with the share price in USD.
    Information only: Canadian ACB is the CAD figure."""
    try:
        today = fx.rate("USD", date.today())
    except FxError:
        today = None
    return {sym: {"rate": today, "now_ps": r.acb / today / r.shares if today and r.shares else None}
            for sym, r in snap.results.items()}
