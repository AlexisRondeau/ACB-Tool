"""Screenshot the DEMO app for the README / presentations (fictional data only).

    python3 -m acb.web --demo --port 8766      # in another terminal
    python3 scripts/demo_screenshots.py [http://localhost:8766]
"""
import sys
from pathlib import Path

from playwright.sync_api import sync_playwright

BASE = sys.argv[1] if len(sys.argv) > 1 else "http://localhost:8766"
OUT = Path(__file__).resolve().parents[1] / "docs" / "screenshots"
OUT.mkdir(parents=True, exist_ok=True)
PAGES = [("1-dashboard", "/", False), ("2-tax-year", "/years/2025", True), ("3-transactions", "/transactions?year=2025", False),
         ("4-ledger", "/ledger/ACMX", False), ("5-import", "/import", False), ("6-documents", "/documents", False)]

with sync_playwright() as p:
    b = p.chromium.launch(executable_path="/usr/bin/chromium", args=["--no-sandbox", "--disable-gpu", "--disable-dev-shm-usage"])
    pg = b.new_page(viewport={"width": 1300, "height": 900})
    pg.goto(BASE + "/")
    if "DEMO MODE" not in pg.content():
        sys.exit("Refusing: the app at this address is not running in --demo mode (real data could be captured).")
    for name, url, full in PAGES:
        pg.goto(BASE + url)
        pg.wait_for_timeout(400)
        if name == "1-dashboard":
            box = pg.locator("[data-chart=acb_per_share] svg").first.bounding_box()
            pg.mouse.move(box["x"] + box["width"] * 0.75, box["y"] + 90)
            pg.wait_for_timeout(200)
        pg.screenshot(path=str(OUT / f"{name}.png"), full_page=full)
    pg.goto(BASE + "/transactions")
    pg.click("text=+ Add transaction")
    pg.select_option("#txn-dialog select[name=kind]", "ESPP")
    pg.wait_for_timeout(200)
    pg.screenshot(path=str(OUT / "7-add-transaction.png"))
    pg.emulate_media(color_scheme="dark")
    pg.goto(BASE + "/")
    pg.wait_for_timeout(400)
    pg.screenshot(path=str(OUT / "8-dashboard-dark.png"))
    b.close()
print(f"Screenshots written to {OUT}")
