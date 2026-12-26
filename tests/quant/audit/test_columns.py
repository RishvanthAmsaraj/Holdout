"""Extra columns of a frame: the look-ahead audit takes them as known at their bar, so a certificate says on what
grounds (R3r7-09)."""

from __future__ import annotations

from pathlib import Path
from typing import Any

import numpy as np
import pandas as pd
import pytest

from quantradar.data_hub.synthetic import gbm
from quantradar.quant.audit.certify import CertificationReport, certify
from quantradar.quant.audit.columns import Basis, check_columns, columns_read, computed, recorded, trusted
from quantradar.quant.audit.trials import TrialRegistry
from quantradar.quant.runner import run_grid
from quantradar.quant.strategies.base import BarContext, BaseStrategy
from quantradar.quant.strategies.feature_sign import FeatureSign


def peeking() -> pd.DataFrame:
    """A centred 21-bar mean less the close, worked out on the whole frame: it knows ten bars ahead."""
    data = gbm(1500, seed=1, mu=0.0)
    return data.assign(pull=data["close"].rolling(21, center=True).mean() - data["close"], idle=1.0)


def causal() -> pd.DataFrame:
    data = gbm(1500, seed=1, mu=0.0)
    return data.assign(pull=trailing(data), idle=1.0)


def trailing(bars: pd.DataFrame) -> pd.Series:
    return bars["close"] - bars["close"].rolling(21).mean()


def reader() -> FeatureSign:
    return FeatureSign(feature="pull")


def certified(data: pd.DataFrame, tmp_path: Path, **columns: Basis) -> CertificationReport:
    registry = TrialRegistry(tmp_path / "trials.db")
    grid = [{"feature": "pull", "threshold": t} for t in (0.0, 0.5)]
    run_grid("feature_sign", grid, data, registry=registry)
    return certify("feature_sign", data, grid=grid, registry=registry, columns=columns)


def test_a_column_with_the_future_in_it_never_passes(tmp_path: Path) -> None:
    silent = certified(peeking(), tmp_path)
    assert silent.metrics["sharpe"] > 3 and silent.verdict == "WARN"
    assert "columns_on_trust" in silent.data_flags and any("reads pull, which" in r for r in silent.reasons)
    assert silent.columns == [{"column": "pull", "basis": "not stated", "by": ""}]  # idle is not read
    told = certified(peeking(), tmp_path, pull=trusted("the author, from memory"))
    assert told.verdict == "WARN" and any("trusted: the author, from memory" in r for r in told.reasons)
    shown = certified(
        peeking(), tmp_path, pull=computed(lambda b: b["close"].rolling(21, center=True).mean() - b["close"])
    )
    assert shown.verdict == "FAIL" and shown.lookahead == "failed"
    assert any("depends on later bars" in r for r in shown.reasons)


def test_a_column_that_can_be_worked_out_again_is_checked_at_every_bar(tmp_path: Path) -> None:
    report = certified(causal(), tmp_path, pull=computed(trailing))
    assert report.lookahead == "passed" and "columns_on_trust" not in report.data_flags
    assert [c["basis"] for c in report.columns] == ["computed"]
    frames = {"A": causal()}
    said, found = check_columns("x", reader, frames, {"pull": computed(lambda b: b["close"])})
    assert said[0]["basis"] == "computed" and "does not give its values" in found[0].detail
    _, found = check_columns("x", reader, frames, {"pull": computed(lambda b: b["nothing"])})
    assert "raised KeyError" in found[0].detail


def test_recorded_values_must_have_been_known_at_their_bar() -> None:
    frames = {"A": causal()}
    index = frames["A"].index
    said, found = check_columns("x", reader, frames, {"pull": recorded("a vendor", index)})
    assert found == [] and said == [{"column": "pull", "basis": "recorded", "by": "a vendor"}]
    late = pd.Series(index).to_numpy(copy=True)
    late[700] += np.timedelta64(1, "h")
    _, found = check_columns("x", reader, frames, {"pull": recorded("a vendor", {"A": late})})
    assert found[0].cut == 700 and "was known only at" in found[0].detail
    unsaid = [None if i == 900 else t for i, t in enumerate(index)]
    _, found = check_columns("x", reader, frames, {"pull": recorded("a vendor", unsaid)})
    assert found[0].cut == 900 and "never says when" in found[0].detail
    _, found = check_columns("x", reader, frames, {"pull": recorded("a vendor", [None] * 20 + list(index[20:]))})
    assert found == []  # there is no value at the first twenty bars, so nothing to have known
    with pytest.raises(ValueError, match="one knowledge time per bar"):
        check_columns("x", reader, frames, {"pull": recorded("a vendor", index[:-1])})


def test_statements_need_somebody_behind_them() -> None:
    with pytest.raises(ValueError, match="source"):
        recorded("  ", [])
    with pytest.raises(ValueError, match="who vouches"):
        trusted("")
    with pytest.raises(ValueError, match="no frame has"):
        check_columns("x", reader, {"A": causal()}, {"puls": trusted("a typo")})


def test_which_columns_are_read() -> None:
    data = causal().assign(name="x", flag=True, constant=3.0)
    assert columns_read(reader, {"A": data}, ()) == ["pull"]
    assert columns_read(lambda: FeatureSign(feature="constant"), {"A": data}, ()) == ["constant"]
    assert columns_read(lambda: FeatureSign(feature="close"), {"A": data}, ()) == []
    everywhere: dict[str, Any] = {"A": data, "B": data.drop(columns="idle")}
    assert columns_read(reader, everywhere, ()) == ["pull"]


class Reads(BaseStrategy):
    """Holds one unit, or does something about the column ``x``."""

    id = "reads"

    def __init__(self, how: str) -> None:
        super().__init__()
        self.how = how

    def prepare(self, frame: pd.DataFrame) -> dict[str, np.ndarray]:
        x = frame["x"].to_numpy(dtype=float)
        if self.how == "needs it" and np.isnan(x).any():
            raise ValueError("x has holes")
        want = {"is it there": np.isfinite(x), "needs it": np.ones(len(x)), "is it zero": np.nan_to_num(x) == 0}
        return {"want": np.asarray(want[self.how], dtype=float)}

    def rule(self, ctx: BarContext) -> tuple[float, str, dict[str, float]]:
        return ctx.feature("want"), "", {}


@pytest.mark.parametrize("how", ["is it there", "needs it", "is it zero"])
def test_a_column_is_read_in_more_than_one_way(how: str) -> None:
    """Each shows in one trial only: with a blank column (its presence, or whether the code runs at all), or with
    other values (a column of zeros, which a blank one does not tell from)."""
    assert columns_read(lambda: Reads(how), {"A": gbm(60, seed=1).assign(x=0.0, y=1.0)}, ()) == ["x"]
