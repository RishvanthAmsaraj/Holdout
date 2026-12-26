"""P3-08: causal regimes, and a one-line hypothesis plus attribution on every intent."""

from __future__ import annotations

import math

import numpy as np
import pandas as pd
import pytest

from quantradar.data_hub.synthetic import gbm, planted_signal
from quantradar.quant.audit.lookahead import audit_features
from quantradar.quant.explain import Condition, attribution, hypothesis
from quantradar.quant.regime import labels, regime_features, trend_state, vol_percentile
from quantradar.quant.strategies import build_strategy, builtin_strategies
from quantradar.quant.strategies.base import BarContext, frame_columns


def test_regime_features_are_causal() -> None:
    frame = gbm(700, seed=8)
    assert not audit_features("regime", regime_features, frame, [270, 400, 650])


def test_labels_follow_trend_and_volatility() -> None:
    """Wild and flat, then a calm uptrend, then an ever wilder sell-off. Volatility is ranked against the
    trailing year, so calm right after a wild spell is low-vol and a spike after calm is high-vol."""
    n = 700
    idx = pd.bdate_range("2020-01-01", periods=n, tz="UTC")
    t = np.arange(n)
    vol = np.select([t < 260, t < 480], [0.03, 0.005], 0.01 + 0.05 * (t - 480) / 220)
    drift = np.select([t < 260, t < 480], [0.0, 0.004], -0.006)
    close = 100 * np.exp(np.cumsum(drift + vol * np.random.default_rng(0).standard_normal(n)))
    frame = pd.DataFrame(
        {"open": close, "high": close * 1.01, "low": close * 0.99, "close": close, "volume": 1e6}, index=idx
    )
    lab = labels(frame)
    assert all(v is None for v in lab[:219]) and lab[219] is not None  # 200-bar average + 20-bar slope
    assert lab[400] == "low-vol uptrend"  # 140 bars into the calm rally (the 200-bar average has turned up)
    assert lab[600] == lab[-1] == "high-vol downtrend"
    pct = vol_percentile(frame["close"])
    assert np.nanmax(pct) <= 1.0 and np.nanmin(pct) > 0.0
    states = trend_state(frame["close"])
    assert set(np.unique(states[~np.isnan(states)])) <= {-1.0, 0.0, 1.0}


def test_hypothesis_is_one_line_with_conditions_and_regime() -> None:
    conds = [Condition("20-bar momentum", 0.041, ">", 0.02, "{:+.1%}"), Condition("ADX(14)", 31.0, ">", 25.0, "{:.1f}")]
    text = hypothesis(1.0, "AAPL", conds, "low-vol uptrend")
    assert text == "Long AAPL: 20-bar momentum +4.1% (> +2.0%), ADX(14) 31.0 (> 25.0), low-vol uptrend regime"
    assert attribution([*conds, Condition("x", math.nan, ">", 0)]) == {"20-bar momentum": 0.041, "ADX(14)": 31.0}
    with pytest.raises(ValueError):
        Condition("x", 1.0, "~", 0.0)


@pytest.mark.parametrize("sid", sorted(builtin_strategies()))
def test_every_intent_explains_itself(sid: str) -> None:
    frame = planted_signal(700, seed=2)
    s = build_strategy(sid)
    cols, feats, regimes = frame_columns(frame), s.prepare(frame), labels(frame)
    target, intents = 0.0, []
    for t in range(len(frame)):
        out = s.on_bar(BarContext("ASSET", t, frame.index[t], cols, feats, target=target, regime=regimes[t]))
        for intent in out:
            intents.append(intent)
            target = intent.target_weight
    assert intents, sid
    for i in intents:
        assert (
            i.hypothesis
            and "\n" not in i.hypothesis
            and i.hypothesis.split(":")[0].split()[0] in ("Long", "Short", "Flat")
        )
        assert i.attribution and all(math.isfinite(v) for v in i.attribution.values()), (sid, i)
