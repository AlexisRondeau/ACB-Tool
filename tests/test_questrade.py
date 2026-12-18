"""Questrade account activities (Excel), from a made-up export."""
from datetime import date
from decimal import Decimal as D

import openpyxl

from acb.importers import questrade
from acb.models import Kind

HEAD = ["Transaction Date", "Settlement Date", "Action", "Symbol", "Description", "Quantity", "Price", "Gross Amount",
        "Commission", "Net Amount", "Currency", "Account #", "Activity Type", "Account Type"]
AGENT = "NOUS AVONS AGI COMME AGENT"


def row(day, action, sym, desc, qty, price, gross, comm, net, cur, activity, acct="Individual cash"):
    return [f"{day} 12:00:00 AM", f"{day} 12:00:00 AM", action, sym, desc, qty, price, gross, comm, net, cur,
            "QT-ACCT-9876", activity, acct]


ROWS = [
    row("2025-03-03", "Buy", "ACME", f"ACME CORP {AGENT}", "10.00000", "50.00000000", "-500.00", "-4.95", "-504.95",
        "USD", "Trades"),
    row("2025-03-03", "Buy", "MAPL.TO", f"MAPLE FOODS INC COM {AGENT}", "20.00000", "30.00000000", "-600.00", "0.00",
        "-600.00", "CAD", "Trades"),
    row("2025-06-10", "DIV", "A999999", "ACME CORP CASH DIV ON 10 SHS REC 06/01/25 PAY 06/10/25 NON-RES TAX WITHHELD",
        "0.00000", "0.00000000", "0.00", "0.00", "8.50", "USD", "Dividends"),
    row("2025-06-12", "DIV", ".MAPL", "MAPLE FOODS INC COM CASH DIV ON 20 SHS REC 06/01/25 PAY 06/12/25",
        "0.00000", "0.00000000", "0.00", "0.00", "4.00", "CAD", "Dividends"),
    row("2025-07-01", "DIV", ".ZZZ", "ZED HOLDINGS CASH DIV ON 5 SHS", "0", "0", "0", "0", "1.00", "CAD", "Dividends"),
    row("2025-09-15", "Sell", "ACME", f"ACME CORP {AGENT}", "-4.00000", "60.00000000", "240.00", "-4.95", "235.05",
        "USD", "Trades"),
    row("2025-09-16", "FXT", "", "CONVERSION - USD/CAD", "0", "0", "0", "0", "-235.05", "USD", "FX conversion"),
    row("2025-09-17", "EFT", "", "Withdrawal", "0", "0", "0", "0", "-300.00", "CAD", "Withdrawals"),
    row("2025-04-01", "Buy", "XEQT.TO", f"ISHARES CORE EQUITY {AGENT}", "5.00000", "30.00000000", "-150.00", "0.00",
        "-150.00", "CAD", "Trades", acct="Individual TFSA"),
]


def _xlsx(tmp_path, rows=ROWS):
    wb = openpyxl.Workbook()
    ws = wb.active
    ws.title = "Activities"
    ws.append(HEAD)
    for r in rows:
        ws.append(r)
    p = tmp_path / "Questrade_Activities_for_01Jan2025_to_31Dec2025.xlsx"
    wb.save(p)
    return p


def test_trades_dividends_and_skips(tmp_path):
    p = _xlsx(tmp_path)
    assert questrade.detect_xlsx(p) == "questrade-activities"
    txns, warnings = questrade.parse_xlsx(p)
    buys = [t for t in txns if t.kind == Kind.BUY]
    assert [(t.symbol, t.qty, t.price, t.fees, t.currency) for t in buys] == [
        ("ACME", D(10), D(50), D("4.95"), "USD"), ("MAPL.TO", D(20), D(30), D(0), "CAD")]   # TFSA buy skipped
    sell = next(t for t in txns if t.kind == Kind.SELL)
    assert (sell.date, sell.qty, sell.price, sell.fees) == (date(2025, 9, 15), D(4), D(60), D("4.95"))
    divs = {(t.symbol, t.kind): t for t in txns if t.kind in (Kind.DIVIDEND, Kind.WITHHOLDING)}
    acme, tax = divs[("ACME", Kind.DIVIDEND)], divs[("ACME", Kind.WITHHOLDING)]
    assert (acme.amount, tax.amount, acme.dividend_type) == (D("10.00"), D("1.50"), "foreign")   # 8.50 / 0.85
    assert questrade.TREATY_NOTE in acme.note and acme.source != tax.source
    assert divs[("MAPL.TO", Kind.DIVIDEND)].amount == D("4.00") and ("MAPL.TO", Kind.WITHHOLDING) not in divs
    assert ("ZZZ.TO", Kind.DIVIDEND) in divs                                   # no trade in the file: Questrade's code
    text = " ".join(warnings)
    assert "ZZZ.TO" in text and "Check the Symbol" in text
    assert "1 Individual TFSA" in text and "fx conversion (1)" in text and "withdrawals (1)" in text
    assert "1 US dividend(s)" in text
    assert all(t.account == "Questrade Individual cash" for t in txns)
    assert "9876" not in repr(txns)                                         # the account number isn't kept


def test_sources_are_stable_and_distinct(tmp_path):
    twice = ROWS + [ROWS[2]]                                                    # two identical rows stay two rows
    a, _ = questrade.parse_xlsx(_xlsx(tmp_path, twice))
    b, _ = questrade.parse_xlsx(_xlsx(tmp_path, twice))
    assert [t.source for t in a] == [t.source for t in b]
    assert len({t.source for t in a}) == len(a)


def test_store_imports_it_and_quick_start_ticks_it(tmp_path):
    from acb.web import quickstart
    from acb.web.store import Store
    st = Store(tmp_path / "data")
    p = _xlsx(tmp_path)
    rec = st.stage(p.name, p.read_bytes(), "")
    assert rec["format"] == "questrade-activities" and rec["status"] == "staged"
    st.accept(rec["id"], [r["row"] for r in rec["rows"] if r["include"]])
    assert sum(1 for t in st.txns() if t.kind == Kind.BUY) == 2
    qs = quickstart.files(st, ["questrade"])
    assert qs[0]["done"] and qs[0]["files"][0]["state"] == "added"
    again = st.stage(p.name, p.read_bytes(), "")                                # the same file again: nothing new
    assert not [r for r in again["rows"] if r["status"] == "new"]


def test_other_spreadsheets_are_not_questrade(tmp_path):
    wb = openpyxl.Workbook()
    wb.active.append(["Record Type", "Symbol", "Date Sold"])
    p = tmp_path / "other.xlsx"
    wb.save(p)
    assert questrade.detect_xlsx(p) is None
