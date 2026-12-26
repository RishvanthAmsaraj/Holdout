"""Crypto OHLCV and funding rates from public CCXT endpoints (``[data]`` extra; no API keys).

Each exchange's terms apply. CCXT's own rate limiter is enabled in addition to ours. Exchanges return
the still-forming candle as the last row; ``ingest`` drops any bar whose end is after the request time.

CCXT symbols are unified across venues (``BTC/USDT`` on kraken and on binance are different markets), so
bars are stored under a venue-qualified name such as ``kraken:BTC/USDT``. The connector's ``get_bars`` takes
and returns the plain symbol; direct ``PITStore`` reads use the qualified one.
"""

from __future__ import annotations

from collections.abc import Callable
from datetime import datetime
from typing import Any

import pandas as pd

from quantradar.core.clock import utcnow
from quantradar.data_hub.connectors.base import CachingConnector, RateLimiter
from quantradar.data_hub.pit_store import PITStore

_TF_MS = {"1m": 60_000, "5m": 300_000, "15m": 900_000, "1h": 3_600_000, "1d": 86_400_000}


class CCXTPublicConnector(CachingConnector):
    id = "ccxt"
    terms_note = "Public exchange market data via CCXT; each exchange's terms of service apply."

    def __init__(
        self,
        store: PITStore,
        exchange_id: str = "kraken",
        exchange: Any | None = None,
        rate_limiter: RateLimiter | None = None,
        clock: Callable[[], datetime] = utcnow,
    ) -> None:
        super().__init__(store, rate_limiter or RateLimiter(1, per=1.0), clock)
        self.exchange_id = exchange_id
        self._exchange = exchange

    @property
    def source(self) -> str:
        return f"{self.id}:{self.exchange_id}"

    def store_symbol(self, symbol: str) -> str:
        return f"{self.exchange_id}:{symbol}"

    @property
    def exchange(self) -> Any:
        if self._exchange is None:
            import ccxt

            self._exchange = getattr(ccxt, self.exchange_id)({"enableRateLimit": True})
        return self._exchange

    def fetch_bars(self, symbol: str, start: datetime, end: datetime, timeframe: str) -> pd.DataFrame:
        step = _TF_MS[timeframe]
        since = int(start.timestamp() * 1000)
        stop = int(end.timestamp() * 1000)
        rows: list[list[float]] = []
        while since < stop:
            batch = self.exchange.fetch_ohlcv(symbol, timeframe=timeframe, since=since, limit=720)
            if not batch:
                break
            rows.extend(r for r in batch if r[0] < stop)
            nxt = int(batch[-1][0]) + step
            if nxt <= since:
                break
            since = nxt
        if not rows:
            return pd.DataFrame()
        df = pd.DataFrame(rows, columns=["ts", "open", "high", "low", "close", "volume"]).drop_duplicates("ts")
        start_ts = pd.to_datetime(df["ts"], unit="ms", utc=True)
        bar_end = start_ts + pd.Timedelta(milliseconds=step)
        return pd.DataFrame(
            {
                "symbol": symbol,
                "timeframe": timeframe,
                "bar_start": start_ts,
                "bar_end": bar_end,
                "open": df["open"].astype(float),
                "high": df["high"].astype(float),
                "low": df["low"].astype(float),
                "close": df["close"].astype(float),
                "volume": df["volume"].astype(float),
                "knowledge_ts": bar_end,
                "source": self.source,
                "revision": 0,
            }
        ).reset_index(drop=True)

    def funding_rates(self, symbol: str, since: datetime, limit: int = 500) -> pd.DataFrame:
        self.rate_limiter.acquire()
        hist = self.exchange.fetch_funding_rate_history(symbol, since=int(since.timestamp() * 1000), limit=limit)
        if not hist:
            return pd.DataFrame(columns=["symbol", "ts", "funding_rate", "knowledge_ts"])
        ts = pd.to_datetime([h["timestamp"] for h in hist], unit="ms", utc=True)
        return pd.DataFrame(
            {"symbol": symbol, "ts": ts, "funding_rate": [float(h["fundingRate"]) for h in hist], "knowledge_ts": ts}
        )
