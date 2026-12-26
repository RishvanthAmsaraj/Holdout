"""The execution-mode gate (SPEC 4.4, layer 3): where an approved order may go, and whether it may go at all.

| Mode | Route |
|---|---|
| BACKTEST, SHADOW (default) | the simulated paper broker: nothing leaves the machine |
| PAPER | a broker's paper or testnet account (paper credentials) |
| LIVE | a broker's live account (real money) |

LIVE requires every one of these, re-checked for every order, each with its own refusal reason:

1. ``execution.mode`` is LIVE;
2. ``ALLOW_LIVE_TRADING`` is exactly ``true`` in the process environment (read from the environment only);
3. a ``LiveConfirmation`` made by ``quantradar trade live --confirm-live`` after the operator typed the
   account id, which must equal ``execution.live_account_id``;
4. the broker's live credentials (``*_LIVE_*`` names, distinct from the paper ones) are present;
5. the kill switch is clear;
6. for a strategy's orders, an admission (``execution.admission``) for its exact version, parameters and asset
   class: a PASS certification, on real data and on the order's symbol, or an override with an operator and a
   reason (written to the audit vault). No setting lifts this one.

In every mode an order must have passed the configured limits, not those of some other ``RiskEngine``. While the kill
switch is engaged nothing is routed, in any mode, except a close (``purpose "flatten"``), which is reduce-only by
construction.
"""

from __future__ import annotations

import os
import stat
import tomllib
from collections.abc import Mapping
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from pathlib import Path
from typing import Literal

from quantradar.core.audit import AuditVault
from quantradar.core.clock import Clock, SystemClock
from quantradar.core.config import LIVE_OPT_IN_VAR, Settings
from quantradar.core.types import AssetClass, ExecutionMode, OrderType, Origin, TimeInForce
from quantradar.execution.admission import (
    Admissions,
    Admittable,
    CertificationOverride,
    Certifications,
    Ordered,
)
from quantradar.execution.killswitch import KillSwitch
from quantradar.execution.records import Records
from quantradar.execution.risk import ApprovedOrder, limits_hash, verify

MAX_APPROVAL_AGE = timedelta(seconds=30)  # a LIVE order goes out on the snapshot it was approved on, not later
Route = Literal["simulated", "paper", "live"]
ROUTES: Mapping[ExecutionMode, Route] = {
    ExecutionMode.BACKTEST: "simulated",
    ExecutionMode.SHADOW: "simulated",
    ExecutionMode.PAPER: "paper",
    ExecutionMode.LIVE: "live",
}
PAPER_CREDENTIALS = {
    "alpaca": ("ALPACA_PAPER_API_KEY", "ALPACA_PAPER_SECRET_KEY"),
    "ccxt": ("CCXT_SANDBOX_API_KEY", "CCXT_SANDBOX_SECRET"),
    "ibkr": (),
}
LIVE_CREDENTIALS = {
    "alpaca": ("ALPACA_LIVE_API_KEY", "ALPACA_LIVE_SECRET_KEY"),
    "ccxt": ("CCXT_LIVE_API_KEY", "CCXT_LIVE_SECRET"),
    "ibkr": (),
}


@dataclass(frozen=True)
class LiveConfirmation:
    """Made by ``quantradar trade live --confirm-live`` once the operator has typed the account id."""

    operator: str
    account_id: str
    confirmed_at: datetime


@dataclass(frozen=True)
class GateDecision:
    allowed: bool
    route: Route
    broker: str
    reasons: tuple[str, ...] = field(default=())


def broker_for(asset_class: AssetClass, settings: Settings) -> str:
    return "ccxt" if asset_class is AssetClass.CRYPTO else settings.execution.equity_broker


def state_dir_blockers(data_dir: Path, *, pinned: tuple[int, int] | None = None) -> list[str]:
    """Why ``data_dir`` cannot hold a LIVE process's state (the kill switch, ``execution.db``, the audit vault):
    whoever can write it, or move it aside and put another in its place, can clear the kill switch without the
    CLI. So (Phase 1 review R7-05, R8-06):

    - it is outside any Holdout checkout (the agent's working tree) and given by its physical path;
    - the process's own user owns it, and neither group nor others can write it;
    - every directory above it is owned by root or that user and writable by neither group nor others (a sticky
      directory such as ``/tmp`` excepted: nobody else can rename what it holds);
    - it is the directory the process started with (``pinned``: its device and inode then), not a replacement.

    That the agent's OS user is neither of those owners is the operator's to arrange; SECURITY.md says how."""
    out: list[str] = []
    given = Path(os.path.abspath(data_dir))
    real = Path(data_dir).resolve()
    if given != real:
        out.append(f"the data directory {given} goes through a symlink: configure its physical path {real}")
    for d in (real, *real.parents):
        if _is_checkout(d):
            out.append(f"the data directory {real} is inside a Holdout checkout ({d}), the agent's working tree")
            break
    uid = os.geteuid()
    try:
        st = real.stat()
    except OSError:
        return [*out, f"the data directory {real} cannot be inspected"]
    if st.st_uid != uid:
        out.append(f"the data directory {real} is owned by uid {st.st_uid}, not by this process's user ({uid})")
    if st.st_mode & 0o022:
        out.append(f"the data directory {real} is writable by group or others (mode {oct(st.st_mode & 0o777)})")
    for d in real.parents:
        try:
            up = d.stat()
        except OSError:
            out.append(f"{d}, above the data directory, cannot be inspected")
            break
        if up.st_uid not in (0, uid):
            out.append(f"{d}, above the data directory, is owned by uid {up.st_uid}: its owner can replace it")
        elif up.st_mode & 0o022 and not up.st_mode & stat.S_ISVTX:
            mode = oct(up.st_mode & 0o777)
            out.append(f"{d}, above the data directory, is writable by group or others (mode {mode})")
    if pinned is not None and (st.st_dev, st.st_ino) != pinned:
        out.append(f"the data directory {real} was replaced after this process opened it")
    return out


def dir_identity(path: Path) -> tuple[int, int] | None:
    """(device, inode) of a directory, to notice it being swapped for another later."""
    try:
        st = Path(path).resolve().stat()
    except OSError:
        return None
    return st.st_dev, st.st_ino


def _is_checkout(d: Path) -> bool:
    """A Holdout source tree: its ``pyproject.toml`` names the project, or it holds both ``.claude/`` and
    ``src/quantradar/`` (a ``.claude/`` alone is also every Claude Code user's home configuration, R8-16)."""
    if (d / ".claude").is_dir() and (d / "src" / "quantradar").is_dir():
        return True
    pyproject = d / "pyproject.toml"
    if not pyproject.is_file():
        return False
    try:
        project = tomllib.loads(pyproject.read_text(encoding="utf-8", errors="replace")).get("project", {})
    except (OSError, tomllib.TOMLDecodeError):
        return False
    return isinstance(project, dict) and project.get("name") == "quantradar"


class ExecutionModeGate:
    def __init__(
        self,
        settings: Settings,
        kill_switch: KillSwitch,
        *,
        env: Mapping[str, str] | None = None,
        confirmation: LiveConfirmation | None = None,
        certifications: Certifications | None = None,
        audit: Records | AuditVault | Path | None = None,
        clock: Clock | None = None,
    ) -> None:
        self.settings = settings
        self.limits = limits_hash(settings.execution.risk)
        self.mode = settings.execution.mode
        self.route: Route = ROUTES[self.mode]
        self.kill_switch = kill_switch
        self._env = env
        self.confirmation = confirmation
        self.clock = clock or SystemClock()
        self.admissions = Admissions(
            certifications,
            kill_switch.data_dir,
            records=Records.over(kill_switch.store, audit, self.clock),
            clock=self.clock,
        )

    @property
    def env(self) -> Mapping[str, str]:
        return os.environ if self._env is None else self._env

    def _missing(self, names: tuple[str, ...]) -> list[str]:
        return [n for n in names if not self.env.get(n)]

    # ------------------------------------------------------------------ LIVE conditions
    def live_blockers(self, broker: str) -> list[str]:
        """Every unmet LIVE condition that does not depend on the order."""
        out = []
        if self.settings.execution.mode is not ExecutionMode.LIVE:
            out.append(f"execution.mode is {self.settings.execution.mode.value}, not LIVE")
        if self.env.get(LIVE_OPT_IN_VAR) != "true":
            out.append(f"{LIVE_OPT_IN_VAR} is not exactly 'true' in the process environment")
        expected = self.settings.execution.live_account_id
        if self.confirmation is None:
            out.append("no live confirmation: run `quantradar trade live --confirm-live` and type the account id")
        elif not expected:
            out.append("execution.live_account_id is not set, so no typed account id can match it")
        elif self.confirmation.account_id != expected:
            out.append("the typed account id does not match execution.live_account_id")
        if broker not in LIVE_CREDENTIALS or (broker == "ibkr"):
            out.append(f"no live adapter is configured for broker {broker!r}")
        else:
            missing = self._missing(LIVE_CREDENTIALS[broker])
            if missing:
                out.append(f"live credentials missing: {', '.join(missing)}")
        if self.kill_switch.engaged():
            out.append("the kill switch is engaged")
        out += state_dir_blockers(self.kill_switch.data_dir, pinned=self.kill_switch.identity)
        return out

    def admit(
        self,
        strategy: Admittable,
        asset_class: AssetClass,
        *,
        override: CertificationOverride | None = None,
    ) -> list[str]:
        """Before trading a strategy in LIVE: what blocks this version with these parameters in this asset class
        (``execution.admission``). Nothing does outside LIVE."""
        if self.mode is not ExecutionMode.LIVE:
            return []
        return self.admissions.admit(strategy, asset_class, override=override)

    def admit_as_ordered(self, order: Ordered, *, override: CertificationOverride | None = None) -> list[str]:
        """The same, for an order that a strategy decided and a person approves."""
        if self.mode is not ExecutionMode.LIVE:
            return []
        return self.admissions.admit_as_ordered(order, override=override)

    # ------------------------------------------------------------------ per order
    def check(self, order: ApprovedOrder) -> GateDecision:
        broker = broker_for(order.asset_class, self.settings)
        reasons: list[str] = []
        if not verify(order):
            reasons.append("the order was not minted by the risk engine, or changed since")
        if order.mode is not self.mode:
            reasons.append(f"the order was approved for {order.mode.value}; the gate is in {self.mode.value}")
        if order.limits != self.limits:
            reasons.append("the order was approved under other limits than the configured ones")
        halted = self.kill_switch.engaged()
        if halted and order.purpose != "flatten":
            reasons.append("the kill switch is engaged: no routing until it is cleared")
        if self.route == "live":
            reasons += [
                r for r in self.live_blockers(broker) if not (order.purpose == "flatten" and "kill switch" in r)
            ]
            if late := self.too_late(order):
                reasons.append(late)
            if order.origin is Origin.STRATEGY and order.purpose == "trade":
                reasons += self.admissions.blockers(order)
        elif self.route == "paper":
            missing = self._missing(PAPER_CREDENTIALS.get(broker, ("?",)))
            if broker == "ibkr":
                reasons.append("the IBKR adapter is not configured")
            elif missing:
                reasons.append(f"paper credentials missing: {', '.join(missing)}")
        for_the_day = order.tif is TimeInForce.DAY and order.order_type is not OrderType.MARKET
        if self.route != "simulated" and broker == "ccxt" and for_the_day:
            reasons.append("a crypto exchange never closes, so no order lasts for the day: ask for gtc or ioc")
        return GateDecision(
            not reasons, self.route, "simulated" if self.route == "simulated" else broker, tuple(reasons)
        )

    def too_late(self, order: ApprovedOrder) -> str:
        """In LIVE an order goes out on the snapshot it was approved on. A close goes out however long the ones before
        it took. Asked by ``check``, and again directly before the order is sent."""
        if self.route != "live" or order.purpose == "flatten":
            return ""
        if abs(self.clock.now() - order.approved_at) <= MAX_APPROVAL_AGE:
            return ""
        return f"the order was approved at {order.approved_at.isoformat()}: evaluate it again"
