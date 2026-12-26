"""Radar engine: async sweeps with the legacy fingerprint skip, typed alerts in a transactional outbox.

A sweep runs every enabled collector concurrently, records prices and mentions, builds one context per
watchlist symbol, re-synthesises only symbols whose content changed (or whose last signal is stale or
whose price moved by 1% or more), stores each new signal together with its alert and delivery rows in
one transaction, and publishes the events on the bus. Nothing here can place an order.
"""

from __future__ import annotations

import asyncio
import hashlib
import logging
import math
from collections.abc import Sequence
from dataclasses import dataclass, field
from datetime import datetime, timedelta

import httpx

from quantradar.core.audit import AuditVault
from quantradar.core.bus import EventBus
from quantradar.core.clock import Clock, SystemClock
from quantradar.core.config import RadarSettings
from quantradar.core.events import RadarAlertEvent, RadarSignalEvent
from quantradar.core.types import Direction
from quantradar.radar.collectors.base import (
    BaseCollector,
    CollectorContext,
    RawItem,
    RunResult,
    quote_time,
    run_collectors,
)
from quantradar.radar.context import SymbolContext, build_contexts, count_mentions
from quantradar.radar.digest import DIGEST_GUARD, build_digest, digest_guard_ok
from quantradar.radar.evaluate import PRICING_WINDOW, track_record
from quantradar.radar.sanitize import to_number
from quantradar.radar.store import RadarStore
from quantradar.radar.synthesizer.base import SignalSynthesizer
from quantradar.radar.synthesizer.rules import RuleSynthesizer
from quantradar.radar.triggers import evaluate_triggers

log = logging.getLogger(__name__)

# The audit drop copy is written after the sweep has stored its signals, with a bounded wait: a vault that fails
# or is locked by another process never costs a signal or stalls the sweep (R5-02). What could not be written is
# kept (up to DROPCOPY_BACKLOG records, oldest dropped first) and retried on the next sweep.
DROPCOPY_WAIT_S = 2.0
DROPCOPY_BACKLOG = 50_000
SKIP_STALE = timedelta(minutes=90)
SKIP_PRICE_MOVE = 0.01
PRICE_KINDS = {"price"}


def quoted_at(item: RawItem) -> datetime | None:
    """When a price item's price was quoted (its own time), if the collector says."""
    return quote_time(item.payload.get("quoted_at"))


@dataclass
class SweepReport:
    started: datetime
    finished: datetime
    signals: list[RadarSignalEvent] = field(default_factory=list)
    new_signals: int = 0
    reused: int = 0
    alerts: list[RadarAlertEvent] = field(default_factory=list)
    collectors: list[RunResult] = field(default_factory=list)
    errors: dict[str, str] = field(default_factory=dict)
    audit_pending: int = 0  # drop copies not yet in the audit vault (it failed or was busy): retried next sweep

    def summary(self) -> dict[str, object]:
        return {
            "started": self.started.isoformat(),
            "finished": self.finished.isoformat(),
            "signals": len(self.signals),
            "new_signals": self.new_signals,
            "reused": self.reused,
            "alerts": len(self.alerts),
            "errors": self.errors,
            "collectors": {r.collector: r.status for r in self.collectors},
            "audit_pending": self.audit_pending,
        }


class RadarEngine:
    def __init__(
        self,
        settings: RadarSettings,
        store: RadarStore,
        *,
        http: httpx.AsyncClient,
        collectors: Sequence[BaseCollector],
        synthesizer: SignalSynthesizer | None = None,
        clock: Clock | None = None,
        sinks: Sequence[str] = (),
        bus: EventBus | None = None,
        credentials: dict[str, str] | None = None,
        max_concurrency: int = 4,
        audit: AuditVault | None = None,
    ) -> None:
        self.settings, self.store, self.http = settings, store, http
        self.audit = audit  # every stored signal goes to the hash chain with its rationale hash (P4-11)
        self._dropcopy: list[dict[str, object]] = []  # records waiting for the vault, oldest first
        self._dropcopy_task: asyncio.Future[tuple[list[dict[str, object]], str | None]] | None = None
        self.dropcopy_failures = 0  # writes that failed (each logged); the records were kept for the next sweep
        self.dropcopy_dropped = 0  # records dropped because the backlog was full
        self.collectors = list(collectors)
        self.synthesizer: SignalSynthesizer = synthesizer or RuleSynthesizer()
        self.clock: Clock = clock or SystemClock()
        self.sinks, self.bus = list(sinks), bus
        self.credentials = dict(credentials or {})
        self.max_concurrency = max_concurrency
        store.seed_watchlist(settings.crypto, settings.equities)

    def collector_context(self, watchlist: list[tuple[str, str]] | None = None) -> CollectorContext:
        return CollectorContext(
            self.settings,
            self.http,
            watchlist or self.store.watchlist(),
            now=self.clock.now,
            credentials=self.credentials,
        )

    async def collect(
        self,
        *,
        kinds: set[str] | None = None,
        watchlist: list[tuple[str, str]] | None = None,
        persist: bool = True,
    ) -> list[RunResult]:
        """Run the collectors. ``persist=False`` (dry runs) writes nothing: no raw items, runs or prices."""
        chosen = [c for c in self.collectors if kinds is None or c.kind in kinds]
        results = await run_collectors(chosen, self.collector_context(watchlist), self.store if persist else None)
        if persist:
            of = {c.id: getattr(c, "prices", "") for c in chosen}
            for r in results:
                for it in r.items:
                    last = to_number(it.payload.get("last")) if it.kind == "price" else None
                    if it.symbol and last is not None and last > 0:
                        # with the time the price was quoted, which a delayed or after-hours quote predates the
                        # fetch by (R4-01); a price collector without quote times is taken as quoting live
                        self.store.record_price(
                            it.symbol,
                            it.fetched_at,
                            last,
                            it.collector,
                            quoted_at=quoted_at(it),
                            asset_class=of.get(it.collector, ""),
                        )
        return results

    async def _publish(self, *events: RadarSignalEvent | RadarAlertEvent) -> None:
        if self.bus is not None:
            for ev in events:
                await self.bus.publish(ev)

    async def sweep(self, *, dry_run: bool = False) -> SweepReport:
        """Collect, then synthesize. Timestamps follow knowledge (R2b-01): a context's ``as_of`` is the moment
        collection finished (every input was fetched by then), and each signal's ``ts_event``/``created_at`` is
        the moment its synthesis finished, when it first existed. Consumers act on ``ts_event``."""
        started = self.clock.now()
        watchlist = self.store.watchlist()
        results = await self.collect(watchlist=watchlist, persist=not dry_run)
        now = self.clock.now()  # information time: no input is newer than this
        items: list[RawItem] = [it for r in results for it in r.items]
        tickers = [s for _, s in watchlist]
        mentions = count_mentions(items, tickers)
        if not dry_run:
            self.store.record_mentions(mentions, now)
        contexts = build_contexts(
            items,
            watchlist,
            now,
            mentions=mentions,
            mention_avg={t: self.store.mention_avg_24h(t, now) for t in tickers},
            previous={t: self.store.latest_for_symbol(t) for t in tickers},
        )
        report = SweepReport(started=started, finished=started, collectors=results)
        jobs: list[tuple[SymbolContext, str]] = []
        for _, sym in watchlist:
            ctx = contexts[sym]
            fp = ctx.fingerprint()
            reuse = self._reusable(ctx, fp, now)
            if reuse is not None:
                report.signals.append(reuse)
                report.reused += 1
            else:
                jobs.append((ctx, fp))

        sem = asyncio.Semaphore(self.max_concurrency)

        async def run(ctx: SymbolContext) -> tuple[RadarSignalEvent, datetime]:
            async with sem:
                out = await self.synthesizer.synthesize(ctx)
            return out, self.clock.now()

        outcomes = await asyncio.gather(*(run(ctx) for ctx, _ in jobs), return_exceptions=True)
        for (ctx, fp), res in zip(jobs, outcomes, strict=True):
            if isinstance(res, BaseException):
                report.errors[ctx.symbol] = f"{type(res).__name__}: {res}"[:300]
                log.warning("synthesis failed for %s: %s", ctx.symbol, res)
                continue
            out, done = res
            out = out.model_copy(update={"ts_event": max(done, out.as_of), "ts_ingest": max(done, out.as_of)})
            alert = self._signal_alert(out, out.ts_event)
            if not dry_run:
                window = timedelta(seconds=self.settings.alert_dedupe_s)
                if not self.store.insert_signal(out, alert, self.sinks if alert else (), dedupe_window=window):
                    alert = None  # another process alerted first (the check is inside the write transaction)
                self._queue_dropcopy(out, alert)
                self.store.fingerprint_set(ctx.symbol, fp, ctx.price, out.ts_event)
                await self._publish(out, *([alert] if alert else []))
            report.signals.append(out)
            report.new_signals += 1
            if alert:
                report.alerts.append(alert)
        report.audit_pending = await self.flush_dropcopies()
        report.finished = self.clock.now()
        return report

    def _queue_dropcopy(self, sig: RadarSignalEvent, alert: RadarAlertEvent | None) -> None:
        """Queue a drop copy of a stored signal: what it said, from which inputs and which model, and a hash of
        its rationale (the thesis) and of the LLM exchange behind it, so a later edit of the row is detectable.
        It is written by ``flush_dropcopies`` once the sweep has stored everything."""
        if self.audit is None:
            return
        p = sig.provenance
        record: dict[str, object] = {
            "signal_id": sig.signal_id,
            "symbol": sig.symbol,
            "direction": sig.direction.value,
            "conviction": sig.conviction,
            "ts_event": sig.ts_event.isoformat(),
            "as_of": sig.as_of.isoformat(),
            "synthesizer": p.synthesizer,
            "model": p.model,
            "prompt_hash": p.prompt_hash,
            "response_hash": p.response_hash,
            "rationale_hash": hashlib.sha256(sig.thesis.encode()).hexdigest(),
            "content_hashes": list(p.content_hashes),
            "alert_id": alert.alert_id if alert else None,
        }
        self._dropcopy.append(record)
        overflow = len(self._dropcopy) - DROPCOPY_BACKLOG
        if overflow > 0:
            del self._dropcopy[:overflow]
            self.dropcopy_dropped += overflow
            log.error("audit drop-copy backlog full: %d oldest record(s) dropped", overflow)

    async def flush_dropcopies(self, wait_s: float = DROPCOPY_WAIT_S) -> int:
        """Write the queued drop copies to the audit vault, waiting at most ``wait_s``. A write still waiting
        for the vault (its lock held elsewhere) is left to finish in the background, and no second one starts
        until it does; records that could not be written are kept for the next call. Returns how many are
        still pending."""
        if self.audit is None:
            return 0
        running = self._dropcopy_task
        if running is not None:
            if not running.done():
                return len(self._dropcopy) + 1  # the vault is still busy with the previous batch
            self._dropcopy_task = None
            self._harvest(running)
        if not self._dropcopy:
            return 0
        batch, self._dropcopy = self._dropcopy, []
        task = asyncio.ensure_future(asyncio.to_thread(self._write_dropcopies, batch))
        done, _ = await asyncio.wait({task}, timeout=wait_s)
        if task in done:
            self._harvest(task)
            return len(self._dropcopy)
        self._dropcopy_task = task
        log.warning("the audit vault did not answer within %.1fs: %d drop copies are still pending", wait_s, len(batch))
        return len(self._dropcopy) + len(batch)

    def _write_dropcopies(self, batch: list[dict[str, object]]) -> tuple[list[dict[str, object]], str | None]:
        assert self.audit is not None
        for k, record in enumerate(batch):
            try:
                self.audit.append("radar.signal", record)
            except Exception as exc:  # the vault failed: keep this record and the rest for the next sweep
                return batch[k:], f"{type(exc).__name__}: {exc}"[:300]
        return [], None

    def _harvest(self, task: asyncio.Future[tuple[list[dict[str, object]], str | None]]) -> None:
        try:
            left, error = task.result()
        except Exception as exc:  # pragma: no cover - _write_dropcopies catches what append raises
            left, error = [], f"{type(exc).__name__}: {exc}"
        if error is not None:
            self.dropcopy_failures += 1
            log.warning("audit drop copy failed (%s): %d record(s) kept for the next sweep", error, len(left))
            self._dropcopy[:0] = left

    def _reusable(self, ctx: SymbolContext, fp: str, now: datetime) -> RadarSignalEvent | None:
        prev = ctx.previous
        stored_fp, stored_price = self.store.fingerprint_get(ctx.symbol)
        if (
            prev is not None
            and stored_fp == fp
            and now - prev.ts_event < SKIP_STALE
            and ctx.price is not None
            and stored_price
            and abs(ctx.price / stored_price - 1.0) < SKIP_PRICE_MOVE
        ):
            return prev
        return None

    def _signal_alert(self, sig: RadarSignalEvent, now: datetime) -> RadarAlertEvent | None:
        if sig.direction is Direction.NEUTRAL or sig.conviction < self.settings.alert_conviction:
            return None
        window = timedelta(seconds=self.settings.alert_dedupe_s)
        if self.store.alert_recent("signal", sig.symbol, sig.direction.value, window, now):
            return None
        return RadarAlertEvent(
            ts_event=now,
            source="radar.engine",
            kind="signal",
            signal_id=sig.signal_id,
            symbol=sig.symbol,
            direction=sig.direction,
            conviction=sig.conviction,
            horizon=sig.horizon,
            levels=sig.levels,
            thesis=sig.thesis,
            provenance=sig.provenance,
            as_of=sig.as_of,
            track_record=track_record(self.store, symbol=sig.symbol),
            causation_id=sig.event_id,
            correlation_id=sig.signal_id,
        )

    async def check_triggers(self) -> list[RadarAlertEvent]:
        """Record a fresh quote for every watchlist symbol, then fire each open signal's first STOP/TARGET
        crossing. Quotes are recorded whether or not a symbol has an alerted signal: the evaluator scores every
        signal from them, and coverage that followed the alerts would select signals by their outcome (R3-01).
        A symbol that left the watchlist is still priced until every recent signal on it can be evaluated (R4-02).
        A price quoted before a signal existed never fires its levels (R4-01)."""
        now = self.clock.now()
        open_signals = self.store.open_directional_signals(now, max_age=timedelta(days=14))
        recent = self.store.symbols_signalled_since(now - PRICING_WINDOW)
        wanted = sorted(
            set(self.store.watchlist()) | {(s.asset_class.value, s.symbol) for s in open_signals} | set(recent)
        )
        if not wanted:
            return []
        results = await self.collect(kinds=PRICE_KINDS, watchlist=wanted)
        if not open_signals:
            return []
        prices: dict[str, float] = {}
        observed: dict[str, datetime] = {}
        quoted: dict[str, datetime] = {}
        for r in results:
            for it in r.items:
                last = it.payload.get("last")
                if it.symbol and isinstance(last, int | float) and math.isfinite(last) and last > 0:
                    prices[it.symbol], observed[it.symbol] = float(last), it.fetched_at
                    quoted[it.symbol] = quoted_at(it) or it.fetched_at
        # a crossing is known when the price that crossed was fetched; the alert exists from detection on
        alerts = evaluate_triggers(
            self.store,
            open_signals,
            prices,
            self.clock.now(),
            sinks=self.sinks,
            observed_at=observed,
            quoted_at=quoted,
        )
        await self._publish(*alerts)
        return alerts

    async def run_digest(self, *, force: bool = False) -> RadarAlertEvent | None:
        now = self.clock.now()
        if not force and not digest_guard_ok(self.store, now):
            return None
        watchlist = self.store.watchlist()
        results = await self.collect(kinds={"price", "ohlc", "macro", "prediction"}, watchlist=watchlist)
        items = [it for r in results for it in r.items]
        alert = build_digest(self.store, items, watchlist, now, tz_name=self.settings.digest_timezone)
        if force:
            self.store.insert_alert(alert, self.sinks)
        elif not self.store.insert_alert_unless_recent(alert, self.sinks, now - DIGEST_GUARD):
            return None  # another process sent today's digest while this one was collecting (R2b-15)
        await self._publish(alert)
        return alert
