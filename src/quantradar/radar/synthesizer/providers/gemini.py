"""Google Gemini ``generateContent`` with a response schema (OpenAPI subset, so the JSON schema is converted)."""

from __future__ import annotations

import json
from typing import Any

import httpx

from quantradar.radar.synthesizer.providers.base import Completion, ProviderError, status_error


def to_gemini_schema(schema: dict[str, Any]) -> dict[str, Any]:
    """JSON Schema -> Gemini schema: upper-case types, ``nullable`` instead of type unions, no extra keywords."""
    out: dict[str, Any] = {}
    kind = schema.get("type")
    if isinstance(kind, list):
        non_null = [k for k in kind if k != "null"]
        out["nullable"] = "null" in kind
        kind = non_null[0] if non_null else "string"
    if kind:
        out["type"] = str(kind).upper()
    for key in ("enum", "description", "minimum", "maximum", "required"):
        if key in schema:
            out[key] = schema[key]
    if "properties" in schema:
        out["properties"] = {k: to_gemini_schema(v) for k, v in schema["properties"].items()}
    if "items" in schema:
        out["items"] = to_gemini_schema(schema["items"])
    if "maxItems" in schema:
        out["maxItems"] = str(schema["maxItems"])
    return out


class GeminiProvider:
    name = "gemini"

    def __init__(
        self, base_url: str, model: str, *, api_key: str | None, client: httpx.AsyncClient, timeout_s: float = 90.0
    ) -> None:
        self.url = f"{base_url.rstrip('/')}/v1beta/models/{model}:generateContent"
        self.model, self.api_key, self.client, self.timeout_s = model, api_key, client, timeout_s

    def payload(self, system: str, user: str, schema: dict[str, Any], max_tokens: int) -> dict[str, Any]:
        return {
            "systemInstruction": {"parts": [{"text": system}]},
            "contents": [{"role": "user", "parts": [{"text": user}]}],
            "generationConfig": {
                "temperature": 0,
                "maxOutputTokens": max_tokens,
                "responseMimeType": "application/json",
                "responseSchema": to_gemini_schema(schema),
            },
        }

    async def complete(self, system: str, user: str, *, schema: dict[str, Any], max_tokens: int) -> Completion:
        if not self.api_key:
            raise ProviderError("gemini: no API key configured (QR_RADAR__LLM__API_KEY)", retryable=False)
        headers = {"x-goog-api-key": self.api_key, "Content-Type": "application/json"}
        try:
            resp = await self.client.post(
                self.url,
                headers=headers,
                timeout=self.timeout_s,
                content=json.dumps(self.payload(system, user, schema, max_tokens)),
            )
        except httpx.HTTPError as exc:
            raise ProviderError(f"gemini transport error: {type(exc).__name__}") from exc
        if resp.status_code != 200:
            raise status_error(self.name, resp.status_code, resp.text)
        try:
            data = resp.json()
            cand = data["candidates"][0]
        except (ValueError, KeyError, IndexError, TypeError, AttributeError) as exc:
            raise ProviderError("gemini: malformed response body") from exc
        parts = (cand.get("content") or {}).get("parts") or []
        text = "".join(p.get("text", "") for p in parts if isinstance(p, dict))
        finish = cand.get("finishReason")
        return Completion(
            content=text if text.strip() else None,
            truncated=finish == "MAX_TOKENS",
            model=str(data.get("modelVersion") or self.model),
            raw_finish_reason=finish,
        )
