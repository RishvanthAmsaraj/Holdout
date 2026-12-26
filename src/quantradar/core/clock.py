"""Injectable clocks. Production code asks a Clock for time; backtests use SimClock."""

from __future__ import annotations

from datetime import UTC, date, datetime, timedelta
from typing import Protocol
from zoneinfo import ZoneInfo

US_EASTERN = ZoneInfo("America/New_York")


def ensure_utc(value: datetime) -> datetime:
    """Reject naive datetimes and normalise aware ones to UTC."""
    if value.tzinfo is None or value.utcoffset() is None:
        raise ValueError(f"naive datetime not allowed: {value!r}")
    return value.astimezone(UTC)


def utcnow() -> datetime:
    return datetime.now(UTC)


def end_of_day(day: date, tz: ZoneInfo = US_EASTERN) -> datetime:
    """The instant ``day`` ends in ``tz``, as UTC: a conservative knowledge time for date-only disclosures."""
    start = datetime(day.year, day.month, day.day, tzinfo=tz)
    return (start + timedelta(days=1)).astimezone(UTC)  # wall-clock arithmetic, so DST is handled


def market_day(at: datetime, *, always_open: bool = False) -> date:
    """The day ``at`` belongs to: New York's, or UTC's in a market that never closes."""
    return at.astimezone(UTC if always_open else US_EASTERN).date()


def bar_day(end: datetime) -> date:
    """The day a daily bar is of. It ends at midnight where its market is (or at the close): up to twelve hours after
    UTC's midnight in the west, before it in the east."""
    utc = end.astimezone(UTC)
    midnight = utc.replace(hour=0, minute=0, second=0, microsecond=0)
    if utc - midnight > timedelta(hours=12):
        midnight += timedelta(days=1)
    return (midnight - timedelta(days=1)).date()


class Clock(Protocol):
    def now(self) -> datetime: ...


class SystemClock:
    def now(self) -> datetime:
        return utcnow()


class SimClock:
    """A clock that only moves when told to; time never goes backwards."""

    def __init__(self, start: datetime) -> None:
        self._now = ensure_utc(start)

    def now(self) -> datetime:
        return self._now

    def set(self, value: datetime) -> None:
        value = ensure_utc(value)
        if value < self._now:
            raise ValueError("SimClock cannot move backwards")
        self._now = value

    def advance(self, delta: timedelta) -> datetime:
        if delta < timedelta(0):
            raise ValueError("SimClock cannot move backwards")
        self._now += delta
        return self._now
