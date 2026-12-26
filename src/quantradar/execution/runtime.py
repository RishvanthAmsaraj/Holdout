"""Wiring the execution plane from settings: one store, one audit vault (shared with the radar), one kill
switch, the gate, the OMS, the approval book, the risk engine and the service that ties them together.

``halt_everything`` is the kill switch as the CLI and the API press it: it halts first and wires afterwards."""

from __future__ import annotations

from collections.abc import Callable, Mapping
from dataclasses import dataclass
from pathlib import Path

from quantradar.core.audit import AuditVault
from quantradar.core.clock import Clock, SystemClock
from quantradar.core.config import Settings
from quantradar.execution.admission import Certificate, Certifications
from quantradar.execution.halting import halt
from quantradar.execution.hitl import ApprovalBook
from quantradar.execution.killswitch import HaltReport, KillSwitch
from quantradar.execution.modes import ExecutionModeGate, LiveConfirmation
from quantradar.execution.oms import OMS, AdapterLike
from quantradar.execution.records import Records
from quantradar.execution.risk import RiskEngine
from quantradar.execution.service import ExecutionService, Snapshots
from quantradar.execution.snapshots import own_book
from quantradar.execution.store import FILE_NAME, ExecutionStore
from quantradar.quant.backtest.costs import CostModel

VAULT_NAME = "audit.db"  # in the data directory


class StoredCertifications:
    """The verdicts in the data directory, opened when a live admission first asks for one: nothing else, a halt least
    of all, depends on that file."""

    def __init__(self, path: Path) -> None:
        self._path = path
        self._store: Certifications | None = None

    def by_hash(
        self, strategy_id: str, version: str, params_hash: str, *, asset_class: str | None = None
    ) -> Certificate | None:
        if self._store is None:
            from quantradar.quant.audit.certificates import CertificationStore

            self._store = CertificationStore(self._path)
        return self._store.by_hash(strategy_id, version, params_hash, asset_class=asset_class)


@dataclass
class ExecutionRuntime:
    settings: Settings
    store: ExecutionStore
    audit: AuditVault | None
    records: Records
    kill_switch: KillSwitch
    gate: ExecutionModeGate
    oms: OMS
    approvals: ApprovalBook
    engine: RiskEngine
    service: ExecutionService


def build_runtime(
    settings: Settings,
    *,
    data_dir: Path | str | None = None,
    audit: AuditVault | Path | bool | None = True,
    confirmation: LiveConfirmation | None = None,
    certifications: Certifications | None = None,
    env: Mapping[str, str] | None = None,
    costs: CostModel | None = None,
    adapters: Mapping[str, AdapterLike] | None = None,
    clock: Clock | None = None,
    snapshots: Snapshots | None = None,
    store: ExecutionStore | None = None,
) -> ExecutionRuntime:
    """``audit=True`` uses ``<data_dir>/audit.db`` (the radar's vault); pass a vault, a path (opened only when records
    are written to it, for a halt that must not wait for it), or ``None`` for none.
    ``snapshots``: the book that a flatten closes (default: the one the recorded fills leave)."""
    root = Path(data_dir if data_dir is not None else settings.data_dir)
    vault = AuditVault(root / VAULT_NAME) if audit is True else (audit or None)
    clk = clock or SystemClock()
    store = store or ExecutionStore(root / FILE_NAME)
    records = Records(store, vault, clk)
    kill_switch = KillSwitch(root, store, records, clk)
    gate = ExecutionModeGate(
        settings,
        kill_switch,
        env=env,
        confirmation=confirmation,
        certifications=certifications or StoredCertifications(root / "research" / "certifications.db"),
        audit=records,
        clock=clk,
    )
    oms = OMS(store, gate, audit=records, clock=clk, costs=costs, adapters=adapters, env=env)
    approvals = ApprovalBook(store, audit=records, clock=clk)
    ex = settings.execution
    engine = RiskEngine(
        ex.risk, confirm_required=ex.confirm_required, approval_ttl_s=ex.approval_ttl_s, quote=ex.ccxt_quote
    )
    service = ExecutionService(
        engine,
        oms,
        approvals,
        kill_switch,
        store,
        audit=records,
        flatten_on_halt=ex.kill_switch_flatten,
        snapshots=snapshots or own_book(store, ex.mode, clk, quote=ex.ccxt_quote),
    )
    opened = vault if isinstance(vault, AuditVault) else None
    return ExecutionRuntime(settings, store, opened, records, kill_switch, gate, oms, approvals, engine, service)


def halt_everything(
    data_dir: Path,
    actor: str,
    reason: str,
    settings: Callable[[], Settings],
    *,
    runtime: Callable[[], ExecutionRuntime] | None = None,
) -> HaltReport:
    """Halt all routing on ``data_dir``, cancel every open order, and flatten if that is configured. The halt file is
    written before ``settings`` is even asked for. ``runtime``: one that is wired already, to use if it works. The
    audit vault is not opened before everything else is done. ``KillSwitchError`` says what did not work, and carries
    the report of what did."""

    def engage(store: Path | None) -> HaltReport:
        if store is None and runtime is not None:
            rt = runtime()
        else:
            own = None if store is None else ExecutionStore(store)
            rt = build_runtime(settings(), data_dir=data_dir, audit=data_dir / VAULT_NAME, store=own)
        return rt.service.engage(actor, reason)

    return halt(data_dir, actor, reason, engage)
