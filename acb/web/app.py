"""Local web app. Start with:  python3 -m acb.web   then open http://localhost:8765

Runs only on this machine (binds to 127.0.0.1). The only outbound call is to the Bank of Canada for
public exchange rates. Uploads are sent as raw bytes (no multipart dependency needed).
"""
from __future__ import annotations

import json
import re
import mimetypes


def script_json(obj) -> str:
    """JSON that is safe to embed in a <script> tag (imported text could contain '</script>')."""
    return json.dumps(obj, default=str).replace("</", "<\\/").replace("<!--", "<\\!--")
from datetime import date, timedelta
from decimal import Decimal
from pathlib import Path
from urllib.parse import unquote

from fastapi import FastAPI, HTTPException, Request
from fastapi.responses import FileResponse, HTMLResponse, JSONResponse, RedirectResponse, Response
from fastapi.staticfiles import StaticFiles
from fastapi.templating import Jinja2Templates
from markupsafe import Markup, escape

from .. import drip as drip_plan
from .. import journal
from ..engine import fx_date, link_sell_to_cover
from ..fx import BankOfCanadaFx, FxError
from ..importers import etrade
from ..models import Kind, Txn
from . import events as events_mod
from .. import version
from . import export, icons, quickstart, security, services
from .store import IMAGE_EXT, YEAR_STATUSES, Store

HERE = Path(__file__).parent
KINDS = [k.value for k in Kind]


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


_TAX_PART = re.compile(r"withheld for tax$|sold to cover\b")
_KEPT_PART = re.compile(r"\bkept$")


def summary_html(text: str) -> Markup:
    """An event summary with the vest parts coloured: shares that went to tax in yellow, shares kept in green."""
    out = []
    for part in str(text).split(" · "):
        cls = "tax" if _TAX_PART.search(part) else "kept" if _KEPT_PART.search(part) else ""
        out.append(f'<span class="sum-{cls}">{escape(part)}</span>' if cls else str(escape(part)))
    return Markup(" · ".join(out))


def create_app(data_dir: str | Path = "data", fx=None, password: str | None = None, browser: bool = False,
               allowed_hosts: set[str] | None = None) -> FastAPI:
    """browser=True: the browser-only edition (pages rendered by Pyodide, no server, no PDF engine)."""
    store = Store(data_dir)
    fx = fx or BankOfCanadaFx(Path(data_dir) / "fx_cache.json")
    app = FastAPI(title="ACB Tracker", docs_url=None, redoc_url=None)

    if not browser:                       # network protections (the browser edition has no network surface)
        security.install(app, password=password, allowed_hosts=allowed_hosts)
    if not browser:
        app.mount("/static", StaticFiles(directory=HERE / "static"), name="static")
    tpl = Jinja2Templates(directory=HERE / "templates")
    tpl.env.filters.update(money=money, qty=qty, cad=cad, summary=summary_html)
    import hashlib
    static_version = hashlib.sha256(b"".join((HERE / "static" / f).read_bytes()
                                             for f in ("app.js", "app.css"))).hexdigest()[:10]
    tpl.env.globals.update(icon=icons.icon, sparkline=icons.sparkline, EVENT_ICONS=icons.EVENT_ICONS, KINDS=KINDS, YEAR_STATUSES=YEAR_STATUSES, BROWSER=browser, STATIC_VERSION=static_version,
                           missing_actions=services.missing_actions,
                           APP=version.info(), WHATS_NEW=version.whats_new(),
                           FEEDBACK_URL=version.feedback_url(version.info().get("version", "")))

    def page(request: Request, name: str, **ctx):
        ctx.setdefault("pending", len(store.pending_imports()))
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
        year_cards = []
        for y in years[:6]:
            items = services.checklist(store, snap, y)
            year_cards.append({"year": y, "level": services.year_level(items),
                               "status": ystat.get(str(y), {}).get("status", "Not started"),
                               "issues": [i for i in items if i["level"] in ("error", "warn")]})
        return page(request, "dashboard.html", snap=snap, gains=services.gains_by_year(snap),
                    has_data=bool(snap.txns), health=services.health(store, snap),
                    series=script_json(services.series(snap)), year_cards=year_cards,
                    imports=list(reversed(store.imports()))[:8], settings=snap.settings,
                    usd=services.usd_view(snap, fx), this_year=date.today().year, YEAR_STATUSES=YEAR_STATUSES)

    @app.get("/transactions", response_class=HTMLResponse)
    def transactions(request: Request, year: int | None = None, symbol: str = "", kind: str = "",
                     undocumented: int = 0, q: str = "", stc: int = 0, view: str = "events",
                     transfers: int = 0, ev: str = "", until: str = ""):
        if view != "rows":
            return events_page(request, year, symbol, q, stc, transfers, ev)
        txns = sorted(store.txns(), key=lambda t: (t.date, t.symbol), reverse=True)
        # Which sales are sell-to-cover, and of which vest (same matching the calculations use).
        matched = store.txns()
        link_sell_to_cover(matched)
        vest_by_lot = {t.lot: t for t in matched if t.kind == Kind.VEST and t.lot}
        stc_sell = {t.source: vest_by_lot[t.lot].date for t in matched
                    if t.kind == Kind.SELL and t.lot in vest_by_lot}
        if stc:
            stc_vests = {v.source for v in vest_by_lot.values() if v.sell_to_cover_qty}
            txns = [t for t in txns if t.source in stc_sell or t.source in stc_vests]
        linked = {s: [d for d in store.documents().values() if s in d["links"]] for s in {t.source for t in txns}}
        if year:
            txns = [t for t in txns if t.date.year == year]
        if symbol:
            txns = [t for t in txns if t.symbol == symbol.upper()]
        if kind:
            txns = [t for t in txns if t.kind.value == kind]
        if until:
            txns = [t for t in txns if t.date.isoformat() <= until]
        if undocumented:
            txns = [t for t in txns if not linked.get(t.source)]
        if q:
            ql = q.lower()
            txns = [t for t in txns if ql in (t.note + t.account + t.source).lower()]
        all_txns = store.txns()
        return page(request, "transactions.html", txns=txns, linked=linked,
                    years=sorted({t.date.year for t in all_txns}, reverse=True),
                    symbols=sorted({t.symbol for t in all_txns}),
                    f={"year": year, "symbol": symbol, "kind": kind, "undocumented": undocumented, "q": q, "stc": stc},
                    stc_sell=stc_sell,
                    docs=sorted(store.documents().values(), key=lambda d: d["uploaded_at"], reverse=True))

    def events_page(request, year, symbol, q, stc, transfers, ev_kind):
        snap = services.snapshot(store, fx)
        evs = events_mod.events(snap)
        all_years = sorted({e.date.year for e in evs}, reverse=True)
        if not transfers:
            evs = [e for e in evs if e.kind != "transfer"]
        if year:
            evs = [e for e in evs if e.date.year == year]
        if symbol:
            evs = [e for e in evs if e.symbol == symbol.upper()]
        if stc:
            evs = [e for e in evs if e.stc]
        if ev_kind:
            evs = [e for e in evs if e.kind == ev_kind]
        if q:
            ql = q.lower()
            evs = [e for e in evs if ql in (e.title + e.summary + " ".join(e.accounts)
                                            + " ".join(t.note for t in e.children)).lower()]
        evs.reverse()
        docs = {}
        for d in store.documents().values():
            for src in d["links"]:
                docs.setdefault(src, {})[d["sha256"]] = d
        return page(request, "events.html", evs=evs, years=all_years,
                    symbols=sorted({t.symbol for t in snap.txns}), evdocs=docs,
                    f={"year": year, "symbol": symbol, "q": q, "stc": stc, "transfers": transfers, "ev": ev_kind},
                    alldocs=sorted(store.documents().values(), key=lambda d: d["uploaded_at"], reverse=True))

    @app.get("/compare", response_class=HTMLResponse)
    def compare_page(request: Request, symbol: str = "", only: int = 0):
        snap = services.snapshot(store, fx)
        files = events_mod.latest_acbca_documents(store)
        symbol = symbol.upper() or max(snap.results, key=lambda k: snap.results[k].shares, default="")
        rows = events_mod.compare(snap, events_mod.events(snap), files, symbol) if files else []
        if only:
            rows = [r for r in rows if r.flag in ("shares", "acb")]
        return page(request, "compare.html", rows=list(reversed(rows)), files=[p.name.split("-", 1)[1] for p in files],
                    symbol=symbol.upper(), only=only)

    @app.get("/start", response_class=HTMLResponse)
    def start_page(request: Request):
        snap = services.snapshot(store, fx)
        return page(request, "start.html", qs=quickstart.status(store, snap))

    @app.post("/api/quickstart")
    async def save_quickstart(request: Request):
        b = await body(request)
        brokers = b.get("brokers")
        if not isinstance(brokers, list) or not all(x in quickstart.BROKERS for x in brokers):
            raise HTTPException(400, "Unknown broker")
        return {"ok": True, "brokers": quickstart.save_brokers(store, brokers)}

    @app.get("/import", response_class=HTMLResponse)
    def import_page(request: Request, broker: str = ""):
        cover = {}
        for t in store.txns():
            a = cover.setdefault(t.account or "Entered by hand", [t.date, t.date, 0])
            a[0], a[1], a[2] = min(a[0], t.date), max(a[1], t.date), a[2] + 1
        chosen = quickstart.load(store).get("brokers", [])
        tab = broker if broker in quickstart.BROKERS else (chosen[0] if chosen else "schwab")
        return page(request, "import.html", imports=list(reversed(store.imports())), coverage=sorted(cover.items()),
                    chosen=chosen, tab=tab, broker_files=quickstart.files(store, chosen), choices=quickstart.BROKERS)

    @app.get("/import/{import_id}", response_class=HTMLResponse)
    def review(request: Request, import_id: str):
        try:
            rec = store.reclassify(import_id)   # re-check against the journal as it is now
        except KeyError:
            raise HTTPException(404)
        doc = store.documents().get(rec["doc"], {})
        is_image = Path(doc.get("stored", "")).suffix.lower() in IMAGE_EXT
        counts = {}
        for r in rec["rows"]:
            counts[r["status"]] = counts.get(r["status"], 0) + 1
        dates = sorted(r["row"]["date"] for r in rec["rows"])
        return page(request, "review.html", rec=rec, doc=doc, is_image=is_image, counts=counts,
                    span=(dates[0], dates[-1]) if dates else None,
                    rows_json=script_json(rec["rows"]))

    @app.get("/years/{year}", response_class=HTMLResponse)
    def year_page(request: Request, year: int):
        snap = services.snapshot(store, fx)
        g = {x["year"]: x for x in services.gains_by_year(snap)}.get(year)
        return page(request, "year.html", year=year, g=g, items=services.checklist(store, snap, year),
                    disp=services.dispositions(snap, year), inc=services.income(snap, fx, year),
                    ystat=store.years().get(str(year), {"status": "Not started", "notes": ""}),
                    settings=snap.settings, notes=export.method_notes(snap, year))

    @app.get("/holdings/{symbol}", response_class=HTMLResponse)
    def holdings_page(request: Request, symbol: str, broker: str = ""):
        snap = services.snapshot(store, fx)
        try:
            qty = Decimal(broker.replace(",", "").strip()) if broker.strip() else None
        except ArithmeticError:
            qty = None
        rec = services.reconcile(snap, symbol.upper(), qty)
        if not rec:
            raise HTTPException(404)
        if rec["diff"] == 0 and rec["total"]:
            quickstart.record_check(store, rec["symbol"], rec["total"])
        return page(request, "holdings.html", rec=rec, broker=broker)

    @app.get("/ledger/{symbol}", response_class=HTMLResponse)
    def ledger_page(request: Request, symbol: str):
        snap = services.snapshot(store, fx)
        r = snap.results.get(symbol.upper())
        if not r:
            raise HTTPException(404)
        docs = {}
        for d in store.documents().values():
            for s in d["links"]:
                docs.setdefault(s, []).append(d)
        settle = bool(store.settings()["fx_settlement"])
        rows = [(x, fx.rate_date(x.txn.currency, fx_date(x.txn, settle)) if x.txn.currency != "CAD" and x.txn.fx is None else None)
                for x in reversed(r.ledger)]
        estimated = {t.source for t, _ in services.provisional_rates([x.txn for x in r.ledger], fx, settle)}
        return page(request, "ledger.html", sym=symbol.upper(), r=r, rows=rows, docs=docs, estimated=estimated)

    @app.get("/documents", response_class=HTMLResponse)
    def documents_page(request: Request):
        docs = sorted(store.documents().values(), key=lambda d: d["uploaded_at"], reverse=True)
        return page(request, "documents.html", docs=docs)

    @app.get("/history", response_class=HTMLResponse)
    def history_page(request: Request):
        return page(request, "history.html", log=store.audit(500))

    @app.get("/settings", response_class=HTMLResponse)
    def settings_page(request: Request):
        txns = store.txns()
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
        return page(request, "settings.html", s=store.settings(), locks=store.locks(), drip_rows=drip_rows,
                    drip_symbols=symbols, today=date.today().isoformat())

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
            return await request.json()
        except Exception:
            raise HTTPException(400, "Expected JSON")

    def guard(fn, *a, **k):
        try:
            return fn(*a, **k)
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
        return {"id": rec["id"], "url": f"/import/{rec['id']}"}

    @app.post("/api/import/{import_id}/accept")
    async def accept(import_id: str, request: Request):
        b = await body(request)
        rec = guard(store.accept, import_id, b.get("rows", []))
        return {"added": len(rec["added"]), "late_duplicates": rec.get("late_duplicates", 0)}

    @app.post("/api/import/{import_id}/discard")
    def discard(import_id: str):
        guard(store.discard, import_id)
        return {"ok": True}

    @app.post("/api/txns")
    async def add_txn(request: Request):
        b = await body(request)
        t = guard(store.add, b["row"], b.get("reason", "manual entry"))
        if b.get("doc"):
            guard(store.link, b["doc"], [t.source])
        return {"source": t.source}

    @app.put("/api/txns/{source:path}")
    async def edit_txn(source: str, request: Request):
        b = await body(request)
        guard(store.update, source, b["row"], b.get("reason", ""))
        return {"ok": True}

    @app.delete("/api/txns/{source:path}")
    async def del_txn(source: str, request: Request):
        reason = request.query_params.get("reason", "")
        guard(store.delete, source, reason)
        return {"ok": True}

    @app.post("/api/link")
    async def link(request: Request):
        b = await body(request)
        guard(store.link, b["doc"], b["sources"])
        return {"ok": True}

    @app.post("/api/years/{year}")
    async def set_year(year: int, request: Request):
        b = await body(request)
        if b.get("status") and b["status"] not in YEAR_STATUSES:
            raise HTTPException(400, "Unknown status")
        store.set_year(year, b.get("status"), b.get("notes"))
        return {"ok": True}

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

        def held_on(day):
            rows = [x for x in ledger if x.txn.date <= day]
            return rows[-1].shares_after if rows else Decimal(0)
        sources = {t.source for t in snap.txns}
        dividends = [dict(d, held=held_on(d["record"]), added=etrade.special_dividend_source(d) in sources)
                     for d in etrade.SPECIAL_DIVIDENDS]
        return page(request, "vmware.html", held=held, done=done, close=etrade.MERGER_CLOSE, no_value=no_value, p=progress,
                    dividends=dividends, has_history=bool(ledger),
                    fmv=etrade.AVGO_FMV_AT_CLOSE, ratio=etrade.STOCK_RATIO, cash_ps=etrade.CASH_PER_SHARE)

    @app.post("/api/vest-values")
    async def vest_values(request: Request):
        """Market value per share for several RSU releases at once: {"values": {source: price}}."""
        b = await body(request)
        done = 0
        for src, v in (b.get("values") or {}).items():
            v = str(v or "").replace(",", "").replace("$", "").strip()
            if not v:
                continue
            try:
                price = Decimal(v)
            except ArithmeticError:
                raise HTTPException(400, f"'{v}' isn't a number.")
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

    @app.post("/api/vmware-dividends")
    def vmware_dividends():
        """Add the VMware special dividends as dividend income, for the shares held on each record date."""
        snap = services.snapshot(store, fx)
        ledger = snap.results["VMW"].ledger if "VMW" in snap.results else []
        existing = {t.source for t in snap.txns}
        added = 0
        for d in etrade.SPECIAL_DIVIDENDS:
            rows = [x for x in ledger if x.txn.date <= d["record"]]
            held = rows[-1].shares_after if rows else Decimal(0)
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
        try:
            dec = lambda k: Decimal(str(b.get(k) or "0").replace(",", "").strip() or "0")
            cash_sh, stock_sh, fmv = dec("cash_shares"), dec("stock_shares"), dec("avgo_fmv")
            cash = dec("cash") if str(b.get("cash") or "").strip() else None
            fees, us_tax, open_sh, open_acb = dec("fees"), dec("us_tax"), dec("open_shares"), dec("open_acb")
        except ArithmeticError:
            raise HTTPException(400, "Numbers only, please (e.g. 192 or 979.50).")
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

    @app.get("/api/fx/{currency}")
    def fx_latest(currency: str):
        return services.latest_rate(fx, currency.upper())

    @app.post("/api/whatif")
    async def whatif(request: Request):
        b = await body(request)
        try:
            qty, price = Decimal(str(b["qty"])), Decimal(str(b["price"]))
            rate = Decimal(str(b["fx"])) if b.get("fx") else None
            fees = Decimal(str(b.get("fees") or 0))
            nxt = date.fromisoformat(b["next_acq"]) if b.get("next_acq") else None
        except (KeyError, ArithmeticError, ValueError):
            raise HTTPException(400, "Enter the number of shares and a price")
        if qty <= 0 or price <= 0:
            raise HTTPException(400, "Shares and price must be above 0")
        try:
            return guard(services.whatif, store, fx, b["symbol"], qty, price, b.get("currency", "USD"), rate, fees, nxt)
        except FxError as e:
            raise HTTPException(400, f"{e} Enter the exchange rate yourself.")

    @app.post("/api/reset")
    async def reset(request: Request):
        b = await body(request)
        if str(b.get("confirm", "")).strip().upper() != "ERASE":
            raise HTTPException(400, "Type ERASE to confirm")
        guard(store.erase, not browser)
        return {"ok": True}

    @app.post("/api/settings")
    async def save_settings(request: Request):
        b = await body(request)
        try:
            Decimal(str(b.get("marginal_rate", "0.5")))
            Decimal(str(b.get("inclusion_rate", "0.5")))
        except ArithmeticError:
            raise HTTPException(400, "Rates must be numbers like 0.5331")
        store.save_settings(b)
        return {"ok": True}

    @app.post("/api/settings/designate-47-3")
    async def designate_47_3():
        store.save_settings({"designate_47_3": True})
        store.log("settings.designate_47_3", on=True, via="health check")
        return {"ok": True}

    @app.post("/api/settings/hide-47-3-hint")
    async def hide_47_3_hint():
        store.save_settings({"hide_47_3_hint": True})
        return {"ok": True}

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
        for c in changes:
            guard(date.fromisoformat, str(c.get("from", "")))
        store.replace_drip(symbol.upper(), [{"from": c["from"], "on": bool(c.get("on"))} for c in changes])
        return {"ok": True}

    @app.post("/api/locks")
    async def set_lock(request: Request):
        b = await body(request)
        if b.get("until"):
            guard(date.fromisoformat, b["until"])
        store.set_lock(b["symbol"].upper(), b.get("until") or None)
        return {"ok": True}

    @app.get("/api/txns/{source:path}")
    def get_txn(source: str):
        t = store.get(source)
        if not t:
            raise HTTPException(404)
        return {"row": journal.txn_to_row(t), "docs": store.documents_for(source)}

    @app.exception_handler(HTTPException)
    async def http_err(request: Request, exc: HTTPException):
        if request.url.path.startswith("/api/"):
            return JSONResponse({"error": exc.detail}, status_code=exc.status_code)
        return HTMLResponse(f"<h1>{exc.status_code}</h1><p>{exc.detail}</p><p><a href='/'>Home</a></p>",
                            status_code=exc.status_code)

    return app
