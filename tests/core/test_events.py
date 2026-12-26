import json
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from pathlib import Path

import pytest
from pydantic import ValidationError

from quantradar.core import events as ev
from quantradar.core.ids import is_ulid
from quantradar.core.types import AssetClass, Direction, Side

T0 = datetime(2026, 1, 5, 21, tzinfo=UTC)
ROOT = Path(__file__).resolve().parents[2]


def bar(**kw: object) -> ev.MarketBarEvent:
    base = dict(
        ts_event=T0,
        source="t",
        symbol="AAPL",
        timeframe="1d",
        bar_start=T0 - timedelta(hours=6),
        bar_end=T0,
        open=10,
        high=11,
        low=9,
        close=10.5,
        volume=100,
        knowledge_ts=T0,
    )
    base.update(kw)
    return ev.MarketBarEvent(**base)  # type: ignore[arg-type]


def samples() -> list[ev.Envelope]:
    prov = ev.Provenance(synthesizer="rules")
    return [
        bar(),
        ev.TickEvent(ts_event=T0, source="t", symbol="BTC", bid=1, ask=2),
        ev.RadarSignalEvent(
            ts_event=T0,
            source="t",
            symbol="BTC",
            asset_class=AssetClass.CRYPTO,
            direction=Direction.LONG,
            conviction=0.7,
            provenance=prov,
            as_of=T0,
        ),
        ev.RadarAlertEvent(ts_event=T0, source="t", kind="digest", sections={"movers": ["BTC +2%"]}, as_of=T0),
        ev.StrategyIntentEvent(
            ts_event=T0, source="t", strategy_id="m", symbol="AAPL", side=Side.BUY, quantity=Decimal("10.5")
        ),
        ev.RiskDecisionEvent(
            ts_event=T0,
            source="t",
            intent_id="x",
            decision="REJECT",
            rule_results=[ev.RuleResult(rule="max_order_notional", passed=False)],
        ),
        ev.OrderEvent(
            ts_event=T0,
            source="t",
            order_id="o",
            client_order_id="c",
            intent_id="i",
            broker="sim",
            symbol="AAPL",
            side=Side.BUY,
            quantity=Decimal(1),
            order_type="market",
            status="NEW",
        ),
        ev.FillEvent(
            ts_event=T0,
            source="t",
            order_id="o",
            symbol="AAPL",
            side=Side.BUY,
            quantity=Decimal(1),
            price=Decimal("187.12345678"),
            fees=Decimal("0.01"),
        ),
        ev.KillSwitchEvent(ts_event=T0, source="t", action="ENGAGE", actor="op", reason="test"),
        ev.MissingDataEvent(ts_event=T0, source="t", symbol="X", dataset="bars", start=T0, end=T0, reason="gap"),
    ]


def test_every_event_type_is_covered() -> None:
    assert {type(e).__name__ for e in samples()} == set(ev.EVENT_TYPES)


@pytest.mark.parametrize("event", samples(), ids=lambda e: type(e).__name__)
def test_lossless_json_round_trip(event: ev.Envelope) -> None:
    again = ev.parse_event(event.model_dump_json())
    assert again == event and type(again) is type(event)
    assert is_ulid(event.event_id)


def test_decimal_survives_exactly() -> None:
    fill = samples()[7]
    assert '"187.12345678"' in fill.model_dump_json()
    assert ev.parse_event(fill.model_dump_json()).price == Decimal("187.12345678")  # type: ignore[attr-defined]


def test_naive_datetimes_rejected() -> None:
    with pytest.raises(ValidationError):
        bar(ts_event=datetime(2026, 1, 5))


def test_events_are_frozen_and_closed() -> None:
    b = bar()
    with pytest.raises(ValidationError):
        b.close = 1  # type: ignore[misc]
    with pytest.raises(ValidationError):
        bar(extra_field=1)


def test_bar_invariants() -> None:
    with pytest.raises(ValidationError):
        bar(high=9.5)
    with pytest.raises(ValidationError):
        bar(knowledge_ts=T0 - timedelta(minutes=1))  # cannot be known before it closes


def test_intent_requires_exactly_one_size() -> None:
    with pytest.raises(ValidationError):
        ev.StrategyIntentEvent(ts_event=T0, source="t", strategy_id="m", symbol="A", side=Side.BUY)
    with pytest.raises(ValidationError):
        ev.StrategyIntentEvent(
            ts_event=T0,
            source="t",
            strategy_id="m",
            symbol="A",
            side=Side.BUY,
            quantity=Decimal(1),
            target_weight=Decimal("0.1"),
        )


def test_schemas_match_checked_in_files() -> None:
    assert ev.check_schemas(ROOT / "schemas") == []


def test_schema_drift_is_detected(tmp_path: Path) -> None:
    ev.write_schemas(tmp_path)
    p = tmp_path / "FillEvent.json"
    data = json.loads(p.read_text())
    data["title"] = "changed"
    p.write_text(json.dumps(data))
    assert any("drift" in m for m in ev.check_schemas(tmp_path))


@pytest.mark.parametrize("value", [float("nan"), float("inf"), -1.0, 0.0])
def test_bars_reject_non_finite_or_non_positive_prices(value: float) -> None:
    """R1-26: NaN used to pass the OHLC consistency check because NaN comparisons are false."""
    from quantradar.core.events import MarketBarEvent

    t = datetime(2026, 1, 1, tzinfo=UTC)
    with pytest.raises(ValidationError):
        MarketBarEvent(
            ts_event=t,
            source="t",
            symbol="X",
            timeframe="1d",
            bar_start=t,
            bar_end=t + timedelta(days=1),
            open=1.0,
            high=2.0,
            low=0.5,
            close=value,
            volume=1.0,
            knowledge_ts=t + timedelta(days=1),
        )


def test_ulids_stay_monotonic_when_the_clock_steps_back(monkeypatch: pytest.MonkeyPatch) -> None:
    import quantradar.core.ids as ids

    stamps = iter([2_000_000_000_000_000_000, 1_000_000_000_000_000_000, 1_000_000_000_000_000_000])
    monkeypatch.setattr(ids.time, "time_ns", lambda: next(stamps))
    a, b, c = ids.new_ulid(), ids.new_ulid(), ids.new_ulid()
    assert a < b < c
