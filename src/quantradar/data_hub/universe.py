"""Survivorship-aware universes and explicit missing-data reporting.

A universe is a set of membership intervals, not a list of today's names. Symbols that were delisted
stay in the record with their end date. Universes built from current constituents are flagged
``survivorship_biased`` so the certification report can cap them at WARN instead of hiding the bias.
"""

from __future__ import annotations

import csv
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path

import pandas as pd

from quantradar.core.clock import ensure_utc
from quantradar.core.events import MissingDataEvent


@dataclass(frozen=True)
class Membership:
    symbol: str
    start: datetime
    end: datetime | None = None  # exclusive; None = still a member
    reason: str = ""

    def active(self, as_of: datetime) -> bool:
        as_of = ensure_utc(as_of)
        return ensure_utc(self.start) <= as_of and (self.end is None or as_of < ensure_utc(self.end))


@dataclass
class Universe:
    name: str
    memberships: list[Membership]
    delisted: dict[str, datetime] = field(default_factory=dict)
    survivorship_biased: bool = False

    def members(self, as_of: datetime) -> list[str]:
        return sorted({m.symbol for m in self.memberships if m.active(as_of)})

    def ever_members(self) -> list[str]:
        return sorted({m.symbol for m in self.memberships})

    @classmethod
    def from_current_constituents(cls, name: str, symbols: list[str], since: datetime) -> Universe:
        """Convenient but biased: today's names projected back in time."""
        return cls(name, [Membership(s, since, None, "current constituent") for s in symbols], survivorship_biased=True)

    @classmethod
    def from_csv(cls, path: Path | str, name: str | None = None) -> Universe:
        """CSV columns: symbol,start,end,reason,delisted_at (ISO-8601 UTC; end/delisted_at may be blank)."""
        memberships, delisted = [], {}
        with open(path, newline="", encoding="utf-8") as fh:
            for row in csv.DictReader(fh):
                start = pd.Timestamp(row["start"], tz="UTC").to_pydatetime()
                end = pd.Timestamp(row["end"], tz="UTC").to_pydatetime() if row.get("end") else None
                memberships.append(Membership(row["symbol"], start, end, row.get("reason", "")))
                if row.get("delisted_at"):
                    delisted[row["symbol"]] = pd.Timestamp(row["delisted_at"], tz="UTC").to_pydatetime()
        return cls(name or Path(path).stem, memberships, delisted)


@dataclass(frozen=True)
class MissingEntry:
    symbol: str
    start: datetime
    end: datetime
    reason: str


@dataclass
class MissingDataReport:
    entries: list[MissingEntry] = field(default_factory=list)

    def add(self, symbol: str, start: datetime, end: datetime, reason: str) -> None:
        self.entries.append(MissingEntry(symbol, ensure_utc(start), ensure_utc(end), reason))

    @property
    def ok(self) -> bool:
        return not self.entries

    def symbols(self) -> list[str]:
        return sorted({e.symbol for e in self.entries})

    def to_events(self, source: str = "data_hub.universe", dataset: str = "bars") -> list[MissingDataEvent]:
        return [
            MissingDataEvent(
                ts_event=e.end,
                source=source,
                symbol=e.symbol,
                dataset=dataset,
                start=e.start,
                end=e.end,
                reason=e.reason,
            )
            for e in self.entries
        ]


def check_coverage(bars: pd.DataFrame, universe: Universe, expected_bar_ends: pd.DatetimeIndex) -> MissingDataReport:
    """Report every (member, expected bar) pair with no data instead of silently dropping the symbol."""
    report = MissingDataReport()
    have: dict[str, set[pd.Timestamp]] = {}
    if not bars.empty:
        for sym, g in bars.groupby("symbol"):
            have[str(sym)] = set(pd.to_datetime(g["bar_end"], utc=True))
    for symbol in universe.ever_members():
        gaps = [
            ts
            for ts in expected_bar_ends
            if any(m.symbol == symbol and m.active(ts.to_pydatetime()) for m in universe.memberships)
            and ts not in have.get(symbol, set())
        ]
        if not gaps:
            continue
        reason = "delisted" if symbol in universe.delisted and gaps[-1] >= universe.delisted[symbol] else "no data"
        if symbol not in have:
            reason = "symbol has no data at all"
        report.add(symbol, gaps[0].to_pydatetime(), gaps[-1].to_pydatetime(), f"{reason} ({len(gaps)} bars)")
    return report
