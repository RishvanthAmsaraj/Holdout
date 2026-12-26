"""Telegram, Discord and Slack sinks: template-rendered, markup-escaped, rate limited, no mass mentions.

Third-party text inside alerts is already sanitised; here it is also escaped for each chat dialect so a
headline can never ping a channel or inject links or markup: Telegram gets plain text (no parse mode),
Slack gets its three control characters escaped, and Discord gets every markdown character escaped
(including masked-link brackets and line-leading headings), bare URLs wrapped in ``<...>`` and embeds
suppressed. HTTP 429 becomes a retryable ``SinkError`` carrying the server's ``retry_after``.
"""

from __future__ import annotations

import math
import re
from typing import Any

import httpx

from quantradar.core.events import RadarAlertEvent
from quantradar.radar.collectors.base import AsyncTokenBucket
from quantradar.radar.sinks.base import SinkError, render_text

TELEGRAM_API = "https://api.telegram.org"


def _retry_after(resp: httpx.Response) -> float | None:
    try:
        body = resp.json()
    except ValueError:
        body = {}
    value: Any = None
    if isinstance(body, dict):
        params = body.get("parameters")
        value = body.get("retry_after") or (params.get("retry_after") if isinstance(params, dict) else None)
    if not isinstance(value, int | float) or isinstance(value, bool):
        value = resp.headers.get("Retry-After")
    try:
        seconds = float(value) if value is not None else None
    except (TypeError, ValueError):
        return None
    return seconds if seconds is not None and math.isfinite(seconds) and seconds >= 0 else None


def _check(resp: httpx.Response, sink: str) -> None:
    if resp.status_code < 300:
        return
    if resp.status_code == 429:
        raise SinkError(f"{sink} rate limited", retry_after_s=_retry_after(resp))
    raise SinkError(f"{sink} HTTP {resp.status_code}", retryable=resp.status_code >= 500)


_URL = re.compile(r"https?://[^\s<>()\[\]]+", re.I)


def discord_escape(text: str) -> str:
    """Neutralise Discord markdown: emphasis, code, quotes, spoilers, masked links ``[t](u)``, headings
    (``#``, ``-#`` at a line start) and bare URLs (wrapped in ``<...>``, which also stops embeds)."""
    urls: list[str] = []

    def stash(m: re.Match[str]) -> str:
        urls.append(m.group(0))
        return f"\x00{len(urls) - 1}\x00"

    text = _URL.sub(stash, text)
    text = re.sub(r"([\\*_~`|>\[\]()#])", r"\\\1", text)
    text = re.sub(r"(?m)^(\s*)-(?=\\#)", r"\1\\-", text)  # "-#" subtext
    text = re.sub(r"\x00(\d+)\x00", lambda m: f"<{urls[int(m.group(1))]}>", text)
    return text.replace("@", "@​")  # belt and braces next to allowed_mentions


def slack_escape(text: str) -> str:
    return text.replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")


class _ChatSink:
    name = "chat"
    limit = 4000

    def __init__(self, client: httpx.AsyncClient, bucket: AsyncTokenBucket | None = None) -> None:
        self.client = client
        self.bucket = bucket or AsyncTokenBucket(1.0, 1.0)

    def text(self, alert: RadarAlertEvent) -> str:
        out = render_text(alert)
        return out if len(out) <= self.limit else out[: self.limit - 3] + "..."

    async def _post(self, url: str, payload: dict[str, Any]) -> None:
        await self.bucket.acquire()
        try:
            resp = await self.client.post(url, json=payload, timeout=15)
        except httpx.HTTPError as exc:
            raise SinkError(f"{self.name} transport error: {type(exc).__name__}") from exc
        _check(resp, self.name)


class TelegramSink(_ChatSink):
    name = "telegram"
    limit = 4096

    def __init__(
        self, bot_token: str, chat_id: str, client: httpx.AsyncClient, bucket: AsyncTokenBucket | None = None
    ) -> None:
        super().__init__(client, bucket)
        self.url = f"{TELEGRAM_API}/bot{bot_token}/sendMessage"
        self.chat_id = chat_id

    async def send(self, alert: RadarAlertEvent) -> None:
        # no parse_mode: Telegram renders plain text, so nothing in a headline is interpreted as markup
        await self._post(
            self.url, {"chat_id": self.chat_id, "text": self.text(alert), "disable_web_page_preview": True}
        )


class DiscordSink(_ChatSink):
    name = "discord"
    limit = 2000

    def __init__(self, webhook_url: str, client: httpx.AsyncClient, bucket: AsyncTokenBucket | None = None) -> None:
        super().__init__(client, bucket or AsyncTokenBucket(5.0, 2.0))
        self.url = webhook_url

    async def send(self, alert: RadarAlertEvent) -> None:
        await self._post(
            self.url,
            {
                "content": discord_escape(self.text(alert))[: self.limit],
                "allowed_mentions": {"parse": []},
                "flags": 4,  # SUPPRESS_EMBEDS: no link previews
            },
        )


class SlackSink(_ChatSink):
    name = "slack"
    limit = 3000

    def __init__(self, webhook_url: str, client: httpx.AsyncClient, bucket: AsyncTokenBucket | None = None) -> None:
        super().__init__(client, bucket)
        self.url = webhook_url

    async def send(self, alert: RadarAlertEvent) -> None:
        await self._post(
            self.url, {"text": slack_escape(self.text(alert)), "unfurl_links": False, "unfurl_media": False}
        )
