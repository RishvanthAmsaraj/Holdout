"""Validation splitters (P3-09): walk-forward (rolling or anchored), purged k-fold with embargo, and
combinatorial purged cross-validation (CPCV).

Each sample i has a label that uses data up to ``i + label_horizon``. Purging removes from the training set
every sample whose label window overlaps a test sample's label window; the embargo also drops the
``embargo`` samples right after each test block (serial correlation leaks forward). Splits are index
arrays into ``range(n)``.
"""

from __future__ import annotations

import math
from collections.abc import Iterator
from dataclasses import dataclass
from itertools import combinations

import numpy as np


@dataclass(frozen=True)
class Split:
    train: np.ndarray
    test: np.ndarray


def _purge(train: np.ndarray, test_blocks: list[tuple[int, int]], horizon: int, embargo: int) -> np.ndarray:
    keep = np.ones(train.size, dtype=bool)
    for lo, hi in test_blocks:  # test block covers [lo, hi]
        # a train sample i (label window [i, i+horizon]) overlaps [lo, hi+horizon] when lo-horizon <= i <= hi+horizon
        keep &= ~((train >= lo - horizon) & (train <= hi + horizon + embargo))
    return train[keep]


def walk_forward(
    n: int,
    *,
    train: int,
    test: int,
    step: int | None = None,
    anchored: bool = False,
    label_horizon: int = 0,
    embargo: int = 0,
    partial_last: bool = False,
) -> list[Split]:
    """Train on a window, test on the block after it, then step forward by ``step`` (default: ``test``).
    Anchored windows grow from the start; rolling windows keep ``train`` samples. ``partial_last`` adds a
    shorter final block so the latest rows get a forecast too, the first block included: the splits of the first
    ``m`` rows are then those of all the rows, cut at ``m``, for every ``m`` (R3r7-02)."""
    needed = train + (1 if partial_last else test)
    if min(train, test) < 1 or n < needed:
        raise ValueError(f"need train >= 1, test >= 1 and n >= {needed}")
    step = step or test
    out, start = [], train
    while start + test <= n:
        lo = 0 if anchored else start - train
        tr = np.arange(lo, start)
        te = np.arange(start, start + test)
        out.append(Split(_purge(tr, [(start, start + test - 1)], label_horizon, embargo), te))
        start += step
    if partial_last and start < n:
        lo = 0 if anchored else start - train
        tr = np.arange(lo, start)
        out.append(Split(_purge(tr, [(start, n - 1)], label_horizon, embargo), np.arange(start, n)))
    return out


def purged_kfold(n: int, k: int, *, label_horizon: int = 0, embargo_pct: float = 0.01) -> list[Split]:
    if not 2 <= k <= n:
        raise ValueError("need 2 <= k <= n")
    embargo = math.ceil(embargo_pct * n)
    bounds = np.linspace(0, n, k + 1).astype(int)
    idx = np.arange(n)
    out = []
    for f in range(k):
        lo, hi = int(bounds[f]), int(bounds[f + 1]) - 1
        test = idx[lo : hi + 1]
        train = np.concatenate([idx[:lo], idx[hi + 1 :]])
        out.append(Split(_purge(train, [(lo, hi)], label_horizon, embargo), test))
    return out


@dataclass(frozen=True)
class CPCVSplit:
    train: np.ndarray
    test: np.ndarray
    test_groups: tuple[int, ...]


def cpcv(
    n: int, n_groups: int = 6, k_test: int = 2, *, label_horizon: int = 0, embargo_pct: float = 0.01
) -> tuple[list[CPCVSplit], list[list[tuple[int, int]]]]:
    """All C(N, k) splits and the backtest paths they form.

    There are C(N-1, k-1) paths; each path is a list of (split index, group) pairs covering every group once.
    """
    if not 1 <= k_test < n_groups <= n:
        raise ValueError("need 1 <= k_test < n_groups <= n")
    embargo = math.ceil(embargo_pct * n)
    bounds = np.linspace(0, n, n_groups + 1).astype(int)
    groups = [np.arange(bounds[g], bounds[g + 1]) for g in range(n_groups)]
    idx = np.arange(n)
    splits = []
    for combo in combinations(range(n_groups), k_test):
        test = np.concatenate([groups[g] for g in combo])
        blocks = [(int(groups[g][0]), int(groups[g][-1])) for g in combo]
        train = np.setdiff1d(idx, test)
        splits.append(CPCVSplit(_purge(train, blocks, label_horizon, embargo), test, combo))
    n_paths = math.comb(n_groups - 1, k_test - 1)
    paths: list[list[tuple[int, int]]] = [[] for _ in range(n_paths)]
    used = {g: 0 for g in range(n_groups)}
    for s_i, sp in enumerate(splits):
        for g in sp.test_groups:
            paths[used[g]].append((s_i, g))
            used[g] += 1
    return splits, paths


def iter_folds(splits: list[Split]) -> Iterator[tuple[int, Split]]:
    yield from enumerate(splits)
