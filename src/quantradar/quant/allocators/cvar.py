"""Minimum conditional value-at-risk (expected shortfall) by linear programming (Rockafellar & Uryasev,
2000): minimise zeta + 1/((1-beta) T) sum u_t subject to u_t >= -r_t'w - zeta, u_t >= 0, weights summing to
the (net) target and within the per-asset cap. A long/short book is solved as w = p - m with p, m >= 0, so
a gross cap is the linear constraint sum(p + m) <= max_gross."""

from __future__ import annotations

import numpy as np
import pandas as pd
from scipy.optimize import linprog

from quantradar.quant.allocators.base import DEFAULT, Constraints, clean_returns, finish


class MinCVaR:
    id = "min_cvar"

    def __init__(self, beta: float = 0.95) -> None:
        if not 0.5 <= beta < 1:
            raise ValueError("beta must be in [0.5, 1)")
        self.beta = beta

    def weights(self, returns: pd.DataFrame, constraints: Constraints = DEFAULT) -> pd.Series:
        r = clean_returns(returns)
        x = r.to_numpy()
        t, n = x.shape
        k = constraints
        cap = k.max_weight if k.max_weight is not None else (k.max_gross or k.target)
        parts = 1 if k.long_only else 2  # long/short: w = p - m
        signs = np.concatenate([np.ones(n), -np.ones(n)])[: parts * n]
        # variables: p (n) [m (n)], zeta (1), u (t)
        c = np.concatenate([np.zeros(parts * n), [1.0], np.full(t, 1.0 / ((1 - self.beta) * t))])
        a_ub = np.hstack([-x * signs[None, :] if parts == 1 else np.hstack([-x, x]), -np.ones((t, 1)), -np.eye(t)])
        b_ub = np.zeros(t)  # -r_t'w - zeta - u_t <= 0
        if parts == 2 and k.max_gross is not None:
            a_ub = np.vstack([a_ub, np.concatenate([np.ones(2 * n), [0.0], np.zeros(t)])[None, :]])
            b_ub = np.concatenate([b_ub, [k.max_gross]])
        a_eq = np.concatenate([signs, [0.0], np.zeros(t)])[None, :]
        bounds = [(0.0, cap)] * (parts * n) + [(None, None)] + [(0.0, None)] * t
        res = linprog(c, A_ub=a_ub, b_ub=b_ub, A_eq=a_eq, b_eq=[k.target], bounds=bounds, method="highs")
        if res.status != 0:
            return finish(np.ones(n), r, k)
        w = res.x[:n] - (res.x[n : 2 * n] if parts == 2 else 0.0)
        return finish(w, r, k)


def cvar(returns: np.ndarray, weights: np.ndarray, beta: float = 0.95) -> float:
    """Historical expected shortfall of the portfolio (a positive number is a loss)."""
    port = np.asarray(returns, dtype=float) @ np.asarray(weights, dtype=float)
    cutoff = np.quantile(port, 1 - beta)
    tail = port[port <= cutoff]
    return float(-tail.mean()) if tail.size else 0.0
