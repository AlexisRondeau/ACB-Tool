"""Bank of Canada daily exchange rates (Valet API), cached locally.

CRA accepts the Bank of Canada rate for the transaction day. On weekends/holidays
(no published rate) we use the most recent prior business day's rate.

The Bank publishes each business day's rate around 16:30 Eastern. A transaction dated today (or a settlement
date still in the future) has no rate yet: it gets the latest published rate as a *provisional* estimate,
flagged by `is_provisional`, and the real rate replaces it automatically once published.
"""
from __future__ import annotations

import json
import os
import sys
import time
import urllib.request
from datetime import date, timedelta
from decimal import Decimal
from pathlib import Path

VALET_URL = "https://www.bankofcanada.ca/valet/observations/FX{cur}CAD/json?start_date={start}&end_date={end}"
FIRST_DAILY_SERIES_DATE = date(2017, 1, 3)  # earlier years need the legacy noon-rate series
LOOKBACK_DAYS = 10
RECHECK_SECONDS = 15 * 60  # how often to look again for a rate that isn't published yet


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

    def is_provisional(self, currency: str, d: date) -> bool:
        return False


class BankOfCanadaFx(FxProvider):
    def __init__(self, cache_path: Path | str, offline: bool = False):
        self.cache_path = Path(cache_path)
        self.offline = offline
        self._cache: dict[str, dict[str, str]] = {}
        self._checked: dict[tuple[str, date], float] = {}  # dates looked up with no rate found -> when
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
        # A past weekend/holiday is checked once; a date not yet published is checked again every few minutes.
        if d.isoformat() not in self._cache.get(currency, {}) and not self.offline:
            last = self._checked.get((currency, d))
            if last is None or (self.is_provisional(currency, d) and time.monotonic() - last > RECHECK_SECONDS):
                self._fetch(currency, d - timedelta(days=LOOKBACK_DAYS), d)
                self._checked[(currency, d)] = time.monotonic()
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

    def is_provisional(self, currency: str, d: date) -> bool:
        """True when the Bank of Canada has published no rate for `d` or any later day yet (today before ~16:30
        Eastern, or a future settlement date): the rate used is an estimate that will change. A weekend or
        holiday followed by a published business day is final (prior-day rate, as CRA accepts)."""
        if currency == "CAD":
            return False
        series = self._cache.get(currency, {})
        return not any(k >= d.isoformat() for k in series)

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
        tmp = self.cache_path.with_name(self.cache_path.name + ".tmp")   # swap in whole: never a half-written cache
        tmp.write_text(json.dumps(self._cache, indent=1, sort_keys=True))
        os.replace(tmp, self.cache_path)
