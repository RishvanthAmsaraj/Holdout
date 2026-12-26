"""Yahoo Finance via yfinance (``[data]`` extra): daily prices plus splits/dividends.

Terms: Yahoo's data is for personal, non-commercial use. yfinance is unofficial and can break.

Yahoo's "unadjusted" OHLC (``auto_adjust=False``) is in fact already *split*-adjusted (only dividends are
left out), and its dividend amounts are split-adjusted too. Storing that as raw would apply future splits
to the past. So prices, volumes and dividends are un-adjusted with the full split history before they are
stored; the PIT store then re-applies only the splits known as of each query.

The full split history is therefore required, never optional: each ingest makes ONE request for the whole
daily history (``period="max"``) with yfinance's errors surfaced, and slices the requested window from it.
There is no fallback: if the history cannot be fetched (rate limit, empty answer, no timezone), the symbol
fails loudly and nothing is stored for it. Every split and dividend up to the fetch time is stored, with the
history declared authoritative, so a vendor's correction or removal tombstones the old action.
"""

from __future__ import annotations

import warnings
from datetime import datetime
from functools import cache
from typing import Any

import numpy as np
import pandas as pd

from quantradar.core.clock import ensure_utc
from quantradar.data_hub.connectors.base import (
    CachingConnector,
    DataUnavailableError,
    daily_bar_frame,
    local_day_bounds,
)


def split_multipliers(dates: pd.DatetimeIndex, splits: pd.Series) -> np.ndarray:
    """For each bar date, the product of every split ratio whose ex-date is after that date."""
    out = np.ones(len(dates))
    for ex, ratio in splits.items():
        if ratio and float(ratio) > 0:
            out[np.asarray(dates < pd.Timestamp(ex))] *= float(ratio)
    return out


def session_starts(index: pd.DatetimeIndex) -> pd.DatetimeIndex:
    """Local midnight of each bar's date, as UTC: the instant an ex-date session begins."""
    if index.tz is None:
        raise DataUnavailableError("Yahoo history must carry the exchange timezone")
    return index.tz_localize(None).normalize().tz_localize(index.tz).tz_convert("UTC")


class YahooConnector(CachingConnector):
    id = "yahoo"
    terms_note = "Yahoo Finance data: personal/research use only; unofficial API."

    def _ticker(self, symbol: str) -> Any:
        import yfinance

        _surface_yfinance_errors(yfinance)
        return yfinance.Ticker(symbol)

    def _full_history(self, ticker: Any, symbol: str) -> pd.DataFrame:
        """The whole daily history with actions, or an error. ``raise_errors`` stops yfinance from hiding a
        failure behind an empty frame (its default)."""
        hist = ticker.history(period="max", interval="1d", auto_adjust=False, actions=True, raise_errors=True)
        if hist is None or hist.empty:
            raise DataUnavailableError(f"{symbol}: Yahoo returned no history")
        missing = {"Open", "High", "Low", "Close", "Volume"} - set(hist.columns)
        if missing:
            raise DataUnavailableError(f"{symbol}: Yahoo history lacks {sorted(missing)}")
        idx = pd.DatetimeIndex(pd.to_datetime(hist.index))
        if idx.tz is None:
            raise DataUnavailableError(f"{symbol}: Yahoo history must carry the exchange timezone")
        out = hist.copy()
        out.index = idx
        return out.sort_index()

    def fetch_bars(self, symbol: str, start: datetime, end: datetime, timeframe: str) -> pd.DataFrame:
        if timeframe != "1d":
            raise ValueError("YahooConnector stores daily bars only")
        hist = self._full_history(self._ticker(symbol), symbol)
        fetched_at = pd.Timestamp(ensure_utc(self.clock()))
        starts = session_starts(pd.DatetimeIndex(hist.index))
        # Only splits that have happened adjust Yahoo's prices; an upcoming one listed early does not.
        split_col = hist.get("Stock Splits", pd.Series(0.0, index=hist.index)).fillna(0.0).astype(float)
        past = split_col[(split_col > 0) & (np.asarray(starts) <= fetched_at)]
        mult = split_multipliers(pd.DatetimeIndex(hist.index), past)
        raw = hist.copy()
        for col in ("Open", "High", "Low", "Close"):
            raw[col] = hist[col].to_numpy(dtype=float) * mult
        raw["Volume"] = hist["Volume"].to_numpy(dtype=float) / mult
        if "Dividends" in raw:
            raw["Dividends"] = hist["Dividends"].fillna(0.0).to_numpy(dtype=float) * mult
        # The window uses the predicate get_bars applies (R3-04): a bar belongs when its LOCAL day starts at or
        # after `start` and is over by `end`, so a Tokyo or Berlin bar is not dropped for hours after its close.
        bar_start, bar_end = local_day_bounds(pd.DatetimeIndex(raw.index))
        lo, hi = pd.Timestamp(ensure_utc(start)), pd.Timestamp(ensure_utc(end))
        # A candle still forming when the request was sent is dropped (ingest_bars would drop it too) BEFORE
        # validation, as is a duplicated vendor day (the last copy wins): neither may fail the symbol (R4-03).
        closed = np.asarray(bar_end) <= pd.Timestamp(fetched_at)
        window = raw[(np.asarray(bar_start) >= lo) & (np.asarray(bar_end) <= hi) & closed]
        window = window[~pd.DatetimeIndex(window.index).normalize().duplicated(keep="last")]
        frame = daily_bar_frame(window, symbol, self.id) if not window.empty else pd.DataFrame()
        if not frame.empty:
            self.store.validate_bars(frame)  # R3-11: a bad vendor row fails the symbol before anything is stored
        self._store_actions(symbol, raw, starts, fetched_at)
        return frame

    def _store_actions(
        self, symbol: str, hist: pd.DataFrame, starts: pd.DatetimeIndex, fetched_at: pd.Timestamp
    ) -> None:
        rows = []
        splits, divs = hist.get("Stock Splits"), hist.get("Dividends")
        for i, ex in enumerate(starts):
            if ex > fetched_at:
                continue  # an upcoming event is not history yet
            if splits is not None and float(splits.iloc[i] or 0) > 0:
                rows.append(("split", ex, float(splits.iloc[i]), 0.0))
            if divs is not None and float(divs.iloc[i] or 0) > 0:
                rows.append(("dividend", ex, 0.0, float(divs.iloc[i])))
        # Announcement dates are not provided; each action is treated as known when its ex-date session begins
        # (later than the real announcement, so conservative). The full history is authoritative from the first
        # session to the fetch, so anything stored but no longer listed is tombstoned.
        frame = pd.DataFrame(
            {
                "symbol": symbol,
                "action": [r[0] for r in rows],
                "ex_date": [r[1] for r in rows],
                "ratio": [r[2] for r in rows],
                "amount": [r[3] for r in rows],
                "announced_at": [r[1] for r in rows],
                "knowledge_ts": [r[1] for r in rows],
                "source": self.id,
                "revision": 0,
            }
        )
        window = (starts[0].to_pydatetime(), fetched_at.to_pydatetime())
        self.store.ingest_actions(
            frame,
            fetched_at=fetched_at.to_pydatetime(),
            symbols=[symbol],
            coverage={"split": window, "dividend": window},
            source=self.id,
        )


@cache
def _surface_yfinance_errors(yfinance: Any) -> None:
    """Once per process: make yfinance raise instead of returning an empty frame, without touching the
    process-wide warning filters on every call (R3-11). Older versions only know ``raise_errors=True``,
    which ``_full_history`` passes as well; its deprecation warning is filtered here, once."""
    config = getattr(yfinance, "config", None)
    debug = getattr(config, "debug", None)
    if debug is not None and hasattr(debug, "hide_exceptions"):
        debug.hide_exceptions = False
    warnings.filterwarnings("ignore", message=".*raise_errors.*", category=DeprecationWarning)
