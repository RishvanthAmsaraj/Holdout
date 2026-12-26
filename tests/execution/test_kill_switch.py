"""P4-09: the kill switch end to end (SPEC 4.4, layer 4; VR-3).

Engaging it (API, CLI or drawdown breaker) sets two halt flags (a database row and a sentinel file), cancels
every open order and, if configured, flattens with reduce-only orders. Routing stays blocked across restarts
until it is cleared from an interactive terminal with an operator and a reason; clearing is not exposed over
MCP or any API.
"""

from __future__ import annotations

import ast
import io
import json
import secrets
from pathlib import Path
from typing import Any

import pytest
from typer.testing import CliRunner

import quantradar.app.cli_exec as cli_exec
from quantradar.app.cli import app
from quantradar.core.types import Decision, OrderStatus, Side
from quantradar.execution.killswitch import SENTINEL_NAME, KillSwitchError
from quantradar.execution.runtime import ExecutionRuntime
from tests.execution.helpers import NOW, PERMISSIVE, intent, market, portfolio, runtime

SRC = Path(__file__).resolve().parents[2] / "src" / "quantradar"


def resting(rt: ExecutionRuntime, n: int = 2) -> list[str]:
    ids = []
    for k in range(n):
        out = rt.service.submit_intent(intent(quantity=10 + k), portfolio(), market(), NOW)
        assert out.order is not None and out.order.status is OrderStatus.ACCEPTED
        ids.append(out.order.order_id)
    return ids


def flags(rt: ExecutionRuntime) -> tuple[bool, bool]:
    with rt.store.read() as conn:
        row = conn.execute("SELECT engaged FROM kill_switch ORDER BY id DESC LIMIT 1").fetchone()
    return (rt.kill_switch.data_dir / SENTINEL_NAME).exists(), bool(row and row["engaged"])


# ---------------------------------------------------------------------- engaging
def test_engaging_sets_both_flags_and_cancels_every_open_order(tmp_path: Path) -> None:
    rt = runtime(tmp_path)
    ids = resting(rt)
    event = rt.kill_switch.engage("api", "test halt", halter=rt.service)
    assert flags(rt) == (True, True) and rt.kill_switch.engaged()
    assert sorted(event.cancelled_order_ids) == sorted(ids) and not event.flattened
    assert rt.oms.open_orders() == [] and rt.oms.simulated is not None and rt.oms.simulated.open_orders() == []
    assert rt.audit is not None and [r.type for r in rt.audit.records("killswitch.engage")] == ["killswitch.engage"]
    blocked = rt.service.submit_intent(intent(quantity=50), portfolio(), market(), NOW)
    assert blocked.order is not None and blocked.order.status is OrderStatus.REJECTED
    assert "kill switch is engaged" in blocked.order.reason


def test_the_drawdown_breaker_engages_it(tmp_path: Path) -> None:
    rt = runtime(tmp_path, risk={**PERMISSIVE, "rolling_drawdown_pct": 0.10})
    resting(rt, 1)
    out = rt.service.submit_intent(intent(quantity=5), portfolio(100_000, hwm=120_000), market(), NOW)
    assert out.decision.decision is Decision.REJECT and rt.kill_switch.engaged()
    assert rt.kill_switch.state().actor == "drawdown_breaker" and rt.oms.open_orders() == []


def test_the_cli_engages_it(_execution_data_dir: Path) -> None:
    rt = runtime(_execution_data_dir)
    ids = resting(rt)
    runner = CliRunner()
    out = runner.invoke(app, ["kill-switch", "engage", "--reason", "manual stop", "--actor", "desk"])
    assert out.exit_code == 0, out.output
    body = json.loads(out.output)
    assert body["action"] == "ENGAGE" and body["actor"] == "desk"
    assert sorted(body["cancelled_order_ids"]) == sorted(ids)  # what the store knows to be open, from any process
    assert flags(rt) == (True, True) and rt.oms.open_orders() == []
    status = runner.invoke(app, ["kill-switch", "status"])
    assert json.loads(status.output)["engaged"] is True


def test_flatten_on_halt_closes_positions_with_reduce_only_orders(tmp_path: Path) -> None:
    held = portfolio(positions={"AAPL": (10, 100.0), "MSFT": (-5, 100.0)})
    snap = market({"AAPL": 100.0, "MSFT": 100.0})
    rt = runtime(tmp_path, execution={"kill_switch_flatten": True}, snapshots=lambda: (held, snap, NOW))
    report = rt.kill_switch.engage("api", "flatten test", halter=rt.service, flatten=True)
    assert set(report.places[0].waiting) == {"AAPL", "MSFT"} and report.failed == []
    assert not report.flattened  # the simulation trades them with the next bar it sees
    orders = [rt.oms.get(r["order_id"]) for r in _transitions(rt) if r["to_status"] == "NEW"]
    closes = {(o.symbol, o.side, o.quantity) for o in orders if o is not None}
    assert closes == {("AAPL", Side.SELL, 10), ("MSFT", Side.BUY, 5)}
    assert all(o is not None and o.status is OrderStatus.ACCEPTED for o in orders)  # routed despite the halt
    with rt.store.read() as conn:
        reasons = {r["reason"] for r in conn.execute("SELECT reason FROM order_transitions WHERE from_status IS NULL")}
    assert reasons == {"flatten"}


def _transitions(rt: ExecutionRuntime) -> list[Any]:
    with rt.store.read() as conn:
        return conn.execute("SELECT order_id, to_status FROM order_transitions ORDER BY id").fetchall()


# ---------------------------------------------------------------------- staying engaged
def test_routing_stays_blocked_across_a_restart(tmp_path: Path) -> None:
    runtime(tmp_path).kill_switch.engage("api", "halt")
    restarted = runtime(tmp_path)
    assert restarted.kill_switch.engaged()
    out = restarted.service.submit_intent(intent(), portfolio(), market(), NOW)
    assert out.order is not None and out.order.status is OrderStatus.REJECTED


def test_either_flag_alone_still_halts(tmp_path: Path) -> None:
    rt = runtime(tmp_path)
    rt.kill_switch.engage("api", "halt")
    with rt.store.write() as conn:  # a crash half-way through a clear: the row says clear, the file remains
        conn.execute("INSERT INTO kill_switch (engaged, actor, reason, ts) VALUES (0, 'x', 'x', 'x')")
    assert rt.kill_switch.engaged()
    rt.kill_switch.sentinel.unlink()
    assert not rt.kill_switch.engaged()
    rt.kill_switch.engage("api", "again")
    rt.kill_switch.sentinel.unlink()  # the file is lost, the row stays
    assert rt.kill_switch.engaged() and rt.kill_switch.state().reason == "again"


# ---------------------------------------------------------------------- clearing
def test_clearing_needs_a_terminal_an_operator_and_a_reason(tmp_path: Path) -> None:
    rt = runtime(tmp_path)
    rt.kill_switch.engage("api", "halt")
    with pytest.raises(KillSwitchError, match="interactive terminal"):
        rt.kill_switch.clear("ops", "resolved", interactive=False)
    for operator, reason in (("", "resolved"), ("ops", "  ")):
        with pytest.raises(KillSwitchError, match="operator name and a reason"):
            rt.kill_switch.clear(operator, reason, interactive=True)
    assert rt.kill_switch.engaged()
    event = rt.kill_switch.clear(" ops ", " resolved ", interactive=True)
    assert (event.actor, event.reason) == ("ops", "resolved") and flags(rt) == (False, False)
    assert rt.audit is not None and rt.audit.records("killswitch.clear")
    assert resting(rt, 1)  # routing resumes


def test_the_cli_refuses_to_clear_without_a_terminal(_execution_data_dir: Path) -> None:
    rt = runtime(_execution_data_dir)
    rt.kill_switch.engage("api", "halt")
    out = CliRunner().invoke(app, ["kill-switch", "clear", "--operator", "ops", "--reason", "ok"])
    assert out.exit_code == 2 and "refused" in out.output and rt.kill_switch.engaged()


class FakeTty(io.StringIO):
    def __init__(self, answer: str) -> None:
        super().__init__(answer + "\n")
        self.shown = ""

    def write(self, s: str) -> int:
        self.shown += s
        return len(s)

    def __enter__(self) -> FakeTty:
        return self

    def __exit__(self, *exc: object) -> None:
        return None


@pytest.mark.parametrize(
    ("typed", "expected"), [("C0DE1234", True), ("c0de1234", True), ("C0DE1235", False), ("", False)]
)
def test_the_one_time_code_must_be_typed_back(typed: str, expected: bool, monkeypatch: pytest.MonkeyPatch) -> None:
    tty = FakeTty(typed)
    monkeypatch.setattr(secrets, "token_hex", lambda n: "c0de1234")
    monkeypatch.setattr(cli_exec, "open", lambda path, mode, encoding: tty, raising=False)
    assert cli_exec._typed_code("clear the kill switch") is expected
    assert "C0DE1234" in tty.shown


def test_no_terminal_means_no_code(monkeypatch: pytest.MonkeyPatch) -> None:
    def no_tty(*a: Any, **k: Any) -> Any:
        raise OSError("no controlling terminal")

    monkeypatch.setattr(cli_exec, "open", no_tty, raising=False)
    assert cli_exec._typed_code("clear the kill switch") is False


def test_clearing_is_reachable_only_from_the_cli() -> None:
    """By what the code calls and imports, not by which words stand in it (R4r1-39)."""
    callers = []
    for path in SRC.rglob("*.py"):
        for node in ast.walk(ast.parse(path.read_text())):
            if isinstance(node, ast.Call) and any(k.arg == "interactive" for k in node.keywords):
                callers.append(path.relative_to(SRC).as_posix())
    assert callers == ["app/cli_exec.py"]  # only ``clear`` takes it
    for path in (SRC / "radar").rglob("*.py"):
        for node in ast.walk(ast.parse(path.read_text())):
            names = [a.name for a in node.names] if isinstance(node, ast.Import) else []
            names += [node.module or ""] if isinstance(node, ast.ImportFrom) else []
            assert not any(n.startswith("quantradar.execution") for n in names), (path, names)
