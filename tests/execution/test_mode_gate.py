"""P4-01: the execution-mode gate (SPEC 4.4, layer 3; VR-3).

SHADOW is the default and never leaves the machine. LIVE needs every one of: ``execution.mode`` LIVE, the
process opt-in, a typed confirmation of the configured account, the live credentials, a clear kill switch and,
for a strategy's orders, a PASS certification or a logged override. Each missing condition has its own
failing path here, and in each the order is refused before any adapter sees it. No test sets the opt-in in
the process environment beyond validating a ``Settings`` object: the gate reads an injected environment.
"""

from __future__ import annotations

import os
import shutil
from dataclasses import dataclass, field
from datetime import timedelta
from pathlib import Path
from typing import Any

import pytest
from pydantic import ValidationError
from typer.testing import CliRunner

from quantradar.app.cli import app
from quantradar.core.audit import AuditVault
from quantradar.core.clock import SimClock
from quantradar.core.config import LIVE_OPT_IN_VAR, Settings
from quantradar.core.types import AssetClass, ExecutionMode, OrderStatus, Side
from quantradar.execution.admission import MAX_DATA_AGE, CertificationOverride
from quantradar.execution.killswitch import KillSwitch
from quantradar.execution.modes import (
    ROUTES,
    ExecutionModeGate,
    LiveConfirmation,
    state_dir_blockers,
)
from quantradar.execution.oms import OMS
from quantradar.execution.risk import ApprovedOrder
from quantradar.execution.store import ExecutionStore
from quantradar.quant.audit.trials import params_hash
from tests.execution.helpers import (
    LIVE_ENV,
    NOW,
    PARAMS,
    PARAMS_HASH,
    PERMISSIVE,
    FakeBroker,
    FakeCertifications,
    certified,
    engine,
    intent,
    live_settings,
    market,
    portfolio,
    runtime,
    settings,
)

OPTED_IN = {**LIVE_ENV, LIVE_OPT_IN_VAR: "true"}
EQUITY, CRYPTO = AssetClass.EQUITY, AssetClass.CRYPTO


@dataclass
class Strat:
    """What ``admit`` needs of a strategy: its id, version and parameters."""

    id: str = "momentum"
    version: str = "1+test"
    params: Any = field(default_factory=lambda: _Params(PARAMS))


class _Params:
    def __init__(self, values: dict[str, Any]) -> None:
        self.values = values

    def model_dump(self, mode: str = "python") -> dict[str, Any]:
        return dict(self.values)


@dataclass
class World:
    gate: ExecutionModeGate
    oms: OMS
    kill: KillSwitch
    adapter: FakeBroker
    certs: FakeCertifications
    vault: AuditVault
    clock: SimClock


def world(
    tmp_path: Path,
    s: Settings,
    *,
    env: dict[str, str] | None = None,
    confirmation: LiveConfirmation | None = None,
    verdict: str | None = "PASS",
    **says: Any,
) -> World:
    store = ExecutionStore(tmp_path / "execution.db")
    vault = AuditVault(tmp_path / "audit.db")
    kill = KillSwitch(tmp_path, store, vault)
    clock = SimClock(NOW)
    certs = FakeCertifications(*([certified(tmp_path, verdict=verdict, **says)] if verdict else []))
    gate = ExecutionModeGate(
        s,
        kill,
        env=OPTED_IN if env is None else env,
        confirmation=confirmation,
        certifications=certs,
        audit=vault,
        clock=clock,
    )
    adapter = FakeBroker("alpaca", live=True)
    oms = OMS(store, gate, audit=vault, env=gate.env, adapters={"live:alpaca": adapter, "paper:alpaca": adapter})
    return World(gate, oms, kill, adapter, certs, vault, clock)


def confirmed(account: str = "ACC-1") -> LiveConfirmation:
    return LiveConfirmation("operator", account, NOW)


def live_order(mode: ExecutionMode = ExecutionMode.LIVE, **kw: Any) -> ApprovedOrder:
    made = intent(mode=mode, **kw)
    decision = engine(**PERMISSIVE).evaluate(made, portfolio(), market({made.symbol: 100.0}), mode, NOW)
    assert decision.approved is not None, decision.failed
    return decision.approved


# ---------------------------------------------------------------------- defaults
def test_the_default_mode_is_shadow_and_routes_to_the_simulator(tmp_path: Path) -> None:
    assert Settings().execution.mode is ExecutionMode.SHADOW
    rt = runtime(tmp_path)
    assert rt.gate.route == "simulated" and ROUTES[ExecutionMode.BACKTEST] == "simulated"
    out = rt.service.submit_intent(intent(), portfolio(), market(), NOW)
    assert out.order is not None and out.order.broker == "simulated" and out.order.status is OrderStatus.ACCEPTED


def test_live_mode_cannot_be_configured_without_the_process_opt_in(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv(LIVE_OPT_IN_VAR, raising=False)
    with pytest.raises(ValidationError, match=LIVE_OPT_IN_VAR):
        Settings(execution={"mode": ExecutionMode.LIVE})


# ---------------------------------------------------------------------- LIVE: every condition met
def test_every_condition_met_routes_to_the_live_adapter(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    w = world(tmp_path, live_settings(monkeypatch, tmp_path), confirmation=confirmed())
    assert w.gate.live_blockers("alpaca") == []
    assert w.gate.admit(Strat(), EQUITY) == []
    order = live_order()
    decision = w.gate.check(order)
    assert decision.allowed and decision.route == "live" and decision.broker == "alpaca"
    event = w.oms.submit(order)
    assert event.status is OrderStatus.ACCEPTED and len(w.adapter.submitted) == 1


# ---------------------------------------------------------------------- LIVE: each missing condition
CASES = {
    "opt-in missing": ({"env": dict(LIVE_ENV)}, "ALLOW_LIVE_TRADING is not exactly 'true'"),
    "opt-in not exactly true": ({"env": {**LIVE_ENV, LIVE_OPT_IN_VAR: "TRUE"}}, "is not exactly 'true'"),
    "no typed confirmation": ({"confirmation": None}, "no live confirmation"),
    "wrong account typed": ({"confirmation": confirmed("ACC-2")}, "does not match execution.live_account_id"),
    "no live credentials": (
        {"env": {LIVE_OPT_IN_VAR: "true", "ALPACA_PAPER_API_KEY": "p", "ALPACA_PAPER_SECRET_KEY": "p"}},
        "live credentials missing: ALPACA_LIVE_API_KEY, ALPACA_LIVE_SECRET_KEY",
    ),
}


@pytest.mark.parametrize("case", sorted(CASES))
def test_each_missing_live_condition_refuses_the_order(
    case: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    kw, expected = CASES[case]
    kw = {"confirmation": confirmed(), **kw}
    w = world(tmp_path, live_settings(monkeypatch, tmp_path), **kw)
    assert w.gate.admit(Strat(), EQUITY) == []
    assert any(expected in r for r in w.gate.live_blockers("alpaca")), w.gate.live_blockers("alpaca")
    event = w.oms.submit(live_order())
    assert event.status is OrderStatus.REJECTED and expected in event.reason
    assert w.adapter.submitted == []  # refused before any adapter


def test_no_configured_account_means_no_typed_id_can_match(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    w = world(tmp_path, live_settings(monkeypatch, tmp_path, live_account_id=None), confirmation=confirmed())
    event = w.oms.submit(live_order())
    assert event.status is OrderStatus.REJECTED and "live_account_id is not set" in event.reason
    assert w.adapter.submitted == []


def test_an_engaged_kill_switch_refuses_live_orders(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    w = world(tmp_path, live_settings(monkeypatch, tmp_path), confirmation=confirmed())
    w.gate.admit(Strat(), EQUITY)
    w.kill.engage("test", "halt")
    event = w.oms.submit(live_order())
    assert event.status is OrderStatus.REJECTED and "kill switch is engaged" in event.reason
    assert w.adapter.submitted == []


def test_a_live_order_from_an_unadmitted_strategy_is_refused(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    w = world(tmp_path, live_settings(monkeypatch, tmp_path), confirmation=confirmed(), verdict=None)
    assert w.gate.live_blockers("alpaca") == []  # everything else holds
    assert "no certification of this version and these parameters" in w.gate.admit(Strat(), EQUITY)[0]
    event = w.oms.submit(live_order())
    assert event.status is OrderStatus.REJECTED and "was not admitted for LIVE" in event.reason
    assert w.adapter.submitted == []


def test_the_ibkr_route_is_never_live(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    w = world(tmp_path, live_settings(monkeypatch, tmp_path, equity_broker="ibkr"), confirmation=confirmed())
    assert any("no live adapter is configured for broker 'ibkr'" in r for r in w.gate.live_blockers("ibkr"))


def test_an_order_approved_for_another_mode_is_refused(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    w = world(tmp_path, live_settings(monkeypatch, tmp_path), confirmation=confirmed())
    w.gate.admit(Strat(), EQUITY)
    event = w.oms.submit(live_order(ExecutionMode.PAPER))
    assert event.status is OrderStatus.REJECTED and "approved for PAPER; the gate is in LIVE" in event.reason
    paper = world(tmp_path / "paper", settings(ExecutionMode.PAPER, tmp_path / "paper"))
    assert "execution.mode is PAPER, not LIVE" in paper.gate.live_blockers("alpaca")
    refused = paper.oms.submit(live_order())
    assert refused.status is OrderStatus.REJECTED and "approved for LIVE; the gate is in PAPER" in refused.reason


def test_conditions_are_checked_again_for_every_order(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    env = dict(OPTED_IN)
    w = world(tmp_path, live_settings(monkeypatch, tmp_path), env=env, confirmation=confirmed())
    w.gate.admit(Strat(), EQUITY)
    assert w.oms.submit(live_order()).status is OrderStatus.ACCEPTED
    env.pop(LIVE_OPT_IN_VAR)  # the operator withdraws the opt-in: the very next order is refused
    second = engine(**PERMISSIVE).evaluate(
        intent(mode=ExecutionMode.LIVE, quantity=11), portfolio(), market(), ExecutionMode.LIVE, NOW
    )
    assert second.approved is not None
    assert w.oms.submit(second.approved).status is OrderStatus.REJECTED and len(w.adapter.submitted) == 1


# ---------------------------------------------------------------------- certification and overrides
def test_admission_needs_a_pass_or_a_logged_override(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    w = world(tmp_path, live_settings(monkeypatch, tmp_path), confirmation=confirmed(), verdict="WARN")
    assert "its latest certification is WARN, not PASS" in w.gate.admit(Strat(), EQUITY)[0]

    def override(version: str = "1+test", params: str = PARAMS_HASH, reason: str = "reviewed") -> CertificationOverride:
        return CertificationOverride("momentum", version, params, "ops", reason)

    need = ["a certification override needs an operator and a reason"]
    assert w.gate.admit(Strat(), EQUITY, override=override(reason="  ")) == need
    for other in (override(version="2+other"), override(params=params_hash({"lookback": 21}))):
        assert "another strategy, version or parameter set" in w.gate.admit(Strat(), EQUITY, override=other)[0]
    assert w.oms.submit(live_order()).status is OrderStatus.REJECTED
    ok = override(reason="reviewed the WARN: thin regime sample")
    assert w.gate.admit(Strat(), EQUITY, override=ok) == []
    logged = [r for r in w.vault.records("certification.override")]
    assert len(logged) == 1 and '"latest_verdict":"WARN"' in logged[0].payload.replace(" ", "")
    assert "reviewed the WARN" in logged[0].payload and '"operator":"ops"' in logged[0].payload.replace(" ", "")
    assert '"lookback":20' in logged[0].payload.replace(" ", "")
    assert w.oms.submit(live_order(quantity=11)).status is OrderStatus.ACCEPTED


def test_a_pass_admits_what_it_was_given_for_and_is_recorded(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    w = world(tmp_path, live_settings(monkeypatch, tmp_path), confirmation=confirmed())
    assert w.gate.admit(Strat(), EQUITY) == []
    assert w.certs.asked == [("momentum", "1+test", PARAMS_HASH, "equity")]
    [record] = w.vault.records("certification.admitted")
    assert '"symbols":["AAPL"]' in record.payload.replace(" ", "") and "vendor:daily" in record.payload


@pytest.mark.parametrize(
    ("order", "says"),
    [
        ({"strategy_params_hash": params_hash({"lookback": 200})}, "was not admitted for LIVE with this version"),
        ({"strategy_params_hash": ""}, "parameters (not given)"),
        ({"strategy_version": "2+other"}, "was not admitted for LIVE with this version"),
        ({"strategy_id": "mean_reversion"}, "was not admitted for LIVE with this version"),
        ({"symbol": "TSLA"}, "was not certified on TSLA (certified on AAPL)"),
    ],
    ids=["other parameters", "parameters not said", "other version", "other strategy", "other symbol"],
)
def test_an_admission_does_not_stretch(
    order: dict[str, Any], says: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """N-f: admitted by id and version alone, a certified parameter set let any other one trade."""
    w = world(tmp_path, live_settings(monkeypatch, tmp_path), confirmation=confirmed())
    assert w.gate.admit(Strat(), EQUITY) == []
    event = w.oms.submit(live_order(**order))
    assert event.status is OrderStatus.REJECTED and says in event.reason
    assert w.adapter.submitted == []
    assert w.oms.submit(live_order()).status is OrderStatus.ACCEPTED  # the certified one still trades


def test_an_equity_certification_does_not_admit_crypto(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    w = world(tmp_path, live_settings(monkeypatch, tmp_path), confirmation=confirmed())
    assert "no certification of this version" in w.gate.admit(Strat(), CRYPTO)[0]
    assert w.certs.asked == [("momentum", "1+test", PARAMS_HASH, "crypto")]
    assert w.gate.admit(Strat(), EQUITY) == []
    crypto = live_order(asset_class=CRYPTO)
    assert any("was not admitted for LIVE" in r and "crypto" in r for r in w.gate.check(crypto).reasons)


OLD = NOW - MAX_DATA_AGE - timedelta(days=1)


@pytest.mark.parametrize(
    ("what", "says"),
    [
        ({"dataset": "my bars + synthetic:gbm"}, "certified on synthetic data (my bars + synthetic:gbm)"),
        ({"dataset": ""}, "data without a label"),
        ({"trial_registry": "/tmp/throwaway/trials.db"}, "counted in /tmp/throwaway/trials.db, not in this data"),
        ({"trial_registry": ""}, "counted in no registry it names"),
        ({"last_bar": OLD}, "its data ends on 2025-03-01, more than 365 days ago"),
        ({"last_bar": None}, "does not say when its data ends"),
    ],
    ids=["synthetic", "unlabelled", "another registry", "no registry", "old data", "no end"],
)
def test_a_pass_that_proves_nothing_here_admits_nothing(
    what: dict[str, Any], says: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A PASS on synthetic bars, or against an empty registry of one's own, is not worth real money."""
    w = world(tmp_path, live_settings(monkeypatch, tmp_path), confirmation=confirmed(), **what)
    [blocker] = w.gate.admit(Strat(), EQUITY)
    assert says in blocker
    assert w.oms.submit(live_order()).status is OrderStatus.REJECTED and w.adapter.submitted == []


def test_an_admission_ends_when_its_certification_does(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Every condition is asked for every order: a later FAIL, or data grown old, stops a running process."""
    w = world(tmp_path, live_settings(monkeypatch, tmp_path), confirmation=confirmed())
    assert w.gate.admit(Strat(), EQUITY) == []
    assert w.oms.submit(live_order()).status is OrderStatus.ACCEPTED
    [key] = w.certs.made
    good = w.certs.made[key]
    w.certs.made[key] = certified(tmp_path, verdict="FAIL")
    refused = w.oms.submit(live_order(quantity=11))
    assert refused.status is OrderStatus.REJECTED and "no longer certified for LIVE" in refused.reason
    w.certs.made[key] = good
    w.clock.set(NOW + MAX_DATA_AGE)
    assert any("more than 365 days ago" in r for r in w.gate.check(live_order(quantity=12)).reasons)
    assert len(w.adapter.submitted) == 1


def test_admission_is_only_a_live_concern(tmp_path: Path) -> None:
    w = world(tmp_path, settings(ExecutionMode.PAPER, tmp_path), verdict=None)
    assert w.gate.admit(Strat(), EQUITY) == [] and w.certs.asked == []


def test_a_real_certification_reaches_the_gate(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """The store, the runner's intents and the gate agree on what identifies a parameter set."""
    from quantradar.data_hub.synthetic import planted_signal
    from quantradar.quant.audit.certify import CertificationStore, certify
    from quantradar.quant.audit.trials import TrialRegistry
    from quantradar.quant.runner import run_grid
    from quantradar.quant.strategies import build_strategy
    from tests.quant.stated import observable

    store = CertificationStore(tmp_path / "research" / "certifications.db")
    registry = TrialRegistry(tmp_path / "research" / "trials.db")
    bars = planted_signal(1500, seed=2, start="2020-04-01")  # a real edge, up to two months before NOW
    synthetic, bars.attrs["dataset"] = bars.attrs["dataset"], "vendor:daily"
    grid = [{"feature": f} for f in ("signal", "decoy_1", "decoy_2", "decoy_3")]
    run_grid("feature_sign", grid, {"AAPL": bars}, registry=registry)
    stated = observable(bars)
    report = certify("feature_sign", {"AAPL": bars}, grid=grid, registry=registry, columns=stated)
    store.save(report)
    assert report.verdict == "PASS" and report.params["feature"] == "signal", report.reasons
    s = live_settings(monkeypatch, tmp_path)
    kill = KillSwitch(tmp_path, ExecutionStore(tmp_path / "execution.db"))
    gate = ExecutionModeGate(s, kill, env=OPTED_IN, confirmation=confirmed(), certifications=store, clock=SimClock(NOW))
    strategy = build_strategy("feature_sign", **report.params)
    assert gate.admit(strategy, EQUITY) == []

    order = live_order(
        strategy_id=strategy.id, strategy_version=strategy.version, strategy_params_hash=report.params_hash
    )
    assert gate.check(order).allowed
    other = build_strategy("feature_sign", feature="decoy_1")
    assert "no certification of this version and these parameters" in gate.admit(other, EQUITY)[0]

    bars.attrs["dataset"] = synthetic  # the same bars, saying what they are
    store.save(certify("feature_sign", {"AAPL": bars}, grid=grid, registry=registry, columns=stated))
    assert any("synthetic data (synthetic:planted_signal)" in r for r in gate.check(order).reasons)


# ---------------------------------------------------------------------- the capability and the kill switch
def test_a_modified_order_is_refused_by_the_gate(tmp_path: Path) -> None:
    rt = runtime(tmp_path)
    order = live_order(ExecutionMode.SHADOW)
    object.__setattr__(order, "quantity", order.quantity * 100)
    assert "not minted by the risk engine, or changed since" in rt.gate.check(order).reasons[0]


def test_only_a_flatten_passes_an_engaged_kill_switch(tmp_path: Path) -> None:
    rt = runtime(tmp_path)
    rt.kill_switch.engage("test", "halt")
    trade = live_order(ExecutionMode.SHADOW)
    assert not rt.gate.check(trade).allowed
    held = portfolio(positions={"AAPL": (10, 100.0)})
    flat = rt.engine.evaluate_flatten(
        intent(side=Side.SELL, quantity=10),
        held,
        market(),
        ExecutionMode.SHADOW,
        NOW,
    )
    assert flat.approved is not None and flat.approved.purpose == "flatten"
    assert rt.gate.check(flat.approved).allowed
    grow = rt.engine.evaluate_flatten(intent(quantity=10), held, market(), ExecutionMode.SHADOW, NOW)
    assert grow.approved is None  # a "flatten" that does not end flat is refused by the risk engine


# ---------------------------------------------------------------------- the CLI's LIVE confirmation
def test_trade_live_refuses_without_the_flag_or_outside_live(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv(LIVE_OPT_IN_VAR, raising=False)
    runner = CliRunner()
    base = ["trade", "live", "--strategy", "momentum", "--operator", "me"]
    no_flag = runner.invoke(app, base)
    assert no_flag.exit_code == 2 and "needs --confirm-live" in no_flag.output
    shadow = runner.invoke(app, [*base, "--confirm-live"])
    assert shadow.exit_code == 2 and "execution.mode is SHADOW, not LIVE" in shadow.output
    config = tmp_path / "live.yaml"
    config.write_text("execution:\n  mode: LIVE\n")
    no_opt_in = runner.invoke(app, [*base, "--confirm-live", "--config", str(config)])
    assert no_opt_in.exit_code != 0 and LIVE_OPT_IN_VAR in str(no_opt_in.exception or no_opt_in.output)


def test_a_confirmation_belongs_to_the_process_that_made_it(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """A confirmation lives in the process that made it (however long it runs): a restart starts unconfirmed."""
    s = live_settings(monkeypatch, tmp_path)
    first = world(tmp_path, s, confirmation=LiveConfirmation("operator", "ACC-1", NOW - timedelta(days=30)))
    assert first.gate.live_blockers("alpaca") == []
    restarted = world(tmp_path, s)  # same data directory, no confirmation
    assert any("no live confirmation" in r for r in restarted.gate.live_blockers("alpaca"))


# ---------------------------------------------------------------------- where the LIVE state lives (R7-05)
def test_live_state_inside_a_checkout_or_open_to_others_is_refused(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Whoever can write the data directory can clear the kill switch without the CLI: in LIVE it must not be in
    a Holdout checkout (the agent's working tree) nor writable by group or others."""
    checkout = tmp_path / "checkout"
    (checkout / ".claude").mkdir(parents=True)
    (checkout / "src" / "quantradar").mkdir(parents=True)
    inside = checkout / "data"
    inside.mkdir()
    w = world(inside, live_settings(monkeypatch, inside), confirmation=confirmed())
    assert any("inside a Holdout checkout" in r for r in w.gate.live_blockers("alpaca"))
    assert w.oms.submit(live_order()).status is OrderStatus.REJECTED and w.adapter.submitted == []
    shared = tmp_path / "shared"
    shared.mkdir()
    shared.chmod(0o777)
    w2 = world(shared, live_settings(monkeypatch, shared), confirmation=confirmed())
    assert any("writable by group or others" in r for r in w2.gate.live_blockers("alpaca"))
    shared.chmod(0o700)
    assert (
        world(shared, live_settings(monkeypatch, shared), confirmation=confirmed()).gate.live_blockers("alpaca") == []
    )


def test_a_home_with_claude_settings_is_not_a_checkout(tmp_path: Path) -> None:
    """Every Claude Code user has a ``~/.claude``: a data directory under the home is not inside a checkout
    (R8-16); a tree whose ``pyproject.toml`` names the project is."""
    home = tmp_path / "home"
    (home / ".claude").mkdir(parents=True)
    data = home / "qr-data"
    data.mkdir()
    assert not any("checkout" in r for r in state_dir_blockers(data))
    clone = tmp_path / "clone"
    (clone / "data").mkdir(parents=True)
    (clone / "pyproject.toml").write_text('[project]\nname = "quantradar"\nversion = "0"\n')
    assert any("checkout" in r for r in state_dir_blockers(clone / "data"))


def test_a_directory_above_the_data_that_others_can_write_is_refused(tmp_path: Path) -> None:
    """Whoever can write a directory above the data directory can move it aside and put another in its place
    (R8-06): a sticky directory is the exception, since nobody else can rename what it holds."""
    parent = tmp_path / "parent"
    data = parent / "data"
    data.mkdir(parents=True)
    data.chmod(0o700)
    parent.chmod(0o777)
    assert any("above the data directory, is writable" in r for r in state_dir_blockers(data))
    parent.chmod(0o1777)
    assert state_dir_blockers(data) == []
    parent.chmod(0o755)
    link = tmp_path / "link"
    link.symlink_to(data)
    assert any("goes through a symlink" in r for r in state_dir_blockers(link))


@pytest.mark.skipif(not hasattr(os, "geteuid") or os.geteuid() != 0, reason="changes owners (root only)")
def test_a_directory_owned_by_another_user_is_refused(tmp_path: Path) -> None:
    nobody = 65534
    parent = tmp_path / "shared"
    data = parent / "data"
    data.mkdir(parents=True)
    os.chown(parent, nobody, nobody)
    assert any("is owned by uid 65534: its owner can replace it" in r for r in state_dir_blockers(data))
    os.chown(parent, 0, 0)
    os.chown(data, nobody, nobody)
    assert any("not by this process's user" in r for r in state_dir_blockers(data))


def test_a_data_directory_swapped_under_a_live_process_stops_it(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The reviewer's repro (R8-06): the halted directory moved aside and a copy without the halt put in its place.
    The kill switch then reads clear, but the gate sees a different directory and refuses every LIVE order."""
    root = tmp_path / "op"
    data = root / "data"
    data.mkdir(parents=True)
    data.chmod(0o700)
    w = world(data, live_settings(monkeypatch, data), confirmation=confirmed())
    assert w.gate.live_blockers("alpaca") == []
    w.kill.engage("operator", "halt", halter=None)
    assert w.kill.engaged()
    data.rename(root / "data.engaged")
    data.mkdir()
    data.chmod(0o700)
    shutil.copy(root / "data.engaged" / "audit.db", data / "audit.db")  # the vault copied, the sentinel left out
    store = ExecutionStore(data / "execution.db")  # a fresh store: no halt recorded
    w.kill.store = store
    assert not w.kill.engaged()
    assert any("was replaced after this process opened it" in r for r in w.gate.live_blockers("alpaca"))
    assert w.oms.submit(live_order()).status is OrderStatus.REJECTED and w.adapter.submitted == []
