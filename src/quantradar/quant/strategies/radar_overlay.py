"""Overlay radar signals on a base strategy, using a signal only once it is known: its ``known_at`` (the
later of ``as_of`` and ``ts_event``, when the signal was produced) is at or before the bar.

- ``gate``: the base target stands unless a fresh radar signal with enough conviction points the other way
  (then flat).
- ``tilt``: as ``gate``, and the target is scaled by conviction: ``0.5 + 0.5 * conviction`` when the radar
  agrees, ``0.5`` when there is no fresh signal or it is neutral.

At each bar the overlay judges the latest signal known for the symbol: it counts if its information is
fresh (``as_of`` within ``max_age_hours`` of the bar; a signal processed late is as old as its inputs) and
its conviction reaches ``min_conviction``. A newer signal supersedes an older one even when it does not
count itself.

Signals come in two ways, with the same timing:

- a **history**, given at construction or through ``with_radar`` (research; aligned to the bars in
  ``prepare``, so the event and the vectorised paths see exactly the same, causal, information);
- **live delivery** through ``on_radar`` (the engine's ``radar=`` and production). Delivered signals are
  per run: ``prepare`` forgets them, so the same instance gives the same result every run.

Frames must carry ``attrs["symbol"]`` whenever there is a history, so a signal is only ever matched to its
own symbol's bars (the engine labels the frames it is given).
"""

from __future__ import annotations

from collections.abc import Sequence
from typing import Any, Literal, cast

import numpy as np
import pandas as pd
from pydantic import Field

from quantradar.core.events import RadarSignalEvent
from quantradar.core.types import Direction
from quantradar.quant.explain import hypothesis
from quantradar.quant.strategies.base import (
    BarContext,
    BaseStrategy,
    RadarHistory,
    Strategy,
    StrategyIntent,
    StrategyParams,
    held_radar_of,
    known_at,
    micros,
    own_copy,
    params_of,
    reads_radar,
    utc_micros,
    variant,
)

__all__ = ["RadarOverlay", "RadarOverlayParams", "known_at"]

_SIGN = {Direction.LONG: 1.0, Direction.SHORT: -1.0}


class RadarOverlayParams(StrategyParams):
    base: str = "momentum"
    # the base strategy's parameters; completed with its defaults, so the overlay's parameters identify the
    # base too (a certification of the default overlay never covers one over a re-parameterised base)
    base_params: dict[str, Any] = Field(default_factory=dict)
    mode: Literal["gate", "tilt"] = "gate"
    min_conviction: float = Field(0.5, ge=0.0, le=1.0)
    max_age_hours: float = Field(72.0, gt=0.0, le=24.0 * 365)


class RadarOverlay(BaseStrategy):
    id = "radar_overlay"
    Params = RadarOverlayParams
    params: RadarOverlayParams
    param_variant = variant(
        base="trend_following", base_params={"fast": 10}, mode="tilt", min_conviction=0.9, max_age_hours=24.0
    )
    param_changes = variant(base_params={"lookback": 35})  # alone: the default base is momentum

    def __init__(
        self,
        params: RadarOverlayParams | None = None,
        *,
        signals: Sequence[RadarSignalEvent] = (),
        base_strategy: BaseStrategy | None = None,
        **overrides: object,
    ) -> None:
        """``base`` and ``base_params`` (parameters) name a registered strategy and its parameters;
        ``base_strategy`` passes an instance instead (its id and parameters then replace them, so the overlay's
        parameters still describe all of it). ``signals`` is the radar history."""
        if base_strategy is not None and params is None:
            overrides.setdefault("base", base_strategy.id)
            overrides.setdefault("base_params", params_of(base_strategy))
        super().__init__(params, **overrides)
        if base_strategy is None:
            from quantradar.quant.strategies import build_strategy

            base_strategy = build_strategy(self.params.base, **self.params.base_params)
        elif base_strategy.id != self.params.base:
            raise ValueError(f"base_strategy is {base_strategy.id!r} but the parameters say {self.params.base!r}")
        self.base = base_strategy
        full = params_of(base_strategy)
        if full != self.params.base_params:  # canonical: the base's validated parameters, defaults included
            self.params = self.Params(**{**self.params.model_dump(), "base_params": full})
        self.signals: tuple[RadarSignalEvent, ...] = tuple(sorted(signals, key=known_at))
        self._history: dict[str, list[RadarSignalEvent]] = {}
        for s in self.signals:
            self._history.setdefault(s.symbol, []).append(s)
        self._live: dict[str, list[RadarSignalEvent]] = {}  # delivered through on_radar in this run
        self._max_age_us = round(self.params.max_age_hours * 3_600_000_000)

    # ------------------------------------------------------------------ identity and radar plumbing
    @property
    def warmup_bars(self) -> int:
        return self.base.warmup_bars

    def held_radar(self) -> tuple[RadarSignalEvent, ...]:
        """Everything in the history this instance holds, however it got there (N-a), plus its base's."""
        own = tuple(s for signals in self._history.values() for s in signals)
        return own + tuple(held_radar_of(self.base))

    def components(self) -> Sequence[Strategy]:
        return (self.base,)

    @property
    def reads_radar(self) -> bool:
        return True

    def with_radar(self, signals: Sequence[RadarSignalEvent]) -> RadarOverlay:
        """A copy whose history also holds ``signals`` (what delivering them through ``on_radar`` does, for
        the vectorised path)."""
        base = self.base
        if reads_radar(base):
            if not isinstance(base, RadarHistory):
                raise TypeError(f"base {base.id} reads radar but cannot take a radar history")
            base = cast("BaseStrategy", base.with_radar(signals))
        return type(self)(self.params, signals=[*self.signals, *signals], base_strategy=base)

    def on_radar(self, signal: RadarSignalEvent, ctx: BarContext) -> Sequence[StrategyIntent]:
        """Live delivery: the signal counts from the bar it is delivered at (it is judged at each decision)."""
        self._live.setdefault(signal.symbol, []).append(signal)
        forward = getattr(self.base, "on_radar", None)
        if forward is not None:
            forward(signal, self._base_ctx(ctx))
        return []

    # ------------------------------------------------------------------ judging signals (one code path)
    def _judge(self, signal: RadarSignalEvent | None, bar_us: int) -> tuple[float, float]:
        """(direction, conviction) of the signal at a bar; direction NaN when it does not count."""
        if signal is None or bar_us - micros(signal.as_of) > self._max_age_us:
            return np.nan, 0.0
        if signal.conviction < self.params.min_conviction:
            return np.nan, 0.0
        return _SIGN.get(signal.direction, 0.0), float(signal.conviction)

    def _symbol(self, frame: pd.DataFrame) -> str | None:
        label = frame.attrs.get("symbol")
        if not label and self.signals:
            raise ValueError(
                "RadarOverlay has a radar history but the frame has no attrs['symbol']: label it (with_symbol) so "
                "signals are matched to their own symbol's bars"
            )
        return str(label) if label else None

    def _latest(self, symbol: str | None, index: pd.DatetimeIndex) -> np.ndarray:
        """Per bar, the position in the symbol's history of the latest signal known at it (-1: none)."""
        hist = self._history.get(symbol, []) if symbol is not None else []
        if not hist or len(index) == 0:
            return np.full(len(index), -1, dtype=np.int64)
        known = np.array([micros(known_at(s)) for s in hist], dtype=np.int64)
        return np.searchsorted(known, utc_micros(index), side="right") - 1  # latest known_at <= bar time

    def _aligned(self, index: pd.DatetimeIndex, symbol: str | None) -> tuple[np.ndarray, np.ndarray]:
        """Direction (+1/-1/0, NaN if none counts) and conviction from the history at each bar."""
        pos = self._latest(symbol, index)
        direction, conviction = np.full(len(index), np.nan), np.zeros(len(index))
        hist = self._history.get(symbol, []) if symbol is not None else []
        bars_us = utc_micros(index).tolist()
        for t, j in enumerate(pos.tolist()):
            if j >= 0:
                direction[t], conviction[t] = self._judge(hist[j], bars_us[t])
        return direction, conviction

    # ------------------------------------------------------------------ the strategy
    def prepare(self, frame: pd.DataFrame) -> dict[str, np.ndarray]:
        self._live = {}  # a new run
        base = {f"base:{k}": v for k, v in self.base.prepare(own_copy(frame)).items()}
        symbol = self._symbol(frame)
        return {**base, "radar_idx": self._latest(symbol, pd.DatetimeIndex(frame.index)).astype(float)}

    def _combine(self, base: np.ndarray, d: np.ndarray, c: np.ndarray) -> np.ndarray:
        fresh = ~np.isnan(d)
        opposed = fresh & (np.sign(base) * np.nan_to_num(d) < 0)
        out = np.where(opposed, 0.0, base)
        if self.params.mode == "tilt":
            agrees = fresh & (np.sign(base) * np.nan_to_num(d) > 0)
            out = np.where(agrees, out * (0.5 + 0.5 * c), out * 0.5)
        return out

    def _base_ctx(self, ctx: BarContext) -> BarContext:
        feats = {k[5:]: v for k, v in ctx._features.items() if k.startswith("base:")}
        return BarContext(
            ctx.symbol,
            ctx.t,
            ctx.ts,
            ctx._cols,
            feats,
            position=ctx.position,
            target=ctx.target,
            regime=ctx.regime,
        )

    def _signal_at(self, ctx: BarContext, bar_us: int) -> RadarSignalEvent | None:
        """The latest signal known at this bar, from the history or delivered in this run."""
        j, own = int(ctx.feature("radar_idx")), self._history.get(ctx.symbol, [])
        hist = own[j] if 0 <= j < len(own) else None
        live = next((s for s in reversed(self._live.get(ctx.symbol, [])) if micros(known_at(s)) <= bar_us), None)
        if live is not None and (hist is None or known_at(live) >= known_at(hist)):
            return live
        return hist

    def rule(self, ctx: BarContext) -> tuple[float, str, dict[str, float]]:
        sub = self._base_ctx(ctx)
        base_target, _, base_attr = self.base.rule(sub) if sub.t + 1 >= self.base.warmup_bars else (0.0, "", {})
        bar_us = int(utc_micros([ctx.ts])[0])
        d, c = self._judge(self._signal_at(ctx, bar_us), bar_us)
        target = float(self._combine(np.array([base_target]), np.array([d]), np.array([c]))[0])
        radar = "no fresh radar signal" if np.isnan(d) else f"radar {d:+.0f} at conviction {c:.2f}"
        text = f"{hypothesis(target, ctx.symbol, [], ctx.regime)} ({self.base.id}: {base_target:+.0f}; {radar})"
        return target, text, {**base_attr, "radar_direction": 0.0 if np.isnan(d) else d, "radar_conviction": c}

    def target_positions(self, frame: pd.DataFrame) -> np.ndarray:
        base = self.base.mask_warmup(self.base.target_positions(own_copy(frame)))  # type: ignore[attr-defined]
        d, c = self._aligned(pd.DatetimeIndex(frame.index), self._symbol(frame))
        return self.mask_warmup(self._combine(base, d, c))
