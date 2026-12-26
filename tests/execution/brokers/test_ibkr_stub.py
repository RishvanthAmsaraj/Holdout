"""P4-08: the IBKR adapter is a protocol-complete stub that refuses everything until someone configures it,
with a setup guide that carries the ib_async license caveat; ``[ibkr]`` is not part of ``[all]``."""

from __future__ import annotations

import inspect
import tomllib
from decimal import Decimal
from pathlib import Path

import pytest

from quantradar.core.audit import AuditVault
from quantradar.core.types import AssetClass, ExecutionMode, OrderStatus, OrderType, Side
from quantradar.execution.brokers.base import BrokerAdapter, BrokerOrder, NotConfigured, OrderRef
from quantradar.execution.brokers.ibkr import IBKRBroker
from quantradar.execution.killswitch import KillSwitch
from quantradar.execution.modes import ExecutionModeGate
from quantradar.execution.oms import OMS
from quantradar.execution.store import ExecutionStore
from tests.execution.helpers import NOW, PERMISSIVE, engine, intent, market, portfolio, runtime, settings

ROOT = Path(__file__).resolve().parents[3]
ORDER = BrokerOrder("qr-1", "AAPL", AssetClass.EQUITY, Side.BUY, Decimal(1), OrderType.MARKET)
CALLS = {
    "submit": (ORDER,),
    "cancel": (OrderRef("qr-1", None, "AAPL"),),
    "refresh": (OrderRef("qr-1", None, "AAPL"),),
    "open_orders": (),
    "positions": (),
    "account": (),
    "balance": (),
}


def test_it_implements_every_method_of_the_protocol() -> None:
    stub = IBKRBroker()
    assert isinstance(stub, BrokerAdapter) and stub.name == "ibkr" and stub.live is False
    protocol = {n for n, v in vars(BrokerAdapter).items() if inspect.isfunction(v) and not n.startswith("_")}
    assert protocol == set(CALLS)


@pytest.mark.parametrize("method", sorted(CALLS))
@pytest.mark.parametrize("live", [False, True])
def test_every_method_refuses_until_configured(method: str, live: bool) -> None:
    with pytest.raises(NotConfigured, match=r"docs/brokers/ibkr\.md"):
        getattr(IBKRBroker(live=live), method)(*CALLS[method])


def test_paper_routing_to_ibkr_is_refused_with_a_reason(tmp_path: Path) -> None:
    store = ExecutionStore(tmp_path / "execution.db")
    vault = AuditVault(tmp_path / "audit.db")
    s = settings(ExecutionMode.PAPER, tmp_path, equity_broker="ibkr", risk=dict(PERMISSIVE))
    oms = OMS(store, ExecutionModeGate(s, KillSwitch(tmp_path, store, vault)), audit=vault)
    d = engine(**PERMISSIVE).evaluate(intent(mode=ExecutionMode.PAPER), portfolio(), market(), ExecutionMode.PAPER, NOW)
    assert d.approved is not None
    event = oms.submit(d.approved)
    assert event.status is OrderStatus.REJECTED and "the IBKR adapter is not configured" in event.reason


def test_shadow_with_ibkr_selected_stays_on_the_simulator(tmp_path: Path) -> None:
    rt = runtime(tmp_path, execution={"equity_broker": "ibkr"})
    out = rt.service.submit_intent(intent(), portfolio(), market(), NOW)
    assert out.order is not None and out.order.broker == "simulated" and out.order.status is OrderStatus.ACCEPTED


def test_the_setup_guide_and_the_extras() -> None:
    guide = (ROOT / "docs" / "brokers" / "ibkr.md").read_text()
    for needed in ("ib_async", "Other/Proprietary", "not** part of `[all]`", "NotConfigured", "paper"):
        assert needed in guide, needed
    extras = tomllib.loads((ROOT / "pyproject.toml").read_text())["project"]["optional-dependencies"]
    assert any(dep.startswith("ib_async") for dep in extras["ibkr"])
    assert all("ibkr" not in dep and "ib_async" not in dep for dep in extras["all"])
    assert not any("ib_async" in dep for name, deps in extras.items() if name != "ibkr" for dep in deps)
