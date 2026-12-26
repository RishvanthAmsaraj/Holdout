"""Fold-local scaling (P3-07, audit QP7): a scaler is fitted on the training rows of a fold only, and its
state never changes when rows outside that fold change. The legacy LSTM fitted one scaler on the whole
history before splitting, leaking test-period statistics into training."""

from __future__ import annotations

import warnings

import numpy as np


class FoldScaler:
    """Z-score scaling with statistics from the rows it is fitted on (NaNs ignored)."""

    def __init__(self) -> None:
        self.mean_: np.ndarray | None = None
        self.scale_: np.ndarray | None = None

    def fit(self, x: np.ndarray) -> FoldScaler:
        arr = np.ascontiguousarray(x, dtype=float)  # one memory layout: reductions round the same way
        if arr.ndim == 1:
            arr = arr[:, None]
        with warnings.catch_warnings():  # a column that is all NaN so far has no mean yet
            warnings.simplefilter("ignore", RuntimeWarning)
            mean = np.nanmean(arr, axis=0) if len(arr) else np.zeros(arr.shape[1])
            std = np.nanstd(arr, axis=0) if len(arr) else np.ones(arr.shape[1])
        self.mean_ = np.nan_to_num(mean, nan=0.0)
        self.scale_ = np.where(np.isfinite(std) & (std > 0), std, 1.0)
        return self

    def transform(self, x: np.ndarray) -> np.ndarray:
        if self.mean_ is None or self.scale_ is None:
            raise RuntimeError("fit the scaler first")
        arr = np.asarray(x, dtype=float)
        return (arr - self.mean_) / self.scale_

    def state_bytes(self) -> bytes:
        if self.mean_ is None or self.scale_ is None:
            return b""
        return self.mean_.tobytes() + self.scale_.tobytes()


def fold_scaler_state(x: np.ndarray, t: int) -> bytes:
    """The state of a scaler fitted on rows 0..t (what the look-ahead audit checks)."""
    return FoldScaler().fit(np.asarray(x, dtype=float)[: t + 1]).state_bytes()
