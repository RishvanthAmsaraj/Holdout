from datetime import UTC, datetime, timedelta
from pathlib import Path

import pandas as pd
import pytest

from quantradar.core.storage import Lake
from quantradar.data_hub.pit_store import PITStore
from quantradar.data_hub.provider import Adjustment
from quantradar.data_hub.synthetic import corporate_actions_example, gbm, to_bar_records

T0 = datetime(2020, 1, 1, tzinfo=UTC)
FAR = datetime(2030, 1, 1, tzinfo=UTC)


@pytest.fixture
def setup(tmp_path: Path) -> tuple[PITStore, pd.DataFrame, pd.DataFrame]:
    s = PITStore(Lake(tmp_path))
    frame = gbm(40, seed=11, start="2024-01-02")
    s.write_bars(to_bar_records(frame, "AAA"))
    actions = corporate_actions_example("AAA", frame, split_at=20, ratio=2.0)
    s.write_actions(actions)
    return s, frame, actions


def test_split_after_as_of_never_changes_prices(setup: tuple[PITStore, pd.DataFrame, pd.DataFrame]) -> None:
    s, _frame, actions = setup
    ex = actions["ex_date"].iloc[0].to_pydatetime()
    as_of = ex - timedelta(days=1)
    raw = s.get_bars(["AAA"], T0, FAR, "1d", as_of_timestamp=as_of)
    adj = s.get_bars(["AAA"], T0, FAR, "1d", as_of_timestamp=as_of, adjustment=Adjustment.SPLITS)
    assert adj["close"].tolist() == pytest.approx(raw["close"].tolist())


def test_split_known_by_as_of_adjusts_only_earlier_bars(setup: tuple[PITStore, pd.DataFrame, pd.DataFrame]) -> None:
    s, _frame, actions = setup
    raw = s.get_bars(["AAA"], T0, FAR, "1d", as_of_timestamp=FAR)
    adj = s.get_bars(["AAA"], T0, FAR, "1d", as_of_timestamp=FAR, adjustment=Adjustment.SPLITS)
    ex = actions["ex_date"].iloc[0]
    before = raw["bar_start"] < ex
    assert adj.loc[before, "close"].tolist() == pytest.approx((raw.loc[before, "close"] / 2.0).tolist())
    assert adj.loc[~before, "close"].tolist() == pytest.approx(raw.loc[~before, "close"].tolist())
    assert adj.loc[before, "volume"].tolist() == pytest.approx((raw.loc[before, "volume"] * 2.0).tolist())


def test_dividend_total_return_adjustment(tmp_path: Path) -> None:
    s = PITStore(Lake(tmp_path))
    frame = gbm(10, seed=12, start="2024-06-03")
    s.write_bars(to_bar_records(frame, "DIV"))
    ex = frame.index[5].normalize()
    s.write_actions(
        pd.DataFrame(
            {
                "symbol": ["DIV"],
                "action": ["dividend"],
                "ex_date": [ex],
                "ratio": [0.0],
                "amount": [1.0],
                "announced_at": [ex],
                "knowledge_ts": [ex],
                "source": ["t"],
            }
        )
    )
    raw = s.get_bars(["DIV"], T0, FAR, "1d", as_of_timestamp=FAR)
    tr = s.get_bars(["DIV"], T0, FAR, "1d", as_of_timestamp=FAR, adjustment=Adjustment.TOTAL_RETURN)
    prev_close = raw["close"].iloc[4]
    assert tr["close"].iloc[0] == pytest.approx(raw["close"].iloc[0] * (1 - 1.0 / prev_close))
    assert tr["close"].iloc[5] == pytest.approx(raw["close"].iloc[5])
    splits_only = s.get_bars(["DIV"], T0, FAR, "1d", as_of_timestamp=FAR, adjustment=Adjustment.SPLITS)
    assert splits_only["close"].tolist() == pytest.approx(raw["close"].tolist())
