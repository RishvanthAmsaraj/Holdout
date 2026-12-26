"""Hierarchical Risk Parity (Lopez de Prado, 2016, "Building Diversified Portfolios that Outperform
Out-of-Sample"):

1. Tree clustering: distance d_ij = sqrt((1 - rho_ij) / 2), then single linkage on the Euclidean distance
   between columns of d.
2. Quasi-diagonalisation: order the assets by the dendrogram's leaves.
3. Recursive bisection: split the ordered list in halves; each half's variance is that of its
   inverse-variance portfolio; the left half gets alpha = 1 - V_left / (V_left + V_right) of the parent
   weight, the right half the rest; recurse until single assets.
"""

from __future__ import annotations

import numpy as np
import pandas as pd
from scipy.cluster.hierarchy import leaves_list, linkage
from scipy.spatial.distance import squareform

from quantradar.quant.allocators.base import DEFAULT, Constraints, clean_returns, finish


def correlation_distance(corr: np.ndarray) -> np.ndarray:
    return np.sqrt(np.clip((1.0 - corr) / 2.0, 0.0, 1.0))


def quasi_diag_order(corr: np.ndarray) -> list[int]:
    n = corr.shape[0]
    if n == 1:
        return [0]
    d = correlation_distance(corr)
    # The paper clusters on the Euclidean distance between the columns of d ("distance of distances").
    dd = np.sqrt(((d[:, None, :] - d[None, :, :]) ** 2).sum(axis=2))
    link = linkage(squareform(dd, checks=False), method="single")
    return [int(i) for i in leaves_list(link)]


def cluster_variance(cov: np.ndarray, items: list[int]) -> float:
    sub = cov[np.ix_(items, items)]
    ivp = 1.0 / np.diag(sub)
    ivp /= ivp.sum()
    return float(ivp @ sub @ ivp)


def recursive_bisection(cov: np.ndarray, order: list[int]) -> np.ndarray:
    w = np.ones(cov.shape[0])
    clusters = [order]
    while clusters:
        clusters = [c[j:k] for c in clusters for j, k in ((0, len(c) // 2), (len(c) // 2, len(c))) if len(c) > 1]
        for i in range(0, len(clusters), 2):
            left, right = clusters[i], clusters[i + 1]
            v_left, v_right = cluster_variance(cov, left), cluster_variance(cov, right)
            alpha = 1.0 - v_left / (v_left + v_right)
            w[left] *= alpha
            w[right] *= 1.0 - alpha
    return w


def hrp_weights(cov: np.ndarray, corr: np.ndarray | None = None) -> np.ndarray:
    if corr is None:
        sd = np.sqrt(np.diag(cov))
        corr = cov / np.outer(sd, sd)
    return recursive_bisection(cov, quasi_diag_order(corr))


class HRP:
    id = "hrp"

    def weights(self, returns: pd.DataFrame, constraints: Constraints = DEFAULT) -> pd.Series:
        r = clean_returns(returns)
        cov = np.cov(r.to_numpy(), rowvar=False, ddof=1).reshape(r.shape[1], -1)
        corr = np.corrcoef(r.to_numpy(), rowvar=False).reshape(r.shape[1], -1)
        return finish(hrp_weights(cov, corr), r, constraints)
