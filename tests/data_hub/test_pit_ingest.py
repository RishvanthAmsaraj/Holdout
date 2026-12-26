"""Vendor ingest semantics (Phase 1 review R1-02/03/05/06/07/18/19): deterministic revisions, no leaks."""

from datetime import UTC, datetime, timedelta
from pathlib import Path

import pandas as pd
import pytest

from quantradar.core.clock import SimClock
from quantradar.core.storage import Lake
from quantradar.data_hub.pit_store import PITStore
from quantradar.data_hub.provider import Adjustment, PointInTimeError
from quantradar.data_hub.synthetic import corporate_actions_example, gbm, to_bar_records

T0 = datetime(2024, 1, 1, tzinfo=UTC)
FAR = datetime(2030, 1, 1, tzinfo=UTC)


def store(tmp_path: Path) -> PITStore:
    return PITStore(Lake(tmp_path / "lake"))


def bars(n: int = 5, symbol: str = "AAA", seed: int = 1) -> pd.DataFrame:
    return to_bar_records(gbm(n, seed=seed, start="2024-03-04"), symbol)


def test_reingest_of_identical_data_writes_nothing(tmp_path: Path) -> None:
    s = store(tmp_path)
    b = bars()
    fetched = datetime(2024, 4, 1, tzinfo=UTC)
    assert s.ingest_bars(b, fetched_at=fetched) == 5
    assert s.ingest_bars(b, fetched_at=fetched + timedelta(days=1)) == 0
    assert len(s._stored_bars(b)) == 5


def test_vendor_revision_is_known_only_from_its_fetch_time(tmp_path: Path) -> None:
    """R1-02: back-adjusted history fetched later must not leak backwards, and answers are deterministic."""
    s = store(tmp_path)
    b = bars()
    first, later = datetime(2024, 4, 1, tzinfo=UTC), datetime(2024, 6, 1, tzinfo=UTC)
    s.ingest_bars(b, fetched_at=first)
    revised = b.copy()
    for col in ("open", "high", "low", "close"):
        revised[col] = revised[col] / 10
    assert s.ingest_bars(revised, fetched_at=later) == 5
    cut = b["bar_end"].iloc[-1].to_pydatetime() + timedelta(hours=1)
    answers = {tuple(s.get_bars(["AAA"], T0, FAR, "1d", as_of_timestamp=cut)["close"].round(8)) for _ in range(30)}
    assert answers == {tuple(b["close"].round(8))}  # one answer, the original values
    after = s.get_bars(["AAA"], T0, FAR, "1d", as_of_timestamp=later + timedelta(minutes=1))
    assert after["close"].tolist() == pytest.approx(revised["close"].tolist())
    assert (after["revision"] == 1).all() and (after["knowledge_ts"] == pd.Timestamp(later)).all()


def test_conflicting_rows_with_identical_versions_are_rejected(tmp_path: Path) -> None:
    s = store(tmp_path)
    b = bars()
    s.write_bars(b)
    assert s.write_bars(b) == 0  # identical rewrite is a no-op
    other = b.copy()
    other["close"] = other["close"] * 1.01
    other["high"] = other[["high", "close"]].max(axis=1)
    with pytest.raises(PointInTimeError, match="new revision"):
        s.write_bars(other)


def test_forming_candles_are_not_stored(tmp_path: Path) -> None:
    """R1-07: a candle that closes after the fetch is dropped; future knowledge is rejected outright."""
    now = datetime(2024, 3, 6, 2, 42, tzinfo=UTC)
    s = PITStore(Lake(tmp_path / "lake"), clock=SimClock(now))
    b = bars()  # bar_ends 2024-03-04..08 21:00 UTC
    assert s.ingest_bars(b, fetched_at=now) == 2
    future = b.iloc[[4]].copy()
    with pytest.raises(PointInTimeError, match="future"):
        s.write_bars(future)


def test_bad_values_and_naive_timestamps_are_rejected(tmp_path: Path) -> None:
    """R1-18/R1-26: naive or missing timestamps and NaN/negative/inconsistent prices never reach the lake."""
    s = store(tmp_path)
    naive = bars()
    naive["bar_end"] = naive["bar_end"].dt.tz_localize(None)
    with pytest.raises(ValueError, match="naive"):
        s.write_bars(naive)
    nat = bars()
    nat.loc[1, "knowledge_ts"] = pd.NaT
    with pytest.raises(ValueError, match="missing"):
        s.write_bars(nat)
    for col, value in (("close", float("nan")), ("close", -1.0), ("low", 1e9), ("volume", -5.0)):
        bad = bars()
        bad.loc[0, col] = value
        with pytest.raises(ValueError):
            s.write_bars(bad)
    assert s.get_bars(["AAA"], T0, FAR, "1d", as_of_timestamp=FAR).empty


def test_actions_are_versioned_not_compounded(tmp_path: Path) -> None:
    """R1-03: writing the same split twice must not halve prices twice; a correction is a new version."""
    s = store(tmp_path)
    frame = gbm(40, seed=11, start="2024-01-02")
    s.write_bars(to_bar_records(frame, "AAA"))
    split = corporate_actions_example("AAA", frame, split_at=20, ratio=2.0)
    fetched = datetime(2024, 4, 1, tzinfo=UTC)
    assert s.ingest_actions(split, fetched_at=fetched) == 1
    assert s.ingest_actions(split, fetched_at=fetched) == 0
    raw = s.get_bars(["AAA"], T0, FAR, "1d", as_of_timestamp=FAR)
    adj = s.get_bars(["AAA"], T0, FAR, "1d", as_of_timestamp=FAR, adjustment=Adjustment.SPLITS)
    assert adj["close"].iloc[0] == pytest.approx(raw["close"].iloc[0] / 2.0)
    corrected = split.copy()
    corrected["ratio"] = 3.0
    later = datetime(2024, 5, 1, tzinfo=UTC)
    assert s.ingest_actions(corrected, fetched_at=later) == 1
    before_fix = s.get_bars(["AAA"], T0, FAR, "1d", as_of_timestamp=later - timedelta(days=1), adjustment="splits")
    after_fix = s.get_bars(["AAA"], T0, FAR, "1d", as_of_timestamp=FAR, adjustment="splits")
    assert before_fix["close"].iloc[0] == pytest.approx(raw["close"].iloc[0] / 2.0)
    assert after_fix["close"].iloc[0] == pytest.approx(raw["close"].iloc[0] / 3.0)


def test_symbols_with_special_characters_round_trip(tmp_path: Path) -> None:
    """R1-05: BTC/USDT and BTC_USDT are different instruments and both read back."""
    s = store(tmp_path)
    s.write_bars(bars(symbol="BTC/USDT", seed=1))
    s.write_bars(bars(symbol="BTC_USDT", seed=2))
    s.write_bars(bars(symbol="^GSPC", seed=3))
    for sym in ("BTC/USDT", "BTC_USDT", "^GSPC"):
        out = s.get_bars([sym], T0, FAR, "1d", as_of_timestamp=FAR)
        assert len(out) == 5 and set(out["symbol"]) == {sym}


def test_total_return_uses_full_history_and_start_filter_is_applied_last(tmp_path: Path) -> None:
    """R1-19: the adjusted value of a bar does not depend on the query window."""
    s = store(tmp_path)
    frame = gbm(10, seed=12, start="2024-06-03")
    s.write_bars(to_bar_records(frame, "DIV"))
    ex = frame.index[5].normalize()
    s.write_actions(
        pd.DataFrame(
            {
                "symbol": ["DIV"],
                "action": ["dividend"],
                "ex_date": [ex],
                "ratio": [0.0],
                "amount": [1.0],
                "announced_at": [ex],
                "knowledge_ts": [ex],
                "source": ["t"],
            }
        )
    )
    full = s.get_bars(["DIV"], T0, FAR, "1d", as_of_timestamp=FAR, adjustment=Adjustment.TOTAL_RETURN)
    window_start = full["bar_start"].iloc[2].to_pydatetime()
    part = s.get_bars(["DIV"], window_start, FAR, "1d", as_of_timestamp=FAR, adjustment=Adjustment.TOTAL_RETURN)
    assert part["close"].tolist() == pytest.approx(full["close"].iloc[2:].tolist())


def test_revision_that_moves_bar_start_cannot_resurrect_the_old_row(tmp_path: Path) -> None:
    s = store(tmp_path)
    b = bars()
    s.write_bars(b)
    moved = b.iloc[[2]].copy()
    moved["bar_start"] = moved["bar_start"] - timedelta(days=2)
    moved["knowledge_ts"] = moved["bar_end"] + timedelta(days=1)
    moved["revision"] = 1
    s.write_bars(moved)
    window = s.get_bars(["AAA"], b["bar_start"].iloc[1].to_pydatetime(), FAR, "1d", as_of_timestamp=FAR)
    assert (window["revision"] == 0).sum() == 3 and b["bar_end"].iloc[2] not in set(window["bar_end"])


# ---------------------------------------------------------------- Phase 1 review, round 2
def _split(symbol: str, ex: str, ratio: float = 2.0) -> pd.DataFrame:
    ts = pd.Timestamp(ex, tz="UTC")
    return pd.DataFrame(
        {
            "symbol": [symbol],
            "action": ["split"],
            "ex_date": [ts],
            "ratio": [ratio],
            "amount": [0.0],
            "announced_at": [ts],
            "knowledge_ts": [ts],
            "source": ["test"],
            "revision": [0],
        }
    )


def test_corrected_ex_date_replaces_the_old_action(tmp_path: Path) -> None:
    """R2-05: a vendor moving an ex-date from D to D+1 must leave ONE split applied, never two."""
    s = store(tmp_path)
    frame = gbm(40, seed=11, start="2024-01-02")
    s.write_bars(to_bar_records(frame, "AAA"))
    cover = {"split": (T0, datetime(2024, 2, 1, tzinfo=UTC))}
    s.ingest_actions(_split("AAA", "2024-01-22"), fetched_at=datetime(2024, 2, 1, tzinfo=UTC), coverage=cover)
    cover2 = {"split": (T0, datetime(2024, 3, 1, tzinfo=UTC))}
    s.ingest_actions(_split("AAA", "2024-01-23"), fetched_at=datetime(2024, 3, 1, tzinfo=UTC), coverage=cover2)
    raw = s.get_bars(["AAA"], T0, FAR, "1d", as_of_timestamp=FAR)
    adj = s.get_bars(["AAA"], T0, FAR, "1d", as_of_timestamp=FAR, adjustment=Adjustment.SPLITS)
    assert raw["close"].iloc[0] / adj["close"].iloc[0] == pytest.approx(2.0)
    actions = s.get_actions(["AAA"], as_of_timestamp=FAR)
    assert actions["ex_date"].tolist() == [pd.Timestamp("2024-01-23", tz="UTC")]
    # Between the two fetches only the original action was known; the correction is known from its fetch.
    mid = s.get_actions(["AAA"], as_of_timestamp=datetime(2024, 2, 15, tzinfo=UTC))
    assert mid["ex_date"].tolist() == [pd.Timestamp("2024-01-22", tz="UTC")]


def test_removed_action_is_tombstoned_from_its_fetch(tmp_path: Path) -> None:
    s = store(tmp_path)
    cover = {"split": (T0, datetime(2024, 2, 1, tzinfo=UTC))}
    s.ingest_actions(_split("AAA", "2024-01-22"), fetched_at=datetime(2024, 2, 1, tzinfo=UTC), coverage=cover)
    removal = datetime(2024, 3, 1, tzinfo=UTC)
    empty = _split("AAA", "2024-01-22").iloc[:0]
    assert s.ingest_actions(empty, fetched_at=removal, symbols=["AAA"], coverage={"split": (T0, removal)}) == 1
    assert s.get_actions(["AAA"], as_of_timestamp=removal - timedelta(days=1))["ratio"].tolist() == [2.0]
    assert s.get_actions(["AAA"], as_of_timestamp=FAR).empty
    # Without declared coverage a fetch is not authoritative, so nothing is removed.
    s2 = PITStore(Lake(tmp_path / "lake2"))
    s2.ingest_actions(_split("BBB", "2024-01-22"), fetched_at=datetime(2024, 2, 1, tzinfo=UTC))
    assert s2.ingest_actions(empty, fetched_at=removal, symbols=["BBB"]) == 0
    assert len(s2.get_actions(["BBB"], as_of_timestamp=FAR)) == 1


def test_total_return_does_not_depend_on_end(tmp_path: Path) -> None:
    """R2-06: a dividend after `end` uses the close before its ex-date, not the last bar of the window."""
    s = store(tmp_path)
    frame = gbm(20, seed=3, start="2024-01-02")
    recs = to_bar_records(frame, "AAA")
    s.write_bars(recs)
    ex = recs["bar_end"].iloc[15]
    div = pd.DataFrame(
        {
            "symbol": ["AAA"],
            "action": ["dividend"],
            "ex_date": [ex],
            "ratio": [0.0],
            "amount": [1.5],
            "announced_at": [ex],
            "knowledge_ts": [ex],
            "source": ["test"],
            "revision": [0],
        }
    )
    s.write_actions(div)
    full = s.get_bars(["AAA"], T0, FAR, "1d", as_of_timestamp=FAR, adjustment="total_return")
    cut = recs["bar_end"].iloc[12].to_pydatetime() + timedelta(hours=1)
    short = s.get_bars(["AAA"], T0, cut, "1d", as_of_timestamp=FAR, adjustment="total_return")
    assert len(short) == 13
    assert short["close"].tolist() == pytest.approx(full["close"].iloc[:13].tolist(), rel=1e-12)


def test_write_bars_rejects_a_forming_one_minute_candle(tmp_path: Path) -> None:
    """R2-11: the clock-skew allowance is shorter than any bar."""
    now = datetime(2024, 1, 2, 12, 0, 30, tzinfo=UTC)
    s = PITStore(Lake(tmp_path / "lake"), clock=SimClock(now))
    end = pd.Timestamp("2024-01-02 12:01", tz="UTC")
    bar = pd.DataFrame(
        {
            "symbol": ["AAA"],
            "timeframe": ["1m"],
            "bar_start": [end - pd.Timedelta(minutes=1)],
            "bar_end": [end],
            "open": [1.0],
            "high": [1.0],
            "low": [1.0],
            "close": [1.0],
            "volume": [1.0],
            "knowledge_ts": [end],
            "source": ["t"],
            "revision": [0],
        }
    )
    with pytest.raises(PointInTimeError, match="future"):
        s.write_bars(bar)


def test_revision_is_stamped_with_the_response_time(tmp_path: Path) -> None:
    """R2-13: the forming-candle filter uses the request time, revisions the response time."""
    s = store(tmp_path)
    b = bars()
    s.ingest_bars(b, fetched_at=datetime(2024, 4, 1, tzinfo=UTC))
    revised = b.copy()
    revised["close"] = revised["close"] * 1.01
    revised["high"] = revised[["high", "close"]].max(axis=1)
    sent, arrived = datetime(2024, 5, 1, 12, tzinfo=UTC), datetime(2024, 5, 1, 12, 5, tzinfo=UTC)
    assert s.ingest_bars(revised, fetched_at=arrived, requested_at=sent) == 5
    got = s.get_bars(["AAA"], T0, FAR, "1d", as_of_timestamp=FAR)
    assert (got["knowledge_ts"] == pd.Timestamp(arrived)).all()
    with pytest.raises(ValueError, match="requested_at"):
        s.ingest_bars(b, fetched_at=sent, requested_at=arrived)


def _conflicting_writer(root: str, factor: float, barrier: object) -> str:
    import pandas as pd_

    from quantradar.core.storage import Lake as Lake_
    from quantradar.data_hub.pit_store import PITStore as Store
    from quantradar.data_hub.synthetic import gbm as gbm_
    from quantradar.data_hub.synthetic import to_bar_records as recs_

    b = recs_(gbm_(5, seed=1, start="2024-03-04"), "AAA")
    for col in ("open", "high", "low", "close"):
        b[col] = b[col] * factor
    barrier.wait()  # type: ignore[attr-defined]
    try:
        Store(Lake_(root)).write_bars(b)
        return "ok"
    except Exception as exc:  # the loser must see the conflict
        return type(exc).__name__ + str(len(pd_.DataFrame()))


def test_concurrent_conflicting_writers_cannot_both_win(tmp_path: Path) -> None:
    """R2-12: check-and-write is atomic across processes."""
    import multiprocessing as mp

    ctx = mp.get_context("spawn")
    barrier = ctx.Manager().Barrier(2)
    with ctx.Pool(2) as pool:
        results = pool.starmap(
            _conflicting_writer, [(str(tmp_path / "lake"), 1.0, barrier), (str(tmp_path / "lake"), 2.0, barrier)]
        )
    assert sorted(results) == ["PointInTimeError0", "ok"]
    s = store(tmp_path)
    assert len(s._stored_bars(bars())) == 5


# ---------------------------------------------------------------- Phase 1 review, round 3
def test_ex_date_moved_past_the_previous_fetch_is_one_correction(tmp_path: Path) -> None:
    """R3-03: a split listed at 01-09 by a fetch at 01-09 12:00, then moved to 01-10 by a fetch at 01-11 12:00,
    is never applied twice: between the fetches only the original was known."""
    s = store(tmp_path)
    first, second = datetime(2024, 1, 9, 12, tzinfo=UTC), datetime(2024, 1, 11, 12, tzinfo=UTC)
    s.ingest_actions(_split("AAA", "2024-01-09"), fetched_at=first, coverage={"split": (T0, first)})
    s.ingest_actions(_split("AAA", "2024-01-10"), fetched_at=second, coverage={"split": (T0, second)})
    for as_of, expected in (
        (datetime(2024, 1, 9, 13, tzinfo=UTC), ["2024-01-09"]),
        (datetime(2024, 1, 10, 12, tzinfo=UTC), ["2024-01-09"]),  # was both: a 4x adjustment
        (datetime(2024, 1, 11, 13, tzinfo=UTC), ["2024-01-10"]),
    ):
        live = s.get_actions(["AAA"], as_of_timestamp=as_of)
        assert [str(d.date()) for d in live["ex_date"]] == expected, as_of


def test_identical_refreshes_do_not_grow_the_coverage(tmp_path: Path) -> None:
    """R3-05: re-ingesting the same history adds no coverage files, and coverage is compacted over time."""
    s = store(tmp_path)
    cover_dir = tmp_path / "lake" / "corporate_action_coverage"
    fetched = datetime(2024, 2, 1, tzinfo=UTC)
    for _ in range(5):
        s.ingest_actions(_split("AAA", "2024-01-22"), fetched_at=fetched, coverage={"split": (T0, fetched)})
    assert len(list(cover_dir.rglob("*.parquet"))) == 1
    for day in range(2, 30):  # a daily refresh extends the covered range each time
        at = datetime(2024, 2, day, tzinfo=UTC)
        s.ingest_actions(_split("AAA", "2024-01-22"), fetched_at=at, coverage={"split": (T0, at)})
    assert len(list(cover_dir.rglob("*.parquet"))) < 8
    cov = s._coverage(["AAA"])  # every date keeps the earliest fetch that covered it
    jan = cov[
        (cov["cover_from"] <= pd.Timestamp("2024-01-22", tz="UTC"))
        & (cov["cover_to"] >= pd.Timestamp("2024-01-22", tz="UTC"))
    ]
    assert jan["fetched_at"].tolist() == [pd.Timestamp(fetched)]
    # a split first seen inside an old range is still "late": known from its fetch, not its ex-date
    late = datetime(2024, 3, 5, tzinfo=UTC)
    s.ingest_actions(
        pd.concat([_split("AAA", "2024-01-22"), _split("AAA", "2024-01-15", 3.0)]),
        fetched_at=late,
        coverage={"split": (T0, late)},
    )
    early = s.get_actions(["AAA"], as_of_timestamp=datetime(2024, 3, 1, tzinfo=UTC))
    assert sorted(early["ratio"].tolist()) == [2.0]


def _dividend(symbol: str, ex: str, amount: float) -> pd.DataFrame:
    frame = _split(symbol, ex, 1.0)
    frame["action"] = "dividend"
    frame["amount"] = amount
    return frame


def test_an_unrelated_action_is_not_paired_with_a_removal(tmp_path: Path) -> None:
    """R4-09: only an action that looks like the removed one moved (an ex-date within a few sessions, or the same
    amount) is a correction known from the fetch; a new dividend a month later keeps its own knowledge time."""
    s = store(tmp_path)
    first, second = datetime(2024, 1, 6, tzinfo=UTC), datetime(2024, 2, 10, tzinfo=UTC)
    s.ingest_actions(_dividend("AAA", "2024-01-05", 0.25), fetched_at=first, coverage={"dividend": (T0, first)})
    s.ingest_actions(_dividend("AAA", "2024-02-05", 0.30), fetched_at=second, coverage={"dividend": (T0, second)})
    live = s.get_actions(["AAA"], as_of_timestamp=datetime(2024, 2, 7, tzinfo=UTC))
    assert [str(d.date()) for d in live["ex_date"]] == ["2024-01-05", "2024-02-05"]
    # the same amount a few days off is the removed dividend moved: known from the fetch only
    s2 = store(tmp_path / "moved")
    s2.ingest_actions(_dividend("AAA", "2024-01-05", 0.25), fetched_at=first, coverage={"dividend": (T0, first)})
    s2.ingest_actions(_dividend("AAA", "2024-01-08", 0.25), fetched_at=second, coverage={"dividend": (T0, second)})
    live = s2.get_actions(["AAA"], as_of_timestamp=datetime(2024, 2, 7, tzinfo=UTC))
    assert [str(d.date()) for d in live["ex_date"]] == ["2024-01-05"]
