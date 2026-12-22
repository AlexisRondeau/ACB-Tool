"""The province's tax rate and forms, and exporting transactions. Made-up holdings."""
import csv
import io
from decimal import Decimal

import pytest
from fastapi.testclient import TestClient
from openpyxl import load_workbook

from acb import provinces
from acb.fx import FixedFx
from acb.web import export, services
from acb.web.app import create_app
from acb.web.store import Store

FX = FixedFx("1.25")


@pytest.fixture
def app(tmp_path):
    st = Store(tmp_path / "d")
    st.add({"date": "2025-03-03", "kind": "VEST", "symbol": "ACME", "qty": "10", "price": "100", "currency": "USD", "account": "Plan", "note": "=HYPERLINK(1)"})
    st.add({"date": "2025-06-02", "kind": "SELL", "symbol": "ACME", "qty": "4", "price": "120", "fees": "2", "currency": "USD", "account": "Broker"})
    st.add({"date": "2026-02-02", "kind": "BUY", "symbol": "MPLE", "qty": "8", "price": "50", "currency": "CAD"})
    st.add({"date": "2025-07-02", "kind": "DIVIDEND", "symbol": "ACME", "amount": "6", "currency": "USD"})
    return TestClient(create_app(str(tmp_path / "d"), fx=FX), headers={"x-acb": "1"}, base_url="http://127.0.0.1"), st


def rows(r):
    assert r.status_code == 200 and r.content.startswith(b"\xef\xbb\xbf")
    return list(csv.DictReader(io.StringIO(r.content.decode("utf-8-sig"))))


FORM = {"inclusion_rate": "50%"}


def test_the_rate_follows_the_province_until_typed(app):
    c, st = app
    assert st.settings()["marginal_rate"] == "0.5331"
    assert c.post("/api/settings", json={"province": "ON"}).status_code == 200
    assert st.settings()["marginal_rate"] == "0.5353" and "53.53%" in c.get("/").text
    c.post("/api/settings", json={"province": "AB", "marginal_rate": "36%"})
    assert st.settings()["marginal_rate"] == "0.36"
    c.post("/api/settings", json={"province": "NS"})
    assert st.settings()["marginal_rate"] == "0.36"                       # their own rate stays
    c.post("/api/settings", json={"province": "NS", "marginal_rate": "54%"})
    assert 'marginal_rate = "auto"' in (st.root / "settings.toml").read_text()    # so next year's rate applies
    assert c.post("/api/settings", json={"province": "XX"}).status_code == 400


def test_the_old_default_saved_with_another_province_is_corrected(app):
    _, st = app
    (st.root / "settings.toml").write_text('marginal_rate = "0.5331"\nprovince = "BC"\n')
    assert st.settings()["marginal_rate"] == "0.535"
    (st.root / "settings.toml").write_text('marginal_rate = "0.4826"\nprovince = "BC"\n')
    assert st.settings()["marginal_rate"] == "0.4826"


def test_every_province_has_a_name_and_a_rate():
    assert set(provinces.NAMES) == set(provinces.TOP_RATES) and len(provinces.NAMES) == 13
    assert all(Decimal("0.44") < r < Decimal("0.55") for r in provinces.TOP_RATES.values())


@pytest.mark.parametrize("province", ["QC", "ON"])
def test_quebec_forms_only_for_quebec(app, province):
    c, st = app
    c.post("/api/settings", json={"province": province})
    snap = services.snapshot(st, FX)
    wb = load_workbook(io.BytesIO(export.excel(st, FX, 2025)))
    excel = " ".join(str(v) for ws in wb for r in ws.iter_rows(values_only=True) for v in r if ws.title != "Change log") + " ".join(wb.sheetnames)
    loss = services.whatif(st, FX, "ACME", Decimal(1), Decimal(10), "USD", None)
    everything = " ".join([c.get("/years/2025").text.split("<main")[1].split("<footer")[0], export.summary_html(st, FX, 2025), excel, str(loss["notes"])])
    for name in ("Québec", "RL-3", "RL-1", "TP-1", "Schedule G", "3-G"):
        assert (name in everything) == (province == "QC"), name
    assert "Schedule 3" in everything and "T1A" in everything and snap.txns


def test_export_everything_with_cad_amounts_running_acb_and_gain(app):
    c, _ = app
    r = rows(c.get("/export/transactions.csv"))
    assert [x["Type"] for x in r] == ["RSU vest", "Sale", "Dividend", "Purchase"]
    vest, sale, div, buy = r
    assert (vest["Value CAD"], vest["ACB after (CAD)"], vest["ACB per share (CAD)"], vest["Broker"]) == ("1250", "1250", "125", "Plan")
    assert (sale["Share price (USD)"], sale["Price CAD"], sale["Fees CAD"], sale["Value CAD"]) == ("120", "150", "2.5", "600")
    assert (sale["Gain/(loss) CAD"], sale["Shares held after"], sale["ACB after (CAD)"]) == ("97.5", "6", "750")
    assert div["Value CAD"] == "7.5" and div["Gain/(loss) CAD"] == ""
    assert buy["Share price (USD)"] == "40" and buy["FX rate (to CAD)"] == "1"           # C$50 at 1.25
    assert vest["Notes"] == "'=HYPERLINK(1)"                                          # never runs as a formula


def test_export_follows_the_filters_of_both_views(app):
    c, _ = app
    assert len(rows(c.get("/export/transactions.csv?year=2025"))) == 3
    r = c.get("/export/transactions.csv?ev=sale&symbol=ACME&year=2025")
    assert [x["Type"] for x in rows(r)] == ["Sale"] and rows(r)[0]["Gain/(loss) CAD"] == "97.5"
    assert "ACB_transactions_2025_ACME_" in r.headers["content-disposition"]
    assert [x["Type"] for x in rows(c.get("/export/transactions.csv?view=rows&kind=BUY"))] == ["Purchase"]
    page = c.get("/transactions?year=2025&ev=sale").text
    assert "/export/transactions.xlsx?ev=sale&amp;year=2025" in page and "Only the 1 event shown" in page
    assert "All your transactions" in c.get("/transactions").text
    assert "/export/transactions.csv?kind=BUY&amp;view=rows" in c.get("/transactions?view=rows&kind=BUY").text


def test_export_excel(app):
    c, _ = app
    ws = load_workbook(io.BytesIO(c.get("/export/transactions.xlsx").content)).active
    assert ws.max_row == 5 and ws["A1"].value == "Date" and ws["C3"].value == "ACME" and ws["R3"].value == 97.5
    assert ws["U2"].data_type == "s" and c.get("/export/transactions.exe").status_code == 404
    assert c.get("/export/2025.xlsx").status_code == 200


def test_transfers_only_when_shown(app):
    c, st = app
    st.add({"date": "2025-08-01", "kind": "TRANSFER", "symbol": "ACME", "qty": "2", "currency": "USD"})
    assert "Transfer" not in {x["Type"] for x in rows(c.get("/export/transactions.csv"))}
    assert len(rows(c.get("/export/transactions.csv?transfers=1"))) == 5
