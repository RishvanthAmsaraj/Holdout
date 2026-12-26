"""Reusable EventBus contract suite: any adapter (in-process, Redis, ZeroMQ) must pass it.

``make`` builds a bus whose bounded-block timeout is short (tests must not wait seconds).
"""

from __future__ import annotations

import asyncio
from collections.abc import Callable
from datetime import UTC, datetime

import pytest

from quantradar.core.bus import Backpressure, EventBus, Subscription
from quantradar.core.events import KillSwitchEvent, TickEvent

T0 = datetime(2026, 1, 1, tzinfo=UTC)


def ks(i: int) -> KillSwitchEvent:
    return KillSwitchEvent(ts_event=T0, source="t", action="ENGAGE", actor="a", reason=str(i))


def tick(i: int) -> TickEvent:
    return TickEvent(ts_event=T0, source="t", symbol="X", last=float(i + 1))


async def check_order_preserved(make: Callable[[], EventBus]) -> None:
    bus = make()
    seen: list[str] = []
    bus.subscribe(KillSwitchEvent, lambda e: seen.append(e.reason))  # type: ignore[attr-defined]
    for i in range(200):
        await bus.publish(ks(i))
    await bus.close()
    assert seen == [str(i) for i in range(200)]


async def check_slow_subscriber_does_not_block_others(make: Callable[[], EventBus]) -> None:
    """R1-16: a burst far larger than the slow subscriber's queue still reaches the fast one in full."""
    bus = make()
    fast: list[str] = []
    gate = asyncio.Event()

    async def slow(_e: object) -> None:
        await gate.wait()

    slow_sub = bus.subscribe(KillSwitchEvent, slow, maxsize=2)
    bus.subscribe(KillSwitchEvent, lambda e: fast.append(e.reason))  # type: ignore[attr-defined]
    for i in range(50):
        await asyncio.wait_for(bus.publish(ks(i)), timeout=2)
    await asyncio.sleep(0.01)
    assert fast == [str(i) for i in range(50)]
    assert slow_sub.dropped > 0 and not slow_sub.healthy  # counted and flagged, never silent
    gate.set()
    await bus.close()
    assert slow_sub.delivered + slow_sub.dropped == 50


async def check_errors_isolated(make: Callable[[], EventBus]) -> None:
    bus = make()
    good: list[str] = []

    def bad(_e: object) -> None:
        raise RuntimeError("boom")

    sub = bus.subscribe(KillSwitchEvent, bad)
    bus.subscribe(KillSwitchEvent, lambda e: good.append(e.reason))  # type: ignore[attr-defined]
    await bus.publish(ks(1))
    await bus.publish(ks(2))
    await bus.close()
    assert good == ["1", "2"]
    assert len(sub.errors) == 2 and sub.error_count == 2


async def check_drop_oldest(make: Callable[[], EventBus]) -> None:
    bus = make()
    gate = asyncio.Event()
    got: list[float | None] = []

    async def handler(e: TickEvent) -> None:  # type: ignore[override]
        await gate.wait()
        got.append(e.last)

    sub = bus.subscribe(TickEvent, handler, maxsize=5, policy=Backpressure.DROP_OLDEST)  # type: ignore[arg-type]
    for i in range(20):
        await bus.publish(tick(i))
    gate.set()
    await bus.close()
    assert sub.dropped > 0
    assert got[-1] == 20.0  # newest kept
    assert sub.delivered + sub.dropped == 20


async def check_close_drains(make: Callable[[], EventBus]) -> None:
    bus = make()
    seen: list[str] = []

    async def handler(e: KillSwitchEvent) -> None:
        await asyncio.sleep(0.001)
        seen.append(e.reason)

    bus.subscribe(KillSwitchEvent, handler)  # type: ignore[arg-type]
    for i in range(20):
        await bus.publish(ks(i))
    await bus.close()
    assert len(seen) == 20


async def check_close_during_a_blocked_publish_loses_nothing(make: Callable[[], EventBus]) -> None:
    """R1-15: an event accepted by publish() is delivered or counted, even when close() races it."""
    bus = make()
    gate = asyncio.Event()
    watcher: list[str] = []

    async def slow(_e: object) -> None:
        await gate.wait()

    slow_sub = bus.subscribe(KillSwitchEvent, slow, maxsize=1)
    watch_sub = bus.subscribe("*", lambda e: watcher.append(type(e).__name__))
    await bus.publish(ks(0))  # taken by the slow worker
    await bus.publish(ks(1))  # fills the slow queue
    blocked = asyncio.create_task(bus.publish(ks(2)))  # waits for room
    await asyncio.sleep(0)
    closing = asyncio.create_task(bus.close())
    await asyncio.sleep(0.01)
    gate.set()
    await asyncio.gather(blocked, closing)
    assert len(watcher) == 3 and watch_sub.dropped == 0
    assert slow_sub.delivered + slow_sub.dropped == 3


async def check_unsubscribe_during_a_blocked_publish_counts_the_event(make: Callable[[], EventBus]) -> None:
    bus = make()
    gate = asyncio.Event()

    async def slow(_e: object) -> None:
        await gate.wait()

    sub = bus.subscribe(KillSwitchEvent, slow, maxsize=1)
    await bus.publish(ks(0))
    await bus.publish(ks(1))
    blocked = asyncio.create_task(bus.publish(ks(2)))
    await asyncio.sleep(0)
    bus.unsubscribe(sub)
    await blocked
    gate.set()
    await bus.close()
    assert sub.delivered + sub.dropped == 3 and sub.queue.qsize() == 0


async def check_handler_publishing_to_its_own_full_queue_never_deadlocks(make: Callable[[], EventBus]) -> None:
    bus = make()
    handled: list[str] = []
    sub: Subscription | None = None

    async def echo(e: KillSwitchEvent) -> None:
        handled.append(e.reason)
        if len(handled) < 50:
            await bus.publish(ks(len(handled) + 100))  # republish into our own (tiny) queue

    sub = bus.subscribe(KillSwitchEvent, echo, maxsize=1)  # type: ignore[arg-type]
    for i in range(3):
        await asyncio.wait_for(bus.publish(ks(i)), timeout=2)
    await asyncio.wait_for(bus.close(), timeout=5)
    assert handled and sub.delivered >= 3


async def check_telemetry_never_blocks_a_wildcard_observer(make: Callable[[], EventBus]) -> None:
    bus = make()
    gate = asyncio.Event()

    async def stuck(_e: object) -> None:
        await gate.wait()

    obs = bus.subscribe("*", stuck, maxsize=3)  # default policy BLOCK, but ticks are telemetry
    loop = asyncio.get_running_loop()
    started = loop.time()
    for i in range(200):
        await bus.publish(tick(i))
    assert loop.time() - started < 0.5 and obs.dropped > 0 and obs.healthy
    gate.set()
    await bus.close()


async def check_decisions_refuse_drop_oldest(make: Callable[[], EventBus]) -> None:
    bus = make()
    with pytest.raises(ValueError):
        bus.subscribe(KillSwitchEvent, lambda e: None, policy=Backpressure.DROP_OLDEST)
    with pytest.raises(ValueError):
        bus.subscribe("RiskDecisionEvent", lambda e: None, policy=Backpressure.DROP_OLDEST)
    with pytest.raises(ValueError):
        bus.subscribe("*", lambda e: None, policy=Backpressure.DROP_OLDEST)
    await bus.close()


async def check_concurrent_publishers_keep_their_order(make: Callable[[], EventBus]) -> None:
    bus = make()
    seen: list[str] = []

    async def handler(e: KillSwitchEvent) -> None:
        await asyncio.sleep(0)
        seen.append(e.reason)

    bus.subscribe(KillSwitchEvent, handler, maxsize=2)  # type: ignore[arg-type]

    async def producer(tag: str) -> None:
        for i in range(30):
            await bus.publish(
                KillSwitchEvent(ts_event=T0, source="t", action="ENGAGE", actor="a", reason=f"{tag}{i:02d}")
            )

    await asyncio.gather(producer("a"), producer("b"))
    await bus.close()
    for tag in "ab":
        mine = [s for s in seen if s.startswith(tag)]
        assert mine == sorted(mine) and len(mine) == 30


async def check_publishing_yields_to_subscribers(make: Callable[[], EventBus]) -> None:
    bus = make()
    got: list[float | None] = []
    sub = bus.subscribe(TickEvent, lambda e: got.append(e.last), maxsize=10)  # type: ignore[attr-defined]
    for i in range(1000):
        await bus.publish(tick(i))
    await bus.close()
    assert len(got) >= 900 and sub.delivered + sub.dropped == 1000


CONTRACT = [
    check_order_preserved,
    check_slow_subscriber_does_not_block_others,
    check_errors_isolated,
    check_drop_oldest,
    check_close_drains,
    check_close_during_a_blocked_publish_loses_nothing,
    check_unsubscribe_during_a_blocked_publish_counts_the_event,
    check_handler_publishing_to_its_own_full_queue_never_deadlocks,
    check_telemetry_never_blocks_a_wildcard_observer,
    check_decisions_refuse_drop_oldest,
    check_concurrent_publishers_keep_their_order,
    check_publishing_yields_to_subscribers,
]
