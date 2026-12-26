"""Phase 2 review round 3, R3-01: the track record must not be computed on signals selected by their outcome.

The evaluator scores a signal from recorded prices. Prices used to be recorded only for symbols with an open
alerted signal, so whether a signal was scored depended on later alerts and STOP/TARGET crossings. Now every
trigger cycle records a quote for every watchlist symbol, the window covers the cycle, and a signal with no
price is recorded as unscored instead of dropped.
"""

from __future__ import annotations

import asyncio
import math
import random
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import httpx

from quantradar.core.clock import SimClock
from quantradar.core.config import Settings
from quantradar.core.events import RadarAlertEvent, TrackRecord
from quantradar.core.types import Direction
from quantradar.radar.evaluate import HORIZONS_S, evaluate_signals, tolerance_for, track_record
from quantradar.radar.offline import OfflineHandler
from quantradar.radar.runtime import build_radar
from quantradar.radar.sinks.base import render_text
from quantradar.radar.store import RadarStore

T0 = datetime(2026, 3, 2, 0, 0, tzinfo=UTC)
TRIGGER_S = 300


class Walk(OfflineHandler):
    """The bundled fixtures, with crypto tickers following a seeded random walk; every request takes 1 s."""

    def __init__(self, clock: SimClock) -> None:
        super().__init__(now=clock.now)
        self.sim = clock
        rnd = random.Random(3)
        self.steps = {sym: [rnd.gauss(0, 0.004) for _ in range(2000)] for sym in self.s["crypto"]}

    def __call__(self, request: httpx.Request) -> httpx.Response:
        self.sim.advance(timedelta(seconds=1))
        return super().__call__(request)

    def _kraken(self, path: str, q: Any) -> httpx.Response:
        resp = super()._kraken(path, q)
        sym = self._pairs.get(q.get("pair", ""))
        if path != "/0/public/Ticker" or sym is None:
            return resp
        k = int((self.sim.now() - T0).total_seconds() // TRIGGER_S)
        last = self.s["crypto"][sym]["last"] * math.exp(sum(self.steps[sym][: max(k, 0)]))
        body = resp.json()
        body["result"][next(iter(body["result"]))]["c"] = [f"{last:.8f}", "0.01"]
        return httpx.Response(200, json=body)


def test_every_elapsed_signal_is_scored_whether_or_not_it_was_alerted(tmp_path: Path) -> None:
    """The shipped cadence (sweep every 900 s, triggers every 300 s) for 8 simulated hours."""
    clock = SimClock(T0)

    async def scenario() -> RadarStore:
        http = httpx.AsyncClient(transport=httpx.MockTransport(Walk(clock)))
        radar = build_radar(Settings(data_dir=tmp_path), offline=True, clock=clock, http=http, data_dir=tmp_path / "r")
        for tick in range(8 * 3600 // TRIGGER_S):
            target = T0 + timedelta(seconds=TRIGGER_S * tick)
            if clock.now() < target:
                clock.advance(target - clock.now())
            if tick % 3 == 0:
                await radar.engine.sweep()
            await radar.engine.check_triggers()
        await http.aclose()
        return radar.store

    store = asyncio.run(scenario())
    tolerance = tolerance_for(TRIGGER_S)
    evaluate_signals(store, clock.now(), tolerance=tolerance)
    signals = [s for s in store.query_signals(since=T0, limit=5000) if s.direction is not Direction.NEUTRAL]
    alerted = {a.signal_id for _, a in store.alerts_after(0, kinds=["signal"], limit=5000)}
    for h in HORIZONS_S[:2]:
        due = [s for s in signals if s.ts_event + timedelta(seconds=h) + tolerance <= clock.now()]
        scored = {r["signal_id"] for r in store.evaluations(h)}
        assert due and all(store.evaluated(s.signal_id, h) for s in due)  # nothing dropped silently
        assert [s.symbol for s in due if s.signal_id not in scored] == []  # every symbol is priced every cycle
        assert any(s.signal_id not in alerted for s in due)  # unalerted signals count too


def test_a_signal_without_prices_is_counted_as_unscored(tmp_path: Path) -> None:
    from tests.radar.test_review_phase2_round2 import signal

    store = RadarStore(tmp_path / "radar.db")
    sig = signal("BTC", T0)
    store.insert_signal(sig)
    now = T0 + timedelta(days=2)
    evaluate_signals(store, now)
    assert all(store.evaluated(sig.signal_id, h) for h in HORIZONS_S)
    tr = track_record(store, symbol="BTC")
    assert (tr.n, tr.n_unscored) == (0, 1)
    assert store.unscored(24 * 3600)[0]["reason"] == "no entry price"


def test_alerts_show_how_much_of_the_record_is_unscored() -> None:
    from tests.radar.sinks.test_chat import signal_alert

    alert: RadarAlertEvent = signal_alert().model_copy(
        update={"track_record": TrackRecord(n=12, n_unscored=5, hit_rate_net=0.5, horizon="24h")}
    )
    assert "over 12 signals (5 more had no recorded price)" in render_text(alert)
