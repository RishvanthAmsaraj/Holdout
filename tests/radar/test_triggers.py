"""P2-09: the stop/target watcher (RP1 regression), supersession and horizons."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from pathlib import Path

import httpx
import pytest

from quantradar.core.clock import SimClock
from quantradar.core.config import Settings
from quantradar.core.events import Levels, Provenance, RadarAlertEvent, RadarSignalEvent
from quantradar.core.types import AssetClass, Direction
from quantradar.radar.offline import OfflineHandler
from quantradar.radar.runtime import build_radar
from quantradar.radar.store import RadarStore
from quantradar.radar.triggers import crossed, evaluate_triggers, horizon_delta

T0 = datetime(2026, 3, 2, 12, tzinfo=UTC)


def sig(
    symbol: str,
    at: datetime,
    direction: Direction = Direction.LONG,
    entry: float = 100.0,
    stop: float = 95.0,
    target: float = 110.0,
    horizon: str = "1-3 days",
) -> RadarSignalEvent:
    levels = Levels(entry=entry, stop=stop, target=target) if direction is not Direction.NEUTRAL else Levels()
    return RadarSignalEvent(
        ts_event=at,
        source="t",
        symbol=symbol,
        asset_class=AssetClass.EQUITY,
        direction=direction,
        conviction=0.7 if direction is not Direction.NEUTRAL else 0.0,
        horizon=horizon,
        levels=levels,
        thesis="t",
        provenance=Provenance(synthesizer="t"),
        as_of=at,
    )


def alert_for(s: RadarSignalEvent) -> RadarAlertEvent:
    return RadarAlertEvent(
        ts_event=s.ts_event,
        source="t",
        kind="signal",
        signal_id=s.signal_id,
        symbol=s.symbol,
        direction=s.direction,
        conviction=s.conviction,
        horizon=s.horizon,
        levels=s.levels,
        thesis="t",
        provenance=s.provenance,
        as_of=s.as_of,
    )


def alerted(store: RadarStore, s: RadarSignalEvent) -> RadarSignalEvent:
    """Store a signal together with its signal alert: the levels people were told about."""
    store.insert_signal(s, alert_for(s))
    return s


def test_every_open_signal_is_checked_not_just_the_newest_ten(tmp_path: Path) -> None:
    """RP1: the legacy watcher looked at the 10 newest signals only, so most of a 16-symbol watchlist was blind."""
    store = RadarStore(tmp_path / "r.db")
    symbols = [f"S{i:02d}" for i in range(20)]
    for i, s in enumerate(symbols):
        alerted(store, sig(s, T0 + timedelta(minutes=i)))
    now = T0 + timedelta(hours=1)
    alerts = evaluate_triggers(
        store, store.open_directional_signals(now, timedelta(days=14)), dict.fromkeys(symbols, 94.0), now
    )
    assert sorted(a.symbol for a in alerts) == symbols and {a.trigger.trigger for a in alerts} == {"STOP"}  # type: ignore[union-attr]


def test_alerted_levels_are_watched_until_an_alerted_signal_replaces_them(tmp_path: Path) -> None:
    """Phase 2 review R2-08: watch what people were told, whatever unalerted re-reads say."""
    store = RadarStore(tmp_path / "r.db")
    alerted(store, sig("BTC", T0, stop=100.0, entry=105.0, target=120.0))
    alerted(store, sig("BTC", T0 + timedelta(minutes=15), stop=90.0, entry=96.0, target=110.0))  # replaces it
    alerted(store, sig("ETH", T0, stop=100.0, entry=105.0, target=120.0))
    store.insert_signal(sig("ETH", T0 + timedelta(minutes=15), direction=Direction.NEUTRAL))  # not alerted
    alerted(store, sig("SOL", T0, stop=95.0, entry=100.0, target=110.0))
    store.insert_signal(sig("SOL", T0 + timedelta(minutes=30), stop=97.0, entry=101.0, target=112.0))  # deduped
    now = T0 + timedelta(hours=1)
    open_ = store.open_directional_signals(now, timedelta(days=14))
    assert sorted((s.symbol, s.levels.stop) for s in open_) == [("BTC", 90.0), ("ETH", 100.0), ("SOL", 95.0)]
    fired = evaluate_triggers(store, open_, {"BTC": 95.0, "ETH": 95.0, "SOL": 96.0}, now)
    # BTC's old stop 100 was replaced by an alerted signal; ETH's alerted stop still fires after a neutral
    # re-read; SOL's unalerted re-read (stop 97) never fires, only its alerted stop 95 would.
    assert [(a.symbol, a.trigger.level) for a in fired] == [("ETH", 100.0)]  # type: ignore[union-attr]


def test_horizon_expiry_and_one_terminal_event_per_signal(tmp_path: Path) -> None:
    store = RadarStore(tmp_path / "r.db")
    alerted(store, sig("AAA", T0, horizon="1-2 hours"))
    alerted(store, sig("BBB", T0))
    now = T0 + timedelta(hours=3)
    open_ = store.open_directional_signals(now, timedelta(days=14))
    first = evaluate_triggers(store, open_, {"AAA": 94.0, "BBB": 94.0}, now)
    assert [a.symbol for a in first] == ["BBB"]  # AAA's 2-hour horizon is over
    later = now + timedelta(hours=1)
    assert (
        evaluate_triggers(store, store.open_directional_signals(later, timedelta(days=14)), {"BBB": 111.0}, later) == []
    )  # stopped out already: no target alert afterwards


@pytest.mark.parametrize(
    ("direction", "price", "expected"),
    [
        (Direction.LONG, 94.0, "STOP"),
        (Direction.LONG, 111.0, "TARGET"),
        (Direction.LONG, 100.0, None),
        (Direction.SHORT, 106.0, "STOP"),
        (Direction.SHORT, 89.0, "TARGET"),
        (Direction.SHORT, 100.0, None),
    ],
)
def test_crossing_rules(direction: Direction, price: float, expected: str | None) -> None:
    s = sig(
        "X",
        T0,
        direction,
        entry=100.0,
        stop=95.0 if direction is Direction.LONG else 105.0,
        target=110.0 if direction is Direction.LONG else 90.0,
    )
    assert crossed(s, price) == expected


@pytest.mark.parametrize(
    ("text", "hours"),
    [
        ("1-3 days", 72),
        ("2 hours", 2),
        ("1-2 weeks", 336),
        ("30 min", 0.5),
        ("n/a", 72),
        ("4h", 4),
        ("1-3d", 72),
        ("3 months", 72),
        ("6 weeks", 336),
    ],
)
def test_horizon_parsing(text: str, hours: float) -> None:
    assert horizon_delta(text) == timedelta(hours=hours)


async def test_engine_checks_triggers_with_fresh_prices(tmp_path: Path) -> None:
    clock = SimClock(T0)
    http = httpx.AsyncClient(transport=httpx.MockTransport(OfflineHandler(now=clock.now)))
    radar = build_radar(Settings(data_dir=tmp_path), offline=True, clock=clock, http=http)
    btc = sig("BTC", T0, entry=101000.0, stop=98000.0, target=110000.0).model_copy(
        update={"asset_class": AssetClass.CRYPTO}
    )  # fixture spot is 97,250: below the stop
    alerted(radar.store, btc)
    clock.advance(timedelta(minutes=5))
    alerts = await radar.engine.check_triggers()
    await radar.aclose()
    assert [(a.symbol, a.trigger.trigger, a.trigger.observed_price) for a in alerts] == [("BTC", "STOP", 97250.0)]  # type: ignore[union-attr]
    assert radar.store.trigger_seen(btc.signal_id, "STOP")


def test_trigger_alert_is_atomic_across_connections(tmp_path: Path) -> None:
    """R2-24: two processes racing on the same signal fire exactly one of STOP/TARGET, without errors."""
    import threading

    from quantradar.core.events import TriggerInfo

    store = RadarStore(tmp_path / "radar.db")
    s = alerted(store, sig("BTC", T0))
    results: list[bool] = []
    errors: list[BaseException] = []
    barrier = threading.Barrier(2)

    def fire(kind: str, price: float) -> None:
        alert = RadarAlertEvent(
            ts_event=T0,
            source="t",
            kind="trigger",
            symbol="BTC",
            as_of=T0,
            trigger=TriggerInfo(signal_id=s.signal_id, trigger=kind, level=price, observed_price=price, crossed_at=T0),
        )
        barrier.wait()
        try:
            results.append(RadarStore(tmp_path / "radar.db").insert_trigger_alert(alert, ["rec"]))
        except BaseException as exc:  # recorded for the assertion
            errors.append(exc)

    threads = [threading.Thread(target=fire, args=a) for a in (("STOP", 95.0), ("TARGET", 110.0))]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert not errors and sorted(results) == [False, True]


def test_signal_alert_dedupe_runs_inside_the_write(tmp_path: Path) -> None:
    store = RadarStore(tmp_path / "radar.db")
    first, second = sig("BTC", T0), sig("BTC", T0 + timedelta(minutes=5))
    assert store.insert_signal(first, alert_for(first), ["rec"], dedupe_window=timedelta(hours=6))
    assert not store.insert_signal(second, alert_for(second), ["rec"], dedupe_window=timedelta(hours=6))
    assert store.get_signal(second.signal_id) is not None  # the signal is stored; only the alert is skipped
