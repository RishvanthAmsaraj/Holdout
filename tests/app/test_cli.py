"""The command line as a whole: every command explains itself, and what must not run without a person does not. The
commands of each plane are tested with it."""

from __future__ import annotations

import json
import os
import subprocess
import sys
from collections.abc import Iterator
from concurrent.futures import ThreadPoolExecutor
from datetime import timedelta
from pathlib import Path
from typing import Any

import numpy as np
import pandas as pd
import pytest
import typer.main
from typer.testing import CliRunner

import quantradar.app.cli_exec as cli_exec
import quantradar.app.fetch as fetch
import quantradar.execution.oms as oms_module
from quantradar import NAME, __version__
from quantradar.app.cli import app
from quantradar.core.clock import utcnow
from quantradar.core.types import ExecutionMode, OrderStatus
from quantradar.data_hub.connectors.base import CachingConnector
from quantradar.data_hub.synthetic import planted_signal
from quantradar.execution import session
from quantradar.radar.store import RadarStore
from tests.execution.helpers import LIVE_ENV, D, FakeBroker

REQUIRED = """radar start|radar sweep|radar migrate|radar drain-queue|mcp serve|data fetch|data show|backtest run|
backtest audit|backtest certify|trade shadow|trade paper|trade live|kill-switch engage|kill-switch clear|
kill-switch status|approvals list|approvals approve|approvals reject|audit verify|demo|app serve|version"""


def commands(group: Any, path: tuple[str, ...] = ()) -> Iterator[tuple[tuple[str, ...], Any]]:
    if hasattr(group, "commands"):
        for name, sub in group.commands.items():
            yield from commands(sub, (*path, name))
    else:
        yield path, group


def run(*args: str) -> Any:
    return CliRunner().invoke(app, list(args))


def test_every_command_is_there_and_explains_itself() -> None:
    found = {" ".join(path): c for path, c in commands(typer.main.get_command(app))}
    assert {c.strip() for c in REQUIRED.split("|")} <= set(found)
    for name, command in found.items():
        assert command.help and len(command.help) > 15, name
        assert run(*name.split(), "--help").exit_code == 0, name
    assert NAME in run("--help").output and __version__ in run("version").output


def test_what_needs_a_person_refuses_without_one(monkeypatch: pytest.MonkeyPatch) -> None:
    assert run("kill-switch", "clear", "--operator", "x", "--reason", "y").exit_code == 2
    live = ["trade", "live", "--strategy", "momentum", "--operator", "x", "--symbol", "AAPL"]
    assert "needs --confirm-live" in run(*live).output
    assert "not LIVE" in run(*live, "--confirm-live").output  # the mode comes from the configuration alone
    assert "not PAPER" in run("trade", "paper", "--symbol", "AAPL").output
    monkeypatch.setenv("QR_EXECUTION__MODE", "PAPER")
    assert "no credentials for alpaca" in run("trade", "paper", "--symbol", "AAPL").output


LAST = utcnow().replace(microsecond=0) - timedelta(hours=1)  # one time for all: a later fetch brings nothing new


class Vendor(CachingConnector):
    """A vendor whose prices are made here; ``GONE`` it does not know."""

    id = "vendor"

    def fetch_bars(self, symbol: str, start: Any, end: Any, timeframe: str) -> pd.DataFrame:
        if symbol == "GONE":
            raise ValueError("unknown symbol")
        f = planted_signal(500, seed=2)
        drift = np.exp({"UP": 0.004, "DOWN": -0.004}.get(symbol, 0.0) * np.arange(len(f)))
        prices = ["open", "high", "low", "close"]
        f[prices] = f[prices].mul(drift * 100.0 / (f["close"].iloc[-1] * drift[-1]), axis=0)  # the last one is 100
        ends = pd.date_range(end=LAST, periods=len(f), freq="D")
        return pd.DataFrame(
            {"symbol": symbol, "timeframe": "1d", "bar_start": ends - pd.Timedelta(hours=6), "bar_end": ends,
             **{c: f[c].to_numpy() for c in ("open", "high", "low", "close")}, "volume": 1e6, "knowledge_ts": ends,
             "source": self.id}
        )  # fmt: skip


@pytest.fixture
def prices(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(fetch, "connector", lambda source, store: Vendor(store))
    done = run("data", "fetch", "AAPL", "MSFT")
    assert done.exit_code == 0 and [s["bars"] for s in json.loads(done.output)["stored"]] == [500, 500]


def test_prices_are_fetched_once_and_read_by_all(prices: None, _app_data_dir: Path) -> None:
    again = json.loads(run("data", "fetch", "AAPL").output)
    assert again["added"] == 0  # nothing new
    some = run("data", "fetch", "GONE", "MSFT")
    assert some.exit_code == 1 and "unknown symbol" in json.loads(some.stdout)["failed"]["GONE"]
    assert [(s["symbol"], s["source"]) for s in json.loads(run("data", "show").output)] == [
        ("AAPL", "vendor"),
        ("MSFT", "vendor"),
    ]
    tested = json.loads(run("backtest", "run", "--symbol", "AAPL", "-p", "lookback=20").output)
    assert (tested["bars"], tested["data"]) == (500, "lake:vendor:1d")
    assert "no daily bars of NONE" in run("backtest", "run", "--symbol", "NONE").output.replace("\n", " ")
    replayed = run("trade", "shadow", "--symbol", "AAPL", "--bars", "120", "--data-dir", str(_app_data_dir / "replay"))
    assert replayed.exit_code == 0 and json.loads(replayed.output)["decisions"]["APPROVE"] > 0


def test_a_certificate_is_kept_with_everything_that_was_tried(prices: None, _app_data_dir: Path) -> None:
    done = run("backtest", "certify", "--symbol", "AAPL", "-s", "momentum", "-p", "lookback=[10,20,40]")
    said = json.loads(done.output)
    assert (
        said["variants_tried"] == 3 and said["data"] == "lake:vendor:1d" and said["params"]["lookback"] in (10, 20, 40)
    )
    assert done.exit_code == (1 if said["verdict"] == "FAIL" else 0)
    assert (_app_data_dir / "research" / "certifications.db").is_file()


# ---------------------------------------------------------------------- a step on a practice account
STEP = ("trade", "paper", "--strategy", "momentum", "--param", "threshold=0.0")


@pytest.fixture
def practice(prices: None, monkeypatch: pytest.MonkeyPatch) -> tuple[FakeBroker, list[str]]:
    """A practice account at a fake broker, prices of UP (rising) and DOWN (falling), quotes at 100, and the symbols
    that quotes were asked for."""
    assert run("data", "fetch", "UP", "DOWN").exit_code == 0
    fake, asked = FakeBroker(fills_at_once=True), []
    for name in ("ALPACA_PAPER_API_KEY", "ALPACA_PAPER_SECRET_KEY"):
        monkeypatch.setenv(name, LIVE_ENV[name])
    monkeypatch.setenv("QR_EXECUTION__MODE", "PAPER")
    monkeypatch.setattr(oms_module.OMS, "_build", lambda self, route, broker: fake)

    async def quotes(settings: Any, symbols: Any) -> None:
        store = RadarStore(settings.data_dir / "radar.db")
        for s in symbols:
            asked.append(s)
            store.record_price(s, utcnow(), 100.0, "test", asset_class="equity")

    monkeypatch.setattr(cli_exec, "_fresh_quotes", quotes)
    monkeypatch.setattr("quantradar.execution.snapshots.us_equity_session_open", lambda now: True)
    return fake, asked


def test_a_paper_step_goes_through_the_whole_path(practice: tuple[FakeBroker, list[str]]) -> None:
    """As shipped: two hundredths of the account a symbol, two at most in one market order, and no shorts."""
    fake, _ = practice
    first = run(*STEP, "--symbol", "UP", "--symbol", "DOWN")
    assert first.exit_code == 0, first.output
    down, up = json.loads(first.output)["steps"]
    assert (up["symbol"], up["decision"], up["ordered"]["status"]) == ("UP", "APPROVE", "FILLED")
    assert up["wants"] >= 0.0195 and 19 < float(fake.positions()["UP"]) <= 20
    assert (down["wants"], down["ordered"]) == (0, None) and "short" in down["why"]
    assert "the rest follows" in up["why"]  # its position has grown past what one market order may ask for
    [rest] = json.loads(run(*STEP, "--symbol", "UP").output)["steps"]
    assert rest["ordered"]["status"] == "FILLED"
    assert float(fake.positions()["UP"]) == pytest.approx(rest["wants"] * 1000, rel=0.01)
    [again] = json.loads(run(*STEP, "--symbol", "UP").output)["steps"]
    assert again["ordered"] is None and again["why"] == "it holds what it should" and len(fake.submitted) == 2


def test_whoever_runs_a_step_unattended_hears_of_what_was_not_done(
    practice: tuple[FakeBroker, list[str]], monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("QR_EXECUTION__RISK__SYMBOL_DENYLIST", '["UP"]')
    done = run(*STEP, "--symbol", "UP")
    assert done.exit_code == 1 and "not done: UP" in done.stderr and practice[0].submitted == []
    assert "on the deny list" in json.loads(done.stdout)["steps"][0]["why"]


def test_an_order_that_is_over_at_once_is_not_done(
    practice: tuple[FakeBroker, list[str]], monkeypatch: pytest.MonkeyPatch
) -> None:
    fake, _ = practice
    fake.fills_at_once = False
    monkeypatch.setattr(fake, "submit", lambda o: fake.report(o.client_order_id, OrderStatus.CANCELED, 0, None))
    done = run(*STEP, "--symbol", "UP")
    assert done.exit_code == 1 and "not done: UP" in done.stderr
    assert json.loads(done.stdout)["steps"][0]["why"].startswith("it was canceled at once")


def test_a_step_asks_for_the_price_of_everything_that_is_held(practice: tuple[FakeBroker, list[str]]) -> None:
    fake, asked = practice
    fake.held = {"TSLA": D(5)}
    assert "refused: the books differ" in run(*STEP, "--symbol", "UP").output and asked == []
    done = run(*STEP, "--symbol", "UP", "--accept-drift", "TSLA")
    assert done.exit_code == 0 and sorted(asked) == ["TSLA", "UP"]


def test_made_up_prices_are_not_traded(practice: tuple[FakeBroker, list[str]], monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(Vendor, "id", "synthetic")
    assert run("data", "fetch", "FAKE").exit_code == 0
    done = run(*STEP, "--symbol", "FAKE")
    assert done.exit_code == 2 and "made up" in done.output and practice[0].submitted == []


def test_one_step_at_a_time(
    practice: tuple[FakeBroker, list[str]], _app_data_dir: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(session, "STEP_WAIT_S", 0.05)
    with ThreadPoolExecutor(1) as other, session.one_at_a_time(_app_data_dir, ExecutionMode.PAPER):
        done = other.submit(run, *STEP, "--symbol", "UP").result()
    assert done.exit_code == 2 and "another step is still running" in done.output


def test_a_position_that_is_not_there_is_not_closed_in_silence(practice: tuple[FakeBroker, list[str]]) -> None:
    fake, _ = practice
    assert run(*STEP, "--symbol", "UP").exit_code == 0
    wrong = run("trade", "flatten", "UPP", "--operator", "alice")
    assert wrong.exit_code == 1 and json.loads(wrong.stdout)["not_held"] == ["UPP"] and "UP" in fake.positions()
    right = run("trade", "flatten", "up", "--operator", "alice")
    assert right.exit_code == 0 and fake.positions() == {}


def test_an_order_that_would_open_it_again_is_named(practice: tuple[FakeBroker, list[str]]) -> None:
    fake, _ = practice
    assert run(*STEP, "--symbol", "UP").exit_code == 0
    fake.fills_at_once = False
    more = run(*STEP, "--symbol", "UP", "--weight", "0.03")  # and the market is closed
    assert more.exit_code == 0, more.output
    fake.fills_at_once = True
    done = run("trade", "flatten", "UP", "--operator", "alice")
    [waits] = json.loads(done.stdout)["still_open"]
    assert done.exit_code == 1 and (waits["side"], waits["symbol"]) == ("buy", "UP") and fake.positions() == {}
    assert run("trade", "cancel", waits["order_id"]).exit_code == 0
    fake.positions = lambda: {"UP": D(1)}  # type: ignore[method-assign]
    left = run("trade", "flatten", "--operator", "alice")
    assert left.exit_code == 1 and json.loads(left.stdout)["still_open"] == []  # held, and not by our orders


def test_serving_beyond_this_machine_needs_a_token() -> None:
    refused = run("app", "serve", "--host", "0.0.0.0")  # noqa: S104
    assert refused.exit_code != 0 and "token" in (refused.output + str(refused.exception)).lower()


def test_the_settings_of_whoever_runs_the_tests_are_not_the_tests() -> None:
    """With a token exported, as the Docker file asks, the test above served on every address and never came back."""
    test = f"{__file__}::test_serving_beyond_this_machine_needs_a_token"
    env = {**os.environ, "QR_API_TOKEN": "t" * 32, "QR_EXECUTION__MODE": "nonsense", "QR_DATA_DIR": "/not/there"}
    command = [sys.executable, "-m", "pytest", "-q", test]
    done = subprocess.run(command, env=env, capture_output=True, text=True, timeout=90, check=False)
    assert done.returncode == 0, done.stdout + done.stderr
