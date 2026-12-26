import numpy as np

from quantradar.data_hub.synthetic import frame_digest, gbm, planted_signal, regime_switching

# Golden digests pin generator output. A numpy upgrade that changes a distribution algorithm will change
# these; if so, re-baseline deliberately and note it in the changelog.
GOLDEN = {"gbm": "696bcd45c80f4b0e", "planted": "585d900b63668d91", "regime": "e8408892c6925e84"}


def test_same_seed_same_output() -> None:
    assert frame_digest(gbm(300, seed=7)) == frame_digest(gbm(300, seed=7))
    assert frame_digest(gbm(300, seed=7)) != frame_digest(gbm(300, seed=8))


def test_golden_digests() -> None:
    got = {
        "gbm": frame_digest(gbm(300, seed=7)),
        "planted": frame_digest(planted_signal(300, seed=7)),
        "regime": frame_digest(regime_switching(300, seed=7)),
    }
    assert got == GOLDEN, got


def test_planted_signal_predicts_next_return_and_decoys_do_not() -> None:
    df = planted_signal(5000, seed=3)
    nxt = np.log(df["close"]).diff().shift(-1)
    ic = np.corrcoef(df["signal"][:-1], nxt[:-1])[0, 1]
    assert ic > 0.12
    for c in ("decoy_1", "decoy_2", "decoy_3"):
        assert abs(np.corrcoef(df[c][:-1], nxt[:-1])[0, 1]) < 0.05


def test_beta_zero_is_pure_noise() -> None:
    df = planted_signal(5000, seed=3, beta=0.0)
    nxt = np.log(df["close"]).diff().shift(-1)
    assert abs(np.corrcoef(df["signal"][:-1], nxt[:-1])[0, 1]) < 0.05


def test_ohlc_consistent() -> None:
    df = regime_switching(500, seed=1)
    assert (df["high"] >= df[["open", "close"]].max(axis=1)).all()
    assert (df["low"] <= df[["open", "close"]].min(axis=1)).all()
    assert set(df["regime"].unique()) <= {0, 1}
