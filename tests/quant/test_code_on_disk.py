"""A strategy whose file is edited after this process imported it (R3r7-05): worker and helper processes read the file,
this process keeps the old code, and nothing may be filed under the wrong one."""

from __future__ import annotations

import importlib
import json
from collections.abc import Callable
from pathlib import Path
from typing import Any

import numpy as np
import pytest

import quantradar.quant.audit.certify as certify_module
from quantradar.data_hub.synthetic import gbm
from quantradar.quant.audit.certify import CertificationPolicy, CertificationStore, certify
from quantradar.quant.audit.every_bar import audit_as_of
from quantradar.quant.audit.state import state_carryover
from quantradar.quant.audit.trials import TrialRegistry
from quantradar.quant.runner import run_grid
from quantradar.quant.strategies import CodeChanged, build_strategy, loaded_version

PLUGIN = """
from pydantic import Field

from quantradar.quant.strategies.base import BaseStrategy, StrategyParams


class Params(StrategyParams):
    lookback: int = Field(20, ge=1)


class OnDisk(BaseStrategy):
    id = "on_disk"
    Params = Params

    def prepare(self, frame):
        close = frame["close"]
        return {"gap": (close - close.rolling(self.params.lookback, min_periods=1).mean()).to_numpy() * SIGN}

    def rule(self, ctx):
        return (1.0 if ctx.feature("gap") > 0 else -1.0), "", {}


SIGN = 1.0
"""
GRID = [{"lookback": n} for n in (5, 10, 20)]


@pytest.fixture
def plugin(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Callable[[], None]:
    """An installed plugin (its entry point found by every process), imported here; calling the result edits it."""
    site = tmp_path / "site"
    info = site / "on_disk_r7-1.0.dist-info"
    info.mkdir(parents=True)
    (info / "METADATA").write_text("Metadata-Version: 2.1\nName: on-disk-r7\nVersion: 1.0\n")
    (info / "entry_points.txt").write_text("[quantradar.strategies]\non_disk = on_disk_r7:OnDisk\n")
    where = {"url": site.as_uri(), "dir_info": {"editable": True}}
    (info / "direct_url.json").write_text(json.dumps(where))
    (info / "top_level.txt").write_text("on_disk_r7\n")
    module = site / "on_disk_r7.py"
    module.write_text(PLUGIN)
    monkeypatch.syspath_prepend(str(site))
    importlib.invalidate_caches()
    assert build_strategy("on_disk").id == "on_disk"
    return lambda: module.write_text(PLUGIN.replace("SIGN = 1.0", "SIGN = -1.0")) and None


def test_workers_run_the_code_this_process_loaded_or_stop(plugin: Callable[[], None], tmp_path: Path) -> None:
    data, registry = gbm(400, seed=1), TrialRegistry(tmp_path / "trials.db")
    one = run_grid("on_disk", GRID, data, registry=registry)
    two = run_grid("on_disk", GRID, data, registry=registry, workers=2)
    assert [a.outcome for a in one] == [b.outcome for b in two]
    for a, b in zip(one, two, strict=True):
        np.testing.assert_array_equal(a.returns, b.returns)
    evaluated = registry.evaluations("on_disk")
    plugin()
    with pytest.raises(CodeChanged, match="Start again in a new process"):
        run_grid("on_disk", GRID, data, registry=registry, workers=2)
    assert registry.evaluations("on_disk") == evaluated  # nothing was run, and nothing is on record
    here = run_grid("on_disk", GRID, data, registry=registry)  # this process still runs what it loaded
    assert [a.outcome for a in here] == [b.outcome for b in one]


@pytest.mark.parametrize("workers", [1, 2])
def test_no_certificate_for_two_programs(plugin: Callable[[], None], tmp_path: Path, workers: int) -> None:
    data, registry = gbm(400, seed=1), TrialRegistry(tmp_path / "trials.db")
    policy = CertificationPolicy(lookahead_cuts=1, audit_bars=120)
    report = certify("on_disk", data, grid=GRID, registry=registry, policy=policy, workers=workers)
    assert report.strategy_version == loaded_version(build_strategy("on_disk"))
    plugin()
    with pytest.raises(CodeChanged):
        certify("on_disk", data, grid=GRID, registry=registry, policy=policy, workers=workers)


def test_the_audits_own_processes_check_too(plugin: Callable[[], None]) -> None:
    frames = {"A": gbm(300, seed=1)}
    version = loaded_version(build_strategy("on_disk"))
    assert version is not None
    plugin()
    with pytest.raises(CodeChanged):
        state_carryover("on_disk", lambda: build_strategy("on_disk"), frames)
    with pytest.raises(CodeChanged):
        audit_as_of(
            "on_disk", lambda: build_strategy("on_disk"), frames, range(100, 299), workers=2,
            rebuild=("on_disk", {}, version),
        )  # fmt: skip


def test_code_that_cannot_be_verified_stays_in_this_process(
    plugin: Callable[[], None], tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A constant patched in memory: a worker would run the file, so the grid does not go to one."""
    import on_disk_r7  # type: ignore[import-not-found]

    data, registry = gbm(400, seed=1), TrialRegistry(tmp_path / "trials.db")
    (before,) = run_grid("on_disk", GRID[:1], data, registry=registry)
    monkeypatch.setattr(on_disk_r7, "SIGN", -1.0)
    assert loaded_version(build_strategy("on_disk")) is None
    patched = run_grid("on_disk", GRID, data, registry=registry, workers=2)
    assert patched[0].outcome != before.outcome
    assert registry.count("on_disk") == 4  # three patched, and the one before


def test_a_file_the_strategy_names_is_part_of_its_version(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """R3r7-11: retraining replaces the weights, and the certificate was for the old ones."""
    named = "    Params = Params\n\n    def files(self):\n        return ['weights.json']\n"
    text = PLUGIN.replace("OnDisk", "Weighted").replace('"on_disk"', '"weighted"')
    (tmp_path / "weighted_r7.py").write_text(text.replace("    Params = Params\n", named))
    weights = tmp_path / "weights.json"
    weights.write_text("[1, 2]")
    monkeypatch.syspath_prepend(str(tmp_path))
    cls = importlib.import_module("weighted_r7").Weighted
    import quantradar.quant.strategies as strategies

    monkeypatch.setattr(strategies, "strategy_classes", lambda: {"weighted": cls})
    data, store = gbm(400, seed=1), CertificationStore(tmp_path / "c.db")
    report = certify("weighted", data, policy=CertificationPolicy(lookahead_cuts=0))
    store.save(report)
    policy = report.policy_hash
    assert store.latest_for(cls(), policy_hash=policy) == report.verdict
    weights.write_text("[2, 1]")
    assert cls().version != report.strategy_version and store.latest_for(cls(), policy_hash=policy) is None
    weights.write_text("[1, 2]")
    assert cls().version == report.strategy_version
    chosen = certify_module._choose

    def and_then_retrain(*args: Any) -> Any:
        weights.write_text("[3, 3]")
        return chosen(*args)

    with monkeypatch.context() as m:  # the version on a certificate is read last: what ran by then is another
        m.setattr(certify_module, "_choose", and_then_retrain)
        with pytest.raises(CodeChanged, match="changed while it was being certified"):
            certify("weighted", data, policy=CertificationPolicy(lookahead_cuts=0))
    weights.unlink()
    assert loaded_version(cls()) is None
    gone = certify("weighted", data, policy=CertificationPolicy(lookahead_cuts=0))
    assert gone.verdict == "FAIL" and any("weights.json" in r and "cannot be read" in r for r in gone.reasons)
