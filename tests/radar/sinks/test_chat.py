"""P2-11: Telegram, Discord and Slack sinks: templates, escaping, rate limits, secrets from the environment."""

from __future__ import annotations

import json
from datetime import UTC, datetime
from pathlib import Path

import httpx
import pytest
import respx

from quantradar.core.config import load_settings
from quantradar.core.events import Levels, RadarAlertEvent, TrackRecord, TriggerInfo
from quantradar.core.types import Direction
from quantradar.radar.collectors.base import AsyncTokenBucket
from quantradar.radar.sinks import build_sinks
from quantradar.radar.sinks.base import SinkError, render_text, title
from quantradar.radar.sinks.chat import DiscordSink, SlackSink, TelegramSink

T0 = datetime(2026, 3, 2, 12, tzinfo=UTC)
TOKEN = "1234567890:" + "A" * 35
DISCORD = "https://discord.com/api/webhooks/123456789012345678/" + "w" * 40
SLACK = "https://hooks.slack.com/services/T000/B000/" + "s" * 24


def signal_alert(thesis: str = "Beat and raise <b>@everyone</b> & more") -> RadarAlertEvent:
    return RadarAlertEvent(
        ts_event=T0,
        source="t",
        kind="signal",
        symbol="NVDA",
        direction=Direction.LONG,
        conviction=0.75,
        horizon="1-3 days",
        levels=Levels(entry=188.4, stop=184.2, target=196.9),
        thesis=thesis,
        as_of=T0,
        track_record=TrackRecord(n=12, hit_rate_net=0.58, horizon="24h"),
    )


def test_templates_for_every_alert_kind() -> None:
    sig = render_text(signal_alert("Beat and raise"))
    assert sig.splitlines()[0] == "Signal: NVDA LONG (conviction 75%)"
    assert "Horizon: 1-3 days" in sig and "Entry 188.4 | Stop 184.2 | Target 196.9" in sig
    assert "58% hit rate over 12 signals" in sig and "portfolio" not in sig.lower()
    trig = RadarAlertEvent(
        ts_event=T0,
        source="t",
        kind="trigger",
        symbol="NVDA",
        direction=Direction.LONG,
        trigger=TriggerInfo(signal_id="s", trigger="TARGET", level=196.9, observed_price=197.0, crossed_at=T0),
        thesis="Price 197 crossed the target 196.9.",
        as_of=T0,
    )
    assert title(trig) == "Target reached: NVDA" and render_text(trig).endswith("target 196.9.")
    dig = RadarAlertEvent(
        ts_event=T0,
        source="t",
        kind="digest",
        as_of=T0,
        sections={"meta": ["timezone: America/New_York"], "watchlist_24h": ["BTC: +3.3%"]},
    )
    assert "Watchlist 24h:\n- BTC: +3.3%" in render_text(dig)


@respx.mock
async def test_telegram_plain_text_and_rate_limit() -> None:
    route = respx.post(f"https://api.telegram.org/bot{TOKEN}/sendMessage").mock(
        side_effect=[
            httpx.Response(200, json={"ok": True}),
            httpx.Response(429, json={"ok": False, "parameters": {"retry_after": 17}}),
        ]
    )
    async with httpx.AsyncClient() as client:
        sink = TelegramSink(TOKEN, "42", client, AsyncTokenBucket(100.0))
        await sink.send(signal_alert())
        body = json.loads(route.calls.last.request.content)
        assert body["chat_id"] == "42" and "parse_mode" not in body and body["disable_web_page_preview"]
        with pytest.raises(SinkError) as err:
            await sink.send(signal_alert())
    assert err.value.retryable and err.value.retry_after_s == 17


@respx.mock
async def test_discord_never_pings_and_escapes_markdown() -> None:
    route = respx.post(DISCORD).mock(return_value=httpx.Response(204))
    async with httpx.AsyncClient() as client:
        await DiscordSink(DISCORD, client, AsyncTokenBucket(100.0)).send(signal_alert("**bold** @everyone"))
    body = json.loads(route.calls.last.request.content)
    assert body["allowed_mentions"] == {"parse": []}
    assert "@everyone" not in body["content"] and "\\*\\*bold\\*\\*" in body["content"]
    assert len(body["content"]) <= 2000


@respx.mock
async def test_slack_escapes_control_characters() -> None:
    route = respx.post(SLACK).mock(return_value=httpx.Response(200, text="ok"))
    async with httpx.AsyncClient() as client:
        await SlackSink(SLACK, client, AsyncTokenBucket(100.0)).send(signal_alert("<!channel> & <https://x|y>"))
    text = json.loads(route.calls.last.request.content)["text"]
    assert "<!channel>" not in text and "&lt;!channel&gt; &amp;" in text


async def test_chat_sinks_are_rate_limited() -> None:
    now = [0.0]
    slept: list[float] = []

    async def fake_sleep(s: float) -> None:
        slept.append(s)
        now[0] += s

    calls: list[float] = []

    def handler(request: httpx.Request) -> httpx.Response:
        calls.append(now[0])
        return httpx.Response(200, json={"ok": True})

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        sink = TelegramSink(TOKEN, "1", client, AsyncTokenBucket(1.0, 1.0, clock=lambda: now[0], sleep=fake_sleep))
        for _ in range(3):
            await sink.send(signal_alert())
    assert calls == [0.0, 1.0, 2.0]  # one message per second per chat


def test_sinks_come_only_from_environment_configuration(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    for var in (
        "QR_RADAR__SINKS__WEBHOOK_URL",
        "QR_RADAR__SINKS__TELEGRAM_BOT_TOKEN",
        "QR_RADAR__SINKS__DISCORD_WEBHOOK_URL",
    ):
        monkeypatch.delenv(var, raising=False)
    assert build_sinks(load_settings().radar.sinks, httpx.AsyncClient(), data_dir=tmp_path) == {}
    monkeypatch.setenv("QR_RADAR__SINKS__WEBHOOK_URL", "https://hooks.example.test/x")
    monkeypatch.setenv("QR_RADAR__SINKS__WEBHOOK_SECRET", "s" * 24)
    monkeypatch.setenv("QR_RADAR__SINKS__TELEGRAM_BOT_TOKEN", TOKEN)
    monkeypatch.setenv("QR_RADAR__SINKS__TELEGRAM_CHAT_ID", "42")
    monkeypatch.setenv("QR_RADAR__SINKS__DISCORD_WEBHOOK_URL", DISCORD)
    monkeypatch.setenv("QR_RADAR__SINKS__SLACK_WEBHOOK_URL", SLACK)
    monkeypatch.setenv("QR_RADAR__SINKS__JSONL_COMPAT", "true")
    settings = load_settings()
    sinks = build_sinks(settings.radar.sinks, httpx.AsyncClient(), data_dir=tmp_path)
    assert sorted(sinks) == ["discord", "jsonl_compat", "slack", "telegram", "webhook"]
    assert TOKEN not in repr(settings) and DISCORD not in repr(settings)
