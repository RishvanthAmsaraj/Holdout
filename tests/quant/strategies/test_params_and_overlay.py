"""P3-02: every parameter changes output (ST3), explicit ensemble votes (ST2) and the radar overlay only
using signals known at the bar."""

from __future__ import annotations

from datetime import timedelta
from typing import Any

import numpy as np
import pandas as pd
import pytest

from quantradar.core.events import AssetClass, Direction, Provenance, RadarSignalEvent
from quantradar.quant.strategies import build_strategy, builtin_strategies
from quantradar.quant.strategies.base import with_symbol
from quantradar.quant.strategies.radar_overlay import RadarOverlay


def signal(ts: pd.Timestamp, direction: Direction, conviction: float, symbol: str = "ASSET") -> RadarSignalEvent:
    t = ts.tz_localize("UTC") if ts.tz is None else ts
    return RadarSignalEvent(
        ts_event=t,
        source="test",
        symbol=symbol,
        asset_class=AssetClass.EQUITY,
        direction=direction,
        conviction=conviction,
        provenance=Provenance(synthesizer="rules"),
        as_of=t,
    )


def overlay_signals(frame: pd.DataFrame) -> list[RadarSignalEvent]:
    rng = np.random.default_rng(0)
    out = []
    for i in range(60, len(frame), 9):
        hours = float(rng.choice([0, 30, 60]))
        out.append(
            signal(
                frame.index[i] - timedelta(hours=hours),
                Direction.LONG if rng.random() < 0.5 else Direction.SHORT,
                float(rng.choice([0.55, 0.7, 0.95])),
            )
        )
    return out


# one changed value per parameter, kept on each class (``param_variant``, which the look-ahead audit also
# runs); the test fails if a parameter is missing there or changes nothing (ST3)
CHANGES: dict[str, dict[str, Any]] = {
    sid: {**cls.param_variant, **cls.param_changes} for sid, cls in builtin_strategies().items()
}


def _targets(sid: str, frame: pd.DataFrame, **params: Any) -> np.ndarray:
    s = build_strategy(sid, **params)
    frame = with_symbol(frame, "ASSET")
    if isinstance(s, RadarOverlay):
        s = s.with_radar(overlay_signals(frame))
    return np.asarray(s.target_positions(frame), dtype=float)  # type: ignore[attr-defined]


def test_every_builtin_parameter_is_covered() -> None:
    for sid, cls in builtin_strategies().items():
        assert set(CHANGES[sid]) == set(cls.Params.model_fields), sid


@pytest.mark.parametrize(("sid", "param"), [(s, p) for s, ch in sorted(CHANGES.items()) for p in ch])
def test_each_parameter_changes_output(sid: str, param: str, bars: pd.DataFrame, planted: pd.DataFrame) -> None:
    frame = planted if sid in {"feature_sign", "forecast_sign"} else bars
    base = _targets(sid, frame)
    changed = _targets(sid, frame, **{param: CHANGES[sid][param]})
    assert not np.array_equal(base, changed), f"{sid}.{param} leaves the output unchanged"


def test_overlay_uses_signals_only_once_known(bars: pd.DataFrame) -> None:
    bars = with_symbol(bars, "ASSET")
    long_only = build_strategy("momentum", threshold=0.0)
    base = long_only.mask_warmup(long_only.target_positions(bars))  # type: ignore[attr-defined]
    t = int(np.flatnonzero(base[100:] != 0)[0]) + 100
    sign = Direction.SHORT if base[t] > 0 else Direction.LONG  # opposes the base: the gate flattens
    sig = signal(bars.index[t] + timedelta(hours=1), sign, 0.9)
    ov = RadarOverlay(base_strategy=long_only, signals=[sig], max_age_hours=240.0)
    out = ov.target_positions(bars)
    assert out[t] == base[t]  # as_of is after bar t: not usable at t
    assert out[t + 1] == 0.0 or base[t + 1] * (1 if sign == Direction.LONG else -1) > 0
    # the event path agrees bar by bar
    from quantradar.quant.strategies.base import replay_targets

    assert np.array_equal(
        replay_targets(RadarOverlay(base_strategy=long_only, signals=[sig], max_age_hours=240.0), bars), out
    )


def test_overlay_ignores_stale_and_weak_signals(bars: pd.DataFrame) -> None:
    bars = with_symbol(bars, "ASSET")
    long_only = build_strategy("momentum", threshold=0.0)
    base = long_only.mask_warmup(long_only.target_positions(bars))  # type: ignore[attr-defined]
    t = int(np.flatnonzero(base[100:] != 0)[0]) + 100
    sign = Direction.SHORT if base[t] > 0 else Direction.LONG
    weak = signal(bars.index[t - 1], sign, 0.3)
    stale = signal(bars.index[t] - timedelta(hours=100), sign, 0.9)
    assert RadarOverlay(base_strategy=long_only, signals=[weak]).target_positions(bars)[t] == base[t]
    assert RadarOverlay(base_strategy=long_only, signals=[stale], max_age_hours=72).target_positions(bars)[t] == base[t]
    other = signal(bars.index[t - 1], sign, 0.9, symbol="OTHER")
    assert RadarOverlay(base_strategy=long_only, signals=[other]).target_positions(bars)[t] == base[t]
