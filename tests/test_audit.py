"""Tax audit kept as tests (December 2026): hand-worked amounts, a second calculator written separately from the engine,
and overlapping broker files imported in every order. Every name, account and number here is made up."""
import csv
import io
import itertools
import random
from datetime import date, timedelta
from decimal import Decimal as D
from fractions import Fraction as F
from pathlib import Path

import openpyxl
import pytest
from fastapi.testclient import TestClient

from acb.engine import Options, compute, link_sell_to_cover
from acb.fx import FixedFx
from acb.importers import etrade, questrade, schwab, td
from acb.income import summarize
from acb.models import Kind as K, Txn
from acb.web import export, services
from acb.web import store as store_mod
from acb.web.app import create_app
from acb.web.store import Store
from tests import test_etrade as TE
from tests import test_questrade as TQ
from tests.test_dedupe import EAC, _eac_csv
from tests.test_fidelity import LINES, _espp_conf, _rsu_conf, _sale_conf, _year_end
from tests.test_td import _texts

FX = FixedFx("1.35")
OLD = Options(today=date(2040, 1, 1))


def T(day, kind, qty="0", price="0", fees="0", amount="0", fx="1", sym="ACME", **k):
    return Txn(date.fromisoformat(day), kind, sym, D(str(qty)), D(str(price)), D(str(fees)), D(str(amount)), fx=D(fx), **k)


def run(txns, opt=OLD, sym="ACME"):
    link_sell_to_cover(txns)
    return compute(txns, FixedFx("1"), opt)[sym]


# ---------------------------------------------------------------- second calculator
ACQ = {"BUY", "VEST", "ESPP", "DRIP"}


def second(ev):
    """Shares, ACB, gains and loss still waiting, in exact fractions and a different way from the engine: everything is
    first put in final shares (so splits vanish), then replayed day by day."""
    splits = [(e["d"], F(e["q"])) for e in ev if e["k"] == "SPLIT"]
    rows = []
    for i, e in enumerate(ev):
        if e["k"] != "SPLIT":
            f = F(1)
            for day, ratio in splits:
                f *= ratio if e["d"] < day else 1
            rows.append({**e, "Q": F(e["q"]) * f, "i": i})
    held = lambda day: max(F(0), sum(e["Q"] if e["k"] in ACQ else -e["Q"] if e["k"] == "SELL" else 0
                                     for e in rows if e["d"] <= day))
    shares = cost = wait = gains = F(0)
    for day in sorted({e["d"] for e in rows}):
        today = [e for e in rows if e["d"] == day]
        for e in today:
            if e["k"] in ACQ:
                shares += e["Q"]
                cost += (F(e["q"]) * F(e["p"]) + F(e["fee"])) * F(e["fx"]) + wait
                wait = F(0)
        for e in today:
            if e["k"] in ("ROC", "RCGD"):
                cost += F(e["amt"]) * F(e["fx"]) * (1 if e["k"] == "RCGD" else -1)
                if cost < 0:
                    gains, cost = gains - cost, F(0)
        sales = [e for e in today if e["k"] == "SELL"]
        if not sales:
            continue
        each = cost / shares
        result = [((F(e["q"]) * F(e["p"]) - F(e["fee"])) * F(e["fx"]) - each * e["Q"], e["Q"]) for e in sales]
        shares -= sum(q for _, q in result)
        cost = each * shares
        lost, sold = sum(g for g, _ in result if g < 0), sum(q for g, q in result if g < 0)
        denied = F(0)
        if lost:
            near = sum(e["Q"] for e in rows if e["k"] in ACQ and abs((e["d"] - day).days) <= 30)
            denied = -lost * min(sold, near, held(day + timedelta(30))) / sold
        gains += sum(g for g, _ in result) + denied
        if shares > 0:
            cost += denied
        else:
            wait += denied
    return shares, cost, gains, wait


def history(rnd):
    d, ev, held = date(2020, 1, 2), [], F(0)
    for _ in range(rnd.randint(3, 25)):
        d += timedelta(rnd.choice([0, 0, 1, 3, 10, 20, 29, 30, 31, 45, 90]))
        k = rnd.choices(["BUY", "VEST", "ESPP", "DRIP", "SELL", "ROC", "RCGD", "SPLIT"], [3, 4, 2, 2, 8, 1, 1, .4])[0]
        e = dict(d=d, k=k, q="0", p="0", fee="0", amt="0", fx=str(round(rnd.uniform(1.2, 1.45), 4)))
        if k == "SPLIT":
            if any(x["d"] == d for x in ev):
                continue
            e["q"] = rnd.choice(["10", "3", "2"])
            held *= int(e["q"])
        elif k in ("ROC", "RCGD"):
            if held <= 0 or any(x["d"] == d and x["k"] == "SELL" for x in ev):
                continue
            e["amt"] = str(rnd.randint(1, 900))
        elif k == "SELL":
            q = held if rnd.random() < .2 else F(int(held * 1000 * F(rnd.randint(1, 99), 100)), 1000)
            e["q"] = str(D(q.numerator) / D(q.denominator))
            if q <= 0 or F(e["q"]) != q:
                continue
            e["p"], e["fee"] = str(round(rnd.uniform(20, 200), 2)), str(round(rnd.uniform(0, 10), 2))
            held -= q
        else:
            e["q"] = str(rnd.choice([rnd.randint(1, 300), round(rnd.uniform(.01, 50), 3)]))
            e["p"], e["fee"] = str(round(rnd.uniform(20, 200), 4)), str(rnd.choice([0, 4.95]))
            held += F(e["q"])
        ev.append(e)
    return ev


def test_a_second_calculator_agrees_on_random_histories():
    rnd, losses = random.Random(20261222), 0
    for n in range(1200):
        ev = history(rnd)
        if not ev:
            continue
        r = compute([Txn(e["d"], K(e["k"]), "X", D(e["q"]), D(e["p"]), D(e["fee"]), D(e["amt"]), fx=D(e["fx"]),
                         source=str(i)) for i, e in enumerate(ev)], FixedFx("1"), OLD)["X"]
        mine = second(ev)
        got = (r.shares, r.acb, sum(x.gain for x in r.dispositions))
        assert all(abs(float(a) - float(b)) < .005 for a, b in zip(mine, got)), (n, ev)
        assert r.ledger[-1].acb_after == r.acb and abs(r.ledger[-1].shares_after - r.shares) < D("1e-9")
        losses += any(x.denied_loss for x in r.dispositions)
    assert losses > 400


# ---------------------------------------------------------------- worked amounts
def test_a_loss_sale_gives_the_same_result_however_the_broker_fills_it():
    """300 bought at 200, 200 sold at 180 (loss 4,000), 30 vest a week later: 30/200 of the loss is denied."""
    for fills in ([200], [100, 100], [50] * 4, [20] * 10, [150, 30, 20]):
        r = run([T("2023-01-10", K.BUY, 300, 200)] + [T("2025-03-10", K.SELL, q, 180) for q in fills]
                + [T("2025-03-17", K.VEST, 30, 185)])
        assert sum(d.denied_loss for d in r.dispositions) == 600, fills
        assert sum(d.gain for d in r.dispositions) == -3400 and r.shares == 130
        assert r.acb == 100 * 200 + 600 + 30 * 185


def test_a_gain_the_same_day_does_not_shrink_the_denied_loss():
    r = run([T("2023-01-10", K.BUY, 100, 100), T("2025-03-10", K.SELL, 50, 110), T("2025-03-10", K.SELL, 10, 90),
             T("2025-03-12", K.BUY, 10, 95)])
    assert [(d.raw_gain, d.denied_loss) for d in r.dispositions] == [(500, 0), (-100, 100)]


STC = "RSU award; {} sold to cover at $99.50"


def _awards(*sizes, day="2025-06-16"):
    return [T(day, K.VEST, q, 100, lot=f"A{i}@{day}", sell_to_cover_qty=D(s), source=f"v{i}", note=STC.format(s))
            for i, (q, s) in enumerate(sizes, 1)]


@pytest.mark.parametrize("sales, left", [
    ([151], 129), ([43, 108], 129), ([100, 51], 129), ([43, 50, 58], 129),      # combined, separate, split any way
    ([171], 109),                                                              # in one order with 20 more shares sold
])
def test_sell_to_cover_shares_are_removed_once(sales, left):
    txns = _awards((80, 43), (200, 108)) + [T("2025-06-17", K.SELL, q, "99.50") for q in sales]
    assert link_sell_to_cover(txns) == []
    r = compute(txns, FixedFx("1"), OLD)["ACME"]
    assert r.shares == left and not r.missing_shares
    assert sum(d.qty for d in r.dispositions) == sum(sales)


def test_a_vest_without_its_sale_is_still_counted_net():
    txns = _awards((200, 108)) + [T("2025-06-19", K.SELL, 20, "101.00")]       # another sale, too small and at another price
    assert len(link_sell_to_cover(txns)) == 1
    assert compute(txns, FixedFx("1"), OLD)["ACME"].shares == 72


def test_awards_sold_in_one_order_can_be_designated():
    """s.47(3): the 151 shares sold use the vest value (100), not the average with the old shares at 10."""
    txns = [T("2020-01-02", K.BUY, 500, 10)] + _awards((80, 43), (200, 108)) + [T("2025-06-17", K.SELL, 151, 101)]
    r = run(txns, Options(designate_47_3=True, today=date(2040, 1, 1)))
    d = r.dispositions[0]
    assert d.designated_47_3 and d.acb == 15100 and d.gain == 151 and r.shares == 629
    assert r.acb == 5000 + 129 * 100


def test_the_merger_as_a_taxable_sale():
    rows = [T("2020-01-02", K.BUY, 100, 120, sym="VMW", fx="1.37")] + etrade.merger_rows(D(50), D(50), fees=D(20))
    r = compute(rows, FixedFx("1.37"), OLD)
    assert r["VMW"].dispositions[0].gain == (D("7125") + D("12.6") * D("979.5") - 20 - 12000) * D("1.37")
    assert r["AVGO"].shares == 126 and r["AVGO"].acb == D("12.6") * D("979.5") * D("1.37")


# ---------------------------------------------------------------- the same history from several files, in any order
@pytest.fixture
def pdf(monkeypatch):
    texts = {}
    monkeypatch.setattr(store_mod.pdf_text, "extract_text", lambda p: texts[Path(p).read_bytes()])

    def make(name, text):
        data = b"%PDF-1.4 " + name.encode()
        texts[data] = text
        return f"{name}.pdf", data
    return make


def _accept(st, rid):
    rec = st.reclassify(rid)                                                  # as the review page does
    if rec["status"] == "staged":
        st.accept(rid, [r["row"] | {"_status": r["status"]} for r in rec["rows"] if r["include"]])


def every_order(tmp_path, files, seed=()):
    """The store after importing the files in each order: one by one, then all uploaded before the first is accepted."""
    n = itertools.count()
    for order in itertools.permutations(files):
        for together in (False, True):
            st = Store(tmp_path / f"s{next(n)}")
            for i, row in enumerate(seed):
                st.add({"currency": "USD", "source": f"seed:{i}", **row})
            if together:
                for rid in [st.stage(*f, "")["id"] for f in order]:
                    _accept(st, rid)
            else:
                for f in order:
                    _accept(st, st.stage(*f, "")["id"])
            yield st, ([f[0] for f in order], "together" if together else "one by one")


def total(st, sym, *kinds, day=None):
    return sum(t.qty for t in st.txns() if t.symbol == sym and t.kind in kinds and (day is None or str(t.date) == day))


def errors(st):
    return [i["title"] for i in services.health(st, services.snapshot(st, FX)) if i["level"] == "error"]


BOUGHT = [{"date": "2022-01-03", "kind": "BUY", "symbol": "AVGO", "qty": "1000", "price": "50"}]


@pytest.mark.parametrize("parts", [["50"], ["30"], ["30", "20"], ["10", "15", "25"]])
def test_fidelity_summary_and_sale_confirmations(tmp_path, pdf, parts):
    files = [pdf("summary", LINES)] + [pdf(f"c{q}", _sale_conf(q, "150.0000", "0.10")) for q in parts]
    for st, how in every_order(tmp_path, files, BOUGHT):
        sold = [t for t in st.txns() if t.kind == K.SELL and str(t.date) == "2024-08-20"]
        assert sum(t.qty for t in sold) == 50, how
        assert abs(sum(t.qty * t.price for t in sold) - 7500) < D("0.01"), how
        assert not services.duplicates(st.txns()), how


def test_etrade_gains_losses_and_trade_confirmations(tmp_path, pdf):
    files = [("G&L_Expanded2023.xlsx", TE._gl(tmp_path).read_bytes()), pdf("conf", TE.CONFIRMATIONS_MS)]
    for st, how in every_order(tmp_path, files, BOUGHT):
        assert total(st, "AVGO", K.SELL, day="2023-12-11") == 30, how
        assert sum(t.fees for t in st.txns() if str(t.date) == "2023-12-11") > 0, how       # and the fees are in
        assert not services.duplicates(st.txns()), how


def test_etrade_confirmation_of_part_of_the_day(tmp_path, pdf):
    part = TE._conf_ms("12/11/2023", "12/13/2023", "2", "1,000.10", "9.95", "0.03")
    files = [("G&L_Expanded2023.xlsx", TE._gl(tmp_path).read_bytes()), pdf("part", TE.CONFIRMATIONS_MS.replace(
        TE.CONFIRMATIONS_MS, part + TE.CONFIRMATIONS_MS.split(part)[-1] if not TE.CONFIRMATIONS_MS.startswith(part) else part))]
    for st, how in every_order(tmp_path, files, BOUGHT):
        assert total(st, "AVGO", K.SELL, day="2023-12-11") == 30, how


@pytest.mark.parametrize("which", ["year-end", "confirmation", "both"])
def test_espp_purchase_from_a_report_and_from_the_sales(tmp_path, pdf, which):
    conf = pdf("espp", _espp_conf("56", "100.0000", "8,960.00", "5,600.00", "3,360.00", "SEP/13/2024", "AVGO"))
    files = [pdf("summary", LINES)] + {"year-end": [pdf("ye", _year_end())], "confirmation": [conf],
                                       "both": [pdf("ye", _year_end()), conf]}[which]
    for st, how in every_order(tmp_path, files, BOUGHT):
        rows = [t for t in st.txns() if t.kind == K.ESPP and str(t.date) == "2024-09-13"]
        assert sum(t.qty for t in rows) == 56 and {t.price for t in rows} == {D(160)}, how


def test_release_confirmation_gives_the_price_in_any_order(tmp_path, pdf):
    files = [("BenefitHistory.xlsx", TE._benefit(tmp_path).read_bytes()), pdf("release", TE.RELEASE)]
    for st, how in every_order(tmp_path, files):
        assert [t.price for t in st.txns() if t.kind == K.VEST] == [D("150.25")], how


def test_two_grants_of_the_same_size_are_two_vests(tmp_path, pdf):
    a, b = (_rsu_conf("100", "46", grant=g) for g in ("G1", "G2"))
    for files in ([pdf("a", a), pdf("b", b)], [pdf("a", a), pdf("ab", a + b)], [pdf("a", a), pdf("b", b), pdf("a2", a + " ")]):
        for st, how in every_order(tmp_path / files[-1][0], files):
            assert total(st, "ACME", K.VEST) == 108, how
    st = Store(tmp_path / "hand")                                             # typed by hand first: only one is there
    st.add({"date": "2024-06-14", "kind": "VEST", "symbol": "ACME", "qty": "54", "price": "50", "currency": "USD"})
    _accept(st, st.stage(*pdf("both", a + b), "")["id"])
    assert total(st, "ACME", K.VEST) == 108


def test_schwab_copy_and_fidelity_vests(tmp_path, pdf):
    kw = dict(day="DEC/15/2024", fmv="$100.00")
    files = [("EquityAwardsCenter_Transactions_1.csv", _eac_csv().encode()),
             pdf("rsu", _rsu_conf("80", "43", grant="G1", **kw) + _rsu_conf("200", "108", grant="G2", **kw))]
    for st, how in every_order(tmp_path, files):
        assert total(st, "ACME", K.VEST) == 129, how


def test_late_changes_are_announced_on_the_review_page(tmp_path, pdf):
    st = Store(tmp_path / "d")
    conf, summary = (st.stage(*f, "")["id"] for f in (pdf("c", _sale_conf("30", "150.0000", "0.10")), pdf("s", LINES)))
    _accept(st, summary)
    before = st.journal_path.read_bytes()
    row = st.reclassify(conf)["rows"][0]
    assert row["include"] and row["completes"] and "counted twice" in row["why"]
    assert st.journal_path.read_bytes() == before                             # looking changes nothing
    _accept(st, conf)
    assert total(st, "AVGO", K.SELL, day="2024-08-20") == 50


# ---------------------------------------------------------------- AdjustedCostBase.ca next to broker files
ACBCA_HEAD = ('"Adjusted Cost Base and Capital Gains Report for Acme"\n"Compiled by AdjustedCostBase.ca"\n\n"Information"\n'
              '"Name","Acme"\n"Ticker","ACME"\n\n"Transactions"\n"Date","Transaction","Amount","Shares","Amount/Share",'
              '"Commission","Capital Gain (Loss)","Share Balance","Change in ACB","New ACB","New ACB/Share","Memo"\n')


def acbca(*rows):
    return "AdjustedCostBase.ca.Acme.2026-01-02.csv", (ACBCA_HEAD + "".join(
        f'"{d}","{k}","{a}","{q}","1","0.00","1.00","","","","",""\n' for d, k, q, a in rows)).encode()


def test_acbca_export_next_to_the_broker_files(tmp_path, pdf):
    kw = dict(day="DEC/15/2024", fmv="$100.00", symbol="ACME")
    vests = pdf("rsu", _rsu_conf("80", "43", grant="G1", **kw) + _rsu_conf("200", "108", grant="G2", **kw))
    theirs = acbca(("2024-Dec-16", "Buy", "129", "20000"), ("2024-Dec-20", "Buy", "7", "2000"))
    for st, how in every_order(tmp_path, [vests, theirs]):
        assert total(st, "ACME", K.VEST, K.BUY) == 136, how                     # 129, and 7 that aren't at the broker
        assert not errors(st), how


def test_acbca_export_next_to_schwab_vests_with_shares_sold_for_tax(tmp_path):
    lapse = [{"Date": "06/16/2025", "Action": "Lapse", "Symbol": "ACME", "Description": "Restricted Stock Lapse", "Quantity": "80"},
             {"AwardDate": "01/01/2024", "AwardId": "A1", "FairMarketValuePrice": "$100.00", "SalePrice": "$99.50",
              "SharesSoldWithheldForTaxes": "43", "NetSharesDeposited": "37", "Taxes": "$1.00"}]
    sale = ("Individual_XXX999_Transactions_20260101-000000.csv",
            b'"Date","Action","Symbol","Description","Quantity","Price","Fees & Comm","Amount"\n'
            b'"06/17/2025","Sell","ACME","ACME CORP","43","$99.50","","$4278.50"\n')
    for st, how in every_order(tmp_path, [eac(lapse), sale, acbca(("2025-Jun-17", "Buy", "37", "4400"))]):
        if any("AdjustedCostBase.ca" in e for e in errors(st)):                 # flagged, with a one-click fix
            services.acbca_copies(st)
        r = services.snapshot(st, FX).results["ACME"]
        assert r.shares == 37 and not r.missing_shares, how
        assert not errors(st), how


def test_acbca_copies_already_in_are_flagged_and_removed(tmp_path, pdf):
    st = Store(tmp_path / "d")
    _accept(st, st.stage(*acbca(("2024-Dec-16", "Buy", "129", "20000")), "")["id"])
    for i, q in enumerate((37, 92)):
        st.add({"date": "2024-12-15", "kind": "VEST", "symbol": "ACME", "qty": str(q), "price": "100", "currency": "USD",
                "account": "Fidelity Stock Plan", "source": f"fidelity:rsu:{i}"})
    assert any("AdjustedCostBase.ca" in e for e in errors(st))
    c = TestClient(create_app(tmp_path / "d", fx=FX), headers={"x-acb": "1"})
    assert c.post("/api/acbca-copies/remove").json()["changed"] == 1
    assert total(st, "ACME", K.VEST, K.BUY) == 129 and not errors(st)
    assert c.post("/api/acbca-copies/other").status_code == 404


# ---------------------------------------------------------------- sales made in the Schwab Equity Awards account
def eac(rows, extra=()):
    cols = next(csv.reader([EAC.read_text().splitlines()[0]])) + list(extra)
    buf = io.StringIO()
    w = csv.DictWriter(buf, cols, restval="", quoting=csv.QUOTE_ALL)
    w.writeheader()
    w.writerows(rows)
    return "EquityAwardsCenter_Transactions_2.csv", buf.getvalue().encode()


SALE = {"Date": "07/01/2025", "Action": "Sale", "Symbol": "ACME", "Description": "Share Sale", "Quantity": "30",
        "FeesAndCommissions": "$0.05"}


def test_sales_made_from_equity_awards_are_read(tmp_path):
    name, data = eac([SALE | {"Amount": "$3,059.95"}, {"Shares": "10", "SalePrice": "$100.00"},
                      {"Shares": "20", "SalePrice": "$103.00"}], extra=["Shares"])
    p = tmp_path / name
    p.write_bytes(data)
    (t,), warnings = schwab.parse_eac(p)
    assert (t.kind, t.qty, t.price, t.fees) == (K.SELL, 30, 102, D("0.05")) and "Equity Awards" in warnings[0]
    p.write_bytes(eac([SALE | {"Amount": "$2,999.95"}])[1])                   # no detail lines: from the amount
    assert schwab.parse_eac(p)[0][0].price == 100


def test_a_file_imported_before_sales_were_read_is_flagged(tmp_path):
    st = Store(tmp_path / "d")
    st._write_json("imports.json", [{"id": "x", "filename": "Equity.csv", "format": "schwab-eac", "status": "accepted",
                                     "created": "2026-01-01", "warnings": ["Equity.csv: skipped unrecognized action 'Sale' on"]}])
    assert any("Equity Awards account are missing" in e for e in errors(st))
    _accept(st, st.stage(*eac([SALE | {"Amount": "$2,999.95"}]), "")["id"])
    assert total(st, "ACME", K.SELL) == 30
    assert not any("Equity Awards account are missing" in e for e in errors(st))


# ---------------------------------------------------------------- shares from before a split
def _bh(tmp_path, gain, vested=10, released=6):
    h = TE.RS_HEAD
    row = lambda **kv: [kv.get(x) for x in h[:24]] + [kv.get("_" + x) for x in h[24:]]
    return TE._xlsx(tmp_path / "BenefitHistory.xlsx", {"Restricted Stock": [
        h, row(**{"Record Type": "Grant", "Symbol": "AVGO", "Grant Number": "G9"}),
        row(**{"Record Type": "Event", "Grant Number": "G9", "Date": "03/01/2024", "Event Type": "Shares vested", "Qty. or Amount": vested}),
        row(**{"Record Type": "Event", "Grant Number": "G9", "Date": "03/01/2024", "Event Type": "Shares released", "Qty. or Amount": released}),
        row(**{"Record Type": "Vest Schedule", "Grant Number": "G9", "_Vest Period": 1, "_Vest Date": "03/01/2024", "_Vested Qty.": vested}),
        row(**{"Record Type": "Tax Withholding", "Grant Number": "G9", "_Vest Period": 1, "_Tax Description": "Canada", "_Taxable Gain": gain})]})


def test_etrade_vests_before_the_split_are_in_todays_shares(tmp_path):
    (t,), _ = etrade.parse_xlsx(_bh(tmp_path, 13000))
    assert (t.qty, t.price) == (60, 130)                                      # 6 at 1,300
    (t,), _ = etrade.parse_xlsx(_bh(tmp_path, 13000, vested=100, released=60))
    assert (t.qty, t.price) == (60, 130) and "split" not in t.note            # a file E*TRADE had already restated


def test_questrade_and_td_rows_before_a_split(tmp_path):
    rows = [TQ.row("2024-01-10", "Buy", "NVDA", f"NVIDIA CORP {TQ.AGENT}", "10", "500", "-5000", "0", "-5000", "USD", "Trades"),
            TQ.row("2024-06-10", "", "NVDA", "NVIDIA CORP STK SPLIT ON 10 SHS", "90", "0", "0", "0", "0", "USD", "Corporate actions"),
            TQ.row("2025-01-10", "Sell", "NVDA", f"NVIDIA CORP {TQ.AGENT}", "-100", "140", "14000", "0", "14000", "USD", "Trades")]
    txns, warnings = questrade.parse_xlsx(TQ._xlsx(tmp_path, rows))
    assert [(t.qty, t.price) for t in txns] == [(100, 50), (100, 140)]
    assert any("today's shares" in w for w in warnings) and not any("by hand" in w for w in warnings)
    cad, warnings = questrade.parse_xlsx(TQ._xlsx(tmp_path, [r[:10] + ["CAD"] + r[11:] if r[10] == "USD" else r for r in rows[:1]]))
    if cad[0].currency == "CAD":                                              # a depositary receipt doesn't split with it
        assert cad[0].qty == 10 and any("CDR" in w for w in warnings)


def test_rows_from_before_a_split_already_in_can_be_converted(tmp_path):
    row = {"date": "2024-01-10", "kind": "BUY", "symbol": "NVDA", "qty": "10", "price": "500", "currency": "USD",
           "account": "Questrade Cash", "source": "questrade:a:0"}
    split = {"date": "2024-06-10", "kind": "SPLIT", "symbol": "NVDA", "qty": "10"}
    schwab_row = {"date": "2024-02-01", "kind": "VEST", "symbol": "NVDA", "qty": "100", "price": "60", "currency": "USD",
                  "account": "Schwab Equity Awards", "source": "schwab-eac:z:0"}
    fine = Store(tmp_path / "fine")                                           # old shares plus a Split: adds up already
    for r in (row, split):
        fine.add(r)
    assert not errors(fine)
    st = Store(tmp_path / "d")
    for r in (row, split, schwab_row):
        st.add(r)
    assert any("before the stock split" in e for e in errors(st))
    c = TestClient(create_app(tmp_path / "d", fx=FX), headers={"x-acb": "1"})
    assert c.post("/api/split-basis/NVDA/convert").json()["changed"] == 1
    r = services.snapshot(st, FX).results["NVDA"]
    assert r.shares == 200 and r.acb == (5000 + 6000) * D("1.35") and not errors(st)


# ---------------------------------------------------------------- what is filed
def test_year_page_excel_and_summary_agree(tmp_path):
    st = Store(tmp_path / "d")
    for i, r in enumerate([
            {"date": "2023-01-10", "kind": "BUY", "qty": "1000", "price": "70"},
            {"date": "2024-06-03", "kind": "SELL", "qty": "30", "price": "140", "fees": "5"},
            {"date": "2024-09-03", "kind": "SELL", "qty": "20", "price": "150", "fx": "1.36"},
            {"date": "2024-09-03", "kind": "SELL", "qty": "10", "price": "151", "currency": "CAD"},
            {"date": "2024-12-31", "kind": "SELL", "qty": "10", "price": "230"}]):       # settles in 2025
        st.add({"symbol": "AVGO", "currency": "USD", "source": f"m:{i}", **r})
    snap = services.snapshot(st, FX)
    g = {x["year"]: x for x in services.gains_by_year(snap)}
    each = D(70) * D("1.35")
    gain = (30 * 140 - 5) * D("1.35") + 20 * 150 * D("1.36") + 1510 - 60 * each
    assert g[2024]["gain"] == gain and g[2024]["sales"] == 3 and g[2025]["gain"] == 2300 * D("1.35") - 10 * each
    wb = openpyxl.load_workbook(io.BytesIO(export.excel(st, FX, 2024)))
    ws = wb["Sales (Sched 3-G)"]
    head = [c.value for c in ws[1]]
    rows = [dict(zip(head, r)) for r in ws.iter_rows(min_row=2)]
    assert [r["Settlement date"].value.date().isoformat() for r in rows[:3]] == ["2024-06-04", "2024-09-04", "2024-09-04"]
    for name in ("Proceeds", "ACB", "Reported gain/(loss)"):
        assert rows[0][name].number_format == export.MONEY
    assert [(r["Currency"].value, r["FX rate (to CAD)"].value) for r in rows[:3]] == [("USD", 1.35), ("USD", 1.36), ("CAD", 1)]
    assert rows[3]["Reported gain/(loss)"].value == pytest.approx(float(gain))
    summary = {r[0].value: r[1].value for r in wb["Summary"].iter_rows()}
    assert summary["Net capital gain / (loss) (CAD)"] == pytest.approx(float(gain))
    assert summary["Foreign shares: highest total cost in the year (for form T1135)"] == 94500
    assert f"{gain:,.2f}" in export.summary_html(st, FX, 2024)
    page = TestClient(create_app(tmp_path / "d", fx=FX), headers={"x-acb": "1"}).get("/years/2024").text
    assert f"{gain:,.2f}" in page and "Form T1135 is" not in page                     # cost C$94,500: under the limit
    st.add({"symbol": "NVDA", "currency": "USD", "date": "2024-03-01", "kind": "BUY", "qty": "100", "price": "60"})
    page = TestClient(create_app(tmp_path / "d", fx=FX), headers={"x-acb": "1"}).get("/years/2024").text
    assert "Form T1135 is probably required" in page and "C$102,600" in page and "cra-foreign-income-verification" in page


def test_t1135_leaves_out_canadian_shares(tmp_path):
    st = Store(tmp_path / "d")
    for sym, cur in (("ATD.TO", "CAD"), ("SHOP.TO", "USD")):
        st.add({"symbol": sym, "currency": cur, "date": "2024-03-01", "kind": "BUY", "qty": "5000", "price": "60"})
    assert services.foreign_cost(services.snapshot(st, FX), 2024) is None


def test_a_us_dividend_paid_in_canadian_dollars_is_foreign():
    txns, _ = td.parse_text(next(_texts()).replace("dollar américain", "dollar canadien"), "x")
    lines = summarize(txns, FX, 2025)
    assert {l.currency for l in lines} == {"CAD"}
    taxed = {t.symbol for t in txns if t.kind == K.WITHHOLDING}
    assert taxed and all(l.dividend_type == "foreign" for l in lines if l.symbol in taxed)
    canadian = [T("2024-03-01", K.DIVIDEND, amount="10", sym="ATD.TO", currency="CAD")]
    assert summarize(canadian, FX, 2024)[0].dividend_type == "eligible"


def test_dividends_in_two_currencies_are_not_added_together():
    lines = summarize([T("2024-03-01", K.DIVIDEND, amount="100", currency="USD", fx="1.35"),
                       T("2024-03-01", K.WITHHOLDING, amount="15", currency="USD", fx="1.35"),
                       T("2024-04-01", K.DIVIDEND, amount="20", currency="CAD")], FX, 2024)
    assert [(l.currency, l.gross_orig, l.gross_cad, l.withheld_cad) for l in lines] == [("CAD", 20, 20, 0),
                                                                                       ("USD", 100, 135, D("20.25"))]


def test_the_merger_is_not_said_to_have_no_deferral(tmp_path):
    _, warnings = etrade.parse_merger_statement(TE.STATEMENT, "x")
    assert any("deferral" in w and "tax professional" in w for w in warnings) and not any("no rollover" in w for w in warnings)
    assert "tax deferral" in TestClient(create_app(tmp_path / "d", fx=FX), headers={"x-acb": "1"}).get("/vmware").text
