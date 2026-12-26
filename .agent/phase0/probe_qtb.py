"""Phase-0 empirical probes for Quant-Trading-Bot (offline, synthetic data only).

Usage: python -I probe_qtb.py /path/to/qtb-scratch-copy
Each probe prints a one-line verdict so the SPEC can cite observed behaviour.
"""
from __future__ import annotations

import io
import logging
import sys
import tempfile
import time
from pathlib import Path

import numpy as np
import pandas as pd

REPO = Path(sys.argv[1]).resolve()
sys.path.insert(0, str(REPO))

from quant_trading_bot.backtester.engine import Backtester  # noqa: E402
from quant_trading_bot.indicators import add_all_indicators, rsi  # noqa: E402
from quant_trading_bot.risk.manager import RiskManager  # noqa: E402
from quant_trading_bot.strategies import (  # noqa: E402
    MeanReversionStrategy,
    MomentumStrategy,
    TrendFollowingStrategy,
)
from quant_trading_bot.strategies.base import Strategy, StrategyMetadata  # noqa: E402


def synthetic(n: int = 400, seed: int = 7, suffix: str = "") -> pd.DataFrame:
    rng = np.random.default_rng(seed)
    close = 100 * np.exp(np.cumsum(rng.normal(0.0003, 0.012, n)))
    df = pd.DataFrame(
        {
            "Open": close * (1 + rng.normal(0, 0.002, n)),
            "High": close * (1 + np.abs(rng.normal(0, 0.006, n))),
            "Low": close * (1 - np.abs(rng.normal(0, 0.006, n))),
            "Close": close,
            "Volume": rng.integers(1_000_000, 5_000_000, n).astype(float),
        },
        index=pd.date_range("2020-01-01", periods=n, freq="B"),
    )
    if suffix:
        df.columns = [f"{c}_{suffix}" for c in df.columns]
    return df


class Fixed(Strategy):
    def __init__(self, sig: pd.Series) -> None:
        self.sig = sig
        self.metadata = StrategyMetadata(name="Fixed", family="test", parameters={})

    def generate_signals(self, df, ticker=""):
        return self.sig.reindex(df.index).fillna(0).astype(int)


print("== QP1 P&L reconciliation (engine_sanity_check case 3 data) ==")
prices = [100.0] * 10 + [90.0] * 10 + [95.0] * 10
df = pd.DataFrame({"Close": prices})
rm = RiskManager(initial_capital=100_000)
bt = Backtester(Fixed(pd.Series(-1, index=df.index)), rm, commission=0.001, slippage=0.0005)
res = bt.run(df)
trade_pnl = float(res.trades["pnl"].sum())
equity_pnl = float(res.equity.iloc[-1] - 100_000)
cash_pnl = float(rm.state.cash - 100_000)
print(f"   trade-log pnl={trade_pnl:.2f}  equity-curve pnl={equity_pnl:.2f}  final-cash pnl={cash_pnl:.2f}")
print("   VERDICT:", "MISMATCH" if len({round(trade_pnl, 2), round(equity_pnl, 2), round(cash_pnl, 2)}) > 1 else "consistent")

print("== QP2 strategy exit signals ignored (signal +1 for 5 bars, then 0) ==")
flat = pd.DataFrame({"Close": 100 + np.sin(np.arange(60) / 6.0)})  # +/-1% wiggle: no stop/TP/trail hit
sig = pd.Series([1] * 5 + [0] * 55, index=flat.index)
rm2 = RiskManager(initial_capital=100_000, trailing_stop_pct=0.5)
res2 = Backtester(Fixed(sig), rm2, commission=0.0, slippage=0.0).run(flat)
held = int((res2.positions != 0).sum())
print(f"   bars with signal=+1: 5 | bars actually in position: {held} | exit reason(s): {list(res2.trades['reason'])}")
print("   VERDICT:", "SIGNAL EXITS IGNORED" if held > 5 else "ok")

print("== QP3 same-bar fill (signal at bar t filled at close[t]) ==")
s3 = pd.Series(0, index=flat.index)
s3.iloc[10] = 1
res3 = Backtester(Fixed(s3), RiskManager(initial_capital=100_000), commission=0.0, slippage=0.0).run(flat)
t0 = res3.trades.iloc[0]
print(f"   signal bar close={flat['Close'].iloc[10]:.6f} entry fill={t0['entry_price']:.6f} entry_date={t0['entry_date']}")
print("   VERDICT:", "SAME-BAR CLOSE FILL" if abs(t0["entry_price"] - flat["Close"].iloc[10]) < 1e-9 else "next-bar")

print("== QP4 look-ahead perturbation: rule strategies + indicators ==")
base = synthetic(400)
strats = {"Momentum": MomentumStrategy(), "MeanReversion": MeanReversionStrategy(), "TrendFollowing": TrendFollowingStrategy()}
rng = np.random.default_rng(1)
leaks = {k: 0 for k in strats}
ind_leaks = 0
for t in (80, 150, 250, 330):
    pert = base.copy()
    future = pert.index[t + 1:]
    shock = rng.uniform(0.5, 1.5, size=(len(future), 1))
    pert.loc[future, ["Open", "High", "Low", "Close"]] = pert.loc[future, ["Open", "High", "Low", "Close"]].values * shock
    a, b = add_all_indicators(base), add_all_indicators(pert)
    if not a.iloc[: t + 1].equals(b.iloc[: t + 1]):
        ind_leaks += 1
    for name, s in strats.items():
        if not s.generate_signals(a).iloc[: t + 1].equals(s.generate_signals(b).iloc[: t + 1]):
            leaks[name] += 1
print(f"   indicator panel leaks: {ind_leaks}/4 cut points; strategy leaks: {leaks}")
print("   VERDICT:", "CAUSAL (bit-identical prefix)" if ind_leaks == 0 and not any(leaks.values()) else "LEAK")

print("== QP5 RSI on a strictly rising series ==")
r = rsi(pd.Series(np.linspace(100, 200, 100)), 14)
print(f"   RSI last value = {r.iloc[-1]:.1f} (textbook: 100.0)")

print("== QP6 'kelly' sizing ignores data ==")
rmk = RiskManager(initial_capital=100_000, position_sizing="kelly", kelly_fraction=0.25)
sizes = {p: rmk.size_position(p, 1) / 100_000 for p in (10.0, 100.0, 1000.0)}
print(f"   fraction of equity per entry at any price: {set(round(v, 4) for v in sizes.values())} (hardcoded p=0.55, b=1.5)")

print("== QP7 LSTM scaler leakage (TF stubbed; fit() computes scaler before any TF call) ==")
from quant_trading_bot.ml.lstm_model import LSTMPricePredictor  # noqa: E402


class _Hist:
    history = {"loss": [0.0], "val_loss": [0.0]}


class _StubModel:
    def fit(self, *a, **k):
        return _Hist()

    def predict(self, X, verbose=0):
        return X[:, -1, 0:1]  # persistence forecast: last normalised close in window


def stub_build(self, n_features):
    return _StubModel()


LSTMPricePredictor._build_model = stub_build  # type: ignore[method-assign]
import types  # noqa: E402

fake_tf = types.ModuleType("tensorflow")
fake_keras = types.ModuleType("tensorflow.keras")
fake_cb = types.ModuleType("tensorflow.keras.callbacks")
fake_cb.EarlyStopping = lambda **k: None
sys.modules.update({"tensorflow": fake_tf, "tensorflow.keras": fake_keras, "tensorflow.keras.callbacks": fake_cb})

close_a = synthetic(300)["Close"]
close_b = close_a.copy()
close_b.iloc[260:] *= 1.8  # change ONLY bars inside the validation tail (train_split=0.8)
pa, pb = LSTMPricePredictor(lookback=20), LSTMPricePredictor(lookback=20)
pa.fit(close_a)
pb.fit(close_b)
print(f"   scaler_mean[close] A={pa.scaler_mean[0,0]:.4f} B={pb.scaler_mean[0,0]:.4f} (only bars 260+ differ)")
print("   VERDICT:", "LEAK: future bars change train-time scaling" if abs(pa.scaler_mean[0, 0] - pb.scaler_mean[0, 0]) > 1e-9 else "ok")
pred = pa.predict(close_a)
i = 100
print(f"   persistence-model pred labelled at t={i}: {pred.iloc[i - 20]:.4f}; close[t-1]={close_a.iloc[i - 1]:.4f}; close[t]={close_a.iloc[i]:.4f}")
print("   VERDICT:", "OFF-BY-ONE: forecast for bar t compared to realised close[t]" if abs(pred.iloc[i - 20] - close_a.iloc[i - 1]) < 1e-3 else "aligned")

print("== QP8 main.run() with LSTM enabled (loader monkeypatched, no network) ==")
import quant_trading_bot.main as qmain  # noqa: E402

qmain.MarketDataLoader.download = lambda self, tickers, period="2y", interval="1d", use_cache=True: synthetic(300, suffix="AAA")  # type: ignore
buf = io.StringIO()
h = logging.StreamHandler(buf)
logging.getLogger().addHandler(h)
import os  # noqa: E402

_cwd = os.getcwd()
with tempfile.TemporaryDirectory() as tmp:
    os.chdir(tmp)  # MarketDataLoader() mkdirs its relative cache_dir; keep it out of the repo
    try:
        out = qmain.run(config_path=str(REPO / "configs" / "config.yaml"), tickers=["AAA"],
                        strategies=["Momentum"], train_lstm=True, output_dir=tmp)
    finally:
        os.chdir(_cwd)
logging.getLogger().removeHandler(h)
log = buf.getvalue()
lstm_err = [ln for ln in log.splitlines() if "LSTM training failed" in ln]
plot_err = [ln for ln in log.splitlines() if "Failed to render plot_price_with_signals" in ln]
print(f"   runs produced: {sorted(out)}")
print(f"   log: {lstm_err[0].split('|')[-1].strip() if lstm_err else 'no LSTM error'}")
print(f"   log: {plot_err[0].split('|')[-1].strip() if plot_err else 'no plot error'}")

print("== QP9 per-bar loop throughput ==")
big = synthetic(20_000)
t1 = time.perf_counter()
Backtester(MomentumStrategy(), RiskManager()).run(add_all_indicators(big))
dt = time.perf_counter() - t1
print(f"   20,000 bars x 1 strategy x 1 ticker: {dt:.2f}s ({20_000 / dt:,.0f} bars/s, single thread)")
