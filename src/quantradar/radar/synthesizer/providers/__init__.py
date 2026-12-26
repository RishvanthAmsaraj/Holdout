"""LLM provider adapters (OpenAI-compatible, Anthropic, Gemini). Plain HTTP via httpx; no vendor SDKs."""

from __future__ import annotations

import httpx

from quantradar.core.config import LLMSettings
from quantradar.radar.synthesizer.providers.anthropic import AnthropicProvider
from quantradar.radar.synthesizer.providers.base import Completion, LLMProvider, ProviderError
from quantradar.radar.synthesizer.providers.gemini import GeminiProvider
from quantradar.radar.synthesizer.providers.openai_compat import OpenAICompatProvider

__all__ = [
    "AnthropicProvider",
    "Completion",
    "GeminiProvider",
    "LLMProvider",
    "OpenAICompatProvider",
    "ProviderError",
    "build_provider",
]


def build_provider(settings: LLMSettings, client: httpx.AsyncClient) -> LLMProvider:
    key = settings.api_key.get_secret_value() if settings.api_key else None
    url = settings.endpoint()
    if settings.provider == "anthropic":
        return AnthropicProvider(url, settings.model, api_key=key, client=client, timeout_s=settings.timeout_s)
    if settings.provider == "gemini":
        return GeminiProvider(url, settings.model, api_key=key, client=client, timeout_s=settings.timeout_s)
    return OpenAICompatProvider(
        url,
        settings.model,
        api_key=key,
        client=client,
        timeout_s=settings.timeout_s,
        response_format=settings.response_format,
    )
