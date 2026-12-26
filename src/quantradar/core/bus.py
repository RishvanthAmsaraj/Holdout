"""Async in-process publish/subscribe event bus (an observer fan-out; the order path never goes through it).

Topics are event class names, or ``"*"`` for everything. Each subscription owns a bounded queue and a
worker task. Order is preserved per subscription, including across concurrent publishers: a delivery that
has to wait takes its turn through that subscription's own FIFO lock, and later publishes to the same
subscription queue up behind it. Nothing is serialised across subscriptions, so a slow subscriber only
ever delays publishes that target it, and only up to ``block_timeout_s``.

Backpressure:
* Telemetry (``TickEvent``) never waits and never takes a lock. A ``TickEvent`` subscriber is
  drop-oldest (it keeps the freshest ticks). A ``"*"`` subscriber drops the incoming tick instead (counted)
  when its queue is full or a decision event is waiting for space, so ticks can never evict or starve a
  decision. Telemetry topics cannot be subscribed with BLOCK.
* Everything else is BLOCK, but bounded: a publisher waits at most ``block_timeout_s`` for a full queue.
  On timeout the event is counted as dropped for that subscriber, it is logged, and the subscriber is
  marked unhealthy; while unhealthy it is not waited for (events it cannot take are counted and
  dropped) until its queue drains below half. So one slow subscriber never stalls the others for long.
* Decision and order events (intents, risk decisions, orders, fills, kill switch) can never be
  subscribed to with DROP_OLDEST.
* A worker that publishes from its handler never waits (that could deadlock its own queue). If another
  publish is already waiting for a target, the event takes its turn behind it in a background task (order
  is kept and the handler returns at once); otherwise a full target counts the event as dropped. Tasks the
  handler spawns are ordinary publishers.

Every event a publish accepted is delivered or counted in ``dropped``: also when a waiting publish is
cancelled, and when ``close()`` times out and cancels a worker in the middle of its handler.
``close()`` refuses new publishes, waits for in-flight ones, then drains every queue and stops the idle
workers. The ``EventBus`` protocol is what callers depend on, so a Redis/ZeroMQ adapter can replace
``InProcessBus``.
"""

from __future__ import annotations

import asyncio
import inspect
import logging
from collections import deque
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from enum import StrEnum
from typing import Any, Protocol

from pydantic import BaseModel

log = logging.getLogger(__name__)

Handler = Callable[[BaseModel], Awaitable[None] | None]


class Backpressure(StrEnum):
    BLOCK = "block"
    DROP_OLDEST = "drop_oldest"


TELEMETRY_TOPICS = frozenset({"TickEvent"})
DEFAULT_DROP_TOPICS = TELEMETRY_TOPICS
CRITICAL_TOPICS = frozenset({"StrategyIntentEvent", "RiskDecisionEvent", "OrderEvent", "FillEvent", "KillSwitchEvent"})


@dataclass
class Subscription:
    topic: str
    handler: Handler
    queue: asyncio.Queue[BaseModel]
    policy: Backpressure
    delivered: int = 0
    dropped: int = 0
    error_count: int = 0
    errors: deque[str] = field(default_factory=lambda: deque(maxlen=100))
    task: asyncio.Task[None] | None = None
    active: bool = True
    healthy: bool = True
    space: asyncio.Event = field(default_factory=asyncio.Event)
    turn: asyncio.Lock = field(default_factory=asyncio.Lock)  # FIFO turn for deliveries that must wait
    pending: int = 0  # deliveries queued for a turn; a later publish never jumps ahead of them


class EventBus(Protocol):
    async def publish(self, event: BaseModel) -> None: ...

    def subscribe(
        self, topic: type[BaseModel] | str, handler: Handler, *, maxsize: int = 1000, policy: Backpressure | None = None
    ) -> Subscription: ...

    def unsubscribe(self, subscription: Subscription) -> None: ...

    async def close(self) -> None: ...


def _topic_name(topic: type[BaseModel] | str) -> str:
    return topic if isinstance(topic, str) else topic.__name__


def _is_telemetry(event: BaseModel) -> bool:
    return type(event).__name__ in TELEMETRY_TOPICS


class InProcessBus:
    def __init__(self, *, block_timeout_s: float = 5.0, close_timeout_s: float = 30.0) -> None:
        self.block_timeout_s = block_timeout_s
        self.close_timeout_s = close_timeout_s
        self._subs: dict[str, list[Subscription]] = {}
        self._all: list[Subscription] = []
        self._closed = False
        self._inflight = 0
        self._turns: set[asyncio.Task[None]] = set()  # deliveries waiting for their turn (strong references)
        self._idle = asyncio.Event()
        self._idle.set()
        self._workers: set[asyncio.Task[None]] = set()

    # ------------------------------------------------------------------ subscriptions
    def subscribe(
        self, topic: type[BaseModel] | str, handler: Handler, *, maxsize: int = 1000, policy: Backpressure | None = None
    ) -> Subscription:
        if self._closed:
            raise RuntimeError("bus is closed")
        if maxsize < 1:
            raise ValueError("maxsize must be >= 1")
        name = _topic_name(topic)
        if policy is None:
            policy = Backpressure.DROP_OLDEST if name in TELEMETRY_TOPICS else Backpressure.BLOCK
        if policy is Backpressure.DROP_OLDEST and name not in TELEMETRY_TOPICS:
            raise ValueError(
                f"DROP_OLDEST is only allowed for telemetry topics {sorted(TELEMETRY_TOPICS)}, not "
                f"{name!r}: decisions and orders must never be dropped silently"
            )
        if policy is Backpressure.BLOCK and name in TELEMETRY_TOPICS:
            raise ValueError(f"{name!r} is telemetry and is always drop-oldest: a tick feed must never wait")
        sub = Subscription(topic=name, handler=handler, queue=asyncio.Queue(maxsize=maxsize), policy=policy)
        sub.space.set()
        self._subs.setdefault(name, []).append(sub)
        self._all.append(sub)
        return sub

    def unsubscribe(self, subscription: Subscription) -> None:
        """Stop new deliveries; events already queued are still delivered before the worker retires."""
        subscription.active = False
        subscription.space.set()  # wake a publisher waiting on this queue; it re-checks ``active``
        subs = self._subs.get(subscription.topic, [])
        if subscription in subs:
            subs.remove(subscription)
        task = subscription.task
        if task is None or task.done():
            return
        try:
            asyncio.get_running_loop().create_task(self._retire(subscription))
        except RuntimeError:  # no running loop: nothing can drain the queue any more, so count what is lost
            subscription.dropped += subscription.queue.qsize()
            task.cancel()

    async def _retire(self, subscription: Subscription) -> None:
        await subscription.queue.join()
        if subscription.task is not None:
            subscription.task.cancel()

    def stats(self) -> list[dict[str, Any]]:
        return [
            {
                "topic": s.topic,
                "delivered": s.delivered,
                "dropped": s.dropped,
                "errors": s.error_count,
                "queued": s.queue.qsize(),
                "active": s.active,
                "healthy": s.healthy,
            }
            for s in self._all
        ]

    # ------------------------------------------------------------------ workers
    async def _worker(self, sub: Subscription) -> None:
        while True:
            event = await sub.queue.get()
            sub.space.set()
            if not sub.healthy and sub.queue.qsize() < max(1, sub.queue.maxsize // 2):
                sub.healthy = True
            try:
                result = sub.handler(event)
                if inspect.isawaitable(result):
                    await result
                sub.delivered += 1
            except asyncio.CancelledError:
                sub.dropped += 1  # cancelled mid-handler (close timed out): not delivered, so counted
                raise
            except Exception as exc:  # subscriber failures are isolated and reported, never propagated
                sub.error_count += 1
                sub.errors.append(f"{type(exc).__name__}: {exc}")
                log.exception("subscriber for %s failed", sub.topic)
            finally:
                sub.queue.task_done()

    def _ensure_worker(self, sub: Subscription) -> None:
        if sub.task is None or sub.task.done():
            task = asyncio.get_running_loop().create_task(self._worker(sub), name=f"bus:{sub.topic}")
            self._workers.add(task)
            task.add_done_callback(self._workers.discard)
            sub.task = task

    def _in_worker(self) -> bool:
        """True only inside a worker task itself (not in tasks its handler spawned)."""
        return asyncio.current_task() in self._workers

    # ------------------------------------------------------------------ publishing
    def _offer_telemetry(self, sub: Subscription, event: BaseModel) -> None:
        """Ticks never wait. A tick subscriber keeps the freshest; any other subscriber sheds the tick."""
        if sub.policy is Backpressure.DROP_OLDEST:
            if sub.queue.full():
                sub.queue.get_nowait()
                sub.queue.task_done()
                sub.dropped += 1
            sub.queue.put_nowait(event)
        elif sub.queue.full() or sub.pending:
            sub.dropped += 1  # never evict or starve a decision waiting for this queue
        else:
            sub.queue.put_nowait(event)

    def _offer_now(self, sub: Subscription, event: BaseModel, *, why_full: str) -> None:
        """Non-blocking delivery: put, or count a drop."""
        if not sub.active:
            sub.dropped += 1
        elif not sub.queue.full():
            sub.queue.put_nowait(event)
        else:
            sub.dropped += 1
            log.warning("bus: %s subscriber is full; %s dropped (%s)", sub.topic, type(event).__name__, why_full)

    async def _offer_blocking(self, sub: Subscription, event: BaseModel) -> None:
        loop = asyncio.get_running_loop()
        deadline = loop.time() + self.block_timeout_s
        while sub.active:
            sub.space.clear()
            if not sub.queue.full():
                break
            remaining = deadline - loop.time()
            if remaining <= 0:
                break
            try:
                await asyncio.wait_for(sub.space.wait(), timeout=remaining)
            except TimeoutError:
                break
        if not sub.active:
            sub.dropped += 1  # unsubscribed while we waited: counted, never stranded in a retired queue
        elif sub.queue.full():
            sub.dropped += 1
            sub.healthy = False
            log.error(
                "bus: %s subscriber blocked for %.2fs; marked unhealthy, %s dropped",
                sub.topic,
                self.block_timeout_s,
                type(event).__name__,
            )
        else:
            sub.queue.put_nowait(event)

    async def _deliver_in_turn(self, sub: Subscription, event: BaseModel) -> None:
        """Wait for this subscription's turn (FIFO), then deliver, waiting for space only while healthy."""
        async with sub.turn:
            if sub.active and sub.healthy and sub.queue.full():
                await self._offer_blocking(sub, event)
            else:
                self._offer_now(sub, event, why_full="subscriber unhealthy")

    def _start_turn(self, sub: Subscription, event: BaseModel) -> asyncio.Task[None]:
        """Reserve the subscription's next turn now (later publishes queue behind it) and deliver in a task.

        The bookkeeping runs in a done-callback, which runs even when the task is cancelled before its first
        step (R3-06): the reservation is always released, and an event that never reached the queue is
        always counted as dropped (the put itself is synchronous, so a cancelled turn delivered nothing)."""
        sub.pending += 1
        self._inflight += 1
        self._idle.clear()
        task = asyncio.ensure_future(self._deliver_in_turn(sub, event))
        self._turns.add(task)

        def settle(t: asyncio.Task[None]) -> None:
            self._turns.discard(t)
            sub.pending -= 1
            if t.cancelled() or t.exception() is not None:
                sub.dropped += 1
            self._inflight -= 1
            if self._inflight == 0:
                self._idle.set()

        task.add_done_callback(settle)
        return task

    async def publish(self, event: BaseModel) -> None:
        if self._closed:
            raise RuntimeError("bus is closed")
        self._inflight += 1
        self._idle.clear()
        try:
            targets = self._targets(event)
            in_worker = self._in_worker()
            turns = []
            for sub in targets:
                self._ensure_worker(sub)
                if _is_telemetry(event):
                    self._offer_telemetry(sub, event)
                elif in_worker:  # a worker must never wait on a queue (possibly its own)
                    if sub.pending:  # another publish is waiting: take the turn behind it, without waiting here
                        self._start_turn(sub, event)
                    else:
                        self._offer_now(sub, event, why_full="published from a handler")
                elif not sub.pending and (not sub.queue.full() or not sub.healthy):
                    self._offer_now(sub, event, why_full="subscriber unhealthy")  # nobody ahead: no wait
                else:
                    turns.append(self._start_turn(sub, event))  # reserved now: later publishes queue behind
            if turns:
                await asyncio.gather(*turns)  # each full subscriber is waited for separately, each bounded
        finally:
            self._inflight -= 1
            if self._inflight == 0:
                self._idle.set()
        await asyncio.sleep(0)  # let workers run: a tight publish loop must not starve the subscribers

    def _targets(self, event: BaseModel) -> list[Subscription]:
        subs = self._subs.get(type(event).__name__, []) + self._subs.get("*", [])
        return [s for s in subs if s.active]

    # ------------------------------------------------------------------ shutdown
    async def close(self) -> None:
        """Refuse new publishes, wait for in-flight ones, drain every queue, then stop the idle workers."""
        self._closed = True
        await self._idle.wait()
        subs = [s for s in self._all if s.task is not None and not s.task.done()]
        if subs:
            try:
                await asyncio.wait_for(asyncio.gather(*(s.queue.join() for s in subs)), timeout=self.close_timeout_s)
            except TimeoutError:
                for s in subs:
                    if s.queue.qsize():
                        s.dropped += s.queue.qsize()
                        log.error(
                            "bus close: %s subscriber still had %d queued events after %.0fs",
                            s.topic,
                            s.queue.qsize(),
                            self.close_timeout_s,
                        )
        for s in subs:
            if s.task is not None:
                s.task.cancel()  # after join() every worker is idle in queue.get(); cancelling it is safe
        await asyncio.gather(*(s.task for s in subs if s.task is not None), return_exceptions=True)
