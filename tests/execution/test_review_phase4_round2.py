"""Phase 4 review, round 2 (``.agent/reviews/phase4-round2.md``), what has no better place. The step's findings are in
``test_session.py``, those about halting in ``test_halting.py``, the commands' in ``tests/app/test_cli.py``."""

from __future__ import annotations

from datetime import timedelta
from decimal import Decimal
from pathlib import Path
from typing import Any

import pytest
from pydantic import ValidationError

from quantradar.core.clock import SimClock
from quantradar.core.config import LIVE_OPT_IN_VAR, Settings
from quantradar.core.types import AssetClass, Decision, ExecutionMode, OrderStatus, Side
from quantradar.execution.admission import CertificationOverride
from quantradar.execution.hitl import ApprovalError
from quantradar.execution.modes import LiveConfirmation
from quantradar.execution.risk import Quote, RiskHistory
from quantradar.execution.runtime import ExecutionRuntime, build_runtime
from quantradar.execution.snapshots import Account, account_portfolio, seen_portfolio
from quantradar.execution.store import ExecutionStore
from quantradar.execution.wire import Balance
from tests.execution.helpers import (
    LIVE_ENV,
    NOW,
    PARAMS_HASH,
    D,
    FakeBroker,
    FakeCertifications,
    certified,
    engine,
    intent,
    live_settings,
    market,
    portfolio,
    runtime,
)

PAPER = ExecutionMode.PAPER
EQUITY, CRYPTO = AssetClass.EQUITY, AssetClass.CRYPTO


def names(decision: Any) -> set[str]:
    return {r.rule for r in decision.failed}


# ---------------------------------------------------------------------- R4r2-05: money that the prices are not in
@pytest.mark.parametrize("quote", ["EUR", "JPY", "BTC"])
def test_an_account_that_is_not_in_dollars_is_refused(quote: str) -> None:
    with pytest.raises(ValidationError, match="ccxt_quote"):
        Settings(execution={"ccxt_quote": quote})  # type: ignore[arg-type]
    assert Settings(execution={"ccxt_quote": "USDT"}).execution.ccxt_quote == "USDT"  # type: ignore[arg-type]


# ---------------------------------------------------------------------- R4r2-06: an account that is not asked
def shares(worth: float, number: str = "PA-1", **held: float) -> Account:
    return Account(EQUITY, Balance(D(0), D(str(worth))), {s: D(str(q)) for s, q in held.items()}, f"alpaca {number}")


def coins(worth: float) -> Account:
    return Account(CRYPTO, Balance(D(0), D(str(worth))), {}, "kraken key 1")


def test_an_account_without_its_keys_here_is_no_loss(tmp_path: Path) -> None:
    store = ExecutionStore(tmp_path / "execution.db")

    def book(at: Any, **accounts: Account) -> Any:
        return account_portfolio(store, accounts, 0, at, {}, mode=PAPER)

    both = book(NOW, alpaca=shares(100_000), ccxt=coins(50_000))
    assert (both.equity, both.high_water_mark) == (150_000, 150_000)
    later = NOW + timedelta(minutes=5)
    one = book(later, alpaca=shares(99_000))  # the terminal without the exchange's keys
    assert (one.equity, one.start_of_day_equity, one.high_water_mark) == (99_000, 100_000, 100_000)
    assert "drawdown_breaker" not in names(engine().evaluate(intent(mode=PAPER), one, market(now=later), PAPER, later))
    again = book(later, alpaca=shares(99_000), ccxt=coins(45_000))  # and what both fell is still known
    assert (again.start_of_day_equity, again.high_water_mark) == (150_000, 150_000)
    tomorrow = NOW + timedelta(days=1)
    assert book(tomorrow, alpaca=shares(98_000), ccxt=coins(45_000)).start_of_day_equity == 144_000
    other = book(tomorrow, alpaca=shares(10_000, "PA-2"))  # a reset paper account is another one
    assert (other.start_of_day_equity, other.high_water_mark) == (10_000, 10_000)


# ---------------------------------------------------------------------- R4r2-09, R4r2-10: what may not stop a way out
def test_a_way_out_is_not_asked_about_the_volume() -> None:
    held = portfolio(positions={"AAPL": (15, 100.0)})
    for adv in (1400.0, 0.0):  # 1.07% of a day, or nobody knows
        out = engine().evaluate(
            intent(side=Side.SELL, quantity=15), held, market(adv=adv), ExecutionMode.SHADOW, NOW, RiskHistory()
        )
        assert out.decision is Decision.APPROVE, names(out)
        into = engine().evaluate(intent(quantity=15), portfolio(), market(adv=adv), ExecutionMode.SHADOW, NOW)
        assert into.decision is Decision.REQUIRE_CONFIRMATION and names(into) == {"participation"}


def test_a_position_without_a_price_stops_what_opens_and_nothing_else(tmp_path: Path) -> None:
    """An exchange that does not say what the account is worth: the coin nobody quotes counts as nothing. That is no
    loss of half the account, so nothing halts, and nothing is sold for it."""
    store, quotes = ExecutionStore(tmp_path / "execution.db"), {"BTC": Quote(D(100), NOW)}
    account = Account(CRYPTO, Balance(D(50_000)), {"BTC": D(100), "ODD": D(1000)}, "kraken key 1")
    whole = {"ccxt": account}
    priced = account_portfolio(store, whole, 0, NOW, {**quotes, "ODD": Quote(D(40), NOW)}, mode=PAPER)
    assert priced.priced and priced.equity == 100_000
    book = account_portfolio(store, whole, 0, NOW, quotes, mode=PAPER)
    assert not book.priced and book.equity == 60_000
    prices = market({"BTC": 100.0})
    buy = intent("BTC", mode=PAPER, asset_class=CRYPTO)
    into = engine().evaluate(buy, book, prices, PAPER, NOW)
    assert names(into) == {"fresh_marks"} and not into.engage_kill_switch and into.history.reduce_only_session is None
    out = engine().evaluate(buy.model_copy(update={"side": Side.SELL}), book, prices, PAPER, NOW)
    assert out.decision is Decision.APPROVE and not out.engage_kill_switch
    assert account_portfolio(store, whole, 0, NOW, {**quotes, "ODD": Quote(D(40), NOW)}, mode=PAPER).equity == 100_000


def waiting_in_live(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, certifications: FakeCertifications
) -> tuple[ExecutionRuntime, FakeBroker, str]:
    """A strategy's order that waits for a person, and the runtime of whoever approves it: another process."""
    fake, s = FakeBroker(live=True, fills_at_once=True), live_settings(monkeypatch, tmp_path, confirm_required=True)
    kw: dict[str, Any] = {
        "data_dir": tmp_path, "clock": SimClock(NOW), "adapters": {"live:alpaca": fake},
        "env": {**LIVE_ENV, LIVE_OPT_IN_VAR: "true"}, "certifications": certifications,
    }  # fmt: skip
    asked = build_runtime(s, **kw).service.submit_intent(intent(mode=ExecutionMode.LIVE), portfolio(), market(), NOW)
    assert asked.approval_id is not None
    monkeypatch.setattr("quantradar.execution.modes.state_dir_blockers", lambda *a, **k: [])
    return build_runtime(s, confirmation=LiveConfirmation("alice", "ACC-1", NOW), **kw), fake, asked.approval_id


def test_a_strategys_order_can_be_approved_in_live(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    rt, fake, approval = waiting_in_live(tmp_path, monkeypatch, FakeCertifications(certified(tmp_path)))
    with pytest.raises(ApprovalError, match="was not admitted"):  # nobody asked here whether it may trade
        rt.service.approve(approval, "alice", portfolio(), market(), NOW)
    assert rt.gate.admit_as_ordered(rt.approvals.open_for_decision(approval, NOW).intent) == []
    out = rt.service.approve(approval, "alice", portfolio(), market(), NOW)
    assert out.order is not None and out.order.status is OrderStatus.FILLED and len(fake.submitted) == 1


def test_without_its_certification_it_cannot(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    rt, fake, approval = waiting_in_live(tmp_path, monkeypatch, FakeCertifications(certified(tmp_path, verdict="FAIL")))
    order = rt.approvals.open_for_decision(approval, NOW).intent
    assert ["FAIL, not PASS" in b for b in rt.gate.admit_as_ordered(order)] == [True]
    other = CertificationOverride("momentum", "1+test", "another", "alice", "I know it")
    assert rt.gate.admit_as_ordered(order, override=other) != []
    mine = CertificationOverride("momentum", "1+test", PARAMS_HASH, "alice", "I know it")
    assert rt.gate.admit_as_ordered(order, override=mine) == [] and fake.submitted == []
    assert rt.service.approve(approval, "alice", portfolio(), market(), NOW).order is not None


# ---------------------------------------------------------------------- the minors that were worth it
def test_the_order_rate_is_each_strategys_own() -> None:
    """SPEC 4.4: 30 a minute, each by itself; agents all together."""
    eng, hist = engine(strategy_orders_per_min=2, agent_orders_per_min=1), RiskHistory()

    def ask(n: int, who: str, **kw: Any) -> set[str]:
        nonlocal hist
        one = intent(quantity=1 + n, strategy_id=who, **kw)
        out = eng.evaluate(one, portfolio(), market(), ExecutionMode.SHADOW, NOW, hist)
        hist = out.history
        return names(out)

    assert not any("rate_per_min" in ask(n, "one") for n in range(2))
    assert "rate_per_min" in ask(2, "one") and "rate_per_min" not in ask(3, "two")
    from quantradar.core.types import Origin

    assert "rate_per_min" not in ask(4, "an agent", origin=Origin.AGENT)
    assert "rate_per_min" in ask(5, "another agent", origin=Origin.AGENT)


# ---------------------------------------------------------------------- R5-01: the book as it was last seen
def test_the_book_that_was_seen_moves_with_fills_and_prices(tmp_path: Path) -> None:
    fake = FakeBroker(fills_at_once=True)
    rt = runtime(tmp_path, mode=PAPER, env=LIVE_ENV, clock=SimClock(NOW), adapters={"paper:alpaca": fake})
    assert seen_portfolio(rt.store, PAPER, NOW, {}) is None  # nobody has asked yet
    fake.worth, fake.held = Balance(D(9_000), D(10_000), D(10_100)), {"MSFT": D(10)}
    quotes = {"MSFT": Quote(D(100), NOW)}
    asked = account_portfolio(rt.store, rt.oms.accounts(), rt.service.last_fill(), NOW, quotes, mode=PAPER)
    seen = seen_portfolio(rt.store, PAPER, NOW, {})
    assert seen == asked and (seen.equity, seen.start_of_day_equity) == (10_000, 10_100)
    bought = rt.service.submit_intent(intent(mode=PAPER), portfolio(), market(), NOW)  # 10 AAPL at 100
    assert bought.order is not None and bought.order.status is OrderStatus.FILLED
    soon = NOW + timedelta(minutes=1)
    moved = seen_portfolio(rt.store, PAPER, soon, {"AAPL": Quote(D(90), soon), "MSFT": Quote(D(110), soon)})
    assert moved is not None and moved.as_of == NOW and moved.quantity("AAPL") == 10
    assert (moved.cash, moved.equity) == (D(8_000), D(10_000))  # ten dollars a share down in one, up in the other
    assert moved.fills == rt.service.last_fill() and sum((p.notional for p in moved.positions.values()), D(0)) == 2_000
    old = seen_portfolio(rt.store, PAPER, soon, {"MSFT": Quote(Decimal(1), NOW - timedelta(days=1))})
    assert old is not None and old.positions["MSFT"].price == 100  # an older price does not replace a newer one
    tomorrow = seen_portfolio(rt.store, PAPER, NOW + timedelta(days=1), {})
    assert tomorrow is not None and tomorrow.start_of_day_equity == 10_000  # the day began with what was last seen
