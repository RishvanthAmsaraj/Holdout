"""P4-04: the OMS and the ApprovedOrder capability (SPEC 4.4; VR-3).

Only the risk engine mints an ``ApprovedOrder``; a forged or modified one fails the HMAC check and is audited.
Submission is idempotent on ``client_order_id`` (also under a race), the order state machine refuses illegal
transitions, cumulative broker reports are booked once (also after a restart), cancels never pretend, and every
transition and fill is in the audit vault's hash chain.
"""

from __future__ import annotations

import ast
import copy
import dataclasses
import threading
import time
from decimal import Decimal
from pathlib import Path
from typing import Any

import pytest

from quantradar.core.audit import AuditVault
from quantradar.core.types import ExecutionMode, OrderStatus
from quantradar.execution.brokers.base import BrokerUpdate
from quantradar.execution.killswitch import KillSwitch
from quantradar.execution.modes import ExecutionModeGate
from quantradar.execution.oms import OMS
from quantradar.execution.orders import OPEN, TRANSITIONS, IllegalTransition, check_transition
from quantradar.execution.risk import ApprovedOrder, ForgedOrderError, verify
from quantradar.execution.store import ExecutionStore
from tests.execution.helpers import NOW, PERMISSIVE, FakeBroker, engine, intent, market, portfolio, runtime, settings

SRC = Path(__file__).resolve().parents[2] / "src" / "quantradar"
S = OrderStatus
PAPER_ENV = {"ALPACA_PAPER_API_KEY": "p", "ALPACA_PAPER_SECRET_KEY": "p"}


def approved(mode: ExecutionMode = ExecutionMode.SHADOW, **kw: Any) -> ApprovedOrder:
    d = engine(**PERMISSIVE).evaluate(intent(mode=mode, **kw), portfolio(), market(), mode, NOW)
    assert d.approved is not None, d.failed
    return d.approved


def paper_oms(tmp_path: Path, broker: FakeBroker | None = None) -> tuple[OMS, FakeBroker, AuditVault]:
    store = ExecutionStore(tmp_path / "execution.db")
    vault = AuditVault(tmp_path / "audit.db")
    gate = ExecutionModeGate(
        settings(ExecutionMode.PAPER, tmp_path, risk=dict(PERMISSIVE)),
        KillSwitch(tmp_path, store, vault),
        env=PAPER_ENV,
        audit=vault,
    )
    fake = broker or FakeBroker()
    return OMS(store, gate, audit=vault, env=PAPER_ENV, adapters={"paper:alpaca": fake}), fake, vault


# ---------------------------------------------------------------------- the capability
def test_an_approved_order_cannot_be_constructed_or_rebuilt_outside_the_engine() -> None:
    order = approved()
    values = {f.name: getattr(order, f.name) for f in dataclasses.fields(order) if f.name != "_token"}
    with pytest.raises(ForgedOrderError):
        ApprovedOrder(**values)
    with pytest.raises(ForgedOrderError):
        dataclasses.replace(order, quantity=Decimal(1_000_000))
    assert verify(order) and verify(copy.copy(order)) and verify(copy.deepcopy(order))  # the same values


def test_a_modified_or_foreign_order_is_refused_and_audited(tmp_path: Path) -> None:
    rt = runtime(tmp_path)
    order = approved()
    object.__setattr__(order, "quantity", Decimal(10_000))
    with pytest.raises(ForgedOrderError):
        rt.oms.submit(order)

    class Lookalike:
        def __init__(self, src: ApprovedOrder) -> None:
            self.__dict__.update({f.name: getattr(src, f.name) for f in dataclasses.fields(src)})

    with pytest.raises(ForgedOrderError):
        rt.oms.submit(Lookalike(approved()))  # type: ignore[arg-type]
    assert rt.oms.open_orders() == []
    assert rt.audit is not None and len(rt.audit.records("order.forged")) == 2


def test_only_the_risk_package_can_reach_the_minting_internals() -> None:
    private = {"_mint", "_KEY", "_MINT", "_sign", "_canonical"}
    for path in SRC.rglob("*.py"):
        if path.is_relative_to(SRC / "execution" / "risk"):
            continue
        tree = ast.parse(path.read_text())
        for node in ast.walk(tree):
            if isinstance(node, ast.ImportFrom) and node.module and node.module.startswith("quantradar.execution.risk"):
                assert not {a.name for a in node.names} & private, f"{path} imports a minting internal"
            if isinstance(node, ast.Attribute):
                assert node.attr not in private, f"{path}:{node.lineno} reaches {node.attr}"


# ---------------------------------------------------------------------- idempotency
def test_the_same_intent_is_routed_once(tmp_path: Path) -> None:
    oms, fake, _ = paper_oms(tmp_path)
    order = approved(ExecutionMode.PAPER)
    first = oms.submit(order)
    second = oms.submit(order)
    assert first.order_id == second.order_id and len(fake.submitted) == 1
    i = intent(mode=ExecutionMode.PAPER)
    a = engine(**PERMISSIVE).evaluate(i, portfolio(), market(), ExecutionMode.PAPER, NOW)
    b = engine(**PERMISSIVE).evaluate(i, portfolio(), market(), ExecutionMode.PAPER, NOW)
    assert a.approved is not None and b.approved is not None
    assert a.approved.client_order_id == b.approved.client_order_id  # derived from the intent
    oms.submit(a.approved)
    oms.submit(b.approved)
    assert len(fake.submitted) == 2  # the first order, then this intent once


class SlowBroker(FakeBroker):
    def submit(self, order: Any) -> Any:
        time.sleep(0.05)
        return super().submit(order)


def test_a_concurrent_double_submit_routes_once(tmp_path: Path) -> None:
    oms, fake, _ = paper_oms(tmp_path, SlowBroker())
    order = approved(ExecutionMode.PAPER)
    barrier = threading.Barrier(6)
    ids: list[str] = []

    def go() -> None:
        barrier.wait()
        ids.append(oms.submit(order).order_id)

    threads = [threading.Thread(target=go) for _ in range(6)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert len(set(ids)) == 1 and len(ids) == 6 and len(fake.submitted) == 1


# ---------------------------------------------------------------------- the state machine
def test_the_transition_table() -> None:
    for terminal in (S.FILLED, S.CANCELED, S.REJECTED, S.EXPIRED):
        assert TRANSITIONS[terminal] == frozenset()
        for target in S:
            with pytest.raises(IllegalTransition):
                check_transition(terminal, target)
    check_transition(None, S.NEW)
    with pytest.raises(IllegalTransition):
        check_transition(None, S.FILLED)
    with pytest.raises(IllegalTransition):
        check_transition(S.NEW, S.FILLED)  # never filled without being sent
    assert {S.NEW, S.SUBMITTED, S.ACCEPTED, S.PARTIALLY_FILLED} == OPEN


def test_a_filled_order_stays_filled_whatever_the_broker_says_next(tmp_path: Path) -> None:
    oms, fake, vault = paper_oms(tmp_path)
    order = approved(ExecutionMode.PAPER)
    oms.submit(order)
    oms.apply(fake.report(order.client_order_id, S.FILLED, 10, 100.0))
    assert oms.apply(BrokerUpdate(order.client_order_id, "b", S.CANCELED, Decimal(10), Decimal(100))) == []
    rec = oms.get(order.order_id)
    assert rec is not None and rec.status is S.FILLED and rec.filled_quantity == 10
    assert len(vault.records("order.contradicted")) == 1  # it does not raise in the kill switch's loop, nor go unseen


def test_every_transition_and_fill_is_in_the_hash_chain(tmp_path: Path) -> None:
    oms, fake, vault = paper_oms(tmp_path)
    order = approved(ExecutionMode.PAPER)
    oms.submit(order)
    oms.apply(fake.report(order.client_order_id, S.PARTIALLY_FILLED, 4, 100.0))
    oms.apply(fake.report(order.client_order_id, S.FILLED, 10, 101.0))
    with oms.store.read() as conn:
        stored = conn.execute("SELECT from_status, to_status FROM order_transitions ORDER BY id").fetchall()
        fills = conn.execute("SELECT fill_id FROM fills").fetchall()
    path = [(r["from_status"], r["to_status"]) for r in stored]
    assert path == [
        (None, "NEW"),
        ("NEW", "SUBMITTED"),
        ("SUBMITTED", "ACCEPTED"),
        ("ACCEPTED", "PARTIALLY_FILLED"),
        ("PARTIALLY_FILLED", "FILLED"),
    ]
    audited = [r.payload for r in vault.records("order.transition")]
    assert len(audited) == len(path)
    assert len(vault.records("order.fill")) == len(fills) == 2
    assert vault.verify().ok


# ---------------------------------------------------------------------- cumulative reports
def test_cumulative_reports_are_booked_once_even_after_a_restart(tmp_path: Path) -> None:
    oms, fake, _ = paper_oms(tmp_path)
    order = approved(ExecutionMode.PAPER)
    oms.submit(order)
    cid = order.client_order_id
    first = oms.apply(fake.report(cid, S.PARTIALLY_FILLED, 3, 10.0, fees=0.3))
    assert [(f.quantity, f.price, f.fees) for f in first] == [(Decimal(3), Decimal(10), Decimal("0.3"))]
    assert oms.apply(fake.report(cid, S.PARTIALLY_FILLED, 3, 10.0, fees=0.3)) == []  # seen twice
    second = oms.apply(fake.report(cid, S.PARTIALLY_FILLED, 5, 10.4, fees=0.5))
    assert [(f.quantity, f.price, f.fees) for f in second] == [(Decimal(2), Decimal("11"), Decimal("0.2"))]
    restarted, _, _ = paper_oms(tmp_path, fake)  # a new process on the same store
    assert restarted.apply(fake.report(cid, S.PARTIALLY_FILLED, 5, 10.4, fees=0.5)) == []
    last = restarted.apply(fake.report(cid, S.FILLED, 10, 10.7, fees=1.0))
    assert [f.quantity for f in last] == [Decimal(5)]
    with restarted.store.read() as conn:
        rows = conn.execute("SELECT quantity, price, fees FROM fills ORDER BY ts, rowid").fetchall()
    qty = sum(Decimal(r["quantity"]) for r in rows)
    cost = sum(Decimal(r["quantity"]) * Decimal(r["price"]) for r in rows)
    assert qty == 10 and cost == Decimal("107.0") and sum(Decimal(r["fees"]) for r in rows) == Decimal("1.0")
    rec = restarted.get(order.order_id)
    assert rec is not None and rec.status is S.FILLED and rec.filled_quantity == 10


def test_a_report_for_an_unknown_order_is_audited_not_booked(tmp_path: Path) -> None:
    oms, _, vault = paper_oms(tmp_path)
    assert oms.apply(BrokerUpdate("qr-unknown", "b-x", S.FILLED, Decimal(1), Decimal(1))) == []
    assert vault.records("order.unknown_update")


# ---------------------------------------------------------------------- broker failures and cancels
def test_a_cancel_the_broker_cannot_confirm_leaves_the_order_open(tmp_path: Path) -> None:
    oms, fake, vault = paper_oms(tmp_path)
    order = approved(ExecutionMode.PAPER)
    oms.submit(order)
    fake.cancel_error = TimeoutError("no answer")
    rec = oms.cancel(order.order_id, "operator")
    assert rec is not None and rec.status is S.ACCEPTED  # still live at the broker as far as anyone knows
    assert vault.records("order.cancel_error")
    fake.cancel_error = None
    final = oms.cancel(order.order_id, "again")
    assert final is not None and final.status is S.CANCELED


def test_a_shadow_order_is_cancelled_locally(tmp_path: Path) -> None:
    rt = runtime(tmp_path)
    out = rt.service.submit_intent(intent(), portfolio(), market(), NOW)
    assert out.order is not None and out.order.status is S.ACCEPTED
    gone = rt.oms.cancel(out.order.order_id, "test")
    assert gone is not None and gone.status is S.CANCELED
    assert rt.oms.simulated is not None and rt.oms.simulated.open_orders() == []


def test_reconcile_reports_both_sides(tmp_path: Path) -> None:
    oms, fake, vault = paper_oms(tmp_path)
    ours = approved(ExecutionMode.PAPER)
    oms.submit(ours)
    fake.report(ours.client_order_id, S.FILLED, 10, 100.0)  # filled at the broker while we were away
    fake.state["qr-elsewhere"] = (S.ACCEPTED, Decimal(0), None)  # placed outside the OMS
    gone = approved(ExecutionMode.PAPER, quantity=12)
    oms.submit(gone)
    del fake.state[gone.client_order_id]  # the broker no longer knows it
    [report] = oms.reconcile()
    assert report.updated == [ours.order_id] and report.missing_at_broker == [gone.order_id]
    assert report.unknown_to_us == ["qr-elsewhere"]
    rec = oms.get(ours.order_id)
    assert rec is not None and rec.status is S.FILLED and vault.records("oms.reconcile")


def test_orders_say_which_parameter_set_decided_them(tmp_path: Path) -> None:
    """N-f: from the strategy through its intent, the approved order and the store, the hash its certification and
    trials are filed under."""
    from quantradar.data_hub.synthetic import gbm
    from quantradar.execution.runner import ReplayRunner
    from quantradar.quant.audit.trials import canonical_params, params_hash
    from quantradar.quant.strategies import build_strategy

    rt = runtime(tmp_path)
    data = gbm(120, seed=3)
    data.attrs["symbol"] = "AAPL"
    ReplayRunner(rt.service).run(build_strategy("momentum", lookback=15), data)
    expected = params_hash(canonical_params("momentum", {"lookback": 15}))
    with rt.store.read() as conn:
        ids = [r[0] for r in conn.execute("SELECT order_id FROM orders")]
    records = [rt.oms.get(i) for i in ids]
    assert records and {(r.strategy_id, r.strategy_params_hash) for r in records if r} == {("momentum", expected)}


def test_a_store_from_before_parameter_hashes_still_opens(tmp_path: Path) -> None:
    from quantradar.core.storage.sqlite import migrate
    from quantradar.execution.store import MIGRATIONS, NAMESPACE

    path = tmp_path / "execution.db"
    migrate(path, MIGRATIONS[:1], namespace=NAMESPACE)
    store = ExecutionStore(path)
    with store.write() as conn:
        conn.execute(
            """INSERT INTO orders (order_id, client_order_id, intent_id, decision_id, strategy_id, strategy_version,
               origin, broker, mode, symbol, asset_class, side, quantity, order_type, tif, status, created_at,
               updated_at) VALUES ('o', 'c', 'i', 'd', 'momentum', '1', 'strategy', 'simulated', 'SHADOW', 'AAPL',
               'equity', 'BUY', '1', 'MARKET', 'DAY', 'FILLED', 't', 't')"""
        )
    with store.read() as conn:
        assert conn.execute("SELECT strategy_params_hash FROM orders").fetchone()[0] == ""
