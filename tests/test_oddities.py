"""Transactions that look odd next to the others, and the T1135 box. Made-up holdings."""
from datetime import date
from decimal import Decimal

import pytest
from fastapi.testclient import TestClient

from acb import oddities
from acb.demo import build
from acb.fx import FixedFx
from acb.models import Kind, Txn
from acb.web import services
from acb.web.app import create_app
from acb.web.store import Store

FX = FixedFx("1.35")
D = Decimal


def t(day, kind="VEST", price="100", qty="10", sym="AVGO", **k):
    k.setdefault("source", f"m:{day}:{kind}:{price}:{k.get('account', '')}")
    return Txn(date=date.fromisoformat(day), kind=Kind(kind), symbol=sym, qty=D(qty), price=D(price), **k)


def titles(txns, **k):
    return [o.title for o in oddities.find(txns, FX, **k)]


STEADY = [t("2025-03-14", price="195"), t("2025-06-16", price="249"), t("2025-09-15", price="360"), t("2025-12-15", price="340")]


def test_normal_prices_and_dates_are_fine():
    assert titles(STEADY) == []
    # 24% in a day after results, and the vest valued at the close of the day before
    assert titles([t("2024-12-12", price="180"), t("2024-12-13", "SELL", "224"), t("2024-12-16", price="250")]) == []


@pytest.mark.parametrize("price", ["24.90", "2490"])
def test_a_price_ten_times_off_is_found_alone(price):
    wrong = t("2025-06-16", "SELL", price)
    found = oddities.find(STEADY + [wrong], FX)
    assert [o.txn for o in found] == [wrong] and "US$249.00 around that date" in found[0].detail


def test_two_brokers_check_each_other_and_the_new_row_is_the_one_shown():
    fidelity = t("2025-06-16", price="249", account="Fidelity")
    schwab = t("2025-06-16", "SELL", "24.9", account="Schwab")
    assert [o.txn for o in oddities.find([fidelity], FX, new=[schwab])] == [schwab]
    assert oddities.find([schwab], FX, new=[t("2025-06-17", price="25.1")]) == []


def test_a_discounted_espp_price_gets_a_hint():
    found = oddities.find(STEADY + [t("2025-09-15", "ESPP", "150")], FX)
    assert len(found) == 1 and "discounted price you paid" in found[0].detail


def test_a_recorded_split_isnt_odd():
    rows = [t("2024-07-01", price="1600", sym="XYZ"), t("2024-07-15", "SPLIT", "0", "10", sym="XYZ"), t("2024-07-20", price="165", sym="XYZ")]
    assert titles(rows) == []
    assert len(titles([rows[0], rows[2]])) == 1


def test_a_vest_without_tax_withheld():
    note = "RSU grant 1: 10 distributed, 4 netted for tax at the market value, 6 received"
    rows = [t(f"2025-0{m}-10", sym="XYZ", note=note, account="Plan") for m in (1, 2, 3, 4)]
    odd = t("2025-05-10", sym="XYZ", account="Plan")
    assert titles(rows + [odd]) == ["XYZ: no shares withheld for tax on the May 10, 2025 vest"]
    assert titles(rows[:2] + [odd]) == []                                        # too few to compare with
    assert titles(rows + [t("2025-05-10", sym="XYZ", account="Other")]) == []    # another broker


@pytest.mark.parametrize("note, shares", [
    ("RSU award 9: 10 vested at FMV 5, tax 20; 4 withheld for tax, 6 received", 4),
    ("RSU award 9: 10 vested; 0 withheld for tax, 10 received", 0),
    ("E*TRADE RSU release, grant 3: 1,010 released, 600 received after tax, market value", 410), ("typed by hand", None)])
def test_tax_shares_are_read_from_each_brokers_note(note, shares):
    assert oddities.tax_shares(t("2025-01-01", note=note)) == shares


def test_wrong_currency_and_typed_rate():
    rows = [t(f"2025-0{m}-10", "BUY", "100", sym="XYZ", account="B") for m in range(1, 7)]
    assert titles(rows + [t("2025-07-10", "BUY", "100", sym="XYZ", account="B", currency="CAD")]) == [
        "XYZ: the Jul 10, 2025 purchase is in CAD"]
    assert titles(rows + [t("2025-07-10", "BUY", "100", sym="XYZ", account="B", fx=D("1.37"))]) == []
    assert "exchange rate" in titles(rows + [t("2025-07-10", "BUY", "100", sym="XYZ", account="B", fx=D("1.035"))])[0]


def test_missing_vest():
    assert titles([STEADY[0], STEADY[2]]) == ["AVGO: no vest around Jun 15, 2025"]
    assert titles(STEADY[:2]) == []                              # nothing after the last one: they may have left
    yearly = [t(f"{y}-{m}-15", price=str(100 + 40 * (y - 2021))) for y in (2021, 2022, 2023) for m in ("03", "09")]
    assert titles(yearly) == []                                  # never in June or December: not this person's dates
    assert titles([STEADY[0], t("2025-06-13", "BUY", "245"), STEADY[2]]) == []    # AdjustedCostBase.ca: a vest is a buy


def test_missing_espp_and_another_company():
    espp = [t(d, "ESPP", "100") for d in ("2024-03-15", "2025-03-14")]
    assert titles(espp) == ["AVGO: no ESPP purchase around Sep 15, 2024"]
    days = ["2024-01-10", "2024-04-10", "2024-07-10", "2024-10-10", "2025-04-10", "2025-07-10"]
    assert titles([t(d, sym="XYZ") for d in days]) == ["XYZ: no vest around Jan 9, 2025"]
    assert titles([t(d, sym="XYZ") for d in ("2024-01-10", "2024-02-20", "2024-07-01", "2024-11-11", "2025-06-01")]) == []


def test_the_demo_has_nothing_odd(tmp_path):
    assert oddities.find(Store(build(tmp_path / "demo")).txns(), FX) == []


@pytest.fixture
def app(tmp_path):
    st = Store(tmp_path / "d")
    c = TestClient(create_app(str(tmp_path / "d"), fx=FX), headers={"x-acb": "1"}, base_url="http://127.0.0.1")
    for day, price in (("2025-03-14", "195"), ("2025-06-16", "24.90"), ("2025-06-18", "250"), ("2025-09-15", "360")):
        st.add({"date": day, "kind": "VEST", "symbol": "AVGO", "qty": "10", "price": price, "currency": "USD", "source": f"m:{day}"})
    return c, st


def test_dashboard_its_correct_until_the_values_change(app):
    c, st = app
    odd = lambda: [i for i in services.health(st, services.snapshot(st, FX)) if "looks odd" in i["title"]]
    assert "price of the Jun 16, 2025 vest looks odd" in c.get("/").text
    body = odd()[0]["actions"][1]["body"]
    assert c.post("/api/odd/ok", json=body).status_code == 200 and odd() == []
    st.update("m:2025-06-16", {"price": "25.90"})
    assert len(odd()) == 1
    assert c.post("/api/odd/ok", json={"keys": "x"}).status_code == 400


def test_import_review_marks_the_row(app):
    c, st = app
    row = {"date": "2025-09-16", "kind": "SELL", "symbol": "AVGO", "qty": "2", "price": "36.1", "currency": "USD", "source": "x:1"}
    rec = {"status": "staged", "rows": [{"row": row, "status": "new", "include": True},
                                        {"row": {**row, "price": "361", "source": "x:2"}, "status": "new", "include": True}]}
    assert services.mark_odd_rows(st, FX, rec) == 1
    assert "US$36.10" in rec["rows"][0]["odd"][0] and "odd" not in rec["rows"][1]


def test_t1135_box_label_and_answers(app):
    c, st = app
    card = lambda: "T1135 probably required" in c.get("/").text
    assert not card() and 'id="t1135"' not in c.get("/years/2025").text
    st.add({"date": "2025-10-01", "kind": "BUY", "symbol": "AVGO", "qty": "300", "price": "350", "currency": "USD"})
    page = c.get("/years/2025").text
    assert card() and page.count("Form T1135 is probably required") == 1 and "T1135 filed" in page
    assert c.post("/api/years/2025/t1135", json={"said": "filed"}).status_code == 200
    assert not card() and "Form T1135: marked as filed on" in c.get("/years/2025").text
    c.post("/api/years/2025/t1135", json={"said": ""})
    assert card()
    assert c.post("/api/years/2025/t1135", json={"said": "maybe"}).status_code == 400
