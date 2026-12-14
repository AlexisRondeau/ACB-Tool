"""The browser edition's entry point (acb.browser), exercised in plain Python with a fixed FX rate.

The same module runs inside Pyodide in the browser; here we check it routes requests to the app,
keeps "mine" and "demo" data apart, and that backups round-trip."""
import asyncio
import json
from pathlib import Path

import pytest

import acb.browser as browser
import acb.web.app as appmod
from acb.fx import FixedFx

FIX = Path(__file__).parent / "fixtures"


@pytest.fixture
def b(tmp_path, monkeypatch):
    monkeypatch.setattr(browser, "ROOT", tmp_path)
    monkeypatch.setattr(browser, "_apps", {})
    orig = appmod.create_app
    monkeypatch.setattr(appmod, "create_app", lambda root, browser=False, **k: orig(root, fx=FixedFx("1.38"), browser=browser))
    browser.init()
    return browser


def req(b, method, url, body=None, headers=None):
    return asyncio.run(b.handle(method, url, body, headers))


def test_welcome_import_export_backup_restore(b, tmp_path):
    s, _, body = req(b, "GET", "/")
    assert s == 200 and b"Welcome to ACB Tracker" in body
    s, _, body = req(b, "POST", "/api/upload", (FIX / "EquityAwardsCenter_Transactions_20260101000000.csv").read_bytes(),
                     {"x-filename": "eac.csv"})
    iid = json.loads(body)["id"]
    rec = json.loads((tmp_path / "mine" / "staging" / f"{iid}.json").read_text())
    rows = [{**r["row"], "_status": r["status"]} for r in rec["rows"] if r["include"]]
    s, _, body = req(b, "POST", f"/api/import/{iid}/accept", json.dumps({"rows": rows}).encode(),
                     {"content-type": "application/json"})
    assert json.loads(body)["added"] == len(rows)
    s, h, body = req(b, "GET", "/export/2025.pdf")      # no PDF engine in the browser: printable page
    assert s == 200 and dict(h)["content-type"].startswith("text/html") and b"window.print" in body
    s, _, z = req(b, "GET", "/backup.zip")
    assert z[:2] == b"PK"
    s, _, body = req(b, "POST", "/api/restore", z)
    assert json.loads(body)["transactions"] == len(rows)
    s, _, body = req(b, "POST", "/api/restore", b"not a zip")
    assert s == 400


def test_demo_is_separate_from_my_data(b, tmp_path):
    b.set_mode("demo")
    s, _, body = req(b, "GET", "/")
    assert b"DEMO MODE" in body and b"Leave demo" in body
    b.set_mode("mine")
    s, _, body = req(b, "GET", "/")
    assert b"Welcome to ACB Tracker" in body
    assert (tmp_path / "mode.txt").read_text() == "mine"


def test_edit_a_transaction_whose_id_is_url_encoded(b):
    """Ids like manual:abc are sent as manual%3Aabc: the browser bridge must decode them like a web server."""
    from urllib.parse import quote
    js = {"content-type": "application/json"}
    row = {"date": "2022-06-16", "kind": "OPENING", "symbol": "ZZZ", "qty": "500", "price": "142", "currency": "USD"}
    s, _, body = req(b, "POST", "/api/txns", json.dumps({"row": row}).encode(), js)
    src = json.loads(body)["source"]
    s, _, body = req(b, "GET", "/api/txns/" + quote(src, safe=""))
    assert s == 200 and json.loads(body)["row"]["qty"] == "500"
    s, _, _ = req(b, "PUT", "/api/txns/" + quote(src, safe=""),
                  json.dumps({"row": {**row, "qty": "400"}, "reason": "fix"}).encode(), js)
    assert s == 200
    s, _, body = req(b, "GET", "/transactions")
    assert "400 shares, total ACB US$56,800.00".encode() in body
