from datetime import UTC, datetime
from pathlib import Path

import pandas as pd

from quantradar.data_hub.synthetic import gbm, to_bar_records
from quantradar.data_hub.universe import Membership, Universe, check_coverage


def d(s: str) -> datetime:
    return datetime.fromisoformat(s).replace(tzinfo=UTC)


def test_members_respect_intervals() -> None:
    u = Universe(
        "u",
        [Membership("OLD", d("2020-01-01"), d("2022-06-01"), "delisted"), Membership("NEW", d("2021-01-01"))],
        delisted={"OLD": d("2022-06-01")},
    )
    assert u.members(d("2020-06-01")) == ["OLD"]
    assert u.members(d("2021-06-01")) == ["NEW", "OLD"]
    assert u.members(d("2023-01-01")) == ["NEW"]
    assert not u.survivorship_biased


def test_current_constituents_are_flagged_biased() -> None:
    assert Universe.from_current_constituents("today", ["AAPL"], d("2015-01-01")).survivorship_biased


def test_csv_round_trip(tmp_path: Path) -> None:
    p = tmp_path / "u.csv"
    p.write_text(
        "symbol,start,end,reason,delisted_at\nOLD,2020-01-01,2022-06-01,delisted,2022-06-01\nNEW,2021-01-01,,,\n"
    )
    u = Universe.from_csv(p)
    assert u.members(d("2021-06-01")) == ["NEW", "OLD"] and "OLD" in u.delisted


def test_missing_data_is_reported_not_dropped() -> None:
    frame = gbm(10, seed=1, start="2024-01-02")
    bars = to_bar_records(frame, "HAVE")
    bars = bars.drop(index=[3, 4])
    u = Universe("u", [Membership("HAVE", d("2023-01-01")), Membership("GONE", d("2023-01-01"))])
    report = check_coverage(bars, u, pd.DatetimeIndex(frame.index))
    assert not report.ok
    assert report.symbols() == ["GONE", "HAVE"]
    events = report.to_events()
    assert {e.symbol for e in events} == {"GONE", "HAVE"}
    assert any("no data at all" in e.reason for e in events)
