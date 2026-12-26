# Phase 3 cold review, round 10: the fixes of round 9

**Summary.** The four findings of round 9 are fixed as reported, and two of them hold in every variation I tried. The other two let a false PASS through in a narrower case each.
**CHANGES:** no blocker, 2 majors. Both are a matter of a few lines.

Previous round: `phase3-round9.md`. Read only, from the repository root, under the default policy; the tree matched my snapshot of 01:53Z before and after. Probes and logs are in `/tmp/qr_r10_quant/`. As asked, I did not repeat the runs the coordinator made; I varied them.

## The findings of round 9

| Id | State | Evidence |
|---|---|---|
| R3r9-01 a choice among datasets as a renewal | **fixed as reported; broken for factors in very small units** (R3r10-01) | On bars that end today, 60 factors of ordinary size name 60 datasets (`s1_control`). A real edge keeps its PASS four days later (`s4_e2e`) |
| R3r9-02 a ranking by price | **fixed as reported; broken when the groups that are ranked are listed by turns** (R3r10-02) | Forty shares ranked inside two sectors, listed sector by sector: `price_level` |
| R3r9-03 bars of two lengths | **fixed** | The refusal was read, and is tested. Two hourly series on one clock are still accepted, and earn nothing: FAIL 3 of 3 (`s4_e2e`) |
| R3r9-04 the vendor fetched second | **fixed** | `s3_vendors`: both vendors fetched, a dividend, both fetched again, in either order: 699 of 699 bars for each, no daily return off by more than 1.3e-6 |
| Minors | 1-3 **fixed**, 4 stands | 3: the certificate says `adjusted`. 4: `core/clock.py` is unchanged, so a New Zealand bar is still dated a day early |

One note on my own probes of round 9: their bars end in 2020, and the new rule never renews data that is out of date. On them, `q3b`, `q4b` and `q5` name many datasets whatever `course` does. Test the rule on bars that end today.

## New findings

### R3r10-01 (major). Factors in very small units are all one dataset

**Where.** `quant/audit/fingerprints.py`, `continues`: `slack = 1e-9 + 1e-6 * np.abs(b)`.

**What happens.** Two columns count as the same when their sums differ by less than 1e-9, whatever the column's own size. Some standard factors are far smaller than that in their own units. Amihud's illiquidity, the absolute return per dollar traded, is about 1e-12 for a large share, and so is one over the market value of a large company. A search over such factors, one after another in one column, is counted as one dataset and one search.

**Reproduction** (`s1_units.py 10`): 60 definitions of Amihud's illiquidity (windows, and what it is compared with) in the column `signal` of five driftless shares that trade billions of dollars a day, on bars that end today. Built-in `feature_sign`, direction [1, -1], the best one certified with `recorded(...)`.

| The column | The certificate says | Verdicts |
|---|---|---|
| in its own units | 1 dataset, 2 trials, no flag | **PASS 2**, FAIL 8 of 10 |
| the same numbers times 1e12 (`s1_units.py 2 1e12`) | 60 datasets | WARN 1, FAIL 1 of 2 |

The first of the two PASSes (seed 1, Sharpe 0.91, DSR 0.955) is the WARN of the second row: only the unit differs.

**What a fix must achieve.** The tolerance follows the column's own size, as it already does for prices, with no absolute part. Both rows then name 60 datasets.

### R3r10-02 (major). Whether a ranking by price is flagged depends on the order the symbols are typed in

**Where.** `quant/audit/levels.py`, `level_dependence`: `SCALES[(k + turn) % len(SCALES)]`.

**What happens.** The symbols in even places share one factor in both turns, and so do those in odd places. A strategy that compares prices only within one of these two groups sees every price of a group multiplied alike, which is R3r9-02 again. That is so for two sectors listed by turns (what `zip(banks, makers)` gives), and for two shares with a benchmark typed between them.

**Reproduction** (`s5_sectors.py`, CLI): 40 driftless shares that split and consolidate, sector neutral: inside each of two sectors long the cheapest, short the dearest.

| The same shares | Verdict | Sharpe |
|---|---|---|
| listed by turns | **PASS 2 of 2**, no flag | 1.44, 1.54 |
| listed sector by sector | WARN, `price_level` on 99.9% of the bars | 1.54 |

It needs that order, so it is rarer than R3r9-02. But the verdict must not hang on it.

**What a fix must achieve.** Any two symbols get different factors in at least one turn, for instance by the binary digits of their places, one digit a turn (six turns for 40 symbols). Both rows are then flagged.

## Minors

1. A set that cannot run counts as one that was not compared. `lookback=[0,1,2,5]` on day one; without the 0 four days later a real edge drops from PASS to WARN, `search_not_covered` (`s4_e2e.py`). `search_on` leaves out sets that never gave a result; `tried_before` does not.
2. Radar histories that differ only in the last, unfinished quarter are one dataset (`s2_small.py`). A radar that has run for some weeks lies in it entirely. PBO does compare them.
3. Whoever names no vendor reads a mixture once the second vendor has adjusted its prices again: 640 bars of Stooq's and 59 of Yahoo's, a holder's return of +116.9% where +101.3% is true (`s3_vendors.py`). No command reads that way; a notebook that calls `PITStore.get_bars` does.

## The honest check, both directions (`s4_e2e.py`, CLI)

| Data | PASS |
|---|---|
| Driftless stored prices, 36 `momentum` variants, 4 seeds | 0 of 4 |
| A trending share, on day one and four days later | 2 of 2 |

## Not checked

- The runs the coordinator made on this tree were not repeated.
- `execution/session.model`, which no longer records its run, was read, not run; the execution plane belongs to the other reviewer.
- Radar readers through the CLI, a full certification with the LSTM, what the vendors really send.

VERDICT: CHANGES
