"""Bank of Canada rates: downloaded once and reused, new days fetched at most every few minutes, offline use."""
import io
import json
import re
from datetime import date, timedelta
from decimal import Decimal as D

import pytest
from fastapi.testclient import TestClient

from acb import fx as fxmod
from acb.fx import BankOfCanadaFx, FxError
from acb.models import Kind, Txn

TODAY = date.today()


class FakeBank:
    """Answers Valet requests with 1.35 on every weekday up to yesterday (today's rate isn't out yet)."""

    def __init__(self):
        self.calls, self.online = [], True

    def __call__(self, url, timeout=None):
        if not self.online:
            raise OSError("no network")
        start, end = (date.fromisoformat(x) for x in re.findall(r"_date=(\d{4}-\d{2}-\d{2})", url))
        self.calls.append((start, end))
        obs, d = [], start
        while d <= min(end, TODAY - timedelta(days=1)):
            if d.weekday() < 5:
                obs.append({"d": d.isoformat(), "FXUSDCAD": {"v": "1.3500"}})
            d += timedelta(days=1)
        return io.BytesIO(json.dumps({"observations": obs}).encode())


@pytest.fixture
def bank(monkeypatch):
    b = FakeBank()
    monkeypatch.setattr(fxmod.urllib.request, "urlopen", b)
    return b


def test_prefetch_downloads_once_then_reuses_the_saved_rates(tmp_path, bank):
    fx = BankOfCanadaFx(tmp_path / "fx.json")
    fx.prefetch("USD", date(2024, 1, 10), date(2024, 3, 1))
    assert len(bank.calls) == 1
    fx.prefetch("USD", date(2024, 1, 10), date(2024, 3, 1))
    assert len(bank.calls) == 1                        # nothing new to download
    assert fx.rate("USD", date(2024, 2, 17)) == D("1.35")   # a Saturday inside the downloaded days: no lookup
    assert len(bank.calls) == 1
    # A later session (new process) reads the saved days and downloads nothing either
    again = BankOfCanadaFx(tmp_path / "fx.json")
    again.prefetch("USD", date(2024, 1, 10), date(2024, 3, 1))
    assert len(bank.calls) == 1


def test_older_history_downloads_only_the_missing_part(tmp_path, bank):
    fx = BankOfCanadaFx(tmp_path / "fx.json")
    fx.prefetch("USD", date(2024, 1, 10), date(2024, 3, 1))
    fx.prefetch("USD", date(2023, 6, 1), date(2024, 3, 1))
    assert bank.calls[-1] == (date(2023, 5, 22), date(2023, 12, 31))


def test_new_days_are_looked_for_at_most_every_few_minutes(tmp_path, bank):
    fx = BankOfCanadaFx(tmp_path / "fx.json")
    fx.prefetch("USD", TODAY - timedelta(days=60), TODAY + timedelta(days=5))
    n = len(bank.calls)
    fx.prefetch("USD", TODAY - timedelta(days=60), TODAY + timedelta(days=5))
    assert len(bank.calls) == n                        # today's rate isn't out, but it was just looked for
    fx._refreshed["USD"] -= fxmod.RECHECK_SECONDS + 1  # 15 minutes later
    fx.prefetch("USD", TODAY - timedelta(days=60), TODAY + timedelta(days=5))
    assert len(bank.calls) == n + 1
    assert bank.calls[-1][0] >= TODAY - timedelta(days=fxmod.OVERLAP_DAYS + 1)   # a few days, not the whole history
    assert fx.refresh("USD", force=True) == 0          # the Settings button always looks
    assert len(bank.calls) == n + 2


def test_offline_the_saved_rates_still_work(tmp_path, bank):
    fx = BankOfCanadaFx(tmp_path / "fx.json")
    fx.prefetch("USD", TODAY - timedelta(days=60), TODAY)
    bank.online = False
    fx._refreshed["USD"] -= fxmod.RECHECK_SECONDS + 1
    with pytest.raises(FxError):
        fx.prefetch("USD", TODAY - timedelta(days=60), TODAY)      # the caller ignores this
    later = BankOfCanadaFx(tmp_path / "fx.json")                   # a new session, still offline
    assert later.rate("USD", TODAY) == D("1.35")                   # estimate from the latest saved rate
    assert later.is_provisional("USD", TODAY)
    with pytest.raises(FxError, match="Could not download"):
        later.rate("USD", date(2019, 5, 6))                        # never downloaded: says why


def test_snapshot_reports_no_rate_error_offline_when_rates_are_saved(tmp_path, bank):
    from acb.web import services
    from acb.web.store import Store
    store = Store(tmp_path / "data")
    store.add({"date": (TODAY - timedelta(days=30)).isoformat(), "kind": "BUY", "symbol": "ACMX", "qty": "10",
               "price": "100", "currency": "USD"})
    fx = BankOfCanadaFx(store.root / "fx_cache.json")
    assert services.snapshot(store, fx).errors == []
    bank.online = False
    fx._refreshed.clear()                              # 15 minutes later: due to look for new days
    snap = services.snapshot(store, fx)
    assert snap.errors == [] and snap.results["ACMX"].shares == 10


def test_settings_shows_rates_and_refreshes_them(tmp_path, bank):
    from acb.web.app import create_app
    data = tmp_path / "data"
    c = TestClient(create_app(data), headers={"x-acb": "1"})
    assert "No rates saved yet" in c.post("/api/fx/refresh").json()["message"]
    c.post("/api/txns", json={"row": {"date": (TODAY - timedelta(days=20)).isoformat(), "kind": "BUY",
                                      "symbol": "ACMX", "qty": "5", "price": "10", "currency": "USD"}})
    c.get("/")
    page = c.get("/settings").text
    assert "Exchange rates" in page and "1.3500" in page and "Refresh rates" in page
    assert "up to date" in c.post("/api/fx/refresh").json()["message"]
    bank.online = False
    r = c.post("/api/fx/refresh")
    assert r.status_code == 400 and "saved rates are still used" in r.json()["error"]


def test_rates_before_2017_are_the_built_in_bank_of_canada_noon_rates(tmp_path):
    from datetime import date
    from decimal import Decimal as D
    import pytest
    from acb import journal
    from acb.fx import BankOfCanadaFx, FxError, has_bank_rate, legacy_rates
    fx = BankOfCanadaFx(tmp_path / "fx.json", offline=True)     # nothing downloaded: the rates are in the app
    assert fx.rate("USD", date(2007, 5, 1)) == D("1.1089") and fx.rate("USD", date(2016, 12, 30)) == D("1.3427")
    assert fx.rate("USD", date(2015, 3, 1)) == fx.rate("USD", date(2015, 2, 27))    # Sunday: Friday's rate
    assert fx.rate_date("USD", date(2015, 3, 1)) == date(2015, 2, 27)
    assert fx.rate("USD", date(2017, 1, 2)) == D("1.3427")      # holiday before the daily series starts
    assert not fx.is_provisional("USD", date(2015, 3, 2)) and fx.rate("EUR", date(2010, 6, 1)) > 1
    assert {"USD", "EUR", "GBP", "JPY", "CHF", "AUD", "HKD"} <= set(legacy_rates())
    assert len(legacy_rates()["USD"]) > 2400                     # every business day, May 2007 to Dec 2016
    with pytest.raises(FxError, match="start on May 1, 2007"):
        fx.rate("USD", date(2006, 5, 1))
    with pytest.raises(FxError, match="INR/CAD rate"):
        fx.rate("INR", date(2010, 6, 1))
    assert has_bank_rate("USD", date(2010, 1, 1)) and not has_bank_rate("USD", date(2006, 1, 1))
    typed = journal.row_to_txn({"date": "2010-06-01", "kind": "BUY", "symbol": "X", "qty": "1", "price": "1",
                                "currency": "USD", "source": "t"})
    assert journal.problems(typed) == []
