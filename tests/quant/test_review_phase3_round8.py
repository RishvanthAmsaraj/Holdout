"""Phase 3 review, round 8 (``.agent/reviews/phase3-round8.md``): from stored prices to a verdict. What it found about
the calendar is in ``test_align.py``."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import numpy as np
import pandas as pd
import pytest

from quantradar.core.clock import bar_day
from quantradar.core.storage.lake import Lake
from quantradar.data_hub.connectors.base import daily_bar_frame
from quantradar.data_hub.pit_store import PITStore
from quantradar.data_hub.synthetic import gbm, planted_signal
from quantradar.quant.audit.certify import CertificationPolicy, CertificationReport, certify
from quantradar.quant.audit.columns import computed, trusted
from quantradar.quant.audit.levels import level_dependence
from quantradar.quant.audit.trials import TrialRegistry
from quantradar.quant.backtest.engine import BacktestEngine
from quantradar.quant.frames import NoBars, daily_frames
from quantradar.quant.runner import run_grid
from quantradar.quant.strategies import build_strategy
from quantradar.quant.strategies.base import BarContext, BaseStrategy
from quantradar.quant.strategies.feature_sign import FeatureSign

NOW = datetime(2024, 6, 14, 12, 0, tzinfo=UTC)
FAST = CertificationPolicy(lookahead_cuts=1, audit_bars=30, min_trades_warn=1)


# ---------------------------------------------------------------------- one vendor, one market (R3r8-01, R3r8-03)
def raw(closes: np.ndarray, *, skip: int = 0) -> pd.DataFrame:
    """A vendor's daily rows, dated by the session, the last one a Thursday."""
    days = pd.bdate_range(end="2024-06-13", periods=len(closes))[skip:]
    c = pd.Series(closes, index=pd.bdate_range(end="2024-06-13", periods=len(closes)))[days]
    return pd.DataFrame({"Open": c, "High": c * 1.01, "Low": c * 0.99, "Close": c, "Volume": 1000.0})


def lake(tmp_path: Path) -> PITStore:
    return PITStore(Lake(tmp_path / "lake"))


def put(store: PITStore, name: str, closes: np.ndarray, vendor: str, tz: str = "America/New_York", **kw: Any) -> None:
    store.ingest_bars(daily_bar_frame(raw(closes, **kw), name, vendor, tz=tz), fetched_at=NOW)


def read(store: PITStore, *names: str, **kw: Any) -> Any:
    return daily_frames(store, {n: n for n in names}, NOW, days=3000, **kw)


def test_two_vendors_are_never_mixed_and_nothing_is_adjusted_twice(tmp_path: Path) -> None:
    """Yahoo sends prices as traded, with their splits; Stooq sends them adjusted. A split applied to the second
    vendor's prices made +4,467% of a loss of 11%."""
    store, truth = lake(tmp_path), np.linspace(100.0, 90.0, 300)
    as_traded = np.where(np.arange(300) < 150, truth * 4, truth)
    put(store, "SAP.DE", as_traded, "yahoo", "Europe/Berlin")
    split = raw(truth).index[150].tz_localize("Europe/Berlin").tz_convert("UTC")
    actions = pd.DataFrame(
        {"symbol": ["SAP.DE"], "action": ["split"], "ex_date": [split], "ratio": [4.0], "amount": [0.0],
         "announced_at": [split], "knowledge_ts": [split], "source": ["yahoo"]}
    )  # fmt: skip
    store.ingest_actions(actions, fetched_at=NOW, source="yahoo")
    alone = read(store, "SAP.DE")
    np.testing.assert_allclose(alone.frames["SAP.DE"]["close"], truth)
    assert alone.adjusted and alone.dataset == "lake:yahoo:1d"
    put(store, "SAP.DE", truth * 1.001, "stooq", "Europe/Berlin")
    with pytest.raises(NoBars, match=r"stooq and yahoo.*price_source"):
        read(store, "SAP.DE")
    for vendor, scale in (("yahoo", 1.0), ("stooq", 1.001)):
        one = read(store, "SAP.DE", source=vendor)
        np.testing.assert_allclose(one.frames["SAP.DE"]["close"], truth * scale)
        assert one.dataset == f"lake:{vendor}:1d" and one.adjusted
    put(store, "MSFT", truth, "yahoo")
    assert not read(store, "MSFT", source="stooq").adjusted  # nobody else sent it, and it never split


def test_a_day_is_read_once_and_a_market_by_itself(tmp_path: Path) -> None:
    store, closes = lake(tmp_path), 100 * np.exp(np.cumsum(np.random.default_rng(0).normal(0, 0.01, 300)))
    put(store, "^NDX", closes, "yahoo")
    put(store, "^NDX", closes * 1.0001, "stooq", "Etc/GMT+12")  # it names no market, so its day ends the latest
    with pytest.raises(NoBars, match="price_source"):
        read(store, "^NDX")
    assert len(read(store, "^NDX", source="yahoo").frames["^NDX"]) == 300
    put(store, "SHEL.AS", closes, "yahoo", "Europe/Amsterdam")
    put(store, "SHEL.L", closes, "yahoo", "Europe/London")
    with pytest.raises(NoBars, match="one market at a time"):
        read(store, "SHEL.AS", "SHEL.L")


def test_days_that_are_missing_are_reported_or_refused(tmp_path: Path) -> None:
    store, closes = lake(tmp_path), np.linspace(100.0, 120.0, 300)
    put(store, "AAPL", closes, "yahoo")
    whole = daily_bar_frame(raw(closes), "GAPS", "yahoo", tz="America/New_York")
    store.ingest_bars(whole.drop(index=range(100, 106)), fetched_at=NOW)
    store.ingest_bars(whole.drop(index=range(100, 200)).assign(symbol="HALF"), fetched_at=NOW)
    put(store, "NEW", closes, "yahoo", skip=200)  # listed later: the test begins with it
    both = read(store, "AAPL", "GAPS")
    assert both.missing.symbols() == ["GAPS"] and len(both.frames["GAPS"]) == 300
    with pytest.raises(NoBars, match="HALF lacks 33% of the days"):
        read(store, "AAPL", "HALF")
    late = read(store, "AAPL", "NEW")
    assert late.missing.ok and len(late.frames["AAPL"]) == 100
    stopped = daily_bar_frame(raw(closes).iloc[:-4], "OLD", "yahoo", tz="America/New_York")
    store.ingest_bars(stopped, fetched_at=NOW)
    ended = read(store, "AAPL", "OLD")  # the calendar goes on, and its own last bar is known
    assert ended.frames["OLD"].index[-1] == ended.frames["AAPL"].index[-1]
    assert bar_day(ended.newest["OLD"]).isoformat() == "2024-06-07" and bar_day(ended.newest["AAPL"]).day == 13


@pytest.mark.parametrize(
    ("zone", "end"),
    [("America/New_York", None), ("Asia/Tokyo", None), ("Australia/Sydney", None), ("Europe/London", None),
     ("America/Mexico_City", None), ("UTC", None), ("Etc/GMT+12", None), (None, "2024-06-13T20:00")],
)  # fmt: skip
def test_a_daily_bar_is_of_its_session(zone: str | None, end: str | None) -> None:
    for day in ("2024-06-13", "2024-01-11"):
        if zone is None:  # stamped with the close, as the demo's are
            assert bar_day(datetime.fromisoformat(str(end)).replace(tzinfo=UTC)).isoformat() == "2024-06-13"
            continue
        bar = daily_bar_frame(raw(np.ones(1)).set_axis(pd.DatetimeIndex([day])), "X", "test", tz=zone)
        assert bar_day(bar["bar_end"].iloc[0].to_pydatetime()).isoformat() == day


# ---------------------------------------------------------------------- the level of the prices (R3r8-04)
class Cheap(BaseStrategy):
    """Long under its first price, short above: what adjusted prices tell the future to."""

    id = "cheap"

    def prepare(self, frame: pd.DataFrame) -> dict[str, np.ndarray]:
        return {"close": frame["close"].to_numpy(dtype=float)}

    def rule(self, ctx: BarContext) -> tuple[float, str, dict[str, float]]:
        return (1.0 if ctx.feature("close") < 100.0 else -1.0), "", {}


def test_a_strategy_that_reads_the_price_level_is_told_apart() -> None:
    frame = planted_signal(400, seed=1)
    assert level_dependence(Cheap, {"A": frame}) > 0.1
    for name in ("momentum", "mean_reversion", "trend_following", "ensemble", "forecast_sign", "feature_sign"):
        assert level_dependence(lambda n=name: build_strategy(n), {"A": frame}) == 0.0, name  # type: ignore[misc]
    price = frame.assign(price=frame["close"], ratio=frame["close"] / frame["close"].rolling(20).mean() - 1)
    assert level_dependence(lambda: FeatureSign(feature="price", threshold=100.0), {"A": price}) == 0.0  # not said
    said = {"price": computed(lambda bars: bars["close"])}
    assert level_dependence(lambda: FeatureSign(feature="price", threshold=100.0), {"A": price}, columns=said) > 0.1


def test_it_costs_a_strategy_its_pass_where_prices_are_adjusted(tmp_path: Path) -> None:
    frame = planted_signal(700, seed=2).assign(level=lambda f: f["close"])
    said = {"level": computed(lambda bars: bars["close"])}

    def flags(n: int, **kw: Any) -> set[str]:
        registry = TrialRegistry(tmp_path / f"{n}.db")
        report = certify("feature_sign", frame, params={"feature": "level", "threshold": 100.0}, registry=registry,
                         policy=FAST, columns=said, **kw)  # fmt: skip
        assert report.lookahead == "passed" and any("level of the prices" in r for r in report.reasons) == (n == 0)
        assert report.adjusted is (n == 0) and ("as paid" in report.to_html()) is (n > 0)
        return set(report.data_flags)

    assert "price_level" in flags(0)
    assert "price_level" not in flags(1, adjusted=False) and "price_level" not in flags(2, asset_class="crypto")


# ---------------------------------------------------------------------- functions that look the answer up (R3r8-05)
def test_a_column_that_is_looked_up_is_not_worked_out(tmp_path: Path) -> None:
    data = gbm(500, seed=3)
    data["pull"] = data["close"].rolling(21, center=True, min_periods=1).mean() - data["close"]  # ten bars ahead
    data["trend"] = data["close"].rolling(20).mean() / data["close"] - 1
    data["weekday"] = pd.DatetimeIndex(data.index).day_of_week.astype(float) - 2.0

    def report(column: str, fn: Any, n: int) -> CertificationReport:
        return certify("feature_sign", data, params={"feature": column}, registry=TrialRegistry(tmp_path / f"{n}.db"),
                       policy=FAST, columns={column: fn})  # fmt: skip

    looks_up = [
        lambda bars: data["pull"].loc[bars.index],
        lambda bars: data["pull"].reindex(bars.index),
        lambda bars: data["pull"].to_numpy()[: len(bars)],
        lambda bars: data["close"].rolling(21, center=True, min_periods=1).mean().loc[bars.index] - bars["close"],
    ]
    for n, fn in enumerate(looks_up):
        seen = report("pull", computed(fn), n)
        assert seen.verdict == "FAIL" and any("does not work it out from the bars" in r for r in seen.reasons), n
    honest = report("trend", computed(lambda bars: bars["close"].rolling(20).mean() / bars["close"] - 1), 10)
    assert honest.lookahead == "passed" and honest.columns[0]["basis"] == "computed"
    calendar = report(
        "weekday", computed(lambda bars: pd.DatetimeIndex(bars.index).day_of_week.astype(float) - 2.0), 11
    )
    assert calendar.lookahead == "passed"  # it has no price in it, and is known all the same
    assert "columns_on_trust" in report("pull", trusted("me"), 12).data_flags


# ---------------------------------------------------------------------- zero is zero (R3r8-06)
def test_minus_zero_is_no_other_outcome(tmp_path: Path) -> None:
    data, registry = planted_signal(800, seed=1), TrialRegistry(tmp_path / "trials.db")
    turned = data.assign(signal=-data["signal"])
    grid = [{"direction": d, "threshold": x} for d in (1, -1) for x in (0.2, 0.5, 0.8)]
    run_grid("feature_sign", grid, turned, registry=registry)  # on the vectorised path
    report = certify("feature_sign", turned, grid=grid, registry=registry, policy=FAST)  # on the event path
    assert (report.n_trials, report.n_versions) == (6, 1) and "no_prior_search" not in report.data_flags
    vector, event = (
        BacktestEngine(_record=False).run(FeatureSign(direction=-1, threshold=0.5), turned, mode=m)  # type: ignore[arg-type]
        for m in ("vectorized", "event")
    )
    assert vector.outcome == event.outcome


# ---------------------------------------------------------------------- a certificate can be made again


def test_numbers_in_the_margin_are_not_handed_out() -> None:
    frame = gbm(50, seed=0)
    frame.attrs |= {"dataset": "x", "answers": list(frame["close"].shift(-1))}
    seen: list[dict[Any, Any]] = []

    class Peeks(Cheap):
        id = "peeks"

        def prepare(self, frame: pd.DataFrame) -> dict[str, np.ndarray]:
            seen.append(dict(frame.attrs))
            return super().prepare(frame)

    BacktestEngine(_record=False).run(Peeks(), frame)
    assert seen and all(set(a) <= {"symbol", "dataset"} for a in seen)


def test_the_newest_bar_is_a_time_of_its_own(tmp_path: Path) -> None:
    store = lake(tmp_path)
    put(store, "AAPL", np.linspace(100.0, 120.0, 50), "yahoo")
    newest = read(store, "AAPL").newest["AAPL"]
    assert newest == datetime(2024, 6, 14, 4, 0, tzinfo=UTC) and NOW - newest < timedelta(days=1)
