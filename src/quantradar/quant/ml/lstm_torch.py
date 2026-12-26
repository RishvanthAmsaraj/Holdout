"""An LSTM forecaster in PyTorch (the ``[ml]`` extra), with the legacy leakage fixed (audit QP7):

- the scaler is fitted on each training fold only (``FoldScaler``);
- the window for row t ends at t and its target is the return from t to t + 1;
- training windows whose target reaches into the test block are purged.

PyTorch is imported inside the functions, so the rest of Holdout works without it.
"""

from __future__ import annotations

from typing import Any

import numpy as np
import pandas as pd

from quantradar.quant.audit.cv import walk_forward
from quantradar.quant.ml.scalers import FoldScaler


def fit_predict_fold(
    x_train: np.ndarray,
    y_train: np.ndarray,
    x_test: np.ndarray,
    *,
    lookback: int = 20,
    hidden: int = 16,
    epochs: int = 20,
    seed: int = 0,
) -> np.ndarray:
    """Train on windows of ``x_train`` (targets ``y_train`` aligned to each window's last row) and forecast
    for every window ending in ``x_test`` (the first lookback-1 rows of x_test are context only)."""
    try:
        import torch
        from torch import nn
    except ImportError as exc:
        raise ImportError("the lstm model needs PyTorch: uv sync --extra all --extra ml") from exc

    from quantradar.quant.ml.dataset import windows

    torch.manual_seed(seed)
    scaler = FoldScaler().fit(x_train)
    xtr, xte = scaler.transform(x_train), scaler.transform(x_test)
    wtr = windows(np.nan_to_num(xtr), lookback)
    ytr = np.asarray(y_train, dtype=float)[lookback - 1 :]
    keep = np.isfinite(ytr)

    class Net(nn.Module):  # type: ignore[misc, unused-ignore]
        def __init__(self, n_features: int) -> None:
            super().__init__()
            self.lstm = nn.LSTM(n_features, hidden, batch_first=True)
            self.head = nn.Linear(hidden, 1)

        def forward(self, x: Any) -> Any:
            out, _ = self.lstm(x)
            return self.head(out[:, -1, :]).squeeze(-1)

    model = Net(wtr.shape[2])
    opt = torch.optim.Adam(model.parameters(), lr=1e-2)
    xb = torch.tensor(wtr[keep], dtype=torch.float32)
    yb = torch.tensor(ytr[keep], dtype=torch.float32)
    for _ in range(epochs):
        opt.zero_grad()
        loss = nn.functional.mse_loss(model(xb), yb)
        loss.backward()  # type: ignore[no-untyped-call, unused-ignore]
        opt.step()
    model.double()  # in single precision a forecast depends on how many are made at once, in its last digits
    with torch.no_grad():
        out: np.ndarray = model(torch.tensor(windows(np.nan_to_num(xte), lookback), dtype=torch.float64)).numpy()
    return out


def walk_forward_lstm(
    x: pd.DataFrame,
    y: pd.Series,
    *,
    train: int = 252,
    test: int = 21,
    lookback: int = 20,
    epochs: int = 20,
    seed: int = 0,
) -> np.ndarray:
    """Out-of-sample forecasts: the value at row t is the forecast of the return from t to t + 1, made by a
    model trained (with its own scaler) on rows whose labels ended before t's test block."""
    xs, ys = x.to_numpy(dtype=float), y.to_numpy(dtype=float)
    preds = np.full(len(xs), np.nan)
    if len(xs) <= train:
        return preds
    for split in walk_forward(
        len(xs), train=train, test=test, anchored=True, label_horizon=1, embargo=1, partial_last=True
    ):
        lo, hi = int(split.test[0]), int(split.test[-1])
        ctx_lo = max(0, lo - lookback + 1)  # context rows before the block (features only, never labels)
        out = fit_predict_fold(
            xs[split.train], ys[split.train], xs[ctx_lo : hi + 1], lookback=lookback, epochs=epochs, seed=seed
        )
        n_block = hi - lo + 1
        preds[lo : hi + 1][-len(out) :] = out[-n_block:]
    return preds
