"""Generic webhook sink: the typed ``radar.alert.v1`` JSON, signed with HMAC-SHA256.

Headers: ``X-Holdout-Signature: sha256=<hex>`` over ``"<timestamp>.<body>"``, ``X-Holdout-Timestamp``,
``X-Holdout-Alert-Id`` (idempotency key: delivery is at-least-once) and ``X-Holdout-Schema``.
Receivers verify with ``verify_signature`` and should reject stale timestamps (replay protection).
"""

from __future__ import annotations

import asyncio
import hashlib
import hmac
import time
from collections.abc import Awaitable, Callable
from typing import Any

import httpx

from quantradar.core.events import RadarAlertEvent
from quantradar.radar.sinks.base import SCHEMA, SinkError

SIGNATURE_HEADER = "X-Holdout-Signature"


def sign(secret: str, timestamp: str, body: bytes) -> str:
    mac = hmac.new(secret.encode(), timestamp.encode() + b"." + body, hashlib.sha256)
    return "sha256=" + mac.hexdigest()


def verify_signature(
    secret: str, timestamp: str, body: bytes, header: str, *, tolerance_s: float = 300, now: float | None = None
) -> bool:
    try:
        age = abs((now if now is not None else time.time()) - float(timestamp))
    except ValueError:
        return False
    return age <= tolerance_s and hmac.compare_digest(sign(secret, timestamp, body), header)


class WebhookSink:
    name = "webhook"

    def __init__(
        self,
        url: str,
        secret: str | None,
        client: httpx.AsyncClient,
        *,
        attempts: int = 3,
        backoff_s: float = 0.5,
        sleep: Callable[[float], Awaitable[Any]] = asyncio.sleep,
        clock: Callable[[], float] = time.time,
    ) -> None:
        if not secret:
            raise ValueError("WebhookSink needs a signing secret (QR_RADAR__SINKS__WEBHOOK_SECRET)")
        self.url, self.secret, self.client = url, secret, client
        self.attempts, self.backoff_s, self._sleep, self._clock = attempts, backoff_s, sleep, clock

    def request_parts(self, alert: RadarAlertEvent) -> tuple[bytes, dict[str, str]]:
        body = alert.model_dump_json().encode()
        ts = str(int(self._clock()))
        return body, {
            "Content-Type": "application/json",
            SIGNATURE_HEADER: sign(self.secret, ts, body),
            "X-Holdout-Timestamp": ts,
            "X-Holdout-Alert-Id": alert.alert_id,
            "X-Holdout-Schema": SCHEMA,
            "User-Agent": "quantradar-webhook/0.1",
        }

    async def send(self, alert: RadarAlertEvent) -> None:
        last = "no attempt"
        for attempt in range(self.attempts):
            body, headers = self.request_parts(alert)
            try:
                resp = await self.client.post(self.url, content=body, headers=headers, timeout=15)
            except httpx.HTTPError as exc:
                last = f"transport error: {type(exc).__name__}"
            else:
                if resp.status_code < 300:
                    return
                if resp.status_code < 500 and resp.status_code != 429:
                    raise SinkError(f"webhook rejected the alert: HTTP {resp.status_code}", retryable=False)
                last = f"HTTP {resp.status_code}"
            if attempt + 1 < self.attempts:
                await self._sleep(self.backoff_s * 2**attempt)
        raise SinkError(f"webhook failed after {self.attempts} attempts: {last}")
