"""P2-12: radar_mcp tools through the MCP SDK's in-memory client."""

from __future__ import annotations

import json
from datetime import timedelta
from pathlib import Path
from typing import Any

import pytest

from mcp import Client
from quantradar.core.events import Levels, Provenance, RadarSignalEvent
from quantradar.core.types import AssetClass, Direction
from quantradar.radar.mcp.server import build_server
from quantradar.radar.sanitize import UNTRUSTED_NOTICE
from tests.mcp.conftest import Env, tools_for

TOOLS = {
    "radar_query_signals",
    "radar_get_asset_dossier",
    "radar_manage_watchlist",
    "radar_get_market_regime",
    "radar_get_alerts",
}


async def call(client: Client, name: str, args: dict[str, Any]) -> dict[str, Any]:
    result = await client.call_tool(name, args)
    assert not result.is_error, result.content[0].text  # type: ignore[union-attr]
    assert result.structured_content is not None
    return result.structured_content


async def error(client: Client, name: str, args: dict[str, Any]) -> str:
    result = await client.call_tool(name, args)
    assert result.is_error
    return result.content[0].text  # type: ignore[union-attr]


async def test_exactly_the_documented_tools_and_none_can_trade(env: Env) -> None:
    async with Client(build_server(tools_for(env))) as c:
        listed = (await c.list_tools()).tools
    assert {t.name for t in listed} == TOOLS
    for t in listed:
        assert t.description and len(t.description) > 60 and t.input_schema["type"] == "object"
        assert not any(w in t.name for w in ("order", "trade", "broker", "position", "execute"))
    read_only = {t.name for t in listed if t.annotations and t.annotations.read_only_hint}
    assert read_only == {"radar_query_signals", "radar_get_asset_dossier", "radar_get_market_regime"}


async def test_query_signals_formats_and_pagination(env: Env) -> None:
    async with Client(build_server(tools_for(env))) as c:
        concise = await call(c, "radar_query_signals", {"limit": 5})
        assert concise["count"] == 5 and concise["next_cursor"] and concise["external_text_notice"] == UNTRUSTED_NOTICE
        first = concise["signals"][0]
        assert {"signal_id", "symbol", "direction", "conviction", "horizon", "levels", "as_of", "age_s"} <= set(first)
        assert first["known_at"] >= first["as_of"]  # R3-02: when the signal existed, not when inputs ended
        assert "attribution" not in first and "thesis" in first["external_text"]
        seen, cursor = [s["signal_id"] for s in concise["signals"]], concise["next_cursor"]
        while cursor:
            page = await call(c, "radar_query_signals", {"limit": 5, "cursor": cursor})
            seen += [s["signal_id"] for s in page["signals"]]
            cursor = page["next_cursor"]
        assert len(seen) == len(set(seen)) == 16
        detailed = await call(c, "radar_query_signals", {"symbols": ["btc"], "response_format": "DETAILED"})
        sig = detailed["signals"][0]
        assert sig["symbol"] == "BTC" and {"attribution", "freshness_s", "provenance", "trigger_closed"} <= set(sig)
        longs = await call(c, "radar_query_signals", {"direction": "long", "min_conviction": 0.6})
        assert longs["signals"] and all(s["direction"] == "long" and s["conviction"] >= 0.6 for s in longs["signals"])
        assert "cursor is invalid" in await error(c, "radar_query_signals", {"cursor": "not-a-cursor"})


async def test_responses_are_cut_to_the_token_budget(env: Env) -> None:
    for i in range(50):
        at = env.clock.now() - timedelta(minutes=i + 1)
        env.store.insert_signal(
            RadarSignalEvent(
                ts_event=at,
                source="t",
                symbol="BTC",
                asset_class=AssetClass.CRYPTO,
                direction=Direction.LONG,
                conviction=0.7,
                horizon="1-3 days",
                levels=Levels(entry=1, stop=0.9, target=1.2),
                thesis="x" * 2000,
                provenance=Provenance(synthesizer="t", collectors=["c"] * 20),
                as_of=at,
                attribution={f"feature_{k}": 0.01 for k in range(40)},
            )
        )
    async with Client(build_server(tools_for(env))) as c:
        page = await call(c, "radar_query_signals", {"symbols": ["BTC"], "limit": 100, "response_format": "detailed"})
        # SPEC 4.7: over the budget, DETAILED fields go first; the concise page then fits whole
        assert page["detail_trimmed"] and page["count"] == 51 and not page["truncated"]  # 50 + the fixture's
        assert all("attribution" not in s and len(s["external_text"]["thesis"]) <= 160 for s in page["signals"])
        assert len(json.dumps(page)) / 3.5 < 25_000
        concise = await call(c, "radar_query_signals", {"symbols": ["BTC"], "limit": 100})
        assert "detail_trimmed" not in concise
        assert sum(s["external_text"]["thesis"].endswith("\u2026") for s in concise["signals"]) == 50
        few = await call(c, "radar_query_signals", {"symbols": ["BTC"], "limit": 5, "response_format": "detailed"})
        assert "detail_trimmed" not in few and max(len(s["external_text"]["thesis"]) for s in few["signals"]) == 2000


def test_pages_are_cut_after_detail_is_trimmed() -> None:
    from quantradar.radar.mcp.tools import estimate_tokens, page_views

    rows = list(range(40))

    def view(i: int, detailed: bool) -> dict[str, object]:
        return {"id": i, "blob": "y" * (4000 if detailed else 3000)}

    envelope = {"as_of": "now"}
    kept, truncated, trimmed = page_views(rows, view, True, envelope)
    assert trimmed and truncated and 0 < len(kept) < 40
    assert estimate_tokens(envelope) + sum(estimate_tokens(v) for v in kept) < 25_000
    assert [v["id"] for v in kept] == list(range(len(kept)))  # a prefix: the cursor resumes after it


async def test_asset_dossier_has_precomputed_technicals_and_fenced_text(env: Env) -> None:
    async with Client(build_server(tools_for(env))) as c:
        d = await call(c, "radar_get_asset_dossier", {"symbol": "NVDA", "response_format": "detailed"})
        tech = d["technicals"]
        assert tech["available"] and tech["source"].startswith("radar.price_snapshots") and tech["as_of"]
        assert tech["intraday"]["hourly_points"] >= 40 and tech["intraday"]["change_24h"] is not None
        assert tech["daily"]["bars"] >= 2 and tech["daily"]["ret_1d"] is not None
        assert "vwap" in tech["unavailable"] and "rsi_14" in tech["unavailable"]  # 2-3 days of history: says why
        ratios = d["ratios"]  # SEC company facts from the offline fixture (filed before the run)
        assert ratios["available"] and ratios["source"] == "SEC XBRL company facts"
        assert ratios["pe"]["value"] == pytest.approx(tech["last"] / 2.94, rel=1e-3)
        assert ratios["de"]["value"] == pytest.approx(41_411 / 118_897, rel=1e-3)
        assert ratios["ps"]["value"] == pytest.approx(tech["last"] * 24_300e6 / 130_497e6, rel=1e-3)
        crypto = await call(c, "radar_get_asset_dossier", {"symbol": "BTC"})
        assert crypto["ratios"] == {"available": False, "reason": "fundamental ratios do not apply to crypto assets"}
        assert d["latest_signal"]["symbol"] == "NVDA" and d["signal_history"]
        assert d["external_text"]["news"] and "title" in d["external_text"]["news"][0]
        assert d["external_text"]["disclosures"]  # the congress fixture names NVDA
        assert d["track_record_24h"]["n"] == 0
        msg = await error(c, "radar_get_asset_dossier", {"symbol": "ZZZZ"})
        assert "not on the radar watchlist" in msg and "radar_manage_watchlist" in msg
        assert "not a valid symbol" in await error(c, "radar_get_asset_dossier", {"symbol": "rm -rf /"})


async def test_watchlist_writes_are_gated(env: Env) -> None:
    async with Client(build_server(tools_for(env))) as c:
        listed = await call(c, "radar_manage_watchlist", {"action": "list"})
        assert len(listed["watchlist"]) == 16 and listed["writes_enabled"] is False
        msg = await error(c, "radar_manage_watchlist", {"action": "add", "symbol": "AAPL", "asset_class": "equity"})
        assert "disabled" in msg and "QR_RADAR__MCP__ALLOW_WRITES" in msg
    async with Client(build_server(tools_for(env, allow_writes=True))) as c:
        added = await call(c, "radar_manage_watchlist", {"action": "add", "symbol": "aapl", "asset_class": "equity"})
        assert added["changed"] and {"symbol": "AAPL", "asset_class": "equity"} in added["watchlist"]
        assert "asset_class" in await error(c, "radar_manage_watchlist", {"action": "add", "symbol": "MSFT"})
        removed = await call(c, "radar_manage_watchlist", {"action": "remove", "symbol": "AAPL"})
        assert removed["changed"] and len(removed["watchlist"]) == 16


async def test_market_regime_explains_itself(env: Env) -> None:
    async with Client(build_server(tools_for(env))) as c:
        concise = await call(c, "radar_get_market_regime", {"asset_class": "crypto"})
        assert concise["regime"] in {"risk_on", "risk_off", "neutral", "high_volatility", "unknown"}
        assert concise["explanation"] and concise["fear_greed"]["value"] == 62
        detailed = await call(c, "radar_get_market_regime", {"asset_class": "equity", "response_format": "detailed"})
        assert "inputs" in detailed and "method" in detailed


async def test_alert_cursors_are_per_consumer(env: Env) -> None:
    async with Client(build_server(tools_for(env))) as c:
        early = {"start": "earliest"}
        peek = await call(c, "radar_get_alerts", {"consumer_id": "agent-a", "peek": True, **early})
        assert peek["count"] > 0 and not peek["cursor_advanced"]
        first = await call(c, "radar_get_alerts", {"consumer_id": "agent-a", **early})
        assert first["count"] == peek["count"] and first["cursor_advanced"]
        assert (await call(c, "radar_get_alerts", {"consumer_id": "agent-a"}))["count"] == 0
        newcomer = await call(c, "radar_get_alerts", {"consumer_id": "agent-new"})
        assert newcomer["count"] == 0 and "listening from now on" in newcomer["note"]  # history is not "new"
        other = await call(c, "radar_get_alerts", {"consumer_id": "agent-b", "kinds": ["signal"], "limit": 2, **early})
        assert other["count"] == 2 and other["has_more"]
        alert = other["alerts"][0]
        assert (
            alert["kind"] == "signal" and alert["title"].startswith("Signal: ") and "thesis" in alert["external_text"]
        )
        assert "consumer_id" in await error(c, "radar_get_alerts", {"consumer_id": "bad id with spaces"})


@pytest.mark.parametrize("args", [{"limit": 0}, {"limit": 101}, {"min_conviction": 2}])
async def test_argument_validation(env: Env, args: dict[str, Any]) -> None:
    async with Client(build_server(tools_for(env))) as c:
        assert await error(c, "radar_query_signals", args)


def test_views_say_when_a_signal_became_known(tmp_path: Path) -> None:
    """R3-02: a signal synthesized 12 minutes after its inputs is known (and aged) from its synthesis."""
    from quantradar.core.clock import SimClock
    from quantradar.core.config import RadarSettings
    from quantradar.radar.mcp.tools import RadarTools
    from quantradar.radar.store import RadarStore
    from tests.radar.test_review_phase2_round2 import T0, signal

    store = RadarStore(tmp_path / "r.db")
    sig = signal("BTC", T0).model_copy(update={"ts_event": T0 + timedelta(minutes=12)})
    tools = RadarTools(store, RadarSettings(), clock=SimClock(T0 + timedelta(minutes=20)))
    view = tools.signal_view(sig, detailed=False)
    assert view["known_at"] == (T0 + timedelta(minutes=12)).isoformat() and view["age_s"] == 480
