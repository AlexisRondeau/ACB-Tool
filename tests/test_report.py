""""Report this problem": technical facts for the feedback form, and nothing from the person's data (all made up here)."""
import json

import pytest
from fastapi.testclient import TestClient

from acb import version
from acb.fx import FixedFx
from acb.web import report, services
from acb.web import store as store_mod
from acb.web.app import create_app

SECRET = "Jane Tester 4,321.99 000-12345"


@pytest.fixture
def web(tmp_path, monkeypatch):
    monkeypatch.setattr(report, "SHOW_ERRORS", True)
    return TestClient(create_app(tmp_path / "d", fx=FixedFx("1.35")), headers={"x-acb": "1"}, raise_server_exceptions=True)


def upload(web, name, data=b"a,b\n1,2\n"):
    return web.post("/api/upload", content=data, headers={"x-filename": name}).json()


def broken(*a, **k):
    raise RuntimeError(SECRET)


def test_a_page_that_fails_says_so_and_can_be_reported(web, monkeypatch):
    monkeypatch.setattr(services, "snapshot", broken)
    r = web.get("/ledger/SECRETCORP")
    assert r.status_code == 500 and "Something went wrong" in r.text and "Content-Security-Policy" in r.headers
    assert 'data-report="App error"' in r.text and "RuntimeError in app.py:" in r.text and 'data-page="/ledger"' in r.text
    assert SECRET not in r.text and "SECRETCORP" not in r.text
    monkeypatch.undo()
    assert web.get("/").status_code == 200


def test_a_button_that_fails_gets_an_answer(web, monkeypatch):
    monkeypatch.setattr(store_mod.Store, "add", broken)
    r = web.post("/api/txns", json={"row": {"date": "2025-01-02", "kind": "BUY", "symbol": "ACME", "qty": "1", "price": "1", "currency": "USD"}})
    assert r.status_code == 500 and r.json()["report"].startswith("RuntimeError in app.py:") and SECRET not in r.text
    assert "check before you try again" in r.json()["error"]


def test_a_file_of_an_unknown_kind(web):
    j = upload(web, f"{SECRET}.csv")
    assert j["kind"] == "unrecognised" and j["report"] == {"file": "CSV", "format": "not recognized", "error": ""}
    assert upload(web, "statement.Jane-Tester", b"other")["report"]["file"] == "other"


def test_a_damaged_file_says_where_reading_it_failed(web, monkeypatch):
    def fail(path):
        raise ValueError(SECRET)
    monkeypatch.setattr(store_mod.pdf_text, "extract_text", fail)
    j = upload(web, "x.pdf", b"%PDF-1.4 x")
    assert j["kind"] == "unreadable" and j["report"]["file"] == "PDF" and SECRET not in json.dumps(j["report"])
    assert j["report"]["error"].startswith("ValueError in store.py:") and "(stage)" in j["report"]["error"]


def test_a_scan_or_a_picture_is_not_a_problem_to_report(web, monkeypatch):
    monkeypatch.setattr(store_mod.pdf_text, "extract_text", lambda p: "")
    assert "report" not in upload(web, "scan.pdf", b"%PDF-1.4 scan")
    assert "report" not in upload(web, "photo.png", b"\x89PNG")


def test_the_field_of_the_form(web, tmp_path, monkeypatch):
    home = web.get("/").text
    assert 'id="report-cfg"' in home and 'data-entry="entry.' in home and 'viewform" data-entry' in home    # a long link: a short one drops the details
    monkeypatch.setattr(version, "HERE", tmp_path)
    (tmp_path / "web").mkdir()
    for given, used in (("entry.42", "entry.42"), ("", ""), ("evil&x=1", "")):
        (tmp_path / "web" / "feedback.json").write_text(json.dumps({"url": "https://docs.google.com/x", "details_entry": given}))
        assert version.report_entry() == used
