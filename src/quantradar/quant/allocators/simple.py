"""Equal weight and inverse volatility."""

from __future__ import annotations

import numpy as np
import pandas as pd

from quantradar.quant.allocators.base import DEFAULT, Constraints, clean_returns, finish


class EqualWeight:
    id = "equal_weight"

    def weights(self, returns: pd.DataFrame, constraints: Constraints = DEFAULT) -> pd.Series:
        r = clean_returns(returns)
        return finish(np.ones(r.shape[1]), r, constraints)


class InverseVolatility:
    id = "inverse_vol"

    def weights(self, returns: pd.DataFrame, constraints: Constraints = DEFAULT) -> pd.Series:
        r = clean_returns(returns)
        vol = r.std(ddof=1).to_numpy()
        raw = np.where(vol > 0, 1.0 / np.where(vol > 0, vol, 1.0), 0.0)
        return finish(raw, r, constraints)
