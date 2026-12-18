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
    assert notes and "import the Fidelity year-end report of 2024" in notes[0]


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


# ---------------------------------------------------------------- year-end investment report (made-up numbers)
def _year_end(year=2024, shares="56.000", paid="$100.00000", fmv="$160.000", bought="09/13/2024", cells=False):
    rows = [
        f"{year} YEAR-END INVESTMENT REPORT", f"January 1, {year} - December 31, {year}", "TEST PARTICIPANT",
        "Online www.netbenefits.com", "Stock Plan Services", "Holdings", "FIDELITY GOVERNMENT CASH RESERVES (FDRXX)",
        "214.870 $1.0000 $214.87", "BROADCOM INC COM (AVGO)", "100.000 $200.0000 $20,000.00",
        "Stock Plans", "Employee Stock Purchase - BROADCOM INC ESPP", "Employee Stock Purchase Contribution Summary",
        "Employee Stock Purchase Summary", "Offering Period Description Purchase Date Purchase Price",
        f"03/15/{year}-09/14/{year}", "Employee Purchase", bought, paid, fmv, shares, "$3,360.00", "$1.00",
        "Total for all Offering Periods", shares,
        "Restricted Stock Units - BROADCOM INC RSU", "Unit Distributions and Deferrals",
        "Grant Date Grant ID Units Distributed", f"12/15/{year - 1}", "TESTGRANT1", "0.00", "300.00", "0.00",
        "Total", "0.00", "300.00", "0.00"]
    return "\n".join(rows) if cells else " ".join(rows)


def test_year_end_report_gives_espp_market_value_and_all_shares_bought():
    glued = _year_end().replace("09/14/2024 Employee", "09/14/2024Employee")    # the browser's PDF reader drops the space
    for text in (_year_end(), _year_end(cells=True), glued):
        assert fidelity.detect_year_end(text) and not fidelity.detect(text)
        txns, warnings, rsu = fidelity.parse_year_end(text, "ye.pdf")
        assert [(t.kind, t.date, t.symbol, t.qty, t.price, t.amount) for t in txns] == [
            (Kind.ESPP, date(2024, 9, 13), "AVGO", D(56), D(160), D("5600.00"))]
        assert txns[0].source.startswith(fidelity.YE_PREFIX) and fidelity.YEAR_END in txns[0].note and not warnings
        assert rsu == [{"company": "BROADCOM INC", "symbol": "AVGO", "year": 2024, "units": D(300)}]


def test_year_end_report_before_a_split_is_put_on_todays_basis():
    txns, _, _ = fidelity.parse_year_end(_year_end(2023, "5.600", "$1,000.00000", "$1,600.000", "09/14/2023"))
    t = txns[0]
    assert (t.qty, t.price, t.amount) == (D(56), D(160), D("5600.00")) and "split-adjusted x10" in t.note


def test_year_end_fills_rebuilt_espp_adds_unsold_shares_and_later_summaries_dont_rebuild(tmp_path, monkeypatch):
    from acb.web import store as store_mod
    from acb.web.store import Store
    st = Store(tmp_path / "data")

    def stage(text, name):
        monkeypatch.setattr(store_mod.pdf_text, "extract_text", lambda path: text)
        rec = st.stage(name, b"%PDF-1.4 " + name.encode(), "")
        st.accept(rec["id"], [r["row"] for r in rec["rows"] if r["include"]])
        return rec
    stage(LINES, "summary-2025.pdf")                           # 25 of the ESPP shares were sold in 2025
    rec = stage(_year_end(), "year-end-2024.pdf")
    assert rec["format"] == "fidelity-year-end"
    espp = sorted((t for t in st.txns() if t.kind == Kind.ESPP), key=lambda t: t.qty)
    assert [(t.qty, t.price) for t in espp] == [(D(25), D(160)), (D(31), D(160))]    # 56 bought, all at FMV
    assert all(fidelity.YEAR_END in t.note and fidelity.ESPP_FMV_NOTE not in t.note for t in espp)
    assert any("RSU check for 2024: Fidelity distributed 300" in w for w in rec["warnings"])
    assert {d["name"] for d in st.documents_for(espp[0].source)} >= {"year-end-2024.pdf"}
    again = stage(_year_end(), "year-end-2024-copy.pdf")      # the same report again: nothing more
    assert not [r for r in again["rows"] if r["status"] == "new"]
    later = LINES.replace("Apr-09-2025", "Feb-03-2026").replace("25.0000\n$2,500.00\n$4,000.00", "31.0000\n$3,100.00\n$4,960.00")
    rec = stage(later, "summary-2026.pdf")                    # the other 31 sold in 2026: the sale only
    assert sum(t.qty for t in st.txns() if t.kind == Kind.ESPP) == 56
    assert any("already complete from your Fidelity year-end report" in w for w in rec["warnings"])
    assert any(t.kind == Kind.SELL and t.date == date(2026, 2, 3) for t in st.txns())


def test_year_end_first_then_summary_does_not_rebuild_the_purchase(tmp_path, monkeypatch):
    from acb.web import store as store_mod
    from acb.web.store import Store
    st = Store(tmp_path / "data")
    for text, name in ((_year_end(), "ye.pdf"), (LINES, "summary.pdf")):
        monkeypatch.setattr(store_mod.pdf_text, "extract_text", lambda path, text=text: text)
        rec = st.stage(name, b"%PDF-1.4 " + name.encode(), "")
        st.accept(rec["id"], [r["row"] for r in rec["rows"] if r["include"]])
    assert [(t.qty, t.price) for t in st.txns() if t.kind == Kind.ESPP] == [(D(56), D(160))]


def _rsu_conf(shares="200", netted="80", symbol="ACME", day="JUN/14/2024", fmv="$50.00000", grant="TEST0001"):
    """Made-up Fidelity RSU distribution confirmation, laid out as the PDF text comes out (one value per line)."""
    return f"""{shares} SHARES WERE DISTRIBUTED
{netted} SHARES WERE NETTED TO COVER YOUR TAX
WITHHOLDING
SECURITY DESCRIPTION
SYMBOL: {symbol}
EXAMPLE CORP COM
DISTRIBUTION DETAILS:
Date of Grant:
JUN/14/2023
Date of Distribution:
{day}
Grant ID:
{grant}
Grant Type:
RSU
Fair Market Value:
{fmv}
PLEASE RETAIN THIS STATEMENT FOR YOUR RECORDS
TRANSACTION CONFIRMATION
JANE SAMPLE
FIDELITY STOCK PLAN SERVICES, LLC
"""


def test_rsu_confirmation_adds_the_net_shares_at_the_market_value():
    text = _rsu_conf()
    assert fidelity.detect_rsu_confirmation(text) and not fidelity.detect(text) and not fidelity.detect_year_end(text)
    (t,), warnings = fidelity.parse_rsu_confirmation(text, "conf.pdf")
    assert (t.kind, t.date, t.symbol, t.qty, t.price, t.lot) == (Kind.VEST, date(2024, 6, 14), "ACME", D(120), D(50),
                                                                 "TEST0001@2024-06-14")
    assert "200 distributed, 80 netted for tax" in t.note and warnings == []
    (again,), _ = fidelity.parse_rsu_confirmation(text, "copy.pdf")
    assert again.source == t.source                              # the same vest keeps its id on re-import


def test_rsu_confirmation_before_a_split_and_several_in_one_pdf():
    text = _rsu_conf("10", "4", "AVGO", "DEC/15/2023", "$900.00000", "G1") + _rsu_conf(grant="G2")
    old, new = fidelity.parse_rsu_confirmation(text, "both.pdf")[0]
    assert (old.qty, old.price) == (D(60), D(90)) and "split-adjusted x10" in old.note
    assert (new.qty, new.symbol) == (D(120), "ACME")


def test_rsu_vest_already_in_the_app_is_not_added_twice(tmp_path, monkeypatch):
    from acb.web import store as store_mod
    from acb.web.store import Store
    st = Store(tmp_path / "data")
    st.add({"date": "2024-06-13", "kind": "VEST", "symbol": "ACME", "qty": "200", "price": "50", "currency": "USD"})
    monkeypatch.setattr(store_mod.pdf_text, "extract_text", lambda path: _rsu_conf() + _rsu_conf(day="DEC/13/2024"))
    rec = st.stage("confs.pdf", b"%PDF-1.4 confs", "")
    assert rec["format"] == "fidelity-rsu-confirmation" and rec["outcome"]["kind"] == "rows"
    june, dec = sorted(rec["rows"], key=lambda r: r["row"]["date"])
    assert june["status"] == "already_imported" and not june["include"] and "isn't added again" in june["why"]
    assert dec["status"] == "new" and dec["include"]


def test_year_end_rsu_check_counts_confirmed_vests_before_withholding():
    (vest,), _ = fidelity.parse_rsu_confirmation(_rsu_conf(), "conf.pdf")       # 200 distributed, 120 received
    (msg,) = fidelity.rsu_check([{"company": "EXAMPLE", "symbol": "ACME", "year": 2024, "units": D(200)}], [vest])
    assert "Your transactions have 200 ACME shares" in msg
