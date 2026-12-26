"""Provider contract: one completion call that returns raw content plus why it stopped.

Adapters only speak HTTP (httpx). They never validate the verdict and never retry; the LLMSynthesizer
owns validation, the token-budget policy and the fallback to the deterministic RuleSynthesizer.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Protocol


class ProviderError(RuntimeError):
    """A failed call. ``retryable`` is true for timeouts, 429 and 5xx."""

    def __init__(self, message: str, *, retryable: bool = True) -> None:
        super().__init__(message)
        self.retryable = retryable


@dataclass(frozen=True)
class Completion:
    content: str | None  # the JSON text (or None when the model produced nothing usable)
    truncated: bool  # stopped because of the token budget
    model: str
    raw_finish_reason: str | None = None


class LLMProvider(Protocol):
    name: str
    model: str

    async def complete(self, system: str, user: str, *, schema: dict[str, Any], max_tokens: int) -> Completion: ...


def status_error(provider: str, status: int, body: str) -> ProviderError:
    return ProviderError(f"{provider} HTTP {status}: {body[:200]}", retryable=status == 429 or status >= 500)
