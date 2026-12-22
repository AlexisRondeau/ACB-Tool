"""What if I sell: vest dates, and when a loss counts in full. Made-up holdings."""
from datetime import date, timedelta

import pytest

from acb.fx import FixedFx
from acb.web import services
from acb.web.store import Store

FX = FixedFx("1.35")
D = date.fromisoformat


def store(tmp_path, *rows):
    st = Store(tmp_path / "d")
    for i, (day, kind, qty) in enumerate(rows):
        st.add({"date": day, "kind": kind, "symbol": "AVGO", "qty": str(qty), "price": "300", "currency": "USD",
                "source": f"m:{i}"})
    return st


def sell(st, today, qty="100", price="200"):
    r = services.whatif(st, FX, "AVGO", services.Decimal(qty), services.Decimal(price), "USD", None, today=D(today))
    return r, " ".join(n["text"] for n in r["notes"])


PLAN = [("2026-06-15", "VEST", 500), ("2026-09-15", "VEST", 100), ("2026-12-15", "VEST", 30)]


def test_a_loss_just_after_a_vest_says_when_it_counts_in_full(tmp_path):
    r, text = sell(store(tmp_path, *PLAN), "2026-12-22")
    assert r["denied"] == "4,050.00" and r["gain"] == "-9,450.00"                # 30 of the 100 shares
    assert "acquired AVGO shares on Dec 15, 2026" in text and "added to the ACB" in text
    assert "sell between Jan 15, 2027 and Feb 12, 2027 (next vest or ESPP expected around Mar 15, 2027)" in text
    assert "RRSP or TFSA" in text and "spouse" in text


@pytest.mark.parametrize("day, denied", [("2027-01-14", True), ("2027-01-15", False), ("2027-02-12", False)])
def test_the_dates_given_are_right_to_the_day(tmp_path, day, denied):
    st = store(tmp_path, *PLAN, ("2027-03-15", "VEST", 30))
    assert (sell(st, day)[0]["denied"] != "0.00") == denied


def test_the_day_after_the_last_good_day_the_next_vest_denies_part(tmp_path):
    st = store(tmp_path, *PLAN, ("2027-03-15", "VEST", 30))
    assert sell(st, "2027-02-13")[0]["denied"] != "0.00"
    st = store(tmp_path / "before", *PLAN)
    _, text = sell(st, "2027-02-12")
    assert "The full loss counts if you sell by Feb 12, 2027" in text
    _, text = sell(st, "2027-02-13")
    assert "expected around Mar 15, 2027, within 30 days after" in text and "between Apr 15, 2027 and May 15, 2027" in text


def test_a_gain_says_nothing_about_vests(tmp_path):
    r, _ = sell(store(tmp_path, *PLAN), "2026-12-22", price="400")
    assert r["notes"] == [] and not r["loss"]


def test_a_vest_not_imported_yet_is_pointed_out(tmp_path):
    _, text = sell(store(tmp_path, *PLAN[:2]), "2026-12-22")
    assert "around Dec 15, 2026 isn't in the app yet" in text and "between Jan 15, 2027 and Feb 12, 2027" in text


def test_selling_everything(tmp_path):
    r, text = sell(store(tmp_path, *PLAN), "2026-12-22", qty="630")
    assert r["denied"] == "0.00" and "keep no AVGO shares" in text and "until Jan 21, 2027" in text


def test_plan_dates(tmp_path):
    dates = lambda st, today, sym="AVGO": services.plan_dates(st.txns(), sym, D(today))
    st = store(tmp_path / "a", *PLAN)
    assert dates(st, "2026-12-22") == [D("2026-12-15"), D("2027-03-15"), D("2027-06-15"), D("2027-09-15"), D("2027-12-15")]
    assert dates(st, "2028-02-01") == []                                         # nothing for over a year: left the plan
    espp = store(tmp_path / "b", ("2024-03-15", "ESPP", 5))
    assert dates(espp, "2024-04-20") == [D("2024-09-13"), D("2025-03-14")]        # ESPP only; weekends: the Friday before
    bought = store(tmp_path / "c", ("2026-12-01", "BUY", 5))
    assert dates(bought, "2026-12-22") == []
    other = store(tmp_path / "e")
    for d in ("2026-01-10", "2026-04-10", "2026-07-10"):
        other.add({"date": d, "kind": "VEST", "symbol": "ACME", "qty": "5", "price": "10", "currency": "USD"})
    assert dates(other, "2026-08-01", "ACME")[0] in (D("2026-10-08"), D("2026-10-09"))
