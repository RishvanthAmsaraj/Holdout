"""Regression tests for the Phase 3 cold review, round 6 (`.agent/reviews/phase3-round6.md`)."""

from __future__ import annotations

import functools
import importlib
import json
import sqlite3
import subprocess
import sys
import textwrap
import time
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import numpy as np
import pandas as pd
import pytest

import quantradar.quant.audit.perturb as perturb_mod
import quantradar.quant.audit.state as state_mod
import quantradar.quant.audit.trials as trials_mod
import quantradar.quant.strategies as registry_mod
import quantradar.quant.strategies.base as base_mod
from quantradar.core.events import Provenance, RadarSignalEvent
from quantradar.core.types import AssetClass, Direction
from quantradar.data_hub.synthetic import gbm
from quantradar.quant.audit.certify import CertificationPolicy, certify
from quantradar.quant.audit.lookahead import StateCheckUnavailable, audit_strategy, audit_universe, state_carryover
from quantradar.quant.audit.trials import TrialRegistry
from quantradar.quant.backtest.engine import BacktestEngine
from quantradar.quant.runner import run_grid
from quantradar.quant.strategies import build_strategy, identity
from quantradar.quant.strategies.base import DECISION_FIELDS, StrategyIntent, replay_decisions, unverifiable_reason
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


def with_signal(frame: pd.DataFrame, seed: int = 0) -> pd.DataFrame:
    """Bars with the ``signal`` column FeatureSign trades (noise: nothing to find)."""
    return frame.assign(signal=np.random.default_rng(seed).normal(size=len(frame)))


def _package(root: Path, name: str, files: dict[str, str]) -> Path:
    pkg = root / name
    pkg.mkdir(parents=True)
    (pkg / "__init__.py").write_text("")
    for module, text in files.items():
        (pkg / f"{module}.py").write_text(textwrap.dedent(text))
    return pkg


def _load(pkg: Path, module: str, monkeypatch: pytest.MonkeyPatch) -> Any:
    monkeypatch.syspath_prepend(str(pkg.parent))
    importlib.invalidate_caches()
    return importlib.import_module(module)


# ---------------------------------------------------------------------- R3r6-01: an intent's prices are decisions too
TAKE_PROFIT = """
from __future__ import annotations

import numpy as np

from quantradar.quant.strategies.base import BarContext, BaseStrategy, StrategyIntent


class DipTakeProfit(BaseStrategy):
    '''Buys a down close and holds a few bars. Its exit price reads the NEXT bar's high (or, with
    ``limit=True``, it enters with a limit at the next bar's low): look-ahead in a price, not a target.'''

    id = "dip_take_profit_r6"
    limit = False

    def prepare(self, frame):
        sym = str(frame.attrs.get("symbol") or "ASSET")
        close = frame["close"].to_numpy(float)
        self._next_high = getattr(self, "_next_high", {})
        self._next_low = getattr(self, "_next_low", {})
        self._next_high[sym] = np.append(frame["high"].to_numpy(float)[1:], np.nan)
        self._next_low[sym] = np.append(frame["low"].to_numpy(float)[1:], np.nan)
        dip = np.zeros(len(close))
        dip[1:] = (close[1:] < close[:-1]).astype(float)
        return {"dip": dip}

    def on_bar(self, ctx: BarContext):
        t = ctx.t
        if ctx.target == 0.0 and ctx.feature("dip") > 0:
            if self.limit:
                yield StrategyIntent(ctx.symbol, 1.0, order_type="limit",
                                     limit_price=float(self._next_low[ctx.symbol][t]), hypothesis="dip")
            else:
                yield StrategyIntent(ctx.symbol, 1.0, take_profit=float(self._next_high[ctx.symbol][t]),
                                     hypothesis="dip")
        elif ctx.target != 0.0 and t % 5 == 0:
            yield StrategyIntent(ctx.symbol, 0.0, hypothesis="time exit")


class DipLimit(DipTakeProfit):
    id = "dip_limit_r6"
    limit = True
"""


def test_replay_decisions_holds_every_price_an_intent_carries(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    mod = _load(_package(tmp_path, "acme_r6tp", {"strat": TAKE_PROFIT}), "acme_r6tp.strat", monkeypatch)
    data = gbm(300, seed=3)
    out = replay_decisions(mod.DipTakeProfit(), {"ASSET": data})
    assert out.shape == (300, 1, len(DECISION_FIELDS))
    priced = np.isfinite(out[:, 0, DECISION_FIELDS.index("take-profit")])
    assert priced.any() and np.allclose(
        out[priced, 0, DECISION_FIELDS.index("take-profit")], data["high"].to_numpy()[1:][priced[:-1]]
    )
    quiet = ~np.isfinite(out[:, 0, 1])  # no intent at the bar: every order field NaN, the target held
    assert quiet.any() and np.isnan(out[quiet, 0, 2:]).all()


@pytest.mark.parametrize(("cls", "field"), [("DipTakeProfit", "take-profit"), ("DipLimit", "limit price")])
def test_a_price_that_reads_the_next_bar_is_found(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, cls: str, field: str
) -> None:
    """R3r6-01: the engine fills at the intent's prices, so the audit compares them; the leak shows only when
    the cut is the very bar the price was decided at, so cuts are made there too."""
    mod = _load(_package(tmp_path, f"acme_r6{cls.lower()}", {"strat": TAKE_PROFIT}), f"acme_r6{cls.lower()}.strat",
                monkeypatch)  # fmt: skip
    data = gbm(1500, seed=1, sigma=0.01, mu=0.0)
    findings = audit_strategy(cls, getattr(mod, cls), data, [200, 700], seed=0)
    assert findings and all(field in f.detail for f in findings), findings


def test_a_price_leak_fails_certification(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, plugins: Any) -> None:
    mod = _load(_package(tmp_path, "acme_r6tpc", {"strat": TAKE_PROFIT}), "acme_r6tpc.strat", monkeypatch)
    plugins["dip_take_profit_r6"] = mod.DipTakeProfit
    registry = TrialRegistry(tmp_path / "t.db")
    data = gbm(900, seed=2, sigma=0.01, mu=0.0)
    run_grid("dip_take_profit_r6", [{}], data, registry=registry)
    rep = certify("dip_take_profit_r6", data, grid=[{}], registry=registry, policy=FAST)
    assert rep.lookahead == "failed" and rep.verdict == "FAIL"


# ---------------------------------------------------------------------- R3r6-02: a cache on disk is state as well
DISK_CACHE = """
from __future__ import annotations

import hashlib
from pathlib import Path

import numpy as np

from quantradar.quant.strategies.feature_sign import FeatureSign

CACHE = Path(__file__).with_name("feature_cache")


class CentredDisk(FeatureSign):
    '''A centred moving average (it reads two bars ahead) cached on disk by symbol and dates, as research code
    caches a slow feature.'''

    id = "centred_disk_r6"

    def prepare(self, frame):
        sym = str(frame.attrs.get("symbol") or "ASSET")
        key = hashlib.sha256(f"{sym}|{frame.index[0]}|{frame.index[-1]}|{len(frame)}".encode()).hexdigest()[:16]
        path = CACHE / f"{key}.npy"
        if path.exists():
            return {"value": np.load(path)}
        close = frame["close"].to_numpy(float)
        value = np.full(len(close), np.nan)
        value[2:-2] = np.convolve(close, np.ones(5) / 5, mode="valid") - close[2:-2]
        CACHE.mkdir(exist_ok=True)
        np.save(path, value)
        return {"value": value}
"""


def test_a_disk_cache_keyed_by_symbol_hides_nothing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, plugins: Any
) -> None:
    """R3r6-02: research fills the cache with the unchanged bars; every audit run, under names no run has used,
    misses it, so the centred average's leak is found, and the state check sees the cache carry one run into
    the next."""
    mod = _load(_package(tmp_path, "acme_r6disk", {"strat": DISK_CACHE}), "acme_r6disk.strat", monkeypatch)
    plugins["centred_disk_r6"] = mod.CentredDisk
    data = gbm(900, seed=1, sigma=0.01, mu=0.0)
    mod.CentredDisk().prepare(data)  # research: the cache is warm for these bars
    assert any(mod.CACHE.iterdir())
    assert audit_strategy("centred_disk_r6", mod.CentredDisk, data, [200, 500], seed=0)
    finding = state_carryover("centred_disk_r6", mod.CentredDisk, {"ASSET": data})
    assert finding is not None and "on disk" in finding.detail


NAMED = """
from __future__ import annotations

from quantradar.quant.strategies.momentum import Momentum


class Named(Momentum):
    '''Trades only the symbols it names: under other names it trades nothing.'''

    id = "named_r6"

    def on_bar(self, ctx):
        if ctx.symbol in ("AAA", "BBB"):
            yield from super().on_bar(ctx)
"""


def test_a_strategy_that_names_its_symbols_is_audited_under_their_own_names(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, plugins: Any
) -> None:
    mod = _load(_package(tmp_path, "acme_r6named", {"strat": NAMED}), "acme_r6named.strat", monkeypatch)
    plugins["named_r6"] = mod.Named
    frames = {"AAA": gbm(500, seed=1), "BBB": gbm(500, seed=2)}
    assert state_mod._names_matter(mod.Named, frames, [])
    assert not state_mod._names_matter(Momentum, frames, [])
    assert audit_universe("named_r6", mod.Named, frames, [100, 300], seed=0) == []
    assert state_carryover("named_r6", mod.Named, frames) is None


def test_radar_signals_are_renamed_with_their_symbols() -> None:
    frames = {"AAA": gbm(50, seed=1)}
    sig = RadarSignalEvent(
        ts_event=frames["AAA"].index[5].to_pydatetime(),
        source="test",
        symbol="AAA",
        asset_class=AssetClass.EQUITY,
        direction=Direction.LONG,
        conviction=0.9,
        provenance=Provenance(synthesizer="rules"),
        as_of=frames["AAA"].index[5].to_pydatetime(),
    )
    names = perturb_mod.fresh_names(frames)
    renamed, sigs = perturb_mod.renamed_bars(frames, [sig], names)
    assert list(renamed) == [names["AAA"]] and renamed[names["AAA"]].attrs["symbol"] == names["AAA"]
    assert sigs[0].symbol == names["AAA"] and sigs[0].direction == Direction.LONG
    assert perturb_mod.fresh_names(frames) != names  # never the same twice


# ---------------------------------------------------------------------- R3r6-03: the data the code reads is code too
SETTINGS = """
from __future__ import annotations

import numpy as np

from quantradar.quant.strategies.feature_sign import FeatureSign

DIRECTION = -1
SCALE = {"k": 1.0}


def flip(x, sign=None):
    return (DIRECTION if sign is None else sign) * x


def same(x):
    return x


TRANSFORM = flip


class Signed(FeatureSign):
    id = "signed_r6"

    def prepare(self, frame):
        out = super().prepare(frame)
        return {"value": SCALE["k"] * TRANSFORM(out["value"])}
"""


def _session_fn(x: Any, s: int = 1) -> Any:
    return x


PATCHES = {
    "a constant": (lambda m: setattr(m, "DIRECTION", 1), lambda m: setattr(m, "DIRECTION", -1), "DIRECTION is 1"),
    "a helper rebound": (lambda m: setattr(m, "TRANSFORM", m.same), lambda m: setattr(m, "TRANSFORM", m.flip),
                         "TRANSFORM is not flip"),
    "a helper wrapped": (lambda m: setattr(m, "TRANSFORM", functools.partial(_session_fn, s=1)),
                         lambda m: setattr(m, "TRANSFORM", m.flip), "TRANSFORM is not flip"),
    "a dict edited in place": (lambda m: m.SCALE.__setitem__("k", -1.0), lambda m: m.SCALE.__setitem__("k", 1.0),
                               "SCALE is {'k': -1.0}"),
    "new defaults": (lambda m: setattr(m.flip, "__defaults__", (1,)),
                     lambda m: setattr(m.flip, "__defaults__", (None,)), "flip's default arguments"),
}  # fmt: skip


@pytest.mark.parametrize("patch", sorted(PATCHES))
def test_patched_module_data_and_rebound_helpers_are_unverifiable(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, patch: str
) -> None:
    """R3r6-03: each of these changes what the strategy computes on every bar, and kept the version."""
    name = f"acme_r6k{sorted(PATCHES).index(patch)}"
    mod = _load(_package(tmp_path, name, {"strat": SETTINGS}), f"{name}.strat", monkeypatch)
    strategy = mod.Signed()
    before = strategy.version
    assert "unverifiable-" not in before and strategy.version == before
    do, undo, why = PATCHES[patch]
    do(mod)
    try:
        assert "unverifiable-" in strategy.version
        reason = unverifiable_reason(strategy)
        assert reason is not None and why in reason, reason
    finally:
        undo(mod)
    assert strategy.version == before and unverifiable_reason(strategy) is None


ANNOTATED = """
from __future__ import annotations

import dataclasses

from quantradar.quant.strategies.feature_sign import FeatureSign

DIRECTION: int = -1


@dataclasses.dataclass(slots=True, frozen=True)
class Knobs:
    scale: float = 1.0


class Annotated(FeatureSign):
    id = "annotated_r6"
    revision: str = "1"

    def prepare(self, frame):
        out = super().prepare(frame)
        return {"value": DIRECTION * Knobs().scale * out["value"]}
"""


def test_an_annotated_constant_is_compared_and_dataclass_fields_are_not(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """``X: int = -1`` binds X like ``X = -1``; a slotted dataclass's field defaults become descriptors, which
    is the library's doing, not a patch."""
    mod = _load(_package(tmp_path, "acme_r6ann", {"strat": ANNOTATED}), "acme_r6ann.strat", monkeypatch)
    strategy = mod.Annotated()
    before = strategy.version
    assert "unverifiable-" not in before, unverifiable_reason(strategy)
    monkeypatch.setattr(mod, "DIRECTION", 1)
    assert "unverifiable-" in strategy.version and "DIRECTION is 1" in (unverifiable_reason(strategy) or "")
    monkeypatch.setattr(mod, "DIRECTION", -1)
    monkeypatch.setattr(mod.Annotated, "revision", "2")
    assert "revision is '2'" in (unverifiable_reason(strategy) or "")
    monkeypatch.setattr(mod.Annotated, "revision", "1")
    assert strategy.version == before


def test_a_patched_constant_fails_certification_and_says_why(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, plugins: Any
) -> None:
    mod = _load(_package(tmp_path, "acme_r6kc", {"strat": SETTINGS}), "acme_r6kc.strat", monkeypatch)
    plugins["signed_r6"] = mod.Signed
    registry = TrialRegistry(tmp_path / "t.db")
    data = with_signal(gbm(600, seed=4, sigma=0.01, mu=0.0))
    monkeypatch.setattr(mod, "DIRECTION", 1)
    run_grid("signed_r6", [{}], data, registry=registry)
    rep = certify("signed_r6", data, grid=[{}], registry=registry, policy=FAST)
    assert "unverifiable_code" in rep.data_flags and rep.verdict == "FAIL"
    assert any("DIRECTION is 1, not the -1 its source gives" in r for r in rep.reasons), rep.reasons


def test_computed_bindings_and_lazy_state_keep_the_version(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """What the source computes, or changes itself, is not compared: a lazily built table, a memo the module
    fills, a constant used as a default, an enum's members and a pydantic model's fields."""
    lazy = """
    from __future__ import annotations

    import enum

    from quantradar.quant.strategies.feature_sign import FeatureSign

    WINDOW = 3
    TABLE = None
    MEMO = {}


    class Mode(enum.Enum):
        LONG = 1
        SHORT = -1


    def table():
        global TABLE
        if TABLE is None:
            TABLE = [WINDOW] * 3
        return TABLE


    def scaled(x, w=WINDOW):
        MEMO[len(x)] = w
        return x * Mode.LONG.value * table()[0] / w


    class Lazy(FeatureSign):
        id = "lazy_r6"

        def prepare(self, frame):
            out = super().prepare(frame)
            return {"value": scaled(out["value"])}
    """
    mod = _load(_package(tmp_path, "acme_r6lazy", {"strat": lazy}), "acme_r6lazy.strat", monkeypatch)
    strategy = mod.Lazy()
    before = strategy.version
    strategy.prepare(with_signal(gbm(50, seed=1)))  # builds the table, fills the memo
    assert mod.TABLE is not None and mod.MEMO
    assert strategy.version == before and "unverifiable-" not in before


# ---------------------------------------------------------------------- R3r6-04: raw research found by its bars
@pytest.mark.parametrize("variant", ["an extra column", "the first 80% of the bars"])
def test_raw_research_on_overlapping_bars_is_flagged(tmp_path: Path, variant: str) -> None:
    registry = TrialRegistry(tmp_path / "t.db")
    data = gbm(900, seed=1, sigma=0.01, mu=0.0)
    seen = data.assign(note=1.0) if variant == "an extra column" else data.iloc[: int(len(data) * 0.8)]
    engine = BacktestEngine(registry=registry)
    for p in MOMENTUM_GRID[:4]:
        s = build_strategy("momentum", **p)
        engine.run_targets(s.mask_warmup(s.target_positions(seen)), seen)
    run_grid("momentum", [{}, MOMENTUM_GRID[0]], data, registry=registry)
    rep = certify("momentum", data, grid=[{}, MOMENTUM_GRID[0]], registry=registry, policy=FAST)
    assert "unattributed_research" in rep.data_flags and rep.verdict != "PASS"
    assert any("4 backtest(s) of raw target weights" in r and "overlapping" in r for r in rep.reasons)


def test_raw_research_elsewhere_is_not_flagged(tmp_path: Path) -> None:
    registry = TrialRegistry(tmp_path / "t.db")
    data = gbm(900, seed=1, sigma=0.01, mu=0.0)
    later = gbm(900, seed=2, sigma=0.01, mu=0.0, start="2040-01-01")
    s = build_strategy("momentum")
    BacktestEngine(registry=registry).run_targets(s.mask_warmup(s.target_positions(later)), later)
    run_grid("momentum", [{}, MOMENTUM_GRID[0]], data, registry=registry)
    rep = certify("momentum", data, grid=[{}, MOMENTUM_GRID[0]], registry=registry, policy=FAST)
    assert "unattributed_research" not in rep.data_flags


# ---------------------------------------------------------------------- R3r6-05: composite rows from before migration 5
def random_radar(frame: pd.DataFrame, *, every: int = 30, seed: int = 0) -> list[RadarSignalEvent]:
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


def test_composite_rows_recorded_before_member_rows_get_them(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """R3r6-05: an overlay search recorded by the round-5 code (no member rows) still deflates the base."""
    path = tmp_path / "t.db"
    registry = TrialRegistry(path)
    data = gbm(900, seed=1, sigma=0.01, mu=0.0)
    radar = random_radar(data)
    grid = [{"base": "momentum", "base_params": p, "mode": "gate"} for p in MOMENTUM_GRID]
    run_grid("radar_overlay", grid, data, radar=radar, registry=registry)
    with sqlite3.connect(path) as conn:  # what an older version left: no member rows, no backfill yet
        conn.execute("DELETE FROM trials WHERE member_of IS NOT NULL")
        conn.execute("DELETE FROM trials_backfill")
    monkeypatch.setattr(trials_mod, "_COMPLETED", set())
    rows = TrialRegistry(path).trials("momentum")
    assert TrialRegistry(path).count("momentum") == len(MOMENTUM_GRID)
    assert rows and all(t.member_of == "radar_overlay" for t in rows)
    monkeypatch.setattr(trials_mod, "_COMPLETED", set())
    assert len(TrialRegistry(path).trials("momentum")) == len(rows)  # once: not added again


# ---------------------------------------------------------------------- N3: a nested search counts once
def test_a_nested_composite_search_counts_once(tmp_path: Path) -> None:
    registry = TrialRegistry(tmp_path / "t.db")
    data = gbm(700, seed=3, sigma=0.01, mu=0.0)
    radar = random_radar(data, seed=3)
    overlays = [{"base": "momentum", "base_params": p, "mode": "gate"} for p in MOMENTUM_GRID[:3]]
    ensembles = [{"members": ["radar_overlay", "mean_reversion"], "member_params": [o, {}]} for o in overlays]
    run_grid("ensemble", ensembles, data, radar=radar, registry=registry)
    momentum_rows = registry.trials("momentum")
    assert momentum_rows and all(t.member_of == "radar_overlay" for t in momentum_rows)
    assert registry.count_all(["radar_overlay", "momentum"]) == 3  # each overlay configuration once, not 6
    assert registry.count_all(["ensemble", "radar_overlay", "momentum", "mean_reversion"]) == 3


# ---------------------------------------------------------------------- R3r6-06: honest code is not refused
def test_an_attrs_helper_class_is_verifiable(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    pytest.importorskip("attrs")
    helper = """
    from __future__ import annotations

    import attrs

    from quantradar.quant.strategies.feature_sign import FeatureSign


    @attrs.define
    class Boxed:
        scale: float = 1.0

        def apply(self, x):
            return self.scale * x


    class UsesAttrs(FeatureSign):
        id = "uses_attrs_r6"

        def prepare(self, frame):
            out = super().prepare(frame)
            return {"value": Boxed(2.0).apply(out["value"])}
    """
    mod = _load(_package(tmp_path, "acme_r6attrs", {"strat": helper}), "acme_r6attrs.strat", monkeypatch)
    strategy = mod.UsesAttrs()
    assert "unverifiable-" not in strategy.version and strategy.version == strategy.version


def _child(root: Path, code: str) -> dict[str, Any]:
    out = subprocess.run(
        [sys.executable, "-I", "-c", f"import sys\nsys.path.insert(0, {str(root)!r})\n" + textwrap.dedent(code)],
        capture_output=True,
        text=True,
        timeout=180,
        check=False,
    )
    assert out.returncode == 0, out.stderr
    return dict(json.loads(out.stdout.strip().splitlines()[-1]))


def test_bytecode_rewritten_by_another_process_after_import_changes_nothing(tmp_path: Path) -> None:
    """R3r6-06: this process runs the code it imported; another process that imports an edited file rewrites
    the .pyc before this one first reads its version."""
    source = (
        "from quantradar.quant.strategies.momentum import Momentum\n\nSIGN = 1\n\n\nclass Pyc(Momentum):\n    pass\n"
    )
    pkg = _package(tmp_path, "acme_r6pyc", {"strat": source})
    reference = _child(
        tmp_path, "import json\nfrom acme_r6pyc.strat import Pyc\nprint(json.dumps({'v': Pyc().version}))"
    )
    got = _child(
        tmp_path,
        f"""
        import json, pathlib, py_compile
        from acme_r6pyc import strat
        path = pathlib.Path({str(pkg / "strat.py")!r})
        path.write_text(path.read_text().replace("SIGN = 1", "SIGN = -1"))
        py_compile.compile(str(path), cfile=strat.__spec__.cached)  # what the other process's import does
        print(json.dumps({{"v": [strat.Pyc().version, strat.Pyc().version], "sign": strat.SIGN}}))
        """,
    )
    assert got["sign"] == 1 and got["v"] == [reference["v"], reference["v"]]


# ---------------------------------------------------------------------- R3r6-07: reading a version stays cheap
def test_an_unrelated_import_does_not_redo_the_walk(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    """The cached version stays cached (the same entry) across an import of another package."""
    strategy = build_strategy("ensemble")
    first = strategy.version
    entries = {cls: identity._FINGERPRINTS[cls] for cls in list(identity._FINGERPRINTS)}
    _load(_package(tmp_path, "acme_r6unrelated", {"mod": "X = 1\n"}), "acme_r6unrelated.mod", monkeypatch)
    started = time.perf_counter()
    versions = {strategy.version for _ in range(20)}
    assert versions == {first} and (time.perf_counter() - started) / 20 < 0.05
    assert all(identity._FINGERPRINTS.get(cls) is entry for cls, entry in entries.items())


# ---------------------------------------------------------------------- N2: one time budget for the state check
SLOW = """
from __future__ import annotations

import time

from quantradar.quant.strategies.momentum import Momentum


class Slow(Momentum):
    id = "slow_r6"

    def prepare(self, frame):
        time.sleep(30)
        return super().prepare(frame)
"""


def test_the_state_check_has_one_time_budget(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, plugins: Any) -> None:
    mod = _load(_package(tmp_path, "acme_r6slow", {"strat": SLOW}), "acme_r6slow.strat", monkeypatch)
    plugins["slow_r6"] = mod.Slow
    monkeypatch.setattr(state_mod, "STATE_CHECK_TIMEOUT_S", 3.0)
    monkeypatch.setattr(state_mod, "_names_matter", lambda *a: False)  # (it would run the slow strategy here)
    started = time.monotonic()
    with pytest.raises(StateCheckUnavailable):
        state_carryover("slow_r6", mod.Slow, {"ASSET": gbm(100, seed=1)})
    assert time.monotonic() - started < 3.0 * 1.8  # one budget for both processes, not one each


def test_intent_prices_are_part_of_the_decisions() -> None:
    """The order fields a decision records are the ones the engine fills at (StrategyIntent's prices)."""
    decided = base_mod._decision(StrategyIntent("ASSET", 1.0, order_type="stop", stop_price=10.0, stop_loss=9.0))
    assert decided[0] == base_mod.ORDER_CODES["stop"] and decided[2] == 10.0 and decided[3] == 9.0
    assert np.isnan(decided[1]) and np.isnan(decided[4])
