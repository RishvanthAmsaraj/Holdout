"""Typed MCP tool results (audit R2-19): the published ``outputSchema`` of every tool comes from these
TypedDicts, so a client (and the transport test) can validate a result against real required keys and
types, not ``{"type": "object"}``.

Nested blocks whose shape varies with the data (technicals, ratios, regime inputs) stay open objects; their
fields are documented in SPEC §4.7.
"""

from __future__ import annotations

from typing import Any, Literal, NotRequired, TypedDict

AssetClassName = Literal["crypto", "equity"]
DirectionName = Literal["long", "short", "neutral"]


class Levels(TypedDict):
    entry: float | None
    stop: float | None
    target: float | None


class SignalText(TypedDict):
    thesis: str


class SignalView(TypedDict):
    signal_id: str
    symbol: str
    asset_class: AssetClassName
    direction: DirectionName
    conviction: float
    horizon: str
    levels: Levels
    as_of: str  # collection finished: the newest input is no newer than this
    known_at: str  # the signal existed from here on (the later of as_of and its synthesis); act on this
    age_s: int  # seconds since known_at
    synthesizer: str
    external_text: SignalText
    injection_flags: NotRequired[list[str]]
    attribution: NotRequired[dict[str, float]]
    freshness_s: NotRequired[dict[str, float]]
    provenance: NotRequired[dict[str, Any]]
    trigger_closed: NotRequired[bool]
    trimmed: NotRequired[bool]


class AlertText(TypedDict, total=False):
    thesis: str
    sections: dict[str, list[Any]]


class AlertView(TypedDict):
    alert_id: str
    kind: Literal["signal", "trigger", "digest"]
    title: str
    as_of: str
    created_at: str
    symbol: NotRequired[str]
    direction: NotRequired[DirectionName | None]
    conviction: NotRequired[float | None]
    horizon: NotRequired[str | None]
    signal_id: NotRequired[str | None]
    levels: NotRequired[Levels]
    trigger: NotRequired[dict[str, Any]]
    external_text: NotRequired[AlertText]
    track_record: NotRequired[dict[str, Any]]
    trimmed: NotRequired[bool]


class QuerySignalsResult(TypedDict):
    as_of: str
    external_text_notice: str
    count: int
    signals: list[SignalView]
    next_cursor: str | None
    truncated: bool
    hint: NotRequired[str]
    detail_trimmed: NotRequired[str]


class HistoryPoint(TypedDict):
    as_of: str
    known_at: str
    direction: DirectionName
    conviction: float


class TrackRecord24h(TypedDict):
    n: int
    n_unscored: int
    hit_rate_net: float | None
    mean_net_return: float | None
    note: str


class DossierText(TypedDict):
    news: list[dict[str, Any]]
    social: list[dict[str, Any]]
    disclosures: list[dict[str, Any]]


class DossierResult(TypedDict):
    as_of: str
    external_text_notice: str
    symbol: str
    asset_class: str
    latest_signal: SignalView | None
    signal_history: list[HistoryPoint]
    technicals: dict[str, Any]
    ratios: dict[str, Any]
    track_record_24h: TrackRecord24h
    external_text: DossierText
    detail_trimmed: NotRequired[str]


class WatchEntry(TypedDict):
    symbol: str
    asset_class: str


class WatchlistResult(TypedDict):
    as_of: str
    external_text_notice: str
    watchlist: list[WatchEntry]
    writes_enabled: NotRequired[bool]
    action: NotRequired[Literal["add", "remove"]]
    symbol: NotRequired[str]
    changed: NotRequired[bool]


class FearGreed(TypedDict):
    value: Any
    classification: Any
    as_of: str


class RegimeResult(TypedDict):
    as_of: str
    external_text_notice: str
    asset_class: AssetClassName
    regime: str
    explanation: list[str]
    inputs: NotRequired[dict[str, Any]]
    sources: NotRequired[list[str]]
    method: NotRequired[str]
    fear_greed: NotRequired[FearGreed]


class AlertsResult(TypedDict):
    as_of: str
    external_text_notice: str
    consumer_id: str
    alerts: list[AlertView]
    count: int
    has_more: bool
    truncated: bool
    cursor_advanced: bool
    note: NotRequired[str]
    detail_trimmed: NotRequired[str]


class ProposalResult(TypedDict):
    as_of: str
    proposal_id: str
    status: Literal["waiting"]
    expires_at: str
    note: str
