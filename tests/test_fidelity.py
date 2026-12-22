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
Aug-20-2024
Dec-15-2023
30.0000
$3,000.00
$4,500.00
+ $1,500.00 USD
RS
Aug-20-2024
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
                 "Aug-20-2024 Dec-15-2023 30.0000 $3,000.00 $4,500.00 + $1,500.00 USD RS\n"
                 "Aug-20-2024 Mar-15-2024 20.0000 $2,000.00 $3,000.00 + $1,000.00 USD RS\n"
                 "Apr-09-2025 Sep-13-2024 25.0000 $2,500.00 $4,000.00 + $1,500.00 USD SP\n")


def test_sales_are_grouped_per_day_and_espp_rebuilt_from_sp_lots():
    for text in (LINES, SPACED):
        assert fidelity.detect(text)
        txns, warnings = fidelity.parse_text(text, "x.pdf")
        sells = [t for t in txns if t.kind == Kind.SELL]
        assert [(t.date, t.qty, t.price) for t in sells] == [(date(2024, 8, 20), D("50"), D("150")),
                                                              (date(2025, 4, 9), D("25"), D("160"))]
        espp = [t for t in txns if t.kind == Kind.ESPP]
        assert len(espp) == 1 and espp[0].date == date(2024, 9, 13) and espp[0].qty == 25 and espp[0].amount == 2500
        assert all(t.symbol == "AVGO" and t.account == "Fidelity Stock Plan" for t in txns)
        assert len({t.source for t in txns}) == len(txns)
        assert any("2 RSU lot(s)" in w for w in warnings)


def test_espp_without_its_market_value_asks_for_the_file(tmp_path, monkeypatch):
    """The price of a vest a few days away is never used instead, whichever file came first."""
    from fastapi.testclient import TestClient
    from acb.fx import FixedFx
    from acb.importers import pdf_text
    from acb.web.app import create_app
    from acb.web.store import Store
    monkeypatch.setattr(pdf_text, "extract_text", lambda p: p.read_bytes()[9:].decode())
    c = TestClient(create_app(tmp_path / "data", fx=FixedFx("1.35")), headers={"x-acb": "1"})
    st = Store(tmp_path / "data")
    st.add({"date": "2024-09-16", "kind": "VEST", "symbol": "AVGO", "qty": "100", "price": "167.69", "currency": "USD", "source": "v1"})
    rec = st.stage("summary.pdf", b"%PDF-1.4 " + LINES.encode(), "")
    (espp,) = [r["row"] for r in rec["rows"] if r["row"]["kind"] == "ESPP"]
    assert "vest" not in espp["note"]
    review = c.get(f"/import/{rec['id']}").text
    assert "Please also upload the Fidelity year-end report of 2024 or this purchase" in review
    st.accept(rec["id"], [{**r["row"], "_status": r["status"]} for r in rec["rows"] if r["include"]])
    row = next(t for t in st.txns() if t.kind == Kind.ESPP)
    assert row.fmv is None and row.price == row.paid == 100
    for url in ("/", "/years/2024"):                      # the year its shares were sold too
        page = c.get(url).text
        assert "1 ESPP purchase(s) without their market value" in page and "Upload the file" in page
        assert "Import the Fidelity year-end investment report for 2024, or its ESPP purchase confirmation" in page
        assert "/import?broker=fidelity" in page and "I checked" not in page


def test_a_vest_price_used_by_an_earlier_version_is_kept_but_the_file_is_asked_for(tmp_path):
    from fastapi.testclient import TestClient
    from acb import journal
    from acb.fx import FixedFx
    from acb.web.app import create_app
    from acb.web.store import Store
    txns, _ = fidelity.parse_text(LINES)
    espp = [t for t in txns if t.kind == Kind.ESPP][0]
    espp.price = D("167.69")
    espp.note = espp.note.replace(fidelity.ESPP_FMV_NOTE, f"FMV US$167.69 taken from the RSU vest of 2024-09-16: {fidelity.CHECK_FMV}")
    assert fidelity.borrowed_fmv(espp) == date(2024, 9, 16)
    store = Store(tmp_path / "data")
    journal.write(store.journal_path, [espp])
    c = TestClient(create_app(tmp_path / "data", fx=FixedFx("1.35")), headers={"x-acb": "1"})
    for url in ("/", f"/years/{espp.date.year}"):
        page = c.get(url).text
        assert "without their market value" in page and "used the price of the RSU vest of 2024-09-16" in page and "Upload the file" in page
    assert Store(tmp_path / "data").get(espp.source).price == D("167.69")
    assert c.post("/api/espp-values/confirm").json()["updated"] == 1       # compared with the confirmation
    assert "without their market value" not in c.get("/").text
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
        if rec["status"] == "staged":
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
    assert again["outcome"]["kind"] == "completed" and "already complete" in again["outcome"]["message"]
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


def _sale_conf(qty="30", price="150.2000", fees="0.10", day="AUG/20/2024", symbol="AVGO"):
    """Made-up Fidelity trade confirmation of a sale, laid out as the PDF text comes out."""
    gross = D(qty) * D(price)
    return f"""YOU SOLD {qty} AT {price}
SECURITY DESCRIPTION
SYMBOL: {symbol}
EXAMPLE CORP COM
${gross:,.2f}
${D(fees):,.2f}
-${gross - D(fees):,.2f}
DETAILS:
Sale Date:
{day}
Proceeds Available:
{day}
Plan Type: COMPANY STOCK PLAN
Total Fees
EXPLANATION OF PROCEEDS
FIDELITY STOCK PLAN SERVICES, LLC
Sale Proceeds
Net Cash Proceeds
"""


def test_sale_confirmation_gives_price_and_fees():
    text = _sale_conf() + _sale_conf("20", "149.8000", "0.05")
    assert fidelity.detect_sale_confirmation(text) and not fidelity.detect_rsu_confirmation(text)
    assert not fidelity.detect_sale_confirmation(_rsu_conf()) and not fidelity.detect(text)
    txns, warnings = fidelity.parse_sale_confirmation(text, "s.pdf")
    assert [(t.kind, t.date, t.qty, t.price, t.fees) for t in txns] == [
        (Kind.SELL, date(2024, 8, 20), D(30), D("150.2"), D("0.10")), (Kind.SELL, date(2024, 8, 20), D(20), D("149.8"), D("0.05"))]
    assert warnings == [] and len({t.source for t in txns}) == 2


def _stage(st, monkeypatch, text, name):
    from acb.web import store as store_mod
    monkeypatch.setattr(store_mod.pdf_text, "extract_text", lambda path: text)
    rec = st.stage(name, b"%PDF-1.4 " + name.encode(), "")
    if rec["status"] == "staged":                                  # "completed" files are applied at upload
        st.accept(rec["id"], [r["row"] for r in rec["rows"] if r["include"]])
    return rec


def test_sale_confirmations_complete_the_summary_sale_in_either_order(tmp_path, monkeypatch):
    from acb.web.store import Store
    st = Store(tmp_path / "a")                                     # summary first, then the confirmations of Aug 20
    _stage(st, monkeypatch, LINES, "summary.pdf")
    rec = _stage(st, monkeypatch, _sale_conf() + _sale_conf("20", "149.8000", "0.05"), "confs.pdf")
    assert rec["format"] == "fidelity-trade-confirmation" and not [r for r in rec["rows"] if r["status"] == "new"]
    (sale,) = [t for t in st.txns() if t.kind == Kind.SELL and t.date == date(2024, 8, 20)]
    assert (sale.qty, sale.price, sale.fees) == (D(50), D("150.04"), D("0.15"))
    assert {d["name"] for d in st.documents_for(sale.source)} >= {"confs.pdf"}

    st = Store(tmp_path / "b")                                     # a confirmation first, then the summary
    _stage(st, monkeypatch, _sale_conf("25", "160.1000", "0.07", "APR/09/2025"), "conf.pdf")
    rec = _stage(st, monkeypatch, LINES, "summary.pdf")
    assert any("1 sale(s) skipped: already imported from Fidelity trade confirmations" in w for w in rec["warnings"])
    sells = sorted((t.date, t.qty, t.fees) for t in st.txns() if t.kind == Kind.SELL)
    assert sells == [(date(2024, 8, 20), D(50), D(0)), (date(2025, 4, 9), D(25), D("0.07"))]


def test_sale_confirmation_never_completes_another_brokers_sale(tmp_path, monkeypatch):
    from acb.web.store import Store
    st = Store(tmp_path / "data")
    st.add({"date": "2024-08-20", "kind": "SELL", "symbol": "AVGO", "qty": "30", "price": "150", "currency": "USD",
            "account": "Schwab brokerage"})
    rec = _stage(st, monkeypatch, _sale_conf(), "conf.pdf")
    schwab = next(t for t in st.txns() if t.account == "Schwab brokerage")
    assert schwab.fees == 0 and len(rec["rows"]) == 1 and rec["rows"][0]["status"] == "possible_duplicate"


def _year_end_2025(espp=True):
    """Made-up 2025-style year-end report: the RSU part lists each vest ("Grant Transaction Details")."""
    rows = ["2025 YEAR-END INVESTMENT REPORT", "January 1, 2025 - December 31, 2025", "TEST PARTICIPANT",
            "Online www.netbenefits.com", "Stock Plan Services", "BROADCOM INC COM (AVGO)", "Stock Plans"]
    if espp:
        rows += ["Employee Stock Purchase - BROADCOM INC ESPP", "Employee Stock Purchase Summary",
                 "09/15/2024-03/14/2025Employee Purchase 03/14/2025 $100.00000 $150.000 20.000 $1,000.00 $1.00",
                 "Total for all Offering Periods"]
    rows += ["Restricted Stock Units - BROADCOM INC RSU", "Grant Transaction Details a Transaction Date Grant Date Grant ID",
             "03/14/202512/15/2024TESTG1 RSU Vesting 80.00 $150.00 0.00 0.00",
             "03/14/2025 12/15/2023 TESTG2 RSU Vesting 100.00 150.00 0.00 0.00",
             "03/17/202512/15/2024TESTG1 RSU Distribution 80.00 150.00 37.00 43.00",
             "03/17/2025 12/15/2023 TESTG2 RSU Distribution 100.00 150.00 46.00 54.00",
             "03/28/202503/15/2025TESTG3 RSU Grant 900.00 0.00 0.00 0.00",
             "05/16/202512/15/2024TESTG1 RSU Cancel RECORDKEEPING TRANSFERRED TO SCHWAB 16 1,055.00 0.00 0.0016 0.00"]
    return "\n".join(rows)


def test_newer_year_end_report_adds_each_rsu_vest_on_its_vesting_date():
    vests = fidelity.parse_year_end_vests(_year_end_2025(), "ye.pdf")
    assert [(t.kind, t.date, t.symbol, t.qty, t.price, t.lot) for t in vests] == [
        (Kind.VEST, date(2025, 3, 14), "AVGO", D(37), D(150), "TESTG1@2025-03-14"),
        (Kind.VEST, date(2025, 3, 14), "AVGO", D(46), D(150), "TESTG2@2025-03-14")]
    assert "80 distributed, 43 netted for tax" in vests[0].note and fidelity.shares_before_tax(vests[0]) == 80
    assert fidelity.parse_year_end_vests(_year_end(), "old.pdf") == []          # older reports: a yearly total only


def test_year_end_vests_are_not_added_twice_and_empty_report_says_nothing_to_add(tmp_path, monkeypatch):
    from acb.web.store import Store
    st = Store(tmp_path / "data")
    _stage(st, monkeypatch, _rsu_conf("100", "54", "AVGO", "MAR/15/2025", "$150.00000", "TESTG2"), "conf.pdf")
    rec = _stage(st, monkeypatch, _year_end_2025(), "ye-2025.pdf")
    by = {(r["row"]["kind"], r["row"]["qty"]): r["status"] for r in rec["rows"]}
    assert by == {("ESPP", "20"): "new", ("VEST", "37"): "new", ("VEST", "46"): "already_imported"}
    assert sorted(t.qty for t in st.txns() if t.kind == Kind.VEST) == [37, 46]
    again = _stage(st, monkeypatch, _year_end_2025(), "ye-2025-copy.pdf")      # the same report again: nothing new
    assert not [r for r in again["rows"] if r["status"] == "new"]

    from acb.web import store as store_mod
    text = (_year_end().split("Stock Plans")[0] + "Stock Plans Restricted Stock Units - BROADCOM INC RSU Unit "
            "Distributions and Deferrals Total 0.00 11.00 0.00")
    monkeypatch.setattr(store_mod.pdf_text, "extract_text", lambda path: text)
    rec = Store(tmp_path / "empty").stage("ye-2023.pdf", b"%PDF-1.4 ye-2023", "")      # nothing to accept
    assert rec["outcome"]["kind"] == "read" and rec["outcome"]["title"] == "Year-end report read: nothing to add"
    assert rec["outcome"]["message"].startswith("No ESPP purchase") and "distributed 11" in rec["outcome"]["message"]


def test_sale_confirmation_that_only_completes_a_sale_says_so_in_the_upload_box(tmp_path, monkeypatch):
    from acb.web.store import Store
    st = Store(tmp_path / "a")
    _stage(st, monkeypatch, LINES, "summary.pdf")
    rec = _stage(st, monkeypatch, _sale_conf() + _sale_conf("20", "149.8000", "0.05"), "confs.pdf")
    out = rec["outcome"]
    assert out["kind"] == "completed" and rec["status"] == "accepted"
    assert out["title"] in ("Sale completed", "2 sales completed")
    assert "filled in" in out["message"] and "fees US$" in out["message"]
    import pytest
    with pytest.raises(ValueError):
        st.accept(rec["id"], [])


def _espp_conf(qty="40", paid="139.4200", market="7,821.60", contrib="5,576.80", gain="2,244.80", day="MAR/14/2025",
               symbol="ACME"):
    """Made-up Fidelity ESPP purchase confirmation, laid out as the PDF text comes out (amounts before their labels)."""
    return f"""Confirmation of purchase made through your
EXAMPLE CORP ESPP on {day}.
YOU PURCHASED {qty} AT ${paid} PURCHASE PRICE
SECURITY DESCRIPTION
SYMBOL: {symbol}
EXAMPLE CORP COM
${market}
${contrib}
${gain}
${contrib}
{qty}
PLEASE RETAIN THIS STATEMENT FOR YOUR RECORDS
Market Value at Purchase
Accumulated Contributions
Gain
PURCHASE INFORMATION
JANE SAMPLE
FIDELITY STOCK PLAN SERVICES, LLC
Offering period: SEP/15/2024 - {day}
"""


def test_espp_confirmation_gives_market_value_and_price_paid():
    text = _espp_conf()
    assert fidelity.detect_espp_confirmation(text)
    assert not (fidelity.detect_sale_confirmation(text) or fidelity.detect_rsu_confirmation(text)
                or fidelity.detect_year_end(text) or fidelity.detect(text))
    (t,), warnings = fidelity.parse_espp_confirmation(text, "e.pdf")
    assert (t.date, t.kind, t.symbol, t.qty, t.price, t.amount) == (
        date(2025, 3, 14), Kind.ESPP, "ACME", D(40), D("195.54"), D("5576.80")) and warnings == []
    # before the 10-for-1 split: today's basis, same cost
    (t,), _ = fidelity.parse_espp_confirmation(_espp_conf("4", "1394.2000", "7,821.60", day="MAR/14/2024",
                                                          symbol="AVGO"), "e.pdf")
    assert (t.qty, t.price) == (D(40), D("195.54")) and "split-adjusted x10" in t.note
    # no market value that adds up: not guessed
    txns, warnings = fidelity.parse_espp_confirmation(_espp_conf(market="9,999.99"), "e.pdf")
    assert txns == [] and "market value" in warnings[0]


def test_espp_confirmation_completes_the_purchase_and_never_duplicates(tmp_path, monkeypatch):
    from acb.web.store import Store
    st = Store(tmp_path / "a")                                     # nothing there yet: added
    rec = _stage(st, monkeypatch, _espp_conf(), "e.pdf")
    assert rec["format"] == "fidelity-espp-confirmation"
    assert [(t.qty, t.price) for t in st.txns() if t.kind == Kind.ESPP] == [(D(40), D("195.54"))]
    rec = _stage(st, monkeypatch, _espp_conf(), "e-again.pdf")      # the same file again: nothing added
    assert len([t for t in st.txns() if t.kind == Kind.ESPP]) == 1

    st = Store(tmp_path / "b")                                     # 25 rebuilt from sales, market value borrowed
    st.add({"date": "2025-03-14", "kind": "ESPP", "symbol": "ACME", "qty": "25", "price": "190", "amount": "3485.50",
            "currency": "USD", "account": "Fidelity Stock Plan", "source": "fidelity:espp-rebuilt",
            "note": f"ESPP purchase rebuilt from Fidelity sale lots: paid US$139.42/sh; FMV US$190 taken from the RSU "
                    f"vest of 2025-03-17: {fidelity.CHECK_FMV}"})
    rec = _stage(st, monkeypatch, _espp_conf(), "e.pdf")
    espp = sorted((t.qty, t.price) for t in st.txns() if t.kind == Kind.ESPP)
    assert espp == [(D(15), D("195.54")), (D(25), D("195.54"))]    # exact value filled in, unsold 15 added
    rebuilt = next(t for t in st.txns() if t.source == "fidelity:espp-rebuilt")
    assert fidelity.borrowed_fmv(rebuilt) is None and fidelity.ESPP_CONF in rebuilt.note
    assert {d["name"] for d in st.documents_for("fidelity:espp-rebuilt")} >= {"e.pdf"}

    st = Store(tmp_path / "c")                                     # already complete from the year-end report
    st.add({"date": "2025-03-14", "kind": "ESPP", "symbol": "ACME", "qty": "40", "price": "195.54",
            "currency": "USD", "source": "fidelity:ye:abc:0", "note": f"ESPP purchase, {fidelity.YEAR_END} 2025"})
    rec = _stage(st, monkeypatch, _espp_conf(), "e.pdf")
    assert rec["outcome"]["kind"] == "completed" and len(st.txns()) == 1
