"""P4-02: the deterministic risk engine (SPEC 4.4, "Default risk rules"; VR-3).

Every rule has a failing case, with its hard or soft consequence; the engine is shown to be pure (no I/O,
no clock, no hidden state) and deterministic, ids included, by a property test.
"""

from __future__ import annotations

import ast
import builtins
import socket
import time
from datetime import timedelta
from decimal import Decimal
from pathlib import Path
from typing import Any

import pytest
from hypothesis import HealthCheck, given, settings
from hypothesis import strategies as st

from quantradar.core.types import AssetClass, Decision, ExecutionMode, OrderType, Origin, Side
from quantradar.execution.risk import (
    Confirmation,
    MarketSnapshot,
    PortfolioSnapshot,
    Quote,
    RiskEngine,
    RiskHistory,
)
from quantradar.execution.risk.engine import RiskDecision
from tests.execution.helpers import NOW, PERMISSIVE, engine, intent, limits, market, portfolio

RISK_DIR = Path(__file__).resolve().parents[2] / "src" / "quantradar" / "execution" / "risk"
SHADOW = ExecutionMode.SHADOW


SOFT = frozenset({"agent_origin", "confirm_required", "max_open_positions", "participation"})
MEASURED = {"max_open_positions", "participation"}


def shown(i: Any, quantity: Any = 10**9, rules: frozenset[str] = SOFT, price: Any = 100) -> Confirmation:
    """An approval by someone who saw these soft rules broken, those that measure something by any amount, for an order
    of up to ``quantity`` at about ``price``."""
    seen = {r: float("inf") if r in MEASURED else None for r in rules}
    return Confirmation(seen, i.side, Decimal(quantity), Decimal(price))


def run(
    e: RiskEngine,
    i: Any,
    p: PortfolioSnapshot | None = None,
    m: MarketSnapshot | None = None,
    *,
    now: Any = NOW,
    history: RiskHistory | None = None,
    confirmed: bool | Confirmation = False,
) -> RiskDecision:
    seen = shown(i) if confirmed is True else confirmed or None
    return e.evaluate(i, p or portfolio(), m or market(), SHADOW, now, history, confirmed=seen)


def permissive(**kw: Any) -> RiskEngine:
    return engine(**{**PERMISSIVE, **kw})


def failed(d: RiskDecision) -> dict[str, bool]:
    return {r.rule: r.hard for r in d.failed}


# ---------------------------------------------------------------------- one case per rule
CASES: dict[str, tuple[dict[str, Any], dict[str, Any], dict[str, Any], dict[str, Any], Decision, str]] = {
    # name: (limits, portfolio kwargs, market kwargs, intent kwargs, decision, failing rule)
    "order notional": ({"max_order_notional_pct": 0.005}, {}, {}, {}, Decision.REJECT, "max_order_notional"),
    "position weight": (
        {"max_position_weight": 0.05},
        {"positions": {"AAPL": (40, 100.0)}},
        {},
        {"quantity": 20},
        Decision.REJECT,
        "max_position_weight",
    ),
    "gross exposure": (
        {"max_gross_exposure": 0.5},
        {"positions": {"MSFT": (450, 100.0)}},
        {"prices": {"AAPL": 100.0, "MSFT": 100.0}},
        {"quantity": 60},
        Decision.REJECT,
        "max_gross_exposure",
    ),
    "net exposure": (
        {"max_net_exposure": 0.3},
        {"positions": {"MSFT": (300, 100.0)}},
        {"prices": {"AAPL": 100.0, "MSFT": 100.0}},
        {"quantity": 10},
        Decision.REJECT,
        "max_net_exposure",
    ),
    "sector cap": (
        {"max_sector_weight": 0.2, "sectors": {"AAPL": "tech", "MSFT": "tech"}},
        {"positions": {"MSFT": (150, 100.0)}},
        {"prices": {"AAPL": 100.0, "MSFT": 100.0}},
        {"quantity": 60},
        Decision.REJECT,
        "sector_cap",
    ),
    "crypto cap": (
        {"max_crypto_weight": 0.1},
        {},
        {"prices": {"BTC": 60_000.0}},
        {"symbol": "BTC", "quantity": 0.2, "asset_class": AssetClass.CRYPTO},
        Decision.REJECT,
        "crypto_cap",
    ),
    "open positions (soft)": (
        {"max_open_positions": 2},
        {"positions": {"MSFT": (1, 100.0), "GOOG": (1, 100.0)}},
        {"prices": {"AAPL": 100.0, "MSFT": 100.0, "GOOG": 100.0}},
        {},
        Decision.REQUIRE_CONFIRMATION,
        "max_open_positions",
    ),
    "daily loss": (
        {"daily_loss_limit_pct": 0.02},
        {"equity": 97_000, "sod": 100_000},
        {},
        {},
        Decision.REJECT,
        "daily_loss",
    ),
    "drawdown breaker": (
        {"rolling_drawdown_pct": 0.10},
        {"equity": 100_000, "hwm": 120_000},
        {},
        {},
        Decision.REJECT,
        "drawdown_breaker",
    ),
    "stale quote": ({}, {}, {"age_s": 120}, {}, Decision.REJECT, "fresh_quote"),
    "market order notional": (
        {"market_order_max_notional_pct": 0.005},
        {},
        {},
        {},
        Decision.REJECT,
        "market_order_notional",
    ),
    "limit price collar": (
        {"collar_bps": 50.0, "collar_atr_mult": 1.0},
        {},
        {"atr": 2.0},
        {"order_type": OrderType.LIMIT, "limit_price": 110.0},
        Decision.REJECT,
        "price_collar_limit",
    ),
    "participation (soft)": (
        {"max_adv_participation": 0.01},
        {},
        {"adv": 500.0},
        {},
        Decision.REQUIRE_CONFIRMATION,
        "participation",
    ),
    "volume unknown (soft)": ({}, {}, {"adv": 0.0}, {}, Decision.REQUIRE_CONFIRMATION, "participation"),
    "deny list": ({"symbol_denylist": ["AAPL"]}, {}, {}, {}, Decision.REJECT, "symbol_lists"),
    "allow list": ({"symbol_allowlist": ["MSFT"]}, {}, {}, {}, Decision.REJECT, "symbol_lists"),
    "market closed": ({}, {}, {"open_": False}, {}, Decision.REJECT, "session"),
    "agent origin (soft)": ({}, {}, {}, {"origin": Origin.AGENT}, Decision.REQUIRE_CONFIRMATION, "agent_origin"),
    "no shorting": ({"allow_shorting": False}, {}, {}, {"side": Side.SELL}, Decision.REJECT, "shorting"),
    "mode mismatch": ({}, {}, {}, {"mode": ExecutionMode.PAPER}, Decision.REJECT, "mode"),
    "no equity": ({}, {"equity": 0}, {}, {}, Decision.REJECT, "equity"),
    "no quote": ({}, {}, {"prices": {"MSFT": 100.0}}, {}, Decision.REJECT, "sizing"),
}


@pytest.mark.parametrize("name", sorted(CASES))
def test_each_rule_fails_with_its_consequence(name: str) -> None:
    lim, pkw, mkw, ikw, expected, rule = CASES[name]
    d = run(permissive(**lim), intent(**ikw), portfolio(**pkw), market(**mkw))
    assert d.decision is expected, (name, d.failed)
    assert rule in failed(d)
    assert failed(d)[rule] is (expected is Decision.REJECT)  # hard rules reject; soft ones ask a human
    assert (d.approved is None) is (expected is not Decision.APPROVE)
    assert d.event.context_bundle is not None  # anything not approved carries its bundle


def test_the_permissive_baseline_approves() -> None:
    d = run(permissive(), intent())
    assert d.decision is Decision.APPROVE and d.approved is not None and not d.failed


def test_reducing_orders_pass_the_exposure_rules_they_would_otherwise_trip() -> None:
    held = portfolio(positions={"AAPL": (80, 100.0)})  # 8% against a 5% cap
    e = permissive(max_position_weight=0.05, max_gross_exposure=0.05, max_net_exposure=0.05)
    assert run(e, intent(quantity=10), held).decision is Decision.REJECT  # adding
    assert run(e, intent(side=Side.SELL, quantity=10), held).decision is Decision.APPROVE  # reducing
    flip = run(e, intent(side=Side.SELL, quantity=160), held)  # through flat to short: not a reduction
    assert flip.decision is Decision.REJECT


def test_crypto_ignores_the_equity_session_and_an_unknown_session_is_closed() -> None:
    crypto = intent(symbol="BTC", quantity=0.01, asset_class=AssetClass.CRYPTO)
    assert run(permissive(), crypto, m=market({"BTC": 60_000.0}, open_=False)).decision is Decision.APPROVE
    unknown = market()
    d = run(permissive(), intent(), m=MarketSnapshot(NOW, quotes=unknown.quotes, adv=unknown.adv, atr=unknown.atr))
    assert "session" in failed(d) and d.decision is Decision.REJECT


def test_a_quote_from_the_future_is_not_fresh() -> None:
    d = run(permissive(), intent(), m=market(age_s=-5))
    assert "fresh_quote" in failed(d)


def test_a_limit_inside_the_collar_passes() -> None:
    d = run(permissive(), intent(order_type=OrderType.LIMIT, limit_price=101.0), m=market(atr=2.0))
    assert d.decision is Decision.APPROVE


# ---------------------------------------------------------------------- rules that need history
def test_the_daily_loss_limit_makes_the_rest_of_the_session_reduce_only() -> None:
    e = permissive(daily_loss_limit_pct=0.02)
    tripped = run(e, intent(), portfolio(97_000, sod=100_000))
    assert tripped.decision is Decision.REJECT and tripped.history.reduce_only_session == NOW.date()
    later = NOW + timedelta(hours=1)
    recovered = run(
        e, intent(quantity=5), portfolio(99_500, sod=100_000), m=market(now=later), now=later, history=tripped.history
    )
    assert recovered.decision is Decision.REJECT and "daily_loss" in failed(recovered)
    reduce = run(
        e,
        intent(side=Side.SELL, quantity=5),
        portfolio(99_500, {"AAPL": (10, 100.0)}, sod=100_000),
        m=market(now=later),
        now=later,
        history=tripped.history,
    )
    assert reduce.decision is Decision.APPROVE
    tomorrow = NOW + timedelta(days=1)
    fresh = run(
        e,
        intent(quantity=6),
        portfolio(99_500, sod=99_500),
        m=market(now=tomorrow),
        now=tomorrow,
        history=tripped.history,
    )
    assert fresh.decision is Decision.APPROVE


def test_the_drawdown_breaker_asks_for_the_kill_switch() -> None:
    d = run(permissive(rolling_drawdown_pct=0.10), intent(), portfolio(100_000, hwm=120_000))
    assert d.engage_kill_switch and d.decision is Decision.REJECT
    assert not run(permissive(), intent()).engage_kill_switch


def test_rate_limits_count_per_origin_and_per_minute() -> None:
    e = permissive(strategy_orders_per_min=2, duplicate_window_s=0)
    hist = RiskHistory()
    decisions = []
    for k in range(3):
        d = run(e, intent(quantity=10 + k), now=NOW + timedelta(seconds=k), history=hist)
        hist = d.history
        decisions.append(d.decision)
    assert decisions == [Decision.APPROVE, Decision.APPROVE, Decision.REJECT]
    assert "rate_per_min" in failed(run(e, intent(quantity=20), now=NOW + timedelta(seconds=5), history=hist))
    human = run(e, intent(quantity=21, origin=Origin.HUMAN), now=NOW + timedelta(seconds=5), history=hist)
    assert "rate_per_min" not in failed(human)  # a person's orders are not rate-limited with the strategy's
    later = NOW + timedelta(seconds=70)
    assert run(e, intent(quantity=30), m=market(now=later), now=later, history=hist).decision is Decision.APPROVE


def test_agents_also_have_a_daily_cap() -> None:
    e = permissive(agent_orders_per_min=100, agent_orders_per_day=3, duplicate_window_s=0)
    hist = RiskHistory()
    for k in range(3):
        t = NOW + timedelta(minutes=k)
        hist = run(e, intent(quantity=10 + k, origin=Origin.AGENT), m=market(now=t), now=t, history=hist).history
    t = NOW + timedelta(minutes=10)
    d = run(e, intent(quantity=50, origin=Origin.AGENT), m=market(now=t), now=t, history=hist)
    assert "rate_per_day" in failed(d) and d.decision is Decision.REJECT


def test_consecutive_rejects_lock_the_origin_out() -> None:
    e = permissive(reject_lockout_after=3, reject_lockout_s=900, symbol_denylist=["TSLA"], duplicate_window_s=0)
    hist = RiskHistory()
    for k in range(3):
        t = NOW + timedelta(seconds=k)
        d = run(e, intent("TSLA", quantity=1 + k), m=market({"TSLA": 100.0}, now=t), now=t, history=hist)
        assert d.decision is Decision.REJECT
        hist = d.history
    until = NOW + timedelta(seconds=2) + timedelta(seconds=900)
    assert hist.locked_out("strategy:momentum", until - timedelta(seconds=1)) == until
    assert hist.locked_out("strategy:momentum", until) is None and hist.locked_out("strategy:other", NOW) is None
    t = NOW + timedelta(seconds=10)
    locked = run(e, intent(), m=market(now=t), now=t, history=hist)  # a valid order, but locked out
    assert locked.decision is Decision.REJECT and "lockout" in failed(locked)
    human = run(e, intent(origin=Origin.HUMAN), m=market(now=t), now=t, history=hist)
    assert human.decision is Decision.APPROVE  # the lockout is one sender's
    other = run(e, intent(strategy_id="other"), m=market(now=t), now=t, history=hist)
    assert other.decision is Decision.APPROVE
    t = NOW + timedelta(seconds=903)
    assert run(e, intent(), m=market(now=t), now=t, history=hist).decision is Decision.APPROVE


def test_the_same_order_again_within_the_window_is_a_duplicate() -> None:
    e = permissive(duplicate_window_s=60)
    first = run(e, intent())
    again = run(
        e, intent(), now=NOW + timedelta(seconds=30), m=market(now=NOW + timedelta(seconds=30)), history=first.history
    )
    assert "duplicate" in failed(again) and again.decision is Decision.REJECT
    same_id = intent()
    one = run(e, same_id)
    assert "duplicate" not in failed(run(e, same_id, history=one.history))  # a retry of one intent is not a copy
    later = NOW + timedelta(seconds=61)
    assert "duplicate" not in failed(run(e, intent(), now=later, m=market(now=later), history=first.history))


# ---------------------------------------------------------------------- confirmation
def test_a_confirmation_satisfies_soft_rules_never_hard_ones() -> None:
    soft = run(permissive(max_adv_participation=0.0001), intent(origin=Origin.AGENT), confirmed=True)
    assert soft.decision is Decision.APPROVE and soft.approved is not None
    hard = run(permissive(symbol_denylist=["AAPL"]), intent(origin=Origin.AGENT), confirmed=True)
    assert hard.decision is Decision.REJECT


def test_confirm_required_mode_sends_every_order_to_a_human() -> None:
    d = run(engine(**PERMISSIVE, confirm_required=True), intent())
    assert d.decision is Decision.REQUIRE_CONFIRMATION and "confirm_required" in failed(d)


def test_sizing_by_target_weight() -> None:
    weighted = intent(quantity=None, target_weight=Decimal("0.05"))
    d = run(permissive(), weighted)
    assert d.approved is not None and d.approved.quantity == Decimal(50)  # 5% of 100k at 100
    wrong_side = intent(quantity=None, target_weight=Decimal("0.05"), side=Side.SELL)
    assert "sizing" in failed(run(permissive(), wrong_side))


# ---------------------------------------------------------------------- purity and determinism
def test_the_risk_package_imports_nothing_that_does_io() -> None:
    allowed = {
        "__future__",
        "collections",
        "dataclasses",
        "datetime",
        "decimal",
        "hashlib",
        "hmac",
        "json",
        "math",
        "secrets",
        "types",
        "typing",
        "quantradar",
    }
    files = [*sorted(RISK_DIR.glob("*.py")), RISK_DIR.parent / "symbols.py"]
    assert {f.name for f in files} >= {"engine.py", "rules.py", "approved.py", "snapshots.py"}
    for path in files:
        tree = ast.parse(path.read_text())
        for node in ast.walk(tree):
            if isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute):
                assert node.func.attr not in ("now", "today", "utcnow", "time", "urandom"), (path.name, node.lineno)
            if isinstance(node, ast.Attribute):
                assert node.attr != "environ", (path.name, node.lineno)
            if isinstance(node, ast.Name):
                assert node.id not in ("open", "print", "input"), (path.name, node.lineno)
            names = (
                [a.name for a in node.names]
                if isinstance(node, ast.Import)
                else [node.module or ""]
                if isinstance(node, ast.ImportFrom)
                else []
            )
            for name in names:
                top = name.split(".")[0]
                assert top in allowed, f"{path.name} imports {name}"
                if top == "quantradar":
                    pure = ("quantradar.core.", "quantradar.execution.risk", "quantradar.execution.symbols")
                    assert name.startswith(pure), f"{path.name}: {name}"
                    assert name not in ("quantradar.core.clock", "quantradar.core.audit", "quantradar.core.storage")


def test_evaluation_does_no_io_and_reads_no_clock(monkeypatch: pytest.MonkeyPatch) -> None:
    def boom(*a: Any, **k: Any) -> Any:
        raise AssertionError("the risk engine must not do I/O or read a clock")

    e = permissive(max_open_positions=1)
    i, p, m = intent(), portfolio(positions={"MSFT": (1, 100.0)}), market({"AAPL": 100.0, "MSFT": 100.0})
    monkeypatch.setattr(builtins, "open", boom)
    monkeypatch.setattr(socket, "socket", boom)
    monkeypatch.setattr(time, "time", boom)
    monkeypatch.setattr(time, "monotonic", boom)
    d = run(e, i, p, m)
    assert d.decision is Decision.REQUIRE_CONFIRMATION


money = st.decimals(min_value=Decimal("1"), max_value=Decimal("1000"), places=2)


@settings(max_examples=150, deadline=None, suppress_health_check=[HealthCheck.too_slow])
@given(
    equity=st.integers(1_000, 1_000_000),
    held=st.integers(-500, 500),
    qty=st.integers(1, 2_000),
    price=money,
    age=st.integers(-10, 200),
    side=st.sampled_from(list(Side)),
    origin=st.sampled_from([Origin.STRATEGY, Origin.AGENT, Origin.HUMAN]),
    order_type=st.sampled_from([OrderType.MARKET, OrderType.LIMIT]),
    offset=st.decimals(min_value=Decimal("-5"), max_value=Decimal("5"), places=2),
    open_=st.booleans(),
    confirmed=st.booleans(),
    cap=st.floats(0.001, 2.0),
)
def test_identical_inputs_give_identical_decisions(
    equity: int,
    held: int,
    qty: int,
    price: Decimal,
    age: int,
    side: Side,
    origin: Origin,
    order_type: OrderType,
    offset: Decimal,
    open_: bool,
    confirmed: bool,
    cap: float,
) -> None:
    e = RiskEngine(limits(max_order_notional_pct=cap, allow_shorting=True, max_position_weight=cap * 2))
    limit = price + offset if order_type is OrderType.LIMIT and price + offset > 0 else None
    i = intent(
        side=side,
        quantity=qty,
        origin=origin,
        order_type=order_type if limit is not None else OrderType.MARKET,
        limit_price=None if limit is None else float(limit),
    )
    p = portfolio(equity, {"AAPL": (held, float(price))} if held else None)
    m = MarketSnapshot(
        NOW,
        quotes={"AAPL": Quote(last=price, ts=NOW - timedelta(seconds=age))},
        atr={"AAPL": 1.0},
        adv={"AAPL": 100_000.0},
        session_open={"AAPL": open_},
    )
    hist = RiskHistory()
    seen = shown(i, price=price if limit is None else limit) if confirmed else None
    a = e.evaluate(i, p, m, SHADOW, NOW, hist, confirmed=seen)
    b = e.evaluate(i.model_copy(deep=True), p, m, SHADOW, NOW, hist, confirmed=seen)
    assert a.event.model_dump_json() == b.event.model_dump_json()  # ids, rule results, bundle: all equal
    assert a.approved == b.approved and a.history == b.history and a.engage_kill_switch == b.engage_kill_switch
    hard = any(r.hard for r in a.failed)
    if a.decision is Decision.APPROVE:
        assert not hard and a.approved is not None and (confirmed or not a.failed)
    elif a.decision is Decision.REJECT:
        assert hard and a.approved is None
    else:
        assert not hard and a.failed and a.approved is None
        assert not confirmed or {r.rule for r in a.failed} & {"as_shown"} or any(r.value is None for r in a.failed)


# ---------------------------------------------------------------------- the shipped configuration
def test_the_shipped_risk_file_documents_every_default_and_loads_as_a_config() -> None:
    import yaml

    from quantradar.core.config import RiskLimitsSettings, load_settings

    path = RISK_DIR.parents[3] / "config" / "risk.yaml"
    shipped = yaml.safe_load(path.read_text())["execution"]["risk"]
    assert set(shipped) == set(RiskLimitsSettings.model_fields)
    assert RiskLimitsSettings.model_validate(shipped) == RiskLimitsSettings()
    assert load_settings(path).execution.risk == RiskLimitsSettings()
