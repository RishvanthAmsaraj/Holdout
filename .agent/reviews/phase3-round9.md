# Phase 3 cold review, round 9: the fixes of round 8

**Summary.** All six findings of round 8 are fixed as reported. Three of them break again in a variation, and the new rule for renewed certificates lets a search among datasets go uncounted.
**CHANGES:** 1 blocker and 3 majors. The blocker and two of the majors give PASS to strategies without an edge on driftless data.

Previous round: `phase3-round8.md`. Everything ran read only, from the repository root, under the default policy. Probes and logs are in `/tmp/qr_r9_quant/`; `r9_all.py` runs every new finding once. The tree matched my snapshot of Dec 24, 20:40Z (314 files) before and after. "CLI" is `quantradar backtest ...` on a scratch lake filled through the project's own connectors.

## The findings of round 8

| Id | State | Evidence |
|---|---|---|
| R3r8-01 a fill older than the decision | **fixed as reported; broken for bars of different lengths** (R3r9-03) | `q1_fixed`: five pairs of markets refused with the right reason (Amsterdam/London, Sao Paulo/New York, Tokyo/Hong Kong, Berlin/New York, Athens/Berlin). Tokyo/Seoul, one clock: FAIL 4 of 4. `^NDX` from both vendors: refused, and FAIL 3 of 3 for each `price_source` |
| R3r8-02 fills on a closed market | **fixed** | `q1_fixed`: refused by the CLI (29% of the days missing); through `align`, FAIL 5 of 5. `q9_waiting`: 400 random scripts of market, limit and stop orders, brackets and reversals, with and without untraded days in between: the same fills in all. `q9b_replay`: engine against `ReplayRunner`, 60 scripts, 1,737 fills, 0 differ |
| R3r8-03 adjusted twice | **fixed as reported; the vendor fetched second is read with days missing** (R3r9-04) | No double adjustment in either order. Unset `price_source`: refused |
| R3r8-04 price levels | **fixed as reported; broken for a ranking by price** (R3r9-02) | `q14_last`: "buy under $X" is flagged `price_level` |
| R3r8-05 `computed` as a lookup | **fixed** | `q1_fixed`: by label, by `reindex` and by position: FAIL. See minor 3 |
| R3r8-06 minus zero | **fixed** | `q1_fixed`: both signs, workers 1 and 2: 6 trials, 1 version, PASS 3 of 3 |
| Minors | 1, 2, 4-8 **fixed**; 3 stands | 1: PASS on day one, a day and a week later (`q14_last`), at the price of R3r9-01. 2: 5% missing is flagged, 29% refused; a choice of today's winners is named in the help text only. 5: `attrs` no longer reach `prepare`. 6: the registry lies beside the prices. 7, 8: help texts read. 3: `no_prior_search` still cannot fire from the CLI |

## New findings

### R3r9-01 (blocker, brought in by the fix). A choice among datasets passes as a renewal

**Where.** `quant/audit/fingerprints.py:93-122` (`course`) and `:125-145` (`continues`), `quant/audit/trials.py:510-519`.

**What happens.** `course` keeps one average per quarter for each further column, taken over all symbols. A factor that is standardised or ranked across the symbols, as factors usually are, averages to the same number whatever it holds. So 60 different factors tried one after another in one column are "the same data some time later", although not one bar is newer. The parameters stay the same too, so the registry counts one search.

**Reproduction** (`q4b_factors.py`): 60 random factors in the column `signal` of five driftless shares, built-in `feature_sign`, direction [1, -1], the best one certified with `recorded(...)`.

| Factors | Certificate says | Verdicts |
|---|---|---|
| Standardised across the shares | 1 dataset, 2 trials, 2 compared, no flag | **PASS 4**, WARN 4 (DSR 0.91-0.94), FAIL 2 of 10 |
| The same, not standardised (control) | 60 datasets | WARN 3 of 3 |

`continues` is True for two unrelated factors (`q14_last.py`). Before this change every one of these runs was capped at WARN.

**Two more ways through the same gate.**
- *Small steps add up.* Each dataset is compared with every earlier one, and each may move by a week. 303 four-year windows, rolled week by week, count as 1 dataset: PASS 1, WARN 1, FAIL 3 of 5. Rolled month by month they count as 72: never PASS (`q5_windows.py`).
- *Radar histories.* `course` knows only the bars, so 40 histories on the same bars are 1 dataset, where SPEC §4.8 counts them. PBO saw all 81 results and stopped them, 0 PASS of 8, but the number on the certificate is wrong (`q3b_radar.py`).

**What a fix must achieve.** The certificates name 60, about 300 and 40 datasets, and none is a PASS. The renewals of `q14_last.py` keep 1 dataset and their PASS. Symbols and columns need telling apart one by one; a frame with no newer bar and another fingerprint is another dataset, apart from the last quarter's corrections; and a chain is measured from its first member.

### R3r9-02 (major). A ranking by price still sees the splits to come

**Where.** `quant/audit/levels.py:23`, `:44`, `:54`.

**What happens.** The check multiplies the prices of *all* symbols by the same number. "Buy the cheapest shares, sell the dearest" ranks them the same way at any scale, so nothing differs and nothing is flagged. A later split changes one share's prices, not everybody's.

**Reproduction** (`q2_rank.py`, CLI): 40 driftless shares that split and consolidate as in R3r8-04, ranked every five bars. **PASS 4 of 4**, Sharpe 1.46-1.81, `lookahead=passed`, no flag. A ranking by the prices of the day earns -0.06 to 0.57, mean 0.16 (`q2b_truth.py`).

**What a fix must achieve.** Each symbol gets a factor of its own, and this probe is flagged. Rules on returns, or on a price against its own past, stay unflagged.

### R3r9-03 (major). Bars of different lengths are aligned, and orders fill before the decision again

**Where.** `quant/backtest/align.py:44-48`.

**What happens.** `_refuse_overlaps` compares neighbouring rows with the *shortest* bar in the universe. An hourly coin next to a daily share is accepted, although each daily bar covers 24 hourly rows. An order for the share waits for its next bar and fills at that bar's open, which came first.

**Reproduction** (`q6b_lengths.py`; Python API, since the CLI reads only daily bars): one driftless price, certified as crypto. **PASS 3 of 3**, Sharpe 4.5-5.3, no flag. By hand: decided 2024-01-03 00:00Z, filled at the open of 14:30Z the day before.

**What a fix must achieve.** A symbol's bar with another symbol's row inside it is refused, measured by that symbol's own bar length.

### R3r9-04 (major). The vendor fetched second is read without its newest months, and nothing says so

**Where.** `data_hub/pit_store.py:235-247`, read by `quant/frames.py` with `source=`.

**What happens.** The store skips a bar that equals the last one stored, *whoever sent it*. After the last dividend both vendors send the same prices, so the second vendor's bars are never kept. `price_source` then names a vendor whose series stops there. Fetching again changes nothing.

**Reproduction** (`q7_vendorgaps.py`, a German share with a yearly dividend):
- Yahoo then Stooq, read as Stooq, or the other way round: **1,410 of 1,500 bars, ending 2026-08-20 instead of 2026-12-24**, and `missing` is empty. Fetching both every evening ends the same way.
- In your `p9_mine.py` the total return is **-18.1%** where the truth is -11.1%, for whichever vendor came second.
- It needs equal volumes at both vendors, which I assumed for one exchange's shares. Where they differ, the bars are kept.

**What a fix must achieve.** A bar is compared with the last one *of the same vendor*. Both orders then give 1,500 bars and the truth's return.

## Minors

1. The level check flags honest orders. A limit rounded to the cent differs on 38% of the bars, a stop one cent above the high on 43%. A real edge that PASSes at Sharpe 2.85 gets WARN once its limits are rounded (`q8_honest.py`, seed 3). A tick of tolerance would do.
2. A day after a search of 96 sets, certifying two of them counts 97 trials but compares 2: PBO reads 0.00-0.09 and `search_not_covered` stays silent. The DSR still failed 5 of 5 (`q12_dayafter.py`).
3. `certify(adjusted=False)` switches the level check off on the caller's word, and the certificate has no field that says so. A column half looked up by position passes that way (`q14_last.py`).
4. `bar_day` dates a New Zealand bar one day early (UTC+12 and +13); `execution/session.py:57` counts from it.

## The honest check, both directions

| Data | PASS |
|---|---|
| Driftless stored prices, CLI, 36 `momentum` variants, 6 seeds | 1 |
| The same, 36 `mean_reversion` variants, 3 seeds | 0 |
| A planted signal, 3 seeds | 3 of 3 |
| A trending share, CLI, 2 seeds, each on day one, a day later and a week later | 6 of 6 |

The one false PASS (series 21, Sharpe 1.26, DSR 0.967) is luck, not a defect: worked out by hand its t is 3.85, against the engine's 3.98, and 0 of 200 further driftless series pass the statistics (`q15_luck.py`).

**The LSTM**, run with PyTorch (`q10_lstm.py`): the same outcome with 1 and 2 workers, each forecast is the one the bars up to it give, no finding of the audit at any bar, no level read.

## Not checked

- A full certification with the LSTM; radar readers through the CLI; paper and live steps with waiting orders.
- What the vendors really send: volumes, and whether Stooq adjusts, are assumptions.
- `app/desk.py` (`Prices`) was read, not run. The execution plane belongs to the other reviewer.

VERDICT: CHANGES
