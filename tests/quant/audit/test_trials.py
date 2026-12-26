"""What the registry counts as a trial, and what certification makes of it (R3r7-06, R3r7-08)."""

from __future__ import annotations

import importlib
import itertools
import sys
from collections.abc import Callable
from pathlib import Path
from typing import Any

import numpy as np
import pandas as pd
import pytest

import quantradar.quant.audit.certify as certify_module
import quantradar.quant.strategies as strategies
from quantradar.core.storage.sqlite import connect, migrate
from quantradar.data_hub.synthetic import gbm
from quantradar.quant.audit.certify import CertificationPolicy, certify
from quantradar.quant.audit.trials import (
    MIGRATIONS,
    NAMESPACE,
    RAW_FAMILY,
    TrialRegistry,
    data_fingerprint,
    params_hash,
)
from quantradar.quant.backtest.costs import CostModel
from quantradar.quant.backtest.engine import BacktestEngine
from quantradar.quant.runner import run_grid
from quantradar.quant.strategies.base import BarContext, BaseStrategy, StrategyIntent, StrategyParams

QUICK = CertificationPolicy(lookahead_cuts=0)  # these tests are about the count, not the look-ahead audit
BOTH_WAYS = [{"direction": 1}, {"direction": -1}]
MOMENTUM = """
from typing import Literal

from quantradar.quant.strategies.base import BaseStrategy, StrategyParams

LOOKBACK = {lookback}{remark}


class Params(StrategyParams):
    direction: Literal[1, -1] = 1


class Edited(BaseStrategy):
    id = "edited"
    Params = Params
    warmup_bars = LOOKBACK + 1

    def prepare(self, frame):
        return {{"change": frame["close"].pct_change(LOOKBACK, fill_method=None).to_numpy()}}

    def rule(self, ctx):
        side = float(self.params.direction)
        return (side if ctx.feature("change") > 0 else -side), "momentum", {{}}
"""
_names = itertools.count()


@pytest.fixture
def edit(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Callable[..., None]:
    """Save the plugin with other constants, and load it as a new process would: the id stays."""
    monkeypatch.syspath_prepend(str(tmp_path))

    def save(lookback: int, remark: str = "") -> None:
        name = f"edited_plugin_{next(_names)}"
        (tmp_path / f"{name}.py").write_text(MOMENTUM.format(lookback=lookback, remark=remark))
        cls = importlib.import_module(name).Edited
        monkeypatch.setattr(strategies, "strategy_classes", lambda: {"edited": cls})

    return save


@pytest.fixture
def registry(tmp_path: Path) -> TrialRegistry:
    return TrialRegistry(tmp_path / "trials.db")


def test_a_search_made_by_editing_the_code_is_counted(edit: Callable[..., None], registry: TrialRegistry) -> None:
    data = gbm(1500, seed=1, mu=0.0)
    best, found = -9.0, 0
    lookbacks = [5, 10, 15, 20, 30, 40, 50, 60, 80, 100, 120, 150]
    for lookback in lookbacks:
        edit(lookback)
        score = max(r.sharpe or -9.0 for r in run_grid("edited", BOTH_WAYS, data, registry=registry))
        if score > best:
            best, found = score, lookback
    edit(found)
    report = certify("edited", data, grid=BOTH_WAYS, registry=registry, policy=QUICK)
    assert (report.n_trials, report.n_versions, report.n_compared) == (24, 12, 24)
    assert report.verdict == "FAIL" and any("12 versions of the code" in r for r in report.reasons)
    assert "search_not_covered" not in report.data_flags  # what the other versions earned is on record
    alone = certify(
        "edited", data, grid=BOTH_WAYS, registry=TrialRegistry(registry.path.with_name("b.db")), policy=QUICK
    )
    assert (alone.n_trials, alone.n_compared) == (2, 2)
    assert (report.dsr or 0) < (alone.dsr or 0) and (report.pbo or 0) > (alone.pbo or 0)


def test_an_edit_that_changes_no_decision_is_the_same_trial(edit: Callable[..., None], registry: TrialRegistry) -> None:
    data, later = gbm(600, seed=1), gbm(600, seed=2)
    edit(20)
    run_grid("edited", BOTH_WAYS, data, registry=registry)
    edit(20, "  # a month of bars")
    report = certify("edited", data, grid=BOTH_WAYS, registry=registry, policy=QUICK)
    assert (report.n_trials, report.n_versions) == (2, 1)
    assert "no_prior_search" not in report.data_flags  # the search of the version before the remark is its search
    run_grid("edited", BOTH_WAYS, later, registry=registry)
    assert registry.count("edited") == 2  # nor does it become one on new data: it is known to be the same


def test_a_version_is_the_same_trial_on_new_data(edit: Callable[..., None], registry: TrialRegistry) -> None:
    edit(20)
    for seed in range(3):
        run_grid("edited", BOTH_WAYS, gbm(400, seed=seed), registry=registry)
    assert registry.count("edited") == 2 and registry.datasets("edited") == 3
    edit(40)  # a new version is a trial, also on bars the old one never saw
    run_grid("edited", BOTH_WAYS, gbm(400, seed=9), registry=registry)
    assert registry.count("edited") == 4


def test_the_search_must_have_run_the_code_that_is_certified(
    edit: Callable[..., None], registry: TrialRegistry
) -> None:
    data = gbm(600, seed=1)
    edit(20)
    run_grid("edited", BOTH_WAYS, data, registry=registry)
    edit(25)
    report = certify("edited", data, grid=BOTH_WAYS, registry=registry, policy=QUICK)
    assert "no_prior_search" in report.data_flags and any("2 of 2 candidate(s)" in r for r in report.reasons)


class Coin(BaseStrategy):
    """Buys or not by a coin that nobody seeded."""

    id = "coin"

    def on_bar(self, ctx: BarContext) -> list[StrategyIntent]:
        return [StrategyIntent(ctx.symbol, float(np.random.default_rng().integers(0, 2)))] if ctx.t % 5 == 0 else []


def test_every_draw_of_an_unseeded_strategy_is_a_trial(registry: TrialRegistry, monkeypatch: Any) -> None:
    monkeypatch.setattr(strategies, "strategy_classes", lambda: {"coin": Coin})
    data = gbm(300, seed=1)
    for _ in range(6):
        run_grid("coin", [{}], data, registry=registry)
    assert registry.count("coin") == 6 and registry.versions(["coin"]) == 6


class Dial(BaseStrategy):
    """A class attribute is a constant like any other."""

    id = "dial"
    window = 5

    def prepare(self, frame: pd.DataFrame) -> dict[str, np.ndarray]:
        return {"mean": frame["close"].rolling(self.window, min_periods=1).mean().to_numpy()}

    def rule(self, ctx: BarContext) -> tuple[float, str, dict[str, float]]:
        return (1.0 if ctx.close > ctx.feature("mean") else 0.0), "", {}


def test_a_class_attribute_set_between_runs_is_an_edit(registry: TrialRegistry, monkeypatch: Any) -> None:
    monkeypatch.setattr(strategies, "strategy_classes", lambda: {"dial": Dial})
    data = gbm(300, seed=1)
    for window in (5, 10, 20, 10):
        monkeypatch.setattr(Dial, "window", window)
        BacktestEngine(registry=registry).run(Dial(), data)
    assert registry.count("dial") == 3 and registry.evaluations("dial") == 4


def test_one_version_that_does_two_things_on_the_same_data_is_two_trials(registry: TrialRegistry) -> None:
    """Code that can be verified, and still draws a random number nobody seeded."""
    same: dict[str, Any] = {"data_hash": "d", "bars_hash": "d", "version": "1+abc", "terms": "t"}
    [first] = registry.record("coin", {}, outcome="heads", **same)
    [again] = registry.record("coin", {}, outcome="heads", **same)
    [other] = registry.record("coin", {}, outcome="tails", **same)
    assert first == again != other and registry.count("coin") == 2
    [new] = registry.record("coin", {}, outcome="edge", **{**same, "data_hash": "e", "bars_hash": "e"})
    assert new.code in (first.code, other.code)  # on other data it has to do something else: no new trial


def test_a_run_that_gave_no_result_is_not_missing_from_the_comparison(registry: TrialRegistry) -> None:
    same: dict[str, Any] = {"data_hash": "d", "bars_hash": "d", "version": "1+abc", "terms": "t"}
    registry.record("x", {"n": 1}, outcome="a", returns=np.zeros(5), **same)
    registry.record("x", {"n": 2}, **same)  # it raised
    found = registry.search_on(["x"], "d", "t")
    assert list(found.returns) == ["a"] and found.unseen == {}
    registry.record("x", {"n": 3}, outcome="b", **same)  # it ran, and what it earned is not on record
    assert registry.search_on(["x"], "d", "t").unseen == {"x": 1}


def test_a_run_that_raised_adds_no_version(edit: Callable[..., None], registry: TrialRegistry) -> None:
    data = gbm(300, seed=1)
    edit(20)
    run_grid("edited", BOTH_WAYS, data, registry=registry)
    edit(10_000)  # longer than the data
    broken = run_grid("edited", BOTH_WAYS, data.iloc[:0], registry=registry)
    assert all(r.error for r in broken) and registry.count("edited") == 2


def test_a_base_edited_under_an_overlay_is_counted_for_both(tmp_path: Path, registry: TrialRegistry) -> None:
    """Member rows are filed under the member's version, and under its composite's trial when that did the same."""
    from quantradar.quant.audit.trials import Member

    def run(version: str, outcome: str, data_hash: str = "d") -> None:
        base = Member("base", {"n": 1}, "over", f"base-{version}")
        registry.record(
            "over", {"k": 1}, members=[base], version=f"over-{version}", outcome=outcome, data_hash=data_hash
        )

    for version in ("1", "2", "3"):
        run(version, f"did-{version}")
    assert registry.count("base") == 3 == registry.count("over")
    run("4", "did-3")  # version 4 does what version 3 did
    run("4", "something", data_hash="other")
    assert registry.count("base") == 3 == registry.count("over")
    assert registry.count_all(["over", "base"]) == 3  # the overlay's own trials, not twice


def test_a_better_run_that_was_not_chosen_does_not_hide_the_choice(registry: TrialRegistry) -> None:
    """An earlier version with a bug that peeked earned 8% a day, and was dropped. In every split of the overfitting
    test it would come first, in and out of sample, and make the choice among the others look sound."""
    from quantradar.quant.audit.certify import _compared
    from quantradar.quant.runner import RunResult

    rng = np.random.default_rng(0)
    noise = {f"n{i}": rng.normal(0.0, 0.01, 500) for i in range(20)}
    best = max(noise, key=lambda k: float(noise[k].mean() / noise[k].std()))
    chosen = RunResult(0, "x", {}, 0, noise[best], outcome=best)
    alone, n = _compared(chosen, [chosen], {**noise, "peeked": rng.normal(0.08, 0.01, 500)})
    assert n == 20 and [m.shape[1] for m in alone] == [1, 20]
    assert max(m.mean() for m in alone) < 0.01


def test_runs_under_other_costs_cannot_be_compared(registry: TrialRegistry) -> None:
    data, grid = gbm(600, seed=1), [{"lookback": n} for n in (10, 20, 40)]
    free = run_grid("momentum", grid, data, registry=registry, costs=CostModel.zero())
    best = max(free, key=lambda r: r.sharpe or -9.0).params
    report = certify("momentum", data, params=best, registry=registry, policy=QUICK)
    assert "search_not_covered" in report.data_flags and any("2 momentum trial(s)" in r for r in report.reasons)
    assert report.n_trials == 3 and "no_prior_search" not in report.data_flags  # it was searched, at other costs
    charged = run_grid("momentum", grid, data, registry=registry)
    best = max(charged, key=lambda r: r.sharpe or -9.0).params
    report = certify("momentum", data, params=best, registry=registry, policy=QUICK)
    assert "search_not_covered" not in report.data_flags and (report.n_trials, report.n_compared) == (3, 3)


def test_the_worse_of_two_selections_counts(registry: TrialRegistry, monkeypatch: Any) -> None:
    """Chosen among the candidates it does well out of sample; chosen among everything on record it does not."""
    data = gbm(900, seed=1)
    run_grid("momentum", [{"lookback": n} for n in (10, 20, 40, 80)], data, registry=registry)
    seen = []

    def scored(matrix: np.ndarray, policy: Any) -> float:
        seen.append(matrix.shape[1])
        return 0.05 if matrix.shape[1] == 1 else -0.05

    monkeypatch.setattr(certify_module, "median_oos_sharpe", scored)
    best = max(registry.trials("momentum"), key=lambda t: t.sharpe or -9.0).params
    report = certify("momentum", data, params=best, registry=registry, policy=QUICK)
    assert seen == [1, 4] and (report.median_oos_sharpe or 0) < 0
    assert any("median out-of-sample net Sharpe -0.050 <= 0" in r for r in report.reasons)


def test_the_search_on_record_is_compared_without_naming_it_again(registry: TrialRegistry) -> None:
    data, grid = gbm(900, seed=1), [{"lookback": n} for n in (10, 20, 40, 80)]
    results = run_grid("momentum", grid, data, registry=registry)
    best = max(results, key=lambda r: r.sharpe or -9.0).params
    report = certify("momentum", data, params=best, registry=registry, policy=QUICK)
    whole = certify("momentum", data, params=best, grid=grid, registry=registry, policy=QUICK)
    assert report.n_compared == whole.n_compared == 4
    assert report.pbo == pytest.approx(whole.pbo) and report.pbo is not None  # float32 on record changes no rank


class Idea(BaseStrategy):
    """Tried in a notebook first, registered later."""

    id = "idea"

    class Params(StrategyParams):
        window: int = 10

    params: Params

    def prepare(self, frame: pd.DataFrame) -> dict[str, np.ndarray]:
        return {"mean": frame["close"].rolling(self.params.window, min_periods=1).mean().to_numpy()}

    def rule(self, ctx: BarContext) -> tuple[float, str, dict[str, float]]:
        return (1.0 if ctx.close > ctx.feature("mean") else -1.0), "", {}


def test_a_search_made_before_the_class_was_registered_is_counted(registry: TrialRegistry, monkeypatch: Any) -> None:
    data = gbm(600, seed=1)
    engine = BacktestEngine(registry=registry)
    for window in range(5, 45):
        engine.run(Idea(window=window), data)
    assert registry.count("idea") == 40
    monkeypatch.setattr(strategies, "strategy_classes", lambda: {"idea": Idea})
    report = certify("idea", data, params={"window": 20}, registry=registry, policy=QUICK)
    assert (report.n_trials, report.n_compared > 2) == (40, True)
    assert "no_prior_search" not in report.data_flags


def test_a_class_without_a_name_is_raw_research(registry: TrialRegistry) -> None:
    class Nameless(BaseStrategy):
        def rule(self, ctx: BarContext) -> tuple[float, str, dict[str, float]]:
            return 1.0, "", {}

    data = gbm(300, seed=1)
    BacktestEngine(registry=registry).run(Nameless(), data)
    (row,) = registry.trials(RAW_FAMILY)
    assert "Nameless" in row.params["strategy"] and registry.count(BaseStrategy.id) == 0
    report = certify("momentum", data, registry=registry, policy=QUICK)
    assert "unattributed_research" in report.data_flags


def test_rows_from_before_versions_were_kept_are_told_apart(tmp_path: Path) -> None:
    """The same parameters with another Sharpe ratio on the same data were run by other code."""
    path = tmp_path / "old.db"
    migrate(path, MIGRATIONS[:6], namespace=NAMESPACE)
    data = gbm(400, seed=1)
    bars, sets = data_fingerprint(data), [{"direction": 1}, {"direction": -1}]
    with connect(path) as conn:
        conn.execute("INSERT INTO trials_backfill VALUES ('members', 'then')")
        for version in range(5):
            for k, params in enumerate(sets):
                for _ in range(2):  # each evaluated twice
                    conn.execute(
                        """INSERT INTO trials (family, params_hash, params_json, dataset, sharpe, created_at, data_hash,
                           bars_hash) VALUES ('edited', ?, '{}', '', ?, ?, ?, ?)""",
                        (params_hash(params), version + k / 10, f"{version}-{k}", bars, bars),
                    )
    registry = TrialRegistry(path)
    assert registry.count("edited") == 10 and registry.versions(["edited"]) == 5
    assert registry.evaluations("edited") == 20
    found = registry.search_on(["edited"], bars, "any")
    assert found.returns == {} and found.unseen == {"edited": 10}  # nobody kept what they earned


def test_two_processes_agree_on_the_same_trial(tmp_path: Path) -> None:
    """Which trial an evaluation is, is decided inside the transaction that writes it."""
    from concurrent.futures import ThreadPoolExecutor

    path = tmp_path / "shared.db"
    TrialRegistry(path)

    def write(k: int) -> None:
        TrialRegistry(path).record("f", {}, version=f"v{k}", outcome="same", data_hash="d")

    with ThreadPoolExecutor(8) as pool:
        list(pool.map(write, range(24)))
    assert TrialRegistry(path).count("f") == 1 and TrialRegistry(path).evaluations("f") == 24


def test_the_test_plugins_do_not_leak_into_other_tests() -> None:
    assert "edited" not in strategies.strategy_classes() and "edited_plugin" not in sys.modules
