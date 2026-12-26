"""P2-11: HMAC-signed webhooks with retries."""

from __future__ import annotations

import json
from datetime import UTC, datetime

import httpx
import pytest
import respx

from quantradar.core.events import RadarAlertEvent
from quantradar.core.types import Direction
from quantradar.radar.sinks.base import SinkError
from quantradar.radar.sinks.webhook import SIGNATURE_HEADER, WebhookSink, sign, verify_signature

URL = "https://hooks.example.test/radar"
SECRET = "test-signing-secret-0123456789"  # pragma: allowlist secret
T0 = datetime(2026, 3, 2, 12, tzinfo=UTC)


def alert() -> RadarAlertEvent:
    return RadarAlertEvent(
        ts_event=T0,
        source="t",
        kind="signal",
        symbol="NVDA",
        direction=Direction.LONG,
        conviction=0.75,
        thesis="beat and raise",
        as_of=T0,
    )


async def no_sleep(_s: float) -> None:
    return None


@respx.mock
async def test_signed_typed_payload() -> None:
    route = respx.post(URL).mock(return_value=httpx.Response(204))
    a = alert()
    async with httpx.AsyncClient() as client:
        await WebhookSink(URL, SECRET, client, sleep=no_sleep, clock=lambda: 1_772_452_800.0).send(a)
    req = route.calls.last.request
    assert RadarAlertEvent.model_validate_json(req.content) == a
    assert req.headers["X-Holdout-Alert-Id"] == a.alert_id and req.headers["X-Holdout-Schema"] == "radar.alert.v1"
    ts = req.headers["X-Holdout-Timestamp"]
    assert verify_signature(SECRET, ts, req.content, req.headers[SIGNATURE_HEADER], now=1_772_452_800.0 + 5)
    assert not verify_signature("wrong-secret", ts, req.content, req.headers[SIGNATURE_HEADER], now=1_772_452_805.0)
    assert not verify_signature(SECRET, ts, req.content + b" ", req.headers[SIGNATURE_HEADER], now=1_772_452_805.0)
    assert not verify_signature(SECRET, ts, req.content, req.headers[SIGNATURE_HEADER], now=1_772_452_800.0 + 3600)
    assert sign(SECRET, ts, req.content).startswith("sha256=")


@respx.mock
async def test_retries_with_backoff_on_server_errors() -> None:
    route = respx.post(URL).mock(side_effect=[httpx.Response(500), httpx.Response(429), httpx.Response(200)])
    waits: list[float] = []

    async def record(s: float) -> None:
        waits.append(s)

    async with httpx.AsyncClient() as client:
        await WebhookSink(URL, SECRET, client, sleep=record, backoff_s=0.5).send(alert())
    assert route.call_count == 3 and waits == [0.5, 1.0]


@respx.mock
async def test_client_errors_are_not_retried_and_failures_surface() -> None:
    respx.post(URL).mock(return_value=httpx.Response(410))
    async with httpx.AsyncClient() as client:
        with pytest.raises(SinkError) as err:
            await WebhookSink(URL, SECRET, client, sleep=no_sleep).send(alert())
    assert not err.value.retryable
    respx.post(URL).mock(side_effect=httpx.ConnectError("refused"))
    async with httpx.AsyncClient() as client:
        with pytest.raises(SinkError) as err:
            await WebhookSink(URL, SECRET, client, sleep=no_sleep).send(alert())
    assert err.value.retryable


def test_a_secret_is_mandatory() -> None:
    with pytest.raises(ValueError, match="secret"):
        WebhookSink(URL, None, httpx.AsyncClient())
    assert json.loads(alert().model_dump_json())["kind"] == "signal"
