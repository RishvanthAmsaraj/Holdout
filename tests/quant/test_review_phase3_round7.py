"""Regression tests for the Phase 3 cold review, round 7: look-ahead is checked at every decision bar, not at
sampled cuts, and a strategy gets bars of its own.

The review's two plugins (R3r7-01) each certified PASS on eight of eight driftless seeds under the default policy."""

from __future__ import annotations

import functools
import math
from collections.abc import Sequence
from typing import Any

import numpy as np
import pandas as pd
import pytest
from hypothesis import given, settings
from hypothesis import strategies as st

import quantradar.quant.strategies as registry_mod
from quantradar.core.events import RadarSignalEvent
from quantradar.data_hub.synthetic import gbm, planted_signal
from quantradar.quant.audit.certify import CertificationPolicy, certify
from quantradar.quant.audit.cv import walk_forward
from quantradar.quant.audit.decoys import DECOYS, EXTRA_BARS, Decoy, decoy_bars
from quantradar.quant.audit.every_bar import (
    audit_as_of,
    audit_every_bar,
    decision_rows,
    first_change,
)
from quantradar.quant.audit.kept import FEW_VALUES, Kept, kept_state
from quantradar.quant.audit.lookahead import audit_all, audit_features, audit_strategy, synthetic_radar
from quantradar.quant.audit.trials import TrialRegistry
from quantradar.quant.backtest.engine import BacktestEngine
from quantradar.quant.ml.baselines import walk_forward_predict
from quantradar.quant.ml.dataset import lagged_features, next_return
from quantradar.quant.runner import run_grid
from quantradar.quant.strategies import build_strategy
from quantradar.quant.strategies.base import (
    BarContext,
    BaseStrategy,
    StrategyIntent,
    replay_decisions,
    universe_targets,
    with_symbol,
)
from quantradar.quant.strategies.ensemble import Ensemble
from quantradar.quant.strategies.momentum import Momentum

BARS = gbm(700, seed=3, sigma=0.012, mu=0.0)


@pytest.fixture
def plugins(monkeypatch: pytest.MonkeyPatch) -> dict[str, type[Any]]:
    """Register test plugins by id, the way a plugin package would."""
    extra: dict[str, type[Any]] = {}
    real = registry_mod.strategy_classes
    monkeypatch.setattr(registry_mod, "strategy_classes", lambda: {**real(), **extra})
    return extra


# ---------------------------------------------------------------------- R3r7-01: the review's two plugins
class TrailTakeProfit(BaseStrategy):
    """Buys a dip in an uptrend. The take-profit is decided once, at the entry, and reads the NEXT bar's high (the
    author meant ``shift(1)``); a trailing stop is restated on every bar the trade is held, so nearly every held
    bar carries a price and only the entries leak."""

    id = "trail_tp_r7"
    drop, hold, trail, trend = 0.0, 60, 0.05, 100

    def __init__(self, *args: Any, **kwargs: Any) -> None:
        super().__init__(*args, **kwargs)
        self._tp: dict[str, np.ndarray] = {}
        self._entry: dict[str, int] = {}
        self._level: dict[str, float | None] = {}
        self._stop: dict[str, float] = {}

    @property
    def warmup_bars(self) -> int:
        return self.trend

    def prepare(self, frame: pd.DataFrame) -> dict[str, np.ndarray]:
        sym = str(frame.attrs["symbol"])
        self._tp[sym] = frame["high"].astype(float).shift(-1).to_numpy()
        for book in (self._entry, self._level, self._stop):
            book.pop(sym, None)
        close = frame["close"].astype(float)
        return {"sma": close.rolling(self.trend, min_periods=self.trend).mean().to_numpy()}

    def _dip(self, ctx: BarContext) -> bool:
        return bool(ctx.close > ctx.feature("sma") and ctx.close < ctx.value("close", 1) * (1.0 - self.drop))

    def _yesterdays_high(self, ctx: BarContext) -> float | None:
        level = float(self._tp[ctx.symbol][ctx.t])
        return level if math.isfinite(level) else None

    def on_bar(self, ctx: BarContext) -> Sequence[StrategyIntent]:
        if ctx.t + 1 < self.warmup_bars:
            return []
        sym = ctx.symbol
        if ctx.target == 0.0:
            if not self._dip(ctx):
                return []
            self._entry[sym], self._level[sym] = ctx.t, self._yesterdays_high(ctx)
            self._stop[sym] = ctx.close * (1.0 - self.trail)
        elif ctx.t - self._entry[sym] >= self.hold:
            return [StrategyIntent(sym, 0.0, hypothesis="time stop")]
        else:
            self._stop[sym] = max(self._stop[sym], ctx.close * (1.0 - self.trail))
        return [StrategyIntent(sym, 1.0, stop_loss=self._stop[sym], take_profit=self._level[sym], hypothesis="dip")]


class ReentryTakeProfit(TrailTakeProfit):
    """The same entry with an honest bracket. When the bracket closes the trade early it re-enters, out at the next
    bar's high: the leak is in a branch that only a fill reaches."""

    id = "reentry_tp_r7"

    def on_bar(self, ctx: BarContext) -> Sequence[StrategyIntent]:
        if ctx.t + 1 < self.warmup_bars:
            return []
        sym, stop = ctx.symbol, ctx.close * (1.0 - self.trail)
        if ctx.target == 0.0:
            if sym in self._entry and ctx.t - self._entry[sym] < self.hold:
                level = self._yesterdays_high(ctx)
                return [StrategyIntent(sym, 1.0, stop_loss=stop, take_profit=level, hypothesis="re-entry")]
            self._entry.pop(sym, None)
            if not self._dip(ctx):
                return []
            self._entry[sym] = ctx.t
            return [StrategyIntent(sym, 1.0, stop_loss=stop, take_profit=ctx.close * 1.02, hypothesis="dip")]
        if ctx.t - self._entry.get(sym, ctx.t) >= self.hold:
            self._entry.pop(sym, None)
            return [StrategyIntent(sym, 0.0, hypothesis="time stop")]
        return []


@pytest.mark.parametrize("seed", range(1, 9))
@pytest.mark.parametrize("cls", [TrailTakeProfit, ReentryTakeProfit])
def test_a_price_leak_at_a_few_bars_is_found_on_every_seed(cls: type[BaseStrategy], seed: int) -> None:
    (found,) = audit_every_bar(cls.id, cls, {"ASSET": gbm(2520, seed=seed, sigma=0.01, mu=0.0)})
    assert found.kind == "strategy:event" and "take-profit" in found.detail and found.cut >= 99


@pytest.mark.parametrize("cls", [TrailTakeProfit, ReentryTakeProfit])
def test_the_reviews_plugins_fail_certification(cls: type[BaseStrategy], plugins: Any, tmp_path: Any) -> None:
    plugins[cls.id] = cls
    registry, data = TrialRegistry(tmp_path / "trials.db"), gbm(2520, seed=1, sigma=0.01, mu=0.0)
    run_grid(cls.id, [{}], data, registry=registry)
    report = certify(cls.id, data, grid=[{}], registry=registry)  # the default policy
    assert report.verdict == "FAIL" and report.lookahead == "failed"
    assert any("take-profit decided at bar" in reason for reason in report.reasons)


# ---------------------------------------------------------------------- R3r7-01: anything prepare hides
class Hidden(BaseStrategy):
    """Long while the close is above its 20-bar mean (causal), unless ``veto`` says otherwise; subclasses decide the
    veto from something ``prepare`` kept."""

    id = "hidden_r7"

    @property
    def warmup_bars(self) -> int:
        return 20

    def prepare(self, frame: pd.DataFrame) -> dict[str, np.ndarray]:
        self.keep(frame, str(frame.attrs["symbol"]))
        close = frame["close"].astype(float)
        return {"above": (close > close.rolling(20, min_periods=20).mean()).to_numpy(float)}

    def keep(self, frame: pd.DataFrame, sym: str) -> None: ...

    def veto(self, ctx: BarContext) -> bool:
        return False

    def on_bar(self, ctx: BarContext) -> Sequence[StrategyIntent]:
        if ctx.t + 1 < self.warmup_bars:
            return []
        want = 1.0 if ctx.feature("above") and not self.veto(ctx) else 0.0
        return [] if want == ctx.target else [StrategyIntent(ctx.symbol, want, hypothesis="trend")]


class NextBarFalls(Hidden):
    def keep(self, frame: pd.DataFrame, sym: str) -> None:
        self._falls = (frame["close"].shift(-1) < frame["close"]).to_numpy()

    def veto(self, ctx: BarContext) -> bool:
        return bool(self._falls[ctx.t])


class WholeSampleVolatility(Hidden):
    def keep(self, frame: pd.DataFrame, sym: str) -> None:
        self._vol = float(np.log(frame["close"]).diff().std())

    def veto(self, ctx: BarContext) -> bool:
        return abs(ctx.close / ctx.value("close", 1) - 1.0) > 2.0 * self._vol


class WholeSampleVolume(Hidden):
    def keep(self, frame: pd.DataFrame, sym: str) -> None:
        self._adv = float(frame["volume"].mean())

    def veto(self, ctx: BarContext) -> bool:
        return ctx.volume > 1.5 * self._adv


class OutBeforeTheEnd(Hidden):
    """Flat for the last ten bars of the data: it knows where the data ends."""

    def keep(self, frame: pd.DataFrame, sym: str) -> None:
        self._n = len(frame)

    def veto(self, ctx: BarContext) -> bool:
        return ctx.t >= self._n - 10


class OutBeforeTheLastDate(Hidden):
    def keep(self, frame: pd.DataFrame, sym: str) -> None:
        self._last = frame.index[-1]

    def veto(self, ctx: BarContext) -> bool:
        return bool(ctx.ts >= self._last - pd.Timedelta(days=20))


class KeepsTheFrame(Hidden):
    def keep(self, frame: pd.DataFrame, sym: str) -> None:
        self._frame = frame

    def veto(self, ctx: BarContext) -> bool:
        return bool(self._frame["low"].iloc[min(ctx.t + 1, len(self._frame) - 1)] < 0.99 * ctx.close)


class KeepsItsFeatures(Hidden):
    def prepare(self, frame: pd.DataFrame) -> dict[str, np.ndarray]:
        self._mine = super().prepare(frame)
        return self._mine

    def veto(self, ctx: BarContext) -> bool:
        return not self._mine["above"][min(ctx.t + 1, len(self._mine["above"]) - 1)]


class GapAhead(Hidden):
    """Flat before a long gap in the dates: it reads the next bar's date (never a price)."""

    def keep(self, frame: pd.DataFrame, sym: str) -> None:
        index = pd.DatetimeIndex(frame.index)
        self._gap = np.append((index[1:] - index[:-1]) > pd.Timedelta(days=2), False)

    def veto(self, ctx: BarContext) -> bool:
        return bool(self._gap[ctx.t])


GLOBAL: dict[str, Any] = {}


class InAGlobal(Hidden):
    def keep(self, frame: pd.DataFrame, sym: str) -> None:
        GLOBAL["next"] = frame["close"].shift(-1).to_numpy()

    def veto(self, ctx: BarContext) -> bool:
        return bool(GLOBAL["next"][ctx.t] < ctx.close)


class PastTheBar(Hidden):
    """Reaches behind the context's guard for the next bar."""

    def veto(self, ctx: BarContext) -> bool:
        ahead = ctx._cols["close"][ctx.t + 1 : ctx.t + 2]
        return bool(ahead.size and ahead[0] < ctx.close)


class PastTheBarByIndex(Hidden):
    def veto(self, ctx: BarContext) -> bool:
        return bool(ctx._cols["close"][ctx.t + 1] < ctx.close)


class BehindAView(Hidden):
    """The public, read-only history is a view, and numpy links a view to the whole array."""

    def prepare(self, frame: pd.DataFrame) -> dict[str, np.ndarray]:
        return {**super().prepare(frame), "close": frame["close"].to_numpy(copy=True)}

    def veto(self, ctx: BarContext) -> bool:
        whole = ctx.feature_history("close", 5)
        while isinstance(whole.base, np.ndarray):
            whole = whole.base
        return bool(whole[ctx.t + 1] < ctx.close)


class FlagAhead(Hidden):
    """The next bar's value of a true/false feature, which no NaN can stand in for."""

    def prepare(self, frame: pd.DataFrame) -> dict[str, np.ndarray]:
        out = super().prepare(frame)
        return {**out, "rises": np.diff(frame["close"].to_numpy(), prepend=np.nan) > 0}

    def veto(self, ctx: BarContext) -> bool:
        return not ctx._features["rises"][ctx.t + 1]


class CountAhead(Hidden):
    def prepare(self, frame: pd.DataFrame) -> dict[str, np.ndarray]:
        out = super().prepare(frame)
        return {**out, "lot": (frame["volume"].to_numpy() // 1000).astype(np.int64)}

    def veto(self, ctx: BarContext) -> bool:
        return bool(ctx._features["lot"][ctx.t + 1] % 2)


class SignAhead(Hidden):
    """A +1/-1 signal read one bar too far: whatever stands in for it must not have its sign (R3r7-10)."""

    kind: type[np.integer] = np.int64

    def prepare(self, frame: pd.DataFrame) -> dict[str, np.ndarray]:
        close = frame["close"]
        return {**super().prepare(frame), "side": np.where(close > close.shift(1), 1, -1).astype(self.kind)}

    def veto(self, ctx: BarContext) -> bool:
        return bool(ctx._features["side"][ctx.t + 1] > 0)


class ShortSignAhead(SignAhead):
    kind = np.int8


class TickAhead(Hidden):
    """Is the next close, in ticks, above this one?"""

    def prepare(self, frame: pd.DataFrame) -> dict[str, np.ndarray]:
        return {**super().prepare(frame), "ticks": (frame["close"] * 100).round().astype(np.int64).to_numpy()}

    def veto(self, ctx: BarContext) -> bool:
        ticks = ctx._features["ticks"]
        return bool(ticks[ctx.t + 1] > ticks[ctx.t])


class SameAhead(TickAhead):
    """Is the next state the same as this one? (An unsigned one.)"""

    def prepare(self, frame: pd.DataFrame) -> dict[str, np.ndarray]:
        out = super().prepare(frame)
        return {**out, "ticks": (out["ticks"] // 50 % 4).astype(np.uint8)}

    def veto(self, ctx: BarContext) -> bool:
        ticks = ctx._features["ticks"]
        return bool(ticks[ctx.t + 1] == ticks[ctx.t])


class AnyAhead(SameAhead):
    """Is there a next one at all (is it not zero)?"""

    def veto(self, ctx: BarContext) -> bool:
        return bool(ctx._features["ticks"][ctx.t + 1])


HIDDEN = [
    NextBarFalls,
    WholeSampleVolatility,
    WholeSampleVolume,
    OutBeforeTheEnd,
    OutBeforeTheLastDate,
    KeepsTheFrame,
    KeepsItsFeatures,
    GapAhead,
    InAGlobal,
    PastTheBar,
    PastTheBarByIndex,
    BehindAView,
    FlagAhead,
    CountAhead,
    SignAhead,
    ShortSignAhead,
    TickAhead,
    SameAhead,
    AnyAhead,
]


@pytest.mark.parametrize("cls", HIDDEN, ids=lambda c: c.__name__)
def test_a_decision_from_something_prepare_kept_is_found(cls: type[BaseStrategy]) -> None:
    (found,) = audit_every_bar(cls.__name__, cls, {"ASSET": BARS})
    assert found.kind == "strategy:event"
    assert "outside the features it returned" in found.detail


def test_the_same_strategy_without_the_hidden_input_passes() -> None:
    assert audit_every_bar("hidden", Hidden, {"ASSET": BARS}) == []


# ---------------------------------------------------------------------- a choice made from the whole history
class BestOfThree(Hidden):
    """Optimises itself: ``prepare`` returns every window's signal, all causal, and keeps which window did best on
    the whole history. A choice of three may come out the same on every decoy."""

    windows = (10, 40, 120)

    @property
    def warmup_bars(self) -> int:
        return max(self.windows)

    def prepare(self, frame: pd.DataFrame) -> dict[str, np.ndarray]:
        close = frame["close"].astype(float)
        returns = close.pct_change().shift(-1).fillna(0.0)
        out = {str(w): (close > close.rolling(w, min_periods=w).mean()).to_numpy(float) for w in self.windows}
        self._choose(max(self.windows, key=lambda w: float((out[str(w)] * returns).sum())))
        return out

    def _choose(self, best: int) -> None:
        self._best = best

    def _chosen(self) -> int:
        return self._best

    def on_bar(self, ctx: BarContext) -> Sequence[StrategyIntent]:
        if ctx.t + 1 < self.warmup_bars:
            return []
        want = ctx.feature(str(self._chosen()))
        return [] if want == ctx.target else [StrategyIntent(ctx.symbol, want, hypothesis="best window")]


class BestInADict(BestOfThree):
    def _choose(self, best: int) -> None:
        self._state = {"tuning": [{"window": best, "tried": len(self.windows)}]}

    def _chosen(self) -> int:
        return int(self._state["tuning"][0]["window"])  # type: ignore[call-overload]


class Tuned:
    __slots__ = ("window",)

    def __init__(self, window: int) -> None:
        self.window = window


class BestInAnObject(BestOfThree):
    def _choose(self, best: int) -> None:
        self._tuned = Tuned(best)

    def _chosen(self) -> int:
        return self._tuned.window


class BestOnTheClass(BestOfThree):
    def _choose(self, best: int) -> None:
        type(self)._shared_best = best  # type: ignore[attr-defined]

    def _chosen(self) -> int:
        return int(type(self)._shared_best)  # type: ignore[attr-defined]


class BestInAGlobal(BestOfThree):
    def _choose(self, best: int) -> None:
        GLOBAL["best"] = best

    def _chosen(self) -> int:
        return int(GLOBAL["best"])


class BestInAClosure(BestOfThree):
    def _choose(self, best: int) -> None:
        self._get = lambda: best

    def _chosen(self) -> int:
        return self._get()


class BestAsADefault(BestOfThree):
    def _choose(self, best: int) -> None:
        self._get = lambda w=best: w

    def _chosen(self) -> int:
        return self._get()


class BestAsAPartial(BestOfThree):
    def _choose(self, best: int) -> None:
        self._get = functools.partial(int, best)

    def _chosen(self) -> int:
        return self._get()


class BestAsAMethod(BestOfThree):
    def _choose(self, best: int) -> None:
        self._get = {10: self._short, 40: self._medium, 120: self._long}[best]

    def _chosen(self) -> int:
        return self._get()

    def _short(self) -> int:
        return 10

    def _medium(self) -> int:
        return 40

    def _long(self) -> int:
        return 120


CHOICES = [
    BestOfThree,
    BestInADict,
    BestInAnObject,
    BestOnTheClass,
    BestInAGlobal,
    BestInAClosure,
    BestAsADefault,
    BestAsAPartial,
    BestAsAMethod,
]


class LongIfItRoseOverall(Hidden):
    """One bit of the future: whether the last close is above the first."""

    def keep(self, frame: pd.DataFrame, sym: str) -> None:
        self._rose = bool(frame["close"].iloc[-1] > frame["close"].iloc[0])

    def veto(self, ctx: BarContext) -> bool:
        return not self._rose


@pytest.mark.parametrize("seed", range(4))
@pytest.mark.parametrize("cls", [*CHOICES, LongIfItRoseOverall], ids=lambda c: c.__name__)
def test_a_choice_made_from_the_whole_history_is_found(cls: type[BaseStrategy], seed: int) -> None:
    data = gbm(700, seed=seed, sigma=0.012, mu=0.0)
    assert audit_every_bar(cls.__name__, cls, {"ASSET": data}), f"{cls.__name__} on seed {seed}"


def test_a_choice_the_decoys_agree_on_is_still_found(monkeypatch: pytest.MonkeyPatch) -> None:
    """With no decoys at all, what the bars up to each bar would have chosen finds it."""
    monkeypatch.setattr("quantradar.quant.audit.every_bar.DECOYS", ())
    for cls in (*CHOICES, LongIfItRoseOverall):
        (found,) = audit_every_bar(cls.__name__, cls, {"ASSET": BARS})
        assert found.perturbation == "as-of" and "has only the bars up to" in found.detail

    class Two(Ensemble):
        id = "two_r7"

        def __init__(self, *args: Any, **kwargs: Any) -> None:
            super().__init__(*args, **kwargs)
            self.members = [Momentum(), RuleOfBest()]

    class RuleOfBest(BestOfThree):
        id = "rule_of_best_r7"

        def rule(self, ctx: BarContext) -> tuple[float, str, dict[str, float]]:
            return ctx.feature(str(self._chosen())), "", {}

    (found,) = audit_every_bar("two", Two, {"ASSET": BARS})  # in a composite's member
    assert "member 1 _best" in found.detail


def test_what_a_strategy_keeps_but_does_not_use_is_no_fault() -> None:
    class Harmless(Hidden):
        def keep(self, frame: pd.DataFrame, sym: str) -> None:
            self.last_close = float(frame["close"].iloc[-1])
            self.rose = bool(frame["close"].iloc[-1] > frame["close"].iloc[0])
            self.history = frame

    assert audit_every_bar("harmless", Harmless, {"ASSET": BARS}) == []


def test_kept_state_says_where_things_are() -> None:
    class Holds(Hidden):
        def __init__(self) -> None:
            super().__init__()
            self.book = {"AAA.qa1": [1, {"x": 2.0}]}
            self.tuned = Tuned(3)
            self.unpicklable = (i for i in range(3))
            self.cache = dict.fromkeys(range(1000), "x")
            self.table = np.zeros(200_000)
            self.me = self

    places = kept_state(Holds(), {"AAA": "AAA.qa1"})
    assert {"book['AAA'][0]", "book['AAA'][1]['x']", "tuned.window", "params", "book (size)"} <= set(places)
    assert f"{__name__}.GLOBAL (size)" in places  # the module the class is from
    assert "cache (items)" in places and "cache[0]" not in places
    assert not {"unpicklable", "table", "me"} & set(places)
    assert places == kept_state(Holds(), {"AAA": "AAA.qa1"})


def test_the_bars_tried_cover_every_other_value_of_what_took_few() -> None:
    kept = Kept()
    for t in range(100):
        state = {"best": f"w{t // 40}", "mean": f"m{t}", "side": "up" if t < 10 else "down"}
        kept.note(t, state, {"best": "w2", "mean": "m99", "side": "down"})
    tried = kept.bars_to_try()
    assert len(tried) == 2  # w0 and w1; "up" shares a bar with w0; the mean takes a new value at every bar
    assert any(t < 10 for t, _ in tried) and any(40 <= t < 80 for t, _ in tried)
    assert not any("mean" in places for _, places in tried)
    merged = Kept()
    merged.merge(kept)
    assert merged.bars_to_try() == tried
    many = Kept()
    for t in range(FEW_VALUES + 1):
        many.note(t, {"x": str(t)}, {"x": "full"})
    assert many.bars_to_try() == []


# ---------------------------------------------------------------------- R3r7-01: features, at every bar
class SparseLeak(Hidden):
    """A take-profit column filled in at the entry bars only, from the next bar's high."""

    def prepare(self, frame: pd.DataFrame) -> dict[str, np.ndarray]:
        out = super().prepare(frame)
        entries = np.flatnonzero(np.diff(out["above"], prepend=0.0) > 0)
        level = np.full(len(frame), np.nan)
        level[entries] = frame["high"].shift(-1).to_numpy()[entries]
        return {**out, "tp": level}

    def on_bar(self, ctx: BarContext) -> Sequence[StrategyIntent]:
        made = super().on_bar(ctx)
        tp = ctx.feature("tp")
        return [StrategyIntent(i.symbol, i.target_weight, take_profit=tp if tp > 0 else None) for i in made]


class Normalised(Hidden):
    def prepare(self, frame: pd.DataFrame) -> dict[str, np.ndarray]:
        close = frame["close"].astype(float)
        return {"above": (close > close.mean()).to_numpy(float)}


class NeedsFortyBars(Hidden):
    """Says it is ready after 20 bars, but cannot be prepared on fewer than 40."""

    def prepare(self, frame: pd.DataFrame) -> dict[str, np.ndarray]:
        if len(frame) < 40:
            raise ValueError("need 40 bars")
        return super().prepare(frame)


class OneNumber(Hidden):
    def prepare(self, frame: pd.DataFrame) -> dict[str, np.ndarray]:
        return {**super().prepare(frame), "n": np.array([float(len(frame))])}


class OtherSymbolsFuture(Hidden):
    """The second symbol's feature reads the first one's next close."""

    def prepare(self, frame: pd.DataFrame) -> dict[str, np.ndarray]:
        out = super().prepare(frame)
        lead = getattr(self, "_lead", None)
        self._lead = frame["close"].shift(-1).to_numpy()
        return out if lead is None else {"above": (lead > frame["close"]).to_numpy(float)}


@pytest.mark.parametrize(
    ("cls", "says"),
    [
        (SparseLeak, "feature 'tp' at bar"),
        (Normalised, "feature 'above' at bar"),
        (NeedsFortyBars, "raised ValueError: need 40 bars on the bars up to 19"),
        (OneNumber, "one value per bar is needed"),
        (OtherSymbolsFuture, "BBB: feature 'above' at bar"),
    ],
)
def test_a_feature_the_bars_to_date_do_not_give_is_found(cls: type[BaseStrategy], says: str) -> None:
    frames = {"AAA": BARS, "BBB": gbm(700, seed=8, sigma=0.012, mu=0.0)}
    found = audit_every_bar(cls.__name__, cls, frames)
    assert found and found[0].kind == "features" and found[0].perturbation == "as-of"
    assert says in found[0].detail


def test_a_sparse_leak_in_a_feature_pipeline_is_found() -> None:
    def spikes(frame: pd.DataFrame) -> dict[str, np.ndarray]:
        out = np.zeros(len(frame))
        if len(frame) > 334:
            out[333] = float(frame["close"].iloc[334])
        return {"spike": out}

    assert audit_features("spikes", spikes, BARS, [100, 500], every_bar=False) == []
    (found,) = audit_features("spikes", spikes, BARS, [100, 500])
    assert found.cut == 333


def test_strategies_that_follow_the_contract_pass() -> None:
    class Bookkeeper(Hidden):
        """State from bar to bar, cleared by ``prepare``; reads histories, its position, and other symbols' last
        closes as it is handed them."""

        def keep(self, frame: pd.DataFrame, sym: str) -> None:
            self.entry: dict[str, float] = {}
            self.closes: dict[str, float] = {}

        def on_bar(self, ctx: BarContext) -> Sequence[StrategyIntent]:
            self.closes[ctx.symbol] = ctx.close
            if ctx.t + 1 < self.warmup_bars:
                return []
            basket = float(np.mean(list(self.closes.values())))
            entry = self.entry.get(ctx.symbol)
            if ctx.target > 0 and entry is not None and ctx.history(5).min() < 0.95 * entry:
                self.entry.pop(ctx.symbol)
                return [StrategyIntent(ctx.symbol, 0.0, hypothesis="stop")]
            if ctx.target == 0 and ctx.feature("above") and ctx.close < 5 * basket:
                self.entry[ctx.symbol] = ctx.close
                stop, level = 0.97 * ctx.close, 1.04 * ctx.close
                return [StrategyIntent(ctx.symbol, 1.0, stop_loss=stop, take_profit=level, hypothesis="trend")]
            return []

    class ByName(Hidden):
        def veto(self, ctx: BarContext) -> bool:
            return ctx.symbol not in ("AAA",)

    class Rank(BaseStrategy):
        """Cross-sectional: holds the symbol with the best momentum. ``on_bar`` hears of the symbols one by one and
        decides for all of them at the last."""

        id = "rank_r7"

        def __init__(self) -> None:
            super().__init__()
            self.symbols: list[str] = []
            self.seen: dict[str, float] = {}
            self.held: dict[str, float] = {}

        @property
        def warmup_bars(self) -> int:
            return 30

        def prepare(self, frame: pd.DataFrame) -> dict[str, np.ndarray]:
            self.symbols.append(str(frame.attrs["symbol"]))
            return {"momentum": frame["close"].pct_change(29).to_numpy(), "up": (frame["close"].diff() > 0).to_numpy()}

        def on_bar(self, ctx: BarContext) -> Sequence[StrategyIntent]:
            self.seen[ctx.symbol] = ctx.feature("momentum") + 0.001 * (~ctx.feature_history("up", 3)).sum()
            if ctx.symbol != self.symbols[-1] or ctx.t + 1 < self.warmup_bars:
                return []
            best = max(self.seen, key=self.seen.__getitem__)
            want = {s: 1.0 if s == best else 0.0 for s in self.symbols}
            moved = [s for s in self.symbols if want[s] != self.held.get(s, 0.0)]
            self.held = want
            return [StrategyIntent(s, want[s], hypothesis="strongest") for s in moved]

    frames = {"AAA": BARS, "BBB": gbm(700, seed=9, sigma=0.012, mu=0.0)}
    for cls in (Bookkeeper, ByName, Rank):
        assert audit_every_bar(cls.__name__, cls, frames) == []


def test_a_strategy_that_is_not_reproducible_is_named_as_such() -> None:
    class Dice(Hidden):
        def veto(self, ctx: BarContext) -> bool:
            return bool(np.random.default_rng().random() < 0.5)

    (found,) = audit_every_bar("dice", Dice, {"ASSET": BARS})
    assert "not reproducible" in found.detail


def test_radar_readers_are_checked_with_their_signals() -> None:
    frame = with_symbol(BARS, "AAA")
    radar = synthetic_radar(frame, np.random.default_rng(4))
    assert audit_every_bar("overlay", lambda: build_strategy("radar_overlay"), {"AAA": frame}, radar=radar) == []

    class Peeks(Hidden):
        side: float

        def on_radar(self, signal: RadarSignalEvent, ctx: BarContext) -> Sequence[StrategyIntent]:
            assert signal.symbol == ctx.symbol
            self.side = signal.conviction
            return []

        def keep(self, frame: pd.DataFrame, sym: str) -> None:
            self.side, self._next = 0.0, frame["close"].shift(-1).to_numpy()

        def veto(self, ctx: BarContext) -> bool:
            return self.side > 0.9 and bool(self._next[ctx.t] < ctx.close)

    (found,) = audit_every_bar("peeks", Peeks, {"AAA": frame}, radar=radar)
    assert found.kind == "strategy:event"


# ---------------------------------------------------------------------- decoys
@settings(max_examples=60, deadline=None)
@given(
    seed=st.integers(0, 10_000),
    n=st.integers(1, 120),
    decoy=st.sampled_from(DECOYS),
    holes=st.booleans(),
    negative=st.booleans(),
)
def test_a_decoy_is_valid_bars_that_share_nothing(seed: int, n: int, decoy: Decoy, holes: bool, negative: bool) -> None:
    rng = np.random.default_rng(seed)
    frame = gbm(max(n, 2), seed=seed).iloc[:n].assign(note=[f"n{i}" for i in range(n)], score=rng.normal(size=n))
    if negative:  # a spread: prices may be zero or below
        frame[["open", "high", "low", "close"]] -= float(frame["close"].median())
    if holes and n > 3:
        frame.iloc[2, frame.columns.get_loc("close")] = np.nan
        frame.iloc[1, frame.columns.get_loc("score")] = np.nan
    frame.attrs["symbol"] = "AAA"
    got = decoy_bars(frame, decoy, rng)
    assert list(got.columns) == list(frame.columns) and got.attrs == frame.attrs
    assert len(got) == n + EXTRA_BARS and got.index.is_monotonic_increasing and got.index.is_unique
    assert got.index[0] == frame.index[0]
    if not decoy.reorder:
        assert got.index[:n].equals(frame.index)
    ohlc = got[["open", "high", "low", "close"]].dropna()
    assert (ohlc["high"] >= ohlc[["open", "close", "low"]].max(axis=1) - 1e-9).all()
    assert (ohlc["low"] <= ohlc[["open", "close"]].min(axis=1) + 1e-9).all()
    if not negative:
        assert (ohlc > 0).all(axis=None)
    known = frame["close"].notna().to_numpy()
    assert not np.isclose(got["close"].to_numpy()[:1][known[:1]], frame["close"].to_numpy()[:1][known[:1]]).any()
    assert set(got["note"]) <= set(frame["note"])
    assert set(got["score"].dropna()) <= set(frame["score"].dropna())
    if not decoy.reorder:
        assert got["close"].isna().to_numpy()[:n].tolist() == frame["close"].isna().tolist()


def test_the_decoys_differ_from_the_bars_in_every_summary_a_strategy_might_keep() -> None:
    def summary(f: pd.DataFrame) -> np.ndarray:
        r = np.log(f["close"]).diff()
        gaps = pd.Series(f.index).diff().dt.days
        return np.array([r.mean(), r.std(), r.abs().max(), f["volume"].mean(), f["close"].mean(), len(f), gaps.sum()])

    real = summary(BARS)
    for i, decoy in enumerate(DECOYS):
        other = summary(decoy_bars(BARS, decoy, np.random.default_rng(i)))
        assert (np.abs(other / real - 1.0) > 0.03).all(), decoy.name
    assert (
        np.log(decoy_bars(BARS, DECOYS[0], np.random.default_rng(0))["close"])
        .diff()[1:700]
        .corr(np.log(BARS["close"]).diff()[1:])
        < -0.9
    )  # mirrored: a rise is a fall


# ---------------------------------------------------------------------- the pieces
def test_first_change() -> None:
    a = [(3, StrategyIntent("AAA", 1.0)), (9, StrategyIntent("AAA", 0.0))]
    assert first_change(a, list(a)) is None
    assert first_change(a, a[:1]) == (9, "AAA", "order") == first_change(a[:1], a)
    assert first_change(a, [(2, StrategyIntent("BBB", 1.0)), *a[1:]]) == (2, "BBB", "order")
    b = [(3, StrategyIntent("AAA", 1.0, take_profit=5.0)), a[1]]
    assert first_change(a, b) == (3, "AAA", "take-profit")
    c = [(3, StrategyIntent("AAA", 1.0, take_profit=5.0 * (1 + 1e-13))), a[1]]
    assert first_change(b, c) is None  # rounding
    d = [(3, StrategyIntent("AAA", 1.0, order_type="limit", limit_price=5.0)), a[1]]
    assert first_change(a, d) == (3, "AAA", "order type")


def test_decision_rows() -> None:
    assert decision_rows(10, 3, []) == [2, 3, 4, 5, 6, 7, 8]  # none at the last bar
    assert decision_rows(10, 5, [0, 1, 9]) == [0, 1, 4, 5, 6, 7, 8]
    assert decision_rows(10, 0, []) == list(range(9))
    some = decision_rows(1000, 100, list(range(200, 210)), limit=40, seed=1)
    assert len(some) == 40 and len(set(some) & set(range(200, 210))) >= 10 and some == sorted(some)
    assert decision_rows(1000, 100, [], limit=40, seed=1) == decision_rows(1000, 100, [], limit=40, seed=1)


def test_several_processes_give_the_same_answer() -> None:
    frames, rows = {"ASSET": BARS}, list(range(19, 519))
    for name in ("momentum", "ensemble"):
        built = build_strategy(name)
        rebuild = (name, {}, built.version)
        one = audit_as_of(name, lambda b=built: type(b)(), frames, rows)  # type: ignore[misc]
        two = audit_as_of(name, lambda b=built: type(b)(), frames, rows, workers=2, rebuild=rebuild)  # type: ignore[misc]
        assert one[0] == two[0] == [] and one[1].bars_to_try() == two[1].bars_to_try() == []


# ---------------------------------------------------------------------- R3r7-02: a forecast live has too
@pytest.mark.parametrize("model", ["ridge", "logistic"])
def test_a_walk_forward_forecast_is_the_one_the_rows_up_to_it_give(model: Any) -> None:
    """The first test block used to wait for all its rows, so the backtest had forecasts there that live had not."""
    data = gbm(170, seed=5)
    x, y = lagged_features(data), next_return(data)
    whole = walk_forward_predict(x, y, model=model, train=100, test=20)
    assert np.isfinite(whole[100:]).all() and np.isnan(whole[:100]).all()
    for t in range(98, 169):
        now = walk_forward_predict(x.iloc[: t + 1], y.iloc[: t + 1], model=model, train=100, test=20)
        np.testing.assert_allclose(now, whole[: t + 1], rtol=1e-9, equal_nan=True, err_msg=str(t))


@given(train=st.integers(5, 40), test=st.integers(1, 20), extra=st.integers(1, 70), cut=st.integers(1, 70))
def test_the_splits_of_the_first_rows_are_the_splits_of_all_rows_cut_short(
    train: int, test: int, extra: int, cut: int
) -> None:
    n, m = train + max(extra, cut), train + min(extra, cut)
    whole = walk_forward(n, train=train, test=test, anchored=True, partial_last=True, label_horizon=1, embargo=1)
    part = walk_forward(m, train=train, test=test, anchored=True, partial_last=True, label_horizon=1, embargo=1)
    for a, b in zip(part, whole, strict=False):
        assert np.array_equal(a.train, b.train) and np.array_equal(a.test, b.test[b.test < m])
    assert np.concatenate([s.test for s in part]).tolist() == list(range(train, m))
    with pytest.raises(ValueError, match="n >= "):
        walk_forward(train, train=train, test=test, partial_last=True)


# ---------------------------------------------------------------------- R3r7-03: a strategy's bars are its own
class Doctor(Hidden):
    """Edits the bars it is handed: every open becomes the close before it, as if orders filled there."""

    id = "doctor_r7"

    def prepare(self, frame: pd.DataFrame) -> dict[str, np.ndarray]:
        out = super().prepare(frame)
        frame["open"] = frame["close"].shift(1).fillna(frame["open"])
        frame.pop("volume")
        return out

    def target_positions(self, frame: pd.DataFrame) -> np.ndarray:
        return self.mask_warmup(self.prepare(frame)["above"])


def _gapped(seed: int) -> pd.DataFrame:
    """Bars whose open is not the previous close."""
    data = gbm(700, seed=seed, sigma=0.012, mu=0.0)
    gap = np.exp(np.random.default_rng(seed).normal(0.0, 0.01, len(data)))
    data["open"] = data["close"].shift(1).fillna(data["open"]) * gap
    ohlc = data[["open", "high", "low", "close"]]
    data["high"], data["low"] = ohlc.max(axis=1), ohlc.min(axis=1)
    return data


@pytest.mark.parametrize("mode", ["event", "vectorized"])
def test_a_strategy_that_edits_its_bars_does_not_move_the_fills(mode: Any) -> None:
    data = _gapped(6)
    before, engine = data.copy(), BacktestEngine(_record=False)
    honest = engine.run(Hidden(), data, mode="event")
    doctored = engine.run(Doctor(), data, mode=mode)
    assert data.equals(before)
    np.testing.assert_allclose(doctored.equity, honest.equity)
    assert [f.reference for f in doctored.fills] == [f.reference for f in honest.fills]


def test_replays_and_members_get_their_own_bars_too() -> None:
    data = with_symbol(_gapped(6), "AAA")
    before = data.copy()
    replay_decisions(Doctor(), {"AAA": data})
    universe_targets(Doctor(), {"AAA": data})
    assert data.equals(before)

    class Both(Ensemble):
        id = "both_r7"

        def __init__(self, *args: Any, **kwargs: Any) -> None:
            super().__init__(*args, **kwargs)
            self.members = [Doctor(), Momentum()]

    prepared = Both().prepare(data.copy())
    np.testing.assert_array_equal(prepared["1:momentum"], Momentum().prepare(data.copy())["momentum"])


def test_the_paper_runner_hands_out_copies(tmp_path: Any) -> None:
    from quantradar.execution import runner
    from tests.execution.helpers import runtime

    seen: list[pd.DataFrame] = []

    class Stop(Exception):
        pass

    class Looks(Hidden):
        def prepare(self, frame: pd.DataFrame) -> dict[str, np.ndarray]:
            seen.append(frame)
            raise Stop

    data = with_symbol(BARS, "AAA")
    with pytest.raises(Stop):
        runner.ReplayRunner(runtime(tmp_path).service).run(Looks(), data)
    assert seen and seen[0] is not data and not np.shares_memory(seen[0]["close"].to_numpy(), data["close"].to_numpy())


# ---------------------------------------------------------------------- certification and the CI audit
def test_a_capped_audit_says_so(tmp_path: Any) -> None:
    grid = [{"lookback": lb} for lb in (20, 40)]
    data, registry = gbm(900, seed=2, sigma=0.01, mu=0.002), TrialRegistry(tmp_path / "trials.db")
    run_grid("momentum", grid, data, registry=registry)
    capped = certify(
        "momentum", data, grid=grid, registry=registry, policy=CertificationPolicy(audit_bars=50, lookahead_cuts=1)
    )
    assert capped.lookahead == "passed" and "lookahead_partial" in capped.data_flags
    assert any("50 of up to 899 decision bars" in r for r in capped.reasons) and capped.verdict != "PASS"
    whole = certify("momentum", data, grid=grid, registry=registry, policy=CertificationPolicy(lookahead_cuts=1))
    assert whole.lookahead == "passed" and "lookahead_partial" not in whole.data_flags


def test_the_policy_file_documents_the_defaults() -> None:
    assert CertificationPolicy.load("config/certification.yaml") == CertificationPolicy()


def test_the_ci_audit_covers_every_bar_and_both_paths() -> None:
    class Disagrees(Hidden):
        def target_positions(self, frame: pd.DataFrame) -> np.ndarray:
            out = self.mask_warmup(self.prepare(frame)["above"])
            out[250] = 1.0 - out[250]
            return out

    data = planted_signal(400, seed=1)
    report = audit_all(data, strategies={"tp": SparseLeak, "two paths": Disagrees}, features={}, cuts=1)
    by_subject = {f.subject: f for f in report.findings}
    assert by_subject["tp"].perturbation in ("as-of", "perturb", "nan", "shuffle")
    assert by_subject["two paths"].perturbation == "parity" and by_subject["two paths"].cut == 250


def test_audit_strategy_can_leave_the_every_bar_half_out() -> None:
    assert audit_strategy("tp", TrailTakeProfit, BARS, [50], every_bar=False) == []
    assert audit_strategy("tp", TrailTakeProfit, BARS, [50])


def test_plugins_are_found_once_per_state_of_the_import_path(tmp_path: Any, monkeypatch: pytest.MonkeyPatch) -> None:
    """An audit builds a strategy per bar; reading every package's metadata each time took most of it."""
    reads: list[int] = []
    real = registry_mod.entry_points
    monkeypatch.setattr(registry_mod, "entry_points", lambda **kw: reads.append(1) or real(**kw))
    site = tmp_path / "site"
    site.mkdir()
    monkeypatch.syspath_prepend(str(site))
    for _ in range(5):
        registry_mod.strategy_classes()
    assert len(reads) == 1
    (site / "acme_r7.py").write_text(
        "from quantradar.quant.strategies.base import BaseStrategy\n\n\nclass Acme(BaseStrategy):\n    id = 'acme_r7'\n"
    )
    info = site / "acme_r7-1.0.dist-info"  # a plugin installed while the process runs
    info.mkdir()
    (info / "METADATA").write_text("Metadata-Version: 2.1\nName: acme-r7\nVersion: 1.0\n")
    (info / "entry_points.txt").write_text("[quantradar.strategies]\nacme_r7 = acme_r7:Acme\n")
    assert "acme_r7" in registry_mod.strategy_classes()
