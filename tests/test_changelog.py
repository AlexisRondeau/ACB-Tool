"""The Change log page: plain words, one entry for each thing done. The record itself stays complete. Made-up data."""
import json

import pytest
from fastapi.testclient import TestClient

from acb.web import changelog
from acb.web import store as store_mod
from acb.web.app import create_app
from acb.web.store import Store
from test_confirmation_first import YE, conf
from test_equal_vests import FX

ROW = {"date": "2025-06-02", "kind": "SELL", "symbol": "AVGO", "qty": "10", "price": "240", "currency": "USD", "source": "s:1"}


@pytest.fixture
def st(tmp_path):
    return Store(tmp_path / "data")


@pytest.fixture
def web(st):
    return TestClient(create_app(st.root, fx=FX), headers={"x-acb": "1"})


def entries(st, **k):
    return [x for _, day in changelog.read(st.audit(), st.documents(), **k)["days"] for x in day]


def upload(web, monkeypatch, text, name):
    monkeypatch.setattr(store_mod.pdf_text, "extract_text", lambda p: text)
    r = web.post("/api/upload", content=b"%PDF-1.4 " + name.encode(), headers={"x-filename": name})
    assert r.status_code == 200, r.text
    return r.json()


def test_one_entry_for_each_thing_done(st, web, monkeypatch):
    upload(web, monkeypatch, YE, "ye.pdf")
    rec = st.staged(st.pending_imports()[0]["id"])
    web.post(f"/api/import/{rec['id']}/accept", json={"rows": [{**r["row"], "_status": "new"} for r in rec["rows"]]})
    upload(web, monkeypatch, conf(), "c.pdf")
    web.post("/api/txns", json={"row": ROW, "reason": "manual entry"})
    web.put("/api/txns/s:1", json={"row": {**ROW, "price": "245"}, "reason": "typo"})
    web.delete("/api/txns/s:1?reason=test")
    web.get("/backup.zip")
    got = [(x["verb"], x["title"], x["lines"]) for x in entries(st)]
    sale = "Sale of 10 AVGO on Jun 2, 2025"
    assert got[:3] == [("Deleted", sale, ["Reason: test"]), ("Edited", sale, ["Price: US$240.00 → US$245.00", "Reason: typo"]),
                       ("Added", sale + " at US$240.00", [])]
    verb, title, lines = got[3]
    assert (verb, title) == ("Imported", "c.pdf") and "Date: Mar 14, 2025 → Mar 15, 2025" in lines[0] and len(lines) == 1
    assert got[4][:2] == ("Imported", "ye.pdf: 2 added") and len(got) == 5          # the upload and the backup are hidden
    assert {"Backup", "Uploaded"} <= {x["verb"] for x in entries(st, everything=True)}
    assert sum(x["raw"].count("\n") + 1 for x in entries(st, everything=True)) == len(st.audit())       # nothing is lost
    html = web.get("/history").text
    assert "txn.delete" in html and "<code>txn" not in html and "Show everything" in html
    assert web.get("/history?all=1").status_code == 200


def test_records_of_earlier_versions_are_grouped_too(st):
    def old(second, action, **k):
        return {"at": f"2025-05-01T10:00:{second:02}", "action": action, **k}
    log = [old(1, "document.store", sha256="x", name="a.csv", size=1), old(1, "import.stage", filename="a.csv", proposed=2),
           old(30, "document.link", sha256="x", sources=["s"]), old(30, "import.accept", filename="a.csv", added=["s", "t"]),
           old(40, "txn.delete", source="s", before=ROW, reason="mine"), old(40, "txn.add", source="t", after=ROW, reason="manual entry"),
           old(50, "txn.delete", source="s", before=ROW, reason="copy"), old(50, "txn.delete", source="t", before=ROW, reason="copy"),
           old(55, "something.unknown", x=1), old(58, "txn.update", source="s")]
    got = [x for _, d in changelog.read(log[::-1], {}, everything=True)["days"] for x in d][::-1]
    assert [(x["verb"], x["title"]) for x in got] == [
        ("Uploaded", "a.csv: 2 row(s) read, nothing added yet"), ("Imported", "a.csv: 2 added"),
        ("Deleted", "Sale of 10 AVGO on Jun 2, 2025"), ("Added", "Sale of 10 AVGO on Jun 2, 2025 at US$240.00"),
        ("Deleted", "2 transactions"), ("Other", "something unknown"), ("Other", "txn update")]


def test_settings_show_only_if_they_change_the_numbers(st):
    st.save_settings({"hide_47_3_hint": True})
    assert entries(st) == []
    st.save_settings({"superficial_loss": False, "inclusion_rate": "0.6667"})
    (x,) = entries(st)
    assert x["lines"] == ["Superficial-loss rule: on → off", "Capital gains inclusion rate: 50% → 66.67%"]


def test_a_reason_cant_add_code_to_the_page(st, web):
    st.add(ROW, "<script>alert(1)</script>")
    html = web.get("/history").text
    assert "<script>alert(1)" not in html and "&lt;script&gt;alert(1)" in html
    assert json.loads(entries(st)[0]["raw"])["reason"] == "<script>alert(1)</script>"
