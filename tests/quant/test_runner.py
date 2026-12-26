"""P3-13: the parallel runner is deterministic across worker counts and records every trial."""

from __future__ import annotations

from pathlib import Path

import numpy as np

from quantradar.data_hub.synthetic import gbm
from quantradar.quant.audit.trials import TrialRegistry, params_hash
from quantradar.quant.runner import returns_matrix, run_grid, task_seed

GRID = [{"lookback": lb, "threshold": th} for lb in (10, 20, 40) for th in (0.0, 0.02)]


def test_one_and_many_workers_give_identical_results(tmp_path: Path) -> None:
    data = gbm(600, seed=4)
    serial = run_grid("momentum", GRID, data, workers=1, seed=11)
    parallel = run_grid("momentum", GRID, data, workers=3, seed=11)
    assert [r.index for r in parallel] == list(range(len(GRID)))
    for a, b in zip(serial, parallel, strict=True):
        assert a.params == b.params and a.seed == b.seed and a.error is None
        assert np.array_equal(a.returns, b.returns) and a.metrics == b.metrics
    assert len({r.seed for r in serial}) == len(GRID)  # one seed per task
    assert [task_seed(11, r.params) for r in serial] == [r.seed for r in serial]
    assert [task_seed(12, r.params) for r in serial] != [r.seed for r in serial]
    # a parameter set's seed is its own, wherever it sits in the grid (review N8)
    reversed_run = run_grid("momentum", GRID[::-1], data, workers=1, seed=11)
    assert {r.params_hash: r.seed for r in reversed_run} == {r.params_hash: r.seed for r in serial}


def test_every_evaluated_parameter_set_is_a_trial(tmp_path: Path) -> None:
    registry = TrialRegistry(tmp_path / "trials.db")
    data = gbm(300, seed=1)
    run_grid("momentum", GRID, data, registry=registry, dataset="gbm-1")
    assert registry.count("momentum") == len(GRID) == registry.evaluations("momentum")
    run_grid("momentum", GRID[:2], gbm(300, seed=2), registry=registry, dataset="gbm-2")  # same params, new data
    assert registry.count("momentum") == len(GRID) and registry.evaluations("momentum") == len(GRID) + 2
    run_grid("momentum", [{"lookback": 99}], data, registry=registry)
    assert registry.count("momentum") == len(GRID) + 1
    assert len(registry.sharpes("momentum")) == registry.count("momentum")
    assert params_hash({"a": 1, "b": (1, 2)}) == params_hash({"b": [1, 2], "a": 1})


def test_a_bad_parameter_set_is_reported_not_fatal(tmp_path: Path) -> None:
    registry = TrialRegistry(tmp_path / "trials.db")
    out = run_grid("momentum", [{"lookback": 20}, {"lookback": -5}], gbm(200, seed=3), registry=registry)
    assert out[0].error is None and out[1].error and "lookback" in out[1].error
    assert registry.count("momentum") == 2  # a failed evaluation was still tried: it counts
    assert returns_matrix(out).shape == (200, 1)


def test_unknown_strategy_is_an_error() -> None:
    out = run_grid("no_such_strategy", [{}], gbm(50, seed=1))
    assert out[0].error and "unknown strategy" in out[0].error
