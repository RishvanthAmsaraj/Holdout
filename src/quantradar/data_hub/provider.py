"""The DataProvider protocol and the bar-frame contract every provider returns."""

from __future__ import annotations

from collections.abc import Sequence
from datetime import datetime
from enum import StrEnum
from typing import Protocol

import pandas as pd

BAR_COLUMNS = [
    "symbol",
    "timeframe",
    "bar_start",
    "bar_end",
    "open",
    "high",
    "low",
    "close",
    "volume",
    "knowledge_ts",
    "source",
    "revision",
]
# ``ex_date`` is the instant the ex-date session begins (local midnight of the ex-date in the listing's
# timezone, as UTC); bars that ended at or before it are the ones an action adjusts.
ACTION_COLUMNS = [
    "symbol",
    "action",
    "ex_date",
    "ratio",
    "amount",
    "announced_at",
    "knowledge_ts",
    "source",
    "revision",
]


class Timeframe(StrEnum):
    M1 = "1m"
    M5 = "5m"
    M15 = "15m"
    H1 = "1h"
    D1 = "1d"


class Adjustment(StrEnum):
    RAW = "raw"
    SPLITS = "splits"
    TOTAL_RETURN = "total_return"


class PointInTimeError(ValueError):
    """Raised when a provider would return data that was not knowable at ``as_of_timestamp``."""


class DataProvider(Protocol):
    id: str

    def get_bars(
        self,
        symbols: Sequence[str],
        start: datetime,
        end: datetime,
        timeframe: Timeframe | str,
        *,
        as_of_timestamp: datetime,
        adjustment: Adjustment = Adjustment.RAW,
    ) -> pd.DataFrame:
        """Return ``BAR_COLUMNS`` rows with ``bar_end`` and ``knowledge_ts`` both ``<= as_of_timestamp``."""
        ...


def empty_bars() -> pd.DataFrame:
    return pd.DataFrame({c: pd.Series(dtype="object") for c in BAR_COLUMNS})


def assert_point_in_time(df: pd.DataFrame, as_of: datetime) -> None:
    if df.empty:
        return
    ts = pd.Timestamp(as_of)
    if (pd.to_datetime(df["bar_end"], utc=True) > ts).any():
        raise PointInTimeError("bar_end after as_of_timestamp")
    if (pd.to_datetime(df["knowledge_ts"], utc=True) > ts).any():
        raise PointInTimeError("knowledge_ts after as_of_timestamp")
