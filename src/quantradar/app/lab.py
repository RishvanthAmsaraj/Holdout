"""The Lab: backtests for the dashboard, with the end of the data held back.

Whoever picks parameters by looking at results on all of the data has nothing left to judge the pick on. So a run here
covers the bars up to a split, as they were known then, and says nothing of those after it: that they are there, and how
many. Looking behind the split is asked for by itself, and runs over all of them. Every run is a recorded trial like any
other, so a certification counts it (SPEC 4.8). ``seen`` says how many variants, of any strategy, have been run on the
days behind the split already, and a certificate from here says what its variant did on them, and whether anybody had
looked before.

It reads stored daily prices, charges the usual costs, and places no orders.
"""

from __future__ import annotations

import importlib.util
import math
import sys
import threading
from collections.abc import Iterator, Mapping, Sequence
from contextlib import contextmanager
from dataclasses import dataclass, field, replace
from datetime import datetime
from typing import Any

import numpy as np
import pandas as pd
from pydantic import ValidationError

from quantradar.app.jobs import Busy
from quantradar.core.clock import bar_day
from quantradar.core.config import Settings
from quantradar.core.types import AssetClass
from quantradar.data_hub.pit_store import BARS, PITStore
from quantradar.quant.audit.fingerprints import data_fingerprint
from quantradar.quant.backtest.costs import CostModel
from quantradar.quant.frames import NoBars, StoredPrices, daily_frames, price_lake
from quantradar.quant.runner import RunResult, radar_coverage, run_grid
from quantradar.quant.strategies import build_strategy
from quantradar.quant.strategies.base import reads_radar

LEAST_BARS = 60  # on each side of the split: fewer say nothing
CURVE = 160  # points of a line that is one of many
NOT_HERE = frozenset({"feature_sign"})  # it trades a column that stored prices do not have
_ALONE = threading.Lock()


@contextmanager
def _alone() -> Iterator[None]:
    """One run at a time: each takes a whole processor. A second one is refused, not kept waiting: a request that waits
    holds a connection and a thread that a halt would need (R5f-01)."""
    if not _ALONE.acquire(blocking=False):
        raise Busy("another run is not done yet")
    try:
        yield
    finally:
        _ALONE.release()


@dataclass(frozen=True)
class Setup:
    """What is tested, on what."""

    strategy: str
    params: Mapping[str, Any]
    symbols: tuple[str, ...]
    days: int
    held_back: float  # the share of the bars, at the end


# ---------------------------------------------------------------------- what there is to choose from
def catalogue() -> list[dict[str, Any]]:
    """Every strategy that stored prices can test: what it does, and each parameter with a sensible reach."""
    from quantradar.quant.strategies import strategy_classes

    out = []
    for name, cls in strategy_classes().items():
        if name in NOT_HERE:
            continue
        fields = cls.Params.model_json_schema()["properties"]
        knobs = [k for k in (_knob(n, f) for n, f in fields.items()) if k is not None]
        told = (cls.__doc__ if cls.__module__.endswith("baselines") else sys.modules[cls.__module__].__doc__) or ""
        about = " ".join(told.split()).split(". ")[0].rstrip(".") + "."
        out.append({"id": name, "about": about, "radar": reads_radar(build_strategy(name)), "params": knobs})
    return out


def _knob(name: str, spec: Mapping[str, Any]) -> dict[str, Any] | None:
    """A parameter as something to turn, or None for one that takes more than a number or a choice."""
    about, default = spec.get("description", ""), spec.get("default", 0)
    if choices := spec.get("enum"):
        if importlib.util.find_spec("torch") is None:
            choices = [c for c in choices if c != "lstm"]
        return {"name": name, "about": about, "kind": "choice", "default": default, "choices": choices}
    if spec.get("type") not in ("integer", "number"):
        return None
    whole = spec["type"] == "integer"
    low = spec.get("minimum", spec.get("exclusiveMinimum"))
    high = spec.get("maximum", spec.get("exclusiveMaximum"))
    if low is None or high is None or high > 4 * max(default, 1e-9):  # allowed far beyond what makes sense
        low = max(low or 0.0, default / 4)
        high = min(math.inf if high is None else high, default * 5 or 0.05)
        if not whole and default < 1:
            low = 0.0
    step: float = 10.0 ** math.floor(math.log10(max(high - low, 1e-9) / 40))
    if whole:  # a slider of a thousand stops cannot be set by hand: fewer of them, and one is where it begins
        step = max(1, int(high - low) // 240)
        low = default - (default - math.ceil(low)) // step * step
        high = default + (math.floor(high) - default) // step * step
    else:
        low, high = round(low / step) * step, round(high / step) * step
    low += step if low <= spec.get("exclusiveMinimum", -math.inf) else 0  # up to a bound, and not onto it
    high -= step if high >= spec.get("exclusiveMaximum", math.inf) else 0
    digits = max(0, -math.floor(math.log10(step)))
    return {
        "name": name, "about": about, "kind": "whole" if whole else "number", "default": default,
        "low": round(low, digits), "high": round(high, digits), "step": round(step, digits),
    }  # fmt: skip


def _wrong(strategy: str, params: Mapping[str, Any]) -> str | None:
    """What does not fit in the parameters, in words."""
    try:
        build_strategy(strategy, **params)
    except ValidationError as exc:
        told = (("".join(f"{at}: " for at in e["loc"]), e["msg"].removeprefix("Value error, ")) for e in exc.errors())
        return "; ".join(where + what for where, what in told)
    except (TypeError, ValueError) as exc:
        return str(exc)
    return None


def stored_prices(
    settings: Settings, symbols: Sequence[str], days: int, now: datetime, *, coins: bool | None = None
) -> StoredPrices:
    """The stored daily bars of ``symbols``. In the lake a coin goes by its exchange and pair. ``coins`` says what they
    are, which whoever trades on the prices has to know; None: whichever is stored. ``NoBars`` when some are missing."""
    ex, store = settings.execution, price_lake(settings.data_dir)
    here = _names(store)
    pair = {s: f"{ex.ccxt_exchange}:{s}/{ex.ccxt_quote}" for s in symbols}
    names = {s: pair[s] if (s not in here if coins is None else coins) else s for s in symbols}
    if coins is None and (missing := [s for s, name in names.items() if name not in here]):
        raise NoBars(f"no daily prices of {', '.join(missing)} are stored: quantradar data fetch {' '.join(missing)}")
    return daily_frames(store, names, now, days=days, source=settings.data.price_source)


def _names(store: PITStore) -> set[str]:
    return set(store.lake.values(BARS)) if store.lake.exists(BARS) else set()


def _radar(settings: Settings, symbols: Sequence[str]) -> list[Any]:
    """What the radar had said of them, for a strategy that reads it."""
    from quantradar.radar.store import RadarStore

    path = settings.data_dir / "radar.db"
    return RadarStore(path).query_signals(symbols=list(symbols), limit=100_000) if path.is_file() else []


def _registry(settings: Settings) -> Any:
    from quantradar.quant.audit.trials import DEFAULT_FILE, TrialRegistry

    return TrialRegistry(settings.data_dir / DEFAULT_FILE)


# ---------------------------------------------------------------------- running
@dataclass(frozen=True)
class _Bench:
    prices: StoredPrices
    visible: dict[str, pd.DataFrame]  # the bars before the split
    index: pd.DatetimeIndex
    split: int  # the first bar that is held back; the number of bars when none is
    kind: AssetClass
    registry: Any
    common: dict[str, Any] = field(default_factory=dict)  # what every run on them is given

    def part(self, whole: bool) -> dict[str, pd.DataFrame]:
        return self.prices.frames if whole else self.visible


def _cut(settings: Settings, asked: Setup, now: datetime) -> _Bench:
    """The prices that are asked for, and where they are cut."""
    prices = stored_prices(settings, asked.symbols, asked.days, now)
    index = pd.DatetimeIndex(next(iter(prices.frames.values())).index)
    split = len(index) - round(len(index) * asked.held_back)
    held = len(index) - split
    if split < LEAST_BARS or 0 < held < LEAST_BARS:
        raise NoBars(f"{len(index)} days of prices are too few to hold {asked.held_back:.0%} of them back")
    visible = _as_then(settings, asked, prices.frames, index[:split]) if held else prices.frames
    coins = not set(asked.symbols) <= _names(price_lake(settings.data_dir))
    kind = AssetClass.CRYPTO if coins else AssetClass.EQUITY
    return _Bench(prices, visible, index, split, kind, _registry(settings))


def _bench(settings: Settings, asked: Setup, now: datetime) -> _Bench:
    if wrong := _wrong(asked.strategy, asked.params):
        raise ValueError(wrong)
    cut, radar = _cut(settings, asked, now), _radar(settings, asked.symbols)
    silent = [s for s, n in radar_coverage(cut.visible, radar).items() if n == 0]
    if silent and reads_radar(build_strategy(asked.strategy)):
        raise ValueError(f"the radar had said nothing of {', '.join(silent)} by then, and this strategy reads it")
    costs = CostModel.for_asset_class(cut.kind)  # what a certification charges (R5f-05)
    common = {"registry": cut.registry, "dataset": cut.prices.dataset, "radar": radar, "costs": costs}
    return replace(cut, common=common)


def _as_then(
    settings: Settings, asked: Setup, frames: Mapping[str, pd.DataFrame], index: pd.DatetimeIndex
) -> dict[str, pd.DataFrame]:
    """The bars of ``index`` as they were known when the last of them ended. A dividend paid later is in the prices that
    are known now, and through them it would show in what the run before the split cost."""
    end, days = index[-1].to_pydatetime(), (index[-1] - index[0]).days
    then = stored_prices(settings, asked.symbols, days + 7, end).frames
    out = {}
    for symbol, frame in frames.items():
        known = then[symbol].loc[index[0] :]
        out[symbol] = known if known.index.equals(index) else frame.iloc[: len(index)]  # it was stored only later
        out[symbol].attrs = dict(frame.attrs)
    return out


def prices(settings: Settings, asked: Setup, now: datetime) -> dict[str, Any]:
    """What a run would be on: its days, what holding the symbols brought up to the split, and how many have seen the
    rest. No strategy is run, so opening a page and choosing symbols tries nothing (R5g-02)."""
    cut = _cut(settings, asked, now)
    return {
        "symbols": list(asked.symbols),
        "data": cut.prices.dataset,
        "days": [bar_day(d).isoformat() for d in cut.index[: cut.split]],
        "held_all": _holding(cut.visible),
        "held_back": _held(cut),
        "count": {"seen": _seen(cut, asked)},
    }


def run(settings: Settings, asked: Setup, now: datetime, *, look: bool = False) -> dict[str, Any]:
    """One backtest. Without ``look``, of the bars before the split alone."""
    with _alone():
        bench = _bench(settings, asked, now)
        [result] = run_grid(asked.strategy, [asked.params], bench.part(look), **bench.common)
    _refuse_errors([result])
    n, split = len(result.returns), bench.split
    return {
        "strategy": asked.strategy,
        "params": result.params,
        "symbols": list(asked.symbols),
        "data": bench.prices.dataset,
        "days": [bar_day(d).isoformat() for d in bench.index[:n]],
        "equity": _curve(result.returns),
        "held_all": _holding(bench.part(look)),
        "shown": _figures(result.returns[:split], bench.index[:split]),
        "behind": _figures(result.returns[split:], bench.index[split:n]) if look and split < n else None,
        "held_back": _held(bench),
        "trading": {k: result.metrics.get(k) for k in ("n_trades", "win_rate", "profit_factor", "exposure", "turnover")}
        | {"costs": result.metrics.get("costs_total")},
        "count": _count(bench, asked),
    }


def sweep(settings: Settings, asked: Setup, vary: str, values: Sequence[Any], now: datetime) -> dict[str, Any]:
    """One backtest for each of ``values`` of the parameter ``vary``, all of the bars before the split alone, and the
    Sharpe ratio that the best of as many worthless variants would show by luck."""
    from quantradar.quant.audit.stats import expected_max_sharpe

    with _alone():
        bench = _bench(settings, asked, now)
        grid = [{**asked.params, vary: v} for v in values]
        results = run_grid(asked.strategy, grid, bench.part(False), **bench.common)
    _refuse_errors(results, all_of_them=True)
    ran = [r for r in results if r.error is None]
    year, count = float(ran[0].metrics["periods_per_year"]), _count(bench, asked)
    return {
        "strategy": asked.strategy,
        "vary": vary,
        "from": _day(bench.index, 0),
        "to": _day(bench.index, bench.split - 1),
        "held_back": _held(bench),
        "tried": [
            {"value": v, "curve": _thin(_curve(r.returns)), "params": r.params,
             "error": r.error and (_wrong(asked.strategy, p) or r.error),
             **({} if r.error else _figures(r.returns, bench.index[: bench.split]) | {"n_trades": r.n_trades})}
            for v, p, r in zip(values, grid, results, strict=True)
        ],
        "luck": expected_max_sharpe(max(count["tried"], len(ran)), 1.0 / max(bench.split - 1, 1)) * math.sqrt(year),
        "count": count,
    }  # fmt: skip


def judge(settings: Settings, asked: Setup, grid: Sequence[Mapping[str, Any]], now: datetime) -> dict[str, Any]:
    """Certify the strategy on all of the bars, choosing among ``grid``, and keep the certificate. Everything that was
    tried on a beginning of them, of the strategy and of what it is made of, is run on all of them first: that is the
    search behind the choice, and the certificate compares and counts it all (R5f-03). So it comes out alike whether
    anybody looked behind the split before or not (R5g-01). It also says what the chosen one did there."""
    from quantradar.quant.audit.certify import CertificationStore, certify
    from quantradar.quant.audit.trials import members_of

    bench = _bench(settings, asked, now)
    looks, whole = _seen(bench, asked), data_fingerprint(bench.part(True))
    ran = run_grid(asked.strategy, grid, bench.part(True), **bench.common)
    families = list(dict.fromkeys([asked.strategy, *(m.family for p in grid for m in members_of(asked.strategy, p))]))
    for family in [*families, *bench.registry.composites_of(families)]:  # what each was tried in, too (R5h-01)
        inside = families if family in families else ()
        if before := bench.registry.tried_before(family, whole, not_member_of=inside):
            run_grid(family, before, bench.part(True), **bench.common)
    report = certify(
        asked.strategy,
        bench.part(True),
        grid=grid,
        asset_class=bench.kind,
        missing=bench.prices.missing,
        adjusted=bench.prices.adjusted,
        data_flags=bench.prices.flags(now),
        **bench.common,
    )
    if held := _held(bench):
        returns = next(r.returns for r in ran if r.params == report.params and r.error is None)
        behind = _figures(returns[bench.split :], bench.index[bench.split :])
        report = replace(report, held_back={**held, "looks": looks, **behind})
    CertificationStore(settings.data_dir / "research" / "certifications.db").save(report)
    return {"verdict": report.verdict, "strategy": report.strategy_id, "reasons": report.reasons[:3]}


# ---------------------------------------------------------------------- figures
def _refuse_errors(results: Sequence[RunResult], *, all_of_them: bool = False) -> None:
    errors = [r.error for r in results if r.error is not None]
    if errors and (len(errors) == len(results) or not all_of_them):
        raise ValueError(errors[0])


def _held(bench: _Bench) -> dict[str, Any] | None:
    """The bars that are held back: how many, from when to when. None when none are."""
    split = bench.split
    if split == len(bench.index):
        return None
    return {"bars": len(bench.index) - split, "from": _day(bench.index, split), "to": _day(bench.index, -1)}


def _figures(returns: np.ndarray, index: pd.DatetimeIndex) -> dict[str, float | None]:
    from quantradar.quant.backtest.metrics import max_drawdown, periods_per_year, sharpe, sortino

    worth = np.concatenate([[1.0], np.cumprod(1.0 + np.nan_to_num(returns))])
    year = periods_per_year(index)
    growth = float(worth[-1] ** (year / len(returns)) - 1.0) if worth[-1] > 0 else -1.0  # each bar's return is in it
    swings = float(np.std(returns, ddof=1) * math.sqrt(year)) if len(returns) > 1 else None
    return {
        "total_return": float(worth[-1] - 1.0), "cagr": growth, "ann_vol": swings,
        "sharpe": sharpe(returns, year), "sortino": sortino(returns, year), "max_drawdown": max_drawdown(worth),
    }  # fmt: skip


def _count(bench: _Bench, asked: Setup) -> dict[str, int]:
    """How many variants of the strategy were tried on the visible bars, and how many have seen the rest."""
    tried = bench.registry.trials_on(asked.strategy, bars_hash=data_fingerprint(bench.part(False)))
    return {"tried": len(tried), "seen": _seen(bench, asked)}


def _seen(bench: _Bench, asked: Setup) -> int:
    """How many variants, of any strategy, have been run on the days that are held back, by whichever way of asking
    (R5f-04)."""
    split = bench.split
    seen = bench.registry.saw(asked.symbols, bench.index[split].to_pydatetime()) if split < len(bench.index) else 0
    return int(seen)


def _holding(frames: Mapping[str, pd.DataFrame]) -> list[float]:
    """What a dollar in each of them came to, together."""
    closes = np.column_stack([f["close"].to_numpy(dtype=float) for f in frames.values()])
    held: list[float] = np.round(np.nanmean(closes / closes[0], axis=1), 6).tolist()
    return held


def _curve(returns: np.ndarray) -> list[float]:
    return [round(float(x), 6) for x in np.cumprod(1.0 + np.nan_to_num(returns))]


def _thin(curve: list[float]) -> list[float]:
    if len(curve) <= CURVE:
        return curve
    return [curve[round(i * (len(curve) - 1) / (CURVE - 1))] for i in range(CURVE)]


def _day(index: pd.DatetimeIndex, at: int) -> str | None:
    return None if at >= len(index) else bar_day(index[at]).isoformat()
