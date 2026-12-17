"""Bad input and damaged data: clear messages instead of crashes, and nothing outside the data folder is served."""
import io
import json
import zipfile
from decimal import Decimal

import pytest
from fastapi.testclient import TestClient

from acb import journal
from acb.fx import FixedFx
from acb.web.app import create_app, number
from acb.web.store import Store

ROW = {"date": "2025-01-05", "kind": "BUY", "symbol": "XYZ", "qty": "10", "price": "5", "currency": "CAD"}


@pytest.fixture
def client(tmp_path):
    data = tmp_path / "data"
    c = TestClient(create_app(data, fx=FixedFx("1.35")), headers={"x-acb": "1"}, raise_server_exceptions=False)
    return c, data


def break_journal(data, old="2025-01-05", new="2025-13-05"):
    p = data / "journal.csv"
    p.write_text(p.read_text().replace(old, new))


def test_a_mistyped_journal_row_gets_a_page_that_says_which_line_and_how_to_fix_it(client):
    c, data = client
    assert c.post("/api/txns", json={"row": ROW}).status_code == 200
    break_journal(data)
    for url in ("/", "/transactions", "/start", "/years/2025"):
        r = c.get(url)
        assert r.status_code == 422, url
        assert "Your transactions file needs a fix" in r.text and "line 2" in r.text.lower()
        assert "2025-13-05" in r.text and "is not a valid date" in r.text and 'href="/settings#backup"' in r.text
    s = c.get("/settings")                     # still opens: that's where a backup is restored
    assert s.status_code == 200 and "Your transactions file can't be" in s.text and "line 2" in s.text
    r = c.post("/api/whatif", json={"symbol": "XYZ", "qty": "1", "price": "5"})
    assert r.status_code == 422 and "line 2" in r.json()["error"]
    break_journal(data, "2025-13-05", "2025-01-05")
    assert c.get("/").status_code == 200


@pytest.mark.parametrize("field,value,says", [
    ("kind", "BOUGHT", "kind 'BOUGHT' is not one of"),
    ("qty", "1O", "qty '1O' is not a number"),
    ("price", "NaN", "price 'NaN' is not a number"),
    ("symbol", "", "missing symbol"),
])
def test_journal_rows_explain_the_first_problem(field, value, says):
    with pytest.raises(ValueError, match=says):
        journal.row_to_txn({**ROW, field: value})


def test_a_backup_whose_journal_cant_be_read_is_refused_and_current_data_kept(client):
    c, data = client
    c.post("/api/txns", json={"row": ROW})
    before = (data / "journal.csv").read_text()
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as z:
        z.writestr("journal.csv", ",".join(journal.COLUMNS) + "\n2025-02-30,BUY,ABC,1,1,,,CAD,,,,,,,x,\n")
        z.writestr("ACB_BACKUP.txt", "")
    r = c.post("/api/restore", content=buf.getvalue())
    assert r.status_code == 400 and "can't be read" in r.json()["error"] and "line 2" in r.json()["error"]
    assert (data / "journal.csv").read_text() == before
    assert not list(data.glob(".restore-*"))


def test_journal_save_is_all_or_nothing(tmp_path, monkeypatch):
    p = tmp_path / "journal.csv"
    journal.write(p, [journal.row_to_txn(ROW)])
    before = p.read_text()

    class Boom(Exception):
        pass

    real = journal.txn_to_row
    calls = {"n": 0}

    def fail_on_second_row(t):
        calls["n"] += 1
        if calls["n"] == 2:
            raise Boom()
        return real(t)
    monkeypatch.setattr(journal, "txn_to_row", fail_on_second_row)
    with pytest.raises(Boom):
        journal.write(p, [journal.row_to_txn(ROW), journal.row_to_txn({**ROW, "date": "2025-02-01"})])
    assert p.read_text() == before               # the interrupted save didn't touch the journal


def test_bad_requests_get_a_plain_400(client):
    c, _ = client
    assert c.post("/api/txns", json={}).json() == {"error": "Missing or invalid field: row"}
    assert c.post("/api/txns", json=[1, 2]).json() == {"error": "Expected a JSON object"}
    r = c.post("/api/txns", json={"row": {"date": "2025-01-05"}})
    assert r.status_code == 400 and r.json()["error"] == "missing kind"
    assert c.post("/api/locks", json={}).status_code == 400
    assert c.post("/api/link", json={"doc": "x"}).json()["error"] == "Missing or invalid field: sources"
    assert c.post("/api/import/nope/accept", json={"rows": "x"}).status_code == 400
    assert c.post("/api/drip/XYZ/replace", json={"changes": ["x"]}).status_code == 400
    r = c.post("/api/vmware-merger", json={"cash_shares": "ten"})
    assert r.status_code == 400 and "Shares paid in cash" in r.json()["error"]


def test_number_parser():
    assert number("1,234.50") == Decimal("1234.50") and number(" $979.5 ") == Decimal("979.5")
    assert number("") is None and number(None) is None
    for bad in ("abc", "inf", "NaN"):
        with pytest.raises(Exception):
            number(bad)


def test_document_index_cant_point_outside_the_data_folder(client, tmp_path):
    c, data = client
    secret = tmp_path / "secret.txt"
    secret.write_text("private")
    h = "a" * 64
    for stored in ("../../secret.txt", str(secret), ".hidden", "sub/file.txt"):
        (data / "documents.json").write_text(json.dumps({h: {"name": "x.txt", "stored": stored, "uploaded_at": "",
                                                             "size": 1, "sha256": h, "note": "", "links": []}}))
        r = c.get(f"/documents/{h}")
        assert r.status_code == 404 and "private" not in r.text, stored


def test_error_pages_escape_their_message(client):
    c, _ = client
    r = c.get("/holdings/<b>X</b>")
    assert r.status_code == 404 and "<b>X</b>" not in r.text


def test_skipped_rows_are_remembered_until_the_data_changes(tmp_path):
    s = Store(tmp_path / "d")
    calls = {"n": 0}
    real = s._skipped_before_opening

    def counted():
        calls["n"] += 1
        return real()
    s._skipped_before_opening = counted
    s.skipped_before_opening(); s.skipped_before_opening()
    assert calls["n"] == 1
    s.dismiss_skipped("XYZ")                    # writes meta.json: the remembered result is stale
    s.skipped_before_opening()
    assert calls["n"] == 2
