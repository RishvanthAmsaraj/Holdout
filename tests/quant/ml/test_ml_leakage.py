"""P3-07 / QP7: fold-local scaling, causal features and labels, purged walk-forward forecasts."""

from __future__ import annotations

import sys

import numpy as np
import pandas as pd
import pytest

from quantradar.data_hub.synthetic import gbm, planted_signal
from quantradar.quant.audit.lookahead import PERTURBATIONS, audit_features, audit_strategy, perturb_after
from quantradar.quant.backtest.engine import BacktestEngine
from quantradar.quant.ml.baselines import ForecastSign, walk_forward_predict
from quantradar.quant.ml.dataset import lagged_features, next_return, windows
from quantradar.quant.ml.scalers import FoldScaler, fold_scaler_state


def test_scaler_state_ignores_bars_after_the_fold() -> None:
    x = gbm(400, seed=2)[["close", "volume"]].to_numpy()
    rng = np.random.default_rng(0)
    for t in (50, 200, 398):
        base = fold_scaler_state(x, t)
        y = x.copy()
        y[t + 1 :] *= rng.uniform(0.5, 2.0, y[t + 1 :].shape)
        assert fold_scaler_state(y, t) == base
    s = FoldScaler().fit(x[:100])
    z = s.transform(x[:100])
    assert np.allclose(z.mean(axis=0), 0, atol=1e-9) and np.allclose(z.std(axis=0), 1, atol=1e-9)
    with pytest.raises(RuntimeError):
        FoldScaler().transform(x)
    flat = FoldScaler().fit(np.ones((10, 2)))  # zero variance: scale 1, never a division by zero
    assert np.isfinite(flat.transform(np.ones((3, 2)))).all()


def test_features_labels_and_windows_are_aligned() -> None:
    f = gbm(120, seed=3)
    feats, label = lagged_features(f), next_return(f, 1)
    logc = np.log(f["close"].to_numpy())
    assert feats["ret_lag1"].iloc[10] == pytest.approx(logc[10] - logc[9])  # ends at t
    assert feats["ret_lag2"].iloc[10] == pytest.approx(logc[9] - logc[8])
    assert label.iloc[10] == pytest.approx(logc[11] - logc[10])  # starts at t: known only at t+1
    assert np.isnan(label.iloc[-1])
    w = windows(np.arange(10.0), 4)
    assert w.shape == (7, 4, 1) and w[0, :, 0].tolist() == [0, 1, 2, 3] and w[-1, -1, 0] == 9.0
    assert not audit_features("ml_lags", lagged_features, planted_signal(600, seed=2), [150, 300, 450])


def test_walk_forward_forecasts_use_only_the_past() -> None:
    frame = planted_signal(800, seed=5)
    x, y = lagged_features(frame), next_return(frame)
    preds = walk_forward_predict(x, y, train=252, test=21)
    assert np.isnan(preds[:252]).all() and np.isfinite(preds[300:]).all()
    rng = np.random.default_rng(1)
    for how in PERTURBATIONS:
        changed = perturb_after(frame, 400, how, rng)
        again = walk_forward_predict(lagged_features(changed), next_return(changed), train=252, test=21)
        assert np.array_equal(preds[:401], again[:401], equal_nan=True), how
    findings = audit_strategy("forecast_sign", ForecastSign, frame, [300, 500])
    assert not findings


def test_logistic_baseline_and_the_planted_signal() -> None:
    frame = planted_signal(1200, seed=7)
    preds = walk_forward_predict(
        lagged_features(frame).assign(signal=frame["signal"]), next_return(frame), model="logistic", train=252, test=63
    )
    ok = np.isfinite(preds)
    assert ok.sum() > 800 and (np.abs(preds[ok]) <= 1).all()
    nxt = next_return(frame).to_numpy()
    both = ok & np.isfinite(nxt)
    hit = float(np.mean(np.sign(preds[both]) == np.sign(nxt[both])))
    assert hit > 0.5  # the planted column carries real (out-of-sample) information


def test_lstm_forecasts_are_aligned_and_causal() -> None:
    torch = pytest.importorskip("torch")  # the [ml] extra
    from quantradar.quant.ml.lstm_torch import walk_forward_lstm

    torch.set_num_threads(1)
    frame = planted_signal(420, seed=3)
    x, y = lagged_features(frame).fillna(0.0), next_return(frame)
    preds = walk_forward_lstm(x, y, train=252, test=42, lookback=10, epochs=3, seed=0)
    assert np.isnan(preds[:252]).all() and np.isfinite(preds[252:].astype(float)).all()
    changed = perturb_after(frame, 300, "perturb", np.random.default_rng(0))
    again = walk_forward_lstm(
        lagged_features(changed).fillna(0.0), next_return(changed), train=252, test=42, lookback=10, epochs=3, seed=0
    )
    assert np.allclose(preds[:301], again[:301], equal_nan=True)


def test_the_lstm_is_traded_and_audited_like_any_strategy() -> None:
    """The old bot's LSTM never ran from its command line (audit L6). Here it is ``-s forecast_sign -p model=lstm``."""
    pytest.importorskip("torch")
    frame = planted_signal(420, seed=3)

    def lstm() -> ForecastSign:
        return ForecastSign(model="lstm", train=252, test=84)

    assert not audit_strategy("forecast_sign", lstm, frame, [300, 380])
    assert BacktestEngine().run(lstm(), frame).trades
    assert np.isnan(lstm().prepare(frame.iloc[:200])["forecast"]).all()  # too short to train on


def test_without_pytorch_the_lstm_says_what_to_install(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setitem(sys.modules, "torch", None)
    with pytest.raises(ImportError, match="--extra ml"):
        ForecastSign(model="lstm").prepare(planted_signal(300, seed=3))


def test_windows_refuse_bad_lookbacks() -> None:
    with pytest.raises(ValueError):
        windows(np.arange(3.0), 5)
    assert windows(pd.Series(np.arange(5.0)).to_numpy(), 5).shape == (1, 5, 1)
