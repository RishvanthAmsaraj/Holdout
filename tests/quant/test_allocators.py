"""P3-12: allocators. Property tests on finite weights, targets, caps and long-only, plus HRP's procedure
worked by hand."""

from __future__ import annotations

import numpy as np
import pandas as pd
import pytest
from hypothesis import HealthCheck, given, settings
from hypothesis import strategies as st

from quantradar.quant.allocators import (
    HRP,
    Constraints,
    EqualWeight,
    InverseVolatility,
    MinCVaR,
    MinVariance,
    RiskParity,
    builtin_allocators,
)
from quantradar.quant.allocators.base import cap_weights, erc_weights, risk_shares
from quantradar.quant.allocators.cvar import cvar
from quantradar.quant.allocators.hrp import cluster_variance, hrp_weights, quasi_diag_order
from quantradar.quant.allocators.shrinkage import ledoit_wolf


def returns(n_assets: int, seed: int, n: int = 300) -> pd.DataFrame:
    rng = np.random.default_rng(seed)
    vols = rng.uniform(0.005, 0.04, n_assets)
    common = rng.normal(0, 0.01, (n, 1)) * rng.uniform(0, 1, n_assets)
    data = common + rng.normal(0, 1, (n, n_assets)) * vols
    return pd.DataFrame(data, columns=[f"A{i}" for i in range(n_assets)])


@settings(max_examples=25, deadline=None, suppress_health_check=[HealthCheck.too_slow])
@given(
    seed=st.integers(0, 10_000),
    n_assets=st.integers(2, 8),
    target=st.sampled_from([0.5, 1.0, 1.5]),
    cap=st.sampled_from([None, 0.35, 0.6]),
    risk=st.sampled_from([None, 0.5]),
)
def test_every_allocator_respects_the_constraints(
    seed: int, n_assets: int, target: float, cap: float | None, risk: float | None
) -> None:
    r = returns(n_assets, seed)
    if cap is not None and cap * n_assets < target:
        cap = None  # unattainable caps are tested separately
    c = Constraints(target=target, long_only=True, max_weight=cap, max_risk_share=risk)
    cov = np.cov(r.to_numpy(), rowvar=False)
    # weight caps are hard limits; the risk cap is met whenever it is compatible with them (the capped
    # equal-risk portfolio is the most risk-diversified book the weight caps allow)
    feasible = risk is not None and risk_shares(cap_weights(erc_weights(cov), target, cap, True), cov).max() <= risk
    for name, alloc in builtin_allocators().items():
        w = alloc.weights(r, c)
        assert list(w.index) == list(r.columns), name
        assert np.isfinite(w).all() and (w >= -1e-12).all(), (name, w)
        assert w.sum() == pytest.approx(target, abs=1e-6), (name, w)
        if cap is not None:
            assert (w <= cap + 1e-9).all(), (name, w)
        if feasible:
            assert (risk_shares(w.to_numpy(), cov) <= risk + 1e-6).all(), name


def test_unattainable_caps_leave_the_book_under_target() -> None:
    w = cap_weights(np.array([3.0, 1.0, 1.0]), 1.0, 0.2, True)
    assert np.allclose(w, 0.2)  # never over a limit to reach the target


def test_weight_caps_win_over_an_incompatible_risk_cap() -> None:
    r = returns(2, 0)
    w = EqualWeight().weights(r, Constraints(target=1.0, max_weight=0.6, max_risk_share=0.5))
    assert (w <= 0.6 + 1e-12).all() and w.sum() == pytest.approx(1.0)


def test_simple_allocators() -> None:
    r = returns(4, 1)
    assert np.allclose(EqualWeight().weights(r), 0.25)
    iv = InverseVolatility().weights(r)
    inv = 1 / r.std(ddof=1)
    assert np.allclose(iv, inv / inv.sum())


def test_min_variance_beats_equal_weight_out_of_the_same_sample() -> None:
    r = returns(6, 3)
    cov = ledoit_wolf(r)
    mv, ew = MinVariance().weights(r).to_numpy(), EqualWeight().weights(r).to_numpy()
    assert mv @ cov @ mv <= ew @ cov @ ew + 1e-12


def test_risk_parity_equalises_contributions_and_follows_budgets() -> None:
    r = returns(5, 4)
    cov = ledoit_wolf(r)
    w = RiskParity().weights(r).to_numpy()
    assert np.allclose(risk_shares(w, cov), 0.2, atol=1e-4)
    budgets = {"A0": 3.0, "A1": 1.0, "A2": 1.0, "A3": 1.0, "A4": 1.0}
    wb = RiskParity(budgets).weights(r).to_numpy()
    assert risk_shares(wb, cov)[0] == pytest.approx(3 / 7, abs=1e-4)
    with pytest.raises(ValueError):
        RiskParity({"A0": -1.0}).weights(r)


def test_min_cvar_has_the_lowest_shortfall() -> None:
    r = returns(5, 6, n=500)
    x = r.to_numpy()
    w = MinCVaR(0.95).weights(r).to_numpy()
    for other in (EqualWeight(), InverseVolatility(), HRP()):
        assert cvar(x, w) <= cvar(x, other.weights(r).to_numpy()) + 1e-9
    with pytest.raises(ValueError):
        MinCVaR(0.2)


def test_hrp_on_uncorrelated_assets_is_inverse_variance() -> None:
    """The paper: with a diagonal covariance, HRP reduces to the inverse-variance portfolio."""
    var = np.array([0.04, 0.01, 0.09, 0.0225])
    w = hrp_weights(np.diag(var), np.eye(4))
    assert np.allclose(w, (1 / var) / (1 / var).sum())


def test_hrp_worked_example() -> None:
    """Two clusters, {0, 1} (rho 0.9) and {2, 3} (rho 0.8), uncorrelated with each other; vols 10/20/15/30%.
    Worked by hand: order [0, 1, 2, 3]; first bisection splits {0,1} | {2,3}."""
    sd = np.array([0.10, 0.20, 0.15, 0.30])
    corr = np.array([[1, 0.9, 0, 0], [0.9, 1, 0, 0], [0, 0, 1, 0.8], [0, 0, 0.8, 1]], dtype=float)
    cov = corr * np.outer(sd, sd)
    order = quasi_diag_order(corr)
    assert sorted(order[:2]) == [0, 1] and sorted(order[2:]) == [2, 3]

    def ivp_var(items: list[int]) -> float:  # step 3: a cluster's variance is that of its IVP
        sub = cov[np.ix_(items, items)]
        v = 1 / np.diag(sub)
        v /= v.sum()
        return float(v @ sub @ v)

    v01, v23 = ivp_var([0, 1]), ivp_var([2, 3])
    assert v01 == pytest.approx(cluster_variance(cov, [0, 1]))
    a = 1 - v01 / (v01 + v23)  # left cluster's share
    a0 = 1 - cov[0, 0] / (cov[0, 0] + cov[1, 1])  # then each pair splits by inverse variance
    a2 = 1 - cov[2, 2] / (cov[2, 2] + cov[3, 3])
    expected = np.array([a * a0, a * (1 - a0), (1 - a) * a2, (1 - a) * (1 - a2)])
    got = hrp_weights(cov, corr)
    assert np.allclose(got, expected) and got.sum() == pytest.approx(1.0)
    assert expected.round(4).tolist() == [0.5457, 0.1364, 0.2543, 0.0636]  # v01=0.01376, v23=0.02952
    hrp = HRP().weights(pd.DataFrame(np.random.default_rng(0).multivariate_normal(np.zeros(4), cov, 4000)))
    assert np.allclose(hrp, expected, atol=0.03)  # from sampled returns, close to the population answer


def test_long_short_and_bad_inputs() -> None:
    r = returns(3, 9)
    w = MinVariance().weights(r, Constraints(target=1.0, long_only=False, max_weight=2.0))
    assert np.isfinite(w).all() and w.sum() == pytest.approx(1.0, abs=1e-6)
    with pytest.raises(ValueError):
        Constraints(target=0.0)
    with pytest.raises(ValueError):
        Constraints(max_risk_share=1.5)
    with pytest.raises(ValueError):
        EqualWeight().weights(r.iloc[:5])
