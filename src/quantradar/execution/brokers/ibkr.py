"""Interactive Brokers: a protocol-complete stub until someone configures it (see docs/brokers/ibkr.md).

The adapter would use ``ib_async`` (the ``[ibkr]`` extra, deliberately left out of ``[all]``: its PyPI
metadata says "BSD" in the license field but classifies it "Other/Proprietary", so users opt in after
checking). Every method raises ``NotConfigured``, so the OMS can list IBKR without anything ever reaching it.
"""

from __future__ import annotations

from decimal import Decimal

from quantradar.execution.brokers.base import Balance, BrokerOrder, BrokerUpdate, NotConfigured, OrderRef

MESSAGE = "the IBKR adapter is not configured: see docs/brokers/ibkr.md"


class IBKRBroker:
    name = "ibkr"
    venue = "ibkr"
    live = False

    def __init__(self, *, live: bool = False) -> None:
        self.live = live

    def account(self) -> str:
        raise NotConfigured(MESSAGE)

    def balance(self) -> Balance:
        raise NotConfigured(MESSAGE)

    def submit(self, order: BrokerOrder) -> BrokerUpdate:
        raise NotConfigured(MESSAGE)

    def cancel(self, ref: OrderRef) -> BrokerUpdate | None:
        raise NotConfigured(MESSAGE)

    def refresh(self, ref: OrderRef) -> BrokerUpdate | None:
        raise NotConfigured(MESSAGE)

    def open_orders(self) -> list[BrokerUpdate]:
        raise NotConfigured(MESSAGE)

    def positions(self) -> dict[str, Decimal]:
        raise NotConfigured(MESSAGE)
