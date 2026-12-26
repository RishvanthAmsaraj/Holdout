"""P2-03: the ported collectors read the same answers exactly as the Sentiment-Radar functions they replace.

``fixtures/legacy_collectors.json`` is what those functions returned on the fixture transport (the APIs' real wire
formats) at the time it names. It was recorded once, before the old code was retired.
"""

from __future__ import annotations

import json
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import httpx
import pytest

from quantradar.core.clock import SimClock
from quantradar.radar.collectors import (
    alpaca_data,
    arctic_shift,
    congress,
    gnews,
    kraken,
    polymarket,
    sentiment_indices,
)
from quantradar.radar.collectors.base import CollectorContext
from quantradar.radar.offline import OfflineHandler
from quantradar.radar.store import RadarStore
from tests.radar.conftest import fast

THEIRS: dict[str, Any] = json.loads((Path(__file__).parents[2] / "fixtures" / "legacy_collectors.json").read_text())
THEN = datetime.fromisoformat(THEIRS["now"])
NOW = datetime.now(UTC).replace(microsecond=0)


@pytest.fixture
def client() -> httpx.Client:
    return httpx.Client(transport=httpx.MockTransport(OfflineHandler(now=lambda: THEN)))


def same(ours: list[dict[str, Any]], key: str) -> None:
    """Row for row what the old function returned; ours may say more."""
    theirs = THEIRS[key]
    assert theirs and [{k: o[k] for k in t} for o, t in zip(ours, theirs, strict=True)] == theirs


@pytest.mark.parametrize("symbol", ["BTC", "ETH", "SOL", "XRP", "DOGE"])
def test_kraken_ticker_and_ohlc(client: httpx.Client, symbol: str) -> None:
    pair = kraken.KNOWN_PAIRS[symbol]
    body = client.get(f"{kraken.KRAKEN}/Ticker", params={"pair": pair}).json()
    assert kraken.parse_ticker(body, pair) == THEIRS[f"kraken_snapshot:{symbol}"]
    ohlc = client.get(f"{kraken.KRAKEN}/OHLC", params={"pair": pair, "interval": 60}).json()
    assert kraken.parse_ohlc(ohlc, pair) == THEIRS[f"kraken_ohlc:{symbol}"]


def test_congress(client: httpx.Client) -> None:
    ours = congress.parse_trades(client.get(congress.CONGRESS_URL).json())
    same(ours, "congress_recent")
    assert all(o["ticker"] for o in ours)  # the port keeps the ticker the legacy code dropped


@pytest.mark.parametrize("keyword", ["crypto", "semiconductors", "stock market"])
def test_google_news(client: httpx.Client, keyword: str) -> None:
    resp = client.get(gnews.GNEWS_URL, params={"q": keyword, "hl": "en-US", "gl": "US", "ceid": "US:en"})
    same(gnews.parse_rss(resp.content), f"gnews:{keyword}")


@pytest.mark.parametrize("sub", ["wallstreetbets", "CryptoCurrency"])
def test_reddit_posts_and_comments(client: httpx.Client, sub: str) -> None:
    posts = client.get(arctic_shift.POSTS_URL, params={"subreddit": sub, "limit": 25, "sort": "desc"}).json()
    ours = arctic_shift.parse_posts(posts, THEN.timestamp())
    same(ours, f"reddit_posts:{sub}")
    assert len(ours) == len(posts["data"]) - 1  # the stale (30h old) post is filtered by both
    comments = client.get(arctic_shift.COMMENTS_URL, params={"subreddit": sub, "limit": 100, "sort": "desc"}).json()
    same(arctic_shift.parse_comments(comments, THEN.timestamp()), f"reddit_comments:{sub}")


@pytest.mark.parametrize("symbol", ["NVDA", "SMCI", "SPY"])
def test_alpaca_bars_and_snapshot(client: httpx.Client, symbol: str) -> None:
    headers = {"APCA-API-KEY-ID": "k", "APCA-API-SECRET-KEY": "s"}
    for timeframe, limit in (("1Hour", 5), ("1Day", 2)):
        body = client.get(
            f"{alpaca_data.ALPACA_DATA}/v2/stocks/{symbol}/bars",
            headers=headers,
            params={"timeframe": timeframe, "limit": limit, "adjustment": "raw"},
        ).json()
        assert alpaca_data.parse_bars(body) == THEIRS[f"alpaca_bars:{symbol}:{timeframe}"]
    snap = client.get(
        f"{alpaca_data.ALPACA_DATA}/v2/stocks/{symbol}/snapshot", headers=headers, params={"feed": "iex"}
    ).json()
    assert alpaca_data.parse_snapshot(snap) == THEIRS[f"alpaca_snapshot:{symbol}"]


def test_sentiment_indices_and_polymarket(client: httpx.Client) -> None:
    assert sentiment_indices.parse_fng(client.get(sentiment_indices.FNG_URL).json()) == THEIRS["fear_greed"]
    assert (
        sentiment_indices.parse_global(client.get(sentiment_indices.CG_GLOBAL_URL).json()) == THEIRS["coingecko_global"]
    )
    params = {"closed": "false", "order": "volume24hr", "ascending": "false", "limit": 3}
    assert polymarket.parse_events(client.get(polymarket.POLY_URL, params=params).json()) == THEIRS["polymarket_top"]


async def test_every_ported_collector_runs_offline(tmp_path: Path) -> None:
    from quantradar.core.config import RadarSettings
    from quantradar.radar.collectors.base import run_collectors
    from quantradar.radar.offline import offline_rss_feeds, offline_transport

    clock = SimClock(NOW)
    settings = RadarSettings(rss_feeds=offline_rss_feeds())
    store = RadarStore(tmp_path / "radar.db")
    store.seed_watchlist(settings.crypto, settings.equities)
    ids = [
        "kraken_ticker",
        "kraken_ohlc",
        "congress",
        "gnews",
        "reddit_posts",
        "reddit_comments",
        "alpaca_bars",
        "alpaca_snapshot",
        "fear_greed",
        "coingecko_global",
        "polymarket",
    ]
    async with httpx.AsyncClient(transport=offline_transport(now=clock.now)) as http:
        ctx = CollectorContext(
            settings,
            http,
            store.watchlist(),
            now=clock.now,
            credentials={"alpaca_api_key": "k", "alpaca_secret_key": "s"},
        )
        results = await run_collectors([fast(i) for i in ids], ctx, store)
    assert {r.collector: r.status for r in results} == dict.fromkeys(ids, "ok")
    assert all(r.items for r in results), [r.collector for r in results if not r.items]


async def test_failures_are_recorded_not_swallowed(tmp_path: Path) -> None:
    """R3: an HTTP error used to vanish into `return None`; now it is a collector_runs row."""
    from quantradar.core.config import RadarSettings
    from quantradar.radar.collectors.base import run_collectors

    clock = SimClock(NOW)
    store = RadarStore(tmp_path / "radar.db")
    settings = RadarSettings()
    store.seed_watchlist(settings.crypto, settings.equities)
    down = httpx.MockTransport(lambda r: httpx.Response(503, text="maintenance"))
    async with httpx.AsyncClient(transport=down) as http:
        ctx = CollectorContext(settings, http, store.watchlist(), now=clock.now)
        results = await run_collectors([fast("fear_greed"), fast("kraken_ticker")], ctx, store, attempts=1)
    assert {r.status for r in results} == {"error"}
    assert all("503" in (r.error or "") for r in results)
    assert {row["status"] for row in store.collector_health()} == {"error"}
