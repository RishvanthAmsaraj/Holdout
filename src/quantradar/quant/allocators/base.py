"""Allocator contract (P3-12): from a (bars x assets) frame of returns known up to the decision time to
target weights. Allocators never see the future; the caller passes only past returns.

``Constraints`` apply to every allocator the same way: weights are finite, sum to ``target`` (the net
exposure; for a long-only book also the gross), respect per-asset caps, are non-negative when
``long_only``, keep a long/short book's gross exposure within ``max_gross`` when given, and no asset may
contribute more than ``max_risk_share`` of the portfolio variance (a risk-budget cap)."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Protocol, runtime_checkable

import numpy as np
import pandas as pd


@dataclass(frozen=True)
class Constraints:
    target: float = 1.0  # net exposure: the sum of the weights
    long_only: bool = True
    max_weight: float | None = None  # per asset, absolute
    max_risk_share: float | None = None  # per asset share of portfolio variance, e.g. 0.4
    max_gross: float | None = None  # long/short books: sum of |weights|, at least the target

    def __post_init__(self) -> None:
        if not np.isfinite(self.target) or self.target <= 0:
            raise ValueError("target must be a positive number")
        if self.max_weight is not None and not self.max_weight > 0:
            raise ValueError("max_weight must be positive")
        if self.max_risk_share is not None and not 0 < self.max_risk_share <= 1:
            raise ValueError("max_risk_share must be in (0, 1]")
        if self.max_gross is not None and not (np.isfinite(self.max_gross) and self.max_gross >= self.target):
            raise ValueError("max_gross must be at least the (net) target")


DEFAULT = Constraints()


@runtime_checkable
class Allocator(Protocol):
    id: str

    def weights(self, returns: pd.DataFrame, constraints: Constraints = ...) -> pd.Series: ...


def clean_returns(returns: pd.DataFrame, min_obs: int = 20) -> pd.DataFrame:
    """Assets with at least ``min_obs`` finite returns, rows with any gap dropped."""
    r = returns.astype(float).replace([np.inf, -np.inf], np.nan)
    keep = [c for c in r.columns if r[c].notna().sum() >= min_obs]
    if not keep:
        raise ValueError(f"no asset has {min_obs} finite returns")
    return r[keep].dropna()


def cap_weights(
    w: np.ndarray, target: float, cap: float | None, long_only: bool, max_gross: float | None = None
) -> np.ndarray:
    """Scale to ``target``, then clip at ``cap`` and hand the excess to the uncapped names (repeatedly).
    If the cap cannot hold the target (cap * n < target), every name gets the cap: the book is under target
    rather than over the limit. A long/short book keeps its net exposure at the target (``_net_book``)."""
    w = np.where(np.isfinite(w), w, 0.0)
    if not long_only:
        return _net_book(w, target, cap, max_gross)
    w = np.clip(w, 0.0, None)
    total = w.sum()
    w = np.full(len(w), target / len(w)) if total <= 0 else w * (target / total)
    if cap is None:
        return w
    if cap * len(w) < target:
        return np.full(len(w), cap)
    for _ in range(len(w) + 1):
        over = np.abs(w) > cap + 1e-15
        if not over.any():
            break
        excess = float((np.abs(w[over]) - cap).sum())
        w[over] = np.sign(w[over]) * cap
        free = ~over & (np.abs(w) < cap)
        if not free.any():
            break
        base = np.abs(w[free])
        share = base / base.sum() if base.sum() > 0 else np.full(base.size, 1.0 / base.size)
        w[free] += np.sign(np.where(w[free] == 0, 1.0, w[free])) * excess * share
    return w


def _net_book(w: np.ndarray, target: float, cap: float | None, max_gross: float | None) -> np.ndarray:
    """A long/short book: scaled so the net exposure is ``target`` (equal weights when its net is not
    positive); then every |weight| clipped at ``cap``, and the net shortfall spread over the names in proportion
    to their room, without turning any position over: a long grows to the cap or shrinks to zero, a short
    deepens to the cap or shrinks to zero, so a hedge stays a hedge (one pass keeps every name within its
    bounds; the book stays under target when there is not enough room); then, past ``max_gross``, longs and
    shorts shrunk so the gross is ``max_gross`` and the net unchanged."""
    n = len(w)
    net = float(w.sum())
    w = np.full(n, target / n) if net <= 1e-15 else w * (target / net)
    if cap is not None:
        w = np.clip(w, -cap, cap)
        short = target - float(w.sum())
        room = np.where(w >= 0, cap - w, -w) if short > 0 else np.where(w > 0, w, cap + w)
        if abs(short) > 1e-15 and room.sum() > 0:
            w = w + np.sign(short) * room * min(1.0, abs(short) / float(room.sum()))
    if max_gross is not None:
        longs, shorts = float(w[w > 0].sum()), float(-w[w < 0].sum())
        if longs + shorts > max_gross + 1e-12 and longs > 0:
            net = longs - shorts
            want_long, want_short = (max_gross + net) / 2, max(0.0, (max_gross - net) / 2)  # no -1e-16 dust
            w = np.where(w > 0, w * want_long / longs, w * (want_short / shorts if shorts > 0 else 0.0))
    return w


def risk_shares(w: np.ndarray, cov: np.ndarray) -> np.ndarray:
    """Each asset's share of portfolio variance (w_i (Sigma w)_i / w' Sigma w)."""
    var = float(w @ cov @ w)
    return (w * (cov @ w)) / var if var > 0 else np.zeros(len(w))


def erc_weights(cov: np.ndarray, budgets: np.ndarray | None = None) -> np.ndarray:
    """Long-only risk budgeting (equal contributions by default) by Spinu's convex formulation."""
    from scipy.optimize import minimize

    n = cov.shape[0]
    b = np.full(n, 1.0 / n) if budgets is None else budgets / budgets.sum()
    res = minimize(
        lambda y: 0.5 * float(y @ cov @ y) - float(b @ np.log(y)),
        np.full(n, 1.0 / np.sqrt(max(np.trace(cov), 1e-300))),
        jac=lambda y: cov @ y - b / y,
        bounds=[(1e-12, None)] * n,
        method="L-BFGS-B",
        options={"maxiter": 5000, "gtol": 1e-14, "ftol": 1e-16},
    )
    y = res.x if res.success else 1.0 / np.sqrt(np.diag(cov))
    return y / y.sum()


def cap_risk(
    w: np.ndarray,
    cov: np.ndarray,
    max_share: float | None,
    target: float,
    long_only: bool,
    max_weight: float | None,
    max_gross: float | None = None,
) -> np.ndarray:
    """Move the weights toward the equal-risk-contribution portfolio just far enough that no asset carries
    more than ``max_share`` of the variance (bisection on the mixing weight; ERC itself has 1/n each)."""
    if max_share is None or len(w) * max_share < 1 - 1e-12 or float(w @ cov @ w) <= 0:
        return w
    if risk_shares(w, cov).max() <= max_share + 1e-12:
        return w
    erc = cap_weights(erc_weights(cov), target, max_weight, long_only, max_gross)

    def mix(lam: float) -> np.ndarray:
        return cap_weights((1 - lam) * w + lam * erc, target, max_weight, long_only, max_gross)

    lo, hi = 0.0, 1.0
    for _ in range(60):
        mid = (lo + hi) / 2
        if risk_shares(mix(mid), cov).max() <= max_share:
            hi = mid
        else:
            lo = mid
    return mix(hi)


def sample_cov(r: pd.DataFrame) -> np.ndarray:
    return np.atleast_2d(np.cov(r.to_numpy(dtype=float), rowvar=False, ddof=1))


def finish(weights: np.ndarray, r: pd.DataFrame, constraints: Constraints) -> pd.Series:
    """Apply the constraints. Risk shares for ``max_risk_share`` are always measured with the sample
    covariance of ``r`` (the cleaned returns), whatever estimator the allocator used, so the cap means the
    same thing for every allocator."""
    c = constraints
    w = cap_weights(np.asarray(weights, dtype=float), c.target, c.max_weight, c.long_only, c.max_gross)
    w = cap_risk(w, sample_cov(r), c.max_risk_share, c.target, c.long_only, c.max_weight, c.max_gross)
    return pd.Series(w, index=r.columns, name="weight")
