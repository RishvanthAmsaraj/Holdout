"""The ``ApprovedOrder`` capability (SPEC 4.4, layer 2): the only object the OMS will route.

It is minted only here, by the risk engine, after an APPROVE decision (or an approval of a soft-rule
confirmation that re-evaluated cleanly). The constructor needs a private sentinel, and every order carries
an HMAC over all its fields under a key drawn at random when the process starts. The OMS calls ``verify``,
so an order built anywhere else, or changed after minting (``dataclasses.replace`` raises, and
``object.__setattr__`` breaks the signature), is refused. It also says which limits it passed (``limits``), and the
gate takes only the configured ones: an engine with limits of its own approves nothing that is routed (R4r1-38).

This is defence in depth: radar, quant and the MCP server cannot import the execution plane at all (import
contracts), and Python cannot make anything truly private to a module.
"""

from __future__ import annotations

import hashlib
import hmac
import json
import secrets
from dataclasses import dataclass, field, fields
from datetime import datetime
from decimal import Decimal
from typing import Any

from quantradar.core.config import RiskLimitsSettings
from quantradar.core.types import AssetClass, ExecutionMode, OrderType, Origin, Side, TimeInForce

PURPOSES = ("trade", "flatten")
_KEY = secrets.token_bytes(32)  # per process: an order never outlives the process that approved it
_MINT = object()


class ForgedOrderError(PermissionError):
    """An order that the risk engine did not mint, or that changed after it was minted."""


@dataclass(frozen=True)
class ApprovedOrder:
    order_id: str
    client_order_id: str
    intent_id: str
    decision_id: str
    strategy_id: str
    strategy_version: str
    strategy_params_hash: str  # "" when the intent did not say (only a strategy's LIVE orders need it)
    origin: Origin
    symbol: str
    asset_class: AssetClass
    side: Side
    quantity: Decimal
    order_type: OrderType
    limit_price: Decimal | None
    stop_price: Decimal | None
    tif: TimeInForce
    mode: ExecutionMode
    approved_at: datetime
    reference_price: Decimal  # the price the risk checks used
    purpose: str  # "trade", or "flatten": a reduce-only close that skips the limits (kill switch, operator)
    limits: str  # ``limits_hash`` of the limits it was checked against
    signature: str = field(repr=False)
    _token: object = field(default=None, repr=False, compare=False)

    def __post_init__(self) -> None:
        if self._token is not _MINT:
            raise ForgedOrderError("an ApprovedOrder can only be minted by the risk engine")
        if self.purpose not in PURPOSES:
            raise ValueError(f"purpose must be one of {PURPOSES}")
        object.__setattr__(self, "_token", None)  # the sentinel is never reachable from an order

    @property
    def notional(self) -> Decimal:
        return self.quantity * self.reference_price


_SIGNED = tuple(f.name for f in fields(ApprovedOrder) if f.name not in ("signature", "_token"))


def _canonical(values: dict[str, Any]) -> bytes:
    def enc(v: Any) -> Any:
        if isinstance(v, Decimal):
            return f"D:{v}"
        if isinstance(v, datetime):
            return f"T:{v.isoformat()}"
        return v.value if hasattr(v, "value") else v

    return json.dumps({k: enc(values[k]) for k in _SIGNED}, sort_keys=True, separators=(",", ":")).encode()


def _sign(values: dict[str, Any]) -> str:
    return hmac.new(_KEY, _canonical(values), hashlib.sha256).hexdigest()


def _mint(**values: Any) -> ApprovedOrder:
    """For the risk engine only."""
    return ApprovedOrder(**values, signature=_sign(values), _token=_MINT)


def verify(order: object) -> bool:
    """Was ``order`` minted in this process by the risk engine, and is it unchanged since?"""
    if type(order) is not ApprovedOrder:
        return False
    values = {name: getattr(order, name) for name in _SIGNED}
    return hmac.compare_digest(order.signature, _sign(values))


def limits_hash(limits: RiskLimitsSettings) -> str:
    text = json.dumps(limits.model_dump(mode="json"), sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(text.encode()).hexdigest()[:24]


def client_order_id(intent_id: str) -> str:
    """Deterministic per intent, so a retried submission of the same intent is recognised (idempotency). It has the form
    of a version 4 UUID without its dashes, which every venue takes: Kraken wants a UUID or at most 18 characters,
    OKX at most 32 letters and digits."""
    h = hashlib.sha256(intent_id.encode()).hexdigest()
    return f"{h[:12]}4{h[13:16]}{'89ab'[int(h[16], 16) % 4]}{h[17:32]}"
