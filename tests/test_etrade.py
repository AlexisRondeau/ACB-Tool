"""E*TRADE stock plan files and the VMware -> Broadcom merger (made-up numbers)."""
from datetime import date
from decimal import Decimal as D

import openpyxl
import pytest
from fastapi.testclient import TestClient

from acb.fx import FixedFx
from acb.importers import etrade
from acb.models import Kind
from acb.web.app import create_app

GL_HEAD = ["Record Type", "Symbol", "Plan Type", "Quantity", "Date Acquired", "Date Acquired (Wash Sale Toggle = On)",
           "Acquisition Cost", "Acquisition Cost Per Share", "Ordinary Income Recognized", "Ordinary Income Recognized Per Share",
           "Adjusted Cost Basis", "Adjusted Cost Basis Per Share", "Date Sold", "Total Proceeds", "Proceeds Per Share"]


def _xlsx(path, sheets):
    wb = openpyxl.Workbook()
    wb.remove(wb.active)
    for name, rows in sheets.items():
        ws = wb.create_sheet(name)
        for r in rows:
            ws.append(r)
    wb.save(path)
    return path


def _gl(tmp_path):
    rows = [GL_HEAD, ["Summary", 13.5, 100],
            ["Sell", "AVGO", "", 10, "02/28/2021", "", 0, 0, "--", "--", "--", "--", "06/24/2020", 1200, 120],
            ["Sell", "AVGO", "", 0.5, "09/01/2023", "", 0, 0, "--", "--", "--", "--", "11/24/2023", 450, 900],
            ["Sell", "AVGO", "", 2, "05/01/2023", "", 0, 0, "--", "--", "--", "--", "12/11/2023", 2000, 1000],
            ["Sell", "AVGO", "", 1, "09/01/2023", "", 0, 0, "--", "--", "--", "--", "12/11/2023", 1000, 1000]]
    return _xlsx(tmp_path / "G&L_Expanded2023.xlsx", {"G&L_Expanded": rows})


def _benefit(tmp_path):
    espp = [["Record Type", "Symbol", "Purchase Date", "Purchase Price", "Purchased Qty.", "Tax Collection Shares",
             "Net Shares", "Sellable Qty.", "Est. Market Value", "Grant Date", "Discount Percent", "Grant Date FMV",
             "Purchase Date FMV"],
            ["Purchase", "AVGO", "28-FEB-2021", 100.0, 20, 0, 20, 0, 0, "01-MAR-2020", "15%", 120, "$130.00"],
            ["Event", "02/28/2021", "PURCHASE", 20]]
    h = ["Record Type", "Symbol", "Grant Date", "Settlement Type", "Granted Qty.", "Withheld Qty.", "Vested Qty.",
         "Deferred / Pending Release Qty.", "Sellable Qty.", "Est. Market Value", "Grant Number", "Achieved Qty.",
         "Unvested Qty.", "Type", "Unreleased Dividend Value", "Award Price", "Class", "Status", "Pending Sale Qty.",
         "Blocked Qty.", "Cancelled Qty.", "Date", "Event Type", "Qty. or Amount"]
    grant = ["Grant", "AVGO", "29-JUN-2022", "Stock", 100] + [None] * 5 + ["G1"] + [None] * 13
    ev = lambda d, t, q: ["Event"] + [None] * 9 + ["G1"] + [None] * 10 + [d, t, q]
    rs = [h, grant, ev("03/01/2023", "Shares vested", 20), ev("03/01/2023", "Shares released", 9),
          ev("11/22/2023", "Shares canceled", 80)]
    return _xlsx(tmp_path / "BenefitHistory.xlsx", {"ESPP": espp, "Restricted Stock": rs, "OSPS": [["Record Type"]]})


def test_gains_losses_relabels_vmware_and_restates_post_merger_avgo(tmp_path):
    f = _gl(tmp_path)
    assert etrade.detect_xlsx(f) == "etrade-gains-losses"
    txns, warnings = etrade.parse_xlsx(f)
    got = [(t.date, t.symbol, t.qty, t.price) for t in txns]
    assert got == [(date(2020, 6, 24), "VMW", D("10"), D("120")),                # before the merger: VMware
                   (date(2023, 11, 24), "AVGO", D("5"), D("90")),                 # fraction, split-adjusted x10
                   (date(2023, 12, 11), "AVGO", D("30"), D("100"))]               # same-day lots added together
    assert any("VMware (VMW)" in w for w in warnings)


def test_benefit_history_espp_with_fmv_and_rsu_releases(tmp_path):
    f = _benefit(tmp_path)
    assert etrade.detect_xlsx(f) == "etrade-benefit-history"
    txns, _ = etrade.parse_xlsx(f)
    espp = [t for t in txns if t.kind == Kind.ESPP][0]
    assert (espp.symbol, espp.qty, espp.price, espp.amount) == ("VMW", D("20"), D("130.00"), D("2000.00"))
    vest = [t for t in txns if t.kind == Kind.VEST][0]
    assert (vest.date, vest.symbol, vest.qty, vest.price) == (date(2023, 3, 1), "VMW", D("9"), 0)


STATEMENT = """CORPORATE ACTIONS 11/24 Exchange Delivered Out VMW SHARES AZH26 UNACCEPTED SHARES (100.000)
11/24 Exchange Delivered Out VMW SHARES AZH26 TENDER PAYMENT PRORATED  52.09% (100.000)
11/24 Exchange Received In BROADCOM INC TENDER DISTRIBUTION FOR VMW SHARES AZH26 25.000
11/24 Service Fee VOLUNTARY REORG FEE VMW SHARES AZH26 $(38.00)
11/27 11/27 Redemption CONTRA VMWARE, INC EXCHANGE FOR CASH SUBJECT TO SECTION 302 CUSIP: 928PRO037 100.000 142.5000 14,250.00
11/27 Tax Withholding CONTRA VMWARE, INC (2,137.50)"""


def test_merger_statement_gives_a_taxable_exchange():
    assert etrade.detect_merger_statement(STATEMENT)
    txns, warnings = etrade.parse_merger_statement(STATEMENT, "nov.pdf")
    sell, buy, tax = txns
    assert sell.symbol == "VMW" and sell.qty == 200 and sell.fees == 38 and sell.date == date(2023, 11, 22)
    assert abs(sell.qty * sell.price - (D("14250") + D("25.2") * D("979.50"))) < D("0.01")
    assert (buy.symbol, buy.qty, buy.price) == ("AVGO", D("252.0000"), D("97.95"))   # 25.2 pre-split, x10
    assert tax.kind == Kind.WITHHOLDING and tax.amount == D("2137.50")
    assert any("52.09%" in w for w in warnings)


def test_vmware_merger_page_records_it_once(tmp_path):
    c = TestClient(create_app(tmp_path / "data", fx=FixedFx("1.35")), headers={"x-acb": "1"})
    assert "VMware → Broadcom merger" in c.get("/vmware").text
    body = {"cash_shares": "100", "stock_shares": "100", "avgo_fmv": "979.50", "fees": "38", "us_tax": "2137.50",
            "open_shares": "200", "open_acb": "30000", "open_currency": "CAD"}
    assert c.post("/api/vmware-merger", json=body).json()["added"] == 4
    assert c.post("/api/vmware-merger", json=body).status_code == 409
    rows = c.get("/transactions?view=rows&symbol=VMW").text
    assert "VMware merger" in rows
    html = c.get("/").text
    assert "still held after the Broadcom merger" not in html
    assert c.post("/api/vmware-merger", json={"cash_shares": "0", "stock_shares": "0"}).status_code == 400


def test_health_check_flags_vmware_left_after_the_merger(tmp_path):
    c = TestClient(create_app(tmp_path / "data", fx=FixedFx("1.35")), headers={"x-acb": "1"})
    c.post("/api/txns", json={"row": {"date": "2021-02-28", "kind": "BUY", "symbol": "VMW", "qty": "210", "price": "130",
                                      "currency": "USD"}})
    assert "still held after the Broadcom merger" in c.get("/").text
    c.post("/api/vmware-merger", json={"cash_shares": "100", "stock_shares": "100", "avgo_fmv": "979.50"})
    assert "10 share(s) left after the Broadcom merger" in c.get("/").text



def test_vmware_share_check_shows_the_gap_and_likely_causes(tmp_path):
    c = TestClient(create_app(tmp_path / "data", fx=FixedFx("1.35")), headers={"x-acb": "1"})
    add = lambda **r: c.post("/api/txns", json={"row": dict(currency="USD", **r)})
    add(date="2022-03-01", kind="VEST", symbol="VMW", qty="50", price="120", account="E*TRADE Stock Plan")
    add(date="2022-03-02", kind="VEST", symbol="VMW", qty="50", price="120")             # the same vest typed again
    add(date="2021-06-01", kind="BUY", symbol="VMW", qty="100", price="110", account="E*TRADE Stock Plan")
    c.post("/api/vmware-merger", json={"cash_shares": "75", "stock_shares": "75", "avgo_fmv": "979.50"})
    home = c.get("/").text
    assert "50 share(s) left after the Broadcom merger" in home and "/vmware#share-check" in home
    page = c.get("/vmware").text
    assert 'id="share-check"' in page and "Maybe counted twice: vest of 50 shares on 2022-03-01" in page
    assert "Entered by hand" in page and "A VMware sale before the merger may be missing" in page
    assert "VMware shares held at another broker" in page


def test_vmware_share_check_says_all_shares_are_accounted_for(tmp_path):
    c = TestClient(create_app(tmp_path / "data", fx=FixedFx("1.35")), headers={"x-acb": "1"})
    c.post("/api/txns", json={"row": {"date": "2021-06-01", "kind": "BUY", "symbol": "VMW", "qty": "150",
                                      "price": "110", "currency": "USD"}})
    c.post("/api/vmware-merger", json={"cash_shares": "75", "stock_shares": "75", "avgo_fmv": "979.50"})
    page = c.get("/vmware").text
    assert "All 150 VMware shares you held just before the merger were paid in cash or exchanged" in page
    assert "left after the Broadcom merger" not in c.get("/").text

RELEASE = """Release Summary Account Number 99999999 Tax Payment Method Withhold Shares Company Name (Symbol)
VMWARE INC. (VMW) Award Number G1 Award Date 11-01-2021 Award Type RSU Plan V702 Release Date 03-01-2023
Shares Released 20.0000 Market Value Per Share $150.250000 Award Price Per Share $0.000000 Release Details
Stock Distribution Award Shares 20.0000 Shares Traded (11.0000) Shares Issued 9.0000
EMPLOYEE STOCK PLAN RELEASE CONFIRMATION"""


def test_release_confirmation_fills_the_value_of_a_benefit_history_release(tmp_path):
    assert etrade.detect_release(RELEASE) and not etrade.detect_merger_statement(RELEASE)
    found, _ = etrade.parse_release(RELEASE, "r.pdf")
    assert [(t.date, t.symbol, t.qty, t.price) for t in found] == [(date(2023, 3, 1), "VMW", D("9.0000"), D("150.250000"))]
    bh, _ = etrade.parse_xlsx(_benefit(tmp_path))
    vest = [t for t in bh if t.kind == Kind.VEST][0]
    assert vest.source == found[0].source                               # same release, same id: no duplicate
    assert etrade.fill_release_values(found, bh) == [(vest, D("150.250000"))]


def test_yearly_recap_without_tax_says_where_it_is():
    recap = STATEMENT.split("11/27 Tax Withholding")[0]
    txns, warnings = etrade.parse_merger_statement(recap)
    assert [t.kind for t in txns] == [Kind.SELL, Kind.BUY] and "isn't in this document" in warnings[0]


def test_fractional_share_cash_is_never_a_superficial_loss(tmp_path):
    txns, _ = etrade.parse_xlsx(_gl(tmp_path))
    frac = [t for t in txns if t.date == date(2023, 11, 24)][0]
    assert "[cash in lieu of a fractional share]" in frac.note
    from acb.engine import Options, compute
    buy = etrade.merger_rows(D("0"), D("100"))[1]                       # 252 AVGO (split-adjusted) at 97.95
    r = compute([buy, frac], FixedFx("1"), Options())["AVGO"]
    assert r.dispositions[0].gain < 0 and r.dispositions[0].denied_loss == 0


def test_vmware_page_lists_releases_without_a_value_and_saves_them(tmp_path):
    c = TestClient(create_app(tmp_path / "data", fx=FixedFx("1.35")), headers={"x-acb": "1"})
    f = _benefit(tmp_path)
    r = c.post("/api/upload", content=f.read_bytes(), headers={"x-filename": f.name}).json()
    rows = [x["row"] for x in __import__("json").loads((tmp_path / "data" / "staging" / f"{r['id']}.json").read_text())["rows"]]
    c.post(f"/api/import/{r['id']}/accept", json={"rows": rows})
    page = c.get("/vmware").text
    assert "1 VMware RSU release without a value" in page
    src = [x["source"] for x in rows if x["kind"] == "VEST"][0]
    assert c.post("/api/vest-values", json={"values": {src: "150.25"}}).json()["updated"] == 1
    assert "without a value" not in c.get("/vmware").text
    assert c.post("/api/vest-values", json={"values": {src: "-1"}}).status_code == 400


def test_vmware_page_checklist_ticks_off_as_files_are_imported(tmp_path):
    c = TestClient(create_app(tmp_path / "data", fx=FixedFx("1.35")), headers={"x-acb": "1"})
    html = c.get("/vmware").text
    assert "Starting from scratch: 6 steps" in html and html.count("to do") == 5
    c.post("/api/txns", json={"row": {"date": "2022-03-01", "kind": "VEST", "symbol": "VMW", "qty": "10", "price": "120",
                                      "currency": "USD", "account": "E*TRADE Stock Plan"}})
    c.post("/api/txns", json={"row": {"date": "2022-03-01", "kind": "SELL", "symbol": "VMW", "qty": "4", "price": "120",
                                      "currency": "USD", "account": "E*TRADE Stock Plan"}})
    html = c.get("/vmware").text
    assert "Found 1 release/purchase" in html and "Sales found for 2022" in html and html.count("to do") == 2
    c.post("/api/vmware-merger", json={"cash_shares": "3", "stock_shares": "3", "avgo_fmv": "979.50"})
    c.post("/api/txns", json={"row": {"date": "2024-03-15", "kind": "VEST", "symbol": "AVGO", "qty": "5", "price": "1200",
                                      "currency": "USD", "account": "Schwab Equity Awards"}})
    html = c.get("/vmware").text
    assert "to do" not in html and "1 Broadcom row after the merger" in html and "(Schwab Equity Awards)" in html
    assert "6-step checklist" in c.get("/import").text


def test_vmware_page_shows_special_dividends_for_shares_held_on_the_record_date(tmp_path):
    c = TestClient(create_app(tmp_path / "data", fx=FixedFx("1.35")), headers={"x-acb": "1"})
    assert "VMware special dividends" in c.get("/vmware").text
    c.post("/api/txns", json={"row": {"date": "2021-08-31", "kind": "VEST", "symbol": "VMW", "qty": "100", "price": "150",
                                      "currency": "USD"}})
    html = c.get("/vmware").text
    assert "US$2,740.00" in html                     # 100 shares held on Oct 29, 2021 × US$27.40
    assert "<b>0</b> shares on the record date (2018-12-27)" in html


def test_vmware_dividend_button_adds_income_once_without_changing_acb(tmp_path):
    c = TestClient(create_app(tmp_path / "data", fx=FixedFx("1.35")), headers={"x-acb": "1"})
    c.post("/api/txns", json={"row": {"date": "2021-08-31", "kind": "VEST", "symbol": "VMW", "qty": "100", "price": "150",
                                      "currency": "USD"}})
    assert "Add this dividend to my records" in c.get("/vmware").text
    assert c.post("/api/vmware-dividends").json()["added"] == 1          # 2021 only: no shares in 2018
    assert c.post("/api/vmware-dividends").json()["added"] == 0          # never twice
    html = c.get("/vmware").text
    assert "</svg>in your records" in html and "to my records" not in html
    rows = c.get("/transactions?view=rows&symbol=VMW").text
    assert "2,740.00" in rows or "2740.00" in rows


def _conf(trade_date, settle, sym, side, qty, price, commission="4.95", fee="0.02"):
    return (f"TRADE CONFIRMATION Page 1 of 2 TRADE DATE SETL DATE MKT / CPT SYMBOL / CUSIP BUY / SELL QUANTITY PRICE "
            f"ACCT TYPE {trade_date} {settle} 6 1 {sym} {side} {qty} ${price} Stock Plan PRINCIPAL $1,000.00 "
            f"COMPANY NAME CL A COMMISSION ${commission} FEE ${fee} NET AMOUNT $995.03\n")


# Made-up confirmations in E*TRADE's layout: one PDF holding three trades.
CONFIRMATIONS = ("E*TRADE Securities LLC PO Box 0 Account Name: TEST ACCOUNT\n"
                 + _conf("06/24/20", "06/26/20", "VMW", "SELL", "10", "119.00")
                 + _conf("12/11/23", "12/13/23", "AVGO", "SELL", "2", "1,000.10", "9.95", "0.03")
                 + _conf("12/11/23", "12/13/23", "AVGO", "SELL", "1", "1,000.10", "0.00", "0.01"))


def test_trade_confirmation_reads_every_trade_with_its_fees():
    assert etrade.detect_trade_confirmation(CONFIRMATIONS)
    assert not etrade.detect_release(CONFIRMATIONS) and not etrade.detect_merger_statement(CONFIRMATIONS)
    txns, warnings = etrade.parse_trade_confirmation(CONFIRMATIONS, "c.pdf")
    assert warnings == ["c.pdf: 3 trade(s) read."]
    vmw, a, b = txns
    assert (vmw.date, vmw.kind, vmw.symbol, vmw.qty, vmw.price, vmw.fees) == (date(2020, 6, 24), Kind.SELL, "VMW", D(10), D("119.00"), D("4.97"))
    assert "settled 2020-06-26" in vmw.note and "commission US$4.95" in vmw.note
    assert (a.symbol, a.qty, a.price, a.fees) == ("AVGO", D(20), D("100.010"), D("9.98"))   # before the 10-for-1 split
    assert len({t.source for t in txns}) == 3 and all(t.source.startswith(etrade.CONF_PREFIX) for t in txns)


def _stage_pdf(st, monkeypatch, text, name="TradeConfirmations.pdf"):
    from acb.web import store as store_mod
    monkeypatch.setattr(store_mod.pdf_text, "extract_text", lambda path: text)
    return st.stage(name, b"%PDF-1.4 test", "")


def test_trade_confirmation_fills_fees_of_gains_and_losses_sales(tmp_path, monkeypatch):
    from acb.web.store import Store
    st = Store(tmp_path / "data")
    gl, _ = etrade.parse_gains_losses(_gl(tmp_path))
    st._save(gl)
    rec = _stage_pdf(st, monkeypatch, CONFIRMATIONS)
    assert rec["format"] == "etrade-trade-confirmation"
    assert not [r for r in rec["rows"] if r["status"] == "new"]        # nothing added twice
    sales = {(t.symbol, t.date): t for t in st.txns() if t.kind == Kind.SELL}
    v = sales[("VMW", date(2020, 6, 24))]
    assert (v.price, v.fees) == (D("119.00"), D("4.97")) and "from the trade confirmation" in v.note
    a = sales[("AVGO", date(2023, 12, 11))]                            # two trades, one Gains & Losses sale
    assert (a.qty, a.price, a.fees) == (D(30), D("100.010000"), D("9.99"))
    assert {v.source, a.source} <= set(st.documents_by_source())       # the PDF is their proof
    again = _stage_pdf(st, monkeypatch, CONFIRMATIONS, "copy.pdf")     # same PDF again: no change, nothing new
    assert not [r for r in again["rows"] if r["status"] == "new"]


def test_gains_and_losses_after_confirmations_skips_their_sales(tmp_path, monkeypatch):
    from acb.web.store import Store
    st = Store(tmp_path / "data")
    rec = _stage_pdf(st, monkeypatch, CONFIRMATIONS)
    assert len([r for r in rec["rows"] if r["status"] == "new"]) == 3
    st.accept(rec["id"], [r["row"] for r in rec["rows"] if r["include"]])
    gl = st.stage("G&L_Expanded2023.xlsx", _gl(tmp_path).read_bytes(), "")
    new = [r["row"] for r in gl["rows"] if r["status"] == "new"]
    assert [(r["date"], r["symbol"]) for r in new if r["kind"] == "SELL"] == [("2023-11-24", "AVGO")]
    assert any("already imported from trade confirmations" in w for w in gl["warnings"])


def test_release_confirmation_says_it_filled_the_price_and_links_itself(tmp_path, monkeypatch):
    from acb.web.store import Store
    st = Store(tmp_path / "data")
    found, _ = etrade.parse_release(RELEASE, "r.pdf")
    blank = found[0].__class__(**{**found[0].__dict__, "price": D(0), "note": etrade.RELEASE_FMV_NOTE})
    st._save([blank])
    rec = _stage_pdf(st, monkeypatch, RELEASE, "release.pdf")
    (row,) = rec["rows"]
    assert row["status"] == "already_imported" and row["why"].startswith("Price filled in")
    assert st.txns()[0].price == found[0].price and blank.source in st.documents_by_source()
    again = _stage_pdf(st, monkeypatch, RELEASE, "release-copy.pdf")
    assert again["rows"][0]["why"].startswith("Already in your transactions, with this price")


RS_HEAD = ["Record Type", "Symbol", "Grant Date", "Settlement Type", "Granted Qty.", "Withheld Qty.", "Vested Qty.",
           "Deferred / Pending Release Qty.", "Sellable Qty.", "Est. Market Value", "Grant Number", "Achieved Qty.",
           "Unvested Qty.", "Type", "Unreleased Dividend Value", "Award Price", "Class", "Status", "Pending Sale Qty.",
           "Blocked Qty.", "Cancelled Qty.", "Date", "Event Type", "Qty. or Amount", "Vest Period", "Vest Date",
           "Deferred Until", "Granted Qty.", "Achieved Qty.", "Reason for cancelled qty", "Cancelled Qty.",
           "Date Cancelled", "Vested Qty.", "Released Qty", "Released Amount", "Sellable Qty.", "Blocked Qty.",
           "Total Taxes Paid", "Tax Description", "Taxable Gain", "Effective Tax Rate", "Withholding Amount"]


def _benefit_with_tax(tmp_path, with_tax=True):
    row = lambda **kv: [kv.get(h) for h in RS_HEAD[:24]] + [kv.get("_" + h) for h in RS_HEAD[24:]]
    rs = [RS_HEAD, row(**{"Record Type": "Grant", "Symbol": "AVGO", "Grant Number": "G7"}),
          row(**{"Record Type": "Event", "Grant Number": "G7", "Date": "02/01/2022", "Event Type": "Shares vested", "Qty. or Amount": 21}),
          row(**{"Record Type": "Event", "Grant Number": "G7", "Date": "02/01/2022", "Event Type": "Shares released", "Qty. or Amount": 9}),
          row(**{"Record Type": "Vest Schedule", "Grant Number": "G7", "_Vest Period": 1, "_Vest Date": "02/01/2022", "_Vested Qty.": 21})]
    if with_tax:
        rs.append(row(**{"Record Type": "Tax Withholding", "Grant Number": "G7", "_Vest Period": 1,
                         "_Tax Description": "Canada", "_Taxable Gain": 2697.87}))
    return _xlsx(tmp_path / "BenefitHistory.xlsx", {"Restricted Stock": rs})


def test_benefit_history_values_releases_from_their_taxable_gain(tmp_path):
    txns, warnings = etrade.parse_xlsx(_benefit_with_tax(tmp_path))
    (v,) = txns
    assert (v.date, v.symbol, v.qty, v.price) == (date(2022, 2, 1), "VMW", D(9), D("128.4700"))   # 2697.87 / 21 vested
    assert etrade.GAIN_FMV_NOTE in v.note and any("got their market value" in w for w in warnings)


def test_release_values_fill_in_and_the_confirmation_wins(tmp_path, monkeypatch):
    from acb.web.store import Store
    (tmp_path / "old").mkdir()
    st = Store(tmp_path / "data")
    blank, _ = etrade.parse_xlsx(_benefit_with_tax(tmp_path / "old", with_tax=False))
    st._save(blank)
    assert st.txns()[0].price == 0
    rec = st.stage("BenefitHistory.xlsx", _benefit_with_tax(tmp_path).read_bytes(), "")   # re-import, now with tax rows
    assert rec["rows"][0]["why"].startswith("Price filled in") and st.txns()[0].price == D("128.47")
    exact = (RELEASE.replace("Award Number G1", "Award Number G7").replace("03-01-2023", "02-01-2022")
             .replace("$150.250000", "$128.475000"))
    rec = _stage_pdf(st, monkeypatch, exact, "release.pdf")
    assert rec["rows"][0]["why"].startswith("Price confirmed")
    assert st.txns()[0].price == D("128.475") and "from the release confirmation" in st.txns()[0].note


def _conf_ms(trade_date, settle, qty, price, commission, fee, side="Sold", sym="AVGO"):
    principal = (D(qty) * D(price.replace(",", ""))).quantize(D("0.01"))
    net = principal - D(commission) - D(fee) if side == "Sold" else principal + D(commission) + D(fee)
    return (f"1 of 2 Your Account Number: 000-XXX000-000 Account Type - Cash TEST ACCOUNT E*TRADE from Morgan Stanley "
            f"This transaction is confirmed in accordance with the information provided on the Conditions and Disclosures "
            f"page. Trade Date Settlement Date Quantity Price Settlement Amount {trade_date} {settle} {qty} {price} "
            f"Transaction Type: {side} Description: EXAMPLE INC Symbol / CUSIP / ISIN: {sym} / 000000000 / US0000000000 "
            f"Principal ${principal:,.2f} Commission ${commission} Supplemental Transaction Fee ${fee} "
            f"Net Amount ${net:,.2f} Unsolicited trade Morgan Stanley Smith Barney LLC acted as agent. 2 of 2\n")


# Made-up confirmations in E*TRADE's newer (Morgan Stanley) layout: one PDF holding two trades.
CONFIRMATIONS_MS = (_conf_ms("12/11/2023", "12/13/2023", "2", "1,000.10", "9.95", "0.03")
                    + _conf_ms("12/11/2023", "12/13/2023", "1", "1,000.10", "0.00", "0.01"))


def test_newer_trade_confirmation_layout_reads_price_and_fees():
    assert etrade.detect_trade_confirmation(CONFIRMATIONS_MS) and not etrade.detect_release(CONFIRMATIONS_MS)
    txns, warnings = etrade.parse_trade_confirmation(CONFIRMATIONS_MS, "c.pdf")
    assert warnings == ["c.pdf: 2 trade(s) read."]
    a, b = txns
    assert (a.date, a.kind, a.symbol, a.qty, a.price, a.fees, a.account) == (
        date(2023, 12, 11), Kind.SELL, "AVGO", D(20), D("100.010"), D("9.98"), etrade.ACCOUNT)   # before the split
    assert "commission US$9.95, supplemental transaction fee US$0.03" in a.note and "settled 2023-12-13" in a.note
    (buy,), _ = etrade.parse_trade_confirmation(_conf_ms("03/04/2025", "03/05/2025", "5", "180.00", "0.00", "0.01",
                                                         side="Bought"), "b.pdf")
    assert (buy.kind, buy.qty, buy.price, buy.fees) == (Kind.BUY, D(5), D("180.00"), D("0.01"))


def test_newer_trade_confirmation_fills_fees_of_gains_and_losses_sale(tmp_path, monkeypatch):
    from acb.web.store import Store
    st = Store(tmp_path / "data")
    gl, _ = etrade.parse_gains_losses(_gl(tmp_path))
    st._save(gl)
    rec = _stage_pdf(st, monkeypatch, CONFIRMATIONS_MS)
    assert rec["format"] == "etrade-trade-confirmation" and not [r for r in rec["rows"] if r["status"] == "new"]
    a = next(t for t in st.txns() if t.kind == Kind.SELL and t.date == date(2023, 12, 11))
    assert (a.qty, a.price, a.fees) == (D(30), D("100.010000"), D("9.99"))
