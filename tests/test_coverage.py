"""The "What's missing" check: every ESPP purchase and RSU vest without its market value names the file that fixes it.
Made-up data only."""
from datetime import date
from decimal import Decimal as D

from acb.importers import etrade, fidelity
from acb.models import Kind, Txn
from acb.web import services


def espp(day, qty, price, paid, account="Fidelity Stock Plan", source="fidelity:x", note=""):
    return Txn(date=day, kind=Kind.ESPP, symbol="ACME", qty=D(qty), price=D(price), amount=D(paid),
               account=account, source=source, note=note)


def test_espp_at_market_value_is_complete():
    assert services.coverage([espp(date(2024, 3, 14), "10", "150", "1275")]) == []


def test_espp_at_the_price_paid_names_the_broker_record():
    gaps = services.coverage([espp(date(2023, 3, 14), "10", "127.50", "1275", account="E*TRADE", source="etrade:a"),
                              espp(date(2024, 9, 13), "10", "127.50", "1275", account="Schwab", source="schwab:b"),
                              espp(date(2025, 3, 14), "10", "127.50", "1275")])
    assert [g["year"] for g in gaps] == [2023, 2024, 2025]
    assert all("price paid" in g["text"] and g["espp"] for g in gaps)
    assert "Benefit History" in gaps[0]["fix"] and "Equity Award" in gaps[1]["fix"]
    assert "year-end investment report for 2025" in gaps[2]["fix"]


def test_espp_without_value_or_with_borrowed_value_is_listed():
    gaps = services.coverage([espp(date(2024, 3, 14), "10", "127.50", "1275", note=fidelity.ESPP_FMV_NOTE)])
    assert len(gaps) == 1 and "rebuilt from your sales" in gaps[0]["text"]
    assert "2024" in gaps[0]["fix"]


def test_vests_without_value_name_the_release_confirmation():
    vests = [Txn(date=date(2024, 6, 14), kind=Kind.VEST, symbol="ACME", qty=D("8"), account="E*TRADE", source="etrade:v",
                 note=etrade.RELEASE_FMV_NOTE),
             Txn(date=date(2024, 6, 14), kind=Kind.VEST, symbol="ACME", qty=D("8"), price=D("50"), account="E*TRADE",
                 source="etrade:w"),
             Txn(date=date(2023, 6, 14), kind=Kind.VEST, symbol="ACME", qty=D("5"), account="Fidelity Stock Plan",
                 source="fidelity:v")]
    gaps = services.coverage(vests)
    assert len(gaps) == 2 and not any(g["espp"] for g in gaps)
    assert "Schwab" in gaps[0]["fix"] and "release confirmation" in gaps[1]["fix"]
