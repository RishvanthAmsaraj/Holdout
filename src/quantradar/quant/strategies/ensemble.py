"""Vote across member strategies. The vote rule is explicit (audit ST2: the legacy docstring said
"majority" but the code took any net vote):

- ``any``: the net vote decides (sum >= 1 long, <= -1 short). This is the legacy behaviour.
- ``majority``: more than half of the members must agree.
- ``unanimous``: every member must agree.
"""

from __future__ import annotations

from collections.abc import Sequence
from typing import Any, Literal, cast

import numpy as np
import pandas as pd
from pydantic import Field

from quantradar.core.events import RadarSignalEvent
from quantradar.quant.explain import hypothesis
from quantradar.quant.strategies.base import (
    BarContext,
    BaseStrategy,
    RadarHistory,
    Strategy,
    StrategyIntent,
    StrategyParams,
    own_copy,
    params_of,
    reads_radar,
    variant,
)


class EnsembleParams(StrategyParams):
    vote: Literal["any", "majority", "unanimous"] = "majority"
    members: tuple[str, ...] = Field(("momentum", "mean_reversion", "trend_following"), min_length=1)
    # each member's parameters, in order; completed with their defaults so the ensemble's parameters identify
    # its members too (empty: every member with its defaults)
    member_params: tuple[dict[str, Any], ...] = ()


def decide(votes: np.ndarray, rule: str) -> np.ndarray:
    """Votes (members x bars, each -1/0/+1) -> ensemble target per bar."""
    n, total = votes.shape[0], votes.sum(axis=0)
    if rule == "any":
        return np.where(total >= 1, 1.0, np.where(total <= -1, -1.0, 0.0))
    if rule == "majority":
        return np.where(total > n / 2, 1.0, np.where(total < -n / 2, -1.0, 0.0))
    return np.where((votes > 0).all(axis=0), 1.0, np.where((votes < 0).all(axis=0), -1.0, 0.0))


class Ensemble(BaseStrategy):
    id = "ensemble"
    Params = EnsembleParams
    params: EnsembleParams
    param_variant = variant(
        vote="any", members=("momentum", "trend_following"), member_params=({"lookback": 35}, {"fast": 10})
    )
    param_changes = variant(member_params=({"lookback": 35}, {}, {}))  # alone: the three default members

    def __init__(
        self,
        params: EnsembleParams | None = None,
        *,
        member_strategies: Sequence[BaseStrategy] | None = None,
        **overrides: object,
    ) -> None:
        """``members`` and ``member_params`` (parameters) name registered strategies and their parameters;
        ``member_strategies`` passes ready-made instances instead (their ids and parameters then replace them, so
        the params still describe the whole ensemble)."""
        if member_strategies is not None and params is None:
            overrides.setdefault("members", tuple(m.id for m in member_strategies))
            overrides.setdefault("member_params", tuple(params_of(m) for m in member_strategies))
        super().__init__(params, **overrides)
        given = self.params.member_params
        if given and len(given) != len(self.params.members):
            raise ValueError("member_params must have one entry per member (or be empty)")
        if member_strategies is None:
            from quantradar.quant.strategies import build_strategy

            member_strategies = [
                build_strategy(m, **(given[i] if given else {})) for i, m in enumerate(self.params.members)
            ]
        elif tuple(m.id for m in member_strategies) != self.params.members:
            raise ValueError("member_strategies do not match the members parameter")
        self.members = list(member_strategies)
        full = tuple(params_of(m) for m in self.members)
        if full != given:  # canonical: every member's validated parameters, defaults included
            self.params = self.Params(**{**self.params.model_dump(), "member_params": full})

    @property
    def warmup_bars(self) -> int:
        return max(m.warmup_bars for m in self.members)

    def components(self) -> Sequence[Strategy]:
        return tuple(self.members)

    @property
    def reads_radar(self) -> bool:
        return any(reads_radar(m) for m in self.members)

    def with_radar(self, signals: Sequence[RadarSignalEvent]) -> Ensemble:
        """Members that read radar get the history (each must be able to take one); the rest are shared."""
        members: list[BaseStrategy] = []
        for m in self.members:
            if not reads_radar(m):
                members.append(m)
            elif isinstance(m, RadarHistory):
                members.append(cast("BaseStrategy", m.with_radar(signals)))
            else:
                raise TypeError(f"member {m.id} reads radar but cannot take a radar history")
        return type(self)(self.params, member_strategies=members)

    def on_radar(self, signal: RadarSignalEvent, ctx: BarContext) -> Sequence[StrategyIntent]:
        """Forward to members that read radar; the ensemble decides at its next ``on_bar``."""
        for i, m in enumerate(self.members):
            forward = getattr(m, "on_radar", None)
            if forward is not None:
                forward(signal, self._member_ctx(ctx, i))
        return []

    def prepare(self, frame: pd.DataFrame) -> dict[str, np.ndarray]:
        out: dict[str, np.ndarray] = {}
        for i, m in enumerate(self.members):
            for name, arr in m.prepare(own_copy(frame)).items():
                out[f"{i}:{name}"] = arr
        return out

    def _member_ctx(self, ctx: BarContext, i: int) -> BarContext:
        prefix = f"{i}:"
        feats = {k[len(prefix) :]: v for k, v in ctx._features.items() if k.startswith(prefix)}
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

    def rule(self, ctx: BarContext) -> tuple[float, str, dict[str, float]]:
        votes, reasons, attr = [], [], {}
        for i, m in enumerate(self.members):
            sub = self._member_ctx(ctx, i)
            v = m.rule(sub)[0] if sub.t + 1 >= m.warmup_bars else 0.0
            votes.append(v)
            reasons.append(f"{m.id} {v:+.0f}")
            attr[f"vote:{m.id}"] = v
        target = float(decide(np.asarray(votes, dtype=float).reshape(-1, 1), self.params.vote)[0])
        text = hypothesis(target, ctx.symbol, [], ctx.regime) + f" ({self.params.vote} vote: {', '.join(reasons)})"
        return target, text, attr  # the members' votes explain a flat outcome too

    def target_positions(self, frame: pd.DataFrame) -> np.ndarray:
        votes = []
        for m in self.members:
            votes.append(m.mask_warmup(m.target_positions(own_copy(frame))))  # type: ignore[attr-defined]
        return self.mask_warmup(decide(np.vstack(votes), self.params.vote))
