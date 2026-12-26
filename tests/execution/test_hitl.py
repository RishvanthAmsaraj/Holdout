"""P4-03: human-in-the-loop approvals (SPEC 4.4; VR-3).

A decision that only trips soft rules waits for a person with its ContextBundle. Approving re-runs the risk
engine on a fresh snapshot (soft rules satisfied, hard rules binding); an expired approval is never executed;
two operators cannot both decide; and the CLI lists, approves and rejects.
"""

from __future__ import annotations

import json
import threading
from datetime import timedelta
from pathlib import Path

import pytest
from typer.testing import CliRunner

import quantradar.app.cli_exec as cli_exec
from quantradar.app.cli import app
from quantradar.core.types import Decision, OrderStatus, Origin
from quantradar.execution.hitl import ApprovalError
from quantradar.execution.risk import MarketSnapshot, Quote
from quantradar.execution.runtime import ExecutionRuntime
from tests.execution.helpers import NOW, D, intent, market, portfolio, runtime

BUNDLE_FIELDS = {
    "proposed_order",
    "tripped_rules",
    "current_exposure",
    "radar_sentiment_summary",
    "worst_case_loss_estimate",
    "worst_case_basis",
    "regime",
    "expires_at",
}


def pending(rt: ExecutionRuntime) -> str:
    out = rt.service.submit_intent(intent(origin=Origin.AGENT), portfolio(), market(), NOW)
    assert out.decision.decision is Decision.REQUIRE_CONFIRMATION and out.approval_id
    return out.approval_id


def test_a_bundle_carries_what_a_person_needs(tmp_path: Path) -> None:
    rt = runtime(tmp_path)
    radar = ({"direction": "SHORT", "conviction": 0.8, "as_of": NOW.isoformat()},)
    m = MarketSnapshot(
        NOW,
        quotes={"AAPL": Quote(last=D(100), ts=NOW)},
        atr={"AAPL": 2.0},
        adv={"AAPL": 1_000_000.0},
        session_open={"AAPL": True},
        regime={"AAPL": "bear/high-vol"},
        radar={"AAPL": radar},
        daily_returns={"AAPL": tuple([-0.05] + [0.001] * 99)},
    )
    held = portfolio(positions={"AAPL": (5, 100.0)})
    out = rt.service.submit_intent(intent(origin=Origin.AGENT, quantity=10), held, m, NOW)
    bundle = out.decision.event.context_bundle
    assert bundle is not None and set(type(bundle).model_fields) == BUNDLE_FIELDS
    assert bundle.proposed_order["symbol"] == "AAPL" and bundle.proposed_order["quantity"] == "10"
    assert [r.rule for r in bundle.tripped_rules] == ["agent_origin"]
    assert bundle.current_exposure["position_qty"] == 5.0 and bundle.current_exposure["position_weight"] == 0.005
    assert bundle.radar_sentiment_summary == [dict(radar[0])] and bundle.regime == "bear/high-vol"
    # 15 shares after the fill: max(3 x ATR x 15 = 90, the worst day (-5%) x 1,500 = 75)
    assert bundle.worst_case_loss_estimate == pytest.approx(90.0)
    assert bundle.expires_at == NOW + timedelta(seconds=rt.settings.execution.approval_ttl_s)
    stored = rt.approvals.get(out.approval_id or "")
    assert stored is not None and stored.bundle == bundle and stored.status == "pending"


def test_approving_re_evaluates_on_a_fresh_snapshot_then_orders(tmp_path: Path) -> None:
    rt = runtime(tmp_path)
    approval_id = pending(rt)
    later = NOW + timedelta(seconds=30)
    out = rt.service.approve(approval_id, "alice", portfolio(), market(now=later), later)
    assert out.decision.decision is Decision.APPROVE and out.order is not None
    assert out.order.status is OrderStatus.ACCEPTED
    done = rt.approvals.get(approval_id)
    assert done is not None and done.status == "approved" and done.operator == "alice"
    assert done.order_id == out.order.order_id
    assert out.decision.event.event_id != done.decision.event_id  # a new evaluation, not the stored one
    assert rt.audit is not None
    kinds = [r.type for r in rt.audit.records()]
    assert kinds.index("hitl.request") < kinds.index("hitl.approve")


def test_a_hard_rule_tripped_since_the_request_rejects_the_approval(tmp_path: Path) -> None:
    rt = runtime(tmp_path)
    approval_id = pending(rt)
    later = NOW + timedelta(seconds=60)
    stale = market(now=later, age_s=600)  # the feed stopped: the fresh snapshot has only an old quote
    out = rt.service.approve(approval_id, "alice", portfolio(), stale, later)
    assert out.decision.decision is Decision.REJECT and out.order is None
    assert "fresh_quote" in {r.rule for r in out.decision.failed if r.hard}
    done = rt.approvals.get(approval_id)
    assert done is not None and done.status == "rejected" and "hard rules fail" in (done.reason or "")
    assert rt.oms.open_orders() == []


def test_an_expired_approval_is_never_executed(tmp_path: Path) -> None:
    rt = runtime(tmp_path)
    approval_id = pending(rt)
    late = NOW + timedelta(seconds=rt.settings.execution.approval_ttl_s + 1)
    with pytest.raises(ApprovalError, match="expired"):
        rt.service.approve(approval_id, "alice", portfolio(), market(now=late), late)
    done = rt.approvals.get(approval_id)
    assert done is not None and done.status == "expired" and rt.oms.open_orders() == []
    assert rt.approvals.pending(late) == []
    assert rt.audit is not None and rt.audit.records("hitl.expire")


def test_a_decision_is_made_once(tmp_path: Path) -> None:
    rt = runtime(tmp_path)
    approval_id = pending(rt)
    rt.service.reject(approval_id, "bob", "not today", NOW)
    with pytest.raises(ApprovalError, match="rejected"):
        rt.service.approve(approval_id, "alice", portfolio(), market(), NOW)
    with pytest.raises(ApprovalError):
        rt.service.reject(approval_id, "carol", "again", NOW)
    done = rt.approvals.get(approval_id)
    assert done is not None and (done.operator, done.reason) == ("bob", "not today")


def test_two_operators_racing_cannot_both_resolve(tmp_path: Path) -> None:
    rt = runtime(tmp_path)
    approval_id = pending(rt)
    barrier = threading.Barrier(8)
    wins: list[str] = []
    losses: list[str] = []

    def decide(name: str) -> None:
        barrier.wait()
        try:
            rt.approvals.resolve(approval_id, "rejected", name, "race", NOW)
            wins.append(name)
        except ApprovalError:
            losses.append(name)

    threads = [threading.Thread(target=decide, args=(f"op{k}",)) for k in range(8)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert len(wins) == 1 and len(losses) == 7


def test_a_decision_needs_an_operator(tmp_path: Path) -> None:
    rt = runtime(tmp_path)
    approval_id = pending(rt)
    with pytest.raises(ApprovalError, match="operator"):
        rt.approvals.resolve(approval_id, "approved", "  ", "x", NOW)


def test_confirm_required_mode_holds_every_order(tmp_path: Path) -> None:
    rt = runtime(tmp_path, execution={"confirm_required": True})
    out = rt.service.submit_intent(intent(), portfolio(), market(), NOW)
    assert out.decision.decision is Decision.REQUIRE_CONFIRMATION and out.order is None
    assert [a.approval_id for a in rt.approvals.pending(NOW)] == [out.approval_id]


# ---------------------------------------------------------------------- the CLI
def test_the_cli_lists_rejects_and_approves_on_a_fresh_snapshot(
    _execution_data_dir: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    rt = runtime(_execution_data_dir)
    when = rt.approvals.clock.now()
    first = rt.service.submit_intent(intent(origin=Origin.AGENT), portfolio(), market(now=when), when).approval_id
    second = rt.service.submit_intent(
        intent(origin=Origin.AGENT, quantity=11), portfolio(), market(now=when), when
    ).approval_id
    runner = CliRunner()
    listed = runner.invoke(app, ["approvals", "list"])
    assert listed.exit_code == 0, listed.output
    assert {a["approval_id"] for a in json.loads(listed.output)} == {first, second}
    rejected = runner.invoke(app, ["approvals", "reject", str(first), "--operator", "bob", "--reason", "no"])
    assert rejected.exit_code == 0 and json.loads(rejected.output)["status"] == "rejected"
    again = runner.invoke(app, ["approvals", "reject", str(first), "--operator", "bob"])
    assert again.exit_code == 2 and "refused" in again.output
    alone = runner.invoke(app, ["approvals", "approve", str(second), "--operator", "alice"])
    assert alone.exit_code == 2 and "approving needs a terminal" in alone.output  # R4r1-29: whoever may run commands
    monkeypatch.setattr(cli_exec, "_typed_code", lambda what: True)
    # no price feed has run in this data directory: the fresh snapshot has no quote, so the approval is
    # rejected by the hard rules rather than executed on the price the request saw
    approved = runner.invoke(app, ["approvals", "approve", str(second), "--operator", "alice"])
    assert approved.exit_code == 0, approved.output
    body = json.loads(approved.stdout)
    assert body["decision"] == Decision.REJECT.value and body["order"] is None
    done = rt.approvals.get(str(second))
    assert done is not None and done.status == "rejected"
    unknown = runner.invoke(app, ["approvals", "approve", "ap-nope", "--operator", "alice"])
    assert unknown.exit_code == 2 and "no approval" in unknown.output
