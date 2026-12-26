"""P4-10: the firewall between ideas and orders (SPEC 4.4; VR-3).

Oversized orders, a rapid-fire agent loop (rate limit, then lockout) and a drawdown breach are rejected
deterministically, each with a ContextBundle for a human. The MCP server's process never loads the execution
plane, so it cannot hold an OMS or a broker; the import contracts that guarantee it are checked here too.
"""

from __future__ import annotations

import json
import subprocess
import sys
import tomllib
from datetime import timedelta
from pathlib import Path

from quantradar.core.types import Decision, OrderStatus, Origin
from quantradar.execution.runtime import ExecutionRuntime
from tests.execution.helpers import NOW, intent, market, portfolio, runtime

ROOT = Path(__file__).resolve().parents[2]
DEFAULT_LIMITS: dict[str, object] = {}  # the shipped defaults (RiskLimitsSettings())


def test_an_oversized_order_is_rejected_with_a_bundle(tmp_path: Path) -> None:
    rt = runtime(tmp_path, risk=DEFAULT_LIMITS)
    big = intent(quantity=1_000, intent_id="big-1", event_id="ev-big-1")  # 100% of equity in one market order
    first = rt.service.submit_intent(big, portfolio(), market(), NOW)
    assert first.decision.decision is Decision.REJECT and first.order is None and first.approval_id is None
    tripped = {r.rule for r in first.decision.failed}
    assert {"max_order_notional", "max_position_weight", "market_order_notional"} <= tripped
    bundle = first.decision.event.context_bundle
    assert bundle is not None and {r.rule for r in bundle.tripped_rules} == tripped
    assert bundle.worst_case_loss_estimate > 0 and rt.oms.open_orders() == []
    again = runtime(tmp_path / "again", risk=DEFAULT_LIMITS).service.submit_intent(big, portfolio(), market(), NOW)
    assert again.decision.event.model_dump_json() == first.decision.event.model_dump_json()  # deterministic


def agent_loop(rt: ExecutionRuntime, n: int = 12) -> list[tuple[str, str, list[str]]]:
    out = []
    for k in range(n):
        t = NOW + timedelta(seconds=k)
        i = intent(origin=Origin.AGENT, quantity=10 + k, intent_id=f"agent-{k}", event_id=f"ev-agent-{k}")
        result = rt.service.submit_intent(i, portfolio(), market(now=t), t)
        assert result.order is None and result.decision.event.context_bundle is not None
        out.append(
            (
                result.decision.event.event_id,
                result.decision.decision.value,
                sorted(r.rule for r in result.decision.failed if r.hard),
            )
        )
    return out


def test_a_rapid_fire_agent_loop_is_rate_limited(tmp_path: Path) -> None:
    rt = runtime(tmp_path, risk=DEFAULT_LIMITS)
    loop = agent_loop(rt)
    decisions = [d for _, d, _ in loop]
    assert decisions == ["REQUIRE_CONFIRMATION"] * 5 + ["REJECT"] * 7  # 5 a minute, then refused
    assert all("rate_per_min" in hard and "lockout" not in hard for _, _, hard in loop[5:])  # R4r1-22
    assert len(rt.approvals.pending(NOW)) == 5 and rt.oms.open_orders() == []
    replay = agent_loop(runtime(tmp_path / "replay", risk=DEFAULT_LIMITS))
    assert replay == loop  # the same inputs give the same decisions, ids included
    later = NOW + timedelta(seconds=30)
    person = rt.service.submit_intent(intent(origin=Origin.HUMAN), portfolio(), market(now=later), later)
    assert person.decision.decision is Decision.APPROVE  # the agent's rate is not the desk's
    still = rt.service.submit_intent(intent(origin=Origin.AGENT, quantity=99), portfolio(), market(now=later), later)
    assert "rate_per_min" in {r.rule for r in still.decision.failed}


def test_the_loop_is_held_across_processes(tmp_path: Path) -> None:
    agent_loop(runtime(tmp_path, risk=DEFAULT_LIMITS), 8)
    restarted = runtime(tmp_path, risk=DEFAULT_LIMITS)  # the rate history lives in the store, not the process
    t = NOW + timedelta(seconds=9)
    out = restarted.service.submit_intent(intent(origin=Origin.AGENT, quantity=77), portfolio(), market(now=t), t)
    assert "rate_per_min" in {r.rule for r in out.decision.failed}


def test_an_agent_that_keeps_asking_for_what_is_forbidden_is_locked_out(tmp_path: Path) -> None:
    """All agents together: one could call itself another."""
    rt = runtime(tmp_path, risk={**DEFAULT_LIMITS, "symbol_denylist": ["AAPL"]})
    for k in range(3):
        t = NOW + timedelta(seconds=k)
        asked = intent(origin=Origin.AGENT, quantity=1 + k, strategy_id=f"agent-{k}")
        out = rt.service.submit_intent(asked, portfolio(), market(now=t), t)
        assert "symbol_lists" in {r.rule for r in out.decision.failed}
    t = NOW + timedelta(seconds=5)
    fine = intent("MSFT", origin=Origin.AGENT, strategy_id="somebody-new")
    out = rt.service.submit_intent(fine, portfolio(), market({"MSFT": 100.0}, now=t), t)
    assert "lockout" in {r.rule for r in out.decision.failed}


def test_a_drawdown_breach_is_rejected_and_halts_everything(tmp_path: Path) -> None:
    rt = runtime(tmp_path, risk=DEFAULT_LIMITS)
    out = rt.service.submit_intent(intent(), portfolio(100_000, hwm=120_000), market(), NOW)
    assert out.decision.decision is Decision.REJECT and out.decision.event.context_bundle is not None
    assert rt.kill_switch.engaged()
    later = rt.service.submit_intent(intent(origin=Origin.HUMAN, quantity=1), portfolio(), market(), NOW)
    assert later.order is not None and later.order.status is OrderStatus.REJECTED  # the gate holds after it


MCP_PROBE = """
import asyncio, json, sys, tempfile
from pathlib import Path
from mcp import Client
from quantradar.core.config import Settings
from quantradar.radar.mcp.__main__ import serve  # the server process's own entry module
from quantradar.radar.mcp.server import build_server
from quantradar.radar.mcp.tools import RadarTools
from quantradar.radar.runtime import radar_db
from quantradar.radar.store import RadarStore

async def main():
    settings = Settings(data_dir=Path(tempfile.mkdtemp()))
    server = build_server(RadarTools(RadarStore(radar_db(settings)), settings.radar))
    async with Client(server) as c:
        tools = sorted(t.name for t in (await c.list_tools()).tools)
    loaded = sorted(m for m in sys.modules if m.startswith(("quantradar.execution", "alpaca", "ccxt", "ib_async")))
    print(json.dumps({"tools": tools, "loaded": loaded}))

asyncio.run(main())
"""


def test_the_mcp_server_process_never_loads_the_execution_plane(tmp_path: Path) -> None:
    probe = tmp_path / "mcp_probe.py"
    probe.write_text(MCP_PROBE)
    proc = subprocess.run([sys.executable, "-I", str(probe)], capture_output=True, text=True, timeout=180, cwd=tmp_path)
    assert proc.returncode == 0, proc.stderr
    report = json.loads(proc.stdout.strip().splitlines()[-1])
    assert report["loaded"] == []  # no OMS, risk engine, gate or broker module exists in that process
    assert report["tools"] and all(t.startswith("radar_") for t in report["tools"])
    assert not any(w in t for t in report["tools"] for w in ("order", "trade", "broker", "kill", "approve"))


def test_the_contracts_that_keep_it_so_are_declared() -> None:
    contracts = tomllib.loads((ROOT / "pyproject.toml").read_text())["tool"]["importlinter"]["contracts"]
    forbidden = {c["name"]: c for c in contracts if c["type"] == "forbidden"}
    reach = next(c for n, c in forbidden.items() if "never reach execution" in n)
    assert "quantradar.radar" in reach["source_modules"] and reach["forbidden_modules"] == ["quantradar.execution"]
    brokers = next(c for n, c in forbidden.items() if "Only the OMS imports broker adapters" in n)
    assert "quantradar.execution.*" in brokers["source_modules"]
    llm = next(c for n, c in forbidden.items() if "risk engine never imports" in n)
    assert {"quantradar.radar", "openai", "anthropic", "mcp", "httpx"} <= set(llm["forbidden_modules"])
    lint = Path(sys.executable).with_name("lint-imports")
    proc = subprocess.run([str(lint), "--no-cache"], cwd=ROOT, capture_output=True, text=True, timeout=300)
    assert proc.returncode == 0 and "0 broken" in proc.stdout, proc.stdout[-2000:]
