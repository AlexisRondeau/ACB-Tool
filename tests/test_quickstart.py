"""Quick start guide: steps tick themselves off from the data; the import page shows the chosen brokers' files."""
import json
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from acb.fx import FixedFx
from acb.web import quickstart, services
from acb.web.app import create_app
from acb.web.store import Store

FIX = Path(__file__).parent / "fixtures"
EAC = FIX / "EquityAwardsCenter_Transactions_20260101000000.csv"
BRK = FIX / "Individual_XXX999_Transactions_20260101-000000.csv"


@pytest.fixture
def client(tmp_path):
    return TestClient(create_app(tmp_path / "data", fx=FixedFx("1.35")), headers={"x-acb": "1"}), tmp_path / "data"


def snap(data):
    return services.snapshot(Store(data), FixedFx("1.35"))


def steps(data):
    return {s["key"]: s["done"] for s in quickstart.status(Store(data), snap(data))["steps"]}


def import_accept(c, path):
    r = c.post("/api/upload", content=path.read_bytes(), headers={"x-filename": path.name})
    iid = r.json()["id"]
    return iid


def accept(c, data, iid):
    rec = json.loads((data / "staging" / f"{iid}.json").read_text())
    rows = [r["row"] for r in rec["rows"] if r["include"]]
    assert c.post(f"/api/import/{iid}/accept", json={"rows": rows}).status_code == 200


def test_guide_ticks_steps_off_as_the_data_comes_in(client):
    c, data = client
    page = c.get("/start").text
    assert "Quick start" in page and "0 of 6 done" in page and 'name="broker" value="schwab"' in page
    assert c.post("/api/quickstart", json={"brokers": ["nope"]}).status_code == 400
    assert c.post("/api/quickstart", json={"brokers": ["fidelity", "schwab"]}).json()["brokers"] == ["schwab", "fidelity"]
    assert json.loads((data / "quickstart.json").read_text())["brokers"] == ["schwab", "fidelity"]
    page = c.get("/start").text
    assert "1 of 6 done" in page and "Equity Award Center transaction history" in page and "not imported yet" in page

    # Schwab's two files: waiting for review, then added. Fidelity still missing, so the files step stays open.
    iid = import_accept(c, EAC)
    page = c.get("/start").text
    assert "waiting for review" in page and f'href="/import/{iid}?from=start"' in page
    accept(c, data, iid)
    accept(c, data, import_accept(c, BRK))
    s = steps(data)
    assert s["review"] and not s["files"] and not s["check"] and not s["backup"]
    c.post("/api/quickstart", json={"brokers": ["schwab"]})
    assert steps(data)["files"]

    # share count matches the broker -> remembered; a different count does not tick it
    sn = snap(data)
    held = {s: r.shares for s, r in sn.results.items() if r.shares}
    for sym, n in held.items():
        c.get(f"/holdings/{sym}", params={"broker": str(n + 1)})
    assert not steps(data)["check"]
    for sym, n in held.items():
        c.get(f"/holdings/{sym}", params={"broker": str(n)})
    assert steps(data)["check"]
    assert any(e["action"] == "broker.check" for e in Store(data).audit())

    # DRIP: every dividend payer needs an on/off choice
    payers = sorted({t.symbol for t in sn.txns if t.kind.value in ("DIVIDEND", "DRIP")})
    for sym in payers:
        c.post(f"/api/drip/{sym}", json={"on": False, "from": "2020-01-01"})
    assert steps(data)["drip"]

    assert c.get("/backup.zip").status_code == 200
    assert all(steps(data).values())
    assert "All set" in c.get("/start").text and "6 of 6 done" in c.get("/start").text


def test_import_page_has_broker_tabs_and_the_files_still_missing(client):
    c, _ = client
    page = c.get("/import").text
    assert 'data-tabs="broker"' in page and 'data-tab="fidelity"' in page and 'data-panel="etrade"' in page
    assert "Not sure which files you need?" in page and 'href="/start"' in page
    c.post("/api/quickstart", json={"brokers": ["fidelity"]})
    page = c.get("/import").text
    assert 'data-tab="fidelity" aria-selected="true"' in page and "Custom transaction summary (PDF)" in page
    assert 'data-tab="schwab" aria-selected="true"' in c.get("/import?broker=schwab").text


def test_welcome_screen_and_menu_lead_to_the_guide(client):
    c, _ = client
    home = c.get("/").text
    assert "Start the quick start guide" in home and 'class="card qs-cta" href="/start"' in home
    assert '<a href="/start"' in home and ">Quick start</span>" in home


def test_side_menu_shows_steps_left_until_the_guide_is_done(tmp_path):
    import re
    from fastapi.testclient import TestClient
    from acb.web.app import create_app
    from acb.fx import FixedFx
    c = TestClient(create_app(tmp_path / "data", fx=FixedFx("1.35")), headers={"x-acb": "1"})
    left = lambda url: re.search(r'class="badge qs-left" title="(\d) of 6 steps left"', c.get(url).text)
    assert left("/").group(1) == "6" and left("/settings").group(1) == "6"
    assert c.post("/api/quickstart", json={"brokers": ["other"]}).status_code == 200
    assert left("/transactions").group(1) == "5" and left("/start").group(1) == "5"   # cache follows the change


def test_etrade_lists_release_confirmations_only_for_releases_without_a_value(tmp_path):
    from datetime import date
    from decimal import Decimal
    from acb.importers import etrade
    from acb.models import Kind, Txn
    from acb.web import quickstart
    from acb.web.store import Store
    st = Store(tmp_path / "d")
    labels = lambda: [f["label"] for f in quickstart.files(st, ["etrade"])[0]["files"]]
    assert not any("Release confirmation" in l for l in labels())
    st._save([Txn(date=date(2022, 2, 1), kind=Kind.VEST, symbol="VMW", qty=Decimal(9), currency="USD", source="x",
                  note=f"E*TRADE RSU release; {etrade.RELEASE_FMV_NOTE} (on the release confirmation)")])
    assert "Release confirmation (PDF) for the 1 RSU release without a value" in labels()


def test_step_4_can_be_skipped_and_asks_again_for_a_new_security(tmp_path):
    from fastapi.testclient import TestClient
    from acb.web.app import create_app
    from acb.fx import FixedFx
    from acb.web import quickstart, services
    from acb.web.store import Store
    c = TestClient(create_app(tmp_path / "data", fx=FixedFx("1.35")), headers={"x-acb": "1"})
    add = lambda sym: c.post("/api/txns", json={"row": {"date": "2025-01-10", "kind": "BUY", "symbol": sym, "qty": "10",
                                                        "price": "5", "currency": "CAD"}})
    add("AAA")
    st = Store(tmp_path / "data")
    check = lambda: quickstart.status(st, services.snapshot(st, FixedFx("1.35")))["by"]["check"]
    assert not check()["done"] and 'data-qs-skip="1"' in c.get("/start").text
    assert c.post("/api/quickstart", json={"skip_check": True}).status_code == 200
    s = check()
    assert s["done"] and s["skipped"]
    page = c.get("/start").text
    assert "Skipped</span>" in page and 'data-qs-skip="0"' in page
    add("BBB")                                                          # a new security: the step asks again
    s = check()
    assert not s["done"] and s["asks_again"] and "A new security appeared" in " ".join(c.get("/start").text.split())
    c.post("/api/quickstart", json={"skip_check": False})               # undo
    assert not check()["skipped"]


def test_browser_edition_suggests_the_passphrase_lock_as_an_optional_step(tmp_path):
    server = TestClient(create_app(tmp_path / "srv", fx=FixedFx("1.35")), headers={"x-acb": "1"})
    assert "Protect your data" not in server.get("/start").text           # the local server has its own password
    app = create_app(tmp_path / "web", fx=FixedFx("1.35"), browser=True)
    off = TestClient(app, headers={"x-acb-lock": "off"})
    html = off.get("/start").text
    assert "Protect your data with a passphrase (optional)" in html and "Seven steps" in html
    assert 'href="/settings#lock"' in html and 'data-qs-step="lock"' in html
    left = lambda h: int(h.split('class="badge qs-left"')[1].split(">")[1].split("<")[0])
    before = left(html)
    assert off.post("/api/quickstart", json={"skip_lock": True}).json() == {"ok": True}
    html = off.get("/start").text
    assert "Skipped on" in html and left(html) == before - 1
    off.post("/api/quickstart", json={"skip_lock": False})
    on = TestClient(app, headers={"x-acb-lock": "on"})
    html = on.get("/start").text
    assert "Your data in this browser is encrypted" in html and left(html) == before - 1


def test_broker_procedures_start_closed(client):
    import re
    c, _ = client
    c.post("/api/quickstart", json={"brokers": ["schwab", "questrade"]})
    start = c.get("/start").text
    assert '<details class="howto qs-howto">' in start and "qs-howto\" open" not in start
    assert re.search(r"0 of\s+2 files imported", start) and re.search(r"0 of\s+1 file imported", start)
    assert '<details class="card howto" id="howto">' in c.get("/import").text          # closed
    assert '<details class="card howto" id="howto" open>' in c.get("/import?broker=etrade").text   # a link to a broker
