"""P2-02: collector plugins, discovery, enable flags, dedupe and health rows."""

import asyncio
import tomllib
from pathlib import Path
from typing import ClassVar

import pytest

from quantradar.core.config import RadarSettings
from quantradar.radar.collectors.base import (
    BUILTIN_COLLECTORS,
    AsyncTokenBucket,
    BaseCollector,
    CollectorContext,
    RawItem,
    builtin_collectors,
    make_item,
    register_collector,
    run_collectors,
    select_collectors,
)
from quantradar.radar.store import RadarStore

ROOT = Path(__file__).resolve().parents[2]


def test_in_repo_registry_matches_the_entry_points() -> None:
    eps = tomllib.loads((ROOT / "pyproject.toml").read_text())["project"]["entry-points"]["quantradar.collectors"]
    assert eps == BUILTIN_COLLECTORS


def test_every_collector_declares_its_contract() -> None:
    found = builtin_collectors()
    assert set(BUILTIN_COLLECTORS) <= set(found)
    for cid, cls in found.items():
        assert cls.id == cid and cls.kind and cls.version and cls.terms_note
        # quotes are never cached (a cached quote would be recorded as a fresh price); the rest are
        assert cls.ttl_s == 0 if cls.kind == "price" else cls.ttl_s > 0
        rate, per = cls.rate_limit
        assert rate > 0 and per > 0
        assert asyncio.iscoroutinefunction(cls.fetch)


def test_enable_flags_and_explicit_selection() -> None:
    default = {c.id for c in select_collectors(RadarSettings())}
    # unofficial or terms-restricted sources are opt-in (SPEC D5)
    assert {"congress", "gnews", "reddit_posts", "reddit_comments", "stocktwits", "google_trends"}.isdisjoint(default)
    assert {"kraken_ticker", "kraken_ohlc", "fear_greed", "coingecko_global", "polymarket", "rss"} <= default
    chosen = {c.id for c in select_collectors(RadarSettings(enabled_collectors=["gnews", "fear_greed"]))}
    assert chosen == {"gnews", "fear_greed"}
    with pytest.raises(ValueError, match="unknown collector"):
        select_collectors(RadarSettings(enabled_collectors=["nope"]))


class Echo(BaseCollector):
    id = "echo_test"
    kind = "news"
    calls: ClassVar[int] = 0

    async def fetch(self, ctx: CollectorContext) -> list[RawItem]:
        Echo.calls += 1
        return [
            make_item(
                self.id, self.kind, None, {"title": "same headline"}, fetched_at=ctx.now(), text_fields={"title": 100}
            )
        ]


class Broken(BaseCollector):
    id = "broken_test"
    kind = "news"

    async def fetch(self, ctx: CollectorContext) -> list[RawItem]:
        raise RuntimeError("upstream 503")


class NeedsKey(BaseCollector):
    id = "needs_key_test"
    kind = "price"
    requires = ("some_key",)

    async def fetch(self, ctx: CollectorContext) -> list[RawItem]:  # pragma: no cover - never called
        raise AssertionError


def test_register_collector_and_reject_non_collectors(monkeypatch: pytest.MonkeyPatch) -> None:
    import quantradar.radar.collectors.base as base

    monkeypatch.setattr(base, "_REGISTERED", dict(base._REGISTERED))  # the test's registration does not leak
    register_collector(Echo)
    assert builtin_collectors()["echo_test"] is Echo
    with pytest.raises(TypeError):
        register_collector(int)  # type: ignore[arg-type]


async def test_runs_are_recorded_dedupe_works_and_errors_are_not_swallowed(
    ctx: CollectorContext, store: RadarStore
) -> None:
    results = await run_collectors([Echo(), Broken(), NeedsKey()], ctx, store, attempts=1)
    by_id = {r.collector: r for r in results}
    assert by_id["echo_test"].status == "ok" and len(by_id["echo_test"].items) == 1
    assert by_id["broken_test"].status == "error" and "upstream 503" in (by_id["broken_test"].error or "")
    assert by_id["needs_key_test"].status == "skipped"
    again = await run_collectors([Echo()], ctx, store)
    assert again[0].new_items == 0  # identical content hash: deduplicated
    health = {row["collector"]: row for row in store.collector_health(limit=10)}
    assert {"echo_test", "broken_test", "needs_key_test"} <= set(health)
    assert health["broken_test"]["status"] == "error" and health["broken_test"]["latency_ms"] is not None


async def test_token_bucket_spaces_requests() -> None:
    now = [0.0]
    slept: list[float] = []

    async def fake_sleep(s: float) -> None:
        slept.append(s)
        now[0] += s

    bucket = AsyncTokenBucket(2.0, 1.0, burst=2, clock=lambda: now[0], sleep=fake_sleep)
    for _ in range(6):
        await bucket.acquire()
    assert slept and sum(slept) == pytest.approx(2.0)  # 2 burst tokens, then 4 more at 2/s
    with pytest.raises(ValueError):
        AsyncTokenBucket(0, 1.0)
