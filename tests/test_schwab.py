from datetime import date
from decimal import Decimal as D
from pathlib import Path

from acb import journal
from acb.engine import Options, compute, link_sell_to_cover
from acb.fx import FixedFx
from acb.importers import parse, schwab
from acb.models import Kind

FIX = Path(__file__).parent / "fixtures"
BRK = FIX / "Individual_XXX999_Transactions_20260101-000000.csv"
EAC = FIX / "EquityAwardsCenter_Transactions_20260101000000.csv"


def test_brokerage_parsing():
    fmt, txns, warnings = parse(BRK)
    assert fmt == "schwab-brokerage"
    kinds = [t.kind for t in txns]
    assert kinds.count(Kind.SELL) == 2 and kinds.count(Kind.TRANSFER) == 2
    assert len({t.source for t in txns}) == len(txns)  # identical rows still get distinct ids
    as_of = [t for t in txns if t.kind == Kind.TRANSFER and t.qty == 4][0]
    assert as_of.date == date(2025, 6, 17)
    wh = [t for t in txns if t.kind == Kind.WITHHOLDING][0]
    assert wh.amount == D("1.50")
    assert len(warnings) == 2 and "Mystery Action" in warnings[0]
    assert "1 × Wire Sent" in warnings[1] and "1 × Journal" in warnings[1] and "sell-to-cover" in warnings[1]


def test_eac_sell_to_cover_vs_net_withholding():
    fmt, txns, _ = parse(EAC)
    assert fmt == "schwab-eac"
    vests = sorted((t for t in txns if t.kind == Kind.VEST), key=lambda t: t.date)
    june, sept = vests
    assert june.qty == 10 and june.sell_to_cover_qty == 6 and june.price == D("100.00")  # all shares acquired
    assert sept.qty == 4 and sept.sell_to_cover_qty == 0 and sept.price == D("90.00")    # net only
    espp = [t for t in txns if t.kind == Kind.ESPP][0]
    assert espp.qty == 5 and espp.price == D("85.00") and espp.date == date(2025, 9, 14)


def test_end_to_end_no_double_counting(tmp_path):
    j = tmp_path / "journal.csv"
    all_txns = []
    for f in (BRK, EAC, BRK):  # second BRK import must add nothing
        _, txns, _ = parse(f)
        all_txns, _ = journal.merge(all_txns, txns)
    journal.write(j, all_txns)
    txns = journal.read(j)
    assert len(txns) == len(all_txns)
    link_sell_to_cover(txns)
    res = compute(txns, FixedFx("1"), Options(today=date(2030, 1, 1)))["ACME"]
    # June vest 10 shares, then two sales of 6: the second sale exceeds what is known (missing history).
    # Transfers ("Stock Plan Activity") must add nothing: 10 - 6 - 4 (clamped) + 5 ESPP + 4 Sept net = 9.
    assert res.shares == 9
    assert len(res.dispositions) == 2
    assert any("missing" in w for w in res.warnings)
    assert res.dispositions[0].eligible_47_3


def test_adjustedcostbase_ca_import_reproduces_site_numbers():
    from acb.importers import parse as parse_any
    fmt, txns, warnings = parse_any(FIX / "AdjustedCostBase.ca.Acme.2026-01-01.csv")
    assert fmt == "adjustedcostbase.ca"
    assert any("not a capital gain" in w for w in warnings)
    res = compute(txns, FixedFx("1"), Options(today=date(2030, 1, 1)))["ACME"]
    assert res.shares == 10 and res.acb == D("500")
    assert res.dispositions[0].gain == D("99")


def test_account_name_ignores_stored_file_prefix(tmp_path):
    f = tmp_path / "7fc1f1818e76cdc8-Individual_XXX999_Transactions_20260101-000000.csv"
    f.write_bytes(BRK.read_bytes())
    _, txns, _ = parse(f)
    assert {t.account for t in txns} == {"Schwab Individual XXX999"}


def test_brokerage_rows_before_a_known_split_are_restated(tmp_path):
    f = tmp_path / "Individual_XXX999_Transactions_20240801-000000.csv"
    f.write_text('"Date","Action","Symbol","Description","Quantity","Price","Fees & Comm","Amount"\n'
                 '"07/22/2024","Sell","AVGO","BROADCOM INC","50","$160.00","$0.05","$7999.95"\n'
                 '"07/12/2024","Stock Split","AVGO","BROADCOM INC","180","","",""\n'
                 '"06/20/2024","Sell","AVGO","BROADCOM INC","2","$1,700.00","$0.05","$3399.95"\n'
                 '"06/18/2024","Stock Plan Activity","AVGO","BROADCOM INC","20","","",""\n')
    _, txns, warnings = parse(f)
    pre = [t for t in txns if t.date == date(2024, 6, 20)][0]
    assert pre.qty == 20 and pre.price == D("170") and pre.fees == D("0.05") and "x10" in pre.note
    post = [t for t in txns if t.date == date(2024, 7, 22)][0]
    assert post.qty == 50 and post.price == D("160")
    moved = [t for t in txns if t.kind == Kind.TRANSFER][0]
    assert moved.qty == 200
    assert not any(t.kind == Kind.SPLIT for t in txns)
    assert any("converted to the post-split basis" in w for w in warnings)
    assert any("2 row(s) dated before a stock split" in w for w in warnings)


def test_dividend_actions_spelled_div_are_income(tmp_path):
    f = tmp_path / "Individual_XXX123_Transactions_20250101.csv"
    f.write_text('"Date","Action","Symbol","Description","Quantity","Price","Fees & Comm","Amount"\n'
                 '"01/15/2025","Pr Yr Cash Div","AVGO","BROADCOM INC","","","","$12.00"\n'
                 '"01/15/2025","Pr Yr NRA Tax","AVGO","BROADCOM INC","","","","-$1.80"\n'
                 '"03/31/2025","Special Qual Div","AVGO","BROADCOM INC","","","","$5.25"\n'
                 '"03/31/2025","NRA Tax Adj","AVGO","BROADCOM INC","","","","$0.79"\n')
    txns, warnings = schwab.parse_brokerage(f)
    assert [(t.kind, t.amount) for t in txns] == [(Kind.DIVIDEND, D("12.00")), (Kind.WITHHOLDING, D("1.80")),
                                                  (Kind.DIVIDEND, D("5.25")), (Kind.WITHHOLDING, D("-0.79"))]
    assert not any("unrecognized" in w for w in warnings)
