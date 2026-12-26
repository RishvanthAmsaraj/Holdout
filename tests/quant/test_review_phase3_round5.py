"""Regression tests for the Phase 3 cold review, round 5 (`.agent/reviews/phase3-round5.md`)."""

from __future__ import annotations

import importlib
import json
import subprocess
import sys
import textwrap
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import numpy as np
import pandas as pd
import pytest

import quantradar.quant.strategies as registry_mod
import quantradar.quant.strategies.mean_reversion as mean_reversion_mod
from quantradar.core.events import Provenance, RadarSignalEvent
from quantradar.core.types import AssetClass, Direction
from quantradar.data_hub.synthetic import gbm
from quantradar.quant.audit.certify import CertificationPolicy, certify
from quantradar.quant.audit.lookahead import StateCheckUnavailable, audit_all, state_carryover
from quantradar.quant.audit.trials import TrialRegistry
from quantradar.quant.backtest.engine import BacktestEngine
from quantradar.quant.runner import run_grid
from quantradar.quant.strategies import build_strategy
from quantradar.quant.strategies.base import BarContext
from quantradar.quant.strategies.identity import code_fingerprint
from quantradar.quant.strategies.momentum import Momentum

FAST = CertificationPolicy(lookahead_cuts=1)
MOMENTUM_GRID = [{"lookback": lb, "threshold": th} for lb in range(10, 70, 10) for th in (0.0, 0.02)]


@pytest.fixture
def plugins(monkeypatch: pytest.MonkeyPatch) -> Iterator[dict[str, type[Any]]]:
    """Register test plugins by id, the way a plugin package would."""
    extra: dict[str, type[Any]] = {}
    real = registry_mod.strategy_classes
    monkeypatch.setattr(registry_mod, "strategy_classes", lambda: {**real(), **extra})
    yield extra


def random_radar(frame: pd.DataFrame, *, every: int = 30, seed: int = 0) -> list[RadarSignalEvent]:
    """A radar with no information: a random direction every ``every`` bars."""
    rng = np.random.default_rng(seed)
    out = []
    for i in range(20, len(frame) - 1, every):
        produced = (frame.index[i] - pd.Timedelta(hours=1)).to_pydatetime()
        out.append(
            RadarSignalEvent(
                ts_event=produced,
                source="test",
                symbol="ASSET",
                asset_class=AssetClass.EQUITY,
                direction=Direction.LONG if rng.random() < 0.5 else Direction.SHORT,
                conviction=0.95,
                provenance=Provenance(synthesizer="rules"),
                as_of=produced,
            )
        )
    return out


# ---------------------------------------------------------------------- R3r5-01: a member searched through a composite
def test_a_base_tuned_through_an_overlay_deflates_the_bases_certification(tmp_path: Path) -> None:
    registry = TrialRegistry(tmp_path / "t.db")
    data = gbm(900, seed=1, sigma=0.01, mu=0.0)
    radar = random_radar(data)
    grid = [{"base": "momentum", "base_params": p, "mode": "gate"} for p in MOMENTUM_GRID]
    results = run_grid("radar_overlay", grid, data, radar=radar, registry=registry)
    best = max((r for r in results if r.sharpe is not None), key=lambda r: r.sharpe).params["base_params"]
    run_grid("momentum", [best, {}], data, registry=registry)  # the documented search, two sets
    rep = certify("momentum", data, grid=[best, {}], registry=registry, policy=FAST)
    assert rep.n_trials >= len(MOMENTUM_GRID)  # every momentum set the overlay tried, not just the two
    assert rep.verdict != "PASS" and "search_not_covered" not in rep.data_flags
    assert rep.n_compared > len(MOMENTUM_GRID)  # with what the overlays earned that held them (R3r7-06)


def test_a_composite_counts_its_own_evaluations_once(tmp_path: Path) -> None:
    """The member rows an overlay's search records are that search's own evaluations: certifying the overlay
    counts them once, under the overlay; certifying the base alone counts them as the base's trials."""
    registry = TrialRegistry(tmp_path / "t.db")
    data = gbm(900, seed=2, sigma=0.01, mu=0.0)
    radar = random_radar(data, seed=2)
    grid = [{"base": "momentum", "base_params": p, "mode": "gate"} for p in MOMENTUM_GRID[:6]]
    run_grid("radar_overlay", grid, data, radar=radar, registry=registry)
    assert registry.count("radar_overlay") == 6 and registry.count("momentum") == 6
    assert registry.count_all(["radar_overlay", "momentum"]) == 6
    rep = certify("radar_overlay", data, grid=grid, radar=radar, registry=registry, policy=FAST)
    assert rep.n_trials == 6 and "search_not_covered" not in rep.data_flags
    assert all(t.member_of == "radar_overlay" for t in registry.trials("momentum"))
    assert registry.sharpes("momentum") == []  # a member row carries no Sharpe of its own


# ---------------------------------------------------------------------- R3r5-06: raw-target research leaves a trace
def test_a_search_through_raw_targets_is_flagged(tmp_path: Path) -> None:
    registry = TrialRegistry(tmp_path / "t.db")
    data = gbm(900, seed=1, sigma=0.01, mu=0.0)
    engine = BacktestEngine(registry=registry)
    sharpes = {}
    for p in MOMENTUM_GRID:
        s = build_strategy("momentum", **p)
        sharpes[json.dumps(p)] = engine.run_targets(s.mask_warmup(s.target_positions(data)), data).metrics()["sharpe"]
    best = json.loads(max(sharpes, key=lambda k: sharpes[k] if sharpes[k] == sharpes[k] else -np.inf))
    engine.run(build_strategy("momentum", **best), data)  # one recorded look at each candidate
    engine.run(build_strategy("momentum"), data)
    rep = certify("momentum", data, grid=[best, {}], registry=registry, policy=FAST)
    assert "unattributed_research" in rep.data_flags and rep.verdict != "PASS"
    assert any("raw target weights" in r for r in rep.reasons)


# ---------------------------------------------------------------------- R3r5-02: state outside the instance
MEMO_PLUGIN = '''
"""Test plugin: one causal rule three ways: no cache, a memo keyed by the symbol and the dates (state that
depends on the data), and a cache of filter weights by window (state that does not)."""
import functools

import numpy as np
import pandas as pd

from quantradar.quant.strategies.momentum import Momentum

_MEMO: dict = {}


@functools.cache
def weights(window: int) -> tuple:
    return tuple([1.0 / window] * window)


class DatedMemo(Momentum):
    id = "dated_memo_r5"

    def prepare(self, frame: pd.DataFrame) -> dict:
        key = (str(frame.attrs.get("symbol")), frame.index[0], frame.index[-1], len(frame), self.params.lookback)
        if key not in _MEMO:
            _MEMO[key] = super().prepare(frame)
        return _MEMO[key]

    def target_positions(self, frame: pd.DataFrame) -> np.ndarray:
        return self.mask_warmup(self._targets(self.prepare(frame)))

    def _targets(self, feats: dict) -> np.ndarray:
        m, thr = np.nan_to_num(feats["momentum"]), self.params.threshold
        return np.where(m > thr, 1.0, np.where(m < -thr, -1.0, 0.0))


class WindowCache(Momentum):
    id = "window_cache_r5"

    def prepare(self, frame: pd.DataFrame) -> dict:
        weights(self.params.lookback)  # cached once per window, the same for any data
        return super().prepare(frame)
'''


@pytest.fixture
def memo_plugin(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, plugins: dict[str, type[Any]]) -> Any:
    pkg = tmp_path / "qr_memo_r5"
    pkg.mkdir()
    (pkg / "__init__.py").write_text("")
    (pkg / "strat.py").write_text(MEMO_PLUGIN)
    monkeypatch.syspath_prepend(str(tmp_path))
    module = importlib.import_module("qr_memo_r5.strat")
    plugins["dated_memo_r5"] = module.DatedMemo
    plugins["window_cache_r5"] = module.WindowCache
    yield module
    for name in ("qr_memo_r5.strat", "qr_memo_r5"):
        sys.modules.pop(name, None)


def test_state_kept_outside_the_instance_is_found_in_fresh_processes(memo_plugin: Any) -> None:
    data = gbm(600, seed=3)
    dated = state_carryover("dated_memo_r5", memo_plugin.DatedMemo, {"ASSET": data})
    assert dated is not None and dated.kind == "state" and "outside the instance" in dated.detail
    assert state_carryover("window_cache_r5", memo_plugin.WindowCache, {"ASSET": data}) is None
    assert state_carryover("momentum", Momentum, {"ASSET": data}) is None
    # this process's warm cache changes nothing: the runs happen in processes that never saw it
    memo_plugin.DatedMemo().prepare(data)
    assert state_carryover("dated_memo_r5", memo_plugin.DatedMemo, {"ASSET": data}) is not None


def test_a_strategy_that_keeps_state_outside_its_instance_cannot_be_certified(tmp_path: Path, memo_plugin: Any) -> None:
    registry = TrialRegistry(tmp_path / "t.db")
    data = gbm(900, seed=4)
    run_grid("dated_memo_r5", [{}, {"lookback": 40}], data, registry=registry)
    rep = certify("dated_memo_r5", data, grid=[{}, {"lookback": 40}], registry=registry, policy=FAST)
    assert rep.verdict == "FAIL" and rep.lookahead == "failed" and "state_outside_instance" in rep.data_flags
    assert any("earlier run in the same process" in r for r in rep.reasons)


def test_the_ci_audit_runs_the_state_check(memo_plugin: Any) -> None:
    report = audit_all(gbm(600, seed=5), strategies={"dated_memo_r5": memo_plugin.DatedMemo}, features={}, cuts=1)
    assert any(f.kind == "state" for f in report.findings), report.findings


def test_a_strategy_no_fresh_process_can_rebuild_is_capped_at_warn(
    tmp_path: Path, plugins: dict[str, type[Any]]
) -> None:
    class LocalMomentum(Momentum):  # defined in a function: no fresh process can import it by name
        id = "local_r5"

    plugins["local_r5"] = LocalMomentum
    with pytest.raises(StateCheckUnavailable):
        state_carryover("local_r5", LocalMomentum, {"ASSET": gbm(300, seed=1)})
    registry = TrialRegistry(tmp_path / "t.db")
    data = gbm(900, seed=6)
    run_grid("local_r5", [{}, {"lookback": 40}], data, registry=registry)
    rep = certify("local_r5", data, grid=[{}, {"lookback": 40}], registry=registry, policy=FAST)
    assert "state_unchecked" in rep.data_flags and rep.verdict != "PASS"


SCRIPT = """
import json, sys
sys.path.insert(0, {root!r})
import quantradar.quant.strategies as reg
from qr_memo_r5.strat import DatedMemo
real = reg.strategy_classes
reg.strategy_classes = lambda: {{**real(), "dated_memo_r5": DatedMemo}}
from quantradar.data_hub.synthetic import gbm
from quantradar.quant.audit.lookahead import state_carryover
data = gbm(400, seed=1)
finding = state_carryover("dated_memo_r5", DatedMemo, {{"ASSET": data}})
print(json.dumps({{"found": finding is not None}}))
"""


def test_a_script_without_a_main_guard_cannot_warm_the_check(tmp_path: Path) -> None:
    """``multiprocessing`` children would run this script again (no ``__name__`` guard) and fill the cache before
    the check: the check's processes must load nothing of the caller's main script."""
    pkg = tmp_path / "qr_memo_r5"
    pkg.mkdir()
    (pkg / "__init__.py").write_text("")
    (pkg / "strat.py").write_text(MEMO_PLUGIN)
    script = tmp_path / "research.py"
    script.write_text(SCRIPT.format(root=str(tmp_path)))
    out = subprocess.run([sys.executable, str(script)], capture_output=True, text=True, timeout=300, check=False)
    assert out.returncode == 0, out.stderr
    assert json.loads(out.stdout.strip().splitlines()[-1]) == {"found": True}


# ---------------------------------------------------------------------- R3r5-03/04/05, N3: what the version covers
def _child(code: str, root: Path) -> dict[str, Any]:
    out = subprocess.run(
        [sys.executable, "-I", "-c", f"import sys\nsys.path.insert(0, {str(root)!r})\n" + textwrap.dedent(code)],
        capture_output=True,
        text=True,
        timeout=120,
        check=False,
    )
    assert out.returncode == 0, out.stderr
    return dict(json.loads(out.stdout.strip().splitlines()[-1]))


HELPED = (
    "from acme_r5h import rules\nfrom quantradar.quant.strategies.momentum import Momentum\n\n"
    "class Helped(Momentum):\n    def prepare(self, frame):\n"
    "        return {k: rules.SIGN * v for k, v in super().prepare(frame).items()}\n"
)


def test_a_helper_reloaded_after_a_version_read_changes_the_version(tmp_path: Path) -> None:
    pkg = tmp_path / "acme_r5h"
    pkg.mkdir()
    (pkg / "__init__.py").write_text("")
    (pkg / "rules.py").write_text("SIGN = 1\n")
    (pkg / "strat.py").write_text(HELPED)
    got = _child(
        f"""
        import importlib, json, pathlib
        from acme_r5h import rules
        from acme_r5h.strat import Helped
        before = Helped().version
        pathlib.Path({str(pkg / "rules.py")!r}).write_text("SIGN = -1\\n")
        importlib.reload(rules)
        print(json.dumps({{"before": before, "after": [Helped().version for _ in range(2)], "sign": rules.SIGN}}))
        """,
        tmp_path,
    )
    assert got["sign"] == -1 and got["before"].startswith("1+")
    assert got["before"] not in got["after"] and got["after"][0] != got["after"][1]  # unverifiable (R3r5-03)


def test_a_patched_method_or_helper_changes_the_version(monkeypatch: pytest.MonkeyPatch) -> None:
    """R3r5-04: the code that runs, not only the source, makes the version."""
    before = Momentum().version
    assert before.startswith("1+")

    def flipped(self: Momentum, ctx: BarContext) -> tuple[float, str, dict[str, float]]:
        return 0.0, "patched", {}

    monkeypatch.setattr(Momentum, "rule", flipped)
    assert "unverifiable-" in Momentum().version and "unverifiable-" in build_strategy("momentum").version
    monkeypatch.undo()
    assert Momentum().version == before
    mr_before = build_strategy("mean_reversion").version
    monkeypatch.setattr(mean_reversion_mod, "rsi", lambda close, period: 100 - close)
    assert "unverifiable-" in build_strategy("mean_reversion").version
    monkeypatch.undo()
    assert build_strategy("mean_reversion").version == mr_before


def test_a_function_whose_code_was_swapped_in_place_is_unverifiable(monkeypatch: pytest.MonkeyPatch) -> None:
    """An in-place ``__code__`` swap (what IPython's autoreload does) or stale bytecode runs code the source does
    not compile to (R3r5-04, N2)."""
    before = Momentum().version

    def other(self: Momentum, ctx: BarContext) -> tuple[float, str, dict[str, float]]:
        return 0.0, "swapped", {}

    monkeypatch.setattr(Momentum.rule, "__code__", other.__code__)
    assert "unverifiable-" in code_fingerprint(Momentum)
    monkeypatch.undo()
    assert Momentum().version == before


def _versions(tmp_path: Path, module: str, cls: str, n: int = 2) -> list[str]:
    got = _child(
        f"import json\nfrom {module} import {cls}\nprint(json.dumps({{'v': [{cls}().version for _ in range({n})]}}))\n",
        tmp_path,
    )
    return list(got["v"])


def test_modules_a_plugin_loads_by_name_are_part_of_its_version(tmp_path: Path) -> None:
    """R3r5-05: ``importlib.import_module`` with a constant name is followed like an import; with a computed one,
    what it loads cannot be known, so the version is unverifiable."""
    pkg = tmp_path / "acme_r5d"
    pkg.mkdir()
    (pkg / "__init__.py").write_text("")
    (pkg / "rules.py").write_text("SIGN = 1\n")
    body = (
        "from quantradar.quant.strategies.momentum import Momentum\n\n"
        "class Dyn(Momentum):\n    def prepare(self, frame):\n"
        "        return {k: rules.SIGN * v for k, v in super().prepare(frame).items()}\n"
    )
    (pkg / "strat.py").write_text("import importlib\nrules = importlib.import_module('acme_r5d.rules')\n" + body)
    first = _versions(tmp_path, "acme_r5d.strat", "Dyn")
    (pkg / "rules.py").write_text("SIGN = -1\n")
    second = _versions(tmp_path, "acme_r5d.strat", "Dyn")
    assert first[0] == first[1] and second[0] == second[1] and first[0] != second[0]
    (pkg / "computed.py").write_text(
        "import importlib\nrules = importlib.import_module('acme_r5d.' + 'rules')\n" + body.replace("Dyn", "Computed")
    )
    computed = _versions(tmp_path, "acme_r5d.computed", "Computed", 3)
    assert len(set(computed)) == 3  # unverifiable: a new version on every read


def test_a_parent_packages_init_is_part_of_the_version(tmp_path: Path) -> None:
    """N3: importing a.b.c runs a/__init__.py and a/b/__init__.py first."""
    (tmp_path / "acme_r5p" / "sub").mkdir(parents=True)
    (tmp_path / "acme_r5p" / "__init__.py").write_text("FACTOR = 1\n")
    (tmp_path / "acme_r5p" / "sub" / "__init__.py").write_text("")
    (tmp_path / "acme_r5p" / "sub" / "strat.py").write_text(
        "from quantradar.quant.strategies.momentum import Momentum\n\nclass Par(Momentum):\n    pass\n"
    )
    first = _versions(tmp_path, "acme_r5p.sub.strat", "Par")
    (tmp_path / "acme_r5p" / "__init__.py").write_text("FACTOR = 20\n")  # of another length: bytecode is kept by it
    second = _versions(tmp_path, "acme_r5p.sub.strat", "Par")
    assert first[0] == first[1] and second[0] == second[1] and first[0] != second[0]


# ---------------------------------------------------------------------- N4: unverifiable code cannot PASS
def test_a_certification_of_unverifiable_code_fails(tmp_path: Path, plugins: dict[str, type[Any]]) -> None:
    ns: dict[str, Any] = {"__name__": __name__, "Momentum": Momentum}
    exec("class GhostR5(Momentum):\n    id = 'ghost_r5'\n", ns)  # noqa: S102 - code with no source in its module
    plugins["ghost_r5"] = ns["GhostR5"]
    registry = TrialRegistry(tmp_path / "t.db")
    data = gbm(900, seed=7)
    run_grid("ghost_r5", [{}, {"lookback": 40}], data, registry=registry)
    rep = certify("ghost_r5", data, grid=[{}, {"lookback": 40}], registry=registry, policy=FAST)
    assert rep.verdict == "FAIL" and "unverifiable_code" in rep.data_flags
    assert any("cannot be verified" in r for r in rep.reasons)
