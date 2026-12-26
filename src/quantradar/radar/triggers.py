"""Stop/target watcher.

Fixes the legacy watcher (RP1): it looked at only the 10 newest signals of any symbol, so with a 16-symbol
watchlist most open signals were never checked, and superseded signals could still fire. Here every
directional signal that is still the newest for its symbol and inside its own horizon is checked, and a
signal is closed by its first STOP or TARGET event (one terminal alert per signal, written atomically).
"""

from __future__ import annotations

import math
import re
from collections.abc import Mapping, Sequence
from datetime import datetime, timedelta
from typing import Literal

from quantradar.core.events import RadarAlertEvent, RadarSignalEvent, TriggerInfo
from quantradar.core.types import Direction
from quantradar.radar.store import RadarStore

DEFAULT_HORIZON = timedelta(days=3)
MAX_HORIZON = timedelta(days=14)
_UNIT_SECONDS = (
    ("week", 604800),
    ("wk", 604800),
    ("w", 604800),
    ("day", 86400),
    ("d", 86400),
    ("hour", 3600),
    ("hr", 3600),
    ("h", 3600),
    ("min", 60),
)
_HORIZON_RE = re.compile(r"(\d+(?:\.\d+)?)(?:\s*(?:-|to)\s*(\d+(?:\.\d+)?))?\s*([a-z]+)")


def canonical_horizon(text: str | None) -> str:
    """A model's free-text hold window as canonical text ("2 hours", "3 days", "2 weeks") or "n/a".

    Model output never passes through as-is: only the parsed number and unit survive, so a steered model
    cannot put hidden or visible instructions into a structured field."""
    m = _HORIZON_RE.search(str(text or "").lower())
    if not m:
        return "n/a"
    word = m.group(3)
    unit = next((prefix for prefix, _ in _UNIT_SECONDS if word.startswith(prefix)), None)
    if unit is None:
        return "n/a"
    hours = horizon_delta(text).total_seconds() / 3600.0
    if hours < 48:
        return f"{hours:g} hours"
    if hours < 24 * 14:
        return f"{hours / 24:g} days"
    return f"{hours / (24 * 7):g} weeks"


def horizon_delta(horizon: str | None) -> timedelta:
    """Upper bound of a horizon like ``"1-3 days"`` or ``"2 hours"``; unknown text gives the 3-day default."""
    m = _HORIZON_RE.search((horizon or "").lower())
    if not m:
        return DEFAULT_HORIZON
    word = m.group(3)
    seconds = next((sec for prefix, sec in _UNIT_SECONDS if word.startswith(prefix)), None)
    if seconds is None:
        return DEFAULT_HORIZON
    amount = float(m.group(2) or m.group(1))
    if not math.isfinite(amount) or amount * seconds >= MAX_HORIZON.total_seconds():
        return MAX_HORIZON  # clamp before building the timedelta: huge numbers would overflow (R2b-07)
    return timedelta(seconds=amount * seconds)


def crossed(signal: RadarSignalEvent, price: float) -> Literal["STOP", "TARGET"] | None:
    stop, target = signal.levels.stop, signal.levels.target
    if signal.direction is Direction.LONG:
        if stop is not None and price <= stop:
            return "STOP"
        if target is not None and price >= target:
            return "TARGET"
    elif signal.direction is Direction.SHORT:
        if stop is not None and price >= stop:
            return "STOP"
        if target is not None and price <= target:
            return "TARGET"
    return None


def evaluate_triggers(
    store: RadarStore,
    open_signals: Sequence[RadarSignalEvent],
    prices: dict[str, float],
    now: datetime,
    *,
    sinks: Sequence[str] = (),
    observed_at: Mapping[str, datetime] | None = None,
    quoted_at: Mapping[str, datetime] | None = None,
) -> list[RadarAlertEvent]:
    """``now`` is when the crossing was detected (the alert's ``ts_event``); ``observed_at[symbol]`` is when
    the crossing price was fetched (``crossed_at`` and the alert's ``as_of``), never earlier. ``quoted_at[symbol]``
    is when that price was quoted: a price quoted before the signal existed (an after-hours or delayed quote)
    is what the signal already knew, so it never fires the signal's levels (R4-01)."""
    alerts = []
    for sig in open_signals:
        if now - sig.ts_event > horizon_delta(sig.horizon):
            continue
        price = prices.get(sig.symbol)
        if price is None:
            continue
        quoted = (quoted_at or {}).get(sig.symbol)
        if quoted is not None and quoted < sig.ts_event:
            continue
        hit = crossed(sig, price)
        if hit is None:
            continue
        level = sig.levels.stop if hit == "STOP" else sig.levels.target
        assert level is not None  # crossed() only reports levels that exist
        seen = (observed_at or {}).get(sig.symbol, now)
        alert = RadarAlertEvent(
            ts_event=now,
            source="radar.triggers",
            kind="trigger",
            signal_id=sig.signal_id,
            symbol=sig.symbol,
            direction=sig.direction,
            conviction=sig.conviction,
            horizon=sig.horizon,
            levels=sig.levels,
            thesis=f"Price {price:g} crossed the {hit.lower()} {level:g} of a {sig.direction.value} signal.",
            trigger=TriggerInfo(
                signal_id=sig.signal_id, trigger=hit, level=level, observed_price=price, crossed_at=seen
            ),
            provenance=sig.provenance,
            as_of=seen,
            causation_id=sig.event_id,
            correlation_id=sig.signal_id,
        )
        if store.insert_trigger_alert(alert, sinks):
            alerts.append(alert)
    return alerts
