"""Stooq daily CSV (no key). Terms: free for personal use; verify the endpoint's current availability."""

from __future__ import annotations

import io
from collections.abc import Callable
from datetime import datetime

import httpx
import pandas as pd

from quantradar.core.clock import utcnow
from quantradar.data_hub.connectors.base import CachingConnector, RateLimiter, daily_bar_frame
from quantradar.data_hub.pit_store import PITStore

STOOQ_URL = "https://stooq.com/q/d/l/"
# Stooq dates are naive local dates; the suffix names the market. Unknown suffixes use the westernmost
# zone, so a bar is never treated as known before its day has ended anywhere.
STOOQ_TZ = {
    "us": "America/New_York",
    "uk": "Europe/London",
    "de": "Europe/Berlin",
    "jp": "Asia/Tokyo",
    "hk": "Asia/Hong_Kong",
    "pl": "Europe/Warsaw",
    "hu": "Europe/Budapest",
    "f": "Europe/Berlin",
}
FALLBACK_TZ = "Etc/GMT+12"


def stooq_timezone(symbol: str) -> str:
    _, _, suffix = symbol.lower().rpartition(".")
    return STOOQ_TZ.get(suffix, FALLBACK_TZ) if "." in symbol else FALLBACK_TZ


class StooqConnector(CachingConnector):
    id = "stooq"
    terms_note = "Stooq: free CSV downloads for personal use."

    def __init__(
        self,
        store: PITStore,
        client: httpx.Client | None = None,
        rate_limiter: RateLimiter | None = None,
        clock: Callable[[], datetime] = utcnow,
    ) -> None:
        super().__init__(store, rate_limiter or RateLimiter(1, per=1.0), clock)
        self.client = client or httpx.Client(timeout=20, headers={"User-Agent": "quantradar/0.1"})

    def fetch_bars(self, symbol: str, start: datetime, end: datetime, timeframe: str) -> pd.DataFrame:
        if timeframe != "1d":
            raise ValueError("Stooq connector supports daily bars only")
        params = {"s": symbol.lower(), "i": "d", "d1": start.strftime("%Y%m%d"), "d2": end.strftime("%Y%m%d")}
        resp = self.client.get(STOOQ_URL, params=params)
        resp.raise_for_status()
        text = resp.text.strip()
        if not text or text.lower().startswith("no data"):
            return pd.DataFrame()
        raw = pd.read_csv(io.StringIO(text), parse_dates=["Date"], index_col="Date")
        return daily_bar_frame(raw, symbol.upper(), self.id, tz=stooq_timezone(symbol))
