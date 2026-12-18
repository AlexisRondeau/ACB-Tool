from datetime import date
from decimal import Decimal as D

import pytest

from acb.engine import Options, compute, link_sell_to_cover, settle_date
from acb.fx import FixedFx
from acb.models import Kind, Txn

FX1 = FixedFx("1")  # CAD-like: makes hand-checking easy
OPT = Options(today=date(2030, 1, 1))


def T(d, kind, qty=0, price=0, fees=0, amount=0, sym="XYZ", cur="CAD", **kw):
    return Txn(date=date.fromisoformat(d), kind=kind, symbol=sym, qty=D(qty), price=D(price), fees=D(fees),
               amount=D(amount), currency=cur, **kw)


def run(txns, fx=FX1, opt=OPT):
    return compute(txns, fx, opt)["XYZ"]


def test_average_cost_buy_sell():
    r = run([T("2025-01-10", Kind.BUY, 100, 10, fees=10),   # ACB 1010
             T("2025-02-10", Kind.BUY, 100, 20, fees=10),   # ACB 3020, 15.10/sh
             T("2025-06-10", Kind.SELL, 50, 30, fees=10)])
    d = r.dispositions[0]
    assert d.acb == D("755")            # 50 x 15.10
    assert d.proceeds == D("1500") and d.outlays == D("10")
    assert d.gain == D("735")
    assert r.shares == 150 and r.acb == D("2265")


def test_usd_converted_at_each_transaction_date():
    fx = FixedFx({("USD", date(2025, 1, 10)): "1.30", ("USD", date(2025, 6, 10)): "1.40"})
    r = run([T("2025-01-10", Kind.BUY, 10, 100, cur="USD"),
             T("2025-06-10", Kind.SELL, 10, 100, cur="USD")], fx=fx)
    assert r.dispositions[0].gain == D("100.00")  # same USD price, gain purely from FX


def test_split_keeps_total_acb():
    r = run([T("2024-01-02", Kind.BUY, 10, 1000), T("2024-07-15", Kind.SPLIT, 10)])
    assert r.shares == 100 and r.acb == D("10000") and r.acb_per_share == D("100")


def test_roc_reduces_acb_and_excess_is_gain():
    r = run([T("2025-01-02", Kind.BUY, 10, 10), T("2025-03-01", Kind.ROC, amount=60),
             T("2025-06-01", Kind.ROC, amount=60)])
    assert r.acb == 0
    assert r.dispositions[0].kind == "ROC_EXCESS" and r.dispositions[0].gain == D("20")


def test_phantom_distribution_increases_acb():
    r = run([T("2025-01-02", Kind.BUY, 10, 10), T("2025-12-31", Kind.RCGD, amount=5)])
    assert r.acb == D("105") and r.shares == 10


def test_superficial_loss_full():
    # Sell at a loss and buy back within 30 days, still held at the end of the window.
    r = run([T("2025-01-02", Kind.BUY, 100, 10), T("2025-03-01", Kind.SELL, 100, 8),
             T("2025-03-15", Kind.BUY, 100, 8)])
    d = r.dispositions[0]
    assert d.raw_gain == D("-200") and d.denied_loss == D("200") and d.gain == 0
    assert r.acb == D("1000")  # 800 paid + 200 denied loss


def test_superficial_loss_partial():
    # CRA-style: S=100 sold, P=50 bought in the window, B=50 held at the end -> half denied.
    r = run([T("2025-01-02", Kind.BUY, 100, 10), T("2025-03-01", Kind.SELL, 100, 8),
             T("2025-03-10", Kind.BUY, 50, 8)])
    d = r.dispositions[0]
    assert d.denied_loss == D("100") and d.gain == D("-100")
    assert r.acb == D("500")


def test_no_superficial_loss_outside_window():
    r = run([T("2025-01-02", Kind.BUY, 100, 10), T("2025-03-01", Kind.SELL, 100, 8),
             T("2025-04-15", Kind.BUY, 100, 8)])
    assert r.dispositions[0].denied_loss == 0


def test_superficial_loss_counts_earlier_acquisition_in_window():
    # A vest 10 days before a loss sale still counts (window is 30 days before AND after).
    r = run([T("2025-01-02", Kind.BUY, 100, 10), T("2025-02-20", Kind.VEST, 20, 9),
             T("2025-03-01", Kind.SELL, 50, 8)])
    d = r.dispositions[0]
    # S=50, P=20, B=70 -> 20/50 of the loss denied
    assert d.denied_loss == -d.raw_gain * D(20) / D(50)


def test_open_window_warning():
    r = compute([T("2026-11-19", Kind.BUY, 10, 10), T("2026-11-20", Kind.SELL, 10, 9)], FX1,
                Options(today=date(2026, 11, 27)))["XYZ"]
    assert any("open until 2026-12-20" in w for w in r.dispositions[0].warnings)


def test_missing_history_warning():
    r = run([T("2025-01-02", Kind.SELL, 10, 10)])
    assert r.dispositions[0].warnings and "missing" in r.dispositions[0].warnings[0]


def sell_to_cover_txns():
    vest = T("2026-06-15", Kind.VEST, 100, 400, cur="USD", lot="A1@2026-06-15", sell_to_cover_qty=D(55))
    return [T("2026-01-02", Kind.BUY, 10, 300, cur="USD"), vest,
            T("2026-06-17", Kind.SELL, 55, 390, fees=D("0.45"), cur="USD")]


def test_sell_to_cover_pooled_by_default():
    txns = sell_to_cover_txns()
    link_sell_to_cover(txns)
    r = run(txns)
    d = r.dispositions[0]
    # pool: 10x300 + 100x400 = 43000 / 110 sh -> 390.909/sh
    assert d.acb == D(43000) * 55 / 110
    assert not d.designated_47_3 and d.eligible_47_3


def test_sell_to_cover_designated_47_3_uses_vest_fmv():
    txns = sell_to_cover_txns()
    link_sell_to_cover(txns)
    assert txns[2].lot == "A1@2026-06-15"
    r = run(txns, opt=Options(designate_47_3=True, today=date(2030, 1, 1)))
    d = r.dispositions[0]
    assert d.designated_47_3
    assert d.acb == D(55 * 400)
    assert d.raw_gain == D(55 * 390) - D("0.45") - D(55 * 400)
    # The other 45 vested shares are still identical property held -> loss is superficial.
    assert d.denied_loss == -d.raw_gain
    assert r.shares == 55 and r.acb == D(3000 + 45 * 400) - d.raw_gain


def test_opening_balance():
    r = run([T("2025-01-01", Kind.OPENING, 100, amount=5000), T("2025-02-01", Kind.SELL, 50, 60)])
    assert r.dispositions[0].gain == D("500")


def test_drip_adds_shares_and_acb():
    r = run([T("2025-01-02", Kind.BUY, 10, 10), T("2025-03-31", Kind.DRIP, D("0.5"), 12)])
    assert r.shares == D("10.5") and r.acb == D("106")


@pytest.mark.parametrize("trade,settle", [("2026-12-30", "2026-12-31"), ("2026-12-31", "2027-01-01"),
                                          ("2026-11-20", "2026-11-23"), ("2024-05-24", "2024-05-28")])
def test_settlement_and_tax_year(trade, settle):
    assert settle_date(date.fromisoformat(trade)) == date.fromisoformat(settle)


def test_unlinked_sell_to_cover_falls_back_to_net_shares():
    vest = T("2025-03-17", Kind.VEST, 100, 200, cur="USD", lot="B@2025-03-17", sell_to_cover_qty=D(54))
    txns = [vest]
    assert link_sell_to_cover(txns) == [vest]
    assert vest.qty == 46 and vest.sell_to_cover_qty == 0
    assert run(txns).shares == 46


def test_flagged_superficial_loss_is_denied_even_without_repurchase_in_same_security():
    sell = T("2025-09-17", Kind.SELL, 10, 90, superficial=True)
    r = run([T("2025-09-15", Kind.BUY, 10, 100), sell])
    assert r.dispositions[0].raw_gain == -100 and r.dispositions[0].gain == 0
    assert r.shares == 0
    assert any("could not be added" in w for w in r.warnings)  # denied amount must go to the kept shares


def test_fx_on_settlement_date_for_trades_only():
    from datetime import date
    from decimal import Decimal as D
    from acb.engine import Options, compute
    from acb.models import Kind, Txn

    class Fx:                      # a different rate every day: 1.30 + day/1000
        def rate(self, cur, d):
            return D("1.30") + D(d.day) / 1000

    buy = Txn(date(2026, 6, 16), Kind.BUY, "ZZZ", qty=D(10), price=D(100), currency="USD")   # Tue, settles Wed 17
    vest = Txn(date(2026, 6, 16), Kind.VEST, "ZZZ", qty=D(1), price=D(100), currency="USD")
    trade = compute([buy], Fx(), Options())["ZZZ"].acb
    settle = compute([buy], Fx(), Options(fx_settlement=True))["ZZZ"].acb
    assert trade == D(1000) * D("1.316") and settle == D(1000) * D("1.317")
    assert compute([vest], Fx(), Options(fx_settlement=True))["ZZZ"].acb == D(100) * D("1.316")


def test_schwab_withholding_reported_as_sale_at_fmv_is_not_a_missing_sale():
    from acb.engine import link_sell_to_cover
    withheld = Txn(date=date(2024, 6, 17), kind=Kind.VEST, symbol="X", qty=D("100"), price=D("173.51"), lot="A@1",
                   sell_to_cover_qty=D("60"), note="RSU award A: 100 vested at FMV 173.51; 60 sold to cover at $173.51")
    sold = Txn(date=date(2025, 12, 15), kind=Kind.VEST, symbol="X", qty=D("100"), price=D("339.81"), lot="B@1",
               sell_to_cover_qty=D("55"), note="RSU award B: 100 vested; 55 sold to cover at $332.85")
    fallbacks = link_sell_to_cover([withheld, sold])
    assert fallbacks == [sold]                           # only the real sale that's missing is reported
    assert withheld.qty == 40 and "withheld for tax at FMV" in withheld.note
    assert sold.qty == 45


def _boc(tmp_path, series):
    from acb.fx import BankOfCanadaFx
    fx = BankOfCanadaFx(tmp_path / "fx.json", offline=True)
    fx._cache = {"USD": {k: str(v) for k, v in series.items()}}
    return fx


def test_fx_not_yet_published_is_provisional(tmp_path):
    # Published through Mon Dec 14; a trade on Tue Dec 15 (rate due ~16:30 ET) uses Monday's rate as an estimate
    fx = _boc(tmp_path, {"2026-12-11": "1.36", "2026-12-14": "1.37"})
    assert fx.rate("USD", date(2026, 12, 15)) == D("1.37")
    assert fx.is_provisional("USD", date(2026, 12, 15))
    assert fx.is_provisional("USD", date(2026, 12, 16))      # future settlement date
    assert not fx.is_provisional("USD", date(2026, 12, 14))
    assert not fx.is_provisional("CAD", date(2026, 12, 15))


def test_fx_weekend_followed_by_published_day_is_final(tmp_path):
    fx = _boc(tmp_path, {"2026-12-11": "1.36", "2026-12-14": "1.37"})
    assert fx.rate("USD", date(2026, 12, 12)) == D("1.36")   # Saturday -> Friday's rate, as CRA accepts
    assert not fx.is_provisional("USD", date(2026, 12, 12))


def test_snapshot_flags_provisional_transactions(tmp_path):
    from acb.web import services
    fx = _boc(tmp_path, {"2026-12-14": "1.37"})
    t_new = Txn(date(2026, 12, 15), Kind.BUY, "ACMX", qty=D(1), price=D(10), currency="USD", source="a")
    t_old = Txn(date(2026, 12, 14), Kind.BUY, "ACMX", qty=D(1), price=D(10), currency="USD", source="b")
    t_fixed = Txn(date(2026, 12, 15), Kind.BUY, "ACMX", qty=D(1), price=D(10), currency="USD", fx=D("1.4"), source="c")
    got = services.provisional_rates([t_new, t_old, t_fixed], fx, settlement=False)
    assert [t.source for t, _ in got] == ["a"]
    # settlement-date rate: Monday's trade settles Tuesday, not published yet
    got = services.provisional_rates([t_old], fx, settlement=True)
    assert [(t.source, d) for t, d in got] == [("b", date(2026, 12, 15))]


def test_transfers_and_splits_never_need_a_rate(tmp_path):
    # Schwab deposits vested shares into the brokerage account a day later: no money moves, nothing to flag
    from acb.web import services
    fx = _boc(tmp_path, {"2026-12-15": "1.37"})
    dep = Txn(date(2026, 12, 16), Kind.TRANSFER, "ACMX", qty=D(5), currency="USD", source="t")
    spl = Txn(date(2026, 12, 16), Kind.SPLIT, "ACMX", qty=D(10), currency="USD", source="s")
    assert services.provisional_rates([dep, spl], fx, settlement=False) == []


DESIG = Options(designate_47_3=True, today=date(2030, 1, 1))


def _stc(*extra):
    """10 sh bought, then a vest of 100 with 45 sold to cover two days later, plus any extra trades."""
    return [T("2026-01-05", Kind.BUY, 10, 300), T("2026-06-15", Kind.VEST, 100, 400, lot="G1"),
            T("2026-06-17", Kind.SELL, 45, 405, lot="G1"), *extra]


def test_47_3_blocked_when_identical_shares_sold_in_between():
    r = run(_stc(T("2026-06-16", Kind.SELL, 5, 402)), opt=DESIG)
    d = [d for d in r.dispositions if d.trade_date == date(2026, 6, 17)][0]
    assert not d.designated_47_3 and d.vest_date == date(2026, 6, 15)
    assert "between the vest on 2026-06-15 and this sale" in d.blocked_47_3
    assert d.acb != 45 * D(400)                   # average cost, not the vest value


def test_47_3_blocked_when_identical_shares_received_in_between():
    r = run(_stc(T("2026-06-16", Kind.DRIP, D("0.5"), 401)), opt=DESIG)
    assert r.dispositions[0].blocked_47_3 and not r.dispositions[0].designated_47_3


def test_47_3_other_grant_vesting_and_sold_the_same_days_still_designated():
    r = run(_stc(T("2026-06-15", Kind.VEST, 40, 400, lot="G2"), T("2026-06-17", Kind.SELL, 18, 405, lot="G2")),
            opt=DESIG)
    assert all(d.designated_47_3 and not d.warnings for d in r.dispositions)
    assert r.dispositions[0].acb == 45 * D(400)


def test_47_3_other_trade_on_the_vest_day_designated_with_a_caution():
    r = run(_stc(T("2026-06-15", Kind.BUY, 3, 399)), opt=DESIG)
    d = r.dispositions[0]
    assert d.designated_47_3 and not d.blocked_47_3
    assert any("check the trade times" in w for w in d.warnings)


def test_47_3_clean_case_unchanged():
    d = run(_stc(), opt=DESIG).dispositions[0]
    assert d.designated_47_3 and not d.warnings and d.acb == 45 * D(400)


def test_superficial_loss_window_counts_shares_across_a_split_in_the_sale_units():
    # 100 shares sold at a loss on Jul 10; a 10-for-1 split on Jul 15; 10 new shares bought on Jul 20 and still held.
    # In the sale's units those 10 shares are 1 old share: S=100, P=100+1, B=1 -> 1% of the loss is denied, not 10%.
    r = run([T("2024-07-01", Kind.BUY, 100, 10), T("2024-07-10", Kind.SELL, 100, 5),
             T("2024-07-15", Kind.SPLIT, 10), T("2024-07-20", Kind.BUY, 10, D("0.5"))])
    d = r.dispositions[0]
    assert d.raw_gain == D("-500") and d.denied_loss == D("5")
    # and the other way: bought before a split inside the window, sold after it (sale in post-split units)
    r = run([T("2024-06-20", Kind.BUY, 10, 100), T("2024-07-15", Kind.SPLIT, 10),
             T("2024-07-20", Kind.SELL, 50, 5), T("2030-01-01", Kind.SELL, 50, 5)])
    d = r.dispositions[0]
    # S=50, P=10 old shares = 100 new, B=50 still held on Aug 19 -> the whole loss is denied
    assert d.raw_gain == D("-250") and d.denied_loss == D("250")


def test_a_missing_rate_leaves_out_only_its_own_security():
    from acb.fx import FxError

    class NoOldRates(FixedFx):
        def rate(self, currency, d):
            if currency != "CAD" and d.year < 2017:
                raise FxError(f"No Bank of Canada daily rate before 2017 ({d})")
            return super().rate(currency, d)
    txns = [T("2015-03-02", Kind.BUY, 5, 10, sym="OLD", cur="USD"), T("2024-03-01", Kind.BUY, 10, 20, cur="USD")]
    with pytest.raises(FxError):
        compute(txns, NoOldRates("1.35"), OPT)
    errors = []
    res = compute(txns, NoOldRates("1.35"), OPT, errors=errors)
    assert list(res) == ["XYZ"] and res["XYZ"].acb == D("270")
    assert len(errors) == 1 and errors[0].txn is txns[0]
