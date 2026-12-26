"""P3-09: walk-forward, purged k-fold and CPCV index sets."""

from __future__ import annotations

import math

import numpy as np
import pytest
from hypothesis import given, settings
from hypothesis import strategies as st

from quantradar.quant.audit.cv import cpcv, purged_kfold, walk_forward


def _no_label_overlap(train: np.ndarray, test: np.ndarray, h: int) -> bool:
    """No training label window [i, i+h] overlaps any test label window [j, j+h]."""
    if not train.size or not test.size:
        return True
    lo, hi = int(test.min()), int(test.max())
    return not np.any((train + h >= lo) & (train <= hi + h))


@given(
    n=st.integers(60, 400),
    train=st.integers(10, 60),
    test=st.integers(5, 30),
    h=st.integers(0, 5),
    anchored=st.booleans(),
)
@settings(max_examples=60, deadline=None)
def test_walk_forward(n: int, train: int, test: int, h: int, anchored: bool) -> None:
    if n < train + test:
        return
    splits = walk_forward(n, train=train, test=test, anchored=anchored, label_horizon=h)
    assert splits
    for k, sp in enumerate(splits):
        assert sp.train.max(initial=-1) < sp.test.min()  # train strictly before test
        assert _no_label_overlap(sp.train, sp.test, h)
        if anchored and sp.train.size:
            assert sp.train.min() == 0
        if not anchored:
            assert sp.train.size <= train
        if k:
            assert sp.test.min() == splits[k - 1].test.min() + test


@pytest.mark.parametrize(("k", "h", "embargo_pct"), [(5, 0, 0.0), (5, 3, 0.02), (8, 10, 0.05)])
def test_purged_kfold(k: int, h: int, embargo_pct: float) -> None:
    n = 400
    embargo = math.ceil(embargo_pct * n)
    folds = purged_kfold(n, k, label_horizon=h, embargo_pct=embargo_pct)
    assert len(folds) == k
    assert np.array_equal(np.sort(np.concatenate([f.test for f in folds])), np.arange(n))  # tests partition
    for f in folds:
        assert not np.intersect1d(f.train, f.test).size
        assert _no_label_overlap(f.train, f.test, h)
        hi = int(f.test.max())
        assert not np.any((f.train > hi) & (f.train <= hi + h + embargo))  # embargo after the block
        assert f.train.size >= n - f.test.size - 2 * h - embargo - 2


@pytest.mark.parametrize(("groups", "k"), [(6, 2), (8, 2), (10, 3)])
def test_cpcv_paths_follow_the_combinatorics(groups: int, k: int) -> None:
    n, h = 600, 4
    splits, paths = cpcv(n, groups, k, label_horizon=h, embargo_pct=0.01)
    assert len(splits) == math.comb(groups, k)
    assert len(paths) == math.comb(groups - 1, k - 1)
    for path in paths:
        assert sorted(g for _, g in path) == list(range(groups))  # every group once per path
        assert all(g in splits[s].test_groups for s, g in path)
    for sp in splits:
        assert not np.intersect1d(sp.train, sp.test).size
        bounds = np.linspace(0, n, groups + 1).astype(int)
        for g in sp.test_groups:
            block = np.arange(bounds[g], bounds[g + 1])
            assert _no_label_overlap(sp.train, block, h)


def test_bad_arguments_are_refused() -> None:
    with pytest.raises(ValueError):
        walk_forward(10, train=8, test=5)
    with pytest.raises(ValueError):
        purged_kfold(10, 1)
    with pytest.raises(ValueError):
        cpcv(100, 4, 4)
