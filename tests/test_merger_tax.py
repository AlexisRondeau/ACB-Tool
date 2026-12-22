"""US tax that E*TRADE withheld on the VMware merger cash: not tax on a dividend. Made-up numbers."""
import io
from decimal import Decimal as D

import pytest
from fastapi.testclient import TestClient
from openpyxl import load_workbook

from acb import journal
from acb.fx import FixedFx
from acb.importers import etrade
from acb.web import export, services
from acb.web.app import create_app
from acb.web.store import Store

FX = FixedFx("1.35")


@pytest.fixture
def web(tmp_path):
    st = Store(tmp_path / "d")
    st.add({"date": "2021-03-01", "kind": "BUY", "symbol": "VMW", "qty": "200", "price": "100", "currency": "USD", "source": "t:1"})
    for t in etrade.merger_rows(D(100), D(100), us_tax=D("2137.50")):
        st.add(journal.txn_to_row(t))
    st.add({"date": "2023-12-29", "kind": "DIVIDEND", "symbol": "AVGO", "amount": "100", "currency": "USD", "source": "t:2"})
    st.add({"date": "2023-12-29", "kind": "WITHHOLDING", "symbol": "AVGO", "amount": "15", "currency": "USD", "source": "t:3"})
    return TestClient(create_app(st.root, fx=FX), headers={"x-acb": "1"}), st


def test_it_is_apart_from_dividends_and_the_gain_is_the_same(web):
    c, st = web
    snap = services.snapshot(st, FX)
    (line,) = services.income(snap, FX, 2023)
    assert (line.symbol, line.gross_cad, line.withheld_cad) == ("AVGO", D("135.00"), D("20.25"))
    assert services.vmware_tax(snap, FX, 2023)["cad"] == D("2885.625") and services.vmware_tax(snap, FX, 2024) is None
    numbers = services.year_numbers(snap, FX, 2023)
    assert numbers["withheld"] == "2905.88" or numbers["withheld"] == "2905.87"      # a year already filed doesn't look changed
    vmw = [d for s, d in services.dispositions(snap, 2023) if s == "VMW"]
    assert abs(sum(d.proceeds for d in vmw) - (D(14250) + D("25.2") * D("979.50")) * D("1.35")) < 1      # the cash is in the sale
    html = c.get("/years/2023").text
    assert 'id="merger-tax"' in html and "2,137.50 USD" in html and "report the cash as a dividend" in html
    assert 'id="merger-tax"' not in c.get("/years/2024").text


def test_transactions_and_exports_do_not_call_it_a_dividend(web):
    c, st = web
    html = c.get("/transactions?symbol=VMW").text
    assert "US tax on the VMware merger cash" in html and ">Dividend<" not in html
    wb = load_workbook(io.BytesIO(export.excel(st, FX, 2023)))
    kinds = [r[2].value for r in wb["Dividends & foreign tax"].iter_rows(min_row=2) if r[1].value == "VMW"]
    assert kinds == ["US tax on the VMware merger cash (not a dividend)"]
    summary = [str(r[0].value) for r in wb["Summary"].iter_rows()]
    assert any("VMware merger cash" in x for x in summary) and "  VMW foreign tax withheld" not in summary
    assert "US tax withheld on the VMware merger cash" in export.summary_html(st, FX, 2023)


def test_checklist_can_be_reviewed_and_the_refund_reminder_dismissed(web):
    c, st = web
    item = next(i for i in services.checklist(st, services.snapshot(st, FX), 2023) if "VMware merger" in i["title"])
    assert item["level"] == "warn"
    assert c.post("/api/years/2023/review", json={"key": item["key"]}).status_code == 200
    item = next(i for i in services.checklist(st, services.snapshot(st, FX), 2023) if "VMware merger" in i["title"])
    assert item["level"] == "reviewed"
    assert "of US tax back" in c.get("/").text
    assert c.post("/api/settings/hide-merger-refund", json={}).status_code == 200
    assert "of US tax back" not in c.get("/").text


def test_nothing_shows_without_the_tax_or_once_refunded(web):
    c, st = web
    st.add({"date": "2026-05-01", "kind": "WITHHOLDING", "symbol": "VMW", "amount": "-2137.50", "currency": "USD", "source": "t:4"})
    assert "of US tax back" not in c.get("/").text
    assert "refunded" in c.get("/transactions?symbol=VMW").text
    html = c.get("/years/2026").text
    assert "merger cash: refunded" in html and "report the cash as a dividend" not in html
    st.delete("t:4", "x")
    st.delete(next(t.source for t in st.txns() if t.kind.value == "WITHHOLDING" and t.symbol == "VMW"), "x")
    assert "of US tax back" not in c.get("/").text and 'id="merger-tax"' not in c.get("/years/2023").text
