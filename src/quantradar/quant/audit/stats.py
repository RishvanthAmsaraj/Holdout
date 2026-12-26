"""Overfitting statistics (P3-10): Probabilistic and Deflated Sharpe Ratio, Minimum Track Record Length and
the Probability of Backtest Overfitting via combinatorially symmetric cross-validation.

References: Bailey & Lopez de Prado, "The Sharpe Ratio Efficient Frontier" (2012, PSR and MinTRL) and "The
Deflated Sharpe Ratio" (2014, DSR); Bailey, Borwein, Lopez de Prado & Zhu, "The Probability of Backtest
Overfitting" (2016, CSCV/PBO).

Sharpe ratios here are per period (not annualised) unless a function says otherwise. Edge cases are explicit:
fewer than two returns or zero variance give ``None``.

Deflation uses the variance of Sharpe estimates *under the null* (no skill): the sampling variance of a
Sharpe estimator whose true value is 0, ``1 / (T-1)``. The cross-sectional variance of the
trials' Sharpe ratios also measures genuine differences in skill, which would deflate a real edge for having
good company; it is available as ``variance="cross_sectional"``.
"""

from __future__ import annotations

import math
from collections.abc import Sequence
from dataclasses import dataclass
from itertools import combinations
from typing import Literal

import numpy as np
from scipy import stats as sps

EULER_GAMMA = 0.5772156649015329


@dataclass(frozen=True)
class Moments:
    n: int
    mean: float
    std: float
    skew: float
    kurtosis: float  # non-excess (a normal distribution has 3)

    @property
    def sharpe(self) -> float | None:
        return self.mean / self.std if self.n >= 2 and self.std > 0 else None


def moments(returns: Sequence[float] | np.ndarray) -> Moments:
    r = np.asarray(returns, dtype=float)
    r = r[np.isfinite(r)]
    n = int(r.size)
    if n < 2:
        return Moments(n, float(r.mean()) if n else 0.0, 0.0, 0.0, 3.0)
    std = float(r.std(ddof=1))
    if not std > 0:
        return Moments(n, float(r.mean()), 0.0, 0.0, 3.0)
    return Moments(
        n,
        float(r.mean()),
        std,
        float(sps.skew(r, bias=False)) if n > 2 else 0.0,
        float(sps.kurtosis(r, fisher=False, bias=False)) if n > 3 else 3.0,
    )


def sharpe_variance(sr: float, n: int, skew: float = 0.0, kurtosis: float = 3.0) -> float:
    """Variance of the Sharpe estimator (Mertens/Opdyke, as used by Bailey & Lopez de Prado)."""
    return max((1.0 - skew * sr + (kurtosis - 1.0) / 4.0 * sr * sr) / max(n - 1, 1), 1e-300)


def psr(sr: float, n: int, sr_benchmark: float = 0.0, skew: float = 0.0, kurtosis: float = 3.0) -> float:
    """Probability that the true Sharpe exceeds ``sr_benchmark`` given an estimate ``sr`` over ``n`` returns."""
    return float(sps.norm.cdf((sr - sr_benchmark) / math.sqrt(sharpe_variance(sr, n, skew, kurtosis))))


def psr_of(returns: Sequence[float] | np.ndarray, sr_benchmark: float = 0.0) -> float | None:
    m = moments(returns)
    sr = m.sharpe
    return None if sr is None else psr(sr, m.n, sr_benchmark, m.skew, m.kurtosis)


def expected_max_sharpe(n_trials: int, variance: float) -> float:
    """Expected maximum of ``n_trials`` Sharpe estimates with mean 0 and ``variance`` (the false-strategy
    theorem's approximation). One trial: 0."""
    if n_trials <= 1:
        return 0.0
    z1 = sps.norm.ppf(1.0 - 1.0 / n_trials)
    z2 = sps.norm.ppf(1.0 - 1.0 / (n_trials * math.e))
    return float(math.sqrt(max(variance, 0.0)) * ((1.0 - EULER_GAMMA) * z1 + EULER_GAMMA * z2))


@dataclass(frozen=True)
class Deflated:
    dsr: float
    sr: float
    sr0: float  # the benchmark: expected best Sharpe of n_trials skill-less strategies
    n_trials: int
    variance: float


def dsr(
    returns: Sequence[float] | np.ndarray,
    n_trials: int,
    *,
    trial_sharpes: Sequence[float] | None = None,
    variance: Literal["null", "cross_sectional"] = "null",
) -> Deflated | None:
    """Deflated Sharpe Ratio of the selected strategy's returns after ``n_trials`` trials.

    ``variance="null"`` (default) uses the Sharpe estimator's sampling variance under no skill, 1/(T-1);
    ``"cross_sectional"`` uses the variance of ``trial_sharpes``."""
    if n_trials < 1:
        raise ValueError("n_trials must be at least 1")
    m = moments(returns)
    sr = m.sharpe
    if sr is None:
        return None
    if variance == "cross_sectional":
        if not trial_sharpes or len(trial_sharpes) < 2:
            raise ValueError("cross-sectional deflation needs the trials' Sharpe ratios")
        var = float(np.var(np.asarray(trial_sharpes, dtype=float), ddof=1))
    else:
        var = sharpe_variance(0.0, m.n, m.skew, m.kurtosis)
    sr0 = expected_max_sharpe(n_trials, var)
    return Deflated(psr(sr, m.n, sr0, m.skew, m.kurtosis), sr, sr0, n_trials, var)


def min_track_record_length(
    sr: float, sr_benchmark: float = 0.0, skew: float = 0.0, kurtosis: float = 3.0, alpha: float = 0.05
) -> float | None:
    """Minimum number of returns for ``sr`` to beat ``sr_benchmark`` with confidence ``1 - alpha``. ``None``
    when the estimate does not beat the benchmark at all (no sample is long enough)."""
    if sr <= sr_benchmark:
        return None
    z = sps.norm.ppf(1.0 - alpha)
    return float(1.0 + (1.0 - skew * sr + (kurtosis - 1.0) / 4.0 * sr * sr) * (z / (sr - sr_benchmark)) ** 2)


@dataclass(frozen=True)
class PBOResult:
    pbo: float
    logits: np.ndarray  # one per split; <= 0 means the in-sample best ranked at or below the OOS median
    n_splits: int
    degradation: float  # mean OOS Sharpe of the in-sample best minus the mean OOS Sharpe across trials


def pbo_cscv(performance: np.ndarray, n_partitions: int = 16) -> PBOResult:
    """Probability of Backtest Overfitting by CSCV over a (T periods x N trials) matrix of returns.

    The rows are cut into ``n_partitions`` equal blocks; every half/half combination is a split. For each, the
    trial with the best in-sample Sharpe is ranked out of sample; PBO is the share of splits where it lands at
    or below the median (logit <= 0)."""
    m = np.asarray(performance, dtype=float)
    if m.ndim != 2 or m.shape[1] < 2:
        raise ValueError("performance must be (periods x trials) with at least two trials")
    if n_partitions < 2 or n_partitions % 2:
        raise ValueError("n_partitions must be an even number >= 2")
    T, N = m.shape
    usable = T - T % n_partitions
    if usable < n_partitions * 2:
        raise ValueError("too few periods for that many partitions")
    blocks = m[:usable].reshape(n_partitions, usable // n_partitions, N)
    counts = np.full(n_partitions, usable // n_partitions, dtype=float)
    sums, sq = blocks.sum(axis=1), (blocks**2).sum(axis=1)  # (S, N)
    logits, oos_best, oos_all = [], [], []
    half = n_partitions // 2
    for chosen in combinations(range(n_partitions), half):
        is_mask = np.zeros(n_partitions, dtype=bool)
        is_mask[list(chosen)] = True
        sr_is = _block_sharpe(sums[is_mask].sum(0), sq[is_mask].sum(0), counts[is_mask].sum())
        sr_oos = _block_sharpe(sums[~is_mask].sum(0), sq[~is_mask].sum(0), counts[~is_mask].sum())
        best = int(np.argmax(sr_is))
        rank = float((sr_oos < sr_oos[best]).sum() + 0.5 * ((sr_oos == sr_oos[best]).sum() - 1) + 1)
        omega = rank / (N + 1)
        logits.append(math.log(omega / (1.0 - omega)))
        oos_best.append(sr_oos[best])
        oos_all.append(sr_oos.mean())
    lg = np.asarray(logits)
    return PBOResult(float((lg <= 0).mean()), lg, len(lg), float(np.mean(oos_best) - np.mean(oos_all)))


def _block_sharpe(total: np.ndarray, total_sq: np.ndarray, n: float) -> np.ndarray:
    mean = total / n
    var = np.maximum(total_sq / n - mean**2, 0.0) * n / max(n - 1.0, 1.0)
    sd = np.sqrt(var)
    with np.errstate(divide="ignore", invalid="ignore"):
        return np.where(sd > 0, mean / sd, 0.0)
