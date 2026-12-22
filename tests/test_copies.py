"""An import's duplicates: which transaction each one repeats, from which file, and what happened to it. Made-up data."""
import json
import re

import pytest
from fastapi.testclient import TestClient

from acb.fx import FixedFx
from acb.web import copies
from acb.web.app import create_app
from acb.web.store import Store
from test_audit import ACBCA_HEAD                                        # noqa: F401  (same made-up header)

HDR = '"Date","Action","Symbol","Description","Quantity","Price","Fees & Comm","Amount"\n'
SELL = '"{day}","Sell","ACME","ACME CORP","{qty}","${price}","$0.05","$999.95"\n'


def sale(day, qty, price="100.00"):
    return SELL.format(day=day, qty=qty, price=price)


@pytest.fixture
def app(tmp_path):
    return TestClient(create_app(tmp_path / "data", fx=FixedFx("1.35")), headers={"x-acb": "1"}), Store(tmp_path / "data")


def upload(c, letter, text):
    r = c.post("/api/upload", content=(HDR + text).encode(), headers={"x-filename": f"Individual_XXX999_Transactions_{letter}.csv"})
    assert r.status_code == 200, r.text
    return r.json()["id"]


def page(c, iid):
    html = c.get(f"/import/{iid}").text
    return html, json.loads(re.search(r'id="rows-json">(.*?)</script>', html, re.S).group(1))


def accept(c, st, iid, also=()):
    rows = [{**r["row"], "_status": r["status"]} for r in st.staged(iid)["rows"] if r["include"] or r["row"]["date"] in also]
    return c.post(f"/api/import/{iid}/accept", json={"rows": rows}).json()


def test_copies_are_grouped_by_the_file_they_came_from(app):
    c, st = app
    accept(c, st, upload(c, "A", sale("03/02/2026", 10) + sale("03/10/2026", 5)))
    accept(c, st, upload(c, "B", sale("04/02/2026", 7)))
    iid = upload(c, "C", (sale("03/02/2026", 10) + sale("03/10/2026", 5) + sale("04/02/2026", 7)).replace("CORP", "INC") + sale("05/04/2026", 3))
    html, d = page(c, iid)
    titles = {f["title"].split(", imported")[0]: len(f["rows"]) for f in d["folds"]}
    assert titles == {"already in from Individual_XXX999_Transactions_A.csv": 2, "already in from Individual_XXX999_Transactions_B.csv": 1}
    there = d["rows"][d["folds"][0]["rows"][0]]["there"][0]
    assert there["file"].endswith("_A.csv") and c.get(f"/documents/{there['doc']}").status_code == 200
    assert c.get(f"/api/txns/{there['source']}").json()["row"]["symbol"] == "ACME"
    assert "1 new" in html and "3 already there" in html


def test_the_same_file_again_says_so_and_its_rows_cant_be_ticked(app):
    c, st = app
    accept(c, st, upload(c, "A", sale("03/02/2026", 10)))
    html, d = page(c, upload(c, "A", sale("03/02/2026", 10)))
    assert "from this same file" in d["folds"][0]["title"] and d["rows"][0]["fixed"] and "Nothing new in this file" in html


def test_a_possible_duplicate_says_what_differs(app):
    c, st = app
    accept(c, st, upload(c, "A", sale("03/02/2026", 10) + sale("06/02/2026", 4)))
    _, d = page(c, upload(c, "B", sale("03/03/2026", 10, "101.00") + sale("06/03/2026", 4)))
    by = {r["row"]["date"]: r for r in d["rows"]}
    both, day = by["2026-03-03"], by["2026-06-03"]
    assert both["status"] == "possible_duplicate" and not d["folds"]             # stays in the list, not folded
    assert both["diff"] == ["date", "price"] and both["difference"] == "Different date and price."
    assert both["cells"]["price"] == "US$101.00" and both["there"][0]["cells"]["price"] == "US$100.00"
    assert day["diff"] == ["date"] and day["difference"].startswith("Only the date differs")


def test_summary_and_details_after_the_import(app):
    c, st = app
    accept(c, st, upload(c, "A", sale("03/02/2026", 10) + sale("06/02/2026", 4)))
    iid = upload(c, "B", (sale("03/02/2026", 10) + sale("06/03/2026", 4)).replace("CORP", "INC") + sale("07/02/2026", 1))
    j = accept(c, st, iid)
    assert (j["added"], j["already"], j["not_added"]) == (1, 1, 1)
    text = " ".join(re.sub(r"<[^>]+>", " ", c.get("/import").text).split())
    assert "1 already there, 1 skipped by you" in text and f'href="/import/{iid}"' in c.get("/import").text
    html, d = page(c, iid)
    assert {r["row"]["date"]: r["result"] for r in d["rows"]} == {"2026-03-02": "already", "2026-06-03": "skipped", "2026-07-02": "added"}
    assert "Import details" in html and 'id="accept-btn"' not in html and not d["staged"]


def test_ticked_duplicate_is_added_and_a_late_copy_names_its_file(app):
    c, st = app
    a, b = upload(c, "A", sale("03/02/2026", 10)), upload(c, "B", sale("03/02/2026", 10).replace("CORP", "INC"))
    accept(c, st, a)
    j = accept(c, st, b)                                       # both were waiting: the second one was "new" at upload
    assert (j["added"], j["already"], j["not_added"]) == (0, 1, 0)
    _, d = page(c, b)
    assert "_A.csv" in d["folds"][0]["title"]
    j = accept(c, st, upload(c, "C", sale("03/03/2026", 10)), also=["2026-03-03"])
    assert (j["added"], j["already"], j["not_added"]) == (1, 0, 0)


def test_a_match_deleted_since_is_no_longer_shown(app):
    c, st = app
    accept(c, st, upload(c, "A", sale("03/02/2026", 10)))
    iid = upload(c, "B", sale("03/02/2026", 10).replace("CORP", "INC") + sale("07/02/2026", 1))
    accept(c, st, iid)
    st.delete(next(t.source for t in st.txns() if t.date.month == 3), "test")
    _, d = page(c, iid)
    row = next(r for r in d["rows"] if r["row"]["date"] == "2026-03-02")
    assert row["there"] == [] and d["folds"][0]["title"] == "already in your transactions"


def test_entered_by_hand(app):
    c, st = app
    c.post("/api/txns", json={"row": {"date": "2026-03-02", "kind": "SELL", "symbol": "ACME", "qty": "10", "price": "100",
                                      "fees": "0.05", "currency": "USD"}})
    _, d = page(c, upload(c, "A", sale("03/02/2026", 10)))
    assert d["folds"][0]["title"] == "already in, entered by hand"


def test_rows_left_out_before_the_review_are_listed_too(tmp_path, monkeypatch):
    """A summary whose sale is already in from a trade confirmation: no row to review, but the details say where it is."""
    from test_etrade import CONFIRMATIONS, _gl, _stage_pdf
    st = Store(tmp_path / "data")
    conf = _stage_pdf(st, monkeypatch, CONFIRMATIONS)
    st.accept(conf["id"], [{**r["row"], "_status": "new"} for r in conf["rows"]])
    f = _gl(tmp_path)
    rec = st.stage(f.name, f.read_bytes())
    assert rec["left_out"] and all(r["match"] for r in rec["left_out"])
    seen = copies.explain(st, st.reclassify(rec["id"]))
    left = [r for fold in seen["folds"] for r in fold["left"]]
    assert len(left) == len(rec["left_out"]) and all(r["there"][0]["file"] == "TradeConfirmations.pdf" and r["fixed"] for r in left)


def test_a_confirmation_that_completes_a_sale_names_it(tmp_path, monkeypatch):
    from test_etrade import CONFIRMATIONS, _gl, _stage_pdf
    st = Store(tmp_path / "data")
    f = _gl(tmp_path)
    rec = st.stage(f.name, f.read_bytes())
    st.accept(rec["id"], [{**r["row"], "_status": "new"} for r in rec["rows"]])
    conf = _stage_pdf(st, monkeypatch, CONFIRMATIONS)
    assert conf["left_out"] and all(x["match"][0] in {t.source for t in st.txns()} for x in conf["left_out"])


def test_a_vest_already_in_names_the_vest(tmp_path, monkeypatch):
    from acb.web import store as store_mod
    from test_fidelity import _rsu_conf
    st = Store(tmp_path / "data")
    st.add({"date": "2024-06-13", "kind": "VEST", "symbol": "ACME", "qty": "200", "price": "50", "currency": "USD"})
    monkeypatch.setattr(store_mod.pdf_text, "extract_text", lambda path: _rsu_conf() + _rsu_conf(day="DEC/13/2024"))
    rec = st.stage("confs.pdf", b"%PDF-1.4 confs", "")
    seen = copies.explain(st, st.reclassify(rec["id"]))
    june = next(r for r in seen["rows"] if r["status"] == "already_imported")
    assert june["there"][0]["cells"]["date"] == "2024-06-13" and "number of shares" in june["difference"]


def test_names_from_files_cant_run_as_code(app):
    c, st = app
    c.post("/api/txns", json={"row": {"date": "2026-03-02", "kind": "SELL", "symbol": "ACME", "qty": "10", "price": "100",
                                      "currency": "USD", "account": "</script><script>alert(1)</script>"}})
    html, _ = page(c, upload(c, "A", sale("03/03/2026", 10)))
    assert "<script>alert(1)" not in html


# ---------------------------------------------------------------- Fidelity has priority over Schwab's copy
def schwab_copy(st, day="2024-06-17", price="50", n=1):
    st.add({"date": day, "kind": "VEST", "symbol": "ACME", "qty": "200", "sell_to_cover_qty": "80", "price": price, "currency": "USD",
            "account": "Schwab Equity Awards", "source": f"schwab-eac:copy{n}"})


def fidelity(st, monkeypatch, *confs, name="rsu.pdf"):
    from acb.web import store as store_mod
    monkeypatch.setattr(store_mod.pdf_text, "extract_text", lambda path: "".join(confs))
    return st.stage(name, b"%PDF-1.4 " + name.encode(), "")


def vests(st):
    return sorted((t.date.isoformat(), str(t.qty), f"{t.price.normalize():f}", t.source.split(":")[0]) for t in st.txns() if t.kind.value == "VEST")


def test_fidelity_vest_takes_the_place_of_schwabs_copy_without_a_review(app, monkeypatch):
    from test_fidelity import _rsu_conf
    c, st = app
    schwab_copy(st, price="49")
    rec = fidelity(st, monkeypatch, _rsu_conf())                           # Fidelity: Jun 14 at 50
    assert vests(st) == [("2024-06-14", "120", "50", "fidelity")]
    assert rec["status"] == "accepted" and rec["outcome"]["kind"] == "completed"
    line = rec["outcome"]["lines"][0]
    assert "Jun 14, 2024 (Schwab's copy said Jun 17, 2024)" in line and "market value corrected to US$50 (Schwab's copy said US$49)" in line
    (t,) = st.txns()
    assert [d["name"] for d in st.documents_for(t.source)] == ["rsu.pdf"] and [d["source"] for d in st.deleted()] == ["schwab-eac:copy1"]
    html, d = page(c, rec["id"])
    assert "1 already there" in html and "Nothing to do" in d["rows"][0]["why"]
    assert d["folds"][0]["title"] == "already in from Schwab's copy of your plan history"
    fidelity(st, monkeypatch, _rsu_conf(), name="again.pdf")               # the same vest again changes nothing
    assert vests(st) == [("2024-06-14", "120", "50", "fidelity")]


def test_only_the_new_vest_of_a_mixed_file_is_left_to_review(app, monkeypatch):
    from test_fidelity import _rsu_conf
    c, st = app
    schwab_copy(st)
    rec = fidelity(st, monkeypatch, _rsu_conf(), _rsu_conf(day="DEC/13/2024"))
    assert vests(st) == [("2024-06-14", "120", "50", "fidelity")] and rec["status"] == "staged"
    html, d = page(c, rec["id"])
    assert "1 new" in html and "1 already there" in html
    assert "Schwab's copy" in next(r for r in d["rows"] if r["row"]["date"] == "2024-06-14")["why"]
    j = accept(c, st, rec["id"])
    assert (j["added"], j["already"]) == (1, 1) and len(vests(st)) == 2


def test_a_vest_deleted_earlier_is_still_your_decision(app, monkeypatch):
    from test_fidelity import _rsu_conf
    c, st = app
    rec = fidelity(st, monkeypatch, _rsu_conf())
    accept(c, st, rec["id"])
    st.delete(st.txns()[0].source, "test")
    schwab_copy(st)
    rec = fidelity(st, monkeypatch, _rsu_conf(), name="again.pdf")
    assert rec["rows"][0]["status"] == "deleted_before" and vests(st)[0][3] == "schwab-eac"
    assert any("This file has priority" in w for w in rec["warnings"])


def test_two_copies_and_two_vests_stay_two(app, monkeypatch):
    from test_fidelity import _rsu_conf
    _, st = app
    schwab_copy(st, n=1); schwab_copy(st, n=2)
    fidelity(st, monkeypatch, _rsu_conf(grant="G1"), _rsu_conf(grant="G2"))
    assert vests(st) == [("2024-06-14", "120", "50", "fidelity")] * 2


def test_the_page_its_scripts_and_the_app_are_tied_together():
    from pathlib import Path
    html = (Path(__file__).parents[1] / "web" / "index.html").read_text()
    build = (Path(__file__).parents[1] / "scripts" / "build_web.py").read_text()
    for x in ("__ZIP_SHA__", "__SRI_app.js__", "__SRI_bridge.js__"):
        assert html.count(x) == 1
    assert "__ZIP_SHA__" in build and "__SRI_{name}__" in build
