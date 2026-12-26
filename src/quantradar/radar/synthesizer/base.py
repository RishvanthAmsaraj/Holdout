"""SignalSynthesizer protocol, the strict LLM verdict schema, and shared post-validation.

LLM output is untrusted: it is validated against ``LLMVerdict`` (booleans are not numbers), levels that
contradict the direction are dropped, and sizing suggestions are neither requested nor kept (extra keys are ignored).
A synthesizer produces a ``RadarSignalEvent``; it never produces an order or a position size.
"""

from __future__ import annotations

from typing import Any, Literal, Protocol

from pydantic import BaseModel, ConfigDict, Field, field_validator

from quantradar.core.events import Levels, RadarSignalEvent
from quantradar.core.types import Direction
from quantradar.radar.context import SymbolContext
from quantradar.radar.sanitize import sanitize_text


class SignalSynthesizer(Protocol):
    name: str

    async def synthesize(self, ctx: SymbolContext) -> RadarSignalEvent: ...


def _no_bool(value: Any) -> Any:
    if isinstance(value, bool):
        raise ValueError("booleans are not numbers")
    return value


def _short_list(value: Any) -> Any:
    if isinstance(value, list):
        return [str(v) for v in value[:5]]
    return value


class LLMVerdict(BaseModel):
    """What a model may say. Numbers are strict (no booleans, no numeric strings)."""

    model_config = ConfigDict(extra="ignore")

    action: Literal["long", "short", "hold", "none"]
    conviction: float = Field(ge=0.0, le=1.0, strict=True)
    thesis: str = Field(min_length=1, max_length=2000)
    hold_window: str = "n/a"
    entry: float | None = Field(default=None, strict=True)
    stop: float | None = Field(default=None, strict=True)
    target: float | None = Field(default=None, strict=True)
    catalysts: list[str] = Field(default_factory=list)
    risks: list[str] = Field(default_factory=list)

    _strict_numbers = field_validator("conviction", "entry", "stop", "target", mode="before")(_no_bool)
    _lists = field_validator("catalysts", "risks", mode="before")(_short_list)


VERDICT_JSON_SCHEMA: dict[str, Any] = {
    "type": "object",
    "additionalProperties": False,
    "required": ["action", "conviction", "thesis", "hold_window", "entry", "stop", "target", "catalysts", "risks"],
    "properties": {
        "action": {"type": "string", "enum": ["long", "short", "hold", "none"]},
        "conviction": {"type": "number", "minimum": 0, "maximum": 1},
        "thesis": {"type": "string"},
        "hold_window": {"type": "string"},
        "entry": {"type": ["number", "null"]},
        "stop": {"type": ["number", "null"]},
        "target": {"type": ["number", "null"]},
        "catalysts": {"type": "array", "items": {"type": "string"}, "maxItems": 3},
        "risks": {"type": "array", "items": {"type": "string"}, "maxItems": 3},
    },
}


def consistent_levels(direction: Direction, entry: float | None, stop: float | None, target: float | None) -> Levels:
    if direction is Direction.LONG and None not in (entry, stop, target) and stop < entry < target:  # type: ignore[operator]
        return Levels(entry=entry, stop=stop, target=target)
    if direction is Direction.SHORT and None not in (entry, stop, target) and stop > entry > target:  # type: ignore[operator]
        return Levels(entry=entry, stop=stop, target=target)
    return Levels()


def direction_of(action: str) -> Direction:
    return {"long": Direction.LONG, "short": Direction.SHORT}.get(action, Direction.NEUTRAL)


def clean_thesis(text: str, max_len: int = 600) -> tuple[str, list[str]]:
    return sanitize_text(text, max_len=max_len)
