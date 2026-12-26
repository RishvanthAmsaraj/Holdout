"""Shared connector plumbing: token-bucket rate limiting and caching fetched bars into the PIT store."""

from __future__ import annotations

import logging
import threading
import time
from collections.abc import Callable, Sequence
from datetime import datetime

import numpy as np
import pandas as pd

from quantradar.core.clock import ensure_utc, utcnow
from quantradar.data_hub.pit_store import PITStore
from quantradar.data_hub.provider import Adjustment, Timeframe

log = logging.getLogger(__name__)


class DataUnavailableError(RuntimeError):
    """A vendor could not supply what a correct ingest needs (for example the full split history)."""


class IngestError(RuntimeError):
    """Some symbols failed. The others were stored; ``rows`` counts them and ``failed`` says why each failed."""

    def __init__(self, rows: int, failed: dict[str, str]) -> None:
        self.rows, self.failed = rows, dict(failed)
        detail = "; ".join(f"{sym}: {why}" for sym, why in sorted(self.failed.items()))
        super().__init__(f"{len(self.failed)} symbol(s) failed ({rows} rows stored for the rest): {detail}")


class RateLimiter:
    """Token bucket: ``rate`` tokens per ``per`` seconds, bursts up to ``burst``."""

    def __init__(
        self,
        rate: float,
        per: float = 1.0,
        burst: int | None = None,
        clock: Callable[[], float] = time.monotonic,
        sleep: Callable[[float], None] = time.sleep,
    ) -> None:
        if rate <= 0 or per <= 0:
            raise ValueError("rate and per must be positive")
        self.capacity = float(burst if burst is not None else max(1, int(rate)))
        self.fill_rate = rate / per
        self.tokens = self.capacity
        self._clock, self._sleep = clock, sleep
        self._last = clock()
        self._lock = threading.Lock()

    def acquire(self, tokens: float = 1.0) -> float:
        """Block until ``tokens`` are available; returns the seconds waited."""
        if tokens > self.capacity:
            raise ValueError(f"cannot acquire {tokens} tokens from a bucket of {self.capacity:g}")
        waited = 0.0
        with self._lock:
            while True:
                now = self._clock()
                self.tokens = min(self.capacity, self.tokens + (now - self._last) * self.fill_rate)
                self._last = now
                if self.tokens >= tokens:
                    self.tokens -= tokens
                    return waited
                delay = (tokens - self.tokens) / self.fill_rate
                self._sleep(delay)
                waited += delay


class CachingConnector:
    """Fetch-then-store base: subclasses implement ``fetch_bars``; reads always go through the PIT store."""

    id = "connector"
    terms_note = ""

    def __init__(
        self, store: PITStore, rate_limiter: RateLimiter | None = None, clock: Callable[[], datetime] = utcnow
    ) -> None:
        self.store = store
        self.rate_limiter = rate_limiter or RateLimiter(2, per=1.0)
        self.clock = clock

    def fetch_bars(self, symbol: str, start: datetime, end: datetime, timeframe: str) -> pd.DataFrame:
        raise NotImplementedError

    @property
    def source(self) -> str:
        """What its bars are stored under."""
        return self.id

    def store_symbol(self, symbol: str) -> str:
        """The name a vendor symbol is stored under (venue-qualified where one symbol trades on many venues)."""
        return symbol

    def ingest(self, symbols: Sequence[str], start: datetime, end: datetime, timeframe: Timeframe | str) -> int:
        """Fetch and store; returns the rows written. Re-ingesting is idempotent; vendor revisions become new,
        later-known revisions.

        Each symbol is isolated: one that fails (vendor error, invalid data) does not stop the others. If any
        failed, ``IngestError`` is raised AFTER the rest were stored, naming every failure.
        """
        total, failed = 0, {}
        for symbol in symbols:
            try:
                self.rate_limiter.acquire()
                requested_at = ensure_utc(self.clock())
                df = self.fetch_bars(symbol, ensure_utc(start), ensure_utc(end), str(timeframe))
                fetched_at = ensure_utc(self.clock())  # revisions are known from the response, not the request
                if not df.empty:
                    df = df.assign(symbol=df["symbol"].astype(str).map(self.store_symbol))
                    total += self.store.ingest_bars(df, fetched_at=fetched_at, requested_at=requested_at)
            except Exception as exc:  # isolated per symbol and re-raised below, never swallowed
                failed[symbol] = f"{type(exc).__name__}: {exc}"
                log.warning("ingest of %s from %s failed: %s", symbol, self.id, failed[symbol])
        if failed:
            raise IngestError(total, failed)
        return total

    def get_bars(
        self,
        symbols: Sequence[str],
        start: datetime,
        end: datetime,
        timeframe: Timeframe | str,
        *,
        as_of_timestamp: datetime,
        adjustment: Adjustment | str = Adjustment.RAW,
        refresh: bool = False,
    ) -> pd.DataFrame:
        if refresh:
            self.ingest(symbols, start, end, timeframe)
        names = {self.store_symbol(s): s for s in symbols}
        df = self.store.get_bars(
            list(names),
            start,
            end,
            timeframe,
            as_of_timestamp=as_of_timestamp,
            adjustment=adjustment,
            source=self.source,  # never another vendor's: they do not make their prices alike (R3r8-03)
        )
        if not df.empty:
            df["symbol"] = df["symbol"].map(names)
        return df


def local_day_bounds(index: pd.Index, tz: str | None = None) -> tuple[pd.DatetimeIndex, pd.DatetimeIndex]:
    """(bar_start, bar_end) in UTC for daily bars: the start and end of each bar's LOCAL calendar day.

    A zone-aware index (yfinance labels bars with local midnight in the exchange's zone) supplies its own
    zone; a naive date index needs ``tz``. The calendar date is taken in the local zone *before* any UTC
    conversion, so a Tokyo or Berlin bar never slips to the previous UTC day. Treating a daily bar as
    known only once its local day is over is conservative (it is never earlier than the real close).
    """
    idx = pd.DatetimeIndex(pd.to_datetime(index))
    zone = str(idx.tz) if idx.tz is not None else tz
    if zone is None:
        raise ValueError("a naive date index needs the listing's timezone (tz=...)")
    local_days = (idx.tz_localize(None) if idx.tz is not None else idx).normalize()
    start = local_days.tz_localize(zone, nonexistent="shift_forward", ambiguous=False)
    end = (local_days + pd.Timedelta(days=1)).tz_localize(zone, nonexistent="shift_forward", ambiguous=False)
    return start.tz_convert("UTC"), end.tz_convert("UTC")


def daily_bar_frame(raw: pd.DataFrame, symbol: str, source: str, *, tz: str | None = None) -> pd.DataFrame:
    """Normalise a date-indexed OHLCV frame (columns Open/High/Low/Close/Volume, any case) to PIT records.

    ``knowledge_ts`` starts as ``bar_end``; ``PITStore.ingest_bars`` keeps that only for first-seen bars and
    stamps a changed (revised) bar with the time it was actually fetched.
    """
    cols = {c.lower().replace(" ", "_"): c for c in raw.columns}
    bar_start, bar_end = local_day_bounds(raw.index, tz)
    out = pd.DataFrame(
        {
            "symbol": symbol,
            "timeframe": "1d",
            "bar_start": bar_start,
            "bar_end": bar_end,
            "open": raw[cols["open"]].to_numpy(dtype=float),
            "high": raw[cols["high"]].to_numpy(dtype=float),
            "low": raw[cols["low"]].to_numpy(dtype=float),
            "close": raw[cols["close"]].to_numpy(dtype=float),
            # an unreported volume (indices, some vendor rows) is stored as 0, never as NaN
            "volume": np.nan_to_num(raw[cols["volume"]].to_numpy(dtype=float), nan=0.0) if "volume" in cols else 0.0,
            "knowledge_ts": bar_end,
            "source": source,
            "revision": 0,
        }
    )
    return out.dropna(subset=["open", "high", "low", "close"]).reset_index(drop=True)
