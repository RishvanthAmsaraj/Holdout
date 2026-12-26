"""Daily digest with an explicit timezone (R5: the legacy digest fired at 09:00 in whatever zone the host used).

The digest is a typed alert with ``sections``; sinks render it. It carries no sizing; the strongest
signals section quotes the first 120 characters of each signal's (sanitised) thesis, which may be LLM text.
"""

from __future__ import annotations

from collections.abc import Sequence
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

from quantradar.core.events import RadarAlertEvent
from quantradar.core.types import Direction
from quantradar.radar.collectors.base import RawItem
from quantradar.radar.collectors.sentiment_indices import fng_label
from quantradar.radar.context import build_contexts
from quantradar.radar.sanitize import to_number
from quantradar.radar.store import RadarStore

DIGEST_GUARD = timedelta(hours=20)


def next_digest_at(now: datetime, hour: int, tz_name: str) -> datetime:
    """The next ``hour``:00 wall-clock time in ``tz_name`` strictly after ``now`` (DST-correct), as UTC."""
    tz = ZoneInfo(tz_name)
    local = now.astimezone(tz)
    candidate = local.replace(hour=hour, minute=0, second=0, microsecond=0)
    if candidate <= local:
        candidate = (candidate + timedelta(days=1)).replace(hour=hour)
    return candidate.astimezone(ZoneInfo("UTC"))


def digest_guard_ok(store: RadarStore, now: datetime) -> bool:
    return store.alerts_for_kind_since("digest", now - DIGEST_GUARD) == 0


def build_digest(
    store: RadarStore, items: Sequence[RawItem], watchlist: list[tuple[str, str]], now: datetime, *, tz_name: str
) -> RadarAlertEvent:
    tz = ZoneInfo(tz_name)
    contexts = build_contexts(list(items), watchlist, now)
    movers = sorted(
        ((s, c.change_24h_pct) for s, c in contexts.items() if c.change_24h_pct is not None),
        key=lambda kv: -float(kv[1] or 0.0),
    )
    sections: dict[str, list[str]] = {
        "meta": [f"local_time: {now.astimezone(tz).strftime('%Y-%m-%d %H:%M %Z')}", f"timezone: {tz_name}"],
        "watchlist_24h": [f"{s}: {chg:+.1f}%" for s, chg in movers] or ["no price data"],
    }
    market = []
    fng = next((i.payload for i in items if i.kind == "macro" and i.payload.get("index") == "fear_greed"), None)
    fg = to_number((fng or {}).get("value"))
    if fg is not None:  # the label comes from the number, never from the source's text (R2b-03)
        market.append(f"Crypto Fear & Greed: {fg:.0f}/100 ({fng_label(fg) or 'n/a'})")
    glob = next((i.payload for i in items if i.kind == "macro" and i.payload.get("index") == "crypto_global"), None)
    mcap = to_number((glob or {}).get("mcap_24h_pct"))
    if mcap is not None:  # a malformed upstream number is skipped, never fatal (R2b-05)
        dom = to_number((glob or {}).get("btc_dominance"))
        market.append(
            f"Global crypto market cap 24h: {mcap:+.2f}%" + (f" | BTC dominance {dom:.1f}%" if dom is not None else "")
        )
    if market:
        sections["market"] = market
    poly = [i.payload for i in items if i.kind == "prediction"]
    if poly:
        sections["prediction_markets"] = [
            f"{str(p.get('title', ''))[:200]} (24h volume {to_number(p.get('volume24hr'))})" for p in poly[:3]
        ]
    since = now - timedelta(hours=24)
    recent = [s for s in store.query_signals(since=since, limit=200) if s.direction is not Direction.NEUTRAL]
    recent.sort(key=lambda s: -s.conviction)
    sections["strongest_signals_24h"] = [
        f"{s.symbol} {s.direction.value} {s.conviction:.0%}: {s.thesis[:120]}" for s in recent[:3]
    ] or ["none with a direction; the radar sees a quiet market"]
    return RadarAlertEvent(
        ts_event=now,
        source="radar.digest",
        kind="digest",
        sections=sections,
        as_of=now,
        thesis=f"Daily radar digest for {now.astimezone(tz).date().isoformat()} ({tz_name})",
    )
