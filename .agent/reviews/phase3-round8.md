# Phase 3 cold review, round 8 (final): the research plane

**Summary.** The six blockers and majors of round 7 are fixed, and stay fixed when varied; a 36-variant search on driftless data passes 0 of 10, a real edge 10 of 10.
**CHANGES:** 1 blocker and 5 majors. Four are in the new path from stored prices to frames; the blocker books fills at prices from before the decision, and a certificate says PASS.

Scope: `src/quantradar/quant/**`, `src/quantradar/app/cli_quant.py`, SPEC §4.3 (`quant`) and §4.8. Previous round: `phase3-round7.md`.

**Method.**
- Everything was run from the repository root with `.venv/bin/python` under the default policy. Probes and logs are in `/tmp/qr_final_quant/` (`logs/<probe>.out`).
- Stored prices went into a scratch lake through the project's own `YahooConnector` and `StooqConnector`, with made-up answers in place of the network. "CLI" means `quantradar backtest ...` run in process.
- "Driftless" data has no edge for anybody: every PASS on it is false.
- `r8_all.py` runs every new finding once, in two minutes.
- **The tree moved under me.** From 19:35Z somebody edited the execution plane, `core/`, and in my scope `audit/certificates.py` (`find_by_hash` added) and `frames.py` (`attrs["newest"]` added). All new findings were run again on the live tree at 19:48Z, with a new seed.

## Round 7: fixed or not

| Id | Status | Evidence (rebuilt, then varied) |
|---|---|---|
| R3r7-04 fills inside a bar | **fixed** | `p1_fills`: `band_rev` FAIL 8 of 8, `scale_in` FAIL 8 of 8, and a breakout twin with stop orders FAIL 8 of 8, workers 1 and 2. 150,000 random orders and brackets on random walks, about 110 kinds: none comes out ahead (no t above 2.2), mean -1.0 bp a bar |
| R3r7-05 code on disk | **fixed** | `p3_disk`: `CodeChanged` with workers 1 and 2 when only a helper module was edited, when a leaking cache in memory had honest code on disk, and when the file was saved while `certify` ran |
| R3r7-06 a search by editing | **fixed** | `p4_edits`: another strategy, 96 edits: 192 trials, 96 versions, FAIL 6 of 6 seeds. 12 edits, each in a process of its own, workers 1 and 2: 24 trials, 12 versions |
| R3r7-08 search before registration | **fixed** | `p5_notebook`: 96 sets through `BacktestEngine.run`: 97 trials, FAIL 8 of 8. A notebook class with plain arguments in place of `Params`: 98 trials, FAIL 4 of 4 |
| R3r7-09 columns | **fixed** as reported; a new hole is R3r8-05 | `p6_columns`: nothing stated or `trusted`: WARN. The real function: FAIL. A column of words, flags, int8, `Int64` or categories: WARN, 10 of 10 |
| R3r7-10 integers | **fixed** | `p2_ints`: +1/-1 and ticks: FAIL 12 of 12 each. int8, uint8, object, bool, float and a 0/1/2 code: FAIL 4 of 4 each |

## New findings

### R3r8-01 (blocker). An order can fill at an open that is older than the decision, whenever a frame's rows overlap in time

**Where.** `quant/frames.py:47-70`, `quant/backtest/align.py:20`, `quant/backtest/engine.py:606`.

**What happens.**
- `daily_frames` puts every bar on one calendar by when it *ended*, and drops when it *began*. The engine fills an order at the open of the next row.
- When the next row is a bar of the same day that ends a little later, its open was traded before the decision.
- A daily bar ends at local midnight. So Frankfurt's and Amsterdam's day ends one hour before London's, and Sao Paulo's one or two before New York's. A rule that sees the first market's close buys in the second market at that morning's open.
- One index is enough. `^NDX`, `^DJI`, `^SPX` and `^HSI` are spelled the same at Yahoo and at Stooq. Stooq's files name no market for them, so that day ends twelve hours later (`stooq.py:29-34`), and each day is stored twice. After `data fetch ^NDX` and `data fetch ^NDX --source stooq`, **any** strategy decides on a day's close and fills at the same day's open. `repeated_bars` misses it, because the vendors round differently.
- The audit cannot see any of this: every feature is causal, row by row.

**By hand** (`p8b_zones.py`). SHEL.L bought at 31.8078: decided 2021-04-08 22:00Z, filled at the open of the bar that began 2021-04-07 23:00Z. All 1,134 fills on London's own bars are like that.

**Certified through the CLI, driftless data:**

| Command | Verdicts | Sharpe | Control |
|---|---|---|---|
| Pair on the spread of one share in Amsterdam and London (`p8_zones.py`) | **PASS 5 of 5** | 8.8-9.5 | one time zone: FAIL 5 of 5 |
| The same bars in Sao Paulo and New York | **PASS 5 of 5** | 8.8-9.5 | |
| "Follow the first", two *different* shares, correlation 0.5, Frankfurt and London (`p16_usual.py`) | **PASS 5 of 5** | 4.2-5.0 | one time zone: FAIL 5 of 5 |
| Built-in `momentum` on `^NDX` from both vendors (`p9b_index.py`) | **PASS 6 of 6** | 6.1-7.3 | Yahoo only: FAIL 2 of 2 |

Every certificate says `lookahead=passed`, flags `[]`.

**Also wrong.** Every look-back counts rows. `momentum` over 20 bars on SHELL.AS and SHEL.L together looks back 10 days: 411 trades and Sharpe -1.10, against 289 trades and -0.60 and -0.70 for each alone.

**What a fix must achieve.**
- No order fills at a bar of its symbol that began before the decision. The lake has `bar_start`; the frame needs it, or the bars of one session need one row.
- A symbol's day is read once, whichever vendors it came from.
- All four rows above FAIL, the controls stay as they are, and a look-back of 20 means 20 sessions of the symbol.

### R3r8-02 (major). Orders fill on days the market was closed, at the last price before it closed

**Where.** `quant/backtest/align.py:26-29`, `quant/backtest/engine.py:606`. SPEC §4.3 prescribes the flat bar, and `test_align.py:63` asserts the fill.

**What happens.** A bar that a symbol lacks is flat at its last close with no volume, and the engine trades on it. On Saturday's row a rule sees that the coin moved, and "buys" the share on Sunday's row at Friday's close. On Monday the share opens where the coin is.

**Reproduction** (`p12b_closed.py`): a coin and a share that follow one driftless price, certified as crypto.
- Days that end together, so only this defect counts: **PASS 5 of 5**, Sharpe 2.3-3.2, `lookahead=passed`, no flag. (PBO alone stopped a sixth seed, and 4 of 5 with a grid of three near-equal thresholds, `p12_closed.py`.)
- The share stamped with New York's midnight, so with R3r8-01 on top: **PASS 5 of 5**, Sharpe 5.9-6.1.
- As equity the 24/7 rule stops it. By reading, two markets with holidays of several days (Tokyo's Golden Week) would not be stopped; I did not run that.

**What a fix must achieve.** An order never fills on a bar its symbol did not trade: it waits for the symbol's next own bar, or expires. The probe then earns nothing. Bars that a vendor delivers with volume 0 for everything (indices) still trade.

### R3r8-03 (major). A symbol fetched from both vendors is adjusted twice

**Where.** `quant/frames.py:51-65`, `data_hub/pit_store.py:553` (`_adjust`), `connectors/stooq.py:61`.

**What happens.**
- `SAP.DE` and `0700.HK` are spelled the same at Yahoo and at Stooq, and their bars end at the same time. The second fetch is stored as a revision of the first.
- Yahoo's prices are stored raw, with their splits and dividends. Stooq's are stored as raw too, but its files are already adjusted. `daily_frames` then applies Yahoo's splits and dividends to Stooq's prices.
- That Stooq adjusts its files is from memory; I could not check it offline. If it does not, the Stooq-only path is the wrong one, because no split is on record for it.

**Reproduction** (`backtest run --symbol`, always long):

| | Truth | Yahoo only | Yahoo, then Stooq |
|---|---|---|---|
| One 4-for-1 split, 5% dividends (`p9_vendors.py`) | -11.1% | -11.2% | **+4,467%**, one day of +299% |
| 5% dividends, no split (`p15_small.py`) | -69.2% | -69.3% | **-38.4%** |

The label says `lake:stooq+yahoo:1d`, and nothing warns.

**What a fix must achieve.** Bars and corporate actions of one symbol come from one vendor, or the read refuses. The total return is the truth's, in whatever order the vendors were fetched.

### R3r8-04 (major). Stored prices are adjusted with the splits still to come, so a price level at t knows the future

**Where.** `quant/frames.py:51-58` (`Adjustment.TOTAL_RETURN` as of now). SPEC §4.8: the audit "takes the frame as given: the bars, and every other column, as known at their own bar".

**What happens.** A share that later split 4-for-1 shows a quarter of its price before; one that later consolidated 1-for-10 shows ten times it. A low price therefore announces a rise and a high one a fall. Any rule or model with a price in it reads that: "buy under $20", the built-in `feature_sign` on `close`, a raw moving average as a feature. The audit checks prefixes of the adjusted frame, which carry the same factors, and says `passed`.

**Reproduction**, driftless volatile shares (4% a day) that split 3-for-1 above $150 and consolidate 1-for-10 below $1. "In truth" is the same rule on the prices of the day:

| CLI | Verdicts | Sharpe | In truth |
|---|---|---|---|
| Long under $X, short above, 40 shares, 6 variants (`p7c_levels.py`) | **PASS 5 of 5** | 1.13-1.39 | -0.28 to 0.71, mean 0.18 |
| Built-in `feature_sign` on `close`, 20 shares (`p7b_levels.py`) | WARN 2, FAIL 4 | mean 0.77 | mean 0.30 |
| Long under $X, 10 calmer shares, few splits (`p7_levels.py`) | PASS 1 (its truth is 1.00), FAIL 9 | mean 0.52 | mean 0.16 |

**What a fix must achieve.** A decision that depends on the level the later splits and dividends gave a price is found or avoided. One way: run the strategy again with every price multiplied by a constant (volume divided by it), and require the same targets and scaled order prices; otherwise WARN at best. Rules built on returns or ratios are unaffected.

### R3r8-05 (major). `computed(fn)` accepts a function that looks the answer up

**Where.** `quant/audit/columns.py:140-160`.

**What happens.** `fn` is run on the bars up to each t and must give the column's values. Nothing checks that it works them out *from those bars*. A function that uses the notebook's `data` instead of its argument passes every check, and the certificate states "recomputed from the bars up to every bar", which is untrue. It is also the quickest way past the new WARN.

**Reproduction** (`p6_columns.py`): the centred 21-bar mean of R3r7-09, stated as `computed(lambda bars: data["pull"].loc[bars.index])`. **PASS 5 of 5**, Sharpe 4.3-5.0, no flag. With the real function: FAIL.

**What a fix must achieve.** The function is also run on other bars (the audit has decoys). One whose values do not follow the bars is refused, so this probe FAILs or gets the WARN of `trusted`.

### R3r8-06 (major). Zero and minus zero are two outcomes, so an honest search is miscounted and a real edge cannot PASS

**Where.** `quant/backtest/engine.py:158` (`f.target:.6g`), `quant/strategies/feature_sign.py:56`; it surfaces in `trials.py:526` and `certify.py:553`.

**What happens.** The vectorised path of a strategy that multiplies its side by `direction=-1` gives -0.0 where the event path gives 0.0. The outcome's hash differs although fills and returns are the same. `run_grid` searches on the vectorised path by default and `certify` runs the event path. So each such set is counted twice, as another "version of the code", the search just made is not recognised (`no_prior_search`), and the duplicates enter PBO.

**Reproduction** (`p14_negzero.py`): `planted_signal`, built-in `feature_sign`, direction [1, -1] times three thresholds.
- The certificate says 9 trials and 4 versions; there were 6 and 1.
- The signal as planted: **WARN 5 of 5**. Turned over: WARN 4, FAIL 1 (PBO 0.31). None passes, at a Sharpe of 2.6-3.1.
- `p15_small.py`: of ten built-in configurations, only `direction=-1` with a threshold differs.

It errs on the safe side, but the published counts are wrong and LIVE is closed to honest strategies written this way.

**What a fix must achieve.** Both paths give one outcome for one behaviour: 6 trials, 1 version, and PASS on these seeds.

## Point 4: the honest check in both directions (`p11_e2e.py`, 2,520 bars, workers 1 and 2)

| Data | Search | PASS | WARN | FAIL |
|---|---|---|---|---|
| `gbm(mu=0)`, seeds 1-10 | 36 momentum variants | **0** | 0 | 10 |
| driftless stored prices through the CLI, 6 seeds (`p10_cli.py`) | 36 momentum variants | **0** | 0 | 6 |
| `planted_signal`, seeds 1-10, columns stated | 36 `feature_sign` variants | **10** | 0 | 0 |

**Lists in the CLI** (`p10_cli.py`).
- Every variant is counted, and one spelled twice (`12`, `12.0`) once.
- A second list counts the first: 6, 6 again, 10, 14, then 15 after a `backtest run`, 16.
- The winner is compared with everything on record that did no better.

**Seven usual look-aheads** (`p16_usual.py`: whole-history z-scores and ranks, this week's mean, a model fitted on everything, the best of twenty windows, and two more): `lookahead=failed` on 21 of 21.

## Minors

1. A certificate cannot be renewed: the window moves with the clock, so the same command a day later is another dataset. A real edge gets PASS on day one and WARN on day two (`p15_small.py`), and the only way back is an empty registry.
2. `backtest certify` passes neither `missing=` nor `universe=`, so two WARNs that SPEC §4.8 promises cannot fire: a third of one symbol's days missing raises no flag (`p10_cli.py`), nor do today's five largest of 100 driftless shares (PASS 1 of 8, `p13_today.py`).
3. The CLI records its own search right before certifying, so `no_prior_search` never fires there (except by mistake, R3r8-06), not even for one set never tried before (`p10_cli.py`, "one set only").
4. Frankfurt with New York, as equity, FAILs with "certify crypto as crypto": their midnights fall on six weekdays (`p15_small.py`).
5. Numbers in `frame.attrs` reach `prepare` whole and unasked: a centred mean kept there is `lookahead=passed`, without a flag (`p6_columns.py`; PBO stopped it).
6. With `--config`, prices and certificate go to that file's directory and the trials to `./data` (`p18_config.py`), so the verdict is WARN at best.
7. `-p 'members=["momentum","mean_reversion"]'` is a value for `backtest run` and a search for `certify`, which then fails (`p19_members.py`); the help does not say that a nested list is needed.
8. `backtest certify --help` says "on data it was not chosen on"; the grid is searched and judged on the same bars.

## Not checked

- The LSTM (torch is not installed here), the allocators, radar readers through the CLI, intraday bars.
- `strategies/identity.py` was tested through edits, not read in full. `kept.py`'s and `state.py`'s limits (`MAX_TRIES`, the time budget) were read, not driven to.
- What real vendors send: time zones and names are from the connectors' code and from memory.
- The execution plane, and whether paper trading fills these frames the same way.
- `data/research/trials.db` appeared in the repository root at 19:42Z, with seven runs of a strategy called `holds`. It is not from this review, and I left it.

VERDICT: CHANGES
