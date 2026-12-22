"""A Fidelity RSU confirmation has priority over the year-end report, which has priority over Schwab's copy. Made-up data."""
from decimal import Decimal

import pytest
from fastapi.testclient import TestClient

from acb.models import Kind
from acb.web import copies, services
from acb.web.app import create_app
from acb.web.store import Store
from test_equal_vests import FX, take
from test_fidelity import _rsu_conf, _year_end_2025
from test_transaction_numbers import stage


@pytest.fixture
def st(tmp_path):
    return Store(tmp_path / "data")


@pytest.fixture
def web(st):
    return TestClient(create_app(st.root, fx=FX), headers={"x-acb": "1"})


YE = _year_end_2025(espp=False)


def conf(grant="TESTG2", got="100", netted="54", fmv="$150.00000", n="5A5AAA", day="MAR/15/2025"):
    return _rsu_conf(got, netted, "AVGO", day, fmv, grant) + f"REF # 25074-{n}\nPARTICIPANT NO.\n"


def vests(st):
    return sorted((str(t.date), int(t.qty), f"{t.price:.2f}", t.source.split(":")[1]) for t in st.txns() if t.kind == Kind.VEST)


def names(st, qty):
    t = next(t for t in st.txns() if t.kind == Kind.VEST and t.qty == qty)
    return sorted(d["name"] for d in st.documents_for(t.source))


BOTH = [("2025-03-14", 37, "150.00", "ye"), ("2025-03-15", 46, "150.00", "rsu")]


def test_the_confirmation_takes_the_place_of_the_report(st, monkeypatch):
    take(st, stage(st, monkeypatch, YE, "ye.pdf"))
    acb = services.snapshot(st, FX).results["AVGO"].acb
    rec = stage(st, monkeypatch, conf(), "c.pdf")
    assert rec["status"] == "accepted" and "Mar 15, 2025 (the year-end report said Mar 14, 2025)" in rec["outcome"]["lines"][0]
    assert "priority over the year-end report" in rec["outcome"]["message"]
    assert vests(st) == BOTH and names(st, 46) == ["c.pdf", "ye.pdf"]
    assert "trans. no. 5A5AAA" in next(t.note for t in st.txns() if t.qty == 46)
    assert services.snapshot(st, FX).results["AVGO"].acb == acb                 # same shares and value
    again = stage(st, monkeypatch, YE, "ye again.pdf")                          # not "deleted earlier", and nothing comes back
    assert {r["status"] for r in again["rows"]} == {"already_imported"}
    assert vests(st) == BOTH and st.deleted() == []


def test_the_order_of_the_files_does_not_matter(st, monkeypatch):
    take(st, stage(st, monkeypatch, conf(), "c.pdf"))
    take(st, stage(st, monkeypatch, YE, "ye.pdf"))
    assert vests(st) == BOTH


@pytest.mark.parametrize("first", ["ye", "conf"])
def test_both_waiting_at_the_same_time(st, monkeypatch, first):
    y, c = stage(st, monkeypatch, YE, "ye.pdf"), stage(st, monkeypatch, conf(), "c.pdf")
    for r in ((y, c) if first == "ye" else (c, y)):
        take(st, r)                                                             # accepted without opening the review again
    assert vests(st) == BOTH and "c.pdf" in names(st, 46)


def earlier(st, monkeypatch, text, name="w.pdf"):
    """Uploaded with an earlier version: waiting, with "you can press Discard"."""
    with monkeypatch.context() as m:
        m.setattr(Store, "_confirm_vests", lambda self, *a: {})
        m.setattr(Store, "_ask_value", lambda self, *a: [])
        return stage(st, monkeypatch, text, name)


def test_waiting_files_finish_when_the_import_page_opens(st, web, monkeypatch):
    take(st, stage(st, monkeypatch, YE, "ye.pdf"))
    assert earlier(st, monkeypatch, conf())["status"] == "staged"
    assert web.post("/api/settle-waiting", json={}).json()["changed"] == 1
    assert vests(st) == BOTH and names(st, 46) == ["w.pdf", "ye.pdf"]
    html = web.get("/import").text
    assert "1 waiting file is done" in html and "data-auto-post" not in html
    assert web.post("/api/settle-waiting", json={}).json()["changed"] == 0


def test_a_mixed_waiting_file_is_settled_only_once(st, web, monkeypatch):
    take(st, stage(st, monkeypatch, YE, "ye.pdf"))
    earlier(st, monkeypatch, conf() + conf("NEWG", "20", "5", n="5A5BBB", day="JUN/16/2025"))
    assert web.post("/api/settle-waiting", json={}).json()["changed"] == 1
    assert web.post("/api/settle-waiting", json={}).json()["changed"] == 0       # else the page would reload forever
    take(st, st.reclassify(st.pending_imports()[0]["id"]))
    assert vests(st) == [*BOTH, ("2025-06-16", 15, "150.00", "rsu")]


def test_a_rounding_difference_is_settled(st, monkeypatch):
    take(st, stage(st, monkeypatch, YE, "ye.pdf"))
    assert stage(st, monkeypatch, conf(fmv="$150.00400"), "c.pdf")["status"] == "accepted"
    assert next(t.price for t in st.txns() if t.qty == 46) == Decimal("150.004")


@pytest.mark.parametrize("ye_first", [True, False])
@pytest.mark.parametrize("use", [True, False])
def test_another_market_value_is_asked(st, web, monkeypatch, ye_first, use):
    a, b = (YE, conf(fmv="$151.00000")) if ye_first else (conf(fmv="$151.00000"), YE)
    take(st, stage(st, monkeypatch, a, "a.pdf"))
    rec = stage(st, monkeypatch, b, "b.pdf")
    assert rec["status"] == "staged"
    assert web.post("/api/settle-waiting", json={}).json()["changed"] == 0       # never decided for the person
    rec = st.reclassify(rec["id"])
    row = next(r for r in rec["rows"] if r.get("ask"))
    assert row["status"] == "possible_duplicate" and not row["include"]
    seen = next(r for r in copies.explain(st, rec)["rows"] if r.get("ask"))
    assert "changes your ACB" in seen["difference"] and "price" in seen["diff"] and seen["there"][0]["file"] == "a.pdf"
    picked = [{**r["row"], "_status": r["status"]} for r in rec["rows"] if r["include"] or use and r.get("ask")]
    assert web.post(f"/api/import/{rec['id']}/accept", json={"rows": picked}).status_code == 200
    (kept,) = [v for v in vests(st) if v[1] == 46]
    assert kept[2] == ("151.00" if ye_first == use else "150.00") and len(vests(st)) == 2
    assert names(st, 46) == ["a.pdf", "b.pdf"]
    assert stage(st, monkeypatch, b, "b.pdf")["status"] != "staged" or not any(
        r.get("ask") for r in st.reclassify(st.pending_imports()[0]["id"])["rows"])             # the same file: not asked again


def test_equal_vests_of_two_awards_keep_their_own(st, monkeypatch):
    two = YE.replace("RSU Vesting 80.00", "RSU Vesting 100.00").replace("Distribution 80.00 150.00 37.00 43.00", "Distribution 100.00 150.00 46.00 54.00")
    take(st, stage(st, monkeypatch, two, "ye.pdf"))
    take(st, stage(st, monkeypatch, conf("TESTG1", n="5A5CCC"), "g1.pdf"))
    assert sorted((t.lot, t.source.split(":")[1]) for t in st.txns()) == [("TESTG1@2025-03-15", "rsu"), ("TESTG2@2025-03-14", "ye")]
    take(st, stage(st, monkeypatch, conf("TESTG2"), "g2.pdf"))
    assert [v[1] for v in vests(st)] == [46, 46] and {t.source.split(":")[1] for t in st.txns()} == {"rsu"}


def test_another_award_is_not_taken_for_it(st, monkeypatch):
    take(st, stage(st, monkeypatch, YE, "ye.pdf"))
    assert stage(st, monkeypatch, conf("OTHERG"), "c.pdf")["status"] == "staged"        # you decide
    assert [v[3] for v in vests(st)] == ["ye", "ye"]


def test_the_same_confirmation_again_has_nothing_to_review(st, monkeypatch):
    take(st, stage(st, monkeypatch, conf(), "c.pdf"))
    rec = stage(st, monkeypatch, conf(), "copy of c.pdf")
    assert rec["status"] == "accepted" and rec["outcome"]["kind"] == "completed" and len(vests(st)) == 1
    st.delete(st.txns()[0].source, "mine")
    assert stage(st, monkeypatch, conf(), "c3.pdf")["rows"][0]["status"] == "deleted_before" and vests(st) == []


# ---------- a row already there: keep, replace or add both ----------
def reviewed(st, monkeypatch, text, name):
    rec = st.reclassify(stage(st, monkeypatch, text, name)["id"])
    return rec, copies.explain(st, rec)["rows"]


def send(web, rec, picks):
    """picks: {shares: "replace" or "add"}; the other rows are left alone."""
    rows = [{**r["row"], "_status": r["status"], "_replace": picks[r["row"]["qty"]] == "replace"}
            for r in rec["rows"] if r["row"]["qty"] in picks]
    return web.post(f"/api/import/{rec['id']}/accept", json={"rows": rows})


def test_replace_takes_the_files_values_and_counts_once(st, web, monkeypatch):
    take(st, stage(st, monkeypatch, conf(), "c.pdf"))
    rec, rows = reviewed(st, monkeypatch, YE, "ye.pdf")
    assert next(r["choices"] for r in rows if r["row"]["qty"] == "46") == ["keep", "replace", "add"]
    j = send(web, rec, {"46": "replace"}).json()
    assert (j["added"], j["replaced"]) == (0, 1) and vests(st) == [("2025-03-14", 46, "150.00", "ye")]
    assert names(st, 46) == ["c.pdf", "ye.pdf"] and st.deleted() == []
    assert next(r for r in st.staged(rec["id"])["rows"] if r["row"]["qty"] == "46")["replaced"]
    assert web.get(f"/import/{rec['id']}").status_code == 200
    stage(st, monkeypatch, conf(), "c.pdf")                                      # the same file again: your choice stays
    assert vests(st) == [("2025-03-14", 46, "150.00", "ye")]


def test_keep_changes_nothing(st, web, monkeypatch):
    take(st, stage(st, monkeypatch, conf(), "c.pdf"))
    rec, _ = reviewed(st, monkeypatch, YE, "ye.pdf")
    send(web, rec, {})
    assert vests(st) == [BOTH[1]]


def test_added_twice_is_found_and_fixed_on_the_dashboard(st, web, monkeypatch):
    take(st, stage(st, monkeypatch, conf(), "c.pdf"))
    rec, _ = reviewed(st, monkeypatch, YE, "ye.pdf")
    send(web, rec, {"46": "add", "37": "add"})
    assert len(vests(st)) == 3
    (item,) = [i for i in services.health(st, services.snapshot(st, FX)) if i["level"] == "error"]
    assert "its Fidelity confirmation and again from the year-end report" in item["detail"]
    assert web.post("/api/fix-duplicates", json={}).json()["fixed"] == 1
    assert vests(st) == BOTH and names(st, 46) == ["c.pdf", "ye.pdf"] and st.deleted() == []
    assert not [i for i in services.health(st, services.snapshot(st, FX)) if i["level"] == "error"]


def test_two_real_vests_are_not_called_duplicates(st, monkeypatch):
    take(st, stage(st, monkeypatch, YE, "ye.pdf"))
    rec = stage(st, monkeypatch, conf("OTHERG"), "c.pdf")
    st.accept(rec["id"], [{**r["row"], "_status": r["status"]} for r in rec["rows"]])
    assert len(vests(st)) == 3 and services.duplicates(st.txns()) == []


def test_replace_is_refused_where_it_is_not_offered(st, web, monkeypatch):
    take(st, stage(st, monkeypatch, YE, "ye.pdf"))
    rec, rows = reviewed(st, monkeypatch, YE + "\n", "ye2.pdf")
    assert all(r["choices"] == [] and r["fixed"] for r in rows)                  # the same rows: nothing to choose
    assert send(web, rec, {"46": "replace"}).status_code == 400 and len(vests(st)) == 2


def test_a_copy_from_schwab_has_no_choice_and_a_blank_never_replaces_a_value(st):
    vest = {"date": "2025-03-14", "kind": "VEST", "symbol": "AVGO", "qty": "46", "price": "150", "currency": "USD"}
    st.add({**vest, "source": "fidelity:ye:rsu:x", "account": "Fidelity"})
    by = {t.source: t for t in st.txns()}
    row = lambda **k: {"row": {**vest, "source": "other:1", **k}, "status": "already_imported", "match": ["fidelity:ye:rsu:x"]}
    assert st.choices(row(date="2025-03-17", source="schwab-eac:1"), by) == []
    assert st.choices(row(date="2025-03-17"), by) == ["keep", "replace", "add"]
    assert st.choices(row(date="2025-03-17", price="0"), by) == ["keep", "add"]
    assert st.choices(row(), by) == ["keep", "add"]                             # same values: replacing changes nothing
