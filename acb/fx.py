"""Bank of Canada daily exchange rates (Valet API), cached locally.

CRA accepts the Bank of Canada rate for the transaction day. On weekends/holidays
(no published rate) we use the most recent prior business day's rate.
"""
from __future__ import annotations

import json
import sys
import urllib.request
from datetime import date, timedelta
from decimal import Decimal
from pathlib import Path

VALET_URL = "https://www.bankofcanada.ca/valet/observations/FX{cur}CAD/json?start_date={start}&end_date={end}"
FIRST_DAILY_SERIES_DATE = date(2017, 1, 3)  # earlier years need the legacy noon-rate series
LOOKBACK_DAYS = 10


class FxError(RuntimeError):
    pass


class FxProvider:
    def rate(self, currency: str, d: date) -> Decimal:  # pragma: no cover - interface
        raise NotImplementedError


class FixedFx(FxProvider):
    """For tests and manual setups: {('USD', date): rate} or a single rate for everything."""

    def __init__(self, rates: dict | Decimal | str):
        self.rates = rates if isinstance(rates, dict) else None
        self.single = None if isinstance(rates, dict) else Decimal(rates)

    def rate(self, currency: str, d: date) -> Decimal:
        if currency == "CAD":
            return Decimal(1)
        if self.single is not None:
            return self.single
        return Decimal(self.rates[(currency, d)])

    def prefetch(self, currency: str, start: date, end: date) -> None:
        pass

    def rate_date(self, currency: str, d: date) -> date | None:
        return None if currency == "CAD" else d


class BankOfCanadaFx(FxProvider):
    def __init__(self, cache_path: Path | str, offline: bool = False):
        self.cache_path = Path(cache_path)
        self.offline = offline
        self._cache: dict[str, dict[str, str]] = {}
        self._checked: set[tuple[str, date]] = set()  # dates confirmed to have no rate (weekends/holidays)
        if self.cache_path.exists():
            self._cache = json.loads(self.cache_path.read_text())

    def prefetch(self, currency: str, start: date, end: date) -> None:
        if currency == "CAD" or self.offline:
            return
        self._fetch(currency, start - timedelta(days=LOOKBACK_DAYS), end)

    def rate(self, currency: str, d: date) -> Decimal:
        if currency == "CAD":
            return Decimal(1)
        if d < FIRST_DAILY_SERIES_DATE:
            raise FxError(f"No Bank of Canada daily rate before 2017 ({d}); enter the rate manually in the fx column.")
        # Only fall back to a prior business day once we know the exact date has no published rate.
        if d.isoformat() not in self._cache.get(currency, {}) and not self.offline \
                and (currency, d) not in self._checked:
            self._fetch(currency, d - timedelta(days=LOOKBACK_DAYS), d)
            self._checked.add((currency, d))
        found = self._lookup(currency, d)
        if found is None:
            raise FxError(f"No {currency}/CAD rate available on or before {d}.")
        return found

    def _lookup(self, currency: str, d: date) -> Decimal | None:
        found = self._lookup_dated(currency, d)
        return found[1] if found else None

    def _lookup_dated(self, currency: str, d: date) -> tuple[date, Decimal] | None:
        series = self._cache.get(currency, {})
        for back in range(LOOKBACK_DAYS + 1):
            day = d - timedelta(days=back)
            if day.isoformat() in series:
                return day, Decimal(series[day.isoformat()])
        return None

    def rate_date(self, currency: str, d: date) -> date | None:
        """The Bank of Canada observation date actually used for `d` (audit trail)."""
        if currency == "CAD":
            return None
        self.rate(currency, d)
        found = self._lookup_dated(currency, d)
        return found[0] if found else None

    def _fetch(self, currency: str, start: date, end: date) -> None:
        url = VALET_URL.format(cur=currency, start=start.isoformat(), end=end.isoformat())
        try:
            if "pyodide" in sys.modules:          # browser edition: no sockets, use a (synchronous) browser request
                from pyodide.http import open_url
                data = json.load(open_url(url))
            else:
                with urllib.request.urlopen(url, timeout=20) as resp:
                    data = json.load(resp)
        except Exception as exc:  # network errors, bad JSON
            raise FxError(f"Could not download {currency}/CAD rates from the Bank of Canada: {exc}") from exc
        series = self._cache.setdefault(currency, {})
        key = f"FX{currency}CAD"
        for obs in data.get("observations", []):
            if key in obs and obs[key].get("v"):
                series[obs["d"]] = obs[key]["v"]
        self.cache_path.parent.mkdir(parents=True, exist_ok=True)
        self.cache_path.write_text(json.dumps(self._cache, indent=1, sort_keys=True))
