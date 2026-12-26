"""The book from recorded fills: average cost, realised and unrealised P&L, cash and equity."""

from __future__ import annotations

from collections.abc import Iterator
from contextlib import contextmanager
from datetime import timedelta
from decimal import Decimal
from pathlib import Path
from typing import Any

import pytest

from quantradar.app.portfolio import portfolio_view
from quantradar.core.types import Side
from tests.execution import helpers as h

D = Decimal


class Rows:
    """An execution store stand-in: just the fills table, oldest first."""

    def __init__(self, fills: list[tuple[str, str, str, str, str]]) -> None:
        self.fills = [dict(zip(("symbol", "side", "quantity", "price", "fees"), f, strict=True)) for f in fills]

    @contextmanager
    def read(self) -> Iterator[Any]:
        rows = self.fills

        class Conn:
            def execute(self, sql: str, params: Any = ()) -> Any:
                class Cursor:
                    def fetchall(self) -> list[dict[str, str]]:
                        return rows

                return Cursor()

        yield Conn()


def test_average_cost_realised_and_unrealised() -> None:
    store = Rows(
        [
            ("AAPL", "buy", "10", "100", "1"),
            ("AAPL", "buy", "10", "110", "1"),
            ("AAPL", "sell", "5", "120", "1"),
        ]
    )
    view = portfolio_view(store, D(10_000), h.NOW, {"AAPL": (D(130), h.NOW)})
    (pos,) = view.positions
    assert pos.quantity == 15 and pos.avg_cost == 105 and pos.mark == 130
    assert pos.unrealized_pnl == (130 - 105) * 15 and pos.market_value == 130 * 15
    assert view.realized_pnl == (120 - 105) * 5 and view.fees == 3
    assert view.cash == D(10_000) - 1000 - 1100 + 600 - 3
    assert view.equity == view.cash + 130 * 15 and view.total_pnl == view.equity - 10_000
    assert view.as_dict()["positions"][0]["mark_time"] == h.NOW.isoformat()


def test_a_flip_closes_at_the_old_cost_and_opens_at_the_fill() -> None:
    view = portfolio_view(
        Rows([("BTC", "buy", "2", "100", "0"), ("BTC", "sell", "3", "90", "0")]), D(1000), h.NOW, None
    )
    (pos,) = view.positions
    assert pos.quantity == -1 and pos.avg_cost == 90 and pos.mark == 90 and pos.mark_time is None
    assert view.realized_pnl == (90 - 100) * 2 and view.equity == view.cash - 90


def test_a_flat_symbol_has_no_position_but_keeps_its_pnl() -> None:
    view = portfolio_view(Rows([("X", "sell", "1", "50", "0.5"), ("X", "buy", "1", "40", "0.5")]), D(0), h.NOW)
    assert view.positions == [] and view.realized_pnl == 10 and view.equity == 10 - 1 and view.fills == 2


def test_the_book_is_read_from_the_execution_store(tmp_path: Path) -> None:
    rt = h.runtime(tmp_path)
    out = rt.service.submit_intent(h.intent("AAPL", Side.BUY, 10), h.portfolio(), h.market({"AAPL": 100.0}), h.NOW)
    assert out.order is not None
    rt.oms.on_bar("AAPL", h.NOW + timedelta(days=1), 101.0, 102.0, 100.0, 0.01, 1e6)
    view = portfolio_view(rt.store, D(100_000), h.NOW)
    (pos,) = view.positions
    assert pos.symbol == "AAPL" and pos.quantity == 10 and view.fills == 1
    assert pos.avg_cost >= D(101) and view.fees >= 0  # filled at the next bar's open plus costs
    assert view.cash == D(100_000) - pos.avg_cost * 10 - view.fees
    assert view.equity == pytest.approx(view.cash + pos.market_value)
