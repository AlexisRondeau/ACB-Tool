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
    assert ws.max_row == 5 and ws["A1"].value == "Date" and ws["C3"].value == "ACME" and ws["T3"].value == 97.5
    assert ws["W2"].data_type == "s" and c.get("/export/transactions.exe").status_code == 404
    assert c.get("/export/2025.xlsx").status_code == 200


def test_transfers_only_when_shown(app):
    c, st = app
    st.add({"date": "2025-08-01", "kind": "TRANSFER", "symbol": "ACME", "qty": "2", "currency": "USD"})
    assert "Transfer" not in {x["Type"] for x in rows(c.get("/export/transactions.csv"))}
    assert len(rows(c.get("/export/transactions.csv?transfers=1"))) == 5


TAX, TAX_CAD = "Foreign tax withheld", "Foreign tax withheld CAD"


def test_foreign_tax_is_on_its_dividends_row(app):
    c, st = app
    tax = lambda day, amount, **k: st.add({"date": day, "kind": "WITHHOLDING", "symbol": "ACME", "amount": amount, "currency": "USD", **k})
    tax("2025-07-02", "0.88")
    r = rows(c.get("/export/transactions.csv?year=2025"))
    assert [x["Type"] for x in r] == ["RSU vest", "Sale", "Dividend"]
    assert (r[2]["Value CAD"], r[2][TAX], r[2][TAX_CAD]) == ("7.5", "0.88", "1.1")
    assert rows(c.get("/export/transactions.csv?view=rows&kind=DIVIDEND"))[0][TAX] == "0.88"    # its tax, even filtered
    tax("2025-09-01", "2")                                                                   # no dividend that day
    alone = rows(c.get("/export/transactions.csv?year=2025"))[-1]
    assert (alone["Type"], alone["Value CAD"], alone[TAX_CAD]) == ("Foreign tax withheld", "", "2.5")
    total = sum(Decimal(x[TAX]) for x in rows(c.get("/export/transactions.csv")) if x[TAX])
    assert total == Decimal("2.88")                                                          # nothing lost or counted twice


def test_tax_goes_with_the_same_broker_and_the_largest_dividend(app):
    c, st = app
    for kind, amount, account in (("DIVIDEND", "50", "B"), ("DIVIDEND", "1", "B"), ("DIVIDEND", "90", "C"), ("WITHHOLDING", "7.5", "B")):
        st.add({"date": "2025-10-01", "kind": kind, "symbol": "ACME", "amount": amount, "currency": "USD", "account": account})
    r = [x for x in rows(c.get("/export/transactions.csv")) if x["Date"] == "2025-10-01"]
    assert sorted((x["Value (qty × price, or amount)"], x[TAX]) for x in r) == [("1", ""), ("50", "7.5"), ("90", "")]


def test_shares_add_up_and_a_split_is_not_shares(app):
    c, st = app
    r = rows(c.get("/export/transactions.csv?symbol=ACME"))
    assert [x["Shares"] for x in r] == ["10", "-4", ""] and sum(Decimal(x["Shares"]) for x in r if x["Shares"]) == 6
    st.add({"date": "2025-08-01", "kind": "SPLIT", "symbol": "ACME", "qty": "10", "currency": "USD"})
    st.add({"date": "2025-08-02", "kind": "SPLIT", "symbol": "ACME", "qty": "0.1", "currency": "USD"})
    r = [x for x in rows(c.get("/export/transactions.csv?symbol=ACME")) if "Split" in x["Type"]]
    assert [(x["Type"], x["Shares"]) for x in r] == [("Split 10-for-1", ""), ("Split 1-for-10", "")]


def paid(st, day, kind, amount, **k):
    st.add({"date": day, "kind": kind, "symbol": "ACME", "amount": amount, "currency": "USD", "account": "B", **k})


def taxed(c):
    return [(x["Date"], x["Type"], x[TAX]) for x in rows(c.get("/export/transactions.csv?view=rows&q=ACME")) if x["Type"] in ("Dividend", "Foreign tax withheld")
            and x["Date"] != "2025-07-02"]


def test_tax_a_few_days_after_joins_its_dividend_and_keeps_its_own_rate_and_date(tmp_path):
    from datetime import date
    fx = FixedFx({("USD", date(2025, 9, 30)): "1.30", ("USD", date(2025, 10, 1)): "1.40"})
    st = Store(tmp_path / "d")
    paid(st, "2025-09-30", "DIVIDEND", "60")
    paid(st, "2025-10-01", "WITHHOLDING", "9")
    snap = services.snapshot(st, fx)
    out = [dict(zip(export.TRANSACTION_COLUMNS, r)) for r in export.transaction_rows(snap, fx, {t.source for t in snap.txns})]
    assert len(out) == 1 and out[0][TAX] == 9 and out[0][TAX_CAD] == Decimal("12.60") and out[0]["Value CAD"] == 78
    assert "Foreign tax dated 2025-10-01" in out[0]["Notes"]
    assert services.income(snap, fx, 2025)[0].withheld_cad == Decimal("12.60")


@pytest.mark.parametrize("why, entries", [
    ("another year", [("2025-12-31", "DIVIDEND", "60"), ("2026-01-02", "WITHHOLDING", "9")]),
    ("too far apart", [("2025-09-20", "DIVIDEND", "60"), ("2025-09-30", "WITHHOLDING", "9")]),
    ("too much for this dividend", [("2025-09-30", "DIVIDEND", "10"), ("2025-10-01", "WITHHOLDING", "9")]),
    ("a refund", [("2025-09-30", "DIVIDEND", "60"), ("2025-10-01", "WITHHOLDING", "-9")]),
    ("two dividends fit", [("2025-09-29", "DIVIDEND", "60"), ("2025-09-30", "DIVIDEND", "60"), ("2025-10-01", "WITHHOLDING", "9")]),
    ("two taxes fit", [("2025-09-30", "DIVIDEND", "60"), ("2025-10-01", "WITHHOLDING", "9"), ("2025-10-02", "WITHHOLDING", "9")]),
    ("already taxed", [("2025-09-30", "DIVIDEND", "60"), ("2025-09-30", "WITHHOLDING", "9"), ("2025-10-01", "WITHHOLDING", "1")])])
def test_a_doubtful_tax_keeps_its_own_row(app, why, entries):
    c, st = app
    for e in entries:
        paid(st, *e)
    assert taxed(c)[-1][1] == "Foreign tax withheld", why
    snap = services.snapshot(st, FX)                             # each year's tax is the one on the year's page
    for year in (2025, 2026):
        mine = sum(r[14] or 0 for r in export.transaction_rows(snap, FX, {t.source for t in snap.txns}) if r[0].year == year)
        assert mine == sum(t.amount for t in snap.txns if t.kind.value == "WITHHOLDING" and t.date.year == year), why


def test_another_brokers_dividend_never_gets_the_tax(app):
    c, st = app
    paid(st, "2025-09-30", "DIVIDEND", "60", account="C")
    paid(st, "2025-09-30", "WITHHOLDING", "9")
    assert taxed(c)[-1][1] == "Foreign tax withheld"


def test_the_province_is_asked_once(tmp_path):
    from acb.web.app import create_app
    st = Store(tmp_path / "data")
    c = TestClient(create_app(st.root, fx=FixedFx("1.35")), headers={"x-acb": "1"})
    st.add({"date": "2024-01-03", "kind": "BUY", "symbol": "ACME", "qty": "10", "price": "50", "currency": "USD", "source": "t:1"})
    st.save_settings({"superficial_loss": True})                       # saving something else isn't an answer
    assert 'id="ask-province"' in c.get("/").text and "Choose…" in c.get("/start").text
    assert c.post("/api/settings/keep-province", json={}).status_code == 200
    html = c.get("/").text
    assert 'id="ask-province"' not in html and ">Québec</a>" in html and "Choose…" not in c.get("/start").text


def test_quick_start_saves_the_province_and_nothing_else_changes(tmp_path):
    from acb.web.app import create_app
    st = Store(tmp_path / "data")
    c = TestClient(create_app(st.root, fx=FixedFx("1.35")), headers={"x-acb": "1"})
    st.add({"date": "2024-01-03", "kind": "BUY", "symbol": "ACME", "qty": "10", "price": "50", "currency": "USD", "source": "t:1"})
    st.add({"date": "2024-06-03", "kind": "SELL", "symbol": "ACME", "qty": "4", "price": "80", "currency": "USD", "source": "t:2"})
    from acb.web import services
    numbers = lambda: services.year_numbers(services.snapshot(st, FixedFx("1.35")), FixedFx("1.35"), 2024)
    before = numbers()
    assert c.post("/api/quickstart", json={"brokers": ["schwab"], "province": "XX"}).status_code == 400
    assert c.post("/api/quickstart", json={"brokers": ["schwab"], "province": "ON"}).status_code == 200
    html = c.get("/").text
    assert "53.53%" in html and ">Ontario</a>" in html and 'id="ask-province"' not in html
    assert "Ontario</a>" in c.get("/years/2024").text and numbers() == before
    st.save_settings({"marginal_rate": "0.3"})
    assert "your own rate</a>" in c.get("/").text
    c.post("/api/quickstart", json={"brokers": ["schwab"], "province": "BC"})
    assert st.settings()["marginal_rate"] == "0.3"


def test_a_province_chosen_before_is_not_asked_again(tmp_path):
    st = Store(tmp_path / "data")
    (st.root / "settings.toml").write_text('marginal_rate = "auto"\nprovince = "AB"\n')
    assert st.settings()["province_set"] is True
    (st.root / "settings.toml").write_text('marginal_rate = "auto"\nprovince = "QC"\n')
    assert st.settings()["province_set"] is False
