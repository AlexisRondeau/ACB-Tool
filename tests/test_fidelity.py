"""Fidelity NetBenefits custom transaction summary (made-up numbers, both PDF text layouts)."""
from datetime import date
from decimal import Decimal as D

from acb.importers import fidelity
from acb.models import Kind, Txn

HEAD = "Fidelity Stock Plan Services\nCustom transaction summary\nDividend income\nStock sales\n"
LINES = HEAD + """AVGO: BROADCOM INC COM
Date sold or transferred
Date acquired
Quantity
Cost basis
Proceeds
Gain/loss
Stock source*
Aug-13-2024
Dec-15-2023
30.0000
$3,000.00
$4,500.00
+ $1,500.00 USD
RS
Aug-13-2024
Mar-15-2024
20.0000
$2,000.00
$3,000.00
+ $1,000.00 USD
RS
Apr-09-2025
Sep-13-2024
25.0000
$2,500.00
$4,000.00
+ $1,500.00 USD
SP
"""
SPACED = HEAD + ("AVGO: BROADCOM INC COM\nDate sold or transferred Date acquired Quantity Cost basis Proceeds Gain/loss Stock source*\n"
                 "Aug-13-2024 Dec-15-2023 30.0000 $3,000.00 $4,500.00 + $1,500.00 USD RS\n"
                 "Aug-13-2024 Mar-15-2024 20.0000 $2,000.00 $3,000.00 + $1,000.00 USD RS\n"
                 "Apr-09-2025 Sep-13-2024 25.0000 $2,500.00 $4,000.00 + $1,500.00 USD SP\n")


def test_sales_are_grouped_per_day_and_espp_rebuilt_from_sp_lots():
    for text in (LINES, SPACED):
        assert fidelity.detect(text)
        txns, warnings = fidelity.parse_text(text, "x.pdf")
        sells = [t for t in txns if t.kind == Kind.SELL]
        assert [(t.date, t.qty, t.price) for t in sells] == [(date(2024, 8, 13), D("50"), D("150")),
                                                              (date(2025, 4, 9), D("25"), D("160"))]
        espp = [t for t in txns if t.kind == Kind.ESPP]
        assert len(espp) == 1 and espp[0].date == date(2024, 9, 13) and espp[0].qty == 25 and espp[0].amount == 2500
        assert all(t.symbol == "AVGO" and t.account == "Fidelity Stock Plan" for t in txns)
        assert len({t.source for t in txns}) == len(txns)
        assert any("2 RSU lot(s)" in w for w in warnings)


def test_espp_fmv_comes_from_a_nearby_vest_or_is_asked_for():
    txns, _ = fidelity.parse_text(LINES)
    vest = Txn(date=date(2024, 9, 16), kind=Kind.VEST, symbol="AVGO", qty=D("10"), price=D("167.69"))
    assert fidelity.fill_espp_fmv(txns, [vest]) == []
    espp = [t for t in txns if t.kind == Kind.ESPP][0]
    assert espp.price == D("167.69") and "RSU vest of 2024-09-16" in espp.note
    txns, _ = fidelity.parse_text(LINES)
    notes = fidelity.fill_espp_fmv(txns, [])
    assert notes and "enter the fair market value" in notes[0]


def test_borrowed_espp_value_is_flagged_until_confirmed_or_changed(tmp_path):
    from fastapi.testclient import TestClient
    from acb import journal
    from acb.fx import FixedFx
    from acb.web.app import create_app
    from acb.web.store import Store
    txns, _ = fidelity.parse_text(LINES)
    vest = Txn(date=date(2024, 9, 16), kind=Kind.VEST, symbol="AVGO", qty=D("10"), price=D("167.69"), source="v1")
    fidelity.fill_espp_fmv(txns, [vest])
    espp = [t for t in txns if t.kind == Kind.ESPP][0]
    assert fidelity.borrowed_fmv(espp) == date(2024, 9, 16)
    store = Store(tmp_path / "data")
    journal.write(store.journal_path, [vest, espp])
    c = TestClient(create_app(tmp_path / "data", fx=FixedFx("1.35")), headers={"x-acb": "1"})
    page = c.get("/").text
    assert "ESPP purchase(s) use the market value of a nearby RSU vest" in page and "The values are right" in page
    assert "use the market value of a nearby RSU vest" in c.get(f"/years/{espp.date.year}").text
    assert c.post("/api/espp-values/confirm").json()["updated"] == 1
    assert "nearby RSU vest" not in c.get("/").text
    assert fidelity.CONFIRMED_FMV in Store(tmp_path / "data").get(espp.source).note
    # a price changed by hand isn't the borrowed one any more
    espp.price = D("170.01")
    assert fidelity.borrowed_fmv(espp) is None
