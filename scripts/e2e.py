"""End-to-end test in a real browser (Chromium via Playwright), run by GitHub on every push.

    python3 scripts/e2e.py [--out DIR]

1. Browser edition: builds the static site, serves it, and drives it with every outside address blocked
   except the Bank of Canada: first start, demo mode, navigation, filters, import -> review -> accept,
   data kept after a reload, Excel / backup / PDF exports, no browser errors or blocked policies.
2. Server edition: starts the app with a password on the demo data, logs in, saves through the form,
   checks that a change sent by another page is refused and that protective headers are present.

Exits non-zero on the first failure; screenshots go to --out (default: e2e-output/).
"""
import argparse
import functools
import http.server
import re
import os
import shutil
import socket
import subprocess
import sys
import tempfile
import threading
import time
import urllib.error
import urllib.request
from pathlib import Path

from playwright.sync_api import sync_playwright

ROOT = Path(__file__).resolve().parents[1]
FIXTURE = ROOT / "tests" / "fixtures" / "EquityAwardsCenter_Transactions_20260101000000.csv"
ap = argparse.ArgumentParser()
ap.add_argument("--out", default="e2e-output")
OUT = Path(ap.parse_args().out)
OUT.mkdir(parents=True, exist_ok=True)


def free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


def step(msg: str) -> None:
    print(f"  ✓ {msg}", flush=True)


def check(cond, msg: str) -> None:
    if not cond:
        raise AssertionError(msg)
    step(msg)


def launch(p):
    exe = os.environ.get("CHROME_PATH")                      # e.g. a system Chromium; default: Playwright's
    return p.chromium.launch(executable_path=exe if exe and Path(exe).exists() else None,
                             args=["--no-sandbox", "--disable-gpu", "--disable-dev-shm-usage"])


TRAIL: list[str] = []                                       # recent page events, printed if a step times out


LAYOUT = """() => {
  // Anything drawn outside its box (card, column) that isn't inside a scrolling area.
  const out = [], name = e => e.tagName.toLowerCase() + (e.id ? "#" + e.id : "") + (e.classList[0] ? "." + e.classList[0] : "");
  const d = document.documentElement;
  if (d.scrollWidth > innerWidth + 1) out.push(`page is ${d.scrollWidth - innerWidth}px too wide`);
  for (const e of document.querySelectorAll("main *")) {
    const r = e.getBoundingClientRect();
    if (!r.width || !r.height || e.closest("svg svg, dialog, .tooltip")) continue;
    for (let p = e.parentElement; p && p.tagName !== "BODY"; p = p.parentElement) {
      const s = getComputedStyle(p);
      if (/auto|scroll|hidden|clip/.test(s.overflowX)) break;
      if (s.display === "inline" || s.display === "contents") continue;
      const over = r.right - p.getBoundingClientRect().right;
      if (over > 2) { out.push(`${name(e)} sticks out of ${name(p)} by ${Math.round(over)}px`); break; }
    }
  }
  return [...new Set(out)];
}"""


def check_layout(pg, urls, where):
    """No page has content drawn over its neighbour or past the edge, on a phone, a tablet and a computer."""
    bad = []
    for url in urls:
        pg.evaluate("async u => { location.hash = u; await acbGo(null); }", url)
        for width in (390, 1024, 1280):
            pg.set_viewport_size({"width": width, "height": 900})
            bad += [f"{url} at {width}px: {m}" for m in pg.evaluate(LAYOUT)[:3]]
    for width, height in ((1280, 800), (1180, 700), (1024, 600), (1280, 500)):        # the menu needs no scrolling
        pg.set_viewport_size({"width": width, "height": height})
        over = pg.evaluate("(() => { const s = document.querySelector('.sidebar'), r = s.getBoundingClientRect(); "
                           "return Math.max(s.scrollHeight - s.clientHeight, Math.round(r.bottom - innerHeight)); })()")
        if over > 1:
            bad.append(f"menu cut by {over}px at {width}x{height}")
    pg.set_viewport_size({"width": 1280, "height": 900})
    check(not bad, f"nothing overlaps or runs off the edge ({where}, {len(urls)} pages, 3 screen sizes) " + "; ".join(bad))


def watch_errors(page, errors: list) -> None:
    page.on("console", lambda m: TRAIL.append(f"console {m.type}: {m.text[:300]}"))
    page.on("framenavigated", lambda fr: TRAIL.append(f"navigated: {fr.url}") if fr == page.main_frame else None)
    page.on("load", lambda _: TRAIL.append("load event"))
    page.on("request", lambda r: TRAIL.append(f"request {r.method} {r.url[-60:]}"))
    page.on("requestfinished", lambda r: TRAIL.append(f"finished {r.url[-60:]}"))
    page.on("requestfailed", lambda r: TRAIL.append(f"failed {r.url[-60:]}: {r.failure}"))
    page.on("pageerror", lambda e: errors.append(f"page error: {e}"))
    page.on("console", lambda m: errors.append(f"console: {m.text}")
            if m.type == "error" or "Content Security Policy" in m.text else None)


# ------------------------------------------------------------------------------------ browser edition
def browser_edition(p) -> None:
    print("Browser edition", flush=True)
    site = Path(tempfile.mkdtemp()) / "site"
    subprocess.run([sys.executable, str(ROOT / "scripts" / "build_web.py"), str(site)], check=True)
    port = free_port()
    class Quiet(http.server.SimpleHTTPRequestHandler):
        def log_message(self, *args):
            pass
    handler = functools.partial(Quiet, directory=str(site))
    httpd = http.server.ThreadingHTTPServer(("127.0.0.1", port), handler)
    threading.Thread(target=httpd.serve_forever, daemon=True).start()
    base = f"http://127.0.0.1:{port}/"
    errors, outside = [], []
    b = launch(p)
    try:
        ctx = b.new_context(viewport={"width": 1300, "height": 900}, accept_downloads=True)

        def gate(route):                       # a strict blocker / work network: only this site + Bank of Canada
            host = route.request.url.split("/")[2].split(":")[0]
            if host in ("127.0.0.1", "www.bankofcanada.ca"):
                return route.continue_()
            outside.append(route.request.url)
            return route.abort()
        ctx.route("**/*", gate)
        pg = ctx.new_page()
        watch_errors(pg, errors)

        def ready():
            pg.wait_for_selector(".sidebar, .boot .err", timeout=300_000)
            err = pg.query_selector(".boot .err")
            if err:
                raise AssertionError("app failed to start:\n" + err.inner_text())

        t0 = time.time()
        pg.goto(base)
        ready()
        check(pg.is_visible("text=Welcome to ACB Tracker"), f"starts and shows the welcome screen ({time.time() - t0:.0f}s)")
        pg.screenshot(path=str(OUT / "browser-1-welcome.png"))

        pg.click("text=② Or explore with demo data")
        pg.wait_for_selector(".demo-banner", timeout=180_000)
        check(pg.is_visible("text=Realized gains by tax year"), "demo portfolio dashboard")
        pg.screenshot(path=str(OUT / "browser-2-demo.png"))
        in_view = """id => { const e = document.getElementById(id); if (!e) return false;
            const y = e.getBoundingClientRect().top; return y >= -1 && y < innerHeight - 40; }"""
        espp = pg.evaluate("fetch('/transactions').then(r => r.text())")
        check(re.search(r"paid US\$[\d.,]+ · market value US\$[\d.,]+ \(\d+% discount\)", espp) is not None,
              "ESPP purchases show the price paid and the market value")
        pg.set_viewport_size({"width": 1280, "height": 500})
        for link in ("/settings#backup", "/settings#about", "/import#history"):
            pg.evaluate("u => acbGo(u)", link)
            pg.wait_for_function(in_view, arg=link.split("#")[1], timeout=15_000)
        step("links to a section of a page open at that section")
        pg.evaluate("acbGo('/no-such-page')")
        pg.wait_for_selector("h1:text-is('Page not found')", timeout=15_000)
        pg.click("text=Back to dashboard")
        pg.wait_for_selector("h1:text-is('Dashboard')", timeout=15_000)
        step("a wrong address shows a page with the menu and a way back")
        dead = pg.evaluate("""async () => {
            const seen = new Set(["/"]), queue = ["/"], dead = [], kinds = {};
            while (queue.length) {
                const from = queue.shift(), r = await fetch(from);
                if (r.status !== 200) { dead.push(from); continue; }
                const doc = new DOMParser().parseFromString(await r.text(), "text/html");
                for (const a of doc.querySelectorAll("a[href]")) {
                    const [path, id] = a.getAttribute("href").split("#");
                    if (!path && id && !doc.getElementById(id)) dead.push(from + " -> #" + id);
                    if (!path.startsWith("/") || path.startsWith("//") || /^\\/(export|documents\\/|backup)/.test(path)) continue;
                    const kind = path.split("?")[0];                     // a few of each page: filters make many links
                    if (seen.has(path) || (kinds[kind] = (kinds[kind] || 0) + 1) > 3) continue;
                    seen.add(path); queue.push(path);
                }
            }
            return { dead, n: seen.size };
        }""")
        check(not dead["dead"] and dead["n"] > 10, f"no dead links ({dead['n']} pages followed) {dead['dead'] or ''}")
        pg.set_viewport_size({"width": 1280, "height": 900})
        pg.click(".sidebar >> text=Transactions")
        pg.wait_for_selector("text=One line per real event")
        check(pg.url.endswith("#/transactions"), "navigation by link")
        pg.click(".sidebar >> text=Documents")
        pg.wait_for_selector("main h1:text-is('Documents')", timeout=30_000)
        check(pg.url.endswith("#/documents"), "Documents menu opens the page (no download)")
        pg.click(".sidebar >> text=Transactions")
        pg.wait_for_selector("text=One line per real event")
        pg.select_option("form.filterbar select[name=year]", "2025")
        pg.click("form.filterbar >> text=Filter")
        pg.wait_for_function("location.hash.includes('year=2025')")
        pg.click("form.filterbar .chips >> text=Sales")
        pg.wait_for_function("location.hash.includes('ev=sale')")
        pg.wait_for_selector("form.filterbar .chip.on:text('Sales')", timeout=30_000)
        check("year=2025" in pg.url and not pg.is_visible("text=valid integer"), "event type chip keeps the other filters")
        step("filter form")
        check_layout(pg, ["/", "/start", "/transactions", "/transactions?view=rows", "/import", "/documents", "/history",
                          "/settings", "/vmware", "/opening", "/compare", "/years/2025", "/holdings/ACMX"], "demo")
        pg.click("text=Leave demo")
        pg.wait_for_selector("text=Welcome to ACB Tracker", timeout=60_000)
        step("leave demo: own data is separate and still empty")

        pg.click("text=Start the quick start guide")
        pg.wait_for_selector("#qs-brokers")
        pg.select_option("#qs-brokers select[name=province]", "ON")
        pg.check("#qs-brokers input[value=schwab]")
        pg.click("#qs-brokers button")
        pg.wait_for_selector("text=1 of 7 done", timeout=30_000)
        check(pg.is_visible("text=Equity Awards history") and pg.is_visible(".need.must") and pg.locator("#dropzone").count() == 1
              and pg.locator(".filecheck li.added").count() == 0, "quick start: choosing a broker lists its files and a drop zone")
        pg.set_input_files("#fileinput", str(FIXTURE))
        pg.wait_for_selector("#accept-btn", timeout=60_000)
        check("5 rows" in pg.inner_text(".card b"), "upload proposes the file's rows for review")
        pg.click("#accept-btn")
        pg.wait_for_selector(".qs-progress", timeout=60_000)
        pg.wait_for_selector(".filecheck li.added", timeout=30_000)
        check(pg.url.endswith("#/start") and "2 of 7 done" in pg.inner_text(".qs-progress"),
              "quick start: back to the guide after review, the file is ticked off")
        pg.screenshot(path=str(OUT / "browser-2b-quickstart.png"), full_page=True)
        pg.set_input_files("#fileinput", str(FIXTURE.with_name("Individual_XXX999_Transactions_20260101-000000.csv")))
        pg.wait_for_selector("#accept-btn", timeout=60_000)
        pg.click("#accept-btn")
        pg.wait_for_selector(".qs-progress", timeout=60_000)
        check(pg.url.endswith("#/start"), "quick start: a second file also comes back to the guide after review")
        pg.click(".sidebar >> text=Transactions")
        pg.wait_for_selector("text=One line per real event", timeout=60_000)
        events = pg.locator("tr.ev-row").count()
        check(events > 0, f"accepted rows appear as events ({events})")

        pg.reload()
        ready()
        check(pg.locator("tr.ev-row").count() == events, "data is kept after a reload")

        # duplicates: a copy, a sale that only looks like one, and a new row
        line = '"{}","{}","ACME","ACME CORP","{}","{}","{}","{}"\n'
        again = ('"Date","Action","Symbol","Description","Quantity","Price","Fees & Comm","Amount"\n'
                 + line.format("09/30/2025", "Qualified Dividend", "", "", "", "$10.00") + line.format("06/18/2025", "Sell", "6", "$96.00", "$0.05", "$575.95")
                 + line.format("10/02/2025", "Qualified Dividend", "", "", "", "$12.34"))
        pg.evaluate("acbGo('/import')")
        pg.wait_for_selector("#dropzone")
        pg.set_input_files("#fileinput", files=[{"name": "Individual_XXX999_Transactions_20260202-000000.csv", "mimeType": "text/csv", "buffer": again.encode()}])
        pg.wait_for_selector("#accept-btn", timeout=60_000)
        cmp = pg.locator("table.compare")
        check(cmp.count() == 1 and cmp.is_visible() and "20260101" in cmp.inner_text() and cmp.locator(".differs").count() == 4
              and "Different date and price" in pg.inner_text(".compare-foot"), "a possible duplicate is shown next to the transaction it looks like")
        check(pg.evaluate("(() => { const w = document.querySelector('.review-wrap'); return w.scrollWidth <= w.clientWidth + 1; })()"), "the review table fits on the page")
        check(pg.locator("tbody.fold-rows").is_hidden(), "rows already there are folded")
        pg.click("button.fold")
        check("Already there: 2025-09-30" in pg.inner_text("tbody.fold-rows"), "a folded row says which transaction it matches")
        check(pg.locator("tbody.fold-rows input, tbody.fold-rows [aria-pressed]").count() == 0,
              "the same row imported again can't be added a second time")
        box = pg.locator("tr:has(+ .compare-note) input[type=checkbox]")
        pg.click("text=Different: add it"); on = box.is_checked()
        pg.click("text=Same: skip it")
        check(on and not box.is_checked(), "the same / different buttons tick and untick the row")
        pg.click("table.compare >> text=Open")
        pg.wait_for_selector("#txn-dialog[open]")
        check(pg.input_value("#txn-dialog [name=symbol]") == "ACME", "Open shows the transaction already there")
        pg.click("#txn-dialog >> text=Cancel")
        pg.screenshot(path=str(OUT / "browser-2d-duplicates.png"), full_page=True)
        pg.set_viewport_size({"width": 390, "height": 844})
        pg.evaluate("acbGo(location.hash.slice(1))")
        pg.wait_for_function("document.querySelector('table.compare')?.rows.length > 5", timeout=30_000)
        fits = "(() => { const w = document.querySelector('.compare-wrap'); return w.scrollWidth <= w.clientWidth + 1; })()"
        check(pg.evaluate("document.documentElement.scrollWidth - innerWidth") <= 0 and pg.evaluate(fits), "the comparison fits on a phone")
        pg.screenshot(path=str(OUT / "browser-2e-duplicates-phone.png"))
        pg.set_viewport_size({"width": 1280, "height": 900})
        pg.evaluate("acbGo('/import')")
        pg.wait_for_selector("#dropzone")
        check(pg.locator("tr.waiting").count() == 1, "a waiting file is in the list of imported files")
        pg.click("[data-tab=fidelity]")
        pg.evaluate("acbGo(null)")
        pg.wait_for_timeout(1500)
        check(pg.locator("[data-panel=fidelity]").is_visible(), "the Import page stays on the broker's tab")
        pg.click("[data-tab=schwab]")
        pg.screenshot(path=str(OUT / "browser-2g-waiting.png"), full_page=True)
        pg.click(".filecheck a.pill.warn:visible")
        pg.wait_for_selector("#accept-btn", timeout=30_000)
        check(pg.locator("table.compare").count() == 1, "the 'to review' label opens the file's review")
        pg.click("#accept-btn")
        pg.wait_for_selector("table.imported >> text=1 already there, 1 skipped by you", timeout=60_000)
        pg.screenshot(path=str(OUT / "browser-2f-imported.png"), full_page=True)
        pg.locator("tr:has-text('1 skipped by you') >> text=Details").click()
        pg.wait_for_selector("h1:text-is('Import details')", timeout=30_000)
        check(pg.locator("#accept-btn").count() == 0 and "Added" in pg.inner_text("#review-table"), "the details of an import can be opened later")

        pg.evaluate("acbGo('/')")
        pg.wait_for_selector("h1:text-is('Dashboard')", timeout=30_000)
        pg.set_viewport_size({"width": 1280, "height": 500})
        pg.click("a.tile")
        pg.wait_for_function(in_view, arg="health", timeout=10_000)
        check(pg.is_visible(".sidebar") and "#health" not in pg.url, "the health check tile scrolls to the details")
        pg.evaluate("location.hash = '#health'")
        pg.wait_for_timeout(500)
        check(pg.locator("#health").count() == 1, "an old #health address opens the dashboard")
        check_layout(pg, ["/", "/start", "/import", "/years/2025"], "imported files")
        pg.evaluate("acbGo('/')")
        pg.set_viewport_size({"width": 1280, "height": 900})

        pg.evaluate("acbGo('/import')")
        pg.wait_for_selector("#dropzone")
        pg.set_input_files("#fileinput", files=[{"name": "notes.txt", "mimeType": "text/plain", "buffer": b"nothing here"}])
        pg.wait_for_selector(".upload-results", timeout=60_000)
        check("This kind of file can't be imported" in pg.inner_text(".upload-results") and pg.url.endswith("#/import")
              and pg.locator("#accept-btn").count() == 0,
              "a file that can't be imported: the upload box says why, no empty review")
        pg.screenshot(path=str(OUT / "browser-2c-upload-message.png"))
        rep = pg.locator(".upload-results >> text=Report this problem")
        if rep.get_attribute("href"):                         # the form has a field for the details
            details = rep.get_attribute("title")
        else:
            rep.click()
            details = pg.input_value("#report-dialog textarea")
            pg.click("#report-dialog >> text=Cancel")
        check("File type: TXT" in details and "(browser edition)" in details and "notes" not in details,
              "Report this problem: technical details only, no file name")
        pg.click(".upload-results >> text=Remove it")
        pg.wait_for_selector(".upload-results", state="detached", timeout=30_000)
        try:                                                  # (the page is still being refreshed)
            pg.wait_for_function("location.hash === '#/import' && document.querySelector('.filecheck') && !document.body.innerText.includes('notes.txt')",
                                 timeout=30_000)
        except Exception:
            pass                                              # the check below says what's wrong
        check(pg.url.endswith("#/import") and "notes.txt" not in pg.inner_text("body"),
              "Remove it: the file is gone, still on the Import page")

        pg.evaluate("acbGo('/transactions?view=rows')")
        pg.wait_for_selector("form.filters select[name=month]")
        pg.select_option("form.filters select[name=month]", "6")
        pg.click("form.filters button")
        pg.wait_for_function("location.hash.includes('month=6')", timeout=30_000)
        pg.wait_for_selector("form.filters")
        check("view=rows" in pg.url and pg.input_value("form.filters select[name=month]") == "6",
              "filtering the raw broker rows stays on the raw broker rows")
        pg.evaluate("acbGo('/transactions?view=rows')")
        pg.wait_for_selector("td >> text=Edit")
        pg.click("td >> text=Edit")
        pg.wait_for_function("document.querySelector('#txn-dialog').open && "
                             "document.querySelector('#txn-dialog input[name=date]').value !== ''", timeout=30_000)
        check(pg.inner_text("#txn-title") == "Edit transaction", "an imported transaction opens for editing")
        pg.click("#txn-dialog >> text=Cancel")

        pg.evaluate("acbGo('/opening?symbol=E2EX&date=2026-01-02')")
        pg.wait_for_selector("#opening-form")
        pg.fill("#opening-form [name=qty]", "10")
        pg.fill("#opening-form [name=value]", "1000")
        pg.click("#opening-form button.primary")
        pg.wait_for_selector("#whatif-form", timeout=60_000)
        step("opening-balance wizard saves and the dashboard shows the sale calculator")
        pg.select_option("#whatif-form [name=symbol]", "E2EX")
        pg.click("#whatif-change")
        pg.select_option("#whatif-form [name=currency]", "CAD")
        pg.click("#whatif-all")
        check(pg.input_value("#whatif-form [name=qty]") == "10" and pg.inner_text("#whatif-cur") == "C$",
              "what-if: sell all fills in the shares held")
        pg.fill("#whatif-form [name=qty]", "4")
        pg.fill("#whatif-form [name=price]", "150")
        pg.click("#whatif-form button.primary")
        pg.wait_for_selector("#whatif-result:not([hidden])", timeout=60_000)
        check("200.00" in pg.inner_text("#whatif-result"), "what-if sale: 4 × 150 − ACB 400 = gain 200")

        pg.evaluate("acbGo('/years/2025')")
        pg.wait_for_selector("text=Audit package")
        pg.click("button:has-text('Mark as filed')")
        pg.wait_for_selector("text=You'll be told if the numbers change", timeout=60_000)
        pg.evaluate("acbGo('/')")
        pg.wait_for_selector(".year-card", timeout=60_000)
        cards = pg.eval_on_selector_all(".year-card", "els => els.map(e => e.innerText.replace(/\\s+/g, ' '))")
        check(any(c.startswith("2025 Needs fixing Filed ") for c in cards),
              f"a filed year shows its date, and still its error (a sale without shares) {cards}")
        pg.evaluate("acbGo('/years/2025')")
        pg.wait_for_selector("text=Audit package")
        with pg.expect_download(timeout=60_000) as d:
            pg.click("a.btn:has-text('Excel workbook')")
        check(d.value.path().read_bytes()[:2] == b"PK", f"Excel export ({d.value.suggested_filename})")
        pg.evaluate("acbGo('/transactions?ev=sale')")
        pg.click("details.menu summary:has-text('Export')")
        with pg.expect_download(timeout=60_000) as d:
            pg.click("text=CSV (.csv)")
        lines = d.value.path().read_text(encoding="utf-8-sig").splitlines()
        check(len(lines) > 1 and all(",Sale," in x for x in lines[1:]), f"transactions export follows the filters ({d.value.suggested_filename})")
        pg.evaluate("acbGo('/settings')")
        pg.select_option("#province", "ON")
        check(pg.input_value("#marginal-rate") == "53.53%", "the tax rate follows the province")
        pg.evaluate("acbGo('/years/2025')")
        pg.wait_for_selector("text=Audit package")
        with pg.expect_popup(timeout=60_000):
            pg.click("a.btn:has-text('PDF summary')")
        step("PDF summary opens a printable page")
        pg.evaluate("acbGo('/settings')")
        pg.wait_for_selector("#backup")
        pg.click("#backup ~ .card >> text=Download encrypted backup")
        pg.fill(".pass-dialog [name=pass]", "e2e backup passphrase")
        pg.fill(".pass-dialog [name=pass2]", "e2e backup passphrase")
        with pg.expect_download(timeout=60_000) as d:
            pg.click(".pass-dialog .ok")
        backup = d.value.path()
        check(backup.read_bytes().startswith(b"ACB Tracker encrypted backup v1\n"), "encrypted backup download")
        pg.wait_for_timeout(1500)
        pg.screenshot(path=str(OUT / "browser-3-settings.png"))

        # passphrase lock: data stored encrypted, asked for at start
        pg.click("#lock-on")
        pg.fill(".pass-dialog [name=pass]", "e2e lock passphrase")
        pg.fill(".pass-dialog [name=pass2]", "e2e lock passphrase")
        pg.check(".pass-dialog [name=ack]")
        pg.click(".pass-dialog .ok")
        pg.wait_for_selector("#lock-off", timeout=120_000)
        dbs = pg.evaluate("indexedDB.databases().then(l => l.map(d => d.name))")
        check("/idb" not in dbs, "passphrase lock on: the unencrypted copy is deleted")
        pg.reload()
        pg.wait_for_selector("#unlock:not([hidden])", timeout=300_000)
        pg.fill("#unlock [name=pass]", "not the passphrase")
        pg.click("#unlock button")
        pg.wait_for_selector("text=That passphrase isn't right.", timeout=60_000)
        pg.fill("#unlock [name=pass]", "e2e lock passphrase")
        pg.click("#unlock button")
        pg.wait_for_selector(".sidebar", timeout=300_000)
        pg.evaluate("acbGo('/transactions?view=rows&symbol=E2EX')")
        pg.wait_for_selector("td >> text=E2EX", timeout=60_000)
        step("locked after a reload; wrong passphrase refused; right one opens the data")
        pg.evaluate("acbGo('/start')")
        pg.wait_for_selector("#step-lock", timeout=60_000)
        check(pg.locator("#step-lock.done").count() == 1
              and "Your data in this browser is encrypted" in pg.inner_text("#step-lock"),
              "quick start: the optional passphrase step is done while the lock is on")
        pg.evaluate("acbGo('/settings')")
        pg.wait_for_selector("#lock-off")
        pg.set_input_files("input[type=file][accept*=acbbackup]", str(backup))
        pg.fill(".pass-dialog [name=pass]", "e2e backup passphrase")
        pg.once("dialog", lambda dlg: dlg.accept())
        pg.click(".pass-dialog .ok")
        pg.wait_for_selector("text=Backup restored", timeout=60_000)
        step("encrypted backup restores")
        pg.wait_for_timeout(1500)
        pg.evaluate("acbGo('/settings')")
        pg.click("#lock-off")
        pg.fill(".pass-dialog [name=pass]", "e2e lock passphrase")
        pg.once("dialog", lambda dlg: dlg.accept())
        pg.click(".pass-dialog .ok")
        pg.wait_for_selector("#lock-on", timeout=120_000)
        pg.reload()
        pg.wait_for_selector(".sidebar", timeout=300_000)
        step("passphrase lock off: opens without asking")

        pg.click("#lock-on")                   # erase everything with the lock on: a true fresh start
        pg.fill(".pass-dialog [name=pass]", "e2e lock passphrase")
        pg.fill(".pass-dialog [name=pass2]", "e2e lock passphrase")
        pg.check(".pass-dialog [name=ack]")
        pg.click(".pass-dialog .ok")
        pg.wait_for_selector("#lock-off", timeout=120_000)
        pg.once("dialog", lambda dlg: dlg.accept())
        pg.fill("#reset-form [name=confirm]", "ERASE")
        pg.click("#reset-form button")
        pg.wait_for_selector("text=Welcome to ACB Tracker", timeout=300_000)
        check(not pg.is_visible("#unlock:not([hidden])"), "erase all: no passphrase asked afterwards")
        pg.click("text=Start the quick start guide")
        pg.wait_for_selector(".qs-progress", timeout=60_000)
        check("0 of 7 done" in pg.inner_text(".qs-progress"), "erase all: quick start begins again at step 1")

        idx = site / "index.html"                 # a newer version published while the tab is open
        idx.write_text(re.sub(r'ACB_VERSION = "[0-9a-f]+"', 'ACB_VERSION = "abcdef1234"', idx.read_text()))
        pg.evaluate("acbCheckVersion(true)")
        pg.wait_for_selector("#update-banner", timeout=30_000)
        pg.click("#update-banner button")
        pg.wait_for_function("window.ACB_VERSION === 'abcdef1234'", timeout=300_000)
        pg.wait_for_selector(".sidebar", timeout=300_000)
        check(not pg.is_visible("#update-banner"), "a newer version: banner, Reload loads it")

        # right after an update: an old script or an old app is never mixed with the new page
        old = b.new_context().new_page()
        served = {"app.js": 0, "acb.zip": 0}
        def first_time_old(route):
            name = "acb.zip" if "acb.zip" in route.request.url else "app.js"
            served[name] += 1
            return route.fulfill(status=200, content_type="text/javascript", body="var old = 1;") if served[name] == 1 else route.continue_()
        old.route(re.compile(r"/(app\.js|acb\.zip)"), first_time_old)
        old.goto(pg.url.split("#")[0])
        old.wait_for_selector("text=Welcome to ACB Tracker", timeout=300_000)
        check(served["app.js"] > 1 and served["acb.zip"] > 1, "an old script or app is noticed and fetched again")
        old.unroute_all()
        old.route(re.compile(r"/acb\.zip"), lambda route: route.fulfill(status=200, body="old"))
        old.reload()
        old.wait_for_selector("text=ACB Tracker is being updated", timeout=300_000)
        check(old.locator(".sidebar").count() == 0, "if it's still old, the app says to wait instead of starting")
        old.context.close()

        check(not outside, "no request to any outside site" + (f": {outside}" if outside else ""))
        check(not errors, "no browser errors or blocked content" + (f": {errors}" if errors else ""))
    finally:
        b.close()
        httpd.shutdown()
        shutil.rmtree(site.parent, ignore_errors=True)


# ------------------------------------------------------------------------------------- server edition
def server_edition(p) -> None:
    print("Server edition", flush=True)
    port, password = free_port(), "e2e-pass-phrase-123"
    data = Path(tempfile.mkdtemp()) / "demo"
    env = {**os.environ, "ACB_PASSWORD": password}
    srv = subprocess.Popen([sys.executable, "-m", "acb.web", "--demo", "--data", str(data), "--port", str(port)],
                           cwd=ROOT, env=env, stdout=subprocess.PIPE, stderr=subprocess.STDOUT)
    base = f"http://127.0.0.1:{port}"
    errors = []
    try:
        for _ in range(120):
            try:
                urllib.request.urlopen(base + "/", timeout=1)
            except urllib.error.HTTPError:
                break                            # 401: up and asking for the password
            except Exception:
                time.sleep(0.5)
        b = launch(p)
        try:
            ctx = b.new_context(http_credentials={"username": "me", "password": password})
            pg = ctx.new_page()
            watch_errors(pg, errors)
            pg.goto(base + "/transactions")
            check("ACB Tracker" in pg.title(), "log in with the password")
            pg.click("button:has-text('Add transaction')")
            pg.fill("#txn-dialog input[name=date]", "2026-12-01")
            pg.select_option("#txn-dialog select[name=kind]", "BUY")
            pg.fill("#txn-dialog input[name=symbol]", "E2ETEST")
            pg.fill("#txn-dialog input[name=qty]", "3")
            pg.fill("#txn-dialog input[name=price]", "10")
            pg.click("#txn-dialog button[type=submit]")
            pg.wait_for_timeout(1500)
            pg.goto(base + "/transactions?view=rows&symbol=E2ETEST")
            check(pg.locator("td", has_text="E2ETEST").count() > 0, "saving through the app's own form works")

            other = ctx.new_page()
            other.goto("about:blank")
            other.evaluate("""async (url) => { try { await fetch(url, {method: 'POST', mode: 'no-cors',
                credentials: 'include', headers: {'content-type': 'text/plain'},
                body: JSON.stringify({row: {date: '2026-12-02', kind: 'BUY', symbol: 'EVIL', qty: '1', price: '1'}})});
                } catch (e) {} }""", base + "/api/txns")
            pg.goto(base + "/transactions?view=rows&symbol=EVIL")
            check(pg.locator("td", has_text="EVIL").count() == 0, "a change sent by another page is refused")
            h = pg.goto(base + "/").headers
            check(h.get("x-frame-options") == "DENY" and "content-security-policy" in h
                  and h.get("cache-control") == "no-store", "protective headers present")
            pg.screenshot(path=str(OUT / "server-1-dashboard.png"))
            check(not errors, "no browser errors" + (f": {errors}" if errors else ""))
        finally:
            b.close()
    finally:
        srv.terminate()
        srv.wait(timeout=10)
        shutil.rmtree(data.parent, ignore_errors=True)


if __name__ == "__main__":
    with sync_playwright() as p:
        try:
            browser_edition(p)
            server_edition(p)
        except AssertionError as e:
            print(f"  ✗ FAILED: {e}", flush=True)
            sys.exit(1)
        except Exception:
            print("  ✗ stopped. Last page events:\n    " + "\n    ".join(TRAIL[-70:]), flush=True)
            raise
    print("All end-to-end checks passed.")
