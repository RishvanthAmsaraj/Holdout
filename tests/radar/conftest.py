"""Shared radar fixtures: a temp store, a fixed clock and offline collectors."""

from __future__ import annotations

from datetime import UTC, datetime
from pathlib import Path

import httpx
import pytest

from quantradar.core.clock import SimClock
from quantradar.core.config import RadarSettings
from quantradar.radar.collectors.base import AsyncTokenBucket, CollectorContext, builtin_collectors
from quantradar.radar.offline import offline_transport
from quantradar.radar.store import RadarStore

NOW = datetime(2026, 3, 2, 15, 30, tzinfo=UTC)  # a Monday afternoon (US market hours)


@pytest.fixture
def clock() -> SimClock:
    return SimClock(NOW)


@pytest.fixture
def store(tmp_path: Path) -> RadarStore:
    return RadarStore(tmp_path / "radar.db")


@pytest.fixture
def settings() -> RadarSettings:
    return RadarSettings()


def fast(cid: str):  # type: ignore[no-untyped-def]
    return builtin_collectors()[cid](AsyncTokenBucket(1000.0, 1.0))


@pytest.fixture
def offline_client(clock: SimClock) -> httpx.AsyncClient:
    return httpx.AsyncClient(transport=offline_transport(now=clock.now))


@pytest.fixture
def ctx(
    settings: RadarSettings, store: RadarStore, offline_client: httpx.AsyncClient, clock: SimClock
) -> CollectorContext:
    store.seed_watchlist(settings.crypto, settings.equities)
    return CollectorContext(
        settings,
        offline_client,
        store.watchlist(),
        now=clock.now,
        credentials={"alpaca_api_key": "k", "alpaca_secret_key": "s"},
    )
