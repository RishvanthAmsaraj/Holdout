"""P2-09: the daily digest uses an explicit timezone (R5) and carries no position sizing."""

from __future__ import annotations

import json
from datetime import UTC, datetime, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

import httpx
import pytest
from apscheduler.triggers.cron import CronTrigger

from quantradar.core.clock import SimClock
from quantradar.core.config import Settings
from quantradar.radar.digest import next_digest_at
from quantradar.radar.offline import OfflineHandler
from quantradar.radar.runtime import build_radar
from quantradar.radar.sinks.base import render_text
from quantradar.radar.synthesizer.base import LLMVerdict


@pytest.mark.parametrize(
    ("now", "expected"),
    [
        (datetime(2026, 3, 7, 15, tzinfo=UTC), datetime(2026, 3, 8, 13, tzinfo=UTC)),  # DST starts on 03-08: 09:00 EDT
        (datetime(2026, 3, 8, 12, 59, tzinfo=UTC), datetime(2026, 3, 8, 13, tzinfo=UTC)),
        (datetime(2026, 10, 31, 14, tzinfo=UTC), datetime(2026, 11, 1, 14, tzinfo=UTC)),  # DST ends on 11-01: 09:00 EST
        (datetime(2026, 11, 2, 13, 59, tzinfo=UTC), datetime(2026, 11, 2, 14, tzinfo=UTC)),
    ],
)
def test_next_digest_follows_the_configured_zone_across_dst(now: datetime, expected: datetime) -> None:
    assert next_digest_at(now, 9, "America/New_York") == expected
    trigger = CronTrigger(hour=9, minute=0, timezone=ZoneInfo("America/New_York"))  # what `radar start` schedules
    assert trigger.get_next_fire_time(None, now).astimezone(UTC) == expected


async def test_digest_content_and_once_a_day_guard(tmp_path: Path) -> None:
    clock = SimClock(datetime(2026, 3, 2, 14, tzinfo=UTC))
    http = httpx.AsyncClient(transport=httpx.MockTransport(OfflineHandler(now=clock.now)))
    radar = build_radar(Settings(data_dir=tmp_path), offline=True, clock=clock, http=http)
    await radar.engine.sweep()
    digest = await radar.engine.run_digest()
    assert digest is not None and digest.kind == "digest"
    assert digest.sections["meta"] == ["local_time: 2026-03-02 09:00 EST", "timezone: America/New_York"]
    assert any(line.startswith("BTC: +3.3%") for line in digest.sections["watchlist_24h"])
    assert digest.sections["market"][0].startswith("Crypto Fear & Greed: 62/100")
    assert len(digest.sections["prediction_markets"]) == 3 and digest.sections["strongest_signals_24h"]
    clock.advance(timedelta(hours=2))
    assert await radar.engine.run_digest() is None  # guarded: one digest per 20 hours
    assert await radar.engine.run_digest(force=True) is not None
    await radar.aclose()
    text = render_text(digest).lower()
    assert "max risk" not in text and "position size" not in text and "% of portfolio" not in text


def test_llm_sizing_suggestions_never_reach_alerts() -> None:
    verdict = LLMVerdict.model_validate_json(
        json.dumps({"action": "long", "conviction": 0.8, "thesis": "x", "suggested_max_pct": 5})
    )
    assert "suggested_max_pct" not in verdict.model_dump()
    from quantradar.core.events import RadarAlertEvent

    assert not {f for f in RadarAlertEvent.model_fields if "size" in f or "risk" in f or "pct" in f}
