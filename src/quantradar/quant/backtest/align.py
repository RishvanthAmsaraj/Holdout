"""Bars of several symbols on one calendar (R3r7-12, R3r8-01, R3r8-02)."""

from __future__ import annotations

from collections.abc import Mapping

import numpy as np
import pandas as pd

PRICES = ("open", "high", "low", "close")
APART = 0.9  # of a bar's length: another row that much of it or less before its end is one that it overlaps


def align(frames: Mapping[str, pd.DataFrame]) -> dict[str, pd.DataFrame]:
    """The frames on the union of their bars, from the first bar they all have a price at. A bar that a symbol lacks is
    flat at its last close with no volume: nothing of it traded, so an order waits there (``untraded``). Other columns
    keep their last value.

    ``ValueError`` when bars overlap in time, as those of two markets do whose days end at different hours, or hourly
    bars and daily ones (R3r9-03). In one table a row would then open before the row above it had closed, and an order
    would fill at a price from before its decision. Test such symbols one market at a time."""
    if not frames:
        return {}
    index = pd.DatetimeIndex([])
    for frame in frames.values():
        index = index.union(pd.DatetimeIndex(frame.index)) if len(index) else pd.DatetimeIndex(frame.index)
    _refuse_overlaps(frames, index)
    index = index[index >= max(frame.index[0] for frame in frames.values())]
    out = {}
    for sym, frame in frames.items():
        whole = index.union(pd.DatetimeIndex(frame.index))  # a last value from before the first shared bar counts
        filled = frame.reindex(whole).ffill()
        missing = ~whole.isin(frame.index)
        for column in PRICES:
            filled.loc[missing, column] = filled.loc[missing, "close"]
        filled.loc[missing, "volume"] = 0
        filled = filled.loc[index]
        filled.index.name = frame.index.name
        filled.attrs = dict(frame.attrs)
        out[str(sym)] = filled
    return out


def _refuse_overlaps(frames: Mapping[str, pd.DataFrame], index: pd.DatetimeIndex) -> None:
    """Each bar covers the time before its end: no other row may lie there. How long a symbol's bars are shows where two
    follow each other, which in a market that trades little is not most of them: the shortest twentieth says it."""
    rows = _micros(index)
    for symbol, frame in frames.items():
        if len(frame) < 2:
            continue
        ends = _micros(frame.index)
        length = float(np.quantile(np.diff(ends), 0.05, method="lower"))
        after = np.searchsorted(ends, rows)
        end = np.append(ends, np.inf)[after]
        inside = np.flatnonzero((end > rows) & (rows > end - APART * length))
        if inside.size:
            row, own = index[int(inside[0])], pd.DatetimeIndex(frame.index)[int(after[inside[0]])]
            other = next(str(s) for s, f in frames.items() if row in f.index)
            raise ValueError(
                f"the bars of {other} and {symbol} overlap in time ({row} lies within the bar of {symbol} that ended "
                f"{own}): their days end at different hours, or their bars are not of one length, so an order decided "
                "at the close of one would fill in the other at a price from before. Test them one market at a time, "
                "on bars of one length"
            )


def _micros(index: pd.Index) -> np.ndarray:
    return pd.DatetimeIndex(index).as_unit("us").asi8.astype(float)


def untraded(cols: Mapping[str, np.ndarray]) -> np.ndarray:
    """The bars on which nothing traded: flat at the close before, without volume. ``align`` puts such a bar where a
    symbol has none, and vendors send one for a holiday. No order fills there: it waits for the next bar that did."""
    close, still = cols["close"], cols["volume"] == 0
    for column in PRICES[:3]:
        still = still & (cols[column] == close)
    out = np.zeros(len(close), dtype=bool)
    out[1:] = still[1:] & (close[1:] == close[:-1])
    return out
