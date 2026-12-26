"""Typed domain events (Pydantic v2, frozen, extra=forbid) and their exported JSON Schemas.

Market data and research values are floats; anything that touches money in the execution path
(intents, orders, fills) is ``Decimal`` and serialises losslessly as a string.

Run ``python -m quantradar.core.events --write-schemas schemas/`` after changing a model and
``--check-schemas schemas/`` in CI (non-zero exit on drift).
"""

from __future__ import annotations

import argparse
import json
import sys
from datetime import datetime
from decimal import Decimal
from pathlib import Path
from typing import Annotated, Any, Literal

from pydantic import AfterValidator, BaseModel, ConfigDict, Field, TypeAdapter, model_validator

from quantradar.core.clock import ensure_utc, utcnow
from quantradar.core.ids import new_ulid
from quantradar.core.types import (
    AssetClass,
    Decision,
    Direction,
    ExecutionMode,
    OrderStatus,
    OrderType,
    Origin,
    Side,
    TimeInForce,
)

UTCDatetime = Annotated[datetime, AfterValidator(ensure_utc)]


class Envelope(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    event_id: str = Field(default_factory=new_ulid)
    schema_version: Literal[1] = 1
    ts_event: UTCDatetime
    ts_ingest: UTCDatetime = Field(default_factory=utcnow)
    source: str
    correlation_id: str | None = None
    causation_id: str | None = None


class MarketBarEvent(Envelope):
    event_type: Literal["MarketBarEvent"] = "MarketBarEvent"
    symbol: str
    venue: str = ""
    timeframe: str
    bar_start: UTCDatetime
    bar_end: UTCDatetime
    open: float = Field(gt=0, allow_inf_nan=False)
    high: float = Field(gt=0, allow_inf_nan=False)
    low: float = Field(gt=0, allow_inf_nan=False)
    close: float = Field(gt=0, allow_inf_nan=False)
    volume: float = Field(ge=0, allow_inf_nan=False)
    adjusted: Literal[False] = False
    is_final: bool = True
    knowledge_ts: UTCDatetime

    @model_validator(mode="after")
    def _ohlc(self) -> MarketBarEvent:
        if not (self.low <= min(self.open, self.close) and self.high >= max(self.open, self.close)):
            raise ValueError("inconsistent OHLC")
        if self.bar_end <= self.bar_start:
            raise ValueError("bar_end must be after bar_start")
        if self.knowledge_ts < self.bar_end:
            raise ValueError("a bar cannot be known before it closes")
        return self


class TickEvent(Envelope):
    event_type: Literal["TickEvent"] = "TickEvent"
    symbol: str
    bid: float | None = Field(default=None, gt=0, allow_inf_nan=False)
    ask: float | None = Field(default=None, gt=0, allow_inf_nan=False)
    last: float | None = Field(default=None, gt=0, allow_inf_nan=False)
    bid_size: float | None = Field(default=None, ge=0, allow_inf_nan=False)
    ask_size: float | None = Field(default=None, ge=0, allow_inf_nan=False)

    @model_validator(mode="after")
    def _spread(self) -> TickEvent:
        if self.bid is not None and self.ask is not None and self.bid > self.ask:
            raise ValueError("crossed quote: bid > ask")
        return self


class Provenance(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")
    collectors: list[str] = Field(default_factory=list)
    content_hashes: list[str] = Field(default_factory=list)
    synthesizer: str
    model: str | None = None
    prompt_hash: str | None = None
    response_hash: str | None = None


class Levels(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")
    entry: float | None = None
    stop: float | None = None
    target: float | None = None


class RadarSignalEvent(Envelope):
    event_type: Literal["RadarSignalEvent"] = "RadarSignalEvent"
    signal_id: str = Field(default_factory=new_ulid)
    symbol: str
    asset_class: AssetClass
    direction: Direction
    conviction: float = Field(ge=0.0, le=1.0)
    horizon: str = "n/a"
    levels: Levels = Field(default_factory=Levels)
    thesis: str = Field(default="", max_length=2000)
    attribution: dict[str, float] = Field(default_factory=dict)
    provenance: Provenance
    as_of: UTCDatetime
    freshness_s: dict[str, float] = Field(default_factory=dict)
    injection_flags: list[str] = Field(default_factory=list)


class TriggerInfo(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")
    signal_id: str
    trigger: Literal["STOP", "TARGET"]
    level: float
    observed_price: float
    crossed_at: UTCDatetime


class TrackRecord(BaseModel):
    """Forward-return record of a symbol's directional signals. ``n`` were scored; ``n_unscored`` had no recorded
    price at entry or exit and are reported, not dropped, so a reader can see how much of the record is missing."""

    model_config = ConfigDict(frozen=True, extra="forbid")
    n: int = 0
    n_unscored: int = 0
    hit_rate_net: float | None = None
    psr: float | None = None
    horizon: str = "24h"


class RadarAlertEvent(Envelope):
    """Typed alert contract ``radar.alert.v1``. Sinks render it; the engine never pre-formats chat text."""

    event_type: Literal["RadarAlertEvent"] = "RadarAlertEvent"
    alert_id: str = Field(default_factory=new_ulid)
    kind: Literal["signal", "trigger", "digest"]
    signal_id: str | None = None  # the signal this alert is about (signal and trigger alerts)
    symbol: str | None = None
    direction: Direction | None = None
    conviction: float | None = Field(default=None, ge=0.0, le=1.0)
    horizon: str = "n/a"
    levels: Levels = Field(default_factory=Levels)
    thesis: str = Field(default="", max_length=2000)
    trigger: TriggerInfo | None = None
    sections: dict[str, list[str]] = Field(default_factory=dict)  # digest content, already sanitised
    provenance: Provenance | None = None
    track_record: TrackRecord | None = None
    as_of: UTCDatetime


class StrategyIntentEvent(Envelope):
    event_type: Literal["StrategyIntentEvent"] = "StrategyIntentEvent"
    intent_id: str = Field(default_factory=new_ulid)
    strategy_id: str
    strategy_version: str = "0"
    strategy_params_hash: str = Field(default="", max_length=64)  # which parameter set decided ("": not said)
    origin: Origin = Origin.STRATEGY
    symbol: str
    asset_class: AssetClass = AssetClass.EQUITY
    side: Side
    quantity: Decimal | None = Field(default=None, gt=0)
    target_weight: Decimal | None = None
    order_type: OrderType = OrderType.MARKET
    limit_price: Decimal | None = Field(default=None, gt=0)
    stop_price: Decimal | None = Field(default=None, gt=0)
    tif: TimeInForce = TimeInForce.DAY
    hypothesis: str = ""
    attribution: dict[str, float] = Field(default_factory=dict)
    mode: ExecutionMode = ExecutionMode.SHADOW

    @model_validator(mode="after")
    def _sizing(self) -> StrategyIntentEvent:
        if (self.quantity is None) == (self.target_weight is None):
            raise ValueError("exactly one of quantity or target_weight is required")
        if self.order_type in (OrderType.LIMIT, OrderType.STOP_LIMIT) and self.limit_price is None:
            raise ValueError("limit orders need limit_price")
        if self.order_type in (OrderType.STOP, OrderType.STOP_LIMIT) and self.stop_price is None:
            raise ValueError("stop orders need stop_price")
        return self


class RuleResult(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")
    rule: str
    passed: bool
    hard: bool = True
    value: float | None = None
    limit: float | None = None
    message: str = ""


class ContextBundle(BaseModel):
    """Everything a human needs to approve or reject an order that tripped a soft limit."""

    model_config = ConfigDict(frozen=True, extra="forbid")
    proposed_order: dict[str, Any]
    tripped_rules: list[RuleResult]
    current_exposure: dict[str, float]
    radar_sentiment_summary: list[dict[str, Any]] = Field(default_factory=list)
    worst_case_loss_estimate: float
    worst_case_basis: str = ""  # what the estimate rests on; a guess says that it is one
    regime: str | None = None
    expires_at: UTCDatetime


class RiskDecisionEvent(Envelope):
    event_type: Literal["RiskDecisionEvent"] = "RiskDecisionEvent"
    intent_id: str
    decision: Decision
    rule_results: list[RuleResult]
    context_bundle: ContextBundle | None = None
    approved_order_id: str | None = None


class OrderEvent(Envelope):
    event_type: Literal["OrderEvent"] = "OrderEvent"
    order_id: str
    client_order_id: str
    intent_id: str
    broker: str
    symbol: str
    side: Side
    quantity: Decimal = Field(gt=0)
    order_type: OrderType
    limit_price: Decimal | None = None
    stop_price: Decimal | None = None
    status: OrderStatus
    filled_quantity: Decimal = Decimal(0)
    avg_fill_price: Decimal | None = None
    reason: str = ""


class FillEvent(Envelope):
    event_type: Literal["FillEvent"] = "FillEvent"
    fill_id: str = Field(default_factory=new_ulid)
    order_id: str
    symbol: str
    side: Side
    quantity: Decimal = Field(gt=0)
    price: Decimal = Field(gt=0)
    fees: Decimal = Decimal(0)
    liquidity: Literal["maker", "taker", "simulated"] = "simulated"


class KillSwitchEvent(Envelope):
    event_type: Literal["KillSwitchEvent"] = "KillSwitchEvent"
    action: Literal["ENGAGE", "CLEAR"]
    actor: str
    reason: str
    cancelled_order_ids: list[str] = Field(default_factory=list)
    flattened: bool = False


class MissingDataEvent(Envelope):
    event_type: Literal["MissingDataEvent"] = "MissingDataEvent"
    symbol: str
    dataset: str
    start: UTCDatetime
    end: UTCDatetime
    reason: str


EVENT_TYPES: dict[str, type[Envelope]] = {
    cls.__name__: cls
    for cls in (
        MarketBarEvent,
        TickEvent,
        RadarSignalEvent,
        RadarAlertEvent,
        StrategyIntentEvent,
        RiskDecisionEvent,
        OrderEvent,
        FillEvent,
        KillSwitchEvent,
        MissingDataEvent,
    )
}

AnyEvent = Annotated[
    MarketBarEvent
    | TickEvent
    | RadarSignalEvent
    | RadarAlertEvent
    | StrategyIntentEvent
    | RiskDecisionEvent
    | OrderEvent
    | FillEvent
    | KillSwitchEvent
    | MissingDataEvent,
    Field(discriminator="event_type"),
]
_ADAPTER: TypeAdapter[Any] = TypeAdapter(AnyEvent)


def parse_event(data: str | bytes | dict[str, Any]) -> Envelope:
    """Parse any event from JSON (or a dict) using the ``event_type`` discriminator."""
    if isinstance(data, dict):
        return _ADAPTER.validate_python(data)
    return _ADAPTER.validate_json(data)


def schemas() -> dict[str, dict[str, Any]]:
    return {name: cls.model_json_schema() for name, cls in sorted(EVENT_TYPES.items())}


def write_schemas(directory: Path) -> list[Path]:
    directory.mkdir(parents=True, exist_ok=True)
    written = []
    for name, schema in schemas().items():
        path = directory / f"{name}.json"
        path.write_text(json.dumps(schema, indent=2, sort_keys=True) + "\n", encoding="utf-8")
        written.append(path)
    return written


def check_schemas(directory: Path) -> list[str]:
    """Return a list of drift messages (empty when the checked-in schemas match the models)."""
    problems = []
    expected = schemas()
    for name, schema in expected.items():
        path = directory / f"{name}.json"
        if not path.is_file():
            problems.append(f"missing schema file {path}")
        elif json.loads(path.read_text(encoding="utf-8")) != schema:
            problems.append(f"schema drift: {path} (run --write-schemas)")
    for path in directory.glob("*.json"):
        if path.stem not in expected:
            problems.append(f"stale schema file {path}")
    return problems


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="python -m quantradar.core.events")
    group = parser.add_mutually_exclusive_group(required=True)
    group.add_argument("--write-schemas", type=Path)
    group.add_argument("--check-schemas", type=Path)
    args = parser.parse_args(argv)
    if args.write_schemas:
        for path in write_schemas(args.write_schemas):
            print(f"wrote {path}")
        return 0
    problems = check_schemas(args.check_schemas)
    for p in problems:
        print(p, file=sys.stderr)
    if not problems:
        print(f"schemas in {args.check_schemas} match the models")
    return 1 if problems else 0


if __name__ == "__main__":
    sys.exit(main())
