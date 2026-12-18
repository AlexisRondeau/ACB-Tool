"""Bank of Canada daily exchange rates (Valet API), cached locally.

CRA accepts the Bank of Canada rate for the transaction day. On weekends/holidays
(no published rate) we use the most recent prior business day's rate.

Before 2017 the Bank published a noon rate instead of today's single daily rate. Those legacy noon rates
(May 2007 to December 2016, main currencies) are built into the app (acb/reference/boc_noon_rates.csv), so older
transactions need no download and no typed rate.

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
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal
from pathlib import Path

VALET_URL = "https://www.bankofcanada.ca/valet/observations/FX{cur}CAD/json?start_date={start}&end_date={end}"
FIRST_DAILY_SERIES_DATE = date(2017, 1, 3)  # earlier days use the legacy noon rates built into the app
LEGACY_FILE = Path(__file__).parent / "reference" / "boc_noon_rates.csv"
LEGACY_START = date(2007, 5, 1)             # first day of the legacy noon rates the Bank still publishes
_legacy: dict[str, dict[str, str]] | None = None


def legacy_rates() -> dict[str, dict[str, str]]:
    """{currency: {date: rate}} of the Bank of Canada legacy noon rates, read on first use."""
    global _legacy
    if _legacy is None:
        rows = [r for r in LEGACY_FILE.read_text().splitlines() if r and not r.startswith("#")]
        head = rows[0].split(",")[1:]
        _legacy = {c: {} for c in head}
        for r in rows[1:]:
            d, *vals = r.split(",")
            for c, v in zip(head, vals):
                if v:
                    _legacy[c][d] = v
    return _legacy


def has_bank_rate(currency: str, d: date) -> bool:
    """True when the app can find the Bank of Canada rate for this day by itself (no rate to type)."""
    currency = (currency or "CAD").upper()
    return currency == "CAD" or d >= FIRST_DAILY_SERIES_DATE or (d >= LEGACY_START and currency in legacy_rates())


def _legacy_dated(currency: str, d: date) -> tuple[date, Decimal] | None:
    series = legacy_rates().get(currency, {})
    for back in range(LOOKBACK_DAYS + 1):
        day = d - timedelta(days=back)
        if day.isoformat() in series:
            return day, Decimal(series[day.isoformat()])
    return None


def no_legacy_rate(currency: str, d: date) -> str:
    """Why there's no Bank of Canada rate for this day before 2017, and what to do."""
    if currency not in legacy_rates():
        return (f"The Bank of Canada rates built into the app before 2017 are for {', '.join(legacy_rates())} only: "
                f"enter the {currency}/CAD rate of {d} in the transaction's FX field.")
    return (f"The Bank of Canada rates built into the app start on {LEGACY_START:%B} {LEGACY_START.day}, {LEGACY_START.year}: enter the "
            f"{currency}/CAD rate of {d} in the transaction's FX field (from your broker's confirmation).")
LOOKBACK_DAYS = 10
RECHECK_SECONDS = 15 * 60  # how often to look again for a rate that isn't published yet
SPAN_KEY = "_downloaded"   # in the cache: {currency: [first, last]}, every day in between already downloaded
OVERLAP_DAYS = 4           # a refresh looks a few days back, in case a rate came out after the last check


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
        self._checked: dict[tuple[str, date], float] = {}  # dates looked up outside the downloaded days -> when
        self._failed: dict[tuple[str, date], str] = {}     # ... and why that download failed
        self._refreshed: dict[str, float] = {}             # currency -> when newly published rates were looked for
        self._history_failed: dict[str, float] = {}        # currency -> when downloading its older rates failed
        self.last_check: dict[str, datetime] = {}          # currency -> last successful download (this session, UTC)
        if self.cache_path.exists():
            self._cache = json.loads(self.cache_path.read_text())

    def prefetch(self, currency: str, start: date, end: date) -> None:
        """Make sure the rates from `start` to `end` are saved. Only what's missing is downloaded: older history
        once, newly published days at most every RECHECK_SECONDS. Raises FxError if a download fails (saved rates
        stay usable: `rate` says if one is really missing)."""
        if currency == "CAD" or self.offline or end < FIRST_DAILY_SERIES_DATE:
            return                                     # earlier days use the built-in legacy rates
        lo = max(start, FIRST_DAILY_SERIES_DATE) - timedelta(days=LOOKBACK_DAYS)
        span = self._span(currency)
        if span is None or lo < span[0]:                # nothing saved yet, or older history needed
            failed = self._history_failed.get(currency)
            if failed is None or time.monotonic() - failed > RECHECK_SECONDS:
                try:
                    self._fetch(currency, lo, end if span is None else span[0])
                except FxError:
                    self._history_failed[currency] = time.monotonic()   # offline: don't wait on every page
                    raise
                self._history_failed.pop(currency, None)
                if end >= date.today():
                    self._refreshed[currency] = time.monotonic()    # that was also a look for new days
            span = self._span(currency)
        if span and span[1] < min(end, date.today()):
            self.refresh(currency)

    def refresh(self, currency: str, force: bool = False) -> int:
        """Look for rates published since the last download (at most every RECHECK_SECONDS unless forced).
        Returns how many new rates were saved."""
        if currency == "CAD" or self.offline:
            return 0
        now = time.monotonic()
        if not force and now - self._refreshed.get(currency, -RECHECK_SECONDS - 1) <= RECHECK_SECONDS:
            return 0
        self._refreshed[currency] = now          # also after a failure: offline, don't wait on every page
        span = self._span(currency)
        series = self._cache.get(currency, {})
        newest = span[1] if span else (date.fromisoformat(max(series)) if series else date.today())
        return self._fetch(currency, newest - timedelta(days=OVERLAP_DAYS), date.today())

    def currencies(self) -> list[str]:
        """Currencies with saved rates."""
        return sorted(c for c, series in self._cache.items() if not c.startswith("_") and series)

    def status(self) -> list[dict]:
        """Per currency: the newest saved rate and its date, and when rates were last downloaded this session."""
        out = []
        for cur in self.currencies():
            series = self._cache[cur]
            newest = max(series)
            out.append({"currency": cur, "date": date.fromisoformat(newest), "rate": Decimal(series[newest]),
                        "checked": self.last_check.get(cur)})
        return out

    def _span(self, currency: str) -> tuple[date, date] | None:
        s = self._cache.get(SPAN_KEY, {}).get(currency)
        return (date.fromisoformat(s[0]), date.fromisoformat(s[1])) if s else None

    def _downloaded(self, currency: str, d: date) -> bool:
        """True when `d` was part of a download: no rate saved for it means none was published (weekend/holiday)."""
        span = self._span(currency)
        return span is not None and span[0] <= d <= span[1]

    def rate(self, currency: str, d: date) -> Decimal:
        if currency == "CAD":
            return Decimal(1)
        if d < FIRST_DAILY_SERIES_DATE:              # legacy noon rate, built in
            found = _legacy_dated(currency, d)
            if found is None:
                raise FxError(no_legacy_rate(currency, d))
            return found[1]
        # Only fall back to a prior business day once we know the exact date has no published rate: inside the
        # downloaded days that's known; after them, newly published days are looked for (every few minutes at
        # most); before them, the date is looked up once (again later if that failed). Offline, a saved earlier
        # rate is still used.
        key = (currency, d)
        span = self._span(currency)
        if d.isoformat() in self._cache.get(currency, {}) or self.offline or self._downloaded(currency, d):
            pass
        elif span and d > span[1]:
            try:
                self.refresh(currency)
                self._failed.pop(key, None)
            except FxError as e:
                self._failed[key] = str(e)
        else:
            last = self._checked.get(key)
            again = self.is_provisional(currency, d) or key in self._failed
            if last is None or (again and time.monotonic() - last > RECHECK_SECONDS):
                self._checked[key] = time.monotonic()
                try:
                    self._fetch(currency, d - timedelta(days=LOOKBACK_DAYS), d)
                    self._failed.pop(key, None)
                except FxError as e:
                    self._failed[key] = str(e)
        found = self._lookup(currency, d)
        if found is None:
            raise FxError(self._failed.get(key) or f"No {currency}/CAD rate available on or before {d}.")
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
        if d < FIRST_DAILY_SERIES_DATE:
            found = _legacy_dated(currency, d)
            return found[0] if found else None
        found = self._lookup_dated(currency, d)
        return found[0] if found else None

    def is_provisional(self, currency: str, d: date) -> bool:
        """True when the Bank of Canada has published no rate for `d` or any later day yet (today before ~16:30
        Eastern, or a future settlement date): the rate used is an estimate that will change. A weekend or
        holiday followed by a published business day is final (prior-day rate, as CRA accepts)."""
        if currency == "CAD" or d < FIRST_DAILY_SERIES_DATE:   # the legacy rates are final
            return False
        series = self._cache.get(currency, {})
        return not any(k >= d.isoformat() for k in series)

    def _fetch(self, currency: str, start: date, end: date) -> int:
        """Download start..end, save new rates and the days now known. Returns how many rates were new or changed."""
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
        self.last_check[currency] = datetime.now(timezone.utc)
        series = self._cache.setdefault(currency, {})
        key = f"FX{currency}CAD"
        added = 0
        for obs in data.get("observations", []):
            if key in obs and obs[key].get("v") and series.get(obs["d"]) != obs[key]["v"]:
                series[obs["d"]] = obs[key]["v"]
                added += 1
        if self._mark_downloaded(currency, start, end) or added:
            self.cache_path.parent.mkdir(parents=True, exist_ok=True)
            tmp = self.cache_path.with_name(self.cache_path.name + ".tmp")   # swap in whole: never half-written
            tmp.write_text(json.dumps(self._cache, indent=1, sort_keys=True))
            os.replace(tmp, self.cache_path)
        return added

    def _mark_downloaded(self, currency: str, start: date, end: date) -> bool:
        """Add start..end to the downloaded days, up to yesterday (today too once its rate is out): a day with no
        rate in there had none published. Returns True if the saved span changed."""
        today = date.today()
        known_to = today if end >= today and today.isoformat() in self._cache.get(currency, {}) \
            else min(end, today - timedelta(days=1))
        if known_to < start:
            return False
        spans = self._cache.setdefault(SPAN_KEY, {})
        span = self._span(currency)
        lo, hi = start, known_to
        if span:
            first, last = span
            if start <= last + timedelta(days=1) and known_to >= first - timedelta(days=1):
                lo, hi = min(first, start), max(last, known_to)        # touching: one longer span
            elif known_to - start <= last - first:
                return False                                           # a separate shorter piece: keep the span
        new = [lo.isoformat(), hi.isoformat()]
        if spans.get(currency) == new:
            return False
        spans[currency] = new
        return True
