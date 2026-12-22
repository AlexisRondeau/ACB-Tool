"""Marking a tax year as filed, and its messages as reviewed. Made-up holdings."""
import json
from datetime import date

import pytest
from fastapi.testclient import TestClient

from acb.fx import FixedFx
from acb.web import services
from acb.web.app import create_app
from acb.web.store import Store

FX = FixedFx("1.35")


@pytest.fixture
def app(tmp_path):
    st = Store(tmp_path / "d")
    row = lambda day, kind, qty, price, **k: st.add({"date": day, "kind": kind, "symbol": "ACME", "qty": str(qty),
                                                     "price": str(price), "currency": "CAD", **k})
    row("2022-03-01", "BUY", 100, 10)
    row("2025-03-03", "SELL", 10, 30)
    c = TestClient(create_app(str(tmp_path / "d"), fx=FX), headers={"x-acb": "1"}, base_url="http://127.0.0.1")
    return c, st, row


def card(c, year):
    html = c.get("/").text
    return html.split(f'href="/years/{year}">{year}</a>')[1].split('class="card year-card"')[0]


def file(c, year=2025, **k):
    return c.post(f"/api/years/{year}", json={"status": "Filed", **k})


def test_filed_year_is_green_and_keeps_its_date(app):
    c, st, _ = app
    assert "Mark as filed" in c.get("/years/2025").text
    assert file(c, filed_on="2026-04-28").status_code == 200
    assert "Filed Apr 28, 2026" in " ".join(card(c, 2025).split()) and "To review" not in card(c, 2025)
    assert st.years()["2025"]["filed"]["gain"] == "200.00"
    page = c.get("/years/2025").text
    assert "Mark as filed" not in page and "be told if the numbers change" in page


def test_a_later_change_is_reported_until_kept(app):
    c, st, row = app
    file(c)
    row("2025-05-05", "SELL", 10, 40)
    text = card(c, 2025)
    assert "Changed since filed" in text and "Filed: C$200.00" in text and "Now: C$500.00" in text
    page = c.get("/years/2025").text
    assert 'id="filed-changes"' in page and "Proceeds" in page
    c.post("/api/years/2025", json={"status": "Filed", "notes": "hello"})        # saving notes doesn't hide it
    assert "Changed since filed" in card(c, 2025)
    assert c.post("/api/years/2025/keep", json={}).status_code == 200
    assert "Changed since filed" not in card(c, 2025) and st.years()["2025"]["notes"] == "hello"


def test_a_purchase_after_the_sales_changes_nothing(app):
    c, _, row = app
    file(c)
    row("2026-02-02", "BUY", 5, 50)
    assert "Changed since filed" not in card(c, 2025)


def test_changed_dividends_are_reported(app):
    c, st, _ = app
    file(c)
    st.add({"date": "2025-06-01", "kind": "DIVIDEND", "symbol": "ACME", "amount": "25", "currency": "CAD"})
    assert "Changed since filed" in card(c, 2025) and "Dividends" in card(c, 2025)


def test_an_error_still_shows_on_a_filed_year(app):
    c, _, row = app
    file(c)
    row("2025-07-07", "SELL", 500, 40)
    assert "Needs fixing" in card(c, 2025)


def test_wrong_requests(app):
    c, _, _ = app
    assert c.post("/api/years/2025/keep", json={}).status_code == 400
    assert file(c, filed_on="2999-01-01").status_code == 400
    assert file(c, filed_on="2024-01-01").status_code == 400
    assert c.post("/api/years/2025/review", json={"key": "nope"}).status_code == 400


def test_back_to_in_progress_forgets_the_filed_numbers(app):
    c, st, _ = app
    file(c)
    c.post("/api/years/2025", json={"status": "In progress"})
    assert "filed" not in st.years()["2025"]


def test_old_statuses_and_filed_years_without_numbers(app):
    c, st, _ = app
    (st.root / "years.json").write_text(json.dumps({"2025": {"status": "Sent to accountant", "notes": "x"},
                                                    "2022": {"status": "Filed", "notes": ""}}))
    assert st.years()["2025"]["status"] == "In progress"
    assert "Tell me if the numbers change" in c.get("/years/2022").text
    c.post("/api/years/2022/keep", json={})
    assert st.years()["2022"]["filed"]["gain"] == "0.00"


def test_a_message_can_be_reviewed_and_comes_back_when_it_changes(app):
    c, st, _ = app
    items = lambda: services.checklist(st, services.snapshot(st, FX), 2025)
    div = lambda day: st.add({"date": day, "kind": "DIVIDEND", "symbol": "ACME", "amount": "5", "currency": "CAD"})
    st.set_drip("ACME", True, "2025-01-01")             # a dividend that isn't reinvested is then a warning
    div("2025-06-01")
    warn = [i for i in items() if i["level"] == "warn"]
    assert warn, items()
    assert "Mark as reviewed" in c.get("/years/2025").text
    for i in warn:
        assert c.post("/api/years/2025/review", json={"key": i["key"]}).status_code == 200
    assert services.year_level(items()) == "ok" and "No issues" in card(c, 2025)
    assert "Undo" in c.get("/years/2025").text
    c.post("/api/years/2025/review", json={"key": warn[0]["key"], "undo": True})
    assert services.year_level(items()) == "warn"
    c.post("/api/years/2025/review", json={"key": warn[0]["key"]})
    div("2025-09-01")
    assert services.year_level(items()) == "warn"


def test_empty_years(app):
    c, st, row = app
    assert "Nothing to report" in card(c, 2022) and "Nothing to report" not in card(c, 2025)
    st.add({"date": "2024-03-01", "kind": "VEST", "symbol": "BIGC", "qty": "1000", "price": "200", "currency": "USD"})
    assert "form T1135 is probably required" in card(c, 2024)
