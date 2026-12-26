import asyncio

import pytest

from quantradar.core.bus import Backpressure, InProcessBus
from quantradar.core.events import KillSwitchEvent, TickEvent
from tests.core.bus_contract import CONTRACT, T0, ks, tick


@pytest.mark.anyio
@pytest.mark.parametrize("check", CONTRACT, ids=lambda f: f.__name__)
async def test_inprocess_bus_contract(check) -> None:  # type: ignore[no-untyped-def]
    await check(lambda: InProcessBus(block_timeout_s=0.05, close_timeout_s=5))


@pytest.mark.anyio
async def test_wildcard_and_unsubscribe() -> None:
    from tests.core.bus_contract import ks

    bus = InProcessBus()
    allseen: list[str] = []
    sub = bus.subscribe("*", lambda e: allseen.append(type(e).__name__))
    await bus.publish(ks(1))
    bus.unsubscribe(sub)
    await bus.publish(ks(2))
    await bus.close()
    assert allseen == ["KillSwitchEvent"]
    with pytest.raises(RuntimeError):
        await bus.publish(ks(3))


# ---------------------------------------------------------------- Phase 1 review, round 2 (R2-17, R2-18)
async def test_a_slow_subscriber_only_delays_publishes_that_target_it() -> None:
    bus = InProcessBus(block_timeout_s=1.0)
    gate = asyncio.Event()

    async def stuck(_e: object) -> None:
        await gate.wait()

    fast_seen: list[str] = []
    slow = bus.subscribe(KillSwitchEvent, stuck, maxsize=1)
    bus.subscribe(KillSwitchEvent, lambda e: fast_seen.append(e.reason), maxsize=100)  # type: ignore[attr-defined]
    ticks: list[float | None] = []
    bus.subscribe(TickEvent, lambda e: ticks.append(e.last), maxsize=100)  # type: ignore[attr-defined]
    await bus.publish(ks(0))
    await asyncio.sleep(0)  # the slow worker takes event 0 and blocks; its queue then holds 1
    await bus.publish(ks(1))
    blocked = asyncio.create_task(bus.publish(ks(2)))  # waits for the slow subscriber's space
    await asyncio.sleep(0.05)
    loop = asyncio.get_running_loop()
    started = loop.time()
    for i in range(50):
        await bus.publish(tick(i))
    assert loop.time() - started < 0.2 and len(ticks) == 50  # the tick feed never waited
    assert fast_seen == ["0", "1", "2"]  # the fast subscriber got event 2 while the slow one still blocks
    assert not blocked.done()
    gate.set()
    await blocked
    await bus.close()
    assert slow.delivered == 3 and slow.dropped == 0


async def test_ticks_never_starve_a_decision_waiting_on_a_wildcard_observer() -> None:
    bus = InProcessBus(block_timeout_s=2.0)
    release = asyncio.Event()
    seen: list[str] = []

    async def observer(e: object) -> None:
        await release.wait()
        seen.append(type(e).__name__)

    obs = bus.subscribe("*", observer, maxsize=1)
    await bus.publish(ks(0))
    await asyncio.sleep(0)
    await bus.publish(ks(1))  # fills the queue
    waiting = asyncio.create_task(bus.publish(ks(2)))
    await asyncio.sleep(0.01)
    for i in range(100):
        await bus.publish(tick(i))  # dropped: a decision is waiting for this queue
    release.set()
    await asyncio.wait_for(waiting, timeout=1)
    await bus.close()
    assert seen.count("KillSwitchEvent") == 3 and obs.dropped == 100


async def test_telemetry_topics_refuse_block_policy() -> None:
    bus = InProcessBus()
    with pytest.raises(ValueError, match="telemetry"):
        bus.subscribe(TickEvent, lambda e: None, policy=Backpressure.BLOCK)
    await bus.close()


async def test_cancelled_blocked_publish_is_counted() -> None:
    bus = InProcessBus(block_timeout_s=5.0)
    gate = asyncio.Event()

    async def stuck(_e: object) -> None:
        await gate.wait()

    sub = bus.subscribe(KillSwitchEvent, stuck, maxsize=1)
    await bus.publish(ks(0))
    await asyncio.sleep(0)
    await bus.publish(ks(1))
    pending = asyncio.create_task(bus.publish(ks(2)))
    await asyncio.sleep(0.01)
    pending.cancel()
    with pytest.raises(asyncio.CancelledError):
        await pending
    gate.set()
    await bus.close()
    assert sub.delivered + sub.dropped == 3 and sub.dropped == 1


async def test_close_timeout_counts_the_event_in_the_handler() -> None:
    bus = InProcessBus(close_timeout_s=0.05)

    async def forever(_e: object) -> None:
        await asyncio.sleep(3600)

    sub = bus.subscribe(KillSwitchEvent, forever, maxsize=10)
    for i in range(3):
        await bus.publish(ks(i))
    await bus.close()
    assert sub.delivered + sub.dropped == 3


async def test_tasks_spawned_by_a_handler_are_ordinary_publishers() -> None:
    """Only the worker itself is barred from waiting; a task its handler spawns may wait like anyone."""
    bus = InProcessBus(block_timeout_s=1.0)
    out: list[str] = []
    spawned: list[asyncio.Task[None]] = []

    async def relay(e: KillSwitchEvent) -> None:
        if e.reason.startswith("in"):
            spawned.append(asyncio.create_task(bus.publish(ks(int(e.reason[2:]) + 100))))

    async def slowish(e: KillSwitchEvent) -> None:
        await asyncio.sleep(0.001)
        out.append(e.reason)

    bus.subscribe(KillSwitchEvent, relay, maxsize=10)  # type: ignore[arg-type]
    sink = bus.subscribe(KillSwitchEvent, slowish, maxsize=1)  # type: ignore[arg-type]
    for i in range(5):
        await bus.publish(KillSwitchEvent(ts_event=T0, source="t", action="ENGAGE", actor="a", reason=f"in{i}"))
    await asyncio.sleep(0.05)
    await asyncio.gather(*spawned)
    await bus.close()
    assert sink.dropped == 0 and {r for r in out if not r.startswith("in")} == {str(100 + i) for i in range(5)}


async def test_publish_cancelled_before_its_turn_started_releases_the_reservation() -> None:
    """R3-06: a publisher cancelled in the same loop step it reached gather() must not leave the subscriber's
    pending count raised (which would drop every later tick) and must count its event."""
    bus = InProcessBus(block_timeout_s=5.0)
    gate = asyncio.Event()

    async def stuck(_e: object) -> None:
        await gate.wait()

    sub = bus.subscribe("*", stuck, maxsize=1)
    await bus.publish(ks(0))
    await asyncio.sleep(0)  # the worker holds ks(0) in its handler
    await bus.publish(ks(1))  # fills the queue
    waiting = asyncio.create_task(bus.publish(ks(2)))
    await asyncio.sleep(0)  # the publish task starts and creates its turn, then waits in gather
    waiting.cancel()  # cancelled in the same step: the turn task never ran its first step
    with pytest.raises(asyncio.CancelledError):
        await waiting
    await asyncio.sleep(0)
    assert sub.pending == 0
    gate.set()
    await asyncio.sleep(0.01)
    for i in range(5):
        await bus.publish(tick(i))
    await asyncio.sleep(0.01)
    await bus.close()
    assert sub.delivered + sub.dropped == 8  # 3 kill-switch events + 5 ticks, every one accounted for
    assert sub.dropped == 1  # only the cancelled publish; ticks flow again once the queue drains


async def test_a_handler_publish_never_jumps_ahead_of_a_waiting_publish() -> None:
    """R3-06: delivery order follows publish order, also for an event published from a handler while another
    publish waits for the same subscriber; the handler itself never waits."""
    bus = InProcessBus(block_timeout_s=5.0)
    order: list[int] = []
    gate, relay_gate = asyncio.Event(), asyncio.Event()

    async def slow(e: KillSwitchEvent) -> None:
        await gate.wait()
        order.append(int(e.reason))

    async def relay(e: KillSwitchEvent) -> None:
        if e.reason == "1":
            await relay_gate.wait()
            await bus.publish(ks(99))  # from inside a handler, while ks(2) waits for the slow queue

    sub = bus.subscribe(KillSwitchEvent, slow, maxsize=1)
    bus.subscribe(KillSwitchEvent, relay, maxsize=10)
    await bus.publish(ks(0))
    await asyncio.sleep(0)  # slow holds ks(0) in its handler
    await bus.publish(ks(1))  # slow's queue is now full
    waiting = asyncio.create_task(bus.publish(ks(2)))
    await asyncio.sleep(0.01)
    assert sub.pending == 1  # ks(2) waits for its turn
    relay_gate.set()
    await asyncio.sleep(0.01)  # the relay handler published ks(99) and returned without waiting
    assert sub.pending == 2
    gate.set()
    await waiting
    await bus.close()
    assert order == [0, 1, 2, 99] and sub.dropped == 0
