"""P2-10: transactional outbox, per-sink status, retries with backoff, at-least-once delivery."""

from __future__ import annotations

import asyncio
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

from quantradar.core.clock import SimClock
from quantradar.core.events import Levels, Provenance, RadarAlertEvent, RadarSignalEvent
from quantradar.core.types import AssetClass, Direction
from quantradar.radar.outbox import Dispatcher
from quantradar.radar.sinks.base import SinkError
from quantradar.radar.store import RadarStore

T0 = datetime(2026, 3, 2, 12, tzinfo=UTC)


def signal_and_alert(symbol: str = "BTC") -> tuple[RadarSignalEvent, RadarAlertEvent]:
    s = RadarSignalEvent(
        ts_event=T0,
        source="t",
        symbol=symbol,
        asset_class=AssetClass.CRYPTO,
        direction=Direction.LONG,
        conviction=0.8,
        horizon="1-3 days",
        levels=Levels(entry=100, stop=95, target=110),
        thesis="t",
        provenance=Provenance(synthesizer="rules"),
        as_of=T0,
    )
    a = RadarAlertEvent(
        ts_event=T0,
        source="t",
        kind="signal",
        signal_id=s.signal_id,
        symbol=symbol,
        direction=Direction.LONG,
        conviction=0.8,
        levels=s.levels,
        thesis="t",
        as_of=T0,
    )
    return s, a


class Sink:
    def __init__(self, name: str, failures: list[Exception] | None = None) -> None:
        self.name, self.failures, self.sent = name, list(failures or []), []

    async def send(self, alert: RadarAlertEvent) -> None:
        await asyncio.sleep(0)  # a real network send yields: other dispatchers run meanwhile
        if self.failures:
            raise self.failures.pop(0)
        self.sent.append(alert.alert_id)


def test_alert_and_deliveries_share_the_signal_transaction(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    store = RadarStore(tmp_path / "r.db")
    s, a = signal_and_alert()
    store.insert_signal(s, a, ["webhook", "telegram"])
    assert {(x, sink) for x, sink, _ in store.due_deliveries(T0, limit=10)} == {
        (a.alert_id, "webhook"),
        (a.alert_id, "telegram"),
    }

    def crash(*args: object, **kwargs: object) -> None:
        raise RuntimeError("disk full while queueing the alert")

    monkeypatch.setattr(store, "_insert_alert", crash)
    eth_signal, eth_alert = signal_and_alert("ETH")
    with pytest.raises(RuntimeError):
        store.insert_signal(eth_signal, eth_alert, ["webhook"])
    assert store.latest_for_symbol("ETH") is None  # all or nothing: no signal without its queued alert


async def test_dispatch_retries_with_backoff_then_succeeds(tmp_path: Path) -> None:
    store = RadarStore(tmp_path / "r.db")
    clock = SimClock(T0)
    s, a = signal_and_alert()
    store.insert_signal(s, a, ["flaky", "good"])
    flaky, good = Sink("flaky", [SinkError("503"), SinkError("rate limited", retry_after_s=300)]), Sink("good")
    d = Dispatcher(store, {"flaky": flaky, "good": good}, clock=clock, base_backoff_s=30)
    first = await d.dispatch_once()
    assert first.delivered == [(a.alert_id, "good")] and first.retrying == [(a.alert_id, "flaky")]
    assert store.delivery_status(a.alert_id)["flaky"]["next_attempt_at"] == T0 + timedelta(seconds=30)
    assert (await d.dispatch_once()).delivered == []  # not due yet
    clock.advance(timedelta(seconds=31))
    second = await d.dispatch_once()
    assert second.retrying == [(a.alert_id, "flaky")]
    status = store.delivery_status(a.alert_id)["flaky"]
    assert status["next_attempt_at"] == clock.now() + timedelta(seconds=300)  # honours the server's retry-after
    clock.advance(timedelta(seconds=301))
    assert (await d.dispatch_once()).delivered == [(a.alert_id, "flaky")]
    assert store.delivery_status(a.alert_id)["flaky"]["status"] == "delivered" and good.sent == [a.alert_id]


async def test_permanent_failures_and_unknown_sinks_go_dead(tmp_path: Path) -> None:
    store = RadarStore(tmp_path / "r.db")
    s, a = signal_and_alert()
    store.insert_signal(s, a, ["reject", "gone"])
    d = Dispatcher(store, {"reject": Sink("reject", [SinkError("HTTP 400", retryable=False)])}, clock=SimClock(T0))
    rep = await d.dispatch_once()
    assert sorted(rep.dead) == [(a.alert_id, "reject")]
    status = store.delivery_status(a.alert_id)
    # a sink this dispatcher does not have belongs to another process: left pending, attempts untouched
    assert status["reject"]["status"] == "dead" and status["gone"]["status"] == "pending"
    assert status["gone"]["attempts"] == 0


async def test_attempts_are_bounded(tmp_path: Path) -> None:
    store = RadarStore(tmp_path / "r.db")
    clock = SimClock(T0)
    s, a = signal_and_alert()
    store.insert_signal(s, a, ["down"])
    d = Dispatcher(store, {"down": Sink("down", [SinkError("503")] * 10)}, clock=clock, max_attempts=3)
    for _ in range(3):
        await d.dispatch_once()
        clock.advance(timedelta(hours=2))
    assert store.delivery_status(a.alert_id)["down"]["status"] == "dead"
    assert store.delivery_status(a.alert_id)["down"]["attempts"] == 3


async def test_at_least_once_redelivers_the_same_alert_id_after_a_crash(tmp_path: Path) -> None:
    store = RadarStore(tmp_path / "r.db")
    s, a = signal_and_alert()
    store.insert_signal(s, a, ["rec"])
    rec = Sink("rec")
    d = Dispatcher(store, {"rec": rec}, clock=SimClock(T0))
    original = store.mark_delivered

    class Crash(BaseException):  # the process dies between the send and the bookkeeping
        pass

    store.mark_delivered = lambda *args, **kw: (_ for _ in ()).throw(Crash())  # type: ignore[method-assign]
    with pytest.raises(Crash):
        await d.dispatch_once()
    store.mark_delivered = original  # type: ignore[method-assign]
    clock = SimClock(T0)
    restarted = Dispatcher(store, {"rec": rec}, clock=clock)
    await restarted.dispatch_once()
    assert rec.sent == [a.alert_id]  # the dead process still holds the lease
    clock.advance(timedelta(seconds=restarted.lease_s + 1))
    await restarted.dispatch_once()
    assert rec.sent == [a.alert_id, a.alert_id]  # delivered twice, same idempotency key: receivers dedupe on it
    assert store.delivery_status(a.alert_id)["rec"]["status"] == "delivered"


async def test_two_dispatchers_never_send_the_same_row_concurrently(tmp_path: Path) -> None:
    store = RadarStore(tmp_path / "r.db")
    alerts = []
    for _ in range(5):
        s, a = signal_and_alert()
        store.insert_signal(s, a, ["rec"])
        alerts.append(a.alert_id)
    rec = Sink("rec")
    first, second = (Dispatcher(store, {"rec": rec}, clock=SimClock(T0)) for _ in range(2))
    await asyncio.gather(first.dispatch_once(), second.dispatch_once())
    assert sorted(rec.sent) == sorted(alerts)  # each exactly once


def test_settled_rows_are_never_reopened(tmp_path: Path) -> None:
    store = RadarStore(tmp_path / "r.db")
    s, a = signal_and_alert()
    store.insert_signal(s, a, ["rec"])
    assert store.claim_deliveries(T0, owner="one", sinks=["rec"])
    assert not store.mark_delivered(a.alert_id, "rec", T0, owner="two")  # someone else's lease
    assert store.mark_delivered(a.alert_id, "rec", T0, owner="one")
    assert not store.mark_failed(a.alert_id, "rec", "late failure", None, owner="one")  # R2-24
    assert store.delivery_status(a.alert_id)["rec"]["status"] == "delivered"
