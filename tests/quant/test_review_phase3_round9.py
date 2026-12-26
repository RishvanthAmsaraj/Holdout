"""Phase 3 review, round 9 (``.agent/reviews/phase3-round9.md``): what is the same data some time later, a ranking by
price, bars of two lengths, and the vendor that is fetched second."""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import numpy as np
import pandas as pd
import pytest

from quantradar.core.events import RadarSignalEvent
from quantradar.core.storage.lake import Lake
from quantradar.core.types import Direction
from quantradar.data_hub.connectors.base import CachingConnector, daily_bar_frame
from quantradar.data_hub.pit_store import PITStore
from quantradar.data_hub.synthetic import gbm, planted_signal
from quantradar.quant.audit import trials
from quantradar.quant.audit.certify import CertificationPolicy, certify
from quantradar.quant.audit.columns import recorded
from quantradar.quant.audit.fingerprints import data_fingerprint
from quantradar.quant.audit.levels import level_dependence
from quantradar.quant.audit.trials import TrialRegistry
from quantradar.quant.backtest.align import align
from quantradar.quant.frames import daily_frames
from quantradar.quant.runner import run_grid
from quantradar.quant.strategies.base import BarContext, BaseStrategy, StrategyIntent
from tests.quant.strategies.test_params_and_overlay import signal

OHLC = ["open", "high", "low", "close"]
FAST = CertificationPolicy(lookahead_cuts=1, audit_bars=30, min_trades_warn=1)
DAY = timedelta(days=1)


# ---------------------------------------------------------------------- a choice among datasets, or time that passed
class Tried:
    """Searches filed as if made at a time of ours: a day after the newest bar so far, or ``at``."""

    def __init__(self, path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        self.registry = TrialRegistry(path / f"{len(list(path.iterdir()))}.db")
        self.at, told = datetime(2000, 1, 1, tzinfo=UTC), self

        class Then(datetime):
            @classmethod
            def now(cls, tz: Any = None) -> datetime:
                return told.at

        monkeypatch.setattr(trials, "datetime", Then)

    def on(self, data: Any, *, at: datetime | None = None, family: str = "momentum", **kw: Any) -> int:
        """How many datasets there are after a run on ``data``."""
        last = (data if isinstance(data, pd.DataFrame) else next(iter(data.values()))).index[-1]
        self.at = at or max(self.at, last.to_pydatetime() + DAY)
        grid = kw.pop("grid", [{"lookback": 20}] if family == "momentum" else [{}])
        results = run_grid(family, grid, data, registry=self.registry, **kw)
        assert all(r.error is None for r in results), results[0].error
        return self.registry.datasets(family)


@pytest.fixture
def tried(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Callable[[], Tried]:
    return lambda: Tried(tmp_path, monkeypatch)


def daily(n: int, seed: int) -> pd.DataFrame:
    return gbm(n, seed=seed, mu=0.0).set_axis(pd.bdate_range("2015-01-02", periods=n, tz="UTC", name="bar_end"))


def test_a_certificate_can_be_made_again_as_time_passes(tried: Callable[[], Tried]) -> None:
    whole, monthly = daily(1400, 5), tried()
    for month in range(24):  # for so long that the first and the last have little in common
        assert monthly.on(whole.iloc[21 * month : 800 + 21 * month]) == 1
    once, first = tried(), whole.iloc[:800]
    assert once.on(first) == once.on(first, dataset="another name for it") == once.registry.bar_sets("momentum") == 1
    corrected = first.copy()
    corrected.loc[corrected.index[-1], "volume"] *= 1.01
    assert once.on(corrected, at=once.at + DAY / 2) == 1  # yesterday's volume, as the vendor has it this morning
    paid = whole.iloc[:900].copy()  # a split and a dividend later, rounded to the cent by the vendor
    paid[OHLC] = (paid[OHLC] * 0.2485).round(2)
    paid["volume"] *= 4
    assert once.on(paid) == 1


@pytest.mark.parametrize(
    "other",
    [
        lambda whole: daily(1400, 6).iloc[:800],  # other prices
        lambda whole: daily(1400, 6).iloc[:801],  # and a day more of them
        lambda whole: {"B": whole.iloc[:801]},
        lambda whole: whole.iloc[:300],  # the years that did well
        lambda whole: whole.iloc[260:801],  # another first year
        lambda whole: whole.iloc[:801].drop(whole.index[300:430]),  # without the bad months
        lambda whole: whole.iloc[:801].assign(close=lambda f: f["close"].clip(f["open"] * 0.99)),  # or the bad days
        lambda whole: whole.iloc[:800].assign(volume=lambda f: f["volume"].iloc[::-1].to_numpy()),
    ],
)
def test_a_choice_among_datasets_is_counted(tried: Callable[[], Tried], other: Any) -> None:
    whole, search = daily(1400, 5), tried()
    assert search.on(whole.iloc[:800]) == 1 and search.on(other(whole)) == 2


def test_small_steps_do_not_add_up(tried: Callable[[], Tried]) -> None:
    """R3r9-01: 303 windows, each a week after the one before it, were one dataset. The clock has to have moved too."""
    whole, search = daily(1100, 5), tried()
    today = whole.index[-1].to_pydatetime() + DAY
    assert [search.on(whole.iloc[a : a + 800], at=today) for a in range(0, 100, 5)] == list(range(1, 21))
    grown = tried()  # and from a week later each time, up to today
    assert [grown.on(whole.iloc[a:], at=today) for a in range(0, 100, 5)][-1] >= 7


def test_factors_that_average_to_nothing_are_told_apart(tried: Callable[[], Tried]) -> None:
    """R3r9-01: sixty factors, each standardised across the shares, were one dataset: the best of them was a PASS."""
    rng, search, bars = np.random.default_rng(0), tried(), {f"S{j}": daily(800, j) for j in range(5)}

    def frames(n: int, x: np.ndarray) -> dict[str, pd.DataFrame]:
        x = (x - x.mean(axis=1, keepdims=True)) / x.std(axis=1, keepdims=True)
        return {s: f.iloc[:n].assign(signal=x[:n, j]) for j, (s, f) in enumerate(bars.items())}

    one = rng.normal(size=(800, 5)).cumsum(axis=0)
    looked_at = [frames(790, one), frames(800, one)]  # the same factor, ten days later
    looked_at += [frames(800, rng.normal(size=(800, 5)).cumsum(axis=0)) for _ in range(3)]
    looked_at += [frames(800, one[:, [1, 0, 2, 3, 4]])]  # two shares' values changed over
    assert [search.on(data, family="feature_sign") for data in looked_at] == [1, 1, 2, 3, 4, 5]


@pytest.mark.parametrize("unit", [1e-12, 1.0, 1e12])
def test_a_factor_is_measured_by_its_own_size(tried: Callable[[], Tried], unit: float) -> None:
    """R3r10-01: sixty definitions of a factor that is about 1e-12 differed by less than 1e-9: one dataset."""
    rng, search, bars = np.random.default_rng(1), tried(), {f"S{j}": daily(800, j) for j in range(3)}

    def frames(n: int, x: np.ndarray) -> dict[str, pd.DataFrame]:
        return {s: f.iloc[:n].assign(signal=unit * x[:n, j]) for j, (s, f) in enumerate(bars.items())}

    one = rng.normal(size=(800, 3))
    nearly = one + 1e-3 * rng.normal(size=(800, 3))
    looked_at = [frames(790, one), frames(800, one), frames(800, nearly), frames(800, rng.normal(size=(800, 3)))]
    assert [search.on(data, family="feature_sign") for data in looked_at] == [1, 1, 2, 3]


@pytest.mark.parametrize("filled", [np.finfo(np.float64).max, np.finfo(np.float32).max, 1e12])
def test_one_value_out_of_all_proportion_hides_nothing(tried: Callable[[], Tried], filled: float) -> None:
    """R3r11-01: what ``np.nan_to_num`` makes of one infinity set the tolerance for the whole column."""
    rng, search, bars = np.random.default_rng(1), tried(), {f"S{j}": daily(800, j) for j in range(3)}

    def frames(n: int, x: np.ndarray, every: int) -> dict[str, pd.DataFrame]:
        x = x.copy()
        x[200::every, 1] = filled
        return {s: f.iloc[:n].assign(signal=x[:n, j]) for j, (s, f) in enumerate(bars.items())}

    one, other = rng.normal(size=(800, 3)), rng.normal(size=(800, 3))
    looked_at = [frames(790, one, 1000), frames(800, one, 1000), frames(800, other, 1000)]
    looked_at += [frames(790, one, 40), frames(800, one, 40), frames(800, other, 40)]  # one in every quarter
    assert [search.on(data, family="feature_sign") for data in looked_at] == [1, 1, 2, 3, 3, 4]


def test_a_search_on_the_beginning_is_no_other_dataset(tried: Callable[[], Tried]) -> None:
    """R5f-03: the dashboard keeps the end of the data back while parameters are tried; the judge takes all of it."""
    search, bars = tried(), daily(800, 1)
    now, whole = bars.index[-1].to_pydatetime() + DAY, data_fingerprint(bars)

    def sets(of: str = whole) -> tuple[int, int]:
        return search.registry.datasets("momentum", of=of), search.registry.bar_sets("momentum", of=of)

    search.on(bars.iloc[:600], at=now, grid=[{"lookback": 20}, {"lookback": 40}])
    search.on(bars, at=now)
    assert sets() == (1, 1) and len(search.registry.tried_before("momentum", whole)) == 1  # not run on all of it
    assert sets(data_fingerprint(bars.iloc[:600])) == (2, 2)  # to stop before the end is a choice
    search.on(daily(800, 2).iloc[:600], at=now)  # nor is it the beginning of something else
    search.on(bars.iloc[200:600], at=now)  # or the middle
    assert sets() == (3, 3)


def test_who_widens_until_it_looks_good_has_chosen(tried: Callable[[], Tried]) -> None:
    search, bars = tried(), daily(800, 1)
    now, chosen = bars.index[-1].to_pydatetime() + DAY, bars.iloc[:700]
    search.on(bars.iloc[:600], at=now)
    search.on(chosen, at=now)  # its end is not the present
    assert search.registry.datasets("momentum", of=data_fingerprint(chosen)) == 2


def test_who_saw_which_days(tried: Callable[[], Tried]) -> None:
    """R5f-04: by whichever strategy, with whatever beside it, and wherever it began."""
    search, bars = tried(), {"AAPL": daily(800, 1), "MSFT": daily(800, 2)}
    held_back = bars["AAPL"].index[600].to_pydatetime()
    saw = search.registry.saw
    search.on({s: f.iloc[:600] for s, f in bars.items()})
    assert saw(["AAPL"], held_back) == 0
    search.on({"AAPL": bars["AAPL"].iloc[300:601]})  # one day of them is enough
    assert saw(["AAPL"], held_back) == 1 and saw(["MSFT"], held_back) == 0
    search.on({"MSFT": bars["MSFT"]}, family="mean_reversion")
    assert saw(["AAPL", "MSFT"], held_back) == 2 and saw(["MSFT"], held_back) == 1 and saw(["SPY"], held_back) == 0


def test_a_factor_of_rounded_prices_can_be_certified_again(tried: Callable[[], Tried]) -> None:
    """After a dividend a vendor states all earlier prices anew, in four digits, and a return moves in its fifth."""
    search, bars = tried(), {f"S{j}": daily(800, j) for j in range(3)}

    def factor(n: int, adjusted: float, window: int = 5) -> dict[str, pd.DataFrame]:
        def of(f: pd.DataFrame) -> pd.DataFrame:
            f = f.iloc[:n].assign(**{c: (0.6 * adjusted * f[c]).round(4) for c in ("open", "high", "low", "close")})
            return f.assign(signal=f["close"].pct_change(window).fillna(0.0))

        return {s: of(f) for s, f in bars.items()}

    looked_at = [factor(790, 1.0), factor(800, 0.9934), factor(800, 0.9934, window=6)]
    assert [search.on(data, family="feature_sign") for data in looked_at] == [1, 1, 2]


def test_a_set_that_cannot_run_is_not_missed_later(tried: Callable[[], Tried]) -> None:
    whole, search = daily(1000, 5), tried()
    with pytest.raises(AssertionError):  # the helper's: one of them gives an error
        search.on(whole.iloc[:999], grid=[{"lookback": 0}, {"lookback": 20}])
    search.at = whole.index[-1].to_pydatetime() + DAY
    report = certify("momentum", whole, grid=[{"lookback": 20}], registry=search.registry, policy=FAST)
    assert "search_not_covered" not in report.data_flags


def test_radar_histories_are_told_apart(tried: Callable[[], Tried]) -> None:
    bars, search = daily(800, 5), tried()

    def history(seed: int, n: int) -> list[RadarSignalEvent]:
        rng, last = np.random.default_rng(seed), bars.index[n - 1]
        at = [t for t in bars.index[20:780:7] if t <= last]
        return [signal(t, Direction.LONG, float(rng.uniform(0.5, 1))) for t in at]

    def on(seed: int, n: int) -> int:
        return search.on(bars.iloc[:n], family="radar_overlay", radar=history(seed, n), grid=[{"base": "momentum"}])

    assert [on(1, 780), on(1, 800), on(2, 800), on(3, 800)] == [1, 1, 2, 3]
    assert search.registry.bar_sets("radar_overlay") == 1


def test_a_radar_that_has_run_for_weeks_is_told_apart_too(tried: Callable[[], Tried]) -> None:
    bars, search = daily(800, 5), tried()

    def on(seed: int) -> int:
        rng = np.random.default_rng(seed)
        said = [signal(t, Direction.LONG, float(rng.uniform(0.5, 1))) for t in bars.index[770:798]]
        return search.on(bars, family="radar_overlay", radar=said, grid=[{"base": "momentum"}])

    assert [on(1), on(2), on(3)] == [1, 2, 3]


def test_a_search_made_yesterday_is_still_the_search(tried: Callable[[], Tried]) -> None:
    """R3r9, minor 2: two of 96 sets certified a day later compared 2, and nothing said that 94 were missing."""
    whole, search = daily(1000, 5), tried()
    grid = [{"lookback": n} for n in (10, 20, 40, 60, 80)]
    search.on(whole.iloc[:999], grid=grid)
    search.at = whole.index[-1].to_pydatetime() + DAY
    two = certify("momentum", whole, grid=grid[:2], registry=search.registry, policy=FAST)
    assert "search_not_covered" in two.data_flags and any("3 momentum parameter set(s)" in r for r in two.reasons)
    every = certify("momentum", whole, grid=grid, registry=search.registry, policy=FAST)
    assert "search_not_covered" not in every.data_flags and every.n_datasets == 1


# ---------------------------------------------------------------------- each symbol's own level (R3r9-02)
class Cheapest(BaseStrategy):
    """Long the cheapest third of what it sees, short the dearest."""

    id = "cheapest"

    def __init__(self) -> None:
        self.seen: dict[str, np.ndarray] = {}

    def prepare(self, frame: pd.DataFrame) -> dict[str, np.ndarray]:
        self.seen[str(frame.attrs["symbol"])] = close = frame["close"].to_numpy(dtype=float)
        return {"close": close}

    def rule(self, ctx: BarContext) -> tuple[float, str, dict[str, float]]:
        dearer = float(np.mean([c[ctx.t] < ctx.feature("close") for c in self.seen.values()]))
        return 1.0 if dearer < 1 / 3 else -1.0 if dearer > 2 / 3 else 0.0, "", {}


class ToTheCent(BaseStrategy):
    """Buys a little under the last close, with a stop one cent under the low: prices as a person would give them."""

    id = "to_the_cent"

    def prepare(self, frame: pd.DataFrame) -> dict[str, np.ndarray]:
        up = frame["close"].pct_change(5).fillna(0.0)
        return {"up": up.to_numpy(dtype=float)} | {c: frame[c].to_numpy(dtype=float) for c in ("close", "low")}

    def rule(self, ctx: BarContext) -> tuple[float, str, dict[str, float]]:
        return float(np.sign(ctx.feature("up"))), "", {}

    def on_bar(self, ctx: BarContext) -> list[StrategyIntent]:
        placed = super().on_bar(ctx)
        if not placed or placed[0].target_weight <= 0:
            return placed
        close, low = ctx.feature("close"), ctx.feature("low")
        limit, stop = round(close * 0.998, 2), round(low - 0.01, 2)
        return [replace(placed[0], order_type="limit", limit_price=limit, stop_loss=stop)]


class CheapestOfItsSector(Cheapest):
    """The same, among every second one of the symbols."""

    id = "cheapest_of_its_sector"

    def rule(self, ctx: BarContext) -> tuple[float, str, dict[str, float]]:
        names = list(self.seen)
        mine = [c for s, c in self.seen.items() if (names.index(s) - names.index(ctx.symbol)) % 2 == 0]
        dearer = float(np.mean([c[ctx.t] < ctx.feature("close") for c in mine]))
        return 1.0 if dearer < 1 / 3 else -1.0 if dearer > 2 / 3 else 0.0, "", {}


def test_a_ranking_by_price_reads_the_level_of_each() -> None:
    frames = {f"S{j}": daily(300, j) for j in range(9)}
    assert level_dependence(Cheapest, frames) > 0.2
    assert level_dependence(CheapestOfItsSector, frames) > 0.2  # R3r10-02: those had all the same factor
    assert level_dependence(ToTheCent, frames) == 0.0


# ---------------------------------------------------------------------- bars of two lengths (R3r9-03)
def test_an_hourly_coin_is_not_put_beside_a_daily_share() -> None:
    days = daily(60, 1)
    hours = gbm(24 * 60, seed=2).set_axis(pd.date_range("2015-01-02", periods=24 * 60, freq="h", tz="UTC"))
    weeks = daily(300, 3).iloc[::5]
    for name, other in (("hours", hours), ("weeks", weeks)):
        with pytest.raises(ValueError, match="not of one length"):
            align({"SPY": days, name: other})
    assert len(align({"A": hours, "B": hours.iloc[5:]})["A"]) == len(hours) - 5
    seldom = np.sort(np.random.default_rng(0).choice(24 * 60, 400, replace=False))  # it trades in one hour of four
    assert len(align({"A": hours, "B": hours.iloc[seldom]})["B"]) >= 24 * 59


# ---------------------------------------------------------------------- the vendor fetched second (R3r9-04)
def test_a_vendor_reads_back_its_own_bars(tmp_path: Path) -> None:
    now, days = datetime(2024, 6, 14, 12, 0, tzinfo=UTC), pd.bdate_range(end="2024-06-13", periods=5)

    class Vendor(CachingConnector):
        def __init__(self, store: PITStore, name: str, close: float) -> None:
            super().__init__(store, clock=lambda: now)
            self.id, self.close = name, close

        def fetch_bars(self, symbol: str, start: datetime, end: datetime, timeframe: str) -> pd.DataFrame:
            raw = pd.DataFrame({k: self.close for k in ("Open", "High", "Low", "Close")} | {"Volume": 1.0}, days)
            return daily_bar_frame(raw, symbol, self.id, tz="America/New_York")

    store = PITStore(Lake(tmp_path / "lake"))
    vendors = {close: Vendor(store, f"v{close:.0f}", close) for close in (4.0, 1.0)}
    for vendor in vendors.values():
        assert vendor.ingest(["AAPL"], now - 30 * DAY, now, "1d") == 5
    for close, vendor in vendors.items():
        read = vendor.get_bars(["AAPL"], now - 30 * DAY, now, "1d", as_of_timestamp=now)
        assert read["close"].tolist() == [close] * 5


@pytest.mark.parametrize("order", [("yahoo", "stooq"), ("stooq", "yahoo")])
def test_the_vendor_fetched_second_is_read_whole(tmp_path: Path, order: tuple[str, str]) -> None:
    """After the last dividend both send the same prices: those of the second were not kept, and its series ended."""
    now, days = datetime(2024, 6, 14, 12, 0, tzinfo=UTC), pd.bdate_range(end="2024-06-13", periods=300)
    traded = np.linspace(100.0, 130.0, 300)
    sent = {"yahoo": traded, "stooq": np.where(np.arange(300) < 200, traded * 0.98, traded)}
    store = PITStore(Lake(tmp_path / "lake"))

    def fetch(vendor: str, at: datetime) -> int:
        raw = pd.DataFrame({k: sent[vendor] for k in ("Open", "High", "Low", "Close")} | {"Volume": 1000.0}, days)
        return store.ingest_bars(daily_bar_frame(raw, "SAP.DE", vendor, tz="Europe/Berlin"), fetched_at=at)

    assert [fetch(order[0], now - 2 * DAY), fetch(order[1], now - DAY)] == [
        298,
        299,
    ]  # two days had not ended, then one
    assert [fetch(order[0], now), fetch(order[1], now)] == [2, 1]
    assert [fetch(order[0], now + DAY / 4), fetch(order[1], now + DAY / 4)] == [0, 0]  # and nothing is stored twice
    for vendor, prices in sent.items():
        frame = daily_frames(store, {"SAP.DE": "SAP.DE"}, now, days=3000, source=vendor).frames["SAP.DE"]
        np.testing.assert_allclose(frame["close"], prices)
        then = daily_frames(store, {"SAP.DE": "SAP.DE"}, now - 100 * DAY, days=3000, source=vendor).frames["SAP.DE"]
        np.testing.assert_allclose(then["close"], prices[: len(then)])  # as of a day long before it was fetched
        assert 225 <= len(then) <= 232
    with pytest.raises(ValueError, match="stooq and yahoo: say whose"):  # never a mixture
        store.get_bars(["SAP.DE"], now - 3000 * DAY, now, "1d", as_of_timestamp=now)


def test_the_best_of_many_factors_is_no_pass(tried: Callable[[], Tried]) -> None:
    """R3r9-01 from end to end, small."""
    search, bars = tried(), {f"S{j}": planted_signal(700, seed=j).drop(columns="signal") for j in range(3)}
    frames: dict[str, pd.DataFrame] = {}
    for k in range(4):
        x = np.random.default_rng(k).normal(size=(700, 3)).cumsum(axis=0)
        x -= x.mean(axis=1, keepdims=True)
        frames = {s: f.assign(signal=x[:, j]) for j, (s, f) in enumerate(bars.items())}
        search.on(frames, family="feature_sign")
    index = next(iter(frames.values())).index
    said = {"signal": recorded("our factor library", index)}
    report = certify("feature_sign", frames, registry=search.registry, policy=FAST, columns=said)
    assert report.n_datasets == 4 and "multiple_datasets" in report.data_flags and report.verdict != "PASS"
