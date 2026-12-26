"""Collector plugin contract, registry discovery and a fail-loud concurrent runner.

A collector fetches public data and returns ``RawItem``s whose text fields are already sanitised.
Parsing lives in pure module-level functions so it can be tested (and compared with the legacy code)
offline. Every run writes a ``collector_runs`` row: failures are recorded, never silently swallowed.
"""

from __future__ import annotations

import asyncio
import functools
import hashlib
import importlib
import json
import logging
import re
import time
from abc import ABC, abstractmethod
from collections.abc import Awaitable, Callable, Iterable, Sequence
from dataclasses import dataclass, field
from datetime import UTC, datetime
from importlib.metadata import entry_points
from typing import Any, ClassVar

import httpx

from quantradar.core.clock import ensure_utc, utcnow
from quantradar.core.config import RadarSettings
from quantradar.core.logging import mask_urls_on, secret_url_hosts
from quantradar.radar.sanitize import sanitize_fields

log = logging.getLogger(__name__)

USER_AGENT = {"User-Agent": "quantradar/0.1 (self-hosted research tool)"}


@dataclass(frozen=True)
class RawItem:
    collector: str
    kind: str  # price | ohlc | news | social | social_comment | congress | macro | insider | holdings | prediction
    symbol: str | None
    payload: dict[str, Any]
    fetched_at: datetime
    knowledge_ts: datetime
    published_at: datetime | None = None
    injection_flags: tuple[str, ...] = ()

    @property
    def content_hash(self) -> str:
        body = json.dumps(
            {"c": self.collector, "k": self.kind, "s": self.symbol, "p": self.payload},
            sort_keys=True,
            default=str,
            separators=(",", ":"),
        )
        return hashlib.sha256(body.encode()).hexdigest()


def third_party_ts(value: datetime | None) -> datetime | None:
    """Third-party timestamps without an offset are taken as UTC (RFC 2822 ``-0000`` semantics)."""
    if value is None:
        return None
    return ensure_utc(value if value.tzinfo is not None else value.replace(tzinfo=UTC))


QUOTE_NUMBERS = (
    "last",
    "open_24h",
    "high_24h",
    "low_24h",
    "volume_24h",
    "volume",
)  # declared numeric: a bad quote becomes None, never a crash


def make_item(
    collector: str,
    kind: str,
    symbol: str | None,
    payload: dict[str, Any],
    *,
    fetched_at: datetime,
    text_fields: dict[str, int] | None = None,
    published_at: datetime | None = None,
    numeric_fields: tuple[str, ...] = (),
) -> RawItem:
    """Sanitise every string of ``payload`` (``text_fields`` set per-field caps) and coerce ``numeric_fields``
    to finite floats; knowledge time is the publication time unless that is in the future (then fetch)."""
    clean = sanitize_fields(payload, text_fields or {}, numeric_fields)
    fetched = ensure_utc(fetched_at)
    published = third_party_ts(published_at)
    known = published if published is not None and published <= fetched else fetched
    return RawItem(collector, kind, symbol, clean.data, fetched, known, published, tuple(clean.flags))


@dataclass
class CollectorContext:
    settings: RadarSettings
    http: httpx.AsyncClient
    watchlist: list[tuple[str, str]]  # (asset_class, symbol)
    now: Callable[[], datetime] = utcnow
    credentials: dict[str, str] = field(default_factory=dict)

    def symbols(self, asset_class: str) -> list[str]:
        return [s for a, s in self.watchlist if a == asset_class]


class AsyncTokenBucket:
    """Token bucket for one event loop: ``rate`` requests per ``per`` seconds with a burst of ``burst``.

    Lock-free by construction: each caller reserves a token synchronously (no await between refill and
    reservation) and then sleeps off any debt, so concurrent callers are spaced correctly.
    """

    def __init__(
        self,
        rate: float,
        per: float = 1.0,
        burst: int | None = None,
        *,
        clock: Callable[[], float] = time.monotonic,
        sleep: Callable[[float], Awaitable[Any]] = asyncio.sleep,
    ) -> None:
        if rate <= 0 or per <= 0:
            raise ValueError("rate and per must be positive")
        self.capacity = float(burst if burst is not None else max(1, int(rate)))
        self.fill_rate = rate / per
        self.tokens = self.capacity
        self._clock, self._sleep = clock, sleep
        self._updated = clock()

    def _refill(self) -> None:
        now = self._clock()
        self.tokens = min(self.capacity, self.tokens + (now - self._updated) * self.fill_rate)
        self._updated = now

    async def acquire(self) -> float:
        """Take one token; returns the seconds waited."""
        self._refill()
        self.tokens -= 1.0
        wait = -self.tokens / self.fill_rate if self.tokens < 0 else 0.0
        if wait > 0:
            await self._sleep(wait)
        return wait


class BaseCollector(ABC):
    id: ClassVar[str]
    kind: ClassVar[str]
    version: ClassVar[str] = "1"
    ttl_s: ClassVar[int] = 600
    requires: ClassVar[tuple[str, ...]] = ()  # credential names, e.g. ("alpaca_api_key", "alpaca_secret_key")
    enabled_by_default: ClassVar[bool] = True
    terms_note: ClassVar[str] = ""
    rate_limit: ClassVar[tuple[float, float]] = (4.0, 1.0)  # requests per seconds (token bucket)
    uses_ctx_http: ClassVar[bool] = True  # False: talks to the network through its own client (not offline-safe)
    prices: ClassVar[str] = ""  # a price collector's kind of asset, "crypto" or "equity" ("": both, or unknown)

    def __init__(self, bucket: AsyncTokenBucket | None = None) -> None:
        self.bucket = bucket or AsyncTokenBucket(*self.rate_limit)
        self._cache: dict[str, tuple[float, httpx.Response]] = {}

    async def get_json(self, ctx: CollectorContext, url: str, **kwargs: Any) -> Any:
        resp = await self.get(ctx, url, **kwargs)
        return resp.json()

    async def get_json_at(self, ctx: CollectorContext, url: str, **kwargs: Any) -> tuple[Any, datetime]:
        """The parsed body and when it was actually fetched: a cached response keeps its own time, so its
        items are not re-stamped as fresh (N5)."""
        resp = await self.get(ctx, url, **kwargs)
        return resp.json(), resp.extensions.get("qr_fetched_at") or ctx.now()

    async def get(self, ctx: CollectorContext, url: str, **kwargs: Any) -> httpx.Response:
        """Rate-limited GET with a per-collector TTL cache on the radar's clock. HTTP errors raise; the runner
        records them."""
        key = url + json.dumps(kwargs.get("params", {}), sort_keys=True, default=str)
        now = ctx.now().timestamp()
        hit = self._cache.get(key) if self.ttl_s > 0 else None
        if hit and hit[0] > now:
            return hit[1]
        await self.bucket.acquire()
        headers = {**USER_AGENT, **kwargs.pop("headers", {})}
        resp = await ctx.http.get(url, headers=headers, **kwargs)
        resp.raise_for_status()
        resp.extensions["qr_fetched_at"] = ctx.now()
        if self.ttl_s > 0:
            self._cache[key] = (now + self.ttl_s, resp)
        return resp

    @abstractmethod
    async def fetch(self, ctx: CollectorContext) -> list[RawItem]: ...

    def available(self, ctx: CollectorContext) -> bool:
        return all(ctx.credentials.get(name) for name in self.requires)


# In-repo registry; must match the ``quantradar.collectors`` entry points in pyproject.toml (a test checks).
BUILTIN_COLLECTORS: dict[str, str] = {
    "kraken_ticker": "quantradar.radar.collectors.kraken:KrakenTickerCollector",
    "kraken_ohlc": "quantradar.radar.collectors.kraken:KrakenOHLCCollector",
    "congress": "quantradar.radar.collectors.congress:CongressCollector",
    "gnews": "quantradar.radar.collectors.gnews:GoogleNewsCollector",
    "reddit_posts": "quantradar.radar.collectors.arctic_shift:RedditPostsCollector",
    "reddit_comments": "quantradar.radar.collectors.arctic_shift:RedditCommentsCollector",
    "alpaca_bars": "quantradar.radar.collectors.alpaca_data:AlpacaBarsCollector",
    "alpaca_snapshot": "quantradar.radar.collectors.alpaca_data:AlpacaSnapshotCollector",
    "fear_greed": "quantradar.radar.collectors.sentiment_indices:FearGreedCollector",
    "coingecko_global": "quantradar.radar.collectors.sentiment_indices:CoinGeckoGlobalCollector",
    "polymarket": "quantradar.radar.collectors.polymarket:PolymarketCollector",
    "edgar_insider": "quantradar.radar.collectors.edgar_insider:EdgarInsiderCollector",
    "edgar_13f": "quantradar.radar.collectors.edgar_insider:Edgar13FCollector",
    "edgar_facts": "quantradar.radar.collectors.edgar_facts:EdgarFactsCollector",
    "rss": "quantradar.radar.collectors.rss:RSSCollector",
    "stooq_quote": "quantradar.radar.collectors.stooq:StooqQuoteCollector",
    "stocktwits": "quantradar.radar.collectors.optional:StockTwitsCollector",
    "google_trends": "quantradar.radar.collectors.optional:GoogleTrendsCollector",
}
_REGISTERED: dict[str, type[BaseCollector]] = {}


def register_collector(cls: type[BaseCollector]) -> type[BaseCollector]:
    """Register a collector class programmatically (usable as a decorator)."""
    if not (isinstance(cls, type) and issubclass(cls, BaseCollector)):
        raise TypeError(f"{cls!r} is not a BaseCollector subclass")
    _REGISTERED[cls.id] = cls
    return cls


def _load(target: str) -> Any:
    module, _, attr = target.partition(":")
    return getattr(importlib.import_module(module), attr)


def builtin_collectors() -> dict[str, type[BaseCollector]]:
    """In-repo collectors, then ``quantradar.collectors`` entry points (third-party plugins), then registered ones."""
    found: dict[str, type[BaseCollector]] = {}
    sources: list[tuple[str, Callable[[], Any]]] = [
        (name, functools.partial(_load, target)) for name, target in BUILTIN_COLLECTORS.items()
    ]
    sources += [(ep.name, ep.load) for ep in entry_points(group="quantradar.collectors")]
    for name, loader in sources:
        try:
            cls = loader()
        except Exception:  # a broken third-party plugin must not take the radar down
            log.exception("collector plugin %s failed to load", name)
            continue
        if isinstance(cls, type) and issubclass(cls, BaseCollector):
            found[cls.id] = cls
    found.update(_REGISTERED)
    return found


def select_collectors(
    settings: RadarSettings,
    available: dict[str, type[BaseCollector]] | None = None,
) -> list[BaseCollector]:
    """``enabled_collectors=None`` selects the defaults; an explicit list selects exactly those ids."""
    available = available if available is not None else builtin_collectors()
    names = settings.enabled_collectors
    if names is not None:
        unknown = sorted(set(names) - set(available))
        if unknown:
            raise ValueError(f"unknown collector ids {unknown}; available: {sorted(available)}")
    chosen = [
        cls
        for cid, cls in sorted(available.items())
        if (names is None and cls.enabled_by_default) or (names is not None and cid in names)
    ]
    return [cls() for cls in chosen]


@dataclass
class RunResult:
    collector: str
    status: str
    items: list[RawItem]
    new_items: int
    error: str | None
    started: datetime
    finished: datetime
    latency_ms: float = 0.0


class PartialFetch(Exception):
    """A fetch that got some items and failed for others: the items are kept and the run is recorded as
    ``partial`` with the error. A source answering with something other than data is an error, never "no data"
    (review N7). Without any item the run is an error like any other."""

    def __init__(self, items: list[RawItem], message: str) -> None:
        super().__init__(message)
        self.items = items


def quote_time(value: Any) -> datetime | None:
    """A quote's own time (ISO-8601, ``Z`` allowed) as an aware UTC datetime, or None when absent or malformed."""
    if not isinstance(value, str) or not value:
        return None
    try:
        ts = datetime.fromisoformat(value)
    except ValueError:
        return None
    return ts.astimezone(UTC) if ts.tzinfo is not None else None


_URL_USERINFO = re.compile(r"(https?://)[^/\s@'\"]+@", re.I)
_URL_QUERY = re.compile(r"(https?://[^\s?#'\"]+)\?[^\s'\"]*")


def redact_error(text: str, secrets: Iterable[str] = ()) -> str:
    """A collector error as stored in ``collector_runs`` and printed by ``radar status``: credential values
    masked, URL userinfo (``user:pass@``) masked and URL query strings dropped (they can carry tokens). A
    secret that is a URL (a configured feed) also masks every URL on its host, whatever the spelling: httpx
    normalises the host's case, writes an internationalised domain in punycode and drops a default port and a
    trailing dot, so an exact match is not enough (R3-03, R4-04)."""
    values = [v for v in secrets if v and len(v) >= 4]
    for value in sorted(values, key=len, reverse=True):
        text = text.replace(value, "[REDACTED]")
    urls = [v for v in values if v.lower().startswith(("http://", "https://"))]
    hosts, origins = secret_url_hosts(urls)  # every spelling, IDNA 2008 and 2003 included (R5-01)
    text = mask_urls_on(text, hosts, origins)
    text = _URL_USERINFO.sub(r"\1[REDACTED]@", text)
    return _URL_QUERY.sub(lambda m: m.group(1) + "?[query removed]", text)


async def run_collectors(
    collectors: Sequence[BaseCollector],
    ctx: CollectorContext,
    store: Any = None,
    *,
    timeout_s: float = 60.0,
    attempts: int = 2,
) -> list[RunResult]:
    async def one(c: BaseCollector) -> RunResult:
        started, t0 = ctx.now(), time.perf_counter()

        def elapsed() -> float:
            return round((time.perf_counter() - t0) * 1000.0, 3)

        if not c.available(ctx):
            missing = f"missing credentials: {', '.join(c.requires)}"
            return RunResult(c.id, "skipped", [], 0, missing, started, ctx.now(), elapsed())
        error: str | None = None
        for attempt in range(attempts):
            try:
                items = await asyncio.wait_for(c.fetch(ctx), timeout=timeout_s)
                return RunResult(c.id, "ok", items, 0, None, started, ctx.now(), elapsed())
            except PartialFetch as exc:
                hidden = [*ctx.credentials.values(), *(u.get_secret_value() for u in ctx.settings.rss_feeds)]
                error = redact_error(f"{type(exc).__name__}: {exc}", hidden)[:500]
                log.warning("collector %s attempt %d failed in part: %s", c.id, attempt + 1, error)
                if exc.items:
                    return RunResult(c.id, "partial", exc.items, 0, error, started, ctx.now(), elapsed())
                if attempt + 1 < attempts:
                    await asyncio.sleep(0.2 * (attempt + 1))
            except Exception as exc:  # recorded in collector_runs below: failures are reported, never swallowed
                # credentials and the configured feed URLs (which can embed tokens in their paths) are masked
                hidden = [*ctx.credentials.values(), *(u.get_secret_value() for u in ctx.settings.rss_feeds)]
                error = redact_error(f"{type(exc).__name__}: {exc}", hidden)[:500]
                log.warning("collector %s attempt %d failed: %s", c.id, attempt + 1, error)
                if attempt + 1 < attempts:
                    await asyncio.sleep(0.2 * (attempt + 1))
        return RunResult(c.id, "error", [], 0, error, started, ctx.now(), elapsed())

    results = list(await asyncio.gather(*(one(c) for c in collectors)))
    if store is not None:
        for r in results:
            r.new_items = store.insert_raw_items(r.items) if r.items else 0
            store.record_collector_run(
                r.collector,
                r.started,
                r.finished,
                r.status,
                len(r.items),
                r.new_items,
                r.error,
                latency_ms=r.latency_ms,
            )
    return results
