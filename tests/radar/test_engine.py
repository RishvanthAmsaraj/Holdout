"""P2-09: the async sweep (fingerprint skip, outbox, bus) and the offline CLI sweep."""

from __future__ import annotations

import json
from collections.abc import AsyncIterator
from datetime import timedelta
from pathlib import Path
from typing import Any

import httpx
import pytest
from typer.testing import CliRunner

from quantradar.app.cli import app
from quantradar.core.bus import InProcessBus
from quantradar.core.clock import SimClock
from quantradar.core.config import Settings
from quantradar.core.events import RadarAlertEvent, RadarSignalEvent
from quantradar.core.types import Direction
from quantradar.radar.context import SymbolContext
from quantradar.radar.offline import OfflineHandler
from quantradar.radar.runtime import Radar, build_radar
from quantradar.radar.synthesizer.rules import RuleSynthesizer
from tests.radar.conftest import NOW


class RecordingSink:
    name = "rec"

    def __init__(self) -> None:
        self.sent: list[RadarAlertEvent] = []

    async def send(self, alert: RadarAlertEvent) -> None:
        self.sent.append(alert)


@pytest.fixture
def handler() -> OfflineHandler:
    return OfflineHandler(now=lambda: NOW)


@pytest.fixture
async def radar(tmp_path: Path, clock: SimClock, handler: OfflineHandler) -> AsyncIterator[Radar]:
    http = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    r = build_radar(Settings(data_dir=tmp_path), offline=True, clock=clock, http=http, sinks={"rec": RecordingSink()})
    yield r
    await r.aclose()


async def test_offline_sweep_stores_signals_and_queues_alerts_atomically(radar: Radar, clock: SimClock) -> None:
    report = await radar.engine.sweep()
    assert report.new_signals == 16 and report.reused == 0 and not report.errors
    assert all(r.status == "ok" for r in report.collectors)
    assert report.alerts and all(a.conviction >= 0.6 and a.direction is not Direction.NEUTRAL for a in report.alerts)
    assert all(a.signal_id and a.horizon != "n/a" for a in report.alerts)
    due = radar.store.due_deliveries(clock.now(), limit=100)
    assert sorted(a for a, _, _ in due) == sorted(a.alert_id for a in report.alerts)  # queued with the signals
    sent = await radar.dispatcher.dispatch_once()
    assert len(sent.delivered) == len(report.alerts)
    assert {a.alert_id for a in radar.sinks["rec"].sent} == {a.alert_id for a in report.alerts}  # type: ignore[attr-defined]


async def test_unchanged_content_is_not_resynthesised(radar: Radar, clock: SimClock) -> None:
    await radar.engine.sweep()
    clock.advance(timedelta(minutes=15))
    again = await radar.engine.sweep()
    assert again.reused == 16 and again.new_signals == 0 and not again.alerts
    clock.advance(timedelta(minutes=80))  # last signal now older than 90 minutes: refresh everything
    stale = await radar.engine.sweep()
    assert stale.new_signals == 16


async def test_price_move_of_one_percent_forces_a_new_signal(
    radar: Radar, clock: SimClock, handler: OfflineHandler
) -> None:
    first = await radar.engine.sweep()
    handler.s["crypto"]["BTC"]["last"] *= 1.02
    clock.advance(timedelta(minutes=15))
    second = await radar.engine.sweep()
    assert second.new_signals == 1 and second.signals[0].symbol in {s.symbol for s in first.signals}
    renewed = next(s for s in second.signals if s.symbol == "BTC")
    assert renewed.as_of == clock.now()
    assert not [a for a in second.alerts if a.symbol == "BTC"]  # same direction inside the dedupe window


async def test_dry_run_writes_nothing(radar: Radar) -> None:
    report = await radar.engine.sweep(dry_run=True)
    assert report.new_signals == 16 and radar.store.signal_count() == 0
    assert radar.store.due_deliveries(NOW + timedelta(days=1), limit=10) == []


async def test_one_failing_symbol_does_not_stop_the_sweep(radar: Radar) -> None:
    class Flaky(RuleSynthesizer):
        async def synthesize(self, ctx: SymbolContext) -> RadarSignalEvent:
            if ctx.symbol == "ETH":
                raise RuntimeError("model crashed")
            return self.synthesize_sync(ctx)

    radar.engine.synthesizer = Flaky()
    report = await radar.engine.sweep()
    assert report.errors == {"ETH": "RuntimeError: model crashed"} and report.new_signals == 15


async def test_events_are_published_on_the_bus(tmp_path: Path, clock: SimClock, handler: OfflineHandler) -> None:
    bus = InProcessBus(block_timeout_s=1)
    seen: dict[str, int] = {}
    bus.subscribe("*", lambda e: seen.__setitem__(type(e).__name__, seen.get(type(e).__name__, 0) + 1))
    http = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    radar = build_radar(Settings(data_dir=tmp_path), offline=True, clock=clock, http=http, bus=bus)
    report = await radar.engine.sweep()
    await bus.close()
    await radar.aclose()
    assert seen == {"RadarSignalEvent": 16, "RadarAlertEvent": len(report.alerts)}


def test_cli_offline_sweep_needs_no_network_and_no_keys(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("QR_DATA_DIR", str(tmp_path / "data"))
    for var in ("QR_DATA__ALPACA_API_KEY", "QR_DATA__ALPACA_SECRET_KEY", "QR_RADAR__LLM__API_KEY"):
        monkeypatch.delenv(var, raising=False)
    result = CliRunner().invoke(app, ["radar", "sweep", "--offline", "--fixtures"])
    assert result.exit_code == 0, result.output
    out: dict[str, Any] = json.loads(result.output)
    assert out["offline"] is True and out["signals"] == 16 and out["errors"] == {}
    assert set(out["collectors"].values()) == {"ok"}
