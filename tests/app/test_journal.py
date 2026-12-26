"""The episodic trade journal: round trips from fills, their outcome and context, and similar past episodes."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

from quantradar.app.journal import (
    Episode,
    FillRow,
    Journal,
    RadarContext,
    episodes_from_fills,
    fills_from_store,
)
from quantradar.core.types import Side
from tests.execution import helpers as h

T0 = datetime(2026, 3, 2, 15, 0, tzinfo=UTC)


def fill(
    n: int, side: str, qty: float, price: float, *, fees: float = 1.0, strategy: str = "momentum", **kw: object
) -> FillRow:
    return FillRow(
        order_id=f"o{n}",
        intent_id=f"i{n}",
        strategy_id=strategy,
        symbol=str(kw.pop("symbol", "AAPL")),
        side=side,
        quantity=qty,
        price=price,
        fees=fees,
        ts=T0 + timedelta(hours=n),
        purpose=str(kw.pop("purpose", "trade")),
    )


def test_a_round_trip_is_one_episode_with_its_outcome() -> None:
    fills = [fill(1, "buy", 10, 100.0), fill(2, "buy", 10, 110.0), fill(3, "sell", 20, 120.0)]
    (ep,) = episodes_from_fills(fills, hypotheses={"i1": "breakout", "i3": "target reached"}.get)
    assert ep.side == "long" and ep.closed_at == fills[2].ts and ep.quantity == 20
    assert ep.entry_price == pytest.approx(105.0) and ep.exit_price == pytest.approx(120.0)
    assert ep.fees == pytest.approx(3.0) and ep.pnl == pytest.approx(15.0 * 20 - 3.0)
    assert ep.return_pct == pytest.approx((300.0 - 3.0) / (105.0 * 20))
    assert ep.hypothesis == "breakout" and ep.exit_reason == "target reached"
    assert ep.order_ids == ("o1", "o2", "o3")


def test_a_short_round_trip_gains_when_the_price_falls() -> None:
    (ep,) = episodes_from_fills([fill(1, "sell", 5, 100.0, fees=0.0), fill(2, "buy", 5, 90.0, fees=0.0)])
    assert ep.side == "short" and ep.pnl == pytest.approx(50.0) and ep.exit_reason == "strategy exit"


def test_a_flip_closes_one_episode_and_opens_the_next_with_the_remainder() -> None:
    fills = [fill(1, "buy", 10, 100.0, fees=2.0), fill(2, "sell", 15, 110.0, fees=3.0)]
    closed, opened = episodes_from_fills(fills)
    assert closed.side == "long" and closed.pnl == pytest.approx(100.0 - 2.0 - 2.0)  # 2/3 of the flip's fees
    assert opened.side == "short" and opened.closed_at is None and opened.quantity == pytest.approx(5.0)
    assert opened.fees == pytest.approx(1.0) and opened.entry_price == pytest.approx(110.0)


def test_strategies_and_symbols_keep_their_own_episodes() -> None:
    fills = [
        fill(1, "buy", 1, 10.0, strategy="a"),
        fill(2, "buy", 1, 20.0, strategy="b"),
        fill(3, "buy", 1, 30.0, symbol="MSFT"),
        fill(4, "sell", 1, 11.0, strategy="a"),
    ]
    eps = {(e.strategy_id, e.symbol): e for e in episodes_from_fills(fills)}
    assert eps["a", "AAPL"].closed_at is not None and eps["b", "AAPL"].closed_at is None
    assert eps["momentum", "MSFT"].closed_at is None and len(eps) == 3


def test_a_kill_switch_close_ends_the_strategies_episodes() -> None:
    """The flatten order is the kill switch's own, not a strategy's: its fill closes every strategy's episode on
    the symbol rather than opening one of its own."""
    fills = [
        fill(1, "buy", 10, 100.0, strategy="a", fees=0.0),
        fill(2, "buy", 5, 100.0, strategy="b", fees=0.0),
        fill(3, "sell", 15, 90.0, strategy="kill_switch.flatten", purpose="flatten", fees=1.5),
    ]
    eps = {e.strategy_id: e for e in episodes_from_fills(fills)}
    assert set(eps) == {"a", "b"}
    assert eps["a"].exit_reason == eps["b"].exit_reason == "kill switch flatten"
    assert eps["a"].pnl == pytest.approx(-100.0 - 1.0) and eps["b"].pnl == pytest.approx(-50.0 - 0.5)


def test_the_context_at_entry_and_exit_is_recorded() -> None:
    radar = (RadarContext("s1", "LONG", 0.8, "2026-03-02T14:00:00+00:00"),)
    (ep,) = episodes_from_fills(
        [fill(1, "buy", 1, 100.0), fill(2, "sell", 1, 101.0)],
        regime_at=lambda sym, ts: "bull calm" if ts == T0 + timedelta(hours=1) else "bear volatile",
        radar_at=lambda sym, ts: radar,
    )
    assert ep.regime_entry == "bull calm" and ep.regime_exit == "bear volatile"
    assert ep.radar_direction == "LONG" and ep.radar_conviction == 0.8


def _episode(n: int, regime: str, direction: str | None, conviction: float, ret: float) -> Episode:
    radar = (RadarContext(f"s{n}", direction, conviction, T0.isoformat()),) if direction else ()
    opened = T0 + timedelta(days=n)
    return Episode(
        f"ep{n}", "momentum", "AAPL", "long", opened, opened + timedelta(hours=5), 1.0, 100.0,
        100.0 * (1 + ret), 0.0, 100.0 * ret, ret, regime, regime, radar, "h", "strategy exit", (f"o{n}",),
    )  # fmt: skip


def test_the_journal_keeps_episodes_and_finds_similar_ones(tmp_path: Path) -> None:
    journal = Journal(tmp_path / "journal.db")
    journal.record_all(
        [
            _episode(1, "bull calm", "LONG", 0.9, 0.02),
            _episode(2, "bull calm", "LONG", 0.5, -0.01),
            _episode(3, "bear volatile", "SHORT", 0.9, 0.03),
            _episode(4, "bull volatile", None, 0.0, 0.01),
        ]
    )
    assert journal.get("ep3") == _episode(3, "bear volatile", "SHORT", 0.9, 0.03)
    assert [e.episode_id for e in journal.episodes()] == ["ep4", "ep3", "ep2", "ep1"]
    report = journal.similar(regime="bull calm", radar_direction="long", radar_conviction=0.9)
    assert [m.episode.episode_id for m in report.matches] == ["ep1", "ep2", "ep4"]  # ep4: the same trend
    assert report.matches[0].score == pytest.approx(1.0) and report.n == 3
    assert report.win_rate == pytest.approx(2 / 3) and report.mean_return_pct == pytest.approx(0.02 / 3)
    assert journal.similar(regime="sideways", radar_direction=None).n == 0


def test_episodes_are_read_from_the_execution_store(tmp_path: Path) -> None:
    rt = h.runtime(tmp_path)
    for day, side, held in ((0, Side.BUY, {}), (1, Side.SELL, {"AAPL": (10, 101.0)})):
        now = h.NOW + timedelta(days=day)
        book, quotes = h.portfolio(positions=held, as_of=now), h.market({"AAPL": 100.0}, now=now)
        out = rt.service.submit_intent(h.intent("AAPL", side, 10), book, quotes, now)
        assert out.order is not None
        rt.oms.on_bar("AAPL", now + timedelta(days=1), 101.0, 102.0, 100.0, 0.01, 1e6)
    fills = fills_from_store(rt.store)
    assert [(f.side, f.purpose, f.strategy_id) for f in fills] == [
        ("buy", "trade", "momentum"),
        ("sell", "trade", "momentum"),
    ]
    (ep,) = episodes_from_fills(fills)
    assert ep.closed_at is not None and ep.quantity == 10
