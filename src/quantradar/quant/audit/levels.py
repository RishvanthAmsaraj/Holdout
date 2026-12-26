"""Does a strategy read the level of its prices? (R3r8-04)

Prices that are adjusted for splits and dividends say what a holder earned, not what was quoted. A share that later
split four for one shows a quarter of its price before, one that later consolidated ten for one ten times it: a low
price announces a rise, a high one a fall. A rule with a price in it ("buy under $20"), or a model fed with closes, sees
the future that way, and no other audit can tell, since the adjusted bars are the same at every cut.

What rests on returns and ratios does the same whatever number a symbol's prices are multiplied by. So that is asked:
the strategy decides again with each symbol's prices multiplied by a power of two, and its volumes divided by it, twice
or more, so that no two symbols get the same numbers every time. A split changes the prices of one symbol, not of all: a
rule that buys the cheapest of them, or of a sector, would do the same at any scale they share (R3r9-02, R3r10-02).
"""

from __future__ import annotations

from collections.abc import Callable, Mapping, Sequence

import numpy as np
import pandas as pd

from quantradar.core.events import RadarSignalEvent
from quantradar.quant.audit.columns import Basis
from quantradar.quant.strategies.base import BAR_FIELDS, Strategy, own_copy, replay_decisions

SLIPS = 0.001  # share of the bars that may differ: a tie that a rounding in the strategy's own sums decides
CENTS = 0.02  # an order's price may be rounded to the cent, and stand a cent from another price


def level_dependence(
    factory: Callable[[], Strategy],
    frames: Mapping[str, pd.DataFrame],
    *,
    radar: Sequence[RadarSignalEvent] = (),
    columns: Mapping[str, Basis] | None = None,
) -> float:
    """The largest share of the bars at which a decision is another one because each symbol's prices were multiplied by
    a number, or 0.0 when that is no more than ``SLIPS``. A column ``computed`` from the bars is computed again."""
    until = len(next(iter(frames.values()))) - 2  # the engine takes no decision at the last bar
    if until < 0:
        return 0.0
    own = replay_decisions(factory(), frames, radar=radar, until=until)
    worst = 0.0
    for scales in _turns(len(frames)):
        moved = {s: _scaled(f, x, columns or {}) for (s, f), x in zip(frames.items(), scales, strict=True)}
        try:
            other = replay_decisions(factory(), moved, radar=radar, until=until)
        except Exception:
            return 1.0  # it cannot decide at another level at all
        other[:, :, 2:] /= scales[None, :, None]  # the prices of its orders move with the rest
        slack = np.full(own.shape, 1e-9) + 1e-6 * np.abs(np.nan_to_num(own))
        slack[:, :, 2:] += CENTS * np.maximum(1.0, 1.0 / scales)[None, :, None]
        same = (np.abs(own - other) <= slack) | (np.isnan(own) & np.isnan(other))
        worst = max(worst, float((~same).any(axis=(1, 2)).mean()))
    return worst if worst > SLIPS else 0.0


def _turns(symbols: int) -> list[np.ndarray]:
    """What to multiply each symbol's prices by: powers of two, by which nothing is rounded, from a sixteenth to
    sixteen. The digits of a symbol's place give them, so any two symbols differ in one turn or another, and the sign
    changes from turn to turn, so each is both higher and lower than it was."""
    places = np.arange(symbols)
    power = np.where(places % 8 < 4, places % 8 - 4, places % 8 - 3)
    out, places = [2.0**power], places // 8
    while len(out) < 2 or places.any():
        power = -np.sign(power) * (places % 4 + 1)
        out.append(2.0**power)
        places = places // 4
    return out


def _scaled(frame: pd.DataFrame, scale: float, columns: Mapping[str, Basis]) -> pd.DataFrame:
    out = frame.copy()
    for name in ("open", "high", "low", "close"):
        out[name] = out[name].astype(float) * scale
    out["volume"] = out["volume"].astype(float) / scale
    for name, basis in columns.items():
        if basis.fn is not None and name in out.columns:
            out[name] = np.asarray(basis.fn(own_copy(out[list(BAR_FIELDS)])), dtype=float)
    out.attrs = dict(frame.attrs)
    return out
