"""Egress sinks for radar alerts. Secrets come from settings (environment), never from code or files."""

from __future__ import annotations

from pathlib import Path

import httpx

from quantradar.core.config import SinkSettings
from quantradar.radar.sinks.base import Sink, SinkError, legacy_record, render_text, title
from quantradar.radar.sinks.chat import DiscordSink, SlackSink, TelegramSink
from quantradar.radar.sinks.jsonl_compat import JsonlCompatSink, drain_queue
from quantradar.radar.sinks.webhook import WebhookSink, sign, verify_signature

__all__ = [
    "DiscordSink",
    "JsonlCompatSink",
    "Sink",
    "SinkError",
    "SlackSink",
    "TelegramSink",
    "WebhookSink",
    "build_sinks",
    "drain_queue",
    "legacy_record",
    "render_text",
    "sign",
    "title",
    "verify_signature",
]


def build_sinks(settings: SinkSettings, client: httpx.AsyncClient, *, data_dir: Path) -> dict[str, Sink]:
    """Instantiate every sink that is configured; an unconfigured sink simply does not exist."""
    sinks: dict[str, Sink] = {}
    if settings.webhook_url:
        secret = settings.webhook_secret.get_secret_value() if settings.webhook_secret else None
        sinks["webhook"] = WebhookSink(settings.webhook_url.get_secret_value(), secret, client)
    if settings.telegram_bot_token and settings.telegram_chat_id:
        sinks["telegram"] = TelegramSink(
            settings.telegram_bot_token.get_secret_value(), settings.telegram_chat_id, client
        )
    if settings.discord_webhook_url:
        sinks["discord"] = DiscordSink(settings.discord_webhook_url.get_secret_value(), client)
    if settings.slack_webhook_url:
        sinks["slack"] = SlackSink(settings.slack_webhook_url.get_secret_value(), client)
    if settings.jsonl_compat:
        sinks["jsonl_compat"] = JsonlCompatSink(data_dir / "alerts_queue.txt")
    return sinks
