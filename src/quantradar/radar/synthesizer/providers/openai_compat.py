"""OpenAI-compatible chat completions: OpenAI, DeepSeek/Luminal, Ollama, vLLM, LM Studio, Gemini's OpenAI endpoint."""

from __future__ import annotations

import json
from typing import Any, Literal

import httpx

from quantradar.radar.synthesizer.providers.base import Completion, ProviderError, status_error


class OpenAICompatProvider:
    name = "openai_compat"

    def __init__(
        self,
        base_url: str,
        model: str,
        *,
        api_key: str | None = None,
        client: httpx.AsyncClient,
        response_format: Literal["json_schema", "json_object", "none"] = "json_object",
        timeout_s: float = 90.0,
    ) -> None:
        self.url = base_url.rstrip("/") + "/chat/completions"
        self.model, self.api_key, self.client = model, api_key, client
        self.response_format, self.timeout_s = response_format, timeout_s

    def payload(self, system: str, user: str, schema: dict[str, Any], max_tokens: int) -> dict[str, Any]:
        body: dict[str, Any] = {
            "model": self.model,
            "temperature": 0,
            "max_tokens": max_tokens,
            "messages": [{"role": "system", "content": system}, {"role": "user", "content": user}],
        }
        if self.response_format == "json_schema":
            body["response_format"] = {
                "type": "json_schema",
                "json_schema": {"name": "radar_verdict", "strict": True, "schema": schema},
            }
        elif self.response_format == "json_object":
            body["response_format"] = {"type": "json_object"}
        return body

    async def complete(self, system: str, user: str, *, schema: dict[str, Any], max_tokens: int) -> Completion:
        headers = {"Content-Type": "application/json"}
        if self.api_key:
            headers["Authorization"] = f"Bearer {self.api_key}"
        try:
            resp = await self.client.post(
                self.url,
                headers=headers,
                timeout=self.timeout_s,
                content=json.dumps(self.payload(system, user, schema, max_tokens)),
            )
        except httpx.HTTPError as exc:
            raise ProviderError(f"openai_compat transport error: {type(exc).__name__}") from exc
        if resp.status_code != 200:
            raise status_error(self.name, resp.status_code, resp.text)
        try:
            data = resp.json()
            choice = data["choices"][0]
        except (ValueError, KeyError, IndexError, TypeError, AttributeError) as exc:
            raise ProviderError("openai_compat: malformed response body", retryable=True) from exc
        content = (choice.get("message") or {}).get("content")
        finish = choice.get("finish_reason")
        return Completion(
            content=content if isinstance(content, str) and content.strip() else None,
            truncated=finish == "length",
            model=str(data.get("model") or self.model),
            raw_finish_reason=finish,
        )
