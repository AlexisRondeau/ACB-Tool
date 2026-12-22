"""Two awards of the same size vesting the same day: Schwab lists both, Fidelity has one file per award. Made-up data."""
import re

import pytest
from fastapi.testclient import TestClient

from acb.fx import FixedFx
from acb.models import Kind
from acb.web import services
from acb.web import store as store_mod
from acb.web.app import create_app
from acb.web.store import Store
from test_audit import eac
from test_fidelity import _rsu_conf

FX = FixedFx("1.35")


def lapse(award, qty="50", tax="27", net="23", day="09/16/2024"):
    return [{"Date": day, "Action": "Lapse", "Symbol": "ACME", "Description": "Restricted Stock Lapse", "Quantity": qty},
            {"AwardDate": "01/01/2024", "AwardId": award, "FairMarketValuePrice": "$100.00", "SalePrice": "",
             "SharesSoldWithheldForTaxes": tax, "NetSharesDeposited": net, "Taxes": "$1.00"}]


def schwab(st, *awards):
    return take(st, st.stage(*eac([r for a in awards for r in lapse(a)])))


def pdf(st, monkeypatch, *grants, name=None):
    text = "".join(_rsu_conf("50", "27", day="SEP/15/2024", fmv="$100.00", symbol="ACME", grant=g) for g in grants)
    monkeypatch.setattr(store_mod.pdf_text, "extract_text", lambda p: text)
    name = name or "-".join(grants) + ".pdf"
    return take(st, st.stage(name, b"%PDF-1.4 " + name.encode()))


def take(st, rec):
    if rec["status"] == "staged":
        st.accept(rec["id"], [{**r["row"], "_status": r["status"]} for r in rec["rows"] if r["include"]])
    return rec


def shares(st):
    return services.snapshot(st, FX).results["ACME"].shares


def problems(st):
    return [i for i in services.health(st, services.snapshot(st, FX)) if "twice" in i["title"] or "mistake" in i["title"]]


@pytest.fixture
def st(tmp_path):
    return Store(tmp_path / "data")


@pytest.fixture
def web(st):
    return TestClient(create_app(st.root, fx=FX), headers={"x-acb": "1"})


STEPS = {"schwab": lambda st, mp: schwab(st, "A1", "A2"), "g1": lambda st, mp: pdf(st, mp, "G1"),
         "g2": lambda st, mp: pdf(st, mp, "G2"), "both": lambda st, mp: pdf(st, mp, "G1", "G2"),
         "again": lambda st, mp: take(st, st.stage("EquityAwardsCenter_Transactions_9.csv",
                                                   eac(lapse("A1") + lapse("A2") + lapse("A0", day="03/15/2024"))[1]))}


@pytest.mark.parametrize("order", ["schwab g1", "g1 schwab", "schwab g1 g2", "g1 schwab g2", "g1 g2 schwab", "schwab both",
                                   "both schwab", "schwab g1 g1", "schwab g1 g1 g2", "schwab both g1"])
def test_every_order_keeps_both_awards(st, monkeypatch, order):
    for step in order.split():
        STEPS[step](st, monkeypatch)
    assert shares(st) == 46 and problems(st) == []
    assert services.fix_duplicates(st) == 0 and shares(st) == 46


@pytest.mark.parametrize("order", ["schwab g1 again", "g1 schwab again", "g1 schwab g2 again", "schwab again g1"])
def test_a_longer_schwab_export_adds_only_its_new_vest(st, monkeypatch, order):
    for step in order.split():
        STEPS[step](st, monkeypatch)
    assert shares(st) == 69 and problems(st) == []


def test_both_files_waiting_together(tmp_path, monkeypatch):
    monkeypatch.setattr(store_mod.pdf_text, "extract_text", lambda p: _rsu_conf(
        "50", "27", day="SEP/15/2024", fmv="$100.00", symbol="ACME", grant="G1"))
    for first in (0, 1):
        s = Store(tmp_path / str(first))
        recs = [s.stage(*eac(lapse("A1") + lapse("A2"))), s.stage("g1.pdf", b"%PDF-1.4 g1")]
        for r in (recs[first], recs[1 - first]):
            take(s, s.staged(r["id"]))
        assert shares(s) == 46 and problems(s) == []


def test_a_real_duplicate_is_still_found(st):
    add = lambda src, day, acct: st.add({"date": day, "kind": "VEST", "symbol": "ACME", "qty": "23", "price": "100", "currency": "USD",
                                         "account": acct, "source": src})
    add("fidelity:rsu:x", "2024-09-15", "Fidelity Stock Plan")
    add("schwab-eac:y", "2024-09-16", "Schwab Equity Awards")
    (p,) = problems(st)
    assert "counted twice" in p["title"]
    assert services.fix_duplicates(st) == 1 and shares(st) == 23 and problems(st) == []


def damaged(st, monkeypatch):
    """What the earlier version's "Fix: remove the duplicates" left behind: both of Schwab's vests gone, one from Fidelity."""
    schwab(st, "A1", "A2")
    pdf(st, monkeypatch, "G1")
    (left,) = [t for t in st.txns() if t.source.startswith("schwab-eac:")]
    st.delete(left.source, "Schwab's copy of a vest that happened at Fidelity Stock Plan (fidelity:rsu:x)")
    assert shares(st) == 23
    return left


def test_the_removed_vest_is_restored_in_one_click(st, web, monkeypatch):
    left = damaged(st, monkeypatch)
    (p,) = problems(st)
    assert p["title"] == "1 vest was removed by mistake"
    assert "Schwab lists 2 vests of 23 shares on 2024-09-16, but only 1 is counted" in p["detail"]
    assert "/api/restore-vests/restore" in web.get("/").text
    assert web.post("/api/restore-vests/restore", json={}).json() == {"ok": True, "changed": 1}
    assert shares(st) == 46 and problems(st) == [] and services.fix_duplicates(st) == 0
    assert left.source in {t.source for t in st.txns()} and st.audit(1)[0]["reason"].startswith("restored")
    pdf(st, monkeypatch, "G2")                                    # the other confirmation then takes its place
    assert shares(st) == 46 and problems(st) == []


def test_the_other_confirmation_also_solves_it(st, monkeypatch):
    damaged(st, monkeypatch)
    pdf(st, monkeypatch, "G2")
    assert shares(st) == 46 and problems(st) == []


def test_not_missing_stops_the_message(st, web, monkeypatch):
    damaged(st, monkeypatch)
    assert web.post("/api/restore-vests/keep-out", json={}).json() == {"ok": True, "changed": 1}
    assert shares(st) == 23 and problems(st) == []
    assert web.post("/api/restore-vests/other", json={}).status_code == 404


def test_a_vest_you_deleted_yourself_is_not_called_a_mistake(st, monkeypatch):
    schwab(st, "A1", "A2")
    pdf(st, monkeypatch, "G1")
    (left,) = [t for t in st.txns() if t.source.startswith("schwab-eac:")]
    st.delete(left.source, "typed in by hand elsewhere")
    assert problems(st) == []


def test_deleting_the_fidelity_vest_is_not_called_a_mistake(st, monkeypatch):
    schwab(st, "A1")
    pdf(st, monkeypatch, "G1")
    st.delete(st.txns()[0].source, "test")
    assert problems(st) == []


def duplicate(st):
    for src, day, acct in (("fidelity:rsu:x", "2024-09-15", "Fidelity Stock Plan"), ("schwab-eac:y", "2024-09-16", "Schwab Equity Awards"),
                           ("schwab-eac:z", "2024-09-20", "Schwab Equity Awards"), ("schwab-eac:w", "2024-12-16", "Schwab Equity Awards")):
        st.add({"date": day, "kind": "VEST", "symbol": "ACME", "qty": "23" if src[-1] in "xy" else "7", "price": "100",
                "currency": "USD", "account": acct, "source": src})


def test_view_transactions_opens_the_filtered_page_with_both_rows_labelled(st, web):
    duplicate(st)
    (p,) = problems(st)
    href = next(a["href"] for a in p["actions"] if a["label"] == "View transactions")
    assert href == "/transactions?symbol=ACME&year=2024&month=9&dup=1"
    html = web.get(href).text
    assert "2 events" in html and "Counted twice: the fix removes this" in html and "Counted twice: this one stays" in html
    assert "3 events" in web.get("/transactions?year=2024&month=9").text
    raw = web.get("/transactions?view=rows&year=2024&month=9&dup=1").text
    assert "2 shown" in raw and raw.count('class="pill error dup-label"') == 2
    csv = web.get("/export/transactions.csv?view=rows&year=2024&month=9&dup=1").text
    assert len(csv.strip().splitlines()) == 3


def test_raw_rows_stay_raw_when_filtered_and_views_keep_the_filters(st, web):
    duplicate(st)
    raw = web.get("/transactions?view=rows&year=2024&month=9&until=2024-09-30").text
    form = re.search(r'<form class="filters".*?</form>', raw, re.S).group(0)
    assert '<input type="hidden" name="view" value="rows">' in form and 'name="until" value="2024-09-30"' in form
    assert 'href="/transactions?view=rows">Reset' in form
    back = re.search(r'href="([^"]*)">← Back', raw).group(1)
    assert "month=9" in back and "year=2024" in back and "view" not in back
    link = re.search(r'href="([^"]*)">show raw', web.get("/transactions?year=2024&month=9&symbol=ACME").text).group(1)
    assert all(x in link for x in ("view=rows", "month=9", "year=2024", "symbol=ACME"))
    assert "Duplicates only" in raw


def test_no_duplicates_filter_when_there_are_none(st, web, monkeypatch):
    schwab(st, "A1")
    assert "Duplicates only" not in web.get("/transactions").text + web.get("/transactions?view=rows").text
