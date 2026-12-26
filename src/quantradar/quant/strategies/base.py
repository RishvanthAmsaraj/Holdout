"""The strategy contract: event-driven ``on_bar`` over a point-in-time ``BarContext`` (P3-01).

A strategy is a small typed object:

- ``id``, ``version`` and ``params`` (a Pydantic model; every parameter must change the output). ``version``
  is ``revision`` plus a hash of the strategy's code, so a code change is a new version (and voids its
  certifications) without anyone having to remember a bump.
- ``warmup_bars``: bars needed before its first decision.
- ``prepare(frame)``: causal feature arrays computed once per symbol (the look-ahead audit verifies they
  are causal). ``prepare`` starts a run: a strategy keeps no state from an earlier run.
- ``on_bar(ctx)``: called once per bar with a ``BarContext`` that exposes data up to and including that bar
  only. Reading beyond it through the context raises ``LookAheadError``. It returns ``StrategyIntent``
  objects (a target weight per symbol plus optional entry/exit prices, a one-line hypothesis and feature
  attribution), usually only when its target changes.
- ``on_radar(signal, ctx)`` (optional): receives a radar signal at the first bar whose timestamp is at or
  after the signal's ``known_at`` (the later of ``as_of`` and ``ts_event``), before that bar's ``on_bar``.
  ``with_radar(signals)`` (optional) returns a copy that holds them as history, the vectorised twin.
- ``target_positions(frame)`` (optional): the same rule vectorised for fast research. ``check_parity``
  proves the two paths agree.

Intents are research objects in floats. ``StrategyIntent.to_event`` turns one into the ``Decimal``
``StrategyIntentEvent`` that the execution plane's risk gate consumes; nothing here can place an order.
"""

from __future__ import annotations

import collections
import hashlib
import math
import sys
from collections.abc import Callable, Iterable, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from pathlib import Path
from types import MappingProxyType
from typing import Any, ClassVar, Protocol, runtime_checkable

import numpy as np
import pandas as pd
from pydantic import BaseModel, ConfigDict

from quantradar.core.events import RadarSignalEvent, StrategyIntentEvent
from quantradar.core.types import AssetClass, ExecutionMode, OrderType, Side
from quantradar.quant.strategies.identity import (
    code_fingerprint,
    file_digest,
    observe_loaded,
    refusal,
    unverifiable,
)

BAR_FIELDS = ("open", "high", "low", "close", "volume")
ORDER_TYPES = ("market", "limit", "stop")


class LookAheadError(IndexError):
    """A strategy asked for data stamped after the bar it is deciding on."""


# ---------------------------------------------------------------------- time, in one unit for every path
_EPOCH = datetime(1970, 1, 1, tzinfo=UTC)
_MICRO = timedelta(microseconds=1)


def known_at(signal: RadarSignalEvent) -> datetime:
    """When a radar signal could first be acted on: it is produced at ``ts_event`` from inputs known by
    ``as_of``; whichever is later."""
    return max(signal.as_of, signal.ts_event)


def micros(when: datetime) -> int:
    """Microseconds since the epoch (exact integer arithmetic; a naive time is taken as UTC)."""
    aware = when if when.tzinfo is not None else when.replace(tzinfo=UTC)
    return (aware - _EPOCH) // _MICRO


def utc_micros(index: Iterable[Any]) -> np.ndarray:
    """Bar timestamps as int64 microseconds since the epoch, floored, in UTC (naive means UTC).

    Every comparison between bars and radar times goes through this, whatever the index's unit: a
    nanosecond bar is floored so a signal is never treated as known before it is, and dates past 2262 (out of
    range for nanoseconds) work."""
    idx = pd.DatetimeIndex(index)
    idx = idx.tz_localize("UTC") if idx.tz is None else idx.tz_convert("UTC")
    if idx.unit == "ns":
        idx = idx.floor("us")
    return np.asarray(idx.as_unit("us").asi8, dtype=np.int64)


def radar_due(signals: Sequence[RadarSignalEvent], index: Iterable[Any]) -> np.ndarray:
    """For each signal (sorted by ``known_at``), the first bar position whose time is at or after its
    ``known_at``: the bar at which it is delivered. ``len(index)`` means never."""
    known = np.array([micros(known_at(s)) for s in signals], dtype=np.int64)
    return np.searchsorted(utc_micros(index), known, side="left")


def with_symbol(frame: pd.DataFrame, symbol: str | None = None) -> pd.DataFrame:
    """``frame`` labelled with ``attrs["symbol"]`` (``symbol``, else its own label, else ``"ASSET"``). The
    caller's frame is never modified: a relabel is a shallow copy."""
    current = frame.attrs.get("symbol")
    label = symbol or (str(current) if current else "ASSET")
    if current == label:
        return frame
    out = frame.copy(deep=False)
    out.attrs = {**frame.attrs, "symbol": label}
    return out


def own_copy(frame: pd.DataFrame) -> pd.DataFrame:
    """The bars a strategy is handed: a copy of its own (R3r7-03). A strategy may edit the frame it is given (put a
    smoothed ``close`` back in its place, drop rows); on a shared frame that moved the prices the engine filled at. Of
    the frame's ``attrs`` it gets what they are called: numbers kept there would be columns that nobody checks."""
    out = frame.copy()
    out.attrs = {k: v for k, v in frame.attrs.items() if k in ("symbol", "dataset")}
    return out


def params_of(strategy: object) -> dict[str, Any]:
    """A strategy's validated parameters as JSON values (what identifies it in trials and certifications)."""
    dump = getattr(getattr(strategy, "params", None), "model_dump", None)
    return dict(dump(mode="json")) if callable(dump) else {}


def variant(**params: Any) -> Mapping[str, Any]:
    """A read-only parameter set, for ``param_variant``."""
    return MappingProxyType(dict(params))


def held_radar_of(strategy: object) -> tuple[RadarSignalEvent, ...]:
    """The radar history a strategy (or a member at any depth) holds: its ``held_radar()``, or for a plugin
    without one, its ``signals`` attribute."""
    method = getattr(strategy, "held_radar", None)
    if callable(method):
        return tuple(method())
    return tuple(getattr(strategy, "signals", ()) or ())


def reads_radar(strategy: object) -> bool:
    """Does the strategy's output depend on radar signals? (``reads_radar`` if it says, else: does it take
    them through ``on_radar``.)"""
    flag = getattr(strategy, "reads_radar", None)
    return bool(flag) if flag is not None else callable(getattr(strategy, "on_radar", None))


class StrategyParams(BaseModel):
    """Base for strategy parameters: immutable and strict."""

    model_config = ConfigDict(frozen=True, extra="forbid")


@dataclass(frozen=True, slots=True)
class StrategyIntent:
    """A desired target weight for one symbol, decided at a bar's close.

    ``target_weight`` is the strategy's own exposure in [-1, 1] (the engine scales it by the symbol's
    allocation). ``order_type`` says how to enter: ``market`` fills at the next open; ``limit`` and ``stop``
    rest for the next bar only. ``stop_loss`` and ``take_profit`` protect the resulting position.
    """

    symbol: str
    target_weight: float
    order_type: str = "market"
    limit_price: float | None = None
    stop_price: float | None = None
    stop_loss: float | None = None
    take_profit: float | None = None
    hypothesis: str = ""
    attribution: Mapping[str, float] = field(default_factory=dict)

    def __post_init__(self) -> None:
        if not math.isfinite(self.target_weight) or abs(self.target_weight) > 10.0:
            raise ValueError(f"target_weight must be finite and within [-10, 10], not {self.target_weight}")
        if self.order_type not in ORDER_TYPES:
            raise ValueError(f"order_type must be one of {ORDER_TYPES}")
        if self.order_type == "limit" and self.limit_price is None:
            raise ValueError("a limit intent needs limit_price")
        if self.order_type == "stop" and self.stop_price is None:
            raise ValueError("a stop intent needs stop_price")
        for name in ("limit_price", "stop_price", "stop_loss", "take_profit"):
            price = getattr(self, name)
            if price is not None and not (math.isfinite(price) and price > 0):
                raise ValueError(f"{name} must be a positive finite price")
        object.__setattr__(
            self, "attribution", MappingProxyType({str(k): float(v) for k, v in self.attribution.items()})
        )

    def to_event(
        self,
        *,
        strategy_id: str,
        strategy_version: str,
        strategy_params_hash: str = "",
        ts: datetime,
        current_weight: float,
        asset_class: AssetClass = AssetClass.EQUITY,
        mode: ExecutionMode = ExecutionMode.SHADOW,
        source: str = "quant",
    ) -> StrategyIntentEvent:
        """The execution-plane event for this intent. The side is the direction of the weight change."""
        side = Side.BUY if self.target_weight > current_weight else Side.SELL
        kind = {"market": OrderType.MARKET, "limit": OrderType.LIMIT, "stop": OrderType.STOP}[self.order_type]
        return StrategyIntentEvent(
            ts_event=ts,
            source=source,
            strategy_id=strategy_id,
            strategy_version=strategy_version,
            strategy_params_hash=strategy_params_hash,
            symbol=self.symbol,
            asset_class=asset_class,
            side=side,
            target_weight=Decimal(repr(self.target_weight)),
            order_type=kind,
            limit_price=Decimal(repr(self.limit_price)) if self.limit_price is not None else None,
            stop_price=Decimal(repr(self.stop_price)) if self.stop_price is not None else None,
            hypothesis=self.hypothesis,
            attribution=dict(self.attribution),
            mode=mode,
        )


class BarContext:
    """Everything a strategy may know at bar ``t`` of one symbol: bars and features up to and including t.

    Read through ``value``/``feature`` (with a non-negative ``lag``), ``history``/``feature_history`` (the
    last n values, read-only) or ``at``. A negative lag or an index after t raises ``LookAheadError``.

    The guard is advisory: the full arrays sit behind private attributes (``_cols``, ``_features``) that
    composite strategies use to build their members' contexts, and Python cannot hide them. The look-ahead
    audit, which perturbs the future and compares outputs, is what actually proves a strategy causal.
    """

    __slots__ = ("_cols", "_features", "position", "regime", "symbol", "t", "target", "ts")

    def __init__(
        self,
        symbol: str,
        t: int,
        ts: pd.Timestamp,
        cols: Mapping[str, np.ndarray],
        features: Mapping[str, np.ndarray],
        *,
        position: float = 0.0,
        target: float = 0.0,
        regime: str | None = None,
    ) -> None:
        """Radar signals are not on the context: a strategy receives them through ``on_radar`` (both paths
        deliver them at the same bar), which also makes ``reads_radar`` true, so runs without them are refused
        (review R3r2-08)."""
        self.symbol, self.t, self.ts = symbol, t, ts
        self._cols, self._features = cols, features
        self.position = position  # actual weight held (after fills and protective exits)
        self.target = target  # the last target weight this strategy set for the symbol
        self.regime = regime

    def _index(self, lag: int) -> int:
        if lag < 0:
            raise LookAheadError(f"{self.symbol}: lag {lag} reads after bar {self.t}")
        i = self.t - lag
        if i < 0:
            raise IndexError(f"{self.symbol}: lag {lag} reads before the first bar")
        return i

    def value(self, field_name: str, lag: int = 0) -> float:
        return float(self._cols[field_name][self._index(lag)])

    def feature(self, name: str, lag: int = 0) -> float:
        return float(self._features[name][self._index(lag)])

    def at(self, index: int, field_name: str = "close") -> float:
        if index > self.t:
            raise LookAheadError(f"{self.symbol}: index {index} is after bar {self.t}")
        if index < 0:
            raise IndexError("negative bar index")
        return float(self._cols[field_name][index])

    @staticmethod
    def _tail(arr: np.ndarray, t: int, n: int) -> np.ndarray:
        if n <= 0:
            raise ValueError("n must be positive")
        view = arr[max(0, t - n + 1) : t + 1].view()
        view.flags.writeable = False
        return view

    def history(self, n: int, field_name: str = "close") -> np.ndarray:
        return self._tail(self._cols[field_name], self.t, n)

    def feature_history(self, name: str, n: int) -> np.ndarray:
        return self._tail(self._features[name], self.t, n)

    @property
    def open(self) -> float:
        return self.value("open")

    @property
    def high(self) -> float:
        return self.value("high")

    @property
    def low(self) -> float:
        return self.value("low")

    @property
    def close(self) -> float:
        return self.value("close")

    @property
    def volume(self) -> float:
        return self.value("volume")


@runtime_checkable
class Strategy(Protocol):
    """What the engine and the runner need. ``id``/``version`` may be class attributes and ``params`` any
    pydantic model, so they are read-only members here."""

    @property
    def id(self) -> str: ...

    @property
    def version(self) -> str: ...

    @property
    def params(self) -> BaseModel: ...

    @property
    def warmup_bars(self) -> int: ...

    def prepare(self, frame: pd.DataFrame) -> dict[str, np.ndarray]:
        """Start a run on one symbol's bars: return every array ``on_bar`` may use, one value per bar, each computed
        from the bars up to its own. The frame reaches into the future of the bars that are decided on, so keep
        nothing of it anywhere else (an attribute, a global): ``on_bar`` may use what is returned here and its
        context, and the look-ahead audit fails a strategy that decides from more (R3r7-01). ``prepare`` may
        clear state that ``on_bar`` keeps from bar to bar."""
        ...

    def on_bar(self, ctx: BarContext) -> Sequence[StrategyIntent]: ...


@runtime_checkable
class VectorizedStrategy(Protocol):
    def target_positions(self, frame: pd.DataFrame) -> np.ndarray: ...


@runtime_checkable
class RadarAware(Protocol):
    def on_radar(self, signal: RadarSignalEvent, ctx: BarContext) -> Sequence[StrategyIntent]: ...


@runtime_checkable
class RadarHistory(Protocol):
    """A radar-reading strategy that can take a radar history up front (the vectorised path)."""

    def with_radar(self, signals: Sequence[RadarSignalEvent]) -> Strategy: ...


class BaseStrategy:
    """Convenience base: params handling, a target-change helper and the event path driven by ``rule``.

    A subclass sets ``id``, ``Params`` and ``warmup_bars``, implements ``prepare`` and ``rule`` (the target
    at one bar from features at that bar, plus the conditions behind it) and, optionally, a vectorised
    ``target_positions``.
    """

    id: ClassVar[str] = "base"
    revision: ClassVar[str] = "1"  # bump by hand for a change the code hash cannot see
    Params: ClassVar[type[StrategyParams]] = StrategyParams
    # A non-default value for every parameter. The look-ahead audit checks this configuration as well as the
    # defaults, and a test checks that each value changes the output (audit ST3).
    param_variant: ClassVar[Mapping[str, Any]] = MappingProxyType({})
    # Where one parameter changed alone needs another value than in the combined variant (a composite's member
    # parameters must fit the default member), that value; the ST3 test uses it instead of ``param_variant``'s.
    param_changes: ClassVar[Mapping[str, Any]] = MappingProxyType({})
    # When the class was defined, in the order modules' sources were read (code identity, R3r4-05)
    _qr_defined_seq: ClassVar[int | None] = None

    def __init_subclass__(cls, **kwargs: Any) -> None:
        """Read the code a strategy class is defined against as it is defined (its module is being imported),
        so its version describes the code that was loaded, not files replaced since (R3r4-05)."""
        super().__init_subclass__(**kwargs)
        cls._qr_defined_seq = observe_loaded({"quantradar", cls.__module__.split(".")[0]})

    def __init__(self, params: StrategyParams | None = None, **overrides: Any) -> None:
        if params is not None and overrides:
            raise TypeError("pass params or keyword overrides, not both")
        self.params = params if params is not None else self.Params(**overrides)
        if not isinstance(self.params, self.Params):
            raise TypeError(f"{type(self).__name__} needs {self.Params.__name__}")

    def __repr__(self) -> str:
        return f"{type(self).__name__}({self.params!r})"

    @property
    def version(self) -> str:
        """``revision`` plus a hash of this strategy's code, the files it names (``files``) and its members'
        versions; ``revision`` plus ``unverifiable-<random>`` when any of them cannot be verified, which says so and
        matches no certification, not even one made with it (N4)."""
        parts = [code_fingerprint(type(self)), *(m.version for m in self.components())]
        parts += [file_digest(self._located(name)) for name in self.files()]
        if any("unverifiable-" in part for part in parts):
            return f"{self.revision}+{unverifiable()}"
        return f"{self.revision}+{hashlib.sha256('|'.join(parts).encode()).hexdigest()[:12]}"

    def held_radar(self) -> tuple[RadarSignalEvent, ...]:
        """Radar signals this instance holds (built with, not delivered through ``on_radar``): the look-ahead
        audit cannot perturb those, so it refuses to vouch for a strategy that holds any. By default every
        radar signal found in the instance's attributes, under any name and inside lists, tuples, sets, dicts
        and deques (N4), plus its members'. Read on a freshly built instance, it is what the instance was given."""
        members = {id(m) for m in self.components()}
        own = tuple(_signals_in(vars(self), skip=members))
        return own + tuple(s for m in self.components() for s in held_radar_of(m))

    def components(self) -> Sequence[Strategy]:
        """Member strategies whose behaviour this one inherits (composites override)."""
        return ()

    def files(self) -> Sequence[Path | str]:
        """The files this strategy reads (fitted weights, a table), absolute or next to its module. What they hold is
        part of its version, so replacing one (a retrained model) needs a new certification (R3r7-11)."""
        return ()

    def _located(self, name: Path | str) -> Path:
        module = getattr(sys.modules.get(type(self).__module__), "__file__", None)
        return Path(module).parent / name if module else Path(name)

    @property
    def reads_radar(self) -> bool:
        """Does the output depend on radar signals? By default: the class takes them (``on_radar``) or one of
        its members reads them. A radar reader that can also take a history up front implements
        ``with_radar`` (``RadarHistory``); without it, radar runs go through the event path."""
        return callable(getattr(self, "on_radar", None)) or any(reads_radar(m) for m in self.components())

    @property
    def warmup_bars(self) -> int:
        return 0

    def prepare(self, frame: pd.DataFrame) -> dict[str, np.ndarray]:
        """Every array ``rule`` reads through ``ctx.feature``, and nothing kept elsewhere (see ``Strategy``)."""
        return {}

    def rule(self, ctx: BarContext) -> tuple[float, str, dict[str, float]]:
        """(target weight, hypothesis, attribution) at this bar."""
        raise NotImplementedError

    def mask_warmup(self, targets: np.ndarray) -> np.ndarray:
        """Vectorised paths: no position before the first bar the event path may decide on."""
        out = np.asarray(targets, dtype=float).copy()
        out[: max(0, self.warmup_bars - 1)] = 0.0
        return out

    def on_bar(self, ctx: BarContext) -> Sequence[StrategyIntent]:
        if ctx.t + 1 < self.warmup_bars:
            return []
        target, hypothesis, attribution = self.rule(ctx)
        if target == ctx.target:
            return []
        return [StrategyIntent(ctx.symbol, target, hypothesis=hypothesis, attribution=attribution)]


def unverifiable_reason(strategy: object) -> str | None:
    """Why the strategy's code (its class's, or a member's at any depth) cannot be verified, or None when it
    can: what made its version ``unverifiable-…`` (R3r6-06)."""
    seen: set[int] = set()
    stack = [strategy]
    while stack:
        current = stack.pop()
        if id(current) in seen:
            continue
        seen.add(id(current))
        if isinstance(current, BaseStrategy):
            cls = type(current)
            why = refusal(cls)
            if why is not None:
                return why
            for path in map(current._located, current.files()):
                if not path.is_file():
                    return f"{path}, a file {cls.__qualname__} names, cannot be read"
        components = getattr(current, "components", None)
        if callable(components):
            stack.extend(components())
    return None


def _signals_in(value: Any, *, skip: set[int], depth: int = 0) -> list[RadarSignalEvent]:
    """Radar signals in ``value``: itself, or inside containers up to four levels deep; members (``skip``)
    report their own."""
    if isinstance(value, RadarSignalEvent):
        return [value]
    if depth > 4 or id(value) in skip or isinstance(value, str | bytes | np.ndarray | pd.DataFrame | pd.Series):
        return []
    if isinstance(value, Mapping):
        items: Iterable[Any] = list(value.values())
    elif isinstance(value, list | tuple | set | frozenset | collections.deque):
        items = list(value)
    else:
        return []
    return [s for item in items for s in _signals_in(item, skip=skip, depth=depth + 1)]


def frame_columns(frame: pd.DataFrame) -> dict[str, np.ndarray]:
    """The OHLCV arrays of a bar frame (lower-case columns), as float64."""
    missing = [c for c in BAR_FIELDS if c not in frame.columns]
    if missing:
        raise ValueError(f"bar frame lacks columns {missing}")
    return {c: frame[c].to_numpy(dtype=float) for c in BAR_FIELDS}


def replay_targets(
    strategy: Strategy,
    frame: pd.DataFrame,
    symbol: str | None = None,
    *,
    radar: Sequence[RadarSignalEvent] = (),
) -> np.ndarray:
    """Run the event path over one symbol without fills; the target held after each bar.

    The position is assumed to follow the target (no costs, no stops), which is what a vectorised
    ``target_positions`` describes, so the two can be compared bar by bar. ``radar`` signals for the symbol
    are delivered through ``on_radar`` exactly as the engine delivers them.
    """
    frame = with_symbol(frame, symbol)
    sym = str(frame.attrs["symbol"])
    cols, features = frame_columns(frame), strategy.prepare(own_copy(frame))
    index = pd.DatetimeIndex(frame.index)
    sigs = sorted((s for s in radar if s.symbol == sym), key=known_at)
    due = radar_due(sigs, index).tolist()
    on_radar = getattr(strategy, "on_radar", None)
    out, target, j = np.zeros(len(frame)), 0.0, 0
    for t in range(len(frame)):
        intents: list[StrategyIntent] = []
        while j < len(sigs) and due[j] <= t:
            if on_radar is not None:
                ctx = BarContext(sym, t, index[t], cols, features, position=target, target=target)
                intents.extend(on_radar(sigs[j], ctx))
            j += 1
        ctx = BarContext(sym, t, index[t], cols, features, position=target, target=target)
        intents.extend(strategy.on_bar(ctx))
        for intent in intents:
            if intent.symbol == sym:
                target = intent.target_weight
        out[t] = target
    return out


@dataclass(frozen=True)
class ParityReport:
    ok: bool
    mismatches: int
    first_mismatch: int | None


def check_parity(strategy: Strategy, frame: pd.DataFrame, *, radar: Sequence[RadarSignalEvent] = ()) -> ParityReport:
    """Do the event-driven and vectorised paths give the same target at every bar? With ``radar``, the event
    path receives the signals through ``on_radar`` and the vectorised one as a history (``with_radar``)."""
    if not isinstance(strategy, VectorizedStrategy):
        raise TypeError(f"{type(strategy).__name__} has no vectorised path")
    frame = with_symbol(frame)
    event = replay_targets(strategy, frame, radar=radar)
    vectorised: Any = strategy
    if radar and reads_radar(strategy):
        if not isinstance(strategy, RadarHistory):
            raise TypeError(f"{type(strategy).__name__} reads radar but cannot take a radar history")
        vectorised = strategy.with_radar(radar)
    vector = np.asarray(vectorised.target_positions(own_copy(frame)), dtype=float)
    bad = np.flatnonzero(~np.isclose(event, vector, rtol=0.0, atol=1e-12))
    return ParityReport(ok=bad.size == 0, mismatches=int(bad.size), first_mismatch=int(bad[0]) if bad.size else None)


# What a decision is, per bar and symbol, as the look-ahead audit compares it (R3r6-01): the target held after
# the bar, and the order decided at it: its type and every price it carries. The engine fills at those prices,
# so a level computed from a later bar (a take-profit at ``high.shift(-1)``) is look-ahead as much as a target is.
DECISION_FIELDS: tuple[str, ...] = ("target", "order type", "limit price", "stop price", "stop-loss", "take-profit")
ORDER_CODES: Mapping[str, float] = MappingProxyType({"market": 0.0, "limit": 1.0, "stop": 2.0})


def _decision(intent: StrategyIntent) -> tuple[float, float, float, float, float]:
    def price(value: float | None) -> float:
        return math.nan if value is None else float(value)

    return (
        ORDER_CODES[intent.order_type],
        price(intent.limit_price),
        price(intent.stop_price),
        price(intent.stop_loss),
        price(intent.take_profit),
    )


def replay_decisions(
    strategy: Strategy,
    frames: Mapping[str, pd.DataFrame],
    *,
    radar: Sequence[RadarSignalEvent] = (),
    until: int | None = None,
) -> np.ndarray:
    """The event path over a universe the way the engine runs it, without fills: one instance prepared on
    every symbol in turn; at each bar, the radar signals due (for any symbol) through ``on_radar``, then
    ``on_bar`` for every symbol, every intent applied after the bar's decisions. Shares one instance across
    symbols, so information that crosses between them is in it.

    Returns the decisions, shape (T, K, 6), fields as in ``DECISION_FIELDS``: the target held after each bar,
    and for the last intent decided for the symbol at that bar, its order type (``ORDER_CODES``) and its limit,
    stop, stop-loss and take-profit prices (NaN when absent, and all five NaN at a bar with no intent for the
    symbol). ``until``: decide on bars up to that position only (later targets stay 0, the rest NaN); the
    look-ahead audit compares no further, so a strategy is never asked to decide on the bars it perturbed."""
    labelled = {str(sym): with_symbol(f, str(sym)) for sym, f in frames.items()}
    symbols = list(labelled)
    position = {sym: k for k, sym in enumerate(symbols)}
    index = pd.DatetimeIndex(next(iter(labelled.values())).index)
    cols = [frame_columns(f) for f in labelled.values()]
    feats = [strategy.prepare(own_copy(f)) for f in labelled.values()]
    pending = sorted((s for s in radar if s.symbol in labelled), key=known_at)
    due = radar_due(pending, index).tolist()
    on_radar = getattr(strategy, "on_radar", None)
    targets = [0.0] * len(symbols)
    out = np.full((len(index), len(symbols), len(DECISION_FIELDS)), np.nan)
    out[:, :, 0] = 0.0
    j = 0
    for t in range(len(index) if until is None else min(len(index), until + 1)):
        intents: list[StrategyIntent] = []
        while j < len(pending) and due[j] <= t:
            sig, k = pending[j], position[pending[j].symbol]
            j += 1
            if on_radar is not None:
                ctx = BarContext(sig.symbol, t, index[t], cols[k], feats[k], position=targets[k], target=targets[k])
                intents.extend(on_radar(sig, ctx))
        for k, sym in enumerate(symbols):
            ctx = BarContext(sym, t, index[t], cols[k], feats[k], position=targets[k], target=targets[k])
            intents.extend(strategy.on_bar(ctx))
        for intent in intents:
            k = position.get(intent.symbol, -1)
            if k >= 0:
                targets[k] = intent.target_weight
                out[t, k, 1:] = _decision(intent)
        out[t, :, 0] = targets
    return out


def replay_universe(
    strategy: Strategy,
    frames: Mapping[str, pd.DataFrame],
    *,
    radar: Sequence[RadarSignalEvent] = (),
    until: int | None = None,
) -> np.ndarray:
    """The target held after each bar on the event path (``replay_decisions``' first field), shape (T, K)."""
    return np.ascontiguousarray(replay_decisions(strategy, frames, radar=radar, until=until)[:, :, 0])


def universe_targets(
    strategy: Strategy, frames: Mapping[str, pd.DataFrame], *, radar: Sequence[RadarSignalEvent] = ()
) -> np.ndarray:
    """The vectorised path over a universe the way the engine runs it: one instance (given the radar history
    through ``with_radar``), ``target_positions`` of every symbol in turn; shape (T, K)."""
    if not isinstance(strategy, VectorizedStrategy):
        raise TypeError(f"{type(strategy).__name__} has no vectorised path")
    vectorised: Any = strategy
    if radar and reads_radar(strategy):
        if not isinstance(strategy, RadarHistory):
            raise TypeError(f"{type(strategy).__name__} reads radar but cannot take a radar history")
        vectorised = strategy.with_radar(radar)
    handed = [own_copy(with_symbol(f, str(s))) for s, f in frames.items()]
    return np.column_stack([np.asarray(vectorised.target_positions(f), dtype=float) for f in handed])


def universe_parity(
    factory: Callable[[], Strategy], frames: Mapping[str, pd.DataFrame], *, radar: Sequence[RadarSignalEvent] = ()
) -> ParityReport:
    """``check_parity`` for a universe, each path on a fresh instance as the engine runs it: does the event
    path (what the execution plane runs) give the vectorised path's target for every symbol at every bar a decision
    is taken at (all but the last)?"""
    n = len(next(iter(frames.values())))
    event = replay_universe(factory(), frames, radar=radar, until=n - 2)[: n - 1]
    vector = universe_targets(factory(), frames, radar=radar)[: n - 1]
    bad = np.flatnonzero(~np.isclose(event, vector, rtol=0.0, atol=1e-12).all(axis=1))
    return ParityReport(ok=bad.size == 0, mismatches=int(bad.size), first_mismatch=int(bad[0]) if bad.size else None)
