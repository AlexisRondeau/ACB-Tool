"""Screenshot the DEMO app for the README / presentations (fictional data only).

    python3 -m acb.web --demo --port 8766      # in another terminal
    python3 scripts/demo_screenshots.py [http://localhost:8766]

Uses Playwright's own Chromium (python -m playwright install chromium), or the one named in CHROMIUM.
"""
import os
import sys
from pathlib import Path

from PIL import Image
from playwright.sync_api import sync_playwright

BASE = sys.argv[1] if len(sys.argv) > 1 else "http://localhost:8766"
OUT = Path(__file__).resolve().parents[1] / "docs" / "screenshots"
OUT.mkdir(parents=True, exist_ok=True)
PAGES = [("1-dashboard", "/"), ("2-quick-start", "/start"), ("3-import", "/import"), ("4-transactions", "/transactions?year=2025"),
         ("5-tax-year", "/years/2025"), ("6-ledger", "/ledger/ACMX"), ("7-what-if", "/")]


def shoot(what, name: str) -> None:                       # what: the page, or one part of it
    path = OUT / f"{name}.png"
    what.screenshot(path=str(path))
    Image.open(path).convert("RGB").quantize(256).save(path, optimize=True)      # about a third of the size


with sync_playwright() as p:
    b = p.chromium.launch(executable_path=os.environ.get("CHROMIUM"))
    pg = b.new_page(viewport={"width": 1440, "height": 900}, device_scale_factor=2)
    pg.goto(BASE + "/")
    if "DEMO MODE" not in pg.content():
        sys.exit("Refusing: the app at this address is not running in --demo mode (real data could be captured).")
    for name, url in PAGES:
        pg.goto(BASE + url)
        if name == "7-what-if":
            pg.fill("#whatif-form [name=qty]", "100")
            pg.fill("#whatif-form [name=price]", "300")
            pg.click("#whatif-form button.primary")
        pg.wait_for_timeout(600)
        shoot(pg.locator("#whatif-form") if name == "7-what-if" else pg, name)
    pg.emulate_media(color_scheme="dark")
    pg.goto(BASE + "/")
    pg.wait_for_timeout(600)
    shoot(pg, "8-dashboard-dark")
    b.close()
print(f"Screenshots written to {OUT}")
