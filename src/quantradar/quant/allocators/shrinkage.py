"""Ledoit-Wolf shrinkage covariance, with minimum-variance and equal-risk-contribution (risk parity)
portfolios built on it. Sample covariances of many assets are noisy; shrinking toward a scaled identity
(Ledoit & Wolf 2004) keeps the optimisers stable."""

from __future__ import annotations

from typing import Any

import numpy as np
import pandas as pd
from scipy.optimize import minimize

from quantradar.quant.allocators.base import DEFAULT, Constraints, clean_returns, erc_weights, finish


def ledoit_wolf(returns: pd.DataFrame) -> np.ndarray:
    from sklearn.covariance import LedoitWolf

    r = clean_returns(returns).to_numpy()
    return np.asarray(LedoitWolf().fit(r - r.mean(axis=0)).covariance_)


class MinVariance:
    id = "min_variance"

    def weights(self, returns: pd.DataFrame, constraints: Constraints = DEFAULT) -> pd.Series:
        """Minimise w'Sw with the weights summing to the (net) target. A long/short book is solved in long and
        short parts, w = p - m, so a gross cap is a linear constraint: sum(p + m) <= max_gross."""
        r = clean_returns(returns)
        cov, n = ledoit_wolf(r), r.shape[1]
        c = constraints
        cap = c.max_weight if c.max_weight is not None else (c.max_gross or c.target)
        if c.long_only:
            res = minimize(
                lambda w: float(w @ cov @ w),
                np.full(n, c.target / n),
                jac=lambda w: 2 * cov @ w,
                bounds=[(0.0, cap)] * n,
                constraints=[{"type": "eq", "fun": lambda w: w.sum() - c.target}],
                method="SLSQP",
                options={"maxiter": 500, "ftol": 1e-12},
            )
            return finish(res.x if res.success else np.full(n, 1.0), r, c)
        signs = np.concatenate([np.ones(n), -np.ones(n)])
        cons: list[dict[str, Any]] = [{"type": "eq", "fun": lambda x: float(signs @ x) - c.target}]
        if c.max_gross is not None:
            cons.append({"type": "ineq", "fun": lambda x: c.max_gross - float(x.sum())})
        res = minimize(
            lambda x: float((x[:n] - x[n:]) @ cov @ (x[:n] - x[n:])),
            np.concatenate([np.full(n, c.target / n), np.zeros(n)]),
            jac=lambda x: np.concatenate([2 * cov @ (x[:n] - x[n:]), -2 * cov @ (x[:n] - x[n:])]),
            bounds=[(0.0, cap)] * (2 * n),
            constraints=cons,
            method="SLSQP",
            options={"maxiter": 1000, "ftol": 1e-12},
        )
        w = res.x[:n] - res.x[n:] if res.success else np.full(n, 1.0)
        return finish(w, r, c)


class RiskParity:
    """Equal risk contribution (or the contributions in ``budgets``), long-only, by Spinu's convex
    formulation: minimise 1/2 y'Sy - sum b_i ln y_i, then normalise y."""

    id = "risk_parity"

    def __init__(self, budgets: dict[str, float] | None = None) -> None:
        self.budgets = budgets

    def weights(self, returns: pd.DataFrame, constraints: Constraints = DEFAULT) -> pd.Series:
        r = clean_returns(returns)
        cov = ledoit_wolf(r)
        b = np.array([(self.budgets or {}).get(c, 1.0) for c in r.columns], dtype=float)
        if (b <= 0).any():
            raise ValueError("risk budgets must be positive")
        y = erc_weights(cov, b)
        return finish(y, r, constraints)
