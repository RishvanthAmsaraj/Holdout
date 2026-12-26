"""The questions the dashboard can ask: what a strategy would have done, what the risk engine would say of an order,
how the book has moved. None may leave an order behind, and the Lab may not tell what it holds back."""

from __future__ import annotations

import itertools
import threading
import time
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any

import anyio
import httpx
import numpy as np
import pandas as pd
import pytest
from fastapi.testclient import TestClient

from quantradar.app import fetch, lab
from quantradar.app.api import create_app
from quantradar.app.jobs import Busy, Job
from quantradar.app.lab import catalogue
from quantradar.core.clock import SimClock
from quantradar.core.storage.lake import LAKE_DIR, Lake
from quantradar.core.types import ExecutionMode, OrderType, Side
from quantradar.data_hub.connectors.base import CachingConnector
from quantradar.data_hub.pit_store import PITStore
from quantradar.data_hub.synthetic import gbm
from quantradar.quant.audit import trials
from quantradar.quant.audit.trials import DEFAULT_FILE, TrialRegistry
from quantradar.quant.backtest.costs import CostModel
from quantradar.quant.strategies import build_strategy
from quantradar.radar.store import RadarStore
from tests.app.test_api import BASE
from tests.execution import helpers as h

NOW = h.NOW
RESEARCH = {"X-Holdout-Action": "research"}
MOMENTUM = {"strategy": "momentum", "params": {"lookback": 20}, "symbols": ["AAPL", "MSFT"]}
DAYS = 400


def stored(symbol: str, frame: pd.DataFrame, source: str = "test") -> pd.DataFrame:
    ends = pd.Series(pd.date_range(end=NOW - timedelta(hours=1), periods=len(frame), freq="D"))
    prices = frame[["open", "high", "low", "close", "volume"]].reset_index(drop=True)
    start = ends - pd.Timedelta(hours=6)
    return prices.assign(symbol=symbol, timeframe="1d", bar_start=start, bar_end=ends, knowledge_ts=ends, source=source)


def lake(data_dir: Path, *, other_end: bool = False) -> None:
    """Prices of AAPL and MSFT. ``other_end``: the last quarter of them went another way, and paid a dividend."""
    store, split = PITStore(Lake(data_dir / LAKE_DIR)), DAYS - DAYS // 4
    for k, symbol in enumerate(("AAPL", "MSFT")):
        frame = gbm(DAYS, seed=k, s0=100.0)
        if other_end:
            fall = np.concatenate([np.ones(split), np.linspace(0.99, 0.5, DAYS - split)])
            for c in ("open", "high", "low", "close"):
                frame[c] = frame[c].to_numpy() * fall
        store.ingest_bars(stored(symbol, frame), fetched_at=NOW)
        if other_end:
            paid = NOW - timedelta(days=30)
            store.ingest_actions(action(symbol, "dividend", 0.7, paid), fetched_at=NOW, source="test")


def action(symbol: str, kind: str, value: float, at: datetime) -> pd.DataFrame:
    row = {"symbol": symbol, "action": kind, "ratio": 1.0, "amount": 0.0, "source": "test", "revision": 0}
    amount = {"ratio" if kind == "split" else "amount": value}
    return pd.DataFrame([row | amount | {"ex_date": at, "announced_at": at, "knowledge_ts": at}])


def client(data_dir: Path, **risk: Any) -> TestClient:
    settings = h.settings(ExecutionMode.SHADOW, data_dir, risk={**h.PERMISSIVE, **risk})
    return TestClient(create_app(settings, data_dir=data_dir, clock=SimClock(NOW)), base_url=BASE)


def ask(c: TestClient, what: str, **more: Any) -> dict[str, Any]:
    r = c.post(f"/api/lab/{what}", json={**MOMENTUM, **more}, headers=RESEARCH)
    assert r.status_code == 200, r.text
    out: dict[str, Any] = r.json()
    return out


# ---------------------------------------------------------------------- the Lab
def test_a_run_says_nothing_of_what_is_held_back(tmp_path: Path) -> None:
    """Two histories that part ways at the split give the same answer to the last digit."""
    answers = []
    for name, other in (("one", False), ("two", True)):
        lake(tmp_path / name, other_end=other)
        answers.append(ask(client(tmp_path / name), "run"))
    assert answers[0] == answers[1]
    said = answers[0]
    assert len(said["days"]) == len(said["equity"]) == len(said["held_all"]) == 300 and said["behind"] is None
    assert said["held_back"]["bars"] == 100 and said["days"][-1] < said["held_back"]["from"]
    looked = [ask(client(tmp_path / name), "run", look=True) for name in ("one", "two")]
    assert looked[0]["behind"] != looked[1]["behind"] and len(looked[0]["days"]) == DAYS
    assert looked[0]["behind"]["cagr"] == pytest.approx((1 + looked[0]["behind"]["total_return"]) ** (365 / 100) - 1)
    assert looked[0]["shown"]["sharpe"] == pytest.approx(said["shown"]["sharpe"], abs=0.05)


def test_every_run_counts_and_a_look_most_of_all(tmp_path: Path) -> None:
    lake(tmp_path)
    c = client(tmp_path)
    assert ask(c, "run")["count"] == {"tried": 1, "seen": 0}
    assert ask(c, "run")["count"] == {"tried": 1, "seen": 0}  # the same again is nothing new
    assert ask(c, "run", params={"lookback": 30})["count"] == {"tried": 2, "seen": 0}
    assert ask(c, "run", look=True)["count"]["seen"] == 1
    swept = ask(c, "sweep", vary="lookback", values=[0, 10, 20, 40])
    assert swept["count"]["tried"] == 4 + 1  # 20 and 30 were there; the one that cannot run is a try too
    assert [t["error"] is None for t in swept["tried"]] == [False, True, True, True]
    assert swept["luck"] > 0 and swept["to"] < "2026-03" and len(swept["tried"][1]["curve"]) <= 160
    assert TrialRegistry(tmp_path / DEFAULT_FILE).count("momentum") == 5
    assert not (tmp_path / "execution.db").exists() and not (tmp_path / "audit.db").exists()


def test_choosing_what_to_run_on_tries_nothing(tmp_path: Path) -> None:
    """R5g-02: a run on other symbols counts for good, so none is made before the reader asks."""
    lake(tmp_path)
    c = client(tmp_path)

    def shown(**asked: Any) -> httpx.Response:
        return c.get("/api/lab/prices", params={"symbols": ["AAPL", "MSFT"], **asked})

    said = shown().json()
    assert not (tmp_path / DEFAULT_FILE).exists() or TrialRegistry(tmp_path / DEFAULT_FILE).saw(["AAPL"], NOW) == 0
    ran = ask(c, "run")
    assert {k: said[k] for k in ("symbols", "days", "held_all", "held_back")} == {
        k: ran[k] for k in ("symbols", "days", "held_all", "held_back")
    }
    assert said["count"] == {"seen": 0} and ask(c, "run", look=True)["behind"] and shown().json()["count"]["seen"] == 1
    assert shown(held_back=0).json()["held_back"] is None and len(shown(held_back=0).json()["days"]) == DAYS
    assert shown(symbols=["GONE"]).status_code == shown(symbols=[]).status_code == 422


def test_whoever_saw_those_days_is_counted(tmp_path: Path) -> None:
    """R5f-04: a look by another strategy, at one symbol fewer, or with less behind the glass, is a look."""
    lake(tmp_path)
    c = client(tmp_path)
    assert ask(c, "run", look=True)["count"]["seen"] == 1
    for asked in ({"held_back": 0.4}, {"strategy": "ensemble", "params": {}}, {"symbols": ["MSFT"]}):
        assert ask(c, "run", **asked)["count"]["seen"] == 1, asked
    assert ask(c, "run", held_back=0.4)["count"]["seen"] == 2  # the ensemble was shown some of these days


def test_a_run_never_waits(tmp_path: Path) -> None:
    """R5f-01: a request that waits keeps a connection and a thread from a halt."""
    lake(tmp_path)
    c = client(tmp_path)
    with lab._alone():
        for what, more in (("run", {}), ("sweep", {"vary": "lookback", "values": [10, 20]})):
            r = c.post(f"/api/lab/{what}", json={**MOMENTUM, **more}, headers=RESEARCH)
            assert r.status_code == 409 and "not done yet" in r.json()["detail"]
    assert ask(c, "run")["count"]["tried"] == 1


def test_coins_cost_what_coins_cost(tmp_path: Path) -> None:
    """R5f-05: what the judge will charge."""
    store = PITStore(Lake(tmp_path / LAKE_DIR))
    store.ingest_bars(stored("kraken:BTC/USD", gbm(DAYS, seed=5, s0=100.0)), fetched_at=NOW)
    said = ask(client(tmp_path), "run", symbols=["BTC"])
    settings = h.settings(ExecutionMode.SHADOW, tmp_path)
    bench = lab._bench(settings, lab.Setup("momentum", {}, ("BTC",), 3650, 0.25), NOW)
    assert bench.common["costs"] == CostModel.crypto() != CostModel.equity()
    traded = said["trading"]["turnover"]
    assert said["trading"]["costs"] > 0 and traded > 0


def test_a_day_is_called_by_its_own_name(tmp_path: Path) -> None:
    """R5f-07: a vendor's daily bar ends at New York's midnight, which is the next day in Greenwich."""
    store, frame = PITStore(Lake(tmp_path / LAKE_DIR)), gbm(300, seed=1, s0=100.0)
    days = pd.bdate_range(end="2026-02-27", periods=300)
    ends = pd.Series((days + pd.Timedelta(days=1)).tz_localize("America/New_York").tz_convert("UTC"))
    bars = stored("AAPL", frame).assign(bar_start=ends - pd.Timedelta(hours=8), bar_end=ends, knowledge_ts=ends)
    store.ingest_bars(bars, fetched_at=NOW)
    c = client(tmp_path)
    kept = judged(c, symbols=["AAPL"])
    assert (kept["start"], kept["end"]) == (days[0].date().isoformat(), "2026-02-27")
    said = ask(c, "run", symbols=["AAPL"], look=True)
    assert said["days"] == [d.date().isoformat() for d in days] and said["held_back"]["to"] == "2026-02-27"
    [series] = c.get("/api/data").json()["stored"]
    assert (series["first"], series["last"]) == (days[0].date().isoformat(), "2026-02-27")


def test_what_cannot_be_tested_is_refused(tmp_path: Path) -> None:
    lake(tmp_path)
    c = client(tmp_path)

    def status(headers: dict[str, str] = RESEARCH, **more: Any) -> tuple[int, str]:
        r = c.post("/api/lab/run", json={**MOMENTUM, **more}, headers=headers)
        return r.status_code, str(r.json()["detail"])

    assert status({})[0] == 400  # a page of somebody else's cannot send the header
    assert status(strategy="nothing")[0] == 404
    assert status(params={"lookback": 0})[1].startswith("lookback: Input should be greater")
    assert status(params={"window": 5}) == (422, "window: Extra inputs are not permitted")
    crossed = {"strategy": "trend_following", "params": {"fast": 60}}
    assert status(**crossed) == (422, "fast must be shorter than slow")
    assert status(symbols=["GONE"]) == (422, "no daily prices of GONE are stored: quantradar data fetch GONE")
    assert "too few" in status(days=90)[1] and status(symbols=[])[0] == 422
    assert "radar" in status(strategy="radar_overlay", params={})[1]  # it has nothing to read


def test_every_knob_can_be_turned() -> None:
    offered = {s["id"]: s for s in catalogue()}
    assert "feature_sign" not in offered and offered["radar_overlay"]["radar"] and not offered["momentum"]["radar"]
    for s in offered.values():
        assert s["about"].endswith(".") and len(s["about"]) < 200
        for k in s["params"]:
            if k["kind"] == "choice":
                assert k["default"] in k["choices"]
                continue
            assert k["low"] <= k["default"] <= k["high"] and k["step"] > 0 and (k["high"] - k["low"]) / k["step"] <= 400
        usual = {k["name"]: k["default"] for k in s["params"]}
        for k in s["params"]:
            for end in k.get("choices") or (k["low"], k["high"]):  # as far as each slider goes
                try:
                    build_strategy(s["id"], **{**usual, k["name"]: end})
                except ValueError as exc:  # two knobs may not agree (a fast average slower than the slow one)
                    assert "less than" not in str(exc) and "greater than" not in str(exc), (s["id"], k["name"], end)


def judged(c: TestClient, **more: Any) -> dict[str, Any]:
    """The certificate that the judge left."""
    begun = c.post("/api/lab/judge", json={**MOMENTUM, **more}, headers=RESEARCH).json()
    assert begun["state"] == "running", begun
    until = time.monotonic() + 120
    while (said := c.get("/api/lab/judging").json())["state"] == "running" and time.monotonic() < until:
        time.sleep(0.05)
    assert said["state"] == "done", said
    kept: dict[str, Any] = c.get("/api/certifications").json()["certifications"][0]
    return kept


@pytest.fixture
def as_of_now(monkeypatch: pytest.MonkeyPatch) -> None:
    """Trials are filed at the time of the tests' prices."""

    class Now(datetime):
        @classmethod
        def now(cls, tz: Any = None) -> datetime:
            return NOW

    monkeypatch.setattr(trials, "datetime", Now)


def test_the_judge_works_beside_the_page(tmp_path: Path) -> None:
    lake(tmp_path)
    c = client(tmp_path)
    assert c.get("/api/lab/judging").json() == {"state": "none"}
    before = ask(c, "run")
    c.post("/api/lab/judge", json={**MOMENTUM, "vary": "lookback", "values": [10, 20]}, headers=RESEARCH)
    assert c.post("/api/lab/judge", json=MOMENTUM, headers=RESEARCH).status_code == 409
    during = [ask(c, "run") for _ in range(3)]  # one goes on while the other works, and comes to the same
    assert c.get("/api/lab/judging").json()["state"] == "running"
    assert all(r["equity"] == before["equity"] for r in during)
    while (said := c.get("/api/lab/judging").json())["state"] == "running":
        time.sleep(0.05)
    [kept] = c.get("/api/certifications").json()["certifications"]
    assert said["state"] == "done" and said["verdict"] == kept["verdict"]


def test_who_keeps_the_glass_shut_is_not_punished(tmp_path: Path, as_of_now: None) -> None:
    """R5f-03: what was tried on the visible part is the search behind the choice, all of it is compared, and a look
    improves nothing."""
    certificates = []
    for name, looks in (("shut", ()), ("open", (10, 20, 30))):
        lake(tmp_path / name)
        c = client(tmp_path / name)
        ask(c, "sweep", vary="lookback", values=[10, 20, 30])
        for lookback in looks:
            ask(c, "run", params={"lookback": lookback}, look=True)
        kept = judged(c)
        certificates.append(kept)
        assert not {"multiple_datasets", "no_prior_search", "search_not_covered"} & set(kept["data_flags"])
        assert kept["n_trials"] == 3 and c.get(f"/api/certifications/{kept['id']}/tried").json()["count"] == 3
        behind = ask(c, "run", look=True)["behind"]
        assert {k: kept["held_back"][k] for k in ("bars", "looks")} == {"bars": 100, "looks": len(looks)}
        assert kept["held_back"]["sharpe"] == pytest.approx(behind["sharpe"])
    shut, opened = certificates
    assert (shut["verdict"], shut["dsr"], shut["pbo"]) == (opened["verdict"], opened["dsr"], opened["pbo"])


@pytest.mark.parametrize("case", ["members", "glass moved", "old prices"])
def test_a_look_never_helps(tmp_path: Path, as_of_now: None, monkeypatch: pytest.MonkeyPatch, case: str) -> None:
    """R5g-01: an ensemble whose members were tried by themselves, a sweep before the glass was moved, old prices."""
    flags = []
    for looked in (False, True):
        lake(tmp_path / str(looked))
        c = client(tmp_path / str(looked))
        more: dict[str, Any] = {}
        if case == "members":
            for member in ("momentum", "mean_reversion", "trend_following"):
                ask(c, "run", strategy=member, params={}, look=looked)
            more = {"strategy": "ensemble", "params": {}}
        else:
            ask(c, "sweep", vary="lookback", values=[10, 20, 30])
            for lookback in (10, 20, 30) if looked else ():
                ask(c, "run", params={"lookback": lookback}, look=True)
            more = {"held_back": 0.4} if case == "glass moved" else {}
        if case == "old prices":
            clock = c.app.state.ctx.clock  # type: ignore[attr-defined]
            clock.advance(timedelta(days=20))
        flags.append(set(judged(c, **more)["data_flags"]) - {"asset_class_mismatch"})
    counted = {"multiple_datasets", "no_prior_search", "search_not_covered"}
    assert not any(counted & found for found in flags), flags
    assert flags[0] == flags[1] and ("old_prices" in flags[0]) == (case == "old prices")


def test_what_it_was_tried_in_is_compared_too(tmp_path: Path, as_of_now: None) -> None:
    """R5h-01: a member that is judged alone, after the ensemble it is part of was tried."""
    told = []
    for looked in (False, True):
        lake(tmp_path / str(looked))
        c = client(tmp_path / str(looked))
        for asked in ({"strategy": "ensemble", "params": {}}, {"params": {"lookback": 30}}):
            ask(c, "run", **asked)
            if looked:
                ask(c, "run", **asked, look=True)
        told.append(judged(c, params={"lookback": 20}))
    assert {(k["verdict"], k["dsr"], k["pbo"], k["n_trials"]) for k in told} == {
        (told[0]["verdict"], told[0]["dsr"], told[0]["pbo"], 2)
    }
    assert told[0]["pbo"] is not None and [k["held_back"]["looks"] for k in told] == [0, 2]


def test_a_job_tells_how_it_ended() -> None:
    job = Job("the test of")

    def ended() -> dict[str, Any]:
        while job.state()["state"] == "running":
            time.sleep(0.01)
        return job.state()

    def fails() -> dict[str, Any]:
        time.sleep(0.05)
        raise ValueError("no such thing")

    job.start("one", fails, NOW)
    with pytest.raises(Busy, match="the test of one"):
        job.start("two", dict, NOW)
    assert ended() == {"state": "failed", "about": "one", "since": NOW.isoformat(), "why": "no such thing"}
    job.start("two", lambda: {"found": 3}, NOW)
    assert ended() == {"state": "done", "about": "two", "since": NOW.isoformat(), "found": 3}


# ---------------------------------------------------------------------- prices, asked for from the page
class Vendor(CachingConnector):
    id = "yahoo"

    def fetch_bars(self, symbol: str, start: Any, end: Any, timeframe: str) -> pd.DataFrame:
        if symbol == "GONE":
            raise ValueError("unknown symbol")
        return stored(symbol, gbm(50, seed=1, s0=10.0), self.id)


def test_prices_are_fetched_beside_the_page(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(fetch, "connector", lambda source, store: Vendor(store))
    c, header = client(tmp_path), {"X-Holdout-Action": "fetch-prices"}
    known = c.get("/api/data").json()
    assert known["stored"] == [] and c.get("/api/market/symbols").json()["symbols"] == []
    assert known["sources"] == {"stocks": ["yahoo", "stooq"], "coins": ["kraken"], "quote": "USD"}
    for wrong in ({"symbols": ["A B"]}, {"symbols": []}, {"symbols": ["AAPL"], "source": "__class__"}):
        assert c.post("/api/data/fetch", json=wrong, headers=header).status_code == 422, wrong
    assert c.post("/api/data/fetch", json={"symbols": ["AAPL"]}).status_code == 400
    assert c.post("/api/data/fetch", json={"symbols": ["aapl", "GONE"]}, headers=header).json()["about"] == "AAPL, GONE"
    while (said := c.get("/api/data/fetching").json())["state"] == "running":
        time.sleep(0.02)
    assert said["added"] == 50 and "unknown symbol" in said["failed"]["GONE"]
    [aapl] = c.get("/api/data").json()["stored"]
    assert aapl == said["stored"][0] and (aapl["symbol"], aapl["bars"]) == ("AAPL", 50)
    [seen] = c.get("/api/market/symbols").json()["symbols"]  # nobody holds or watches it, and there it is
    assert seen["symbol"] == "AAPL" and len(seen["closes"]) == 30


# ---------------------------------------------------------------------- an order, rehearsed
REHEARSE = {"X-Holdout-Action": "rehearse"}
HALT = {"X-Holdout-Action": "engage-kill-switch"}


@pytest.fixture
def quoted(tmp_path: Path) -> Path:
    lake(tmp_path)
    RadarStore(tmp_path / "radar.db").record_price("AAPL", NOW - timedelta(seconds=5), 100.0, "t", asset_class="equity")
    return tmp_path


def rehearsed(c: TestClient, **asked: Any) -> dict[str, Any]:
    r = c.post("/api/risk/rehearse", json={"symbol": "aapl", "side": "buy", **asked}, headers=REHEARSE)
    assert r.status_code == 200, r.text
    out: dict[str, Any] = r.json()
    return out


def test_a_rehearsal_leaves_nothing_behind(quoted: Path) -> None:
    c = client(quoted)
    said = rehearsed(c, share=0.05)
    assert said["decision"] == "APPROVE" and all(r["passed"] for r in said["rules"])
    assert said["order"] == {
        "symbol": "AAPL", "side": "buy", "quantity": 50.0, "price": 100.0, "worth": 5000.0, "share": 0.05
    }  # fmt: skip
    room = {r["rule"]: r for r in said["room"]}
    assert (room["max_position_weight"]["before"], room["max_position_weight"]["after"]) == (0, pytest.approx(0.05))
    assert said["could_lose"]["amount"] > 0 and "worst day" in said["could_lose"]["how"]
    for _ in range(3):
        assert rehearsed(c, share=0.05) == said  # asked again it is no copy, and no limit has counted it
    rt = c.app.state.ctx.runtime  # type: ignore[attr-defined]
    with rt.store.read() as conn:
        for table in ("orders", "approvals", "outbox"):
            assert conn.execute(f"SELECT count(*) FROM {table}").fetchone()[0] == 0, table  # noqa: S608
    assert rt.service.history().attempts == () and c.get("/api/proposals").json()["proposals"] == []


def test_a_rehearsal_says_what_would_be_refused(quoted: Path) -> None:
    c = client(quoted, max_order_notional_pct=0.05, max_position_weight=0.03, allow_shorting=False)

    def broken(**asked: Any) -> set[str]:
        return {r["rule"] for r in rehearsed(c, **asked)["rules"] if not r["passed"]}

    assert broken(share=0.02) == set() and broken(share=0.04) == {"max_position_weight"}
    assert broken(quantity=60) == {"max_order_notional", "max_position_weight"}
    assert broken(side="sell", quantity=1) == {"shorting"} and "limit" in str(broken(quantity=1, limit_price=150))
    after = {r["rule"]: r for r in rehearsed(c, share=0.04)["room"]}["max_position_weight"]
    assert after["after"] == pytest.approx(0.04) and after["limit"] == 0.03


def test_a_rehearsal_does_not_promise_what_will_not_happen(quoted: Path) -> None:
    """R5f-06: not while trading is halted, not beside another order in the symbol, not at an old price."""
    c = client(quoted, market_order_max_notional_pct=0.02)
    rt, prices = c.app.state.ctx.runtime, h.market({"AAPL": 100.0})  # type: ignore[attr-defined]

    def failed(**asked: Any) -> set[str]:
        return {r["rule"] for r in rehearsed(c, **asked)["rules"] if not r["passed"]}

    assert failed(share=0.01) == set() and failed(share=0.04) == {"market_order_notional"}
    rt.service.submit_intent(h.intent("AAPL", Side.BUY, 1), h.portfolio(), prices, NOW)  # rests until a bar fills it
    assert failed(share=0.01) == {"nothing_on_its_way"}
    settings, clock = c.app.state.ctx.settings, SimClock(NOW + timedelta(minutes=5))  # type: ignore[attr-defined]
    later = TestClient(create_app(settings, data_dir=quoted, clock=clock), base_url=BASE)
    said = {r["rule"] for r in rehearsed(later, share=0.04)["rules"] if not r["passed"]}
    assert {"fresh_quote", "market_order_notional"} <= said  # it is too large at the last price there was, too
    assert rehearsed(c, share=0.01)["halted"] is False
    assert c.post("/api/kill-switch/engage", json={"reason": "a test"}, headers=HALT).status_code == 200
    assert rehearsed(c, share=0.01)["halted"] is True


def test_a_halt_waits_for_no_other_request(quoted: Path) -> None:
    """R5f-01: with every thread of the server taken, it is halted all the same."""
    c, taken = client(quoted), threading.Event()
    assert c.get("/api/risk").status_code == 200  # whoever trades here has opened its books

    async def halt() -> httpx.Response:
        threads = anyio.to_thread.current_default_thread_limiter()
        async with anyio.create_task_group() as group:
            for _ in range(int(threads.total_tokens)):
                group.start_soon(anyio.to_thread.run_sync, taken.wait)
            await anyio.sleep(0.2)
            assert threads.available_tokens == 0
            async with httpx.AsyncClient(transport=httpx.ASGITransport(app=c.app), base_url=BASE) as asks:
                with anyio.fail_after(30):
                    said = await asks.post("/api/kill-switch/engage", json={"reason": "a test"}, headers=HALT)
            taken.set()
        return said

    try:
        assert anyio.run(halt).status_code == 200 and (quoted / "KILL_SWITCH_ENGAGED").is_file()
    finally:
        taken.set()


def test_a_coin_is_a_coin(tmp_path: Path) -> None:
    """Stored under its exchange, or on the radar's list; and a share of equity can be a tiny part of one."""
    PITStore(Lake(tmp_path / LAKE_DIR)).ingest_bars(stored("kraken:BTC/USD", gbm(60, seed=1, s0=9e7)), fetched_at=NOW)
    RadarStore(tmp_path / "radar.db").record_price("BTC", NOW - timedelta(seconds=5), 9e7, "t", asset_class="crypto")
    said = rehearsed(client(tmp_path), symbol="btc", share=0.02)
    assert said["order"]["quantity"] == pytest.approx(0.00002222)
    assert next(r["after"] for r in said["room"] if r["rule"] == "crypto_cap") == pytest.approx(0.02, rel=1e-3)


def test_a_rehearsal_needs_a_price_and_one_size(quoted: Path) -> None:
    c = client(quoted)

    def status(headers: dict[str, str] = REHEARSE, **asked: Any) -> int:
        return c.post(
            "/api/risk/rehearse", json={"symbol": "AAPL", "side": "buy", **asked}, headers=headers
        ).status_code

    assert status(quantity=1) == 200 and status(quantity=1, headers={}) == 400
    assert status() == status(quantity=1, share=0.1) == status(quantity=-1) == status(side="hold", quantity=1) == 422
    assert status(symbol="NONE", quantity=1) == 409 and status(symbol="NONE", quantity=1, limit_price=5) == 200


# ---------------------------------------------------------------------- the book over the past year
def test_what_moves_together_and_where_the_swings_come_from(tmp_path: Path) -> None:
    store = PITStore(Lake(tmp_path / LAKE_DIR))
    one, other = gbm(300, seed=3, s0=100.0), gbm(300, seed=4, s0=50.0)
    for symbol, frame in (("AAPL", one), ("TWIN", one), ("MSFT", other)):
        store.ingest_bars(stored(symbol, frame), fetched_at=NOW)
    rt = h.runtime(tmp_path, risk={**h.PERMISSIVE, "allow_shorting": True}, clock=SimClock(NOW))
    prices = {"AAPL": 100.0, "TWIN": 100.0, "MSFT": 50.0}
    for symbol, side in (("AAPL", Side.BUY), ("TWIN", Side.BUY), ("MSFT", Side.SELL)):
        asked = h.intent(symbol, side, 100, order_type=OrderType.MARKET)
        rt.service.submit_intent(asked, h.portfolio(), h.market(prices), NOW)
        rt.oms.on_bar(symbol, NOW, *([prices[symbol]] * 3), 0.0, 1e9)
    c = client(tmp_path, sectors={"AAPL": "Technology"})
    said = c.get("/api/risk/exposure").json()
    values = {p["symbol"]: p["value"] for p in said["positions"]}  # nobody quoted them: at the last closes there were
    last = {"AAPL": one, "TWIN": one, "MSFT": other}
    assert values == {s: pytest.approx(f["close"].iloc[-1] * (-100 if s == "MSFT" else 100)) for s, f in last.items()}
    assert next(p["sector"] for p in said["positions"] if p["symbol"] == "AAPL") == "Technology"
    past = said["history"]
    at = {s: i for i, s in enumerate(past["together"]["symbols"])}
    matrix = past["together"]["matrix"]
    assert matrix[at["AAPL"]][at["TWIN"]] == 1.0 and abs(matrix[at["AAPL"]][at["MSFT"]]) < 0.3
    swings = past["share_of_swings"]
    assert sum(swings.values()) == pytest.approx(1) and swings["AAPL"] == pytest.approx(swings["TWIN"], rel=0.05)
    assert past["days"] == 299 and 0 < past["var_95"] < past["expected_shortfall"] < past["worst_days"][0]["loss"]
    assert [d["loss"] for d in past["worst_days"]] == sorted((d["loss"] for d in past["worst_days"]), reverse=True)


def test_a_split_is_no_crash(tmp_path: Path) -> None:
    """R5f-02: four shares of 25 are one of 100."""
    store, frame = PITStore(Lake(tmp_path / LAKE_DIR)), gbm(300, seed=3, s0=100.0)
    bars, at = stored("AAPL", frame), 200
    prices, split = ["open", "high", "low", "close"], NOW - timedelta(hours=1, days=299 - at)
    bars.loc[at:, prices] /= 4
    store.ingest_bars(bars, fetched_at=NOW)
    store.ingest_actions(action("AAPL", "split", 4.0, split - timedelta(hours=12)), fetched_at=NOW, source="test")
    store.ingest_bars(stored("NEW", gbm(12, seed=4, s0=50.0)), fetched_at=NOW)  # too young to have a past
    rt = h.runtime(tmp_path, clock=SimClock(NOW - timedelta(days=150)))
    last = float(bars["close"].iloc[-1])
    for symbol, price in (("AAPL", 100.0), ("NEW", 50.0)):
        then = NOW - timedelta(days=150)
        asked = h.intent(symbol, Side.BUY, 100).model_copy(update={"ts_event": then})
        rt.service.submit_intent(asked, h.portfolio(as_of=then), h.market({symbol: price}, now=then), then)
        rt.oms.on_bar(symbol, then, price, price, price, 0.0, 1e9)
    c = client(tmp_path)
    worst = float(frame["close"].pct_change().tail(299).min())
    past = c.get("/api/risk/exposure").json()
    weight = next(p["weight"] for p in past["positions"] if p["symbol"] == "AAPL")
    assert past["history"]["without"] == ["NEW"]
    assert past["history"]["worst_days"][0]["loss"] == pytest.approx(-worst * weight, rel=0.01)
    drawn = c.get("/api/market/chart", params={"symbol": "AAPL"}).json()
    closes = [b["close"] for b in drawn["bars"]]
    assert closes[-1] == pytest.approx(last) and max(abs(b / a - 1) for a, b in itertools.pairwise(closes)) < 0.1
    [fill] = drawn["fills"]  # 100 bought at 100, before the split, are 400 at 25
    assert (fill["quantity"], fill["price"]) == (pytest.approx(400), pytest.approx(25, rel=0.01))
    assert fill["paid"] == pytest.approx(100, rel=0.01)


def test_a_book_without_prices_or_positions_has_no_past(tmp_path: Path) -> None:
    said = client(tmp_path).get("/api/risk/exposure").json()
    assert said["positions"] == [] and said["history"] is None and said["equity"] == 100_000
    paper = h.settings(ExecutionMode.PAPER, tmp_path)
    unseen = TestClient(create_app(paper, data_dir=tmp_path, clock=SimClock(NOW)), base_url=BASE)
    assert unseen.get("/api/risk/exposure").json() == {"equity": None, "positions": [], "history": None}
    refused = unseen.post("/api/risk/rehearse", json={"symbol": "A", "side": "buy", "quantity": 1}, headers=REHEARSE)
    assert refused.status_code == 409 and "has not been asked" in refused.json()["detail"]


def test_times_are_the_clocks(tmp_path: Path) -> None:
    lake(tmp_path)
    assert datetime.fromisoformat(client(tmp_path).get("/api/data").json()["as_of"]) == NOW
