"""Forward-return evaluation of directional signals (the radar's evidence engine), net of round-trip costs.

Prices come from recorded snapshots only, and each snapshot carries the time its price was quoted (a delayed
or after-hours quote predates its fetch), so an evaluation never uses a price that was not on the market after
the signal existed (R4-01):

- the entry is the first price quoted at or after the signal's ``ts_event`` (never the entry level a model
  proposed, which could flatter the record, and never a quote from before, however late it was fetched). An
  equity signal produced while the market is closed waits for the next session's first quote (up to
  ``EQUITY_ENTRY_WAIT``), so it is never credited with the overnight gap; a crypto signal must find one within
  the tolerance;
- the exit for horizon h is the first price quoted at or after entry + h, within the tolerance: the signal is
  held for h of real time from when it could be entered. A horizon that ends while the market is closed has no
  exit price and is recorded as unscored.

Every directional signal is settled once its windows have passed: scored, or recorded as unscored with the
reason. Nothing is skipped silently and no row cap applies (R4-03), so being scored never depends on what
happened after the signal. The track record also reports the Probabilistic Sharpe Ratio of the net returns
(probability that their true Sharpe is above zero).
"""

from __future__ import annotations

import logging
from dataclasses import dataclass
from datetime import datetime, timedelta

from quantradar.core.clock import utcnow
from quantradar.core.events import RadarSignalEvent, TrackRecord
from quantradar.core.types import AssetClass, Direction
from quantradar.quant.audit.stats import psr_of
from quantradar.radar.store import RadarStore

HORIZONS_S = (3600, 6 * 3600, 24 * 3600)
ROUND_TRIP_COST = {AssetClass.CRYPTO: 0.006, AssetClass.EQUITY: 0.001}  # fees + spread buffer
# Prices are recorded for every watchlist symbol on every trigger cycle (300 s by default), so the first price
# after a signal or a horizon arrives within one cycle plus collection time. The window must cover that, or
# whether a signal is scored would depend on timing (R3-01).
MIN_TOLERANCE = timedelta(minutes=15)
# An equity signal from a closed market is entered at the next session's first quote: a weekend plus a holiday.
EQUITY_ENTRY_WAIT = timedelta(days=4)
# How long after its quote time a price may still be recorded (Stooq delays quotes ~15 minutes): a missing
# price is only declared missing once this has passed, so a late quote is never raced.
FETCH_LAG = timedelta(minutes=30)
# How long a symbol keeps being priced after a signal on it (R4-02): the longest wait for an entry, the longest
# horizon, and margin for the tolerance and the fetch lag.
PRICING_WINDOW = EQUITY_ENTRY_WAIT + timedelta(seconds=max(HORIZONS_S)) + timedelta(hours=2)

log = logging.getLogger("quantradar.radar.evaluate")


def tolerance_for(trigger_interval_s: int) -> timedelta:
    return max(MIN_TOLERANCE, timedelta(seconds=2 * trigger_interval_s))


def entry_wait(asset_class: AssetClass, tolerance: timedelta) -> timedelta:
    """How long after a signal its entry price may be quoted: the next session for equities."""
    return max(EQUITY_ENTRY_WAIT, tolerance) if asset_class is AssetClass.EQUITY else tolerance


@dataclass(frozen=True)
class EvalSummary:
    horizon_s: int
    n: int
    hit_rate: float | None
    hit_rate_net: float | None
    mean_net_ret: float | None
    n_unscored: int = 0


def evaluate_signals(
    store: RadarStore, now: datetime | None = None, *, tolerance: timedelta = MIN_TOLERANCE
) -> list[EvalSummary]:
    """Settle every directional signal whose windows have passed: scored from recorded quotes, or recorded as
    unscored when no price was quoted in a window. Only quotes recorded by ``now`` count. Nothing is skipped
    silently, so being scored never depends on what happened after the signal (a later alert or a STOP/TARGET,
    R3-01), and every unsettled signal is visited whatever their number (R4-03)."""
    now = now or utcnow()
    for page in store.unsettled_signals(HORIZONS_S, now - timedelta(seconds=min(HORIZONS_S))):
        with store.batch():  # one connection and one commit per page
            for sig, settled in page:
                try:
                    _settle(store, sig, settled, now, tolerance)
                except Exception as exc:  # one signal that cannot be scored never stops the others (R5-04)
                    log.warning("could not evaluate signal %s: %s: %s", sig.signal_id, type(exc).__name__, exc)
                    for h in HORIZONS_S:
                        if h not in settled and sig.ts_event + timedelta(seconds=h) + tolerance <= now:
                            store.upsert_unscored(sig.signal_id, h, f"evaluation error: {type(exc).__name__}", now)
    return [summarize(store, h) for h in HORIZONS_S]


def _settle(
    store: RadarStore, sig: RadarSignalEvent, settled: frozenset[int], now: datetime, tolerance: timedelta
) -> None:
    pending = [h for h in HORIZONS_S if h not in settled]
    wait = entry_wait(sig.asset_class, tolerance)
    entry = store.first_quote(sig.symbol, sig.ts_event, sig.ts_event + wait, known_by=now)
    if entry is None:
        if now < sig.ts_event + wait + FETCH_LAG:
            return  # the market may still open: not yet decidable
        for h in pending:
            if sig.ts_event + timedelta(seconds=h) + tolerance <= now:
                store.upsert_unscored(sig.signal_id, h, "no entry price", now)
        return
    entered_at, entry_price = entry
    sign = 1.0 if sig.direction is Direction.LONG else -1.0
    for h in pending:
        start = entered_at + timedelta(seconds=h)
        if start > now:
            continue
        exit_ = store.first_quote(sig.symbol, start, start + tolerance, known_by=now)
        if exit_ is None:
            if now >= start + tolerance + FETCH_LAG:
                store.upsert_unscored(sig.signal_id, h, "no exit price", now)
            continue
        ret = sign * (exit_[1] / entry_price - 1.0)
        store.upsert_evaluation(
            sig.signal_id, h, entry_price, exit_[1], ret, ret - ROUND_TRIP_COST[sig.asset_class], now
        )


def summarize(store: RadarStore, horizon_s: int, symbol: str | None = None) -> EvalSummary:
    rows = [r for r in store.evaluations(horizon_s) if symbol is None or r["symbol"] == symbol]
    missing = sum(1 for r in store.unscored(horizon_s) if symbol is None or r["symbol"] == symbol)
    if not rows:
        return EvalSummary(horizon_s, 0, None, None, None, missing)
    n = len(rows)
    return EvalSummary(
        horizon_s,
        n,
        sum(r["ret"] > 0 for r in rows) / n,
        sum(r["net_ret"] > 0 for r in rows) / n,
        sum(r["net_ret"] for r in rows) / n,
        missing,
    )


def track_record(store: RadarStore, *, symbol: str | None = None, horizon_s: int = 24 * 3600) -> TrackRecord:
    s = summarize(store, horizon_s, symbol)
    rows = [r for r in store.evaluations(horizon_s) if symbol is None or r["symbol"] == symbol]
    probability = psr_of([float(r["net_ret"]) for r in rows]) if len(rows) >= 3 else None
    return TrackRecord(
        n=s.n, n_unscored=s.n_unscored, hit_rate_net=s.hit_rate_net, psr=probability, horizon=f"{horizon_s // 3600}h"
    )
