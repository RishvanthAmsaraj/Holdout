from datetime import UTC, datetime, timedelta
from pathlib import Path

import pandas as pd
import pytest
from hypothesis import HealthCheck, given, settings
from hypothesis import strategies as st

from quantradar.core.storage import Lake
from quantradar.data_hub.pit_store import PITStore
from quantradar.data_hub.provider import PointInTimeError
from quantradar.data_hub.synthetic import gbm, to_bar_records

T0 = datetime(2024, 1, 1, tzinfo=UTC)
FAR = datetime(2030, 1, 1, tzinfo=UTC)


def store(tmp_path: Path) -> PITStore:
    return PITStore(Lake(tmp_path / "lake"))


def test_never_returns_future_bars(tmp_path: Path) -> None:
    s = store(tmp_path)
    s.write_bars(to_bar_records(gbm(60, seed=1, start="2024-01-02"), "AAA"))
    cut = datetime(2024, 2, 1, 21, tzinfo=UTC)
    out = s.get_bars(["AAA"], T0, FAR, "1d", as_of_timestamp=cut)
    assert len(out) > 0
    assert (out["bar_end"] <= pd.Timestamp(cut)).all() and (out["knowledge_ts"] <= pd.Timestamp(cut)).all()


def test_revisions_resolve_to_what_was_known(tmp_path: Path) -> None:
    s = store(tmp_path)
    base = to_bar_records(gbm(5, seed=2, start="2024-03-04"), "AAA")
    s.write_bars(base)
    revised = base.iloc[[2]].copy()
    revised["close"] = revised["close"] * 1.5
    revised["high"] = revised["close"] * 1.01
    revised["knowledge_ts"] = revised["bar_end"] + timedelta(days=3)
    revised["revision"] = 1
    s.write_bars(revised)
    bar_end = revised["bar_end"].iloc[0]
    before = s.get_bars(["AAA"], T0, FAR, "1d", as_of_timestamp=bar_end + timedelta(days=1))
    after = s.get_bars(["AAA"], T0, FAR, "1d", as_of_timestamp=bar_end + timedelta(days=4))
    assert before.loc[before["bar_end"] == bar_end, "close"].item() == pytest.approx(base["close"].iloc[2])
    assert after.loc[after["bar_end"] == bar_end, "close"].item() == pytest.approx(revised["close"].iloc[0])
    assert len(after) == len(base)  # one row per bar, not one per revision


def test_rejects_bars_known_before_close(tmp_path: Path) -> None:
    bad = to_bar_records(gbm(3, seed=3), "AAA")
    bad["knowledge_ts"] = bad["bar_end"] - timedelta(minutes=1)
    with pytest.raises(PointInTimeError):
        store(tmp_path).write_bars(bad)


def test_empty_and_unknown_symbols(tmp_path: Path) -> None:
    s = store(tmp_path)
    assert s.get_bars(["AAA"], T0, FAR, "1d", as_of_timestamp=FAR).empty
    s.write_bars(to_bar_records(gbm(3, seed=4), "AAA"))
    assert s.get_bars(["ZZZ"], T0, FAR, "1d", as_of_timestamp=FAR).empty


@settings(max_examples=40, deadline=None, suppress_health_check=[HealthCheck.function_scoped_fixture])
@given(
    lags=st.lists(st.integers(min_value=0, max_value=96), min_size=8, max_size=8),
    revisions=st.lists(st.tuples(st.integers(0, 7), st.integers(1, 200), st.floats(0.5, 2.0)), max_size=6),
    as_of_hours=st.integers(min_value=-24, max_value=24 * 14),
)
def test_property_no_query_ever_leaks(
    tmp_path_factory: pytest.TempPathFactory, lags: list[int], revisions: list[tuple[int, int, float]], as_of_hours: int
) -> None:
    s = PITStore(Lake(tmp_path_factory.mktemp("pit")))
    base = to_bar_records(gbm(8, seed=5, start="2024-05-01"), "AAA")
    base["knowledge_ts"] = base["bar_end"] + pd.to_timedelta(lags, unit="h")
    s.write_bars(base)
    truth = [base[["bar_end", "knowledge_ts", "close", "revision"]].copy()]
    for i, (row, lag_h, mult) in enumerate(revisions, start=1):
        r = base.iloc[[row]].copy()
        r["close"] = r["close"] * mult
        r["open"] = r["close"]
        r["high"] = r["close"] * 1.01
        r["low"] = r["close"] * 0.99
        r["knowledge_ts"] = r["bar_end"] + timedelta(hours=lag_h)
        r["revision"] = i
        s.write_bars(r)
        truth.append(r[["bar_end", "knowledge_ts", "close", "revision"]])
    as_of = base["bar_end"].iloc[0].to_pydatetime() + timedelta(hours=as_of_hours)
    out = s.get_bars(["AAA"], T0, FAR, "1d", as_of_timestamp=as_of)
    ts = pd.Timestamp(as_of)
    assert (out["bar_end"] <= ts).all() and (out["knowledge_ts"] <= ts).all()
    known = pd.concat(truth)
    known = known[(known["bar_end"] <= ts) & (known["knowledge_ts"] <= ts)]
    expected = known.sort_values(["knowledge_ts", "revision"]).groupby("bar_end").tail(1).sort_values("bar_end")
    assert out["bar_end"].tolist() == expected["bar_end"].tolist()
    assert out["close"].tolist() == pytest.approx(expected["close"].tolist())
