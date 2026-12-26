"""Strategies: the contract (``base``), the ported legacy rules and the registry.

The registry holds the built-in strategies plus any installed under the ``quantradar.strategies`` entry
point group, so a contributor can add one without touching core code.
"""

from __future__ import annotations

import logging
import os
import sys
from functools import lru_cache
from importlib.metadata import EntryPoint, entry_points
from typing import Any

from quantradar.quant.strategies.base import BaseStrategy


def builtin_strategies() -> dict[str, type[BaseStrategy]]:
    from quantradar.quant.ml.baselines import ForecastSign
    from quantradar.quant.strategies.ensemble import Ensemble
    from quantradar.quant.strategies.feature_sign import FeatureSign
    from quantradar.quant.strategies.mean_reversion import MeanReversion
    from quantradar.quant.strategies.momentum import Momentum
    from quantradar.quant.strategies.radar_overlay import RadarOverlay
    from quantradar.quant.strategies.trend_following import TrendFollowing

    classes = (Momentum, MeanReversion, TrendFollowing, Ensemble, FeatureSign, RadarOverlay, ForecastSign)
    return {c.id: c for c in classes}


log = logging.getLogger(__name__)


def _import_path_state() -> tuple[tuple[str, int], ...]:
    """The directories packages are found in and when each last changed: installing a plugin changes one."""
    state = []
    for entry in sys.path:
        try:
            state.append((entry, os.stat(entry or os.curdir).st_mtime_ns))
        except OSError:
            continue
    return tuple(state)


@lru_cache(maxsize=4)
def _plugins(_state: tuple[tuple[str, int], ...]) -> tuple[EntryPoint, ...]:
    """The installed strategy plugins. Finding them reads every installed package's metadata, and a search or an
    audit builds thousands of strategies, so they are looked up once per state of the import path."""
    return tuple(entry_points(group="quantradar.strategies"))


def strategy_classes() -> dict[str, type[BaseStrategy]]:
    """Built-ins plus entry-point strategies. A plugin cannot replace a built-in id, and its class ``id`` must
    be its entry-point name (otherwise trials and certifications would be filed under another strategy)."""
    classes = builtin_strategies()
    for ep in _plugins(_import_path_state()):
        if ep.name in classes:
            continue
        cls = ep.load()
        if not (isinstance(cls, type) and issubclass(cls, BaseStrategy)):
            log.warning("strategy plugin %r is not a BaseStrategy subclass; skipped", ep.name)
        elif cls.id != ep.name:
            log.warning("strategy plugin %r reports id %r; skipped (the two must match)", ep.name, cls.id)
        else:
            classes[ep.name] = cls
    return classes


def build_strategy(strategy_id: str, **params: Any) -> BaseStrategy:
    classes = strategy_classes()
    if strategy_id not in classes:
        raise KeyError(f"unknown strategy {strategy_id!r}; known: {sorted(classes)}")
    return classes[strategy_id](**params)


class CodeChanged(RuntimeError):
    """The strategy's code on disk is not the code this process loaded: another process would run something else."""


def loaded_version(strategy: object) -> str | None:
    """The version of the code this process runs ``strategy`` with, for another process to compare its own with;
    None when that code cannot be verified, so nobody else can say whether they run it too."""
    version = str(getattr(strategy, "version", "") or "unverifiable-")
    return None if "unverifiable-" in version else version


def same_code(strategy: BaseStrategy, version: str) -> BaseStrategy:
    """For a process that imports a strategy from disk to work for another: ``strategy``, if its code is the one
    that process runs (``version``, its ``loaded_version``). Otherwise the results of one program would be filed
    under the other (R3r7-05)."""
    if strategy.version != version:
        raise CodeChanged(
            f"the code of {strategy.id} on disk ({strategy.version}) is not the code this process loaded ({version}): "
            "the file, a module it imports or a library changed since. Start again in a new process"
        )
    return strategy


__all__ = [
    "BaseStrategy",
    "CodeChanged",
    "build_strategy",
    "builtin_strategies",
    "loaded_version",
    "same_code",
    "strategy_classes",
]
