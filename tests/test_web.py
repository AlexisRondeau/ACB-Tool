"""End-to-end tests of the local web app on made-up data (no network: fixed FX)."""
import io
import json
import re
import zipfile
from decimal import Decimal as D
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from acb.fx import FixedFx
from acb.models import Kind
from acb.web.app import create_app

FIX = Path(__file__).parent / "fixtures"
EAC = FIX / "EquityAwardsCenter_Transactions_20260101000000.csv"
BRK = FIX / "Individual_XXX999_Transactions_20260101-000000.csv"


@pytest.fixture
def client(tmp_path):
    return TestClient(create_app(tmp_path / "data", fx=FixedFx("1.35")), headers={"x-acb": "1"}), tmp_path / "data"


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
    assert c.post("/api/years/2025", json={"status": "In progress", "notes": "emailed"}).status_code == 200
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


def test_health_check_shows_s47_3_effect_and_can_turn_it_on_or_hide_it(client):
    c, data = client
    for f in (EAC, BRK):
        iid = upload(c, f)
        c.post(f"/api/import/{iid}/accept", json={"rows": [r["row"] for r in staged(data, iid)["rows"] if r["include"]]})
    # an older purchase at a different price makes the average cost differ from the vest-date value
    c.post("/api/txns", json={"row": {"date": "2025-01-10", "kind": "BUY", "symbol": "ACME", "qty": "10",
                                      "price": "50", "currency": "USD"}})
    tip = "Sell-to-cover sales: the s.47(3) / s.7(1.31) designation would change"
    assert tip in c.get("/").text
    assert c.post("/api/settings/hide-47-3-hint").status_code == 200
    assert tip not in c.get("/").text
    c.post("/api/settings", json={"hide_47_3_hint": False})
    assert tip in c.get("/").text
    assert c.post("/api/settings/designate-47-3").status_code == 200
    html = c.get("/").text
    assert tip not in html and "Data health check" in html


# ---------------- duplicate protection when files overlap ----------------
def _accept_new(c, data, iid):
    rows = [{**r["row"], "_status": r["status"]} for r in staged(data, iid)["rows"] if r["include"]]
    return c.post(f"/api/import/{iid}/accept", json={"rows": rows}).json()


def _write(tmp_path, name, text):
    p = tmp_path / name
    p.write_text(text)
    return p


HDR = '"Date","Action","Symbol","Description","Quantity","Price","Fees & Comm","Amount"\n'


def test_overlapping_export_with_different_formatting_adds_only_new_rows(client, tmp_path):
    c, data = client
    first = _write(tmp_path, "Individual_XXX999_Transactions_A.csv", HDR +
        '"03/02/2026","Sell","ACME","ACME CORP","10","$100.00","$0.05","$999.95"\n'
        '"02/02/2026","Buy","ACME","ACME CORP","20","$90.00","$0.05","-$1800.05"\n')
    assert _accept_new(c, data, upload(c, first))["added"] == 2
    # Later export: overlaps, reformats amounts and the description, adds one new trade
    later = _write(tmp_path, "Individual_XXX999_Transactions_B.csv", HDR +
        '"04/01/2026","Sell","ACME","ACME CORPORATION","5","$110.00","$0.05","$549.95"\n'
        '"03/02/2026","Sell","ACME","ACME CORPORATION","10","$100.0000","$0.05","$999.95"\n'
        '"02/02/2026","Buy","ACME","ACME CORPORATION","20","$90.00","$0.05","-$1,800.05"\n')
    rec = staged(data, upload(c, later))
    status = {r["row"]["date"]: r["status"] for r in rec["rows"]}
    assert status == {"2026-04-01": "new", "2026-03-02": "already_imported", "2026-02-02": "already_imported"}
    assert _accept_new(c, data, rec["id"])["added"] == 1


def test_two_identical_trades_on_the_same_day_stay_two(client, tmp_path):
    c, data = client
    row = '"06/17/2025","Sell","ACME","ACME CORP","6","$95.00","$0.05","$569.95"\n'
    one = _write(tmp_path, "Individual_XXX999_Transactions_1.csv", HDR + row)
    assert _accept_new(c, data, upload(c, one))["added"] == 1
    two = _write(tmp_path, "Individual_XXX999_Transactions_2.csv", HDR + row.replace("ACME CORP", "ACME") + row)
    statuses = sorted(r["status"] for r in staged(data, upload(c, two))["rows"])
    assert statuses == ["already_imported", "new"]       # one matched, the second identical trade is new


def test_two_overlapping_files_waiting_for_review_do_not_both_add(client, tmp_path):
    c, data = client
    body = '"03/02/2026","Sell","ACME","ACME CORP","10","$100.00","$0.05","$999.95"\n'
    a = upload(c, _write(tmp_path, "Individual_XXX999_Transactions_X.csv", HDR + body))
    b = upload(c, _write(tmp_path, "Individual_XXX999_Transactions_Y.csv", HDR + body.replace("CORP", "CORPORATION")))
    assert _accept_new(c, data, a)["added"] == 1
    # b was staged before a was accepted; accepting it now must not add the same sale again
    rows = [{**r["row"], "_status": r["status"]} for r in staged(data, b)["rows"]]
    j = c.post(f"/api/import/{b}/accept", json={"rows": rows}).json()
    assert j["added"] == 0 and j["late_duplicates"] == 1
    # and opening the review page re-checks it
    c.get(f"/import/{b}")


def test_deleted_transaction_is_not_proposed_again(client, tmp_path):
    c, data = client
    f = _write(tmp_path, "Individual_XXX999_Transactions_D.csv", HDR +
               '"03/02/2026","Sell","ACME","ACME CORP","10","$100.00","$0.05","$999.95"\n')
    _accept_new(c, data, upload(c, f))
    src = json.loads((data / "documents.json").read_text())
    source = next(iter(src.values()))["links"][0]
    assert c.delete(f"/api/txns/{source}?reason=test").status_code == 200
    rec = staged(data, upload(c, _write(tmp_path, "again.csv", f.read_text().replace("ACME CORP", "ACME"))))
    assert rec["rows"][0]["status"] == "deleted_before" and not rec["rows"][0]["include"]


def test_similar_rows_are_matched_one_to_one(client, tmp_path):
    c, data = client
    c.post("/api/txns", json={"row": {"date": "2026-03-02", "kind": "SELL", "symbol": "ACME", "qty": "10",
                                      "price": "100", "currency": "USD"}})
    f = _write(tmp_path, "Individual_XXX999_Transactions_S.csv", HDR +
               '"03/03/2026","Sell","ACME","ACME CORP","10","$101.00","$0.05","$1009.95"\n'
               '"03/04/2026","Sell","ACME","ACME CORP","10","$102.00","$0.05","$1019.95"\n')
    statuses = sorted(r["status"] for r in staged(data, upload(c, f))["rows"])
    assert statuses == ["new", "possible_duplicate"]   # one manual sale can't hide two imported sales


def test_sales_beyond_holdings_show_in_the_red_with_fixes(client):
    c, _ = client
    for row in ({"date": "2026-03-02", "kind": "BUY", "symbol": "ZZZ", "qty": "10", "price": "5"},
                {"date": "2026-06-17", "kind": "SELL", "symbol": "ZZZ", "qty": "25", "price": "6"}):
        assert c.post("/api/txns", json={"row": row, "reason": "test"}).status_code == 200
    home = c.get("/").text
    assert "-15" in home and "In the red" in home                 # 10 held - 25 sold
    assert 'href="/import"' in home and "Add ZZZ opening balance" in home
    assert "2026-06-16" in home                                    # opening balance proposed the day before
    year = c.get("/years/2026").text
    assert "exceed known holdings" in year and "Add ZZZ opening balance" in year and 'id="txn-dialog"' in year


def test_whats_new_stays_short(client):
    """The box after an update: at most 10 major changes, one short line each. The rest goes in "smaller"."""
    from acb import version
    major = [i for r in version.whats_new() for k in ("fixes", "items") for i in r.get(k, []) if isinstance(i, dict)]
    assert len({i["id"] for i in major}) == len(major) and all(len(i["text"]) <= 130 for i in major)
    assert all(isinstance(i, dict) for i in version.whats_new()[0]["items"])
    assert all(len(r.get("fixes", [])) + len(r["items"]) <= version.NEWS_MAX for r in version.whats_new() if "smaller" in r)
    home = client[0].get("/").text
    assert 0 < home.count("data-news=") <= version.NEWS_MAX
    assert version.whats_new()[0]["smaller"][0] not in home


def test_version_footer_whats_new_and_share_total(client):
    from acb import version
    c, _ = client
    for row in ({"date": "2026-03-02", "kind": "BUY", "symbol": "ZZZ", "qty": "30", "price": "5"},
                {"date": "2026-06-17", "kind": "SELL", "symbol": "ZZZ", "qty": "12", "price": "6"},
                {"date": "2026-07-17", "kind": "SELL", "symbol": "ZZZ", "qty": "8.5", "price": "6"}):
        c.post("/api/txns", json={"row": row, "reason": "test"})
    home = c.get("/").text
    v = version.info()["version"]
    assert f"Version {v}" in home and 'id="whatsnew"' in home
    from markupsafe import escape
    settings = c.get("/settings").text
    for r in version.whats_new():
        for i in [*r.get("fixes", []), *r.get("items", []), *r.get("smaller", [])]:
            assert str(escape(i["text"] if isinstance(i, dict) else i)) in settings
    year = c.get("/years/2026").text
    assert '<td colspan="3">Total</td><td class="n">20.5' in year


def test_opening_balance_per_share_health_check_and_reset(client):
    c, data = client
    add = lambda row: c.post("/api/txns", json={"row": row, "reason": "test"})
    add({"date": "2022-06-16", "kind": "OPENING", "symbol": "ZZZ", "qty": "100", "price": "40", "currency": "CAD"})
    home = c.get("/").text
    assert "4,000.00" in home and "40.00" in home                    # total ACB and ACB/share from shares x price
    assert "No missing history" in home                              # healthy
    zero = add({"date": "2023-01-05", "kind": "BUY", "symbol": "ZZZ", "qty": "5", "currency": "CAD"}).json()["source"]
    home = c.get("/").text
    assert "Data health check" in home and "has no cost" in home and f'data-edit-txn="{zero}"' in home
    assert 'class="vtag"' in home
    assert c.post("/api/reset", json={"confirm": "nope"}).status_code == 400
    assert c.post("/api/reset", json={"confirm": "erase"}).status_code == 400           # capitals only
    assert c.post("/api/reset", json={"confirm": "Erase"}).status_code == 400
    assert c.post("/api/reset", json={"confirm": "ERASE"}).status_code == 200
    assert "Welcome to ACB Tracker" in c.get("/").text
    assert list((data / "backup").glob("before-erase-*.zip"))         # server edition keeps a copy


def test_opening_wizard_skips_older_imports_with_a_warning_and_undo(client):
    c, _ = client
    assert "Start from a known ACB" in c.get("/opening?symbol=acme&date=2025-06-30&shares=5").text
    c.post("/api/txns", json={"row": {"date": "2025-12-31", "kind": "OPENING", "symbol": "ACME", "qty": "100",
                                      "price": "50", "currency": "USD"}, "reason": "wizard"})
    iid = upload(c, EAC)                                   # fixture rows are all in 2025, before the opening
    rows = [{**r["row"], "_status": r["status"]} for r in staged(client[1], iid)["rows"] if r["include"]]
    c.post(f"/api/import/{iid}/accept", json={"rows": rows})
    home = c.get("/").text
    assert "dated before your opening balance were skipped" in home and "Keep opening balance" in home
    assert c.post("/api/opening/ACME/keep").status_code == 200
    assert "dated before your opening balance were skipped" not in c.get("/").text


def test_replace_opening_with_the_skipped_history(client):
    c, data = client
    c.post("/api/txns", json={"row": {"date": "2025-12-31", "kind": "OPENING", "symbol": "ACME", "qty": "100",
                                      "amount": "5000", "currency": "USD"}, "reason": "wizard"})
    iid = upload(c, EAC)
    c.post(f"/api/import/{iid}/accept", json={"rows": []})
    r = c.post("/api/opening/ACME/replace").json()
    assert r["added"] > 0
    assert "OPENING" not in (data / "journal.csv").read_text()


def test_whatif_estimates_without_saving(client):
    c, data = client
    c.post("/api/txns", json={"row": {"date": "2024-01-10", "kind": "BUY", "symbol": "ZZZ", "qty": "100",
                                      "price": "10", "currency": "CAD"}, "reason": "t"})
    before = (data / "journal.csv").read_text()
    r = c.post("/api/whatif", json={"symbol": "ZZZ", "qty": "40", "price": "15", "currency": "CAD"}).json()
    assert r["acb"] == "400.00" and r["gain"] == "200.00" and r["notes"] == [] and r["proceeds"] == "600.00"
    assert (data / "journal.csv").read_text() == before
    r = c.post("/api/whatif", json={"symbol": "ZZZ", "qty": "500", "price": "15", "currency": "CAD"}).json()
    assert any(n["level"] == "error" for n in r["notes"])
    assert c.post("/api/whatif", json={"symbol": "ZZZ", "qty": "0", "price": "1"}).status_code == 400
    assert 'id="whatif-form"' in c.get("/").text


def test_holdings_check_explains_the_share_count(client):
    c, data = client
    for f in (EAC, BRK):
        iid = upload(c, f)
        c.post(f"/api/import/{iid}/accept", json={"rows": [r["row"] for r in staged(data, iid)["rows"] if r["include"]]})
    assert "/holdings/ACME" in c.get("/").text
    html = c.get("/holdings/ACME").text
    assert "RSU vests" in html and "Sold to cover tax at vest" in html and "ESPP purchases" in html
    assert "Moves between your accounts" in html and "Not counted" in html
    # fixture: vests 10 + 4 (6 withheld), 6 sold to cover, ESPP 5, one own sale of 6 = 9 shares
    assert "</svg>Match" in c.get("/holdings/ACME?broker=9").text
    assert "Difference: -2" in c.get("/holdings/ACME?broker=7").text
    assert c.get("/holdings/NOPE").status_code == 404
    imp = c.get("/import").text
    assert "Which files do I need?" in imp and "Custom transaction summary" in imp and "Equity Award Center" in imp and "Your data so far" in imp and "Schwab Equity Awards" in imp


def test_holdings_check_flags_shares_received_before_brokerage_history(client):
    c, data = client
    add = lambda **r: c.post("/api/txns", json={"row": {"symbol": "XYZ", "currency": "USD", **r}})
    add(date="2024-03-15", kind="VEST", qty="100", price="10", account="Plan")
    add(date="2025-06-18", kind="VEST", qty="50", price="12", account="Plan")
    add(date="2025-07-01", kind="SELL", qty="20", price="15", account="Brokerage")
    html = c.get("/holdings/XYZ?broker=60").text
    assert "Difference: -70" in html and "received before your brokerage history starts (2025-07-01)" in html


def test_health_check_flags_a_known_split_added_on_top_of_restated_imports(client):
    c, data = client
    add = lambda **r: c.post("/api/txns", json={"row": {"symbol": "AVGO", "currency": "USD", **r}})
    add(date="2024-03-15", kind="VEST", qty="100", price="123.55", account="Schwab Equity Awards")
    add(date="2024-07-15", kind="SPLIT", qty="10")
    assert "split on 2024-07-15 is probably counted twice" in c.get("/").text


def test_vest_summary_shows_shares_withheld_at_fmv(client):
    c, data = client
    c.post("/api/txns", json={"row": {"date": "2025-03-17", "kind": "VEST", "symbol": "AVGO", "qty": "20", "price": "195.54",
                                      "currency": "USD", "lot": "A@1", "sell_to_cover_qty": "11",
                                      "note": "RSU award A: 20 vested at FMV 195.54; 11 sold to cover at $195.54"}})
    html = c.get("/transactions").text
    assert "20 shares vested" in html and "11 withheld for tax" in html and "9 kept" in html


def test_dashboard_shows_acb_per_share_in_usd_at_todays_rate(client):
    c, data = client
    add = lambda **r: c.post("/api/txns", json={"row": {"symbol": "XYZ", **r}})
    add(date="2025-01-10", kind="BUY", qty="10", price="100", currency="USD")     # US$1,000, C$1,350 at 1.35
    add(date="2025-02-10", kind="SELL", qty="5", price="120", currency="USD")
    html = c.get("/").text
    # 5 shares left: CAD ACB 675.00 (135.00/share) -> US$100.00/share at today's (fixed) rate; one USD value only
    assert "675.00" in html and "US$100.00</span>" in html and "paid in USD" not in html


def test_documents_page_is_a_page_and_feedback_button_needs_a_form_link(client, monkeypatch):
    c, data = client
    assert "Documents" in c.get("/documents").text
    bridge = (Path(__file__).parents[1] / "web" / "bridge.js").read_text()
    assert r"/^\/(export|documents\/|backup)/" in bridge          # /documents itself isn't a download
    home = c.get("/").text
    assert ">Feedback</span></a>" in home and 'href="https://docs.google.com/forms/' in home and 'target="_blank"' in home
    menu = home.split('class="side-nav side-bottom"', 1)[1].split("</nav>", 1)[0]
    assert menu.index(">Feedback</span></a>") < menu.index(">Buy me a coffee</span></a>")  # just below Feedback
    assert 'href="https://buymeacoffee.com/alexisrondeau"' in menu
    from acb import version
    monkeypatch.setattr(version, "HERE", data.parent)
    (data.parent / "web").mkdir(exist_ok=True)
    (data.parent / "web" / "feedback.json").write_text('{"url": "https://docs.google.com/forms/d/e/X/viewform", '
                                                        '"version_entry": "entry.42"}')
    assert version.feedback_url("2026.12.15-abc") == \
        "https://docs.google.com/forms/d/e/X/viewform?usp=pp_url&entry.42=2026.12.15-abc"


def test_backup_warning_after_an_import_and_when_old(client):
    c, data = client
    assert "backup-warn" not in c.get("/").text                        # nothing to back up yet
    iid = upload(c, EAC)
    c.post(f"/api/import/{iid}/accept", json={"rows": [r["row"] for r in staged(data, iid)["rows"] if r["include"]]})
    for page in ("/", "/transactions"):
        assert "You added transactions since your last backup" in c.get(page).text
    assert c.get("/backup.zip").status_code == 200
    assert "backup-warn" not in c.get("/").text and "backup-warn" not in c.get("/transactions").text
    meta = json.loads((data / "meta.json").read_text())
    meta["last_backup"] = "2020-01-01T00:00:00"
    (data / "meta.json").write_text(json.dumps(meta))
    imports = json.loads((data / "imports.json").read_text())
    for i in imports:
        i["accepted_at"] = "2019-12-31T00:00:00"                       # imported before that old backup
    (data / "imports.json").write_text(json.dumps(imports))
    assert "days old" in c.get("/").text


def test_import_history_shows_one_short_note_per_file(client):
    c, data = client
    upload(c, BRK)
    imp = c.get("/import").text
    assert "2 sales" in imp and "1 dividend" in imp and "cash-only rows skipped" in imp
    assert "Gencash transaction" not in imp                               # long explanation stays on the review page


def test_acbca_whole_portfolio_export_is_read_per_security(tmp_path):
    from acb.importers import acbca
    from acb.models import Kind
    f = tmp_path / "VMW-AdjustedCostBase.ca.csv"
    f.write_text('"Adjusted Cost Base and Capital Gains Report"\n"Compiled by AdjustedCostBase.ca"\n\n'
                 '"Name","Ticker","Shares","ACB","ACB/Share"\n"Acme Old","OLD","0","0.00",""\n\n'
                 '"Security","Date","Transaction","Amount","Shares","Amount/Share","Commission","Capital Gain (Loss)"\n'
                 '"Acme Old","2020-Feb-29","Buy","1000.00","10","100.00","","",\n'
                 '"Acme Old","2020-Jun-24","Sell","1500.00","10","150.00","10.00","490.00",\n'
                 '"Grand Total",,,,,,,"490.00"\n', encoding="utf-8")
    assert acbca.detect(f)
    txns, warnings = acbca.parse(f)
    assert [(t.symbol, t.kind, t.qty) for t in txns] == [("OLD", Kind.BUY, 10), ("OLD", Kind.SELL, 10)] and not warnings


def test_restore_refuses_oversized_backup_and_keeps_data(tmp_path, monkeypatch):
    import io, zipfile
    from acb.web import store as store_mod
    from acb.web.store import Store
    st = Store(tmp_path / "d")
    st.add({"date": "2025-01-02", "kind": "BUY", "symbol": "XYZ", "qty": "1", "price": "10"}, "test")
    good = st.backup_zip()
    monkeypatch.setattr(store_mod, "MAX_RESTORE_BYTES", 10)
    with pytest.raises(ValueError, match="more than 1 GB"):
        st.restore_zip(good)
    assert len(st.txns()) == 1                               # nothing was deleted
    monkeypatch.setattr(store_mod, "MAX_RESTORE_BYTES", 1024 ** 3)
    assert st.restore_zip(good) == 1                         # a normal backup still restores
    assert not [p for p in (tmp_path / "d").iterdir() if p.name.startswith(".restore-")]
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as z:
        z.writestr("journal.csv", ""); z.writestr("ACB_BACKUP.txt", ""); z.writestr("..\\evil.txt", "x")
    with pytest.raises(ValueError, match="Unsafe path"):
        st.restore_zip(buf.getvalue())
    assert len(st.txns()) == 1


def test_dashboard_holdings_table_picks_chart_and_past_holdings(client):
    c, data = client
    add = lambda **r: c.post("/api/txns", json={"row": {"currency": "CAD", **r}})
    add(date="2025-01-10", kind="BUY", symbol="AAA", qty="10", price="100")
    add(date="2025-01-11", kind="BUY", symbol="BBB", qty="5", price="20")
    add(date="2025-01-12", kind="BUY", symbol="OLD", qty="3", price="50")
    add(date="2025-03-01", kind="SELL", symbol="OLD", qty="3", price="60")
    html = " ".join(c.get("/").text.split())
    assert 'id="holdings-table"' in html and 'id="sym-tabs"' not in html          # no tab row: the table picks
    assert 'data-tab-row="AAA" class="pickable"' in html and 'data-tab-link="BBB"' in html
    assert 'data-panel="OLD"' not in html and "Past holdings (1): OLD" in html    # sold out: folded away
    assert html.count('class="tab-panel"') == 2 and "AAA over time" in html
    assert "OLD" in c.get("/").text.split("Realized gains by tax year")[1]         # its gain still counts


def test_vest_summary_colours_tax_and_kept_shares_and_hide_amounts_toggle(client):
    from acb.web.app import summary_html
    html = summary_html("230 shares vested at US$320.82 · 122 withheld for tax · 108 kept")
    assert '<span class="sum-tax">122 withheld for tax</span>' in html and '<span class="sum-kept">108 kept</span>' in html
    assert 'class="sum-tax">5 sold to cover on Jun 17' in summary_html("10 shares vested · 5 sold to cover on Jun 17 · 5 kept")
    assert "&lt;b&gt;" in summary_html("<b> kept")             # still escaped
    c, _ = client
    assert 'privacy-toggle" aria-pressed="false"' in c.get("/").text


def test_backup_records_whether_it_will_be_encrypted_and_settings_offers_it(client):
    c, data = client
    assert c.get("/backup.zip?encrypted=1").content[:2] == b"PK"      # encrypted in the browser, with the passphrase
    log = [json.loads(l) for l in (data / "audit.jsonl").read_text().splitlines()]
    assert log[-1]["action"] == "backup.download" and log[-1]["encrypted"] is True
    page = c.get("/settings").text
    assert "Download encrypted backup" in page and 'accept=".acbbackup,.zip"' in page
    assert 'id="lock-panel"' not in page                               # passphrase lock: browser edition only


def test_holdings_over_time_table_has_one_row_per_day(client):
    c, data = client
    add = lambda **r: c.post("/api/txns", json={"row": {"currency": "CAD", **r}})
    add(date="2025-01-10", kind="BUY", symbol="AAA", qty="10", price="100")
    add(date="2025-06-15", kind="VEST", symbol="AAA", qty="20", price="110", lot="G1")
    add(date="2025-06-15", kind="SELL", symbol="AAA", qty="8", price="110", lot="G1")
    add(date="2025-06-15", kind="BUY", symbol="AAA", qty="2", price="111")
    html = " ".join(c.get("/").text.split())
    table = html.split("Table view: AAA holdings over time")[1].split("</table>")[0]
    assert table.count("<tr>") == 3                                   # header + 2 days, not 4 events
    assert "purchase +2 · RSU vest +20 · sold to cover −8" in table
    assert ">+14<" in table and ">24<" in table                       # net change and shares at day end


def test_47_3_note_cites_both_sections_and_checklist_flags_blocked_sales(client):
    from acb.web.export import method_notes
    from acb.web import services
    from acb.web.store import Store
    from acb.fx import FixedFx
    c, data = client
    add = lambda **r: c.post("/api/txns", json={"row": {"currency": "CAD", "symbol": "AVGO", **r}})
    add(date="2026-03-16", kind="VEST", qty="20", price="300", lot="G1")
    add(date="2026-03-18", kind="SELL", qty="9", price="301", lot="G1")          # clean: designated
    add(date="2026-06-15", kind="VEST", qty="20", price="320", lot="G2")
    add(date="2026-06-16", kind="SELL", qty="2", price="321")                   # personal sale in between
    add(date="2026-06-17", kind="SELL", qty="9", price="322", lot="G2")         # so this one can't be designated
    assert c.post("/api/settings/designate-47-3").status_code == 200
    snap = services.snapshot(Store(data), FixedFx("1.35"))
    notes = " ".join(method_notes(snap, 2026))
    assert "s.47(3) and s.7(1.31)" in notes and "AVGO: 9 sh vested 2026-03-16, sold 2026-03-18" in notes
    assert "NOT designated" in notes and "AVGO 9 sh sold 2026-06-17" in notes
    year = " ".join(c.get("/years/2026").text.split())
    assert "1 sell-to-cover sale(s) can&#39;t use the s.47(3) designation" in year or \
           "1 sell-to-cover sale(s) can't use the s.47(3) designation" in year
    assert "s.47(3) not possible" in year and "1 sale(s) use the s.47(3) / s.7(1.31) designation" in year


def test_dashboard_menu_item_counts_issues_to_fix(client):
    import re
    c, data = client
    badge = lambda url: re.search(r'<span class="badge issues (\w+)"\s+title="([^"]+)"', c.get(url).text)
    assert badge("/") is None and badge("/settings") is None                      # nothing to fix
    c.post("/api/txns", json={"row": {"date": "2025-01-10", "kind": "BUY", "symbol": "AAA", "qty": "10", "price": "0",
                                      "currency": "CAD"}})                        # shares with no cost: an error
    for url in ("/", "/transactions", "/start", "/settings"):
        m = badge(url)
        assert m and m.group(1) == "error" and m.group(2).startswith("1 error"), url


def test_typos_in_a_typed_transaction_are_refused(client):
    from acb.web.store import Store
    c, data = client
    sale = {"date": "2025-03-14", "kind": "SELL", "symbol": "ACMX", "qty": "-5", "price": "10", "currency": "USD"}
    r = c.post("/api/txns", json={"row": sale})
    assert r.status_code == 400 and "without a minus sign" in r.json()["error"]
    assert c.post("/api/txns", json={"row": {**sale, "kind": "SPLIT", "qty": "0"}}).status_code == 400
    assert c.post("/api/txns", json={"row": {**sale, "kind": "BUY", "qty": "5", "fx": "0"}}).status_code == 400
    assert c.post("/api/txns", json={"row": {**sale, "kind": "BUY", "qty": "5", "fees": "-1"}}).status_code == 400
    src = c.post("/api/txns", json={"row": {**sale, "kind": "BUY", "qty": "5"}}).json()["source"]
    assert c.put(f"/api/txns/{src}", json={"row": {"qty": "0"}}).status_code == 400
    assert c.put(f"/api/txns/{src}", json={"row": {"qty": "6"}}).status_code == 200
    # a row saved before (e.g. imported) with an odd value can still be edited for something else
    odd = Store(data).add({"date": "2025-02-01", "kind": "VEST", "symbol": "ACMX", "qty": "0", "price": "9"}).source
    assert c.put(f"/api/txns/{odd}", json={"row": {"note": "all shares withheld"}}).status_code == 200


def test_tax_rates_accept_percent_and_refuse_nonsense(client):
    from acb.web.store import Store
    c, data = client
    form = {"marginal_rate": "53.31", "inclusion_rate": "50%", "province": "QC"}
    assert c.post("/api/settings", json=form).status_code == 200
    s = Store(data).settings()
    assert (s["marginal_rate"], s["inclusion_rate"]) == ("0.5331", "0.5")
    assert c.post("/api/settings", json={**form, "marginal_rate": "0,4997"}).status_code == 200
    assert Store(data).settings()["marginal_rate"] == "0.4997"
    r = c.post("/api/settings", json={**form, "marginal_rate": "153"})
    assert r.status_code == 400 and "between 0% and 100%" in r.json()["error"]
    assert 'value="49.97%"' in c.get("/settings").text
    assert not list(data.glob("*.tmp"))                          # saved whole, no leftover copy
    (data / "settings.toml").write_text('marginal_rate = "53.31"\n')   # saved by an older version
    assert Store(data).settings()["marginal_rate"] == "0.5331"


def test_pages_and_the_audit_package_calculate_once(client, monkeypatch):
    from acb.web import services
    c, data = client
    for d, q in (("2025-01-10", "10"), ("2025-06-10", "5")):
        c.post("/api/txns", json={"row": {"date": d, "kind": "BUY", "symbol": "ACMX", "qty": q, "price": "20",
                                          "currency": "USD"}})
    c.post("/api/txns", json={"row": {"date": "2025-09-10", "kind": "SELL", "symbol": "ACMX", "qty": "4",
                                      "price": "30", "currency": "USD"}})
    real, calls = services.snapshot, []
    monkeypatch.setattr(services, "snapshot", lambda *a: calls.append(1) or real(*a))
    for url in ("/", "/transactions", "/start", "/years/2025", "/ledger/ACMX"):
        calls.clear()
        assert c.get(url).status_code == 200
        assert len(calls) == 1, url                 # the menu badges reuse the page's own calculation
    calls.clear()
    assert c.get("/export/2025.zip").status_code == 200
    assert len(calls) == 1                          # Excel, summary and zip from one calculation


def test_several_edits_save_the_journal_once(client, monkeypatch):
    from acb import journal
    from acb.web.store import Store
    _, data = client
    st = Store(data)
    srcs = [st.add({"date": f"2025-0{m}-01", "kind": "VEST", "symbol": "ACMX", "qty": "5"}).source for m in (1, 2, 3)]
    real, writes = journal.write, []
    monkeypatch.setattr(journal, "write", lambda *a: writes.append(1) or real(*a))
    st.update_many([(s, {"price": "12.5"}, "filled from a file") for s in srcs])
    assert len(writes) == 1 and all(t.price == D("12.5") for t in st.txns())
    assert sum(a["action"] == "txn.update" for a in st.audit()) == 3
    with pytest.raises(KeyError):
        st.update_many([(srcs[0], {"price": "99"}, "x"), ("nope", {"price": "1"}, "x")])
    assert st.get(srcs[0]).price == D("12.5")       # all or nothing


class _NoRateBefore2017(FixedFx):
    """Like the Bank of Canada: no daily rate before 2017."""

    def rate(self, currency, d):
        from acb.fx import FIRST_DAILY_SERIES_DATE, FxError
        if currency != "CAD" and d < FIRST_DAILY_SERIES_DATE:
            raise FxError(f"No Bank of Canada daily rate before 2017 ({d}); enter the rate manually in the fx column.")
        return super().rate(currency, d)


def test_a_row_without_a_rate_blocks_only_its_security_and_points_at_itself(tmp_path):
    from acb.web import services
    from acb.web.store import Store
    fx = _NoRateBefore2017("1.35")
    c = TestClient(create_app(tmp_path / "data", fx=fx), headers={"x-acb": "1"})
    row = {"date": "2024-03-01", "kind": "BUY", "symbol": "ACMX", "qty": "10", "price": "20", "currency": "USD"}
    assert c.post("/api/txns", json={"row": row}).status_code == 200
    st = Store(tmp_path / "data")
    old = st.add({"date": "2015-03-02", "kind": "BUY", "symbol": "OLDCO", "qty": "5", "price": "10", "currency": "USD"},
                 "imported")
    snap = services.snapshot(st, fx)
    assert set(snap.results) == {"ACMX"} and snap.results["ACMX"].shares == 10      # the other security still counts
    html = c.get("/").text
    assert "OLDCO: no exchange rate for the purchase on 2015-03-02" in html and f'data-edit-txn="{old.source}"' in html
    assert [i["title"] for i in services.checklist(st, snap, 2024) if "exchange rate" in i["title"]] == []
    assert any("OLDCO" in i["title"] for i in services.checklist(st, snap, 2015))
    # typed by hand, a pre-2017 foreign-currency row asks for its rate; with the rate it's accepted and counts
    r = c.post("/api/txns", json={"row": {**row, "date": "2006-05-02", "symbol": "NEWCO"}})
    assert r.status_code == 400 and "start on May 1, 2007" in r.json()["error"]
    assert c.post("/api/txns", json={"row": {**row, "date": "2006-05-02", "symbol": "NEWCO", "fx": "1.12"}}).status_code == 200
    assert c.put(f"/api/txns/{old.source}", json={"row": {"fx": "1.25"}}).status_code == 200
    assert set(services.snapshot(st, fx).results) == {"ACMX", "NEWCO", "OLDCO"}


def _acbca(text, name, ticker, balance_bump=0):
    out = text.replace('"Name","Acme"', f'"Name","{name}"').replace('"Ticker","ACME"', f'"Ticker","{ticker}"')
    if balance_bump:                                # different numbers, so its rows aren't the Acme rows
        out = out.replace('"1000.00","2","500.00"', f'"1000.00","{2 + balance_bump}","500.00"')
    return out


def test_compare_adds_up_only_the_chosen_securitys_exports(client, tmp_path):
    from acb.web import events
    c, data = client
    acme = (FIX / "AdjustedCostBase.ca.Acme.2026-01-01.csv").read_text()
    iid = upload(c, FIX / "AdjustedCostBase.ca.Acme.2026-01-01.csv")
    c.post(f"/api/import/{iid}/accept", json={"rows": [r["row"] for r in staged(data, iid)["rows"] if r["include"]]})
    for name, text in (("Widget", _acbca(acme, "Widget", "WDG", 3)), ("Acme sell-to-cover", _acbca(acme, "Acme sell-to-cover", ""))):
        f = tmp_path / f"AdjustedCostBase.ca.{name}.2026-01-01.csv"
        f.write_text(text)
        c.post(f"/api/import/{upload(c, f)}/discard")                 # stored as documents, for comparing only
    files = events.latest_acbca_documents(__import__("acb.web.store", fromlist=["Store"]).Store(data))
    secs = events.acbca_securities(files, {"ACME", "WDG"})
    assert {k: sorted(v) for k, v in secs.items()} == {"ACME": ["Acme", "Acme sell-to-cover"], "WDG": ["Widget"]}
    html = c.get("/compare").text
    assert "Comparing <b>ACME</b>" in html and "<b>Widget</b>" not in html
    import re
    today = re.search(r'<td>AdjustedCostBase.ca</td><td class="n">([\d.,]+)</td>.*?<td>This app</td><td class="n">([\d.,]+)</td>',
                      html, re.S).groups()
    assert today == ("20", "10")                   # Acme 10 + its sell-to-cover twin 10; Widget's 13 not added
    assert "No stored AdjustedCostBase.ca export matches <b>ZZZ</b>" in c.get("/compare?symbol=ZZZ").text


def test_compare_ignores_a_whole_portfolio_export(tmp_path):
    from acb.web import events
    f = tmp_path / "AdjustedCostBase.ca.Portfolio.2026-01-01.csv"
    f.write_text('"Name","Ticker","Shares","ACB","ACB/Share"\n"Acme","ACME","0","0.00",""\n\n'
                 '"Security","Date","Transaction","Amount","Shares","Amount/Share","Commission","Capital Gain (Loss)"\n')
    assert events.acbca_securities([f], {"ACME"}) == {}


def test_excel_export_never_writes_formulas(client):
    from openpyxl import load_workbook
    c, _ = client
    for row in ({"date": "2024-03-01", "kind": "BUY", "qty": "10", "price": "20", "account": "=1+1",
                 "note": '=HYPERLINK("http://example.invalid","x")'},
                {"date": "2024-05-01", "kind": "SELL", "qty": "5", "price": "25"}):
        assert c.post("/api/txns", json={"row": {**row, "symbol": "ACMX", "currency": "CAD"}}).status_code == 200
    x = c.get("/export/2024.xlsx").content
    with zipfile.ZipFile(io.BytesIO(x)) as z:
        assert not any("<f>" in z.read(n).decode() for n in z.namelist() if n.startswith("xl/worksheets/"))
    cells = [c.value for ws in load_workbook(io.BytesIO(x)) for r in ws.iter_rows() for c in r]
    assert "=1+1" in cells                          # still there, as text


def test_dashboard_reads_the_shared_files_once_for_all_year_cards(client, monkeypatch):
    from acb.web.store import Store
    c, _ = client
    for y in range(2019, 2026):
        c.post("/api/txns", json={"row": {"date": f"{y}-03-01", "kind": "BUY", "symbol": "ACMX", "qty": "10",
                                          "price": "20", "currency": "CAD"}})
        c.post("/api/txns", json={"row": {"date": f"{y}-09-01", "kind": "SELL", "symbol": "ACMX", "qty": "5",
                                          "price": "25", "currency": "CAD"}})
    calls = {"drip": 0, "documents": 0}
    for name in calls:
        real = getattr(Store, name)
        monkeypatch.setattr(Store, name, lambda self, _r=real, _n=name: calls.__setitem__(_n, calls[_n] + 1) or _r(self))
    assert c.get("/").status_code == 200
    assert calls["documents"] == 1 and calls["drip"] <= 2     # not once per year card (6 of them here)


def test_upload_says_why_a_file_brought_nothing_and_can_remove_it(client, monkeypatch):
    from acb.web import store as store_mod
    c, data = client

    def up(name, content):
        r = c.post("/api/upload", content=content, headers={"x-filename": name})
        assert r.status_code == 200, r.text
        return r.json()
    j = up("notes.txt", b"nothing here")
    assert j["kind"] == "unrecognised" and "This kind of file can't be imported" in j["title"]
    j = up("other.csv", b"a,b\n1,2\n")
    assert j["kind"] == "unrecognised" and "Schwab brokerage and Equity Awards" in j["message"]
    header = BRK.read_text().splitlines()[0] + "\n"            # a real Schwab layout with no rows in it
    j = up("Individual_empty.csv", header.encode())
    assert j["kind"] == "empty" and j["title"] == "No transactions found in this file"
    assert "Schwab brokerage transaction history" in j["message"]
    j = up("broken.xlsx", b"PK\x03\x04 not really a spreadsheet")
    assert j["kind"] in ("unreadable", "unrecognised") and "Traceback" not in json.dumps(j)
    monkeypatch.setattr(store_mod.pdf_text, "extract_text", lambda path: "")
    j = up("scan.pdf", b"%PDF-1.4 scan")
    assert j["kind"] == "unreadable" and j["title"] == "No text in this PDF"
    # none of them waits for review; the review page still lets you add transactions by hand
    assert not [i for i in json.loads((data / "imports.json").read_text()) if i["status"] == "staged"]
    page = c.get(j["url"]).text
    assert "No text in this PDF" in page and "Add transaction from this document" in page and "Kept as a document" in page
    # Remove it: the import and the stored file are gone
    docs_before = json.loads((data / "documents.json").read_text())
    assert c.post(f"/api/import/{j['id']}/remove").json() == {"ok": True}
    assert j["id"] not in {i["id"] for i in json.loads((data / "imports.json").read_text())}
    assert len(json.loads((data / "documents.json").read_text())) == len(docs_before) - 1
    # a file with rows still opens its review
    assert up(EAC.name, EAC.read_bytes())["kind"] == "rows"


def test_transaction_filters_with_blank_values_and_type_chips(client):
    c, _ = client
    for row in ({"date": "2024-01-02", "kind": "BUY", "symbol": "ACME", "qty": "10", "price": "5"},
                {"date": "2025-03-04", "kind": "SELL", "symbol": "ACME", "qty": "4", "price": "6"},
                {"date": "2025-05-06", "kind": "BUY", "symbol": "OTHR", "qty": "1", "price": "9"}):
        assert c.post("/api/txns", json={"row": dict(currency="USD", **row)}).status_code == 200
    count = lambda url: int(re.search(r"(\d+) events?", c.get(url).text).group(1))
    assert count("/transactions") == 3
    assert count("/transactions?year=&symbol=&q=&stc=&transfers=&ev=") == 3       # blank values: not set
    assert count("/transactions?year=2025&stc=") == 2 and count("/transactions?symbol=ACME&year=") == 2
    assert count("/transactions?q=OTHR") == 1
    html = c.get("/transactions?year=2025&symbol=ACME").text
    chips = [h.replace("&amp;", "&") for h in re.findall(r'class="chip[^"]*" href="([^"]+)"', html)]
    assert chips and all("=&" not in h and not h.endswith("=") for h in chips)       # only the filters that are set
    sell = next(h for h in chips if "ev=sale" in h)
    assert count(sell) == 1 and "year=2025" in sell and "symbol=ACME" in sell


def test_transaction_search_finds_symbol_and_amounts(client):
    c, _ = client
    c.post("/api/txns", json={"row": {"date": "2024-12-26", "kind": "SELL", "symbol": "ACME", "qty": "40", "price": "240",
                                      "fees": "0.27", "currency": "USD"}})
    c.post("/api/txns", json={"row": {"date": "2024-01-02", "kind": "BUY", "symbol": "ACME", "qty": "100", "price": "50",
                                      "currency": "USD"}})
    count = lambda q: int(re.search(r"(\d+) events?", c.get("/transactions", params={"q": q}).text).group(1))
    assert count("acme") == 2 and count("9,600") == 1 and count("$9600.00") == 1 and count("0.27") == 1
    assert count("5,000") == 1 and count("zzz") == 0


def test_exchange_rate_on_transactions_page_and_excel(client):
    import io
    from openpyxl import load_workbook
    c, _ = client
    add = lambda row: c.post("/api/txns", json={"row": row, "reason": "test"})
    add({"date": "2025-03-03", "kind": "BUY", "symbol": "FXQ", "qty": "10", "price": "100", "fees": "5",
         "currency": "USD"})
    add({"date": "2025-09-15", "kind": "SELL", "symbol": "FXQ", "qty": "4", "price": "120", "currency": "USD",
         "fx": "1.40"})
    add({"date": "2025-04-01", "kind": "BUY", "symbol": "CADQ", "qty": "2", "price": "50", "currency": "CAD"})
    page = c.get("/transactions?year=2025").text
    assert "US$1 = C$1.3500 · Bank of Canada, Mar 3, 2025" in page           # FixedFx: the day itself
    assert "US$1 = C$1.4000 · your override" in page
    assert page.count('class="muted ev-fx"') == 2                               # nothing for the CAD purchase
    wb = load_workbook(io.BytesIO(c.get("/export/2025.xlsx").content))
    tx = list(wb["Transactions 2025"].iter_rows(values_only=True))
    head = tx[0]
    col = {h: head.index(h) for h in ("symbol", "kind", "FX rate (to CAD)", "FX date used", "Rate source",
                                      "Value CAD (qty × price, or amount)", "Fees CAD")}
    rows = {(r[col["symbol"]], r[col["kind"]]): r for r in tx[1:]}
    buy = rows[("FXQ", "BUY")]
    assert float(buy[col["FX rate (to CAD)"]]) == 1.35 and buy[col["Rate source"]] == "Bank of Canada"
    assert float(buy[col["Value CAD (qty × price, or amount)"]]) == 1350.0 and float(buy[col["Fees CAD"]]) == 6.75
    assert str(buy[col["FX date used"]])[:10] == "2025-03-03"
    assert rows[("FXQ", "SELL")][col["Rate source"]] == "your override"
    assert float(rows[("CADQ", "BUY")][col["FX rate (to CAD)"]]) == 1.0
    sales = list(wb["Sales (Sched 3-G)"].iter_rows(values_only=True))
    sh = sales[0]
    sale = sales[1]
    assert sale[sh.index("Currency")] == "USD" and float(sale[sh.index("FX rate (to CAD)")]) == 1.40
    assert sale[sh.index("Rate source")] == "your override"



def _recon_store(tmp_path, rows):
    from acb.web.store import Store
    st = Store(tmp_path / "data")
    for r in rows:
        st.add({"symbol": "ACME", "currency": "USD", **r}, "test")
    f = tmp_path / "AdjustedCostBase.ca.Acme.2026-01-01.csv"
    f.write_text((FIX / "AdjustedCostBase.ca.Acme.2026-01-01.csv").read_text())
    return st, [f]


def test_reconcile_pairs_rows_and_explains_differences(tmp_path):
    from acb.web import events, services
    st, files = _recon_store(tmp_path, [
        # their Buy of 2 on Jan 10 at US$375 (rate 0.75 -> 1.3333): the app has the vest 2 days earlier, 3 vested and
        # 1 sold to cover, at the same price but another rate
        {"date": "2024-01-08", "kind": "VEST", "qty": "3", "price": "375", "lot": "G1"},
        {"date": "2024-01-08", "kind": "SELL", "qty": "1", "price": "375", "lot": "G1"},
        {"date": "2024-07-15", "kind": "SPLIT", "qty": "10"},
        {"date": "2023-05-01", "kind": "BUY", "qty": "5", "price": "100"},          # before their history
        {"date": "2025-02-01", "kind": "BUY", "qty": "7", "price": "100"},          # not in theirs
    ])                                                                               # their Aug 1 sale: not in the app
    snap = services.snapshot(st, FixedFx("1.35"))
    rc = events.reconcile(snap, files, "ACME")
    by = {(p.status, p.date.isoformat()): p for p in rc.pairs}
    vest = by[("differs", "2024-01-08")]
    assert [t.kind for t in vest.ours] == [Kind.VEST] and [t.qty for t in vest.stc] == [D(1)]
    why = " ".join(vest.reasons)
    assert "Dated 2 days apart" in why and "full vest (3 shares) and the 1 sold to cover" in why
    assert "Exchange rate: AdjustedCostBase.ca 1.3333, app 1.3500" in why and "Price per share" not in why
    assert ("match", "2024-07-15") in by                                             # "Split (10-for-1)" ↔ SPLIT 10
    assert "Not in the app" in " ".join(by[("theirs_only", "2024-08-01")].reasons)
    assert "Before the AdjustedCostBase.ca history starts" in " ".join(by[("info", "2023-05-01")].reasons)
    assert "Not in AdjustedCostBase.ca" in " ".join(by[("ours_only", "2025-02-01")].reasons)
    assert rc.count("theirs_only") == 1 and rc.count("ours_only") == 1


def test_reconcile_prefers_the_pairing_that_matches_every_grant(tmp_path):
    """Two grants the same day, 22 and 25 kept: the app's gross 25 (22 kept + 3 sold to cover) must not take the
    AdjustedCostBase.ca row of 25, or the 22 is left unmatched."""
    from acb.web import events, services
    from acb.web.store import Store
    st = Store(tmp_path / "data")
    for r in ({"date": "2025-09-15", "kind": "VEST", "qty": "25", "price": "500", "lot": "A"},
              {"date": "2025-09-15", "kind": "SELL", "qty": "3", "price": "500", "lot": "A"},
              {"date": "2025-09-15", "kind": "VEST", "qty": "28", "price": "500", "lot": "B"},
              {"date": "2025-09-15", "kind": "SELL", "qty": "3", "price": "500", "lot": "B"}):
        st.add({"symbol": "ACME", "currency": "USD", "fx": "1.35", **r}, "test")
    head = (FIX / "AdjustedCostBase.ca.Acme.2026-01-01.csv").read_text().split('"2024-Jan-10"')[0]
    f = tmp_path / "AdjustedCostBase.ca.Acme.2026-01-01.csv"
    f.write_text(head + '"2025-Sep-15","Buy","14850.00","22","675.00","","","22","14850.00","14850.00","675.00","",'
                 '"Yes","0.7407","11000.00",,\n"2025-Sep-15","Buy","16875.00","25","675.00","","","47","16875.00",'
                 '"31725.00","675.00","","Yes","0.7407","12500.00",,\n')
    rc = events.reconcile(services.snapshot(st, FixedFx("1.35")), [f], "ACME")
    assert [p.status for p in rc.pairs] == ["match", "match"]
    assert sorted((p.their_qty, p.ours[0].qty) for p in rc.pairs) == [(D(22), D(25)), (D(25), D(28))]


def test_holding_after_each_transaction_counts_the_whole_history(client):
    c, data = client
    from acb.web.store import Store
    st = Store(data)
    for d, k, q in (("2024-01-05", "BUY", "10"), ("2025-02-03", "BUY", "5"), ("2025-03-03", "SELL", "3")):
        st.add({"date": d, "kind": k, "symbol": "ACME", "qty": q, "price": "20", "currency": "CAD"})
    import re
    cells = lambda html: re.findall(r'<td class="n">(\d+(?:\.\d+)?)</td>', html)
    rows = c.get("/transactions?view=rows&year=2025").text      # the 2024 purchase is filtered out, still counted
    assert "Holding after" in rows and cells(rows)[:2] == ["3", "12"] and cells(rows)[3:5] == ["5", "15"]
    evs = c.get("/transactions?year=2025").text
    assert "Holding after" in evs and ">12<" in evs and ">15<" in evs


def test_pre_split_counts_beside_the_split_adjusted_ones(client):
    c, data = client
    from acb.web.store import Store
    st = Store(data)
    for d, k, q, p in (("2023-12-01", "BUY", "520", "99.88"), ("2024-03-01", "SELL", "20", "120"),
                       ("2024-12-02", "SELL", "100", "170")):
        st.add({"date": d, "kind": k, "symbol": "AVGO", "qty": q, "price": p, "currency": "CAD"})
    rows = c.get("/transactions?view=rows").text
    assert "AVGO 10-for-1 split · Jul 15, 2024" in rows
    assert rows.index("split · Jul 15, 2024") < rows.index("2024-03-01")      # the marker sits above pre-split rows
    assert rows.index("2024-12-02") < rows.index("split · Jul 15, 2024")
    assert "52 before split" in rows and "50 before split" in rows and "2 before split" in rows   # qty and holding
    evs = c.get("/transactions").text
    assert "AVGO 10-for-1 split" in evs and "52 before split" in evs
    year = c.get("/years/2024").text
    assert "2 before split (on your slip)" in year and year.count("before split (on your slip)") == 1
    from openpyxl import load_workbook
    import io
    wb = load_workbook(io.BytesIO(c.get("/export/2024.xlsx").content))
    sales = list(wb["Sales (Sched 3-G)"].iter_rows(values_only=True))
    col = sales[0].index("Shares on broker slip (before split)")
    assert [r[col] for r in sales[1:3]] in ([2, None], [None, 2])


def _recon_custom(tmp_path, ours, theirs):
    """ours: app rows; theirs: (date 'YYYY-Mon-DD', shares, US$ price, memo) Buy rows at rate 0.75 (C$ = US$/0.75)."""
    from acb.web import events, services
    from acb.web.store import Store
    st = Store(tmp_path / "data")
    for r in ours:
        st.add({"symbol": "ACME", "currency": "USD", "fx": "1.3333", **r}, "test")
    head = (FIX / "AdjustedCostBase.ca.Acme.2026-01-01.csv").read_text().split('"2024-Jan-10"')[0]
    body, bal, acb = "", D(0), D(0)
    for d, q, p, memo in theirs:
        usd = D(q) * D(p)
        cad = (usd / D("0.75")).quantize(D("0.01"))
        bal += D(q); acb += cad
        body += (f'"{d}","Buy","{cad}","{q}","{cad / D(q):.2f}","","","{bal}","{cad}","{acb}","{acb / bal:.2f}",'
                 f'"{memo}","Yes","0.75","{usd:.2f}",,\n')
    f = tmp_path / "AdjustedCostBase.ca.Acme.2026-01-01.csv"
    f.write_text(head + body)
    return events.reconcile(services.snapshot(st, FixedFx("1.35")), [f], "ACME")


def test_reconcile_uses_the_price_to_tell_a_vest_from_an_espp_purchase(tmp_path):
    rc = _recon_custom(tmp_path, [
        {"date": "2025-09-15", "kind": "VEST", "qty": "25", "price": "364.09"},
        {"date": "2025-09-12", "kind": "ESPP", "qty": "25", "price": "359.87"}],
        [("2025-Sep-13", "25", "364.09", ""),          # closer to the ESPP purchase, but at the vest's market value
         ("2025-Sep-16", "25", "359.87", "")])         # closer to the vest, but at the ESPP market value
    got = sorted((p.theirs[0]["date"].day, p.ours[0].kind.value) for p in rc.pairs)
    assert got == [(13, "VEST"), (16, "ESPP")] and all(p.status == "match" for p in rc.pairs), \
        [(p.status, p.reasons) for p in rc.pairs]


def test_reconcile_reads_their_memo_and_warns_when_it_disagrees(tmp_path):
    rc = _recon_custom(tmp_path / "a", [
        {"date": "2025-03-14", "kind": "ESPP", "qty": "10", "price": "100"},
        {"date": "2025-03-14", "kind": "VEST", "qty": "10", "price": "100"}],
        [("2025-Mar-14", "10", "100", "RSU release")])
    (m,) = [p for p in rc.pairs if p.theirs]
    assert m.status == "match" and m.ours[0].kind == Kind.VEST
    rc = _recon_custom(tmp_path / "b", [{"date": "2025-12-15", "kind": "BUY", "qty": "20", "price": "100"}],
                       [("2025-Dec-15", "20", "100", "ESPP")])
    (p,) = rc.pairs
    assert p.status == "differs" and "Their memo says an ESPP purchase, but this row pairs with a purchase" in \
        " ".join(p.reasons)
