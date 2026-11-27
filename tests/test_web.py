"""End-to-end tests of the local web app on made-up data (no network: fixed FX)."""
import io
import json
import zipfile
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from acb.fx import FixedFx
from acb.web.app import create_app

FIX = Path(__file__).parent / "fixtures"
EAC = FIX / "EquityAwardsCenter_Transactions_20260101000000.csv"
BRK = FIX / "Individual_XXX999_Transactions_20260101-000000.csv"


@pytest.fixture
def client(tmp_path):
    return TestClient(create_app(tmp_path / "data", fx=FixedFx("1.35"))), tmp_path / "data"


def upload(c, path: Path, name=None):
    r = c.post("/api/upload", content=path.read_bytes(), headers={"x-filename": name or path.name})
    assert r.status_code == 200, r.text
    return r.json()["id"]


def staged(data: Path, import_id: str) -> dict:
    return json.loads((data / "staging" / f"{import_id}.json").read_text())


def test_import_review_accept_and_reimport_is_skipped(client):
    c, data = client
    iid = upload(c, EAC)
    assert c.get(f"/import/{iid}").status_code == 200
    rec = staged(data, iid)
    rows = [r["row"] for r in rec["rows"] if r["include"]]
    assert rows and all(r["status"] == "new" for r in rec["rows"])
    assert c.post(f"/api/import/{iid}/accept", json={"rows": rows}).json()["added"] == len(rows)
    # importing the same file again proposes only already-imported rows, all unticked
    iid2 = upload(c, EAC, "copy.csv")
    assert all(r["status"] == "already_imported" and not r["include"] for r in staged(data, iid2)["rows"])
    # original file stored once (same SHA-256) and linked to the transactions
    docs = json.loads((data / "documents.json").read_text())
    assert len(docs) == 1 and len(next(iter(docs.values()))["links"]) == len(rows)


def test_history_lock_skips_old_rows(client):
    c, data = client
    assert c.post("/api/locks", json={"symbol": "ACME", "until": "2025-07-01"}).status_code == 200
    rec = staged(data, upload(c, EAC))
    by_date = {r["row"]["date"]: r["status"] for r in rec["rows"]}
    assert by_date["2025-06-15"] == "before_opening" and by_date["2025-09-15"] == "new"


def test_manual_add_edit_delete_are_audited(client):
    c, data = client
    row = {"date": "2026-01-05", "kind": "BUY", "symbol": "XYZ", "qty": "10", "price": "100", "currency": "CAD"}
    src = c.post("/api/txns", json={"row": row}).json()["source"]
    assert src.startswith("manual:")
    r = c.put(f"/api/txns/{src}", json={"row": {**row, "price": "101"}, "reason": "typo in price"})
    assert r.status_code == 200
    assert c.delete(f"/api/txns/{src}?reason=entered twice").status_code == 200
    log = [json.loads(l) for l in (data / "audit.jsonl").read_text().splitlines()]
    actions = [a["action"] for a in log]
    assert actions[-3:] == ["txn.add", "txn.update", "txn.delete"]
    upd = log[-2]
    assert upd["before"]["price"] == "100" and upd["after"]["price"] == "101" and upd["reason"] == "typo in price"


def test_bad_input_is_rejected(client):
    c, _ = client
    r = c.post("/api/txns", json={"row": {"date": "not-a-date", "kind": "BUY", "symbol": "X"}})
    assert r.status_code == 400
    assert c.put("/api/txns/nope", json={"row": {}, "reason": "x"}).status_code == 400


def test_pages_and_exports(client):
    c, data = client
    for f in (EAC, BRK):
        iid = upload(c, f)
        c.post(f"/api/import/{iid}/accept", json={"rows": [r["row"] for r in staged(data, iid)["rows"] if r["include"]]})
    for url in ("/", "/transactions", "/transactions?year=2025&kind=VEST", "/import", "/documents", "/history",
                "/settings", "/years/2025", "/ledger/ACME"):
        assert c.get(url).status_code == 200, url
    assert c.post("/api/years/2025", json={"status": "Sent to accountant", "notes": "emailed"}).status_code == 200
    x = c.get("/export/2025.xlsx")
    assert x.status_code == 200 and x.content[:2] == b"PK"
    p = c.get("/export/2025.pdf")
    assert p.status_code == 200 and p.content[:4] == b"%PDF"
    z = zipfile.ZipFile(io.BytesIO(c.get("/export/2025.zip").content))
    names = z.namelist()
    assert "ACB_2025.xlsx" in names and "data/journal.csv" in names and "documents/INDEX.txt" in names
    assert sum(n.startswith("documents/") for n in names) >= 3


def test_image_is_stored_as_evidence_and_manual_rows_link_to_it(client):
    c, data = client
    png = b"\x89PNG\r\n\x1a\n" + b"0" * 64
    r = c.post("/api/upload", content=png, headers={"x-filename": "statement.png"})
    rec = staged(data, r.json()["id"])
    assert rec["format"] == "image" and rec["rows"] == []
    src = c.post("/api/txns", json={"row": {"date": "2026-02-02", "kind": "SELL", "symbol": "ACME", "qty": "1",
                                            "price": "10"}, "doc": rec["doc"]}).json()["source"]
    docs = json.loads((data / "documents.json").read_text())
    assert src in docs[rec["doc"]]["links"]


def test_password_protection(tmp_path):
    import base64
    c = TestClient(create_app(tmp_path / "data", fx=FixedFx("1.35"), password="s3cret-pass"))
    assert c.get("/").status_code == 401
    bad = base64.b64encode(b"me:wrong").decode()
    assert c.get("/", headers={"authorization": f"Basic {bad}"}).status_code == 401
    good = base64.b64encode(b"anyone:s3cret-pass").decode()
    assert c.get("/", headers={"authorization": f"Basic {good}"}).status_code == 200


def test_embedded_json_cannot_break_out_of_script(client):
    c, data = client
    c.post("/api/txns", json={"row": {"date": "2026-01-05", "kind": "BUY", "symbol": "XYZ", "qty": "1", "price": "1",
                                      "note": "</script><script>alert(1)</script>"}})
    html = c.get("/").text
    assert "</script><script>alert(1)" not in html


def test_events_view_groups_a_vest_with_its_sell_to_cover(client):
    c, data = client
    for f in (EAC, BRK):
        iid = upload(c, f)
        c.post(f"/api/import/{iid}/accept", json={"rows": [r["row"] for r in staged(data, iid)["rows"] if r["include"]]})
    html = c.get("/transactions?year=2025").text
    assert "RSU vest" in html and "6 sold to cover" in html and "4 kept" in html
    assert c.get("/transactions?view=rows").status_code == 200
    assert c.get("/compare").status_code == 200   # no AdjustedCostBase.ca export stored: explains what to do
