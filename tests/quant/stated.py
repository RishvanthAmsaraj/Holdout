"""What the tests say about the extra columns of their synthetic frames (``quantradar.quant.audit.columns``)."""

from __future__ import annotations

import pandas as pd

from quantradar.quant.audit.columns import Basis, extra_columns, recorded


def observable(data: pd.DataFrame) -> dict[str, Basis]:
    """``planted_signal`` draws its columns bar by bar, each from what came before: known at its own bar."""
    source = "quantradar.data_hub.synthetic.planted_signal"
    return {column: recorded(source, data.index) for column in extra_columns({"": data})}
