"""P3-10: PSR, DSR, MinTRL and PBO: closed forms, known values, Monte Carlo sanity and explicit edges."""

from __future__ import annotations

import math

import numpy as np
import pytest
from scipy import stats as sps

from quantradar.quant.audit import stats as S


def test_psr_closed_form_and_symmetry() -> None:
    assert S.psr(0.0, 250) == pytest.approx(0.5)
    sr, n = 0.1, 100
    expected = sps.norm.cdf(sr / math.sqrt((1 + 0.5 * sr * sr) / (n - 1)))
    assert S.psr(sr, n) == pytest.approx(expected, rel=1e-12)
    assert S.psr(sr, n) + S.psr(-sr, n) == pytest.approx(1.0)
    assert S.psr(0.1, 100, skew=-1.0, kurtosis=6.0) < S.psr(0.1, 100)  # fat left tails need more evidence


def test_min_track_record_inverts_psr() -> None:
    for sr, alpha in ((0.1, 0.05), (0.05, 0.01), (0.2, 0.1)):
        n = S.min_track_record_length(sr, alpha=alpha)
        assert n is not None and S.psr(sr, n) == pytest.approx(1 - alpha, abs=1e-9)
    assert S.min_track_record_length(0.1) == pytest.approx(1 + 1.005 * (sps.norm.ppf(0.95) / 0.1) ** 2)
    assert S.min_track_record_length(0.0) is None and S.min_track_record_length(-0.1) is None


def test_psr_is_calibrated_under_the_null() -> None:
    rng = np.random.default_rng(0)
    p = np.array([S.psr_of(rng.normal(0, 0.01, 252)) for _ in range(2000)])
    assert abs(p.mean() - 0.5) < 0.03 and abs((p > 0.95).mean() - 0.05) < 0.015


def test_expected_max_sharpe_matches_monte_carlo() -> None:
    assert S.expected_max_sharpe(1, 1.0) == 0.0
    mc = np.random.default_rng(1).standard_normal((4000, 100)).max(axis=1).mean()  # ~2.508
    assert S.expected_max_sharpe(100, 1.0) == pytest.approx(mc, rel=0.03)
    assert S.expected_max_sharpe(1000, 1.0) > S.expected_max_sharpe(100, 1.0)


def test_dsr_deflates_with_the_trial_count() -> None:
    r = np.random.default_rng(2).normal(0.0008, 0.01, 1000)
    one = S.dsr(r, 1)
    assert one is not None and one.dsr == pytest.approx(S.psr_of(r))
    values = [S.dsr(r, n).dsr for n in (1, 10, 100, 1000)]  # type: ignore[union-attr]
    assert values == sorted(values, reverse=True) and values[-1] < values[0]
    cs = S.dsr(r, 50, trial_sharpes=list(np.linspace(-0.05, 0.05, 50)), variance="cross_sectional")
    assert cs is not None and 0.0 <= cs.dsr <= 1.0
    with pytest.raises(ValueError):
        S.dsr(r, 0)
    with pytest.raises(ValueError):
        S.dsr(r, 5, variance="cross_sectional")


def test_edges_are_explicit_none_or_finite() -> None:
    flat = np.full(50, 0.001)
    assert S.psr_of(flat) is None and S.dsr(flat, 10) is None and S.moments(flat).sharpe is None
    assert S.psr_of([0.01]) is None
    gains = np.abs(np.random.default_rng(3).normal(0.01, 0.002, 60))  # no losses at all
    assert math.isfinite(S.psr_of(gains))  # type: ignore[arg-type]
    assert S.sharpe_variance(10.0, 1) > 0


def test_pbo_separates_skill_from_noise() -> None:
    rng = np.random.default_rng(4)
    noise = rng.normal(0, 0.01, (1600, 20))
    res = S.pbo_cscv(noise, 16)
    # Pure noise: picking the in-sample best is overfitting. The halves are complementary (a trial's full-sample
    # mean is fixed), so a lucky in-sample half implies an unlucky out-of-sample one: PBO lands above 1/2.
    assert res.n_splits == math.comb(16, 8) and res.pbo > 0.5 and res.degradation < 0
    skilled = noise.copy()
    skilled[:, 0] += 0.004  # one trial genuinely better in every block
    assert S.pbo_cscv(skilled, 16).pbo == 0.0
    tiny = rng.normal(0, 0.01, (10, 3))
    with pytest.raises(ValueError):
        S.pbo_cscv(tiny, 16)
    with pytest.raises(ValueError):
        S.pbo_cscv(noise[:, :1], 4)
