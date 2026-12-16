"""DRIP on/off per security, with dated changes."""
import json
from datetime import date
from decimal import Decimal as D

import pytest
from fastapi.testclient import TestClient

from acb import drip
from acb.fx import FixedFx
from acb.models import Kind, Txn
from acb.web.app import create_app


def div(d, amt="10"):
    return Txn(date.fromisoformat(d), Kind.DIVIDEND, "BNK", amount=D(amt), currency="CAD")


def reinv(d, qty="0.1"):
    return Txn(date.fromisoformat(d), Kind.DRIP, "BNK", qty=D(qty), price=D("100"), currency="CAD")


# Reinvested in 2022-2023, stopped in 2024, restarted in 2025.
HISTORY = [div("2022-03-01"), reinv("2022-03-03"), div("2023-03-01"), reinv("2023-03-01"),
           div("2024-03-01"), div("2024-09-01"), div("2025-03-01"), reinv("2025-03-05")]


def test_state_follows_each_dated_change():
    plan = [{"from": "2022-01-01", "on": True}, {"from": "2024-01-01", "on": False}, {"from": "2025-01-01", "on": True}]
    assert drip.state_on(plan, date(2021, 6, 1)) is None
    assert drip.state_on(plan, date(2023, 6, 1)) is True
    assert drip.state_on(plan, date(2024, 1, 1)) is False
    assert drip.state_on(plan, date(2026, 1, 1)) is True


def test_normalize_drops_repeats_and_keeps_one_change_per_day():
    plan = drip.normalize([{"from": "2024-01-01", "on": True}, {"from": "2023-01-01", "on": True},
                           {"from": "2025-01-01", "on": False}, {"from": "2025-01-01", "on": True}])
    assert plan == [{"from": "2023-01-01", "on": True}]


def test_infer_finds_stop_and_restart():
    assert drip.infer(HISTORY, "BNK") == [{"from": "2022-03-01", "on": True}, {"from": "2024-03-01", "on": False},
                                          {"from": "2025-03-01", "on": True}]


def test_mismatches_against_the_plan():
    always_on = [{"from": "2022-01-01", "on": True}]
    found = drip.mismatches(HISTORY, "BNK", always_on, date(2026, 1, 1))
    assert [t.date.isoformat() for t in found["missing"]] == ["2024-03-01", "2024-09-01"] and not found["unexpected"]
    off_since_2024 = [{"from": "2022-01-01", "on": True}, {"from": "2024-01-01", "on": False}]
    found = drip.mismatches(HISTORY, "BNK", off_since_2024, date(2026, 1, 1))
    assert not found["missing"] and [t.date.isoformat() for t in found["unexpected"]] == ["2025-03-05"]
    right = drip.infer(HISTORY, "BNK")
    assert drip.mismatches(HISTORY, "BNK", right, date(2026, 1, 1)) == {"missing": [], "unexpected": []}
    # a dividend paid days ago may still be reinvested: not flagged yet
    assert not drip.mismatches([div("2026-01-01")], "BNK", always_on, date(2026, 1, 5))["missing"]


@pytest.fixture
def client(tmp_path):
    return TestClient(create_app(tmp_path / "data", fx=FixedFx("1.35")), headers={"x-acb": "1"}), tmp_path / "data"


def add(c, row):
    assert c.post("/api/txns", json={"row": {"symbol": "BNK", "currency": "CAD", **row}, "reason": "t"}).status_code == 200


def test_settings_record_changes_health_check_and_whatif(client):
    c, data = client
    add(c, {"date": "2022-01-10", "kind": "BUY", "qty": "100", "price": "100"})
    add(c, {"date": "2022-03-01", "kind": "DIVIDEND", "amount": "100"})
    add(c, {"date": "2022-03-01", "kind": "DRIP", "qty": "1", "price": "100"})
    add(c, {"date": "2024-03-01", "kind": "DIVIDEND", "amount": "100"})
    page = c.get("/settings").text
    assert 'id="drip"' in page and "Your imported history shows" in page and "off from 2024-03-01" in page

    # plan says on since 2022 and never stopped: the cash dividend of 2024 is flagged, with a one-click fix
    assert c.post("/api/drip/bnk", json={"on": True, "from": "2022-01-01"}).status_code == 200
    home = c.get("/").text
    assert "BNK: 1 dividend(s) paid while DRIP was on, but not reinvested" in home
    assert "DRIP was off from 2024-03-01" in home and "data-body=" in home
    assert c.post("/api/drip/BNK", json={"on": False, "from": "2024-03-01"}).status_code == 200
    assert "while DRIP was on" not in c.get("/").text
    plans = json.loads((data / "drip.json").read_text())
    assert plans["BNK"] == [{"from": "2022-01-01", "on": True}, {"from": "2024-03-01", "on": False}]

    # restarted: a reinvestment while the plan says off is flagged until the restart is recorded
    add(c, {"date": "2025-06-01", "kind": "DRIP", "qty": "1", "price": "120"})
    assert "BNK: 1 reinvested dividend(s) while DRIP was off" in c.get("/").text
    c.post("/api/drip/BNK", json={"on": True, "from": "2025-06-01"})
    assert "while DRIP was off" not in c.get("/").text

    # DRIP on today: a loss sale warns that reinvested dividends would deny part of it
    r = c.post("/api/whatif", json={"symbol": "BNK", "qty": "10", "price": "50", "currency": "CAD"}).json()
    assert any("DRIP is on for BNK" in n["text"] for n in r["notes"])
    c.post("/api/drip/BNK", json={"on": False, "from": date.today().isoformat()})
    r = c.post("/api/whatif", json={"symbol": "BNK", "qty": "10", "price": "50", "currency": "CAD"}).json()
    assert not any("DRIP is on" in n["text"] for n in r["notes"])

    # remove one change; bad dates are refused; every change is in the change log
    plan = json.loads((data / "drip.json").read_text())["BNK"]
    assert c.post("/api/drip/BNK/replace", json={"changes": plan[:-1]}).status_code == 200
    assert len(json.loads((data / "drip.json").read_text())["BNK"]) == len(plan) - 1
    assert c.post("/api/drip/BNK", json={"on": True, "from": "soon"}).status_code == 400
    assert "BNK DRIP:" in c.get("/history").text
    assert "drip.json" in __import__("zipfile").ZipFile(__import__("io").BytesIO(c.get("/backup.zip").content)).namelist()
