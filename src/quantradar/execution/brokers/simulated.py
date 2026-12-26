"""The simulated paper broker (BACKTEST and SHADOW): orders never leave the machine.

It fills with the backtester's own rules and costs, so research and paper trading pay the same:

- fill prices come from ``quant.backtest.fills.entry_reference`` (market at the next bar's open; limit and
  stop with the gap rules), moved against the trader by the same ``CostModel`` (spread, slippage and
  square-root impact from the volatility and volume known at the decision bar), with its commission;
- a DAY or IOC order rests for one bar, like the backtester's; a GTC order rests until it fills or is
  cancelled.

``on_bar`` is driven by the caller (a replay, or live bars in SHADOW) through the OMS, which says each time which
orders rest (``hold``): the order store outlives this process, and other processes write to it. Each order fills
once, whole, under an id of its own, so two processes that both see a bar book it once.
"""

from __future__ import annotations

from collections.abc import Iterable
from datetime import datetime
from decimal import Decimal

from quantradar.core.types import OrderStatus, OrderType, Side, TimeInForce
from quantradar.execution.brokers.base import Balance, BrokerFill, BrokerOrder, BrokerUpdate, NotConfigured, OrderRef
from quantradar.quant.backtest.costs import CostModel
from quantradar.quant.backtest.fills import entry_reference

SUPPORTED = (OrderType.MARKET, OrderType.LIMIT, OrderType.STOP)


def _d(x: float) -> Decimal:
    return Decimal(repr(float(x)))  # exact: float -> Decimal -> float round-trips


class SimulatedPaperBroker:
    name = "simulated"
    venue = "simulated"
    live = False

    def __init__(self, costs: CostModel | None = None) -> None:
        self.costs = costs if costs is not None else CostModel()
        self._resting: dict[str, BrokerOrder] = {}
        self._positions: dict[str, Decimal] = {}

    @staticmethod
    def _id(client_order_id: str) -> str:
        return "sim-" + client_order_id

    def account(self) -> str:
        return ""

    def balance(self) -> Balance:
        raise NotConfigured("a simulated book is worth what its fills left: execution.snapshots.book_portfolio")

    def submit(self, order: BrokerOrder) -> BrokerUpdate:
        if order.order_type not in SUPPORTED:
            return BrokerUpdate(
                order.client_order_id, None, OrderStatus.REJECTED, reason=f"{order.order_type.value} is not simulated"
            )
        self._resting[order.client_order_id] = order
        return BrokerUpdate(order.client_order_id, self._id(order.client_order_id), OrderStatus.ACCEPTED)

    def cancel(self, ref: OrderRef) -> BrokerUpdate | None:
        if self._resting.pop(ref.client_order_id, None) is None:
            return None
        return BrokerUpdate(
            ref.client_order_id, self._id(ref.client_order_id), OrderStatus.CANCELED, reason="cancelled"
        )

    def refresh(self, ref: OrderRef) -> BrokerUpdate | None:
        if ref.client_order_id in self._resting:
            return BrokerUpdate(ref.client_order_id, self._id(ref.client_order_id), OrderStatus.ACCEPTED)
        return None

    def open_orders(self) -> list[BrokerUpdate]:
        return [BrokerUpdate(c, self._id(c), OrderStatus.ACCEPTED) for c in self._resting]

    def positions(self) -> dict[str, Decimal]:
        return {s: q for s, q in self._positions.items() if q != 0}

    def hold(self, symbol: str, orders: Iterable[BrokerOrder]) -> None:
        """Rest exactly ``orders`` on ``symbol``."""
        self._resting = {cid: o for cid, o in self._resting.items() if o.symbol != symbol}
        self._resting.update((o.client_order_id, o) for o in orders)

    def on_bar(
        self,
        symbol: str,
        ts: datetime,
        o: float,
        h: float,
        low: float,
        sigma: float,
        adv: float,
    ) -> list[BrokerUpdate]:
        """Fill or expire the orders resting on ``symbol`` with bar t's prices; ``sigma`` and ``adv`` are the
        values known at bar t-1 (the decision bar), as in the backtester."""
        out = []
        for cid, order in list(self._resting.items()):
            if order.symbol != symbol:
                continue
            side = 1 if order.side is Side.BUY else -1
            limit = float(order.limit_price) if order.limit_price is not None else None
            stop = float(order.stop_price) if order.stop_price is not None else None
            ref = entry_reference(order.order_type.value, side, o, h, low, limit, stop)
            if ref is None:
                if order.tif is not TimeInForce.GTC:
                    del self._resting[cid]
                    out.append(BrokerUpdate(cid, self._id(cid), OrderStatus.EXPIRED, reason="did not trade in its bar"))
                continue
            del self._resting[cid]
            qty = float(order.quantity)
            price, _spread, _impact = self.costs.fill_price(side, ref, qty, sigma, adv)
            commission = self.costs.commission(qty, qty * price)
            fill = BrokerFill(self._id(cid), order.quantity, _d(price), _d(commission), ts)
            signed = order.quantity if side > 0 else -order.quantity
            self._positions[symbol] = self._positions.get(symbol, Decimal(0)) + signed
            out.append(BrokerUpdate(cid, self._id(cid), OrderStatus.FILLED, order.quantity, fill.price, (fill,)))
        return out
