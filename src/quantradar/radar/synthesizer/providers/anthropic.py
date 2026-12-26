"""Anthropic Messages API. Structured output via a forced tool call whose input schema is the verdict schema."""

from __future__ import annotations

import json
from typing import Any

import httpx

from quantradar.radar.synthesizer.providers.base import Completion, ProviderError, status_error

ANTHROPIC_VERSION = "2023-06-01"
TOOL_NAME = "emit_radar_verdict"


class AnthropicProvider:
    name = "anthropic"

    def __init__(
        self, base_url: str, model: str, *, api_key: str | None, client: httpx.AsyncClient, timeout_s: float = 90.0
    ) -> None:
        self.url = base_url.rstrip("/") + "/v1/messages"
        self.model, self.api_key, self.client, self.timeout_s = model, api_key, client, timeout_s

    def payload(self, system: str, user: str, schema: dict[str, Any], max_tokens: int) -> dict[str, Any]:
        return {
            "model": self.model,
            "max_tokens": max_tokens,
            "temperature": 0,
            "system": system,
            "messages": [{"role": "user", "content": user}],
            "tools": [{"name": TOOL_NAME, "description": "Return the radar verdict.", "input_schema": schema}],
            "tool_choice": {"type": "tool", "name": TOOL_NAME},
        }

    async def complete(self, system: str, user: str, *, schema: dict[str, Any], max_tokens: int) -> Completion:
        if not self.api_key:
            raise ProviderError("anthropic: no API key configured (QR_RADAR__LLM__API_KEY)", retryable=False)
        headers = {
            "x-api-key": self.api_key,
            "anthropic-version": ANTHROPIC_VERSION,
            "content-type": "application/json",
        }
        try:
            resp = await self.client.post(
                self.url,
                headers=headers,
                timeout=self.timeout_s,
                content=json.dumps(self.payload(system, user, schema, max_tokens)),
            )
        except httpx.HTTPError as exc:
            raise ProviderError(f"anthropic transport error: {type(exc).__name__}") from exc
        if resp.status_code != 200:
            raise status_error(self.name, resp.status_code, resp.text)
        try:
            data = resp.json()
        except ValueError as exc:
            raise ProviderError("anthropic: malformed response body") from exc
        stop = data.get("stop_reason")
        tool_input = next(
            (
                b.get("input")
                for b in data.get("content", [])
                if b.get("type") == "tool_use" and b.get("name") == TOOL_NAME
            ),
            None,
        )
        content = json.dumps(tool_input) if isinstance(tool_input, dict) else None
        return Completion(
            content=content,
            truncated=stop == "max_tokens",
            model=str(data.get("model") or self.model),
            raw_finish_reason=stop,
        )
