"""Trades and vests with equal values: told apart by the transaction number of their confirmation. Made-up data."""
import pytest
from fastapi.testclient import TestClient

from acb.fx import FixedFx
from acb.models import Kind
from acb.web import copies, services
from acb.web import store as store_mod
from acb.web.app import create_app
from acb.web.store import Store
from test_equal_vests import FX, lapse, schwab, take
from test_audit import eac
from test_etrade import _conf_ms
from test_fidelity import LINES, _rsu_conf, _sale_conf


@pytest.fixture
def st(tmp_path):
    s = Store(tmp_path / "data")
    s.add({"date": "2022-01-03", "kind": "BUY", "symbol": "AVGO", "qty": "1000", "price": "50", "currency": "USD", "source": "seed:1"})
    return s


@pytest.fixture
def web(st):
    return TestClient(create_app(st.root, fx=FX), headers={"x-acb": "1"})


def stage(st, monkeypatch, text, name):
    monkeypatch.setattr(store_mod.pdf_text, "extract_text", lambda p: text)
    return st.stage(name, b"%PDF-1.4 " + name.encode())


def sale(n="", **k):
    return _sale_conf("30", "150.0000", "0.10", **k) + (f"REF # 24226-{n}\n" if n else "")


def vest(n, grant="G1", day="SEP/15/2024", fmv="$100.00"):
    return _rsu_conf("50", "27", day=day, fmv=fmv, symbol="ACME", grant=grant) + f"REF # 24260-{n}\nPARTICIPANT NO.\n"


def sold(st):
    return sum(t.qty for t in st.txns() if t.kind == Kind.SELL)


def vested(st):
    return sorted((str(t.date), int(t.qty), t.source.split(":")[0]) for t in st.txns() if t.kind == Kind.VEST)


def titles(st):
    return [i["title"] for i in services.health(st, services.snapshot(st, FX)) if i["level"] == "error"]


def test_two_equal_sales_with_different_numbers_are_two(st, monkeypatch):
    for name, n in (("a.pdf", "1A1AAA"), ("b.pdf", "1A1BBB"), ("a again.pdf", "1A1AAA"), ("b again.pdf", "1A1BBB")):
        take(st, stage(st, monkeypatch, sale(n), name))
    assert sold(st) == 60 and titles(st) == []


def test_waiting_together_and_in_one_file(st, monkeypatch):
    a, b = stage(st, monkeypatch, sale("1A1AAA"), "a.pdf"), stage(st, monkeypatch, sale("1A1BBB"), "b.pdf")
    for r in (b, a):
        take(st, st.reclassify(r["id"]))
    assert sold(st) == 60
    rec = take(st, stage(st, monkeypatch, sale("1A1AAA") + sale("1A1BBB") + sale("1A1CCC") + sale("1A1CCC"), "all.pdf"))
    assert [r["status"] for r in rec["rows"]] == ["already_imported", "already_imported", "new", "already_imported"]
    assert sold(st) == 90


def test_same_grant_and_day_two_distributions(st, monkeypatch):
    for name, n in (("a.pdf", "2A2AAA"), ("b.pdf", "2A2BBB"), ("b2.pdf", "2A2BBB")):
        take(st, stage(st, monkeypatch, vest(n), name))
    assert vested(st) == [("2024-09-15", 23, "fidelity")] * 2 and titles(st) == []


@pytest.mark.parametrize("text", [sale(), _conf_ms("12/11/2023", "12/13/2023", "2", "1,000.10", "9.95", "0.03")])
def test_without_a_number_you_decide(st, web, monkeypatch, text):
    take(st, stage(st, monkeypatch, text, "a.pdf"))
    before = sold(st)
    rec = stage(st, monkeypatch, text, "b.pdf")
    (row,) = rec["rows"]
    assert row["status"] == "possible_duplicate" and not row["include"] and "no transaction number" in row["why"]
    seen = copies.explain(st, st.reclassify(rec["id"]))["rows"][0]
    assert seen["there"][0]["file"] == "a.pdf" and "second one" in seen["difference"] and not seen["fixed"]
    j = web.post(f"/api/import/{rec['id']}/accept", json={"rows": [{**row["row"], "_status": row["status"]}]}).json()
    assert j["added"] == 1 and sold(st) == 2 * before
    monkeypatch.setattr(store_mod.pdf_text, "extract_text", lambda p: text)
    again = st.stage("b.pdf", b"%PDF-1.4 b.pdf")                               # the very same file: nothing to decide
    assert [r["status"] for r in again["rows"]] == ["already_imported"]


def test_the_same_trade_twice_in_one_file_without_a_number(st, monkeypatch):
    one = _conf_ms("12/11/2023", "12/13/2023", "2", "1,000.10", "9.95", "0.03")
    rec = stage(st, monkeypatch, one + one, "both.pdf")
    a, b = rec["rows"]
    assert (a["status"], b["status"]) == ("new", "possible_duplicate") and a["row"]["source"] != b["row"]["source"]
    seen = copies.explain(st, st.reclassify(rec["id"]))["rows"][1]
    assert seen["there"][0]["here"] and not seen["fixed"]
    st.accept(rec["id"], [{**r["row"], "_status": r["status"]} for r in rec["rows"]])
    assert sold(st) == 40                                                      # 2 x 2 shares, before the 10-for-1 split


def test_a_summary_still_counts_the_day_once(st, monkeypatch):
    for name, text in (("sum.pdf", LINES), ("a.pdf", _sale_conf("25", "150.0000", "0.10") + "REF # 1-1A1AAA\n"),
                       ("b.pdf", _sale_conf("25", "150.0000", "0.10") + "REF # 1-1A1BBB\n")):
        take(st, stage(st, monkeypatch, text, name))
    assert sum(t.qty for t in st.txns() if t.kind == Kind.SELL and str(t.date) == "2024-08-20") == 50
    assert not st.missed_trades(st.txns()) and not services.duplicates(st.txns())


def earlier(st, monkeypatch, texts):
    """What earlier versions left: no transaction numbers noted, and the second equal one taken for the first."""
    for i, text in enumerate(texts):
        take(st, stage(st, monkeypatch, text, f"{i}.pdf"))
    rows, seen = [], set()
    for t in st.txns():
        t.note = t.note.split(" | trans. no.")[0]
        if t.source.split(":")[0] == "seed" or (key := (t.kind, t.date, t.lot)) not in seen:
            rows.append(t)
            seen.add(None if t.source.startswith("seed") else key)
    st._save(rows)


@pytest.mark.parametrize("texts, count, before, after", [
    ([sale("1A1AAA"), sale("1A1BBB"), sale("1A1BBB")], sold, 30, 60),
    ([vest("2A2AAA"), vest("2A2BBB")], lambda s: len(vested(s)), 1, 2)])
def test_a_missed_one_is_found_and_added_in_one_click(st, web, monkeypatch, texts, count, before, after):
    earlier(st, monkeypatch, texts)
    assert count(st) == before and titles(st) == ["1 imported transaction is not counted"]
    assert "/api/missed-trades/add" in web.get("/").text
    assert web.post("/api/missed-trades/add", json={}).json() == {"ok": True, "changed": 1}
    assert count(st) == after and titles(st) == []
    for i, text in enumerate(texts):                                           # and importing them again adds nothing
        take(st, stage(st, monkeypatch, text, f"again{i}.pdf"))
    assert count(st) == after and titles(st) == []


def test_missed_one_can_be_left_out_or_was_deleted(st, web, monkeypatch):
    earlier(st, monkeypatch, [sale("1A1AAA"), sale("1A1BBB")])
    web.post("/api/missed-trades/keep-out", json={})
    assert titles(st) == [] and sold(st) == 30
    assert web.post("/api/missed-trades/x", json={}).status_code == 404


def test_deleting_one_of_two_yourself_is_not_a_problem(st, monkeypatch):
    for name, n in (("a.pdf", "1A1AAA"), ("b.pdf", "1A1BBB")):
        take(st, stage(st, monkeypatch, sale(n), name))
    st.delete([t.source for t in st.txns() if t.kind == Kind.SELL][1], "mine")
    assert titles(st) == []


# ------------------------------------------------ files waiting since before Fidelity had priority
def waiting(st, monkeypatch, *texts):
    """Uploaded with an earlier version: a question about Schwab's copy, instead of taking its place."""
    with monkeypatch.context() as m:
        m.setattr(Store, "_take_over", lambda self, *a: {})
        return [stage(st, monkeypatch, t, f"w{i}.pdf") for i, t in enumerate(texts)]


@pytest.mark.parametrize("day, fmv", [("SEP/15/2024", "$100.004"), ("SEP/16/2024", "$100.00")])
def test_waiting_files_are_done_when_the_import_page_opens(st, web, monkeypatch, day, fmv):
    schwab(st, "A1", "A2")
    recs = waiting(st, monkeypatch, vest("2A2AAA", "G1", day, fmv), vest("2A2BBB", "G2", day, fmv))
    assert all(r["status"] == "staged" for r in recs)
    html = web.get("/import").text
    assert "2 files waiting" in html and 'data-auto-post="/api/settle-waiting"' in html
    assert 'data-auto-post="/api/settle-waiting"' in web.get(f"/import/{recs[0]['id']}").text
    assert web.post("/api/settle-waiting", json={}).json() == {"ok": True, "changed": 2}
    assert [v[2] for v in vested(st)] == ["fidelity"] * 2 and titles(st) == []
    html = web.get("/import").text
    assert "2 waiting files are done" in html and "waiting for your review" not in html.lower() and "data-auto-post" not in html
    assert web.get(f"/import/{recs[0]['id']}").status_code == 200
    assert all(st.documents_for(t.source) for t in st.txns() if t.kind == Kind.VEST)
    web.post("/api/settled/seen", json={})
    assert "waiting files are done" not in web.get("/import").text


def test_a_waiting_vest_you_deleted_earlier_still_waits(st, web, monkeypatch):
    take(st, stage(st, monkeypatch, vest("2A2AAA"), "a.pdf"))
    st.delete(next(t.source for t in st.txns() if t.kind == Kind.VEST), "mine")
    schwab(st, "A1")
    waiting(st, monkeypatch, vest("2A2AAA"))
    assert web.post("/api/settle-waiting", json={}).json()["changed"] == 0
    assert "1 file waiting" in web.get("/import").text and [v[2] for v in vested(st)] == ["schwab-eac"]


def test_a_new_vest_in_a_waiting_file_still_waits(st, web, monkeypatch):
    schwab(st, "A1")
    waiting(st, monkeypatch, vest("2A2AAA") + vest("2A2BBB", "G2", "DEC/15/2024"))
    assert web.post("/api/settle-waiting", json={}).json()["changed"] == 1
    html = web.get("/import").text
    assert "1 vest updated" in html and "1 file waiting" in html
    take(st, st.reclassify(st.pending_imports()[0]["id"]))
    assert len(vested(st)) == 2 and titles(st) == []
