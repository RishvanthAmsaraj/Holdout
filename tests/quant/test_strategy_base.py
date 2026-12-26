"""P3-01: the strategy contract, the point-in-time BarContext and the event/vectorised parity harness."""

from __future__ import annotations

import numpy as np
import pandas as pd
import pytest

from quantradar.core.events import ExecutionMode, StrategyIntentEvent
from quantradar.quant.strategies import build_strategy, builtin_strategies
from quantradar.quant.strategies.base import (
    BarContext,
    BaseStrategy,
    LookAheadError,
    Strategy,
    StrategyIntent,
    StrategyParams,
    VectorizedStrategy,
    check_parity,
    frame_columns,
    replay_targets,
)


def _ctx(frame: pd.DataFrame, t: int) -> BarContext:
    cols = frame_columns(frame)
    return BarContext("X", t, frame.index[t], cols, {"f": cols["close"] * 2})


def test_bar_context_reads_up_to_t_only(bars: pd.DataFrame) -> None:
    ctx = _ctx(bars, 100)
    assert ctx.close == bars["close"].iloc[100]
    assert ctx.value("close", lag=3) == bars["close"].iloc[97]
    assert ctx.feature("f", lag=1) == 2 * bars["close"].iloc[99]
    assert ctx.at(100) == ctx.close
    hist = ctx.history(5)
    assert list(hist) == list(bars["close"].iloc[96:101])
    with pytest.raises(ValueError):
        hist[0] = 0.0  # read-only view: a strategy cannot rewrite history
    for bad in (lambda: ctx.value("close", lag=-1), lambda: ctx.feature("f", lag=-2), lambda: ctx.at(101)):
        with pytest.raises(LookAheadError):
            bad()
    assert len(ctx.history(10_000)) == 101  # clipped at the start, never extended past t
    assert ctx.feature_history("f", 3)[-1] == ctx.feature("f")


def test_intent_validation_and_event() -> None:
    for kwargs in (
        {"target_weight": float("nan")},
        {"target_weight": 11.0},
        {"target_weight": 1.0, "order_type": "limit"},
        {"target_weight": 1.0, "order_type": "stop"},
        {"target_weight": 1.0, "stop_loss": -1.0},
        {"target_weight": 1.0, "order_type": "iceberg"},
    ):
        with pytest.raises(ValueError):
            StrategyIntent("X", **kwargs)
    intent = StrategyIntent("AAPL", 0.5, hypothesis="h", attribution={"a": 1})
    with pytest.raises(TypeError):
        intent.attribution["b"] = 2.0  # type: ignore[index]
    ev = intent.to_event(
        strategy_id="s",
        strategy_version="1",
        ts=pd.Timestamp("2024-01-02", tz="UTC").to_pydatetime(),
        current_weight=0.0,
    )
    assert isinstance(ev, StrategyIntentEvent)
    assert ev.mode == ExecutionMode.SHADOW


@pytest.mark.parametrize("sid", sorted(builtin_strategies()))
def test_builtins_follow_the_protocol(sid: str) -> None:
    s = build_strategy(sid)
    assert isinstance(s, Strategy)
    assert s.id == sid and s.version and isinstance(s.params, StrategyParams)
    assert s.warmup_bars >= 0


@pytest.mark.parametrize("sid", sorted(builtin_strategies()))
def test_event_and_vectorised_paths_agree(sid: str, bars: pd.DataFrame, planted: pd.DataFrame) -> None:
    s = build_strategy(sid)
    if not isinstance(s, VectorizedStrategy):
        pytest.skip("no vectorised path")
    frame = planted if sid in {"feature_sign", "forecast_sign"} else bars
    report = check_parity(s, frame)
    assert report.ok, report
    assert np.abs(replay_targets(s, frame)).sum() > 0  # the fixture actually trades


def test_parity_harness_catches_a_divergence(bars: pd.DataFrame) -> None:
    class Divergent(BaseStrategy):
        id = "divergent"

        def rule(self, ctx: BarContext) -> tuple[float, str, dict[str, float]]:
            return (1.0 if ctx.t % 7 == 0 else 0.0), "", {}

        def target_positions(self, frame: pd.DataFrame) -> np.ndarray:
            out = (np.arange(len(frame)) % 7 == 0).astype(float)
            out[50] = -1.0
            return out

    report = check_parity(Divergent(), bars)
    assert not report.ok and report.first_mismatch == 50


def test_on_bar_emits_only_on_target_change(bars: pd.DataFrame) -> None:
    s = build_strategy("momentum")
    cols, feats = frame_columns(bars), s.prepare(bars)
    emitted, target = 0, 0.0
    for t in range(len(bars)):
        out = s.on_bar(BarContext("X", t, bars.index[t], cols, feats, target=target))
        if t + 1 < s.warmup_bars:
            assert out == []
        for intent in out:
            assert intent.target_weight != target and intent.hypothesis
            target = intent.target_weight
            emitted += 1
    assert emitted > 5
