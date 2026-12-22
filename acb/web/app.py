"""Local web app. Start with:  python3 -m acb.web   then open http://localhost:8765

Runs only on this machine (binds to 127.0.0.1). The only outbound call is to the Bank of Canada for
public exchange rates. Uploads are sent as raw bytes (no multipart dependency needed).
"""
from __future__ import annotations

import hashlib
import json
import mimetypes
import re
import uuid
from dataclasses import replace as copy_txn
from datetime import date, timedelta
from decimal import Decimal
from pathlib import Path
from urllib.parse import unquote

from fastapi import FastAPI, HTTPException, Request
from starlette.exceptions import HTTPException as BaseHTTPException
from fastapi.responses import FileResponse, HTMLResponse, JSONResponse, RedirectResponse, Response
from fastapi.staticfiles import StaticFiles
from fastapi.templating import Jinja2Templates
from markupsafe import Markup, escape

from .. import drip as drip_plan
from .. import journal
from .. import dedupe, deposits
from ..journal import JournalError
from ..engine import fx_date, link_sell_to_cover
from ..fx import BankOfCanadaFx, FxError
from ..importers import etrade, fidelity, splits
from ..models import ZERO, Kind, Txn
from . import events as events_mod
from .. import version
from .. import provinces
from . import changelog, copies, export, icons, quickstart, report, security, services
from .store import IMAGE_EXT, OPERATION, YEAR_STATUSES, Store

HERE = Path(__file__).parent
KINDS = [k.value for k in Kind]
MONTHS = ["January", "February", "March", "April", "May", "June", "July", "August", "September", "October", "November",
          "December"]


def script_json(obj) -> str:
    """JSON that is safe to embed in a <script> tag (imported text could contain '</script>')."""
    return json.dumps(obj, default=str).replace("<", "\\u003c")


def number(value, what: str = "Value") -> Decimal | None:
    """A number typed in a form: "1,234.50", "$979.50" or " 192 " -> Decimal; empty -> None.
    Raises HTTPException 400 with a plain message for anything else."""
    text = str(value if value is not None else "").replace(",", "").replace("$", "").strip()
    if not text:
        return None
    try:
        d = Decimal(text)
    except ArithmeticError:
        d = None
    if d is None or not d.is_finite():
        raise HTTPException(400, f"{what}: '{value}' isn't a number (e.g. 192 or 979.50).")
    return d


def rate_fraction(value, what: str) -> Decimal:
    """A rate typed as 0.5331, 53.31, "53.31%" or "53,31 %" -> 0.5331. 400 unless it's between 0% and 100%."""
    text = str(value if value is not None else "").strip()
    percent = text.endswith("%")
    text = text.rstrip("%").strip()
    if "," in text and "." not in text:
        text = text.replace(",", ".")                         # 53,31: a decimal comma
    d = number(text, what)
    if d is None:
        raise HTTPException(400, f"{what}: enter a rate, e.g. 53.31%.")
    if percent or d > 1:
        d = d / 100
    if not 0 <= d <= 1:
        raise HTTPException(400, f"{what}: '{value}' isn't between 0% and 100%.")
    return d.normalize()


def pct(v) -> str:
    """0.5331 -> 53.31%"""
    try:
        return f"{(Decimal(str(v)) * 100).normalize():f}%"
    except ArithmeticError:
        return str(v)


def held_on(ledger, day) -> Decimal:
    """Shares held at the end of `day`, from a security's ledger."""
    rows = [x for x in ledger if x.txn.date <= day]
    return rows[-1].shares_after if rows else Decimal(0)


def money(v) -> str:
    """1,234.50; negatives in brackets, as accountants write them: (1,234.50)."""
    if v is None or v == "":
        return ""
    d = Decimal(str(v))
    return f"({-d:,.2f})" if d < 0 else f"{d:,.2f}"


def cad(v, sign: bool = False) -> Markup:
    """Headline amount: C$1,234 with the cents in grey; (C$1,234.50) when negative; +C$ with sign=True."""
    if v is None or v == "":
        return Markup("—")
    d = Decimal(str(v)).quantize(Decimal("0.01"))
    whole, cents = f"{abs(d):,.2f}".rsplit(".", 1)
    body = f'C${whole}<span class="cents">.{cents}</span>'
    if d < 0:
        return Markup(f"({body})")
    return Markup(("+" if sign and d > 0 else "") + body)


def qty(v) -> str:
    if v is None or v == "":
        return ""
    d = Decimal(str(v))
    return format(d.normalize(), "f") if d else "0"


def presplit(v, symbol: str, day) -> str:
    """" · 52 before split" for a count dated before a later split (the broker's number back then)."""
    if v is None or v == "":
        return ""
    b = splits.broker_qty(symbol, day, Decimal(str(v)))
    return "" if b is None else f"{qty(b)} before split"


def split_marks(items) -> list[dict]:
    """The known splits inside the dates listed, per security: a marker line on the page explains the jump."""
    span: dict[str, list] = {}
    for d, sym in items:
        lo_hi = span.setdefault(sym, [d, d])
        lo_hi[0], lo_hi[1] = min(lo_hi[0], d), max(lo_hi[1], d)
    out = []
    for sym, (lo, hi) in span.items():
        for when, ratio in splits.splits_in(sym, lo, hi):
            out.append({"date": when, "symbol": sym, "ratio": f"{ratio.normalize():f}",
                        "label": f"{when:%b} {when.day}, {when.year}"})
    return sorted(out, key=lambda m: m["date"], reverse=True)


_TAX_PART = re.compile(r"withheld for tax$|sold to cover\b")
_KEPT_PART = re.compile(r"\bkept$")


def summary_html(text: str) -> Markup:
    """An event summary with the vest parts coloured: shares that went to tax in yellow, shares kept in green."""
    out = []
    for part in str(text).split(" · "):
        cls = "tax" if _TAX_PART.search(part) else "kept" if _KEPT_PART.search(part) else ""
        out.append(f'<span class="sum-{cls}">{escape(part)}</span>' if cls else str(escape(part)))
    return Markup(" · ".join(out))


class DropBlankQuery:
    """A blank value in a link (e.g. "?year=&stc=" from a filter) means "not set": drop it, so a number field never
    gets "" (which FastAPI would refuse with an error instead of showing the page)."""

    def __init__(self, app):
        self.app = app

    async def __call__(self, scope, receive, send):
        OPERATION.set(uuid.uuid4().hex[:8])      # what this request writes in the change log belongs together
        qs = scope.get("query_string", b"") if scope["type"] == "http" else b""
        if qs and (b"=&" in qs or qs.endswith(b"=")):
            from urllib.parse import parse_qsl, urlencode
            pairs = [(k, v) for k, v in parse_qsl(qs.decode("latin-1"), keep_blank_values=True) if v != ""]
            scope = dict(scope, query_string=urlencode(pairs).encode("latin-1"))
        await self.app(scope, receive, send)


def create_app(data_dir: str | Path = "data", fx=None, password: str | None = None, browser: bool = False,
               allowed_hosts: set[str] | None = None) -> FastAPI:
    """browser=True: the browser-only edition (pages rendered by Pyodide, no server, no PDF engine)."""
    store = Store(data_dir)
    fx = fx or BankOfCanadaFx(Path(data_dir) / "fx_cache.json")
    app = FastAPI(title="ACB Tracker", docs_url=None, redoc_url=None)

    def went_wrong(request: Request, error: str):
        if request.url.path.startswith("/api/"):
            return JSONResponse({"error": "Something went wrong, so this may not be finished. Reload the page and check "
                                          "before you try again.", "report": error}, status_code=500)
        at = report.page_of(request.url.path)
        try:                                  # without what needs the transactions: they may be the cause
            resp = page(request, "error.html", error=error, at=at, pending=0, qs_left=0, issues=None)
        except Exception:
            return HTMLResponse("<h1>Something went wrong</h1><p>Your data hasn't changed. Reload the page.</p>", status_code=500)
        resp.status_code = 500
        return resp
    app.add_middleware(report.ShowErrors, respond=went_wrong)
    app.add_middleware(DropBlankQuery)

    if not browser:                       # network protections (the browser edition has no network surface)
        security.install(app, password=password, allowed_hosts=allowed_hosts)
    if not browser:
        app.mount("/static", StaticFiles(directory=HERE / "static"), name="static")
    tpl = Jinja2Templates(directory=HERE / "templates")
    tpl.env.filters.update(money=money, qty=qty, cad=cad, summary=summary_html, pct=pct)
    tpl.env.globals.update(presplit=presplit)
    static_version = hashlib.sha256(b"".join((HERE / "static" / f).read_bytes()
                                             for f in ("app.js", "app.css"))).hexdigest()[:10]
    tpl.env.globals.update(icon=icons.icon, sparkline=icons.sparkline, EVENT_ICONS=icons.EVENT_ICONS, KINDS=KINDS, YEAR_STATUSES=YEAR_STATUSES, BROWSER=browser, STATIC_VERSION=static_version,
                           missing_actions=services.missing_actions,
                           APP=version.info(), WHATS_NEW=version.whats_new(), NEWS=version.news(),
                           FEEDBACK_URL=version.feedback_url(version.info().get("version", "")),
                           REPORT_ENTRY=version.report_entry())

    def rate_from(settings: dict) -> str:
        """Where the rate of the tax estimates comes from: the province's name, or the person's own rate."""
        own = Decimal(str(settings["marginal_rate"])) != provinces.top_rate(settings["province"])
        return "your own rate" if own else provinces.NAMES[settings["province"]]
    tpl.env.globals.update(rate_from=rate_from, province_name=lambda s: provinces.NAMES[s["province"]])

    def lock_state(request: Request) -> str | None:
        """Browser edition: whether its passphrase lock is on (only the page knows; it says so with each request)."""
        return ("on" if request.headers.get("x-acb-lock") == "on" else "off") if browser else None

    def page(request: Request, name: str, **ctx):
        ctx.setdefault("pending", len(store.pending_imports()))
        if name != "journal_error.html":
            memo = {}

            def snap_fn():       # one snapshot per page at most, and none when the badges are remembered
                if ctx.get("snap") is not None:
                    return ctx["snap"]
                if "snap" not in memo:
                    memo["snap"] = services.snapshot(store, fx)
                return memo["snap"]
            try:
                if "qs_left" not in ctx:
                    ctx["qs_left"], ctx["qs_total"] = quickstart.steps_left(store, snap_fn, lock_state(request))
                if "issues" not in ctx:
                    ctx["issues"] = services.issue_badge(store, snap_fn)
            except JournalError:
                pass    # the page itself says what's wrong with the journal; the menu badges can wait
        ctx.setdefault("demo", store.is_demo)
        if name in ("dashboard.html", "transactions.html", "events.html"):
            ctx.setdefault("bw", store.backup_warning())
        return tpl.TemplateResponse(request, name, ctx)

    # ---------------- pages ----------------
    @app.get("/", response_class=HTMLResponse)
    def dashboard(request: Request):
        snap = services.snapshot(store, fx)
        years = services.years_in(snap)
        ystat = store.years()
        data = services.PageData(store, snap)       # files read once for the health check and every year card
        year_cards = []
        for y in years[:6]:
            items = services.checklist(store, snap, y, data)
            year_cards.append({"year": y, "level": services.year_level(items),
                               "status": ystat.get(str(y), {}).get("status", "Not started"),
                               "filed": services.filed_state(store, snap, fx, y),
                               "t1135": services.t1135(store, snap, y),
                               "empty": services.nothing_to_report(snap, y, items),
                               "issues": [i for i in items if i["level"] in ("error", "warn")]})
        return page(request, "dashboard.html", snap=snap, gains=services.gains_by_year(snap),
                    has_data=bool(snap.txns), health=(h := services.health(store, snap, data)),
                    issues=services.issue_badge(store, lambda: snap, items=h),
                    series=script_json(services.series(snap)), year_cards=year_cards,
                    imports=list(reversed(data.imports))[:8], pending=len(data.pending), settings=snap.settings,
                    usd=services.usd_view(snap, fx), sellable=services.sellable(snap), this_year=date.today().year, YEAR_STATUSES=YEAR_STATUSES,
                    daily={sym: services.daily_ledger(snap, sym) for sym, r in snap.results.items() if r.shares})

    def filter_rows(year=None, symbol="", kind="", undocumented=0, q="", stc=0, until="", month=None, dup=0) -> dict:
        """The broker rows that the raw view shows (and exports) with these filters, newest first."""
        all_txns = store.txns()
        txns = sorted(all_txns, key=lambda t: (t.date, t.symbol), reverse=True)
        # Which sales are sell-to-cover, and of which vest (same matching the calculations use; it changes the
        # transactions it links, so it works on copies).
        matched = [copy_txn(t) for t in all_txns]
        link_sell_to_cover(matched)
        vest_by_lot = {t.lot: t for t in matched if t.kind == Kind.VEST and t.lot}
        stc_sell = {t.source: vest_by_lot[t.lot].date for t in matched
                    if t.kind == Kind.SELL and t.lot in vest_by_lot}
        if stc:
            stc_vests = {v.source for v in vest_by_lot.values() if v.sell_to_cover_qty}
            txns = [t for t in txns if t.source in stc_sell or t.source in stc_vests]
        by_source = store.documents_by_source()
        linked = {t.source: by_source.get(t.source, []) for t in txns}
        if year:
            txns = [t for t in txns if t.date.year == year]
        if month:
            txns = [t for t in txns if t.date.month == month]
        labels = services.duplicate_labels(store)
        if dup:
            txns = [t for t in txns if t.source in labels]
        if symbol:
            txns = [t for t in txns if t.symbol == symbol.upper()]
        if kind:
            txns = [t for t in txns if t.kind.value == kind]
        if until:
            txns = [t for t in txns if t.date.isoformat() <= until]
        if undocumented:
            txns = [t for t in txns if not linked.get(t.source)]
        deposited = {}                      # Schwab deposits to Individual: shown under their vest or ESPP purchase
        vest_deps, espp_deps = deposits.match(all_txns)
        for src, dep in espp_deps.items():
            deposited[src] = [dep]
        for (sym, d), deps in vest_deps.items():
            day = [t for t in all_txns if t.kind == Kind.VEST and t.symbol == sym and t.date == d]
            for dep in deps:
                v = next((v for v in day if dedupe.received(v) == dep.qty and v.source not in deposited), day[0])
                deposited.setdefault(v.source, []).append(dep)
        if kind != "TRANSFER":
            folded = {dep.source for ds in deposited.values() for dep in ds}
            txns = [t for t in txns if t.source not in folded]
        deposited = {k: deposits.deposited_text(v) for k, v in deposited.items()}
        if q:
            ql = q.lower()
            txns = [t for t in txns if ql in " ".join((t.symbol, t.kind.value, t.note, t.account, t.source)).lower()]
        return {"txns": txns, "all": all_txns, "linked": linked, "stc_sell": stc_sell, "deposited": deposited, "labels": labels}

    @app.get("/transactions", response_class=HTMLResponse)
    def transactions(request: Request, year: int | None = None, symbol: str = "", kind: str = "",
                     undocumented: int = 0, q: str = "", stc: int = 0, view: str = "events",
                     transfers: int = 0, ev: str = "", until: str = "", month: int | None = None, dup: int = 0):
        if view != "rows":
            return events_page(request, year, symbol, q, stc, transfers, ev, month, dup)
        r = filter_rows(year, symbol, kind, undocumented, q, stc, until, month, dup)
        txns, all_txns = r["txns"], r["all"]
        snap = services.snapshot(store, fx)   # holding after each row, as the calculation counts it (whole history)
        holding = {row.txn.source: row.shares_after for r_ in snap.results.values() for row in r_.ledger}
        linked, stc_sell, deposited = r["linked"], r["stc_sell"], r["deposited"]
        return page(request, "transactions.html", txns=txns, linked=linked,
                    years=sorted({t.date.year for t in all_txns}, reverse=True),
                    symbols=sorted({t.symbol for t in all_txns}),
                    f={"year": year, "symbol": symbol, "kind": kind, "undocumented": undocumented, "q": q, "stc": stc, "until": until,
                       "month": month, "dup": dup}, labels=r["labels"], MONTHS=MONTHS,
                    stc_sell=stc_sell, deposited=deposited, holding=holding,
                    marks=split_marks((t.date, t.symbol) for t in txns),
                    docs=sorted(store.documents().values(), key=lambda d: d["uploaded_at"], reverse=True))

    def filter_events(snap, year=None, symbol="", q="", stc=0, transfers=0, ev_kind="", month=None, dup=0) -> tuple[list, list[int]]:
        """The events that the Transactions page shows (and exports) with these filters, oldest first, and all years."""
        evs = events_mod.events(snap)
        all_years = sorted({e.date.year for e in evs}, reverse=True)
        if not transfers:
            evs = [e for e in evs if e.kind != "transfer"]
        if year:
            evs = [e for e in evs if e.date.year == year]
        if month:
            evs = [e for e in evs if e.date.month == month]
        if dup:
            labels = services.duplicate_labels(store)
            evs = [e for e in evs if any(src in labels for src in e.sources)]
        if symbol:
            evs = [e for e in evs if e.symbol == symbol.upper()]
        if stc:
            evs = [e for e in evs if e.stc]
        if ev_kind:
            evs = [e for e in evs if e.kind == ev_kind]
        if q:
            evs = [e for e in evs if services.event_matches(e, q)]
        return evs, all_years

    def events_page(request, year, symbol, q, stc, transfers, ev_kind, month=None, dup=0):
        snap = services.snapshot(store, fx)
        evs, all_years = filter_events(snap, year, symbol, q, stc, transfers, ev_kind, month, dup)
        evs.reverse()
        for e in evs:
            e.rates = services.event_rates(e, fx, snap)
        docs = {src: {d["sha256"]: d for d in ds} for src, ds in store.documents_by_source().items()}
        return page(request, "events.html", snap=snap, evs=evs, years=all_years,
                    marks=split_marks((e.date, e.symbol) for e in evs if e.symbol),
                    symbols=sorted({t.symbol for t in snap.txns}), evdocs=docs,
                    f={"year": year, "symbol": symbol, "q": q, "stc": stc, "transfers": transfers, "ev": ev_kind,
                       "month": month, "dup": dup}, labels=services.duplicate_labels(store), MONTHS=MONTHS,
                    alldocs=sorted(store.documents().values(), key=lambda d: d["uploaded_at"], reverse=True))

    @app.get("/compare", response_class=HTMLResponse)
    def compare_page(request: Request, symbol: str = "", only: int = 0):
        snap = services.snapshot(store, fx)
        files = events_mod.latest_acbca_documents(store)
        secs = events_mod.acbca_securities(files, {t.symbol for t in snap.txns})
        held = lambda k: snap.results[k].shares if k in snap.results else ZERO
        symbol = symbol.upper() or max(secs, key=held, default="") or max(snap.results, key=held, default="")
        rec = events_mod.reconcile(snap, files, symbol) if symbol in secs else None
        rows = list(reversed(rec.pairs)) if rec else []
        if only:
            rows = [p for p in rows if p.status in ("differs", "theirs_only", "ours_only")]
        used = set(secs.get(symbol, {}))
        return page(request, "compare.html", snap=snap, rows=rows, rec=rec, symbol=symbol, only=only,
                    symbols=sorted(secs), files=[p.name.split("-", 1)[1] for p in files],
                    used=sorted(used))

    @app.get("/start", response_class=HTMLResponse)
    def start_page(request: Request):
        snap = services.snapshot(store, fx)
        qs = quickstart.status(store, snap, lock_state(request))
        return page(request, "start.html", snap=snap, qs=qs, provinces=provinces.NAMES, settings=snap.settings, missing=services.coverage(snap.txns), qs_left=qs["total"] - qs["done"], qs_total=qs["total"])

    @app.post("/api/quickstart")
    async def save_quickstart(request: Request):
        b = await body(request)
        if "skip_lock" in b and browser:
            quickstart.skip_lock(store, bool(b["skip_lock"]))
            return {"ok": True}
        if "skip_check" in b:
            snap = services.snapshot(store, fx)
            quickstart.skip_check(store, bool(b["skip_check"]), [s for s, r in snap.results.items() if r.shares])
            return {"ok": True}
        brokers = b.get("brokers")
        if not isinstance(brokers, list) or not all(x in quickstart.BROKERS for x in brokers):
            raise HTTPException(400, "Unknown broker")
        if "province" in b:
            guard(store.save_settings, {"province": b["province"]})
        return {"ok": True, "brokers": quickstart.save_brokers(store, brokers)}

    @app.get("/import", response_class=HTMLResponse)
    def import_page(request: Request, broker: str = ""):
        cover = {}
        for t in store.txns():
            a = cover.setdefault(t.account or "Entered by hand", [t.date, t.date, 0])
            a[0], a[1], a[2] = min(a[0], t.date), max(a[1], t.date), a[2] + 1
        chosen = quickstart.load(store).get("brokers", [])
        waiting, history = quickstart.import_groups(store)
        chosen = [b for b in quickstart.ORDER if b in chosen]
        lists = quickstart.files(store, quickstart.ORDER)
        lists.sort(key=lambda b: b["key"] not in chosen)                              # the chosen ones first
        todo = [b["key"] for b in lists if b["key"] in chosen and not b["done"]]      # the next one, oldest first
        tab = broker if broker in quickstart.BROKERS else (todo + chosen + quickstart.ORDER)[0]
        return page(request, "import.html", settle=store.may_settle(), settled=store.settled(), waiting=waiting, history=history, coverage=sorted(cover.items()),
                    chosen=chosen, tab=tab, broker_files=lists)

    @app.get("/import/{import_id}", response_class=HTMLResponse)
    def review(request: Request, import_id: str):
        try:
            rec = store.reclassify(import_id)   # re-check against the journal as it is now
        except KeyError:
            raise HTTPException(404)
        doc = store.documents().get(rec["doc"], {})
        is_image = Path(doc.get("stored", "")).suffix.lower() in IMAGE_EXT
        dates = sorted(r["row"]["date"] for r in rec["rows"])
        odd = services.mark_odd_rows(store, fx, rec)
        seen = copies.explain(store, rec)
        return page(request, "review.html", settle=rec["status"] == "staged" and rec["format"] in store.PRIORITY, rec=rec, odd=odd, doc=doc, is_image=is_image, counts=seen["counts"],
                    total=len(rec["rows"]) + len(rec.get("left_out", [])),
                    span=(dates[0], dates[-1]) if dates else None,
                    rows_json=script_json({"rows": seen["rows"], "folds": seen["folds"], "columns": [c[:2] for c in copies.COLUMNS],
                                           "staged": rec["status"] == "staged"}))

    @app.get("/years/{year}", response_class=HTMLResponse)
    def year_page(request: Request, year: int):
        snap = services.snapshot(store, fx)
        g = {x["year"]: x for x in services.gains_by_year(snap)}.get(year)
        return page(request, "year.html", snap=snap, year=year, g=g, items=services.checklist(store, snap, year),
                    disp=services.dispositions(snap, year), inc=services.income(snap, fx, year), merger_tax=services.vmware_tax(snap, fx, year),
                    forms=provinces.forms(snap.settings["province"]), ystat=store.years().get(str(year), {"status": "Not started", "notes": ""}),
                    settings=snap.settings, notes=export.method_notes(snap, year),
                    filed=services.filed_state(store, snap, fx, year), t1135=services.t1135(store, snap, year), today=date.today())

    @app.get("/holdings/{symbol}", response_class=HTMLResponse)
    def holdings_page(request: Request, symbol: str, broker: str = ""):
        snap = services.snapshot(store, fx)
        try:
            qty = number(broker)
        except HTTPException:
            qty = None
        rec = services.reconcile(snap, symbol.upper(), qty)
        if not rec:
            raise HTTPException(404)
        if rec["diff"] == 0 and rec["total"]:
            quickstart.record_check(store, rec["symbol"], rec["total"])
        return page(request, "holdings.html", snap=snap, rec=rec, broker=broker)

    @app.get("/ledger/{symbol}", response_class=HTMLResponse)
    def ledger_page(request: Request, symbol: str):
        snap = services.snapshot(store, fx)
        r = snap.results.get(symbol.upper())
        if not r:
            raise HTTPException(404)
        docs = store.documents_by_source()
        settle = bool(store.settings()["fx_settlement"])
        rows = [(x, fx.rate_date(x.txn.currency, fx_date(x.txn, settle)) if x.txn.currency != "CAD" and x.txn.fx is None else None)
                for x in reversed(r.ledger)]
        estimated = {t.source for t, _ in services.provisional_rates([x.txn for x in r.ledger], fx, settle)}
        return page(request, "ledger.html", snap=snap, sym=symbol.upper(), r=r, rows=rows, docs=docs, estimated=estimated)

    @app.get("/documents", response_class=HTMLResponse)
    def documents_page(request: Request):
        docs = sorted(store.documents().values(), key=lambda d: d["uploaded_at"], reverse=True)
        return page(request, "documents.html", docs=docs)

    @app.get("/history", response_class=HTMLResponse)
    def history_page(request: Request, all: int = 0):
        return page(request, "history.html", log=changelog.read(store.audit(), store.documents(), bool(all)), everything=bool(all))

    @app.get("/settings", response_class=HTMLResponse)
    def settings_page(request: Request):
        try:
            txns = store.txns()
        except JournalError as e:
            txns, journal_error = [], e
        else:
            journal_error = None
        plans = store.drip()
        payers = sorted({t.symbol for t in txns if t.kind in (Kind.DIVIDEND, Kind.DRIP)} | set(plans))
        drip_rows = []
        for sym in payers:
            changes = plans.get(sym, [])
            shown = drip_plan.infer(txns, sym)
            found = drip_plan.mismatches(txns, sym, changes, date.today())
            differs = not changes or found["missing"] or found["unexpected"]
            drip_rows.append({"symbol": sym, "changes": changes, "now": drip_plan.state_on(changes, date.today()),
                              "history": shown if differs and shown != changes else []})
        symbols = sorted({t.symbol for t in txns})
        return page(request, "settings.html", provinces=provinces.NAMES, top_rates=provinces.TOP_RATES, rates_year=provinces.RATES_YEAR, s=store.settings(), locks=store.locks(), drip_rows=drip_rows,
                    drip_symbols=symbols, today=date.today().isoformat(), journal_error=journal_error,
                    rates=services.rate_status(fx))

    # ---------------- files ----------------
    @app.get("/documents/{doc_hash}")
    def document(doc_hash: str, download: int = 0):
        try:
            p = store.document_path(doc_hash)
        except KeyError:
            raise HTTPException(404)
        mt = mimetypes.guess_type(p.name)[0] or "application/octet-stream"
        if p.suffix.lower() in (".csv", ".txt", ".tsv"):     # broker exports: show as plain text
            mt = "text/plain; charset=utf-8"
        name = store.documents()[doc_hash]["name"]
        media_type, headers = security.document_headers(mt, name, bool(download))
        return Response(p.read_bytes(), media_type=media_type, headers=headers)

    @app.get("/export/transactions.{ext}")
    def export_transactions(ext: str, year: int | None = None, symbol: str = "", kind: str = "", undocumented: int = 0,
                            q: str = "", stc: int = 0, view: str = "events", transfers: int = 0, ev: str = "", until: str = "",
                            month: int | None = None, dup: int = 0):
        """The Transactions page as a file: the rows it shows with the same filters."""
        makers = {"xlsx": (export.transactions_xlsx, "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"),
                  "csv": (export.transactions_csv, "text/csv; charset=utf-8")}
        if ext not in makers:
            raise HTTPException(404)
        snap = services.snapshot(store, fx)
        if view == "rows":
            wanted = {t.source for t in filter_rows(year, symbol, kind, undocumented, q, stc, until, month, dup)["txns"]}
        else:                                       # moves between own accounts only when the page shows them
            wanted = {t.source for e in filter_events(snap, year, symbol, q, stc, transfers, ev, month, dup)[0] for t in e.children
                      if t.kind != Kind.TRANSFER or transfers or ev == "transfer"}
        fn, mt = makers[ext]
        rows = export.transaction_rows(snap, fx, wanted)
        data = fn(rows)
        store.log("export", what="transactions", format=ext, rows=len(rows))
        parts = ["DEMO_ACB_transactions" if store.is_demo else "ACB_transactions", str(year or ""), f"{month:02d}" if month else "",
                 "".join(c for c in symbol.upper() if c.isascii() and (c.isalnum() or c in ".-")), f"{date.today()}"]
        name = "_".join(p for p in parts if p) + f".{ext}"
        return Response(data, media_type=mt, headers={"Content-Disposition": f'attachment; filename="{name}"'})

    @app.get("/export/{year}.{ext}")
    def do_export(year: int, ext: str):
        makers = {"xlsx": (export.excel, "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"),
                  "pdf": (export.pdf, "application/pdf"), "zip": (export.package, "application/zip")}
        if ext not in makers:
            raise HTTPException(404)
        if ext == "pdf" and browser:          # no PDF engine in the browser: printable page, "Save as PDF"
            store.log("export", year=year, format="print")
            return HTMLResponse(export.summary_html(store, fx, year, autoprint=True))
        fn, mt = makers[ext]
        data = fn(store, fx, year)
        store.log("export", year=year, format=ext, bytes=len(data))
        name = {"xlsx": f"ACB_{year}.xlsx", "pdf": f"ACB_{year}_summary.pdf", "zip": f"ACB_{year}_audit_package.zip"}[ext]
        if store.is_demo:
            name = "DEMO_" + name
        return Response(data, media_type=mt, headers={"Content-Disposition": f'attachment; filename="{name}"'})

    @app.get("/backup.zip")
    def backup(encrypted: int = 0):
        data = store.backup_zip(encrypted=bool(encrypted))
        name = f"ACB_backup_{date.today():%Y-%m-%d}{'_DEMO' if store.is_demo else ''}.zip"
        return Response(data, media_type="application/zip",
                        headers={"Content-Disposition": f'attachment; filename="{name}"'})

    # ---------------- JSON API ----------------
    async def body(request: Request) -> dict:
        try:
            b = await request.json()
        except Exception:
            raise HTTPException(400, "Expected JSON")
        if not isinstance(b, dict):
            raise HTTPException(400, "Expected a JSON object")
        return b

    def need(b: dict, name: str, kind=str):
        """A required field of a request, of the expected type, or a 400 saying which one is missing."""
        v = b.get(name)
        if v is None or v == "" or not isinstance(v, kind):
            raise HTTPException(400, f"Missing or invalid field: {name}")
        return v

    def check_typed(row: dict, old: Txn | None = None) -> None:
        """Refuse a typo (negative or zero shares, a split ratio or exchange rate of 0...) in a transaction typed by
        hand. On an edit, only a problem the edit adds is refused, so an odd imported row can still be fixed."""
        new = guard(journal.row_to_txn, {**(journal.txn_to_row(old) if old else {}), **row, "source": "check"})
        found = [p for p in journal.problems(new) if old is None or p not in journal.problems(old)]
        if found:
            raise HTTPException(400, " ".join(found))

    def guard(fn, *a, **k):
        try:
            return fn(*a, **k)
        except JournalError:
            raise                                   # its own handler explains which line to fix
        except (KeyError, ValueError, ArithmeticError) as e:
            raise HTTPException(400, str(e))

    @app.post("/api/upload")
    async def upload(request: Request):
        name = unquote(request.headers.get("x-filename", "upload"))
        data = await request.body()
        if not data:
            raise HTTPException(400, "Empty file")
        if len(data) > 50 * 1024 * 1024:
            raise HTTPException(413, "File too large (50 MB max)")
        rec = guard(store.stage, name, data, request.headers.get("x-symbol", ""))
        return {"id": rec["id"], "url": f"/import/{rec['id']}", "filename": rec["filename"], **rec["outcome"]}

    @app.post("/api/import/{import_id}/accept")
    async def accept(import_id: str, request: Request):
        b = await body(request)
        rows = b.get("rows", [])
        if not isinstance(rows, list) or not all(isinstance(r, dict) for r in rows):
            raise HTTPException(400, "Missing or invalid field: rows")
        rec = guard(store.accept, import_id, rows)
        return {"added": len(rec["added"]) - rec["replaced"], "replaced": rec["replaced"], "late_duplicates": rec.get("late_duplicates", 0),
                "already": rec["already"], "not_added": rec["not_added"]}

    @app.post("/api/import/{import_id}/remove")
    def remove_upload(import_id: str):
        guard(store.remove_upload, import_id)
        return {"ok": True}

    @app.post("/api/import/{import_id}/discard")
    def discard(import_id: str):
        guard(store.discard, import_id)
        return {"ok": True}

    @app.post("/api/txns")
    async def add_txn(request: Request):
        b = await body(request)
        check_typed(need(b, "row", dict))
        t = guard(store.add, b["row"], b.get("reason", "manual entry"))
        if b.get("doc"):
            guard(store.link, b["doc"], [t.source])
        return {"source": t.source}

    @app.put("/api/txns/{source:path}")
    async def edit_txn(source: str, request: Request):
        b = await body(request)
        old = store.get(source)
        if old is not None:
            check_typed(need(b, "row", dict), old)
        guard(store.update, source, need(b, "row", dict), b.get("reason", ""))
        return {"ok": True}

    @app.delete("/api/txns/{source:path}")
    async def del_txn(source: str, request: Request):
        reason = request.query_params.get("reason", "")
        guard(store.delete, source, reason)
        return {"ok": True}

    @app.post("/api/link")
    async def link(request: Request):
        b = await body(request)
        guard(store.link, need(b, "doc"), need(b, "sources", list))
        return {"ok": True}

    @app.post("/api/years/{year}")
    async def set_year(year: int, request: Request):
        b = await body(request)
        if b.get("status") and b["status"] not in YEAR_STATUSES:
            raise HTTPException(400, "Unknown status")
        guard(services.set_year, store, fx, year, b.get("status"), b.get("notes"), b.get("filed_on"))
        return {"ok": True}

    @app.post("/api/years/{year}/keep")
    def keep_year(year: int):
        """The numbers of a filed year changed, and the person accepts the new ones as those on file."""
        guard(services.set_year, store, fx, year, keep=True)
        return {"ok": True, "message": "New numbers kept"}

    @app.post("/api/years/{year}/t1135")
    async def t1135_year(year: int, request: Request):
        guard(services.set_t1135, store, year, str((await body(request)).get("said", "")))
        return {"ok": True, "message": "Saved"}

    @app.post("/api/odd/ok")
    async def odd_ok(request: Request):
        """Dashboard: transactions that looked odd are correct."""
        keys = (await body(request)).get("keys")
        if not isinstance(keys, list) or not keys or not all(isinstance(k, str) and len(k) < 500 for k in keys):
            raise HTTPException(400, "Nothing to mark")
        store.mark_odd_ok(keys)
        return {"ok": True, "message": "Marked as correct"}

    @app.post("/api/years/{year}/review")
    async def review_year(year: int, request: Request):
        b = await body(request)
        guard(services.review, store, fx, year, str(b.get("key", "")), bool(b.get("undo")))
        return {"ok": True, "message": "Back on the list" if b.get("undo") else "Marked as reviewed"}

    @app.post("/api/restore")
    async def restore(request: Request):
        data = await request.body()
        if len(data) > 200 * 1024 * 1024:
            raise HTTPException(413, "Backup too large (200 MB max)")
        n = guard(store.restore_zip, data)
        return {"ok": True, "transactions": n}

    @app.get("/opening", response_class=HTMLResponse)
    def opening_page(request: Request, symbol: str = "", date: str = "", shares: str = ""):
        return page(request, "opening.html", symbol=symbol.upper(), day=date, shares=shares)

    @app.get("/vmware", response_class=HTMLResponse)
    def vmware_page(request: Request):
        snap = services.snapshot(store, fx)
        before = [x for x in snap.results["VMW"].ledger if x.txn.date < etrade.MERGER_CLOSE] if "VMW" in snap.results else []
        held = before[-1].shares_after if before else Decimal(0)
        done = any(t.symbol == "VMW" and t.kind == Kind.SELL and t.date == etrade.MERGER_CLOSE for t in snap.txns)
        no_value = sorted((t for t in snap.txns if t.kind == Kind.VEST and t.symbol == "VMW" and not t.price),
                          key=lambda t: t.date)
        vmw = [t for t in snap.txns if t.symbol == "VMW"]
        after = [t for t in snap.txns if t.symbol == "AVGO" and t.date > etrade.MERGER_CLOSE
                 and t.kind in (Kind.VEST, Kind.ESPP, Kind.BUY, Kind.SELL)]
        progress = {
            "plan": sum(t.kind in (Kind.VEST, Kind.ESPP) for t in vmw),
            "sales": sorted({t.date.year for t in vmw if t.kind == Kind.SELL and t.date < etrade.MERGER_CLOSE}),
            "opening": any(t.kind == Kind.OPENING for t in vmw),
            "after": len(after),
            "after_accounts": sorted({t.account for t in after if t.account}),
        }
        ledger = snap.results["VMW"].ledger if "VMW" in snap.results else []
        sources = {t.source for t in snap.txns}
        dividends = [dict(d, held=held_on(ledger, d["record"]), added=etrade.special_dividend_source(d) in sources)
                     for d in etrade.SPECIAL_DIVIDENDS]
        return page(request, "vmware.html", snap=snap, held=held, check=services.vmware_check(snap), done=done, close=etrade.MERGER_CLOSE, no_value=no_value, p=progress,
                    dividends=dividends, has_history=bool(ledger),
                    fmv=etrade.AVGO_FMV_AT_CLOSE, ratio=etrade.STOCK_RATIO, cash_ps=etrade.CASH_PER_SHARE)

    @app.post("/api/vest-values")
    async def vest_values(request: Request):
        """Market value per share for several RSU releases at once: {"values": {source: price}}."""
        b = await body(request)
        done = 0
        values = b.get("values") or {}
        if not isinstance(values, dict):
            raise HTTPException(400, "Missing or invalid field: values")
        for src, v in values.items():
            price = number(v, "Market value")
            if price is None:
                continue
            if price <= 0:
                raise HTTPException(400, "Values must be above 0.")
            t = store.get(src)
            if t is None or t.kind != Kind.VEST:
                raise HTTPException(404, "Release not found.")
            guard(store.update, src, {"price": str(price), "note": t.note.replace(
                etrade.RELEASE_FMV_NOTE, f"market value US${price.normalize():f}/sh entered on the VMware page")},
                reason="RSU release value entered on the VMware merger page")
            done += 1
        return {"ok": True, "updated": done}

    @app.post("/api/espp-values/confirm")
    def confirm_espp_values():
        """Dashboard: the market values borrowed from nearby RSU vests were checked against the purchase confirmations."""
        rows = services.borrowed_espp(store.txns())
        guard(store.update_many, [(t.source, {"note": t.note.replace(fidelity.CHECK_FMV, fidelity.CONFIRMED_FMV)},
                                   "ESPP market value confirmed from the dashboard") for t, _ in rows])
        return {"ok": True, "updated": len(rows)}

    @app.post("/api/vmware-dividends")
    def vmware_dividends():
        """Add the VMware special dividends as dividend income, for the shares held on each record date."""
        snap = services.snapshot(store, fx)
        ledger = snap.results["VMW"].ledger if "VMW" in snap.results else []
        existing = {t.source for t in snap.txns}
        added = 0
        for d in etrade.SPECIAL_DIVIDENDS:
            held = held_on(ledger, d["record"])
            src = etrade.special_dividend_source(d)
            if held <= 0 or src in existing:
                continue
            guard(store.add, journal.txn_to_row(Txn(
                date=d["paid"], kind=Kind.DIVIDEND, symbol="VMW", amount=(held * d["per_share"]).quantize(Decimal("0.01")),
                currency="USD", dividend_type="foreign", account="E*TRADE Stock Plan", source=src,
                note=f"VMware special dividend: {held.normalize():f} shares × US${d['per_share']} (record date "
                     f"{d['record']}). Foreign dividend income in Canada; the US called {d['us_roc']} of it a return of "
                     "capital. Add the US tax withheld as a Withholding row if you want it tracked.")),
                "VMware merger page: special dividend")
            added += 1
        return {"ok": True, "added": added}

    @app.post("/api/vmware-merger")
    async def vmware_merger(request: Request):
        b = await body(request)
        dec = lambda k, what: number(b.get(k), what) or Decimal(0)
        cash_sh, stock_sh = dec("cash_shares", "Shares paid in cash"), dec("stock_shares", "Shares exchanged")
        fmv = dec("avgo_fmv", "Broadcom value")
        cash = number(b.get("cash"), "Cash received")
        fees, us_tax = dec("fees", "Fees"), dec("us_tax", "US tax")
        open_sh, open_acb = dec("open_shares", "Opening shares"), dec("open_acb", "Opening ACB")
        if cash_sh < 0 or stock_sh < 0 or cash_sh + stock_sh <= 0 or fmv <= 0:
            raise HTTPException(400, "Enter the VMware shares paid in cash and/or exchanged for Broadcom, and a value above 0.")
        rows = etrade.merger_rows(cash_sh, stock_sh, fmv, fees, us_tax, cash, account="VMware merger")
        if open_sh > 0:
            rows.insert(0, Txn(date=etrade.MERGER_CLOSE - timedelta(days=1), kind=Kind.OPENING, symbol="VMW",
                               qty=open_sh, amount=open_acb, currency=str(b.get("open_currency") or "CAD"),
                               account="VMware merger", source=f"manual:vmw-opening-{etrade.MERGER_CLOSE}",
                               note="VMware shares and ACB just before the merger (entered on the VMware merger page)"))
        existing = {t.source for t in store.txns()}
        if any(r.source in existing for r in rows):
            raise HTTPException(409, "This merger is already recorded. Edit or delete its rows on the Transactions page.")
        for r in rows:
            guard(store.add, journal.txn_to_row(r), "VMware merger page")
        return {"ok": True, "added": len(rows)}

    @app.post("/api/opening/{symbol}/keep")
    def opening_keep(symbol: str):
        store.dismiss_skipped(symbol.upper())
        return {"ok": True}

    @app.post("/api/opening/{symbol}/replace")
    def opening_replace(symbol: str):
        return {"ok": True, "added": guard(store.replace_opening, symbol.upper())}

    @app.post("/api/fx/refresh")
    def fx_refresh():
        """Settings → Exchange rates → Refresh rates: look for newly published Bank of Canada rates now."""
        try:
            return {"ok": True, "message": services.refresh_rates(fx)}
        except FxError as e:
            raise HTTPException(400, f"{e} The saved rates are still used.")

    @app.get("/api/fx/{currency}")
    def fx_latest(currency: str):
        return services.latest_rate(fx, currency.upper())

    @app.post("/api/whatif")
    async def whatif(request: Request):
        b = await body(request)
        try:
            qty, price = Decimal(str(b["qty"])), Decimal(str(b["price"]))
            rate = Decimal(str(b["fx"])) if b.get("fx") else None
        except (KeyError, ArithmeticError, ValueError):
            raise HTTPException(400, "Enter the number of shares and a price")
        if qty <= 0 or price <= 0:
            raise HTTPException(400, "Shares and price must be above 0")
        try:
            return guard(services.whatif, store, fx, b["symbol"], qty, price, b.get("currency", "USD"), rate)
        except FxError as e:
            raise HTTPException(400, f"{e} Enter the exchange rate yourself.")

    @app.post("/api/fix-duplicates")
    async def fix_duplicates():
        return {"ok": True, "fixed": guard(services.fix_duplicates, store)}

    @app.post("/api/settle-waiting")
    def settle_waiting():
        """Opening the Import page or a review: the waiting files that only repeat Schwab's copies are done."""
        return {"ok": True, "changed": len(guard(store.settle_waiting)["lines"])}

    @app.post("/api/settled/seen")
    def settled_seen():
        store.settled(seen=True)
        return {"ok": True, "message": "OK"}

    @app.post("/api/missed-trades/{what}")
    def missed_trades(what: str):
        """Dashboard: transactions of imported confirmations that no row counts: add them, or leave them out."""
        if what not in ("add", "keep-out"):
            raise HTTPException(404)
        return {"ok": True, "changed": guard(store.add_missed_trades, what == "keep-out")}

    @app.post("/api/restore-vests/{what}")
    def restore_vests(what: str):
        """Dashboard: vests that the app removed as copies by mistake: put them back, or leave them out."""
        if what not in ("restore", "keep-out"):
            raise HTTPException(404)
        return {"ok": True, "changed": guard(store.restore_vests, what == "keep-out")}

    @app.post("/api/fidelity-vests/{what}/{answer}")
    def fidelity_vests(what: str, answer: str):
        """Dashboard: vests that happened at Fidelity, but that only Schwab's copy has: count Schwab's, or only Fidelity's."""
        if what not in ("missing", "differ", "counted", "empty") or answer not in ("schwab", "fidelity"):
            raise HTTPException(404)
        return {"ok": True, "changed": guard(store.settle_fidelity_vests, what, answer == "schwab")}

    @app.post("/api/split-basis/{symbol}/{what}")
    def split_basis(symbol: str, what: str):
        """Dashboard: rows still counted in shares from before a stock split: convert them, or keep them as they are."""
        if what not in ("convert", "keep"):
            raise HTTPException(404)
        return {"ok": True, "changed": guard(services.convert_split_rows, store, symbol, what == "keep")}

    @app.post("/api/acbca-copies/{what}")
    def acbca_copies(what: str):
        """Dashboard: AdjustedCostBase.ca rows that repeat broker rows: remove them, or keep them as different."""
        if what not in ("remove", "keep"):
            raise HTTPException(404)
        return {"ok": True, "changed": guard(services.acbca_copies, store, what == "keep")}

    @app.post("/api/reset")
    async def reset(request: Request):
        b = await body(request)
        if str(b.get("confirm", "")).strip() != "ERASE":
            raise HTTPException(400, "Type ERASE in capitals to confirm")
        guard(store.erase, not browser)
        return {"ok": True}

    @app.post("/api/settings")
    async def save_settings(request: Request):
        b = await body(request)
        for key, what in (("marginal_rate", "Marginal tax rate"), ("inclusion_rate", "Capital gains inclusion rate")):
            if key in b:
                b[key] = f"{rate_fraction(b[key], what):f}"
        guard(store.save_settings, b)
        return {"ok": True}

    @app.post("/api/settings/keep-province")
    async def keep_province():
        """Dashboard: the province the app started with is the right one."""
        store.save_settings({"province": store.settings()["province"]})
        return {"ok": True, "message": "Saved. You can change it any time in Settings"}

    @app.post("/api/settings/designate-47-3")
    async def designate_47_3():
        store.save_settings({"designate_47_3": True})
        store.log("settings.designate_47_3", on=True, via="health check")
        return {"ok": True}

    @app.post("/api/settings/hide-47-3-hint")
    async def hide_47_3_hint():
        store.save_settings({"hide_47_3_hint": True})
        return {"ok": True}

    @app.post("/api/settings/hide-merger-refund")
    async def hide_merger_refund():
        store.save_settings({"hide_merger_refund": True})
        return {"ok": True, "message": "OK. The details stay on the 2023 tax page"}

    @app.post("/api/drip/{symbol}")
    async def set_drip(symbol: str, request: Request):
        b = await body(request)
        start = str(b.get("from") or "")
        guard(date.fromisoformat, start)
        store.set_drip(symbol.upper(), bool(b.get("on")), start)
        return {"ok": True}

    @app.post("/api/drip/{symbol}/replace")
    async def replace_drip(symbol: str, request: Request):
        b = await body(request)
        changes = b.get("changes") or []
        if not isinstance(changes, list) or not all(isinstance(c, dict) for c in changes):
            raise HTTPException(400, "Missing or invalid field: changes")
        for c in changes:
            guard(date.fromisoformat, str(c.get("from", "")))
        store.replace_drip(symbol.upper(), [{"from": c["from"], "on": bool(c.get("on"))} for c in changes])
        return {"ok": True}

    @app.post("/api/locks")
    async def set_lock(request: Request):
        b = await body(request)
        until = b.get("until") or None
        if until:
            guard(date.fromisoformat, str(until))
        store.set_lock(need(b, "symbol").upper(), until)
        return {"ok": True}

    @app.get("/api/txns/{source:path}")
    def get_txn(source: str):
        t = store.get(source)
        if not t:
            raise HTTPException(404)
        return {"row": journal.txn_to_row(t), "docs": store.documents_for(source)}

    @app.exception_handler(BaseHTTPException)          # also raised for an address that matches no page
    async def http_err(request: Request, exc: HTTPException):
        if request.url.path.startswith("/api/"):
            return JSONResponse({"error": exc.detail}, status_code=exc.status_code, headers=exc.headers)
        resp = page(request, "not_found.html", status=exc.status_code, message=exc.detail,
                    heading="Page not found" if exc.status_code == 404 else "This page can't be shown")
        resp.status_code = exc.status_code
        resp.headers.update(exc.headers or {})
        return resp

    @app.exception_handler(JournalError)
    async def journal_err(request: Request, exc: JournalError):
        """journal.csv has a row the app can't read: say which and how to fix it, instead of a bare error.
        (422 rather than 500: the data needs fixing, the app is fine.)"""
        if request.url.path.startswith("/api/"):
            return JSONResponse({"error": f"Your transactions file can't be read: {exc}. Fix that line, or restore "
                                          "a backup (Settings → Backup)."}, status_code=422)
        resp = page(request, "journal_error.html", err=exc, row=[(k, v) for k, v in exc.row.items() if k and v])
        resp.status_code = 422
        return resp

    return app
