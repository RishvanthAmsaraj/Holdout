"""Outbox dispatcher: delivers queued alerts to their sinks with per-sink status, retries and backoff.

Alert and delivery rows are written in the signal's own transaction (see ``RadarStore.insert_signal``),
so an alert can never be lost between "decided" and "queued". Delivery is at-least-once: a crash after a
send but before ``mark_delivered`` re-sends the same ``alert_id``, which receivers use to deduplicate.
"""

from __future__ import annotations

import asyncio
import logging
import math
import os
import socket
import uuid
from collections.abc import Mapping
from dataclasses import dataclass, field
from datetime import datetime, timedelta

from quantradar.core.clock import Clock, SystemClock
from quantradar.radar.sinks.base import Sink, SinkError
from quantradar.radar.store import RadarStore

log = logging.getLogger(__name__)


@dataclass
class DispatchReport:
    delivered: list[tuple[str, str]] = field(default_factory=list)
    retrying: list[tuple[str, str]] = field(default_factory=list)
    dead: list[tuple[str, str]] = field(default_factory=list)


class Dispatcher:
    def __init__(
        self,
        store: RadarStore,
        sinks: Mapping[str, Sink],
        *,
        clock: Clock | None = None,
        max_attempts: int = 8,
        base_backoff_s: float = 30.0,
        max_backoff_s: float = 3600.0,
        lease_s: float = 300.0,
        batch_per_sink: int = 10,
    ) -> None:
        self.store, self.sinks = store, dict(sinks)
        self.clock: Clock = clock or SystemClock()
        self.max_attempts, self.base_backoff_s, self.max_backoff_s = max_attempts, base_backoff_s, max_backoff_s
        # A lease marks this dispatcher's rows. It is renewed (and ownership re-checked) right before each send,
        # and every sink times out well within it, so no other dispatcher can take a row while it is in flight.
        self.owner, self.lease_s = f"{socket.gethostname()}:{os.getpid()}:{uuid.uuid4().hex[:8]}", lease_s
        self.batch_per_sink = batch_per_sink

    def backoff(self, attempts: int, retry_after_s: float | None = None) -> timedelta:
        """Exponential backoff, at least the server's ``retry_after``, never more than ``max_backoff_s``
        (a hostile or broken server cannot park a delivery for years or crash the cycle)."""
        delay = min(self.max_backoff_s, self.base_backoff_s * 2 ** min(attempts, 30))
        after = retry_after_s if retry_after_s is not None and math.isfinite(retry_after_s) else 0.0
        return timedelta(seconds=min(self.max_backoff_s, max(delay, after, 0.0)))

    async def dispatch_once(self, limit: int = 100) -> DispatchReport:
        """One cycle. Each sink claims a small batch of its own due rows and the sinks run concurrently, so a
        slow sink never delays another sink's alerts (R2b-06). Only rows for the sinks this dispatcher has are
        touched: a CLI run with a partial environment leaves another process's deliveries alone."""
        report = DispatchReport()
        per_sink = max(1, min(self.batch_per_sink, limit))
        await asyncio.gather(*(self._drain(name, per_sink, report) for name in self.sinks))
        return report

    async def _drain(self, sink_name: str, limit: int, report: DispatchReport) -> None:
        now = self.clock.now()
        claimed = self.store.claim_deliveries(
            now, owner=self.owner, sinks=[sink_name], limit=limit, lease_s=self.lease_s
        )
        for alert_id, name, attempts in claimed:
            key = (alert_id, name)
            try:
                if attempts >= self.max_attempts:  # reclaimed after crashes: the send itself may be what kills us
                    self.store.mark_failed(alert_id, name, "too many attempts", None, owner=self.owner)
                    report.dead.append(key)
                    continue
                if not self.store.renew_lease(alert_id, name, self.owner, self.clock.now(), self.lease_s):
                    log.warning("lease on %s to %s was lost before sending; skipped", alert_id, name)
                    continue
                await self._deliver(alert_id, name, attempts, self.clock.now(), report)
            except Exception:  # one bad row must never stop the cycle for every other alert and sink
                log.exception("delivery bookkeeping for %s to %s failed", alert_id, name)
                report.retrying.append(key)

    async def _deliver(
        self, alert_id: str, sink_name: str, attempts: int, now: datetime, report: DispatchReport
    ) -> None:
        key = (alert_id, sink_name)
        sink = self.sinks[sink_name]
        alert = self.store.get_alert(alert_id)
        if alert is None:
            self.store.mark_failed(alert_id, sink_name, "alert row is missing", None, owner=self.owner)
            report.dead.append(key)
            return
        try:
            # A total deadline well inside the lease: httpx's timeout bounds each read, not the request, so a
            # receiver trickling its reply could otherwise hold a send past the lease while another dispatcher
            # sends the same row (R3-05). A timed-out send is retried like any other failure.
            await asyncio.wait_for(sink.send(alert), timeout=self.lease_s / 2)
        except TimeoutError:
            exc: Exception = SinkError(f"send exceeded {self.lease_s / 2:.0f}s", retryable=True)
            self._failed(alert_id, sink_name, attempts, now, exc, report)
            return
        except Exception as exc:
            self._failed(alert_id, sink_name, attempts, now, exc, report)
            return
        if self.store.mark_delivered(alert_id, sink_name, self.clock.now(), owner=self.owner):
            report.delivered.append(key)
        else:  # the lease expired mid-send and another dispatcher took the row: the receiver dedupes by alert_id
            log.warning("delivery of %s to %s settled by another dispatcher", alert_id, sink_name)

    def _failed(
        self, alert_id: str, sink_name: str, attempts: int, now: datetime, exc: Exception, report: DispatchReport
    ) -> None:
        key = (alert_id, sink_name)
        retryable = exc.retryable if isinstance(exc, SinkError) else True
        after = exc.retry_after_s if isinstance(exc, SinkError) else None
        if retryable and attempts + 1 < self.max_attempts:
            self.store.mark_failed(alert_id, sink_name, str(exc), now + self.backoff(attempts, after), owner=self.owner)
            report.retrying.append(key)
        else:
            self.store.mark_failed(alert_id, sink_name, str(exc), None, owner=self.owner)
            report.dead.append(key)
        log.warning("delivery of %s to %s failed: %s", alert_id, sink_name, exc)
