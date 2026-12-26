"""radar_mcp fixtures: a radar store filled by an offline sweep, plus price history for technicals."""

from __future__ import annotations

from collections.abc import AsyncIterator
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from pathlib import Path

import httpx
import pytest

pytest.importorskip("mcp")

from quantradar.core.clock import SimClock
from quantradar.core.config import Settings
from quantradar.radar.mcp.tools import RadarTools
from quantradar.radar.offline import OfflineHandler
from quantradar.radar.runtime import build_radar
from quantradar.radar.store import RadarStore

NOW = datetime(2026, 3, 2, 15, 30, tzinfo=UTC)


@dataclass
class Env:
    settings: Settings
    store: RadarStore
    clock: SimClock
    data_dir: Path


async def populate(data_dir: Path, clock: SimClock) -> Env:
    settings = Settings(data_dir=data_dir)
    http = httpx.AsyncClient(transport=httpx.MockTransport(OfflineHandler(now=clock.now)))
    radar = build_radar(settings, offline=True, clock=clock, http=http, data_dir=Path(data_dir))
    await radar.engine.sweep()
    await radar.aclose()
    for h in range(48, 0, -1):  # two days of hourly NVDA prices: a gentle up-trend with a wobble
        ts = clock.now() - timedelta(hours=h)
        radar.store.record_price("NVDA", ts, 170.0 + (48 - h) * 0.4 + (1.5 if h % 3 == 0 else 0.0), "alpaca_snapshot")
    return Env(settings, radar.store, clock, data_dir)


@pytest.fixture
async def env(tmp_path: Path) -> AsyncIterator[Env]:
    yield await populate(tmp_path / "data", SimClock(NOW))


def tools_for(env: Env, *, allow_writes: bool = False) -> RadarTools:
    return RadarTools(env.store, env.settings.radar, clock=env.clock, allow_writes=allow_writes)
