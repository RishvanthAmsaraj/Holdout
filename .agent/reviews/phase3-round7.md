# Phase 3 cold review, round 7

Scope: `src/quantradar/quant/**`, `src/quantradar/app/cli_quant.py`, `config/certification.yaml`, SPEC §4.3 (the `quant` block) and §4.8, `tests/quant/**`. Previous round: `.agent/reviews/phase3-round6.md`.

## Summary

**Verdict: CHANGES.** 4 blockers, 2 majors, 3 minors, 6 nits and one cross-plane note.

Every PASS quoted here was given under the default policy to a strategy with no edge, on data with none in it ("driftless").

**Blockers:**
- **R3r7-04. Fills inside a bar use prices from before the position existed.** A position that a resting limit order reversed or enlarged can take profit in the same bar at any price of that bar, the open included. A causal band-reversal strategy PASSes on 7 of 8 seeds, with a Sharpe of 2.1-3.2; filled on the true path it earns -0.2 to -0.9.
- **R3r7-05. Child processes run the file on disk, while the certificate names the code in memory.** Edit a plugin after importing it, and a PASS is filed under code that was never evaluated. The state check does this with the default `workers=1` too.
- **R3r7-06. A search made by editing the code is not counted.** 96 edits, each run through the runner into one registry, count as 2 trials: PASS on 6 of 12 seeds, while the same report says `n_evaluations=194`.
- **R3r7-10. The every-bar audit misses a look-ahead in an integer feature.** It stands in for a value to come with the true value plus one, so the sign of a +1/-1 signal never changes. PASS on 11 of 12 seeds.

**Majors:**
- **R3r7-08. `BacktestEngine.run` records nothing for a class whose id is not registered yet, and does not say so.** The search made in the notebook before the class becomes a module is not counted: PASS on 3 of 12 seeds.
- **R3r7-09. SPEC §4.8 sends data the audit cannot check into the frame's columns, where it cannot check it either**, and the certificate says `lookahead=passed`: PASS on 3 of 3 seeds, Sharpe about 4.

**Two questions from the coordinator, answered in the findings:**
- **R3r7-06, earlier versions of the code:** they must count toward the deflated Sharpe ratio, and they must also cap the verdict at WARN until PBO can include them.
- **R3r7-09, vouching for a column:** I accept a function the audit can run, or a knowledge time per value with its source named. The caller's bare word is worth a WARN, not a PASS.

Everything round 6 reported is fixed, and so are R3r7-01, 02 and 03.

## Scope and method

- **Reading.** CLAUDE.md, SPEC §4.3 (`quant`) and §4.8, the round-6 report, and the findings of rounds 1-5 on trial counting. All of `quant/` and `cli_quant.py` in full. `tests/quant/test_review_phase3_round7.py` in full, and the older tests nearest to each finding.
- **Probes.** All in `/tmp/qr_review_p3r7b/`, run with `uv run --offline python <probe>` from the repository root. `common7b.py` points `QR_DATA_DIR` at a scratch directory, and no `PYTHONPATH` is set.
- **Driftless data.** For market orders, `gbm(mu=0)`. For resting orders and protective levels, `path_bars`: open, high, low and close cut from one random walk of 390 steps a day. `gbm` draws its wicks independently of the path, so it cannot say what a fill inside a bar is worth.
- **Interruptions.** The session was cut off twice by restarts. Every number below comes from a log that survived.
- **Tree.** I took a sha256 snapshot of 80 files at 07:18Z on Dec 24. At 10:25Z every Phase 3 file still matched it. SPEC.md changed (Phase 4 work), but its §4.8 and the `quant` block of §4.3 did not. I changed nothing in the repository but this report.
- **Not checked.** The LSTM (`ml/lstm_torch.py`) was read, not run: torch is not installed. `admit` is out of scope and was being changed.

## Status of the earlier findings

| Id | Status | Evidence (logs in `/tmp/qr_review_p3r7b/logs/`) |
|---|---|---|
| R3r6-01 order prices not audited | **fixed** | `r6_p12_*.out`: the dip-buyer that reads the next bar's high FAILs on 8 of 8 seeds and under the default policy, reads back as FAIL in another process, and is found by the CI audit |
| R3r6-02 cache on disk | **fixed** for caches keyed by symbol | `r6_p11_*.out`: the state check finds it with a cold and a warm cache; 15 audit findings, cached and uncached alike; FAIL `state_outside_instance` |
| R3r6-03 patched data, rebound helpers | **fixed** | `r6_p13_case1.out`: all five patches are unverifiable. `r6_p13_case2.out`: certifying the patched module FAILs, and a fresh process finds no certificate |
| R3r6-04 raw research on another frame | **fixed** | `r6_p17_*.out`: 16 of 16 certifications flagged `unattributed_research`, none PASS |
| R3r6-05 searches from before migration 5 | **fixed** | `q15_backfill.out`, on a registry built with the first four migrations only: 96 member rows after the upgrade, `n_trials=96`, FAIL 4 of 4. Round 6's own probe still PASSes, but it no longer imitates an old registry: it creates the file with today's code, which marks the backfill done |
| R3r6-06 honest code refused | **fixed** | `r6_p18.out`: an attrs helper has a stable version, and a `.pyc` rewritten by another process changes nothing |
| R3r6-07 cost of a version read | **fixed** | `r6_p14.out`: the first read after an unrelated import takes 1-4 ms (was 46-219 ms) |
| N1 / N2 / N3 | **fixed** | SPEC text; `r6_p15_timeout.out` (one time budget, no zombie); `r6_p16_N.out` (a nested search counts 3, not 6) |
| R3r7-01 leaks between the cuts | **fixed**; its hole for integers is R3r7-10 | `p21_certify.out`: both plugins FAIL on every seed tried (3 each), naming the take-profit and the bar |
| R3r7-02 forecasts live did not have | **fixed** | `q16_r7_fixes.out`: 12 configurations (both models, anchored and rolling), every bar: largest difference 2.2e-16, the same NaN pattern |
| R3r7-03 edited frames moved the fills | **fixed** | `q16_r7_fixes.out`: assigning, writing through numpy, dropping rows and renaming, on both paths, in a universe and in an ensemble: the same fills, and the caller's bars and the other member untouched |

## Findings

### Blockers

**R3r7-04 (blocker). A position that a resting order opened, turned or enlarged inside a bar can leave it at prices from before it existed (`quant/backtest/engine.py:528-563`, `quant/backtest/fills.py:53-68`).**
- **Where.**
  - Step (3) fills the resting order. Step (4) then checks the protective levels against the whole bar for every symbol that held anything before the bar (`intrabar_ok[k] = held_before[k] or …`, line 555), even when the order has just reversed or enlarged that position.
  - `intrabar_exit` is given the bar's open and exits at `max(take_profit, o)` or `min(take_profit, o)`, as if the position had been held since the open.
  - A resting limit order that takes profit fills before the stop is looked at, so on a bar that reaches both it always wins. SPEC §4.3 says "the stop is assumed first when both are inside the bar".
  - A position opened from flat by a limit order is not checked against its stop in that bar, although a low at or below the stop proves it was hit.
- **By hand** (`q03_fill_min.py`, no costs):
  - Bar o 100, h 101.5, l 99.9, c 101.4. Long; a resting sell at 101 reverses to short with a take-profit at 100.5. Booked: sold at 101.00, take-profit at **100.00, the bar's open**. At the close the short is losing.
  - Bar o 100, h 101.2, l 98.8, c 100, long with a stop at 99. Profit at 101 as a `take_profit`: stopped at 99. The same profit as a resting limit order: sold at 101.
- **Certified** (`q01_fill_order.py`, one-path data, the grid searched through the runner first):
  - `band_reversal`: always in the market, reads only the last close; a limit order reverses at a 1% band, with a bracket. Seeds 1-8: **PASS 7**, FAIL 1 (PBO 0.34). Sharpe 2.1-3.2. Stored, and a separate `python -I` process reads PASS.
  - `scale_in`: half a position with a take-profit, the other half bid 0.8% lower. Seeds 1-8: **PASS 3**.
  - The truth (`q02_fill_truth.py`): `band_reversal` filled on the path itself has a Sharpe of -0.2 to -0.9. Of 554-612 same-bar take-profits a run, the path reached the level after the entry in 10-14%.
- **How far off each case is.** `q08_intrabar_bias.py` sends 20,000 one-bar walks per scenario through the engine. The walks move one tick at a time, so every level fills exactly and the true average is 0. P&L per bar in basis points, s.e. 0.2-0.7:

| Scenario (long side; shorts mirror it) | Engine | Safe rule below |
|---|---|---|
| Held long with a stop; profit taken by a resting limit order | **+12.2** | -12.0 |
| Scale-in by limit order, target above | **+6.4** | -5.7 |
| Scale-in by limit order, stop and target | -1.5 | -10.7 |
| Reversal by limit order, new bracket | **+9.9** | -13.7 |
| Reversal by limit order, old stop and new bracket | **+22.3** | -27.0 |
| Held long, bracket only | -12.0 | -12.0 |
| Held long with a target; loss cut by a resting stop order | -11.8 | -11.8 |
| Scale-in by stop order (pyramiding), bracket | -7.9 | -7.9 |
| Reversal by stop order, new bracket | -31.7 | -0.3 |
| Entry from flat by limit order, bracket (two target distances) | -0.3, +0.3 | -7.7, -11.7 |
| Entry from flat by stop order, bracket | +0.9 | +0.4 |

  - The last two rows look harmless only because the walk is fair. On bars that tend to come back to their open, a limit entry with a stop earns +19.6 bp a bar in the engine and +4.2 in truth, because the engine books none of the stops that were hit for certain (`q21_reverting_bars.py`).
- **What a fix must achieve.** The section "What OHLC says about the order of events inside a bar" has the full list, a rule that is safe, and a trap to avoid.
  - No scenario of `q08`, long or short, averages more than about three standard errors above 0.
  - An event the bar proves is booked as it happened (`q21`: the engine equals the exact P&L).
  - A position opened, turned or enlarged inside the bar never exits at the open. Its exits are at the level.
  - `band_reversal` and `scale_in` FAIL on 8 of 8 seeds.
  - Market orders are untouched (`q18`).
  - SPEC §4.3 (the bar's order of events, and "one the open was already through fills at the open") and the docstrings of `engine.py` and `fills.py` say what the code then does.

**R3r7-05 (blocker). Worker and helper processes import the strategy's file as it is on disk now, and nobody checks that it is the code this process loaded, whose version the certificate carries (`quant/runner.py:124-144`, `:190-194`; `quant/audit/every_bar.py:216-233`; `quant/audit/state.py:134-162`; `quant/audit/certify.py:485`).**
- **Where.** With `workers > 1`, the returns and the as-of half of the audit come from spawned processes that import the plugin afresh. The state check always runs in fresh processes. The version, the decoy runs and the parity check come from the module in memory. SPEC §4.3 promises that "a file replaced under a running process changes nothing until it is reloaded", and that "results are identical with 1 or N workers".
- **Repro.** An entry-point plugin (an editable install) is imported, then its file is edited, as in a notebook session where the kernel keeps the old module.
  - `q04_workers_code.py leak 2`. v1 in memory has an honest take-profit and no edge. v2 on disk keeps the next bar's high on the instance. `certify(workers=2)`: **PASS**, Sharpe 8.6, `lookahead=passed`, no flags, under v1's version `1+7de891de7213`. A fresh process running v1 reads **PASS** from the store. v1 certified on its own: FAIL, Sharpe -0.18. v2's leak goes unseen because the decoy runs used v1.
  - `q09_state_code.py`, with the default `workers=1`. v1 is a centred moving average behind a module-level cache keyed by date. File untouched: FAIL, `state_outside_instance`. File edited after the import: **PASS**, Sharpe 5.6, the same version.
- **Impact.** The numbers, the audit and the version in one certificate can describe two different programs. LIVE then honours a PASS for code that was never evaluated: for instance the deployed release, while its next version was being tried in a notebook that shares the store.
- **What a fix must achieve.** Everything in one certificate comes from one version of the code, or certification stops and says so. Both repros must end in an error or a FAIL, with `workers` 1 and 2.
  - One way: send the version this process computed with every task (`_evaluate`, `_as_of_share`, the state check's blueprint). The child compares it with its own and raises "the file on disk is not the code loaded here: restart the process" when they differ.
  - `run_grid` needs it on its own as well: a search recorded under one version's parameters must not hold another version's results.

**R3r7-06 (blocker). The registry tells trials apart by their parameters alone, so a search made by editing the code is not counted, although every run of it is on record (`quant/audit/trials.py:282-337`, `quant/audit/certify.py:329-335`, `:411`).**
- **Repro** (`q05b_code_search_dir.py`).
  - The plugin is momentum with its window and threshold as constants at the top of the file (as this repository's own test plugins have theirs) and one parameter, `direction`.
  - The author edits the constants 96 times. Each time, a fresh process runs the same two-set grid through `run_grid` into one registry. The best version is then certified on that grid. Driftless `gbm`.
  - Seeds 1-12: **PASS 6**, WARN 2, FAIL 4. VR-2 allows about one non-FAIL in 20.
  - Every report says `n_trials=2`, `n_evaluations=194` and flags `[]`. A fresh process reads PASS from the store (`q05c.out`).
  - Deflated by the 192 evaluations of the search, the six have a DSR of 0.29-0.85: all FAIL (`q29.out`).
- **Impact.** This is the most ordinary way to overfit a plugin, done entirely through the documented runner. `no_prior_search` is also satisfied by runs of older code. SPEC §4.8's exception ("a search made where the registry cannot see it") does not cover it: the registry saw all of it.
- **Should earlier versions only count toward the DSR, or also cap the verdict at WARN? Both, until PBO can include them.**
  - **Count, always.** This is the urgent half. In this repro it alone turns all six PASSes into FAILs.
  - **Cap at WARN while PBO and the CPCV selection cannot see them.** SPEC §4.8 already does this for parameter sets beyond the candidates (`search_not_covered`), and the reason is the same: PBO says nothing about a choice it was not shown. Here it compared each winner with its own mirror image and reported 0.000-0.043, as if the search had been checked.
  - **Only a version that decided differently on these bars is a trial.** A comment, a refactoring, a library upgrade or a repeated run that gives the same decisions neither counts nor caps.
  - **There must be a way out of the cap.** Otherwise no plugin that was ever corrected could PASS on the bars it was developed on. The clean way is to keep each evaluation's net returns in the registry (about 10 KB for ten years of daily bars, as 32-bit floats) and to compute PBO and the CPCV selection over every distinct outcome on these bars, earlier versions included. The old code is not needed for that. The cap then goes, and only the count remains. Without stored returns, the way out is to turn the constants into parameters and certify the whole grid.
- **What a fix must achieve.**
  - Certifying after `q05b`'s search reports about 192 trials and never PASS, and after an edit that changes no decision it reports 2.
  - For new rows, store a hash of the decisions (bar, symbol, target, order type, prices) next to the parameters. The Sharpe alone would also change with the cost model.
  - Rows already on record can be counted too. In every one of the 12 registries, the 194 rows hold exactly 192 distinct (parameters, Sharpe) pairs.
  - A class attribute changed between two runs in one session has the same effect as an edit, and must count the same way.

**R3r7-10 (blocker). The every-bar audit stands in for an integer's future with the true value plus one, so it misses a one-bar look-ahead in a +1/-1 signal (`quant/audit/decoys.py:123-128`).**
- **Where.** `_nothing_true` gives NaN for floats, the opposite for flags, and `a + 1` for integers. "Is the next one larger?" is then answered truthfully except on ties, and +1/-1 become 2/0, so `> 0` never changes. `np.where(up, 1, -1)` is an integer array. SPEC §4.8 says the context "holds nothing true after the bar being decided".
- **Repro** (`q27_int_certify.py`, plugin `plugins/ticks_ahead_r7b.py`). The strategy enters after a sharp down day in an uptrend and leaves at the next open. Its side comes from `side[t + 1] > 0`, where `side[t]` was meant. Driftless `gbm`, seeds 1-12:
  - a +1/-1 signal: **PASS 11**, FAIL 1 (a cut happened to land on an entry bar). The passes have a Sharpe of 1.5-2.0 and `lookahead=passed`;
  - the close in ticks, compared with the bar before: **PASS 6**, FAIL 6.
- **How ordinary it is.** `ctx.feature()` refuses a negative lag, so the slip needs the arrays behind the context (`ctx._features`), which is how the built-in composites read them. If you weigh that more than I do, this is a major. I call it a blocker because the guard there is documented as advisory ("the look-ahead audit is what proves a strategy causal"), and because this round's own tests expect such slips to be found (`FlagAhead`, `CountAhead`). `CountAhead` tests parity, the one property `a + 1` always changes.
- **What a fix must achieve.** For every dtype a feature may have, at least one decoy run answers `>`, `<`, `==` and a truth test on the next value differently from the truth. Both strategies FAIL on 12 of 12 seeds, and both join the `HIDDEN` tests.
  - One way: the dtype's smallest value in half of the decoy runs and its largest in the other half. Tried in process (`q28_int_standin.py`), it finds both strategies on 12 of 12 seeds; today it is 0 and 6.

### Majors

**R3r7-08 (major). `BacktestEngine.run` records nothing for a strategy whose id is not registered, and does not say so (`quant/backtest/engine.py:263-292`).**
- **Where.** `_save_trial` returns when `canonical_params` cannot build the id. Its docstring gives the reason: such a strategy "cannot be certified by id either". It can, once the class has moved into a plugin. That is what certification itself asks for ("keep the strategy in a module").
- **Repro** (`q13_notebook_search.py`). 96 parameter sets go through `BacktestEngine(registry=reg).run`: **0 rows** in the registry, and no message. The class then ships as a plugin. The winner and its mirror image go through the runner and are certified on that grid. Driftless `gbm`, seeds 1-12: **PASS 3**, FAIL 9; `n_trials=2`, flags `[]`. Stored, and read back as PASS in another process.
- **Why not a blocker.** SPEC §4.3 does say that runs "of a registered strategy" are recorded. But §4.8 does not list this among the searches it cannot count, and the researcher is not told.
- **What a fix must achieve.** Every strategy run of the engine leaves a row that a later certification of that id counts, whether or not the id was registered at the time. `q13` then reports about 97 trials and never PASS. A run that cannot be recorded says so.
  - One way: record it under the strategy's id with `params_of(strategy)`, which needs no registration. Where even that fails, record it as raw research (`RAW_FAMILY`).

**R3r7-09 (major). SPEC §4.8 tells users to bring the data the audit cannot reach as columns of the frame, but the audit takes every column as known at its bar, and the certificate then says `lookahead=passed`.**
- **Where.** SPEC §4.8 ("*Out of reach*") and the docstring of `every_bar.py`: "give it extra data as columns of its frame". The decoys and the shorter histories change or cut a column. Neither can tell that its value at t was worked out from later bars.
- **Repro** (`q11_columns.py`). A centred 21-bar mean minus the close is computed in the notebook and added as a column, and the built-in `feature_sign` trades it. Driftless `gbm`, seeds 1-3: **PASS 3 of 3**, Sharpe 3.9-4.1, `lookahead=passed`, flags `[]`.
- **Impact.** A feature worked out on the whole frame before the frame is handed over is the most common look-ahead in pandas research. Following the SPEC's advice moves the leak from one blind spot to another, and nothing in the certificate says that the verdict rests on it.
- **What I would accept as vouching for a column.** One statement per column, made in the call and kept in the certificate:
  1. **A function that works the column out.** The audit runs it on the bars up to each t, as it does `prepare` (`features_as_of` already does this). That is worth a full `passed`. For a column computed from the bars themselves it is the only thing I would accept, and it amounts to computing it in `prepare`.
  2. **A knowledge time for every value, with the source named** (the data hub's `knowledge_ts`, a filing date). The code checks that each one is at or before its bar. That is worth `passed`, with the column and its source listed in the certificate. Times that only repeat the bar's own stamp, with no source, are the next case.
  3. **The caller's bare word** ("this column is point in time"). Record who said it and about which column, and cap the verdict at WARN, because LIVE takes only a PASS.
  - Not acceptable: silence, one switch for the whole frame, or a label a helper leaves in `attrs` without the caller naming the column.
- **What a fix must achieve.**
  - `q11` as written gives WARN at best. With the column's function supplied, it FAILs.
  - Only columns that matter need a statement. Redraw one column at a time and see whether a feature the strategy returns changes; the decoys have the parts for it.
  - The VR-2 panel still passes. `planted_signal` can state its columns' knowledge times itself: its docstring says the signal "is observable at t".
  - SPEC §4.8 and both docstrings say that a column is taken as known at its bar, and that features belong in `prepare`, where every bar is checked.

### Minors

**R3r7-07 (minor). The NaN perturbation fails causal code that cannot digest NaN bars, which the engine never hands out (`quant/audit/lookahead.py:274-278`, `:285-291`).**
- **Repro.** Three causal strategies pass the every-bar audit and are still failed, because their `prepare` raises on bars blanked to NaN:
  - a decision tree refitted walk-forward that returns its forecasts, which is what SPEC §4.3 asks for ("Input y contains NaN"; `q06b.out`);
  - volume in round lots by pandas `.astype(int)` ("Cannot convert non-finite values"; `q29.out`);
  - a strategy that keeps an `int()` of a summary (`q06_false_alarms.out`).
- `as_universe` refuses NaN prices, so no run ever shows them one, and the contract in SPEC §4.3 does not say `prepare` must accept them.
- **What a fix must achieve.** Causal code is not failed for refusing bars the engine refuses too, and no leak gets through because of it. Now that every bar is checked, a raise under `nan` can count as "says nothing" and leave the decision to the every-bar half. The alternative is to state the requirement in the contract and in the finding's text.

**R3r7-11 (minor). Files a plugin reads are not part of its version (`quant/strategies/base.py`, SPEC §4.3 Identity).**
- **Repro** (`q14_data_file.py`). A plugin reads its fitted weights from `weights.json` next to its module. Certified: PASS, Sharpe 2.31. The file is replaced, as a retraining would: the same version, `latest_for` says PASS, and what runs now has a Sharpe of -2.67.
- SPEC §4.8 names such files as out of the look-ahead audit's reach. The identity section, which lists its own residuals, does not name them.
- **What a fix must achieve.** Replacing a file the strategy depends on changes its version, for example through a hook that names the files and hashes their contents. At the least, §4.3 names the residual.

**R3r7-12 (minor). Bars repeated to align calendars are filled at a price from before the decision (`quant/backtest/engine.py:170-203`).**
- **Where.** The engine refuses symbols on different calendars with "align the frames first". The usual `reindex(…).ffill()` repeats the last bar whole, so an order decided at Friday's close fills on Saturday's row at Friday's open.
- **Repro** (`q23_ffill.py`). A causal rule on driftless data, a coin and a share, eight seeds: mean Sharpe -0.40 with repeated bars, against -0.74 when the missing bars are flat at the last close with no volume. On two exchanges with different holidays: -0.10 against -0.35. No PASS came of it.
- **What a fix must achieve.** No fill at a price older than its decision. Refuse, or flag as `missing_data`, a bar equal to the one before it in open, high, low and close when its open is not its close. Say in the error how to align (flat at the last close, volume 0).

### Nits

- **N1.** The accounting check's tolerance is absolute (`ACCOUNTING_TOL * initial_cash`, `engine.py:609`). A run that compounded to 2.9e15 raised `AccountingError` over a rounding of 0.5 (the first version of `q08`). Scale it with the largest equity.
- **N2.** `quantradar backtest audit`'s help still describes only the cuts ("change the future…"). It now also checks every bar, parity and the state kept.
- **N3.** `audit_features` runs a pipeline on every prefix from the first bar on, with no warm-up to declare, so one that needs 20 rows is reported as a leak ("raised … on the bars up to 0"). By reading; the three registered pipelines are fine.
- **N4.** `kept_state` looks in the modules the strategy's classes come from, not in the helpers they import. For a choice kept there only the decoys are left, and they missed 0, 1 and 4 of 150 seeds for three kinds of choice (`q24_decoys.out`). Say so where SPEC §4.8 lists where it looks.
- **N5.** The report does not say for how much capital the costs were worked out (`BacktestConfig.initial_cash`, 100,000). Impact grows with the square root of the order.
- **N6.** The replays decide at the last bar, where the engine does not. A strategy that reads one bar too far raises there, and `certify` ends in a traceback (`IndexError` out of `audit_universe`'s first run) instead of a FAIL with a reason. Seen with `q26_int_peek.py` before I added its index guard.

### Cross-plane note (out of scope, not judged)

- `StrategyIntentEvent` carries no stop-loss or take-profit; the docstring of `execution/runner.py` said so when I read it. The certified returns of a strategy with protective levels rest on exits the execution plane does not place. Until it does, `admit` should refuse such a certificate, or certification should flag it.

## What OHLC says about the order of events inside a bar

Asked for by the coordinator, to check the fix of R3r7-04 against. O, H, L and C are the bar's prices. Trading inside the bar is taken as continuous, which the engine already assumes when it fills at a level. `q07_intrabar_facts.py` enumerates 11,281 paths over 64 different bars: each "known" below holds on every path, and each "not known" goes both ways.

**The facts:**
- **Two prices on the same side of the open: known.** The nearer one came first.
- **Two prices on opposite sides of the open: not known**, whatever the close is.
- **An order filled at the open** (a market order, or a resting order the open gapped through) **has the whole bar after it: known.** Both its levels can be checked against the whole bar. If the bar reached both, their order is not known.
- **After a fill at x inside the bar**, these prices certainly traded: for x above O, from min(x, C) up to H; for x below O, from L up to max(x, C). Any other price of the bar: not known, it may have traded only before x.

**A position opened, or turned round, inside the bar at x** (long side; for shorts swap high and low):

| Opened or turned by | Stop-loss reached after x? | Take-profit reached after x? |
|---|---|---|
| a **limit** order (x below O) | **Known**: yes if L <= stop, else no | Yes for certain only if C >= target. Otherwise not known, however high H is |
| a **stop** order (x above O) | Yes for certain only if C <= stop. Otherwise not known, however low L is | **Known**: yes if H >= target, else no |
| either, with both levels reached after x | The order between the two is not known | |

**A position held into the bar** (long), against a resting order at x inside it:

| Pair | Order of the two |
|---|---|
| Stop-loss and take-profit, no resting order | Not known (stop first today; keep it) |
| Limit order above O that exits, reduces or reverses, and the stop-loss | Not known |
| Limit order above O that exits, reduces or reverses, and the take-profit | Known: the nearer first |
| Stop order below O that exits, reduces or reverses, and the stop-loss | Known: the nearer first |
| Stop order below O that exits, reduces or reverses, and the take-profit | Not known |
| Scale-in by limit order below O, and the stop-loss | Known: the nearer first |
| Scale-in by limit order below O, and the take-profit | Not known. If the target came first, only the part held at the open was sold there, and nothing was added |
| Scale-in by stop order above O, and the take-profit | Known: the nearer first |
| Scale-in by stop order above O, and the stop-loss | Not known |

**A rule that is safe in every scenario measured** (right-hand column of the table in R3r7-04):
1. What is known is booked as it happened.
2. Where the order against the position held at the open is not known, book what is worse for that position. An exit of the bracket cancels the resting order, as `gap_exit` already does at the open.
   - A stop comes before a target. The stop is its stop-loss, or a resting stop order that reduces it. The target is its take-profit, or a resting limit order that reduces it.
   - Its take-profit comes before a limit order that would add to it.
   - A stop order that adds to it comes before its stop-loss.
3. A position a limit order opened or turned at x: its stop-loss if the bar reaches it, else its take-profit only if the close is at or beyond it.
4. A position a stop order opened or turned at x: its take-profit if the bar reaches it. Its stop-loss counts from the next bar.
5. A position a resting order enlarged or reduced: its stop-loss if the bar reaches it (it was live all bar), else its take-profit only if it certainly came after x.
6. These exits fill at the level, never at the open.

A harsher rule is acceptable. For example, booking a stop entry's stop-loss whenever the bar reaches it costs about 31 bp a bar. A laxer one is not.

**A trap.** "Apply a level only when it certainly came after x" sounds safe and is not. For a stop entry it books the stop-loss only when the bar also closes beyond it, so it never pays for a whipsaw: +5.2 bp a bar for the entry and +4.7 for the reversal (column "certain" of `q08_bias.out`).

**The rule was tried** in a scratch copy of the engine (`copies/safe/`, `q22_safe_engine.py`):
- it matches the reference on every bar of all 12 scenarios;
- `band_reversal` and `scale_in` FAIL on 8 of 8 seeds each;
- the existing tests I could call on it still pass: 46 cases from four files. 17 more need fixtures my runner lacks, so they were not run.

## Checked and found sound

- **The every-bar audit, for float and boolean features.**
  - Its 24 tests of hidden inputs and whole-history choices hold, and I found no further honest place on the instance, its class, its module, a member or a closure where `prepare` can hide something.
  - It gives the same answer with one and two workers, and with the decoys switched off for the choices only `kept_state` can see (`q17_workers.out`).
  - Cross-sectional flags filled in after later symbols are prepared are caught through the last symbol (`q10_every_bar.out`).
  - On data of 2 to 110 bars it neither raises nor finds anything for the built-ins (`q25_short.out`).
- **No false alarm from the every-bar half** on eleven ordinary strategies written to the contract: trailing stops, volatility targets, weekly signals, the indicator panel, expanding statistics, running sums, pairs, resting orders, a refitted tree, a radar counter, kept diagnostics (`q06_false_alarms.out`, `q06b.out`). The false alarms of R3r7-07 come from the cuts.
- **The books, for market orders.** An independent engine written from the SPEC gives the same equity at every bar to 2e-15 over 120 random books, with every cost, carry, several symbols and calendars (`q18_engine.out`).
- **The allocators** keep every constraint in 11,520 random allocations (`q19_allocators.out`).
- **The registry.** Raw research is flagged on overlapping bars, a nested composite search is counted once, and an old registry gets its member rows.
- **Code identity in one process.** Patched constants, rebound and wrapped helpers, dicts changed in place, new defaults, attrs helpers and a rewritten `.pyc` all behave as SPEC §4.3 says.
- **`gbm`'s independent wicks** gave the one resting-order strategy I tried no edge after costs (`q20_gbm.out`).
- **Running time is practical** (default policy, `workers=1`, on a machine busy with other probes; `q12_time_*.out`):
  - ten years of daily bars: momentum 4 s, trend following 15 s, an ensemble on 4 symbols 110 s, trend following on 20 symbols 284 s;
  - two years of hourly bars: momentum 21 s, trend following 200 s;
  - the walk-forward forecaster: ridge 208 s, logistic 430 s. SPEC says "about two minutes" for the built-in model, which fits ridge at best.

## Are the tests meaningful?

**Yes, for what this round fixed.** I reverted each fix in a scratch copy of `src` and called the round-7 test functions against it from plain Python, not pytest (`m_mutate.py`, `m_run_tests.py`). Unchanged, all 103 cases pass. All 11 mutations are caught:

| Reverted | First test that fails |
|---|---|
| The decoy runs | `test_a_price_leak_at_a_few_bars_is_found_on_every_seed` (16 of 16 cases) |
| The hiding of what comes after the bar in the context | the same test (16 of 16) |
| The run in the engine, with fills (replays instead) | the same test (the 8 re-entry cases) |
| Trying what `prepare` kept | `test_a_choice_the_decoys_agree_on_is_still_found` |
| Checking features as of each bar | `test_a_feature_the_bars_to_date_do_not_give_is_found` |
| The every-bar half inside `certify` | `test_the_reviews_plugins_fail_certification` |
| R3r7-02, in the forecaster | `test_a_walk_forward_forecast_is_the_one_the_rows_up_to_it_give` |
| R3r7-02, in `cv.walk_forward` | the same test |
| R3r7-03 (`own_copy`) | `test_a_strategy_that_edits_its_bars_does_not_move_the_fills` |
| The flag of a capped audit | `test_a_capped_audit_says_so` |
| Parity in the CI audit | `test_the_ci_audit_covers_every_bar_and_both_paths` |

**The gaps the new findings fall through:**
- `test_every_fill_is_at_a_price_its_bar_traded` runs random limit, stop and bracket orders, and asserts only that each price is inside [low, high]. R3r7-04's fills are. Nothing asks whether the price came after the position.
- `test_one_and_many_workers_give_identical_results` never changes the file between the import and the run (R3r7-05).
- No test evaluates one parameter set under two versions of the code (R3r7-06), or runs a class before its id is registered (R3r7-08).
- `CountAhead`, the only integer among the hidden-input tests, checks parity (R3r7-10).
- No test hands the audit a column worked out from later bars (R3r7-09).

## Gates

Each ran as `export UV_SYSTEM_CERTS=1; unset UV_NATIVE_TLS; uv run --offline …` from the repository root on Dec 24, except the ledger check, which is plain `python3 -I`. Logs are in `/tmp/qr_review_p3r7b/gates/`.

| Command | Start (Z) | Exit | Result |
|---|---|---|---|
| `pytest -q -p no:randomly tests/quant` | 07:24 | 0 | 369 passed, 1 skipped (torch), 1 deselected (slow), 462 s; the VR-2 panel included |
| `pytest -q -p no:randomly` (the whole suite) | 08:23 | **1** | 1 failed, 2070 passed, 1 skipped, 1 deselected, 246 xfailed, 865 s. The failure is `tests/execution/test_kill_switch.py::test_clearing_is_reachable_only_from_the_cli`: Phase 4 code that was being changed, out of scope |
| `ruff check .` | 08:21 | 0 | All checks passed |
| `ruff format --check .` | 08:21 | 0 | 320 files already formatted |
| `mypy src tools/pytest-qr-netguard/src` | 08:21 | 0 | No issues in 162 source files |
| `lint-imports` | 08:21 | 0 | 4 contracts kept |
| `python scripts/scan_secrets.py --all` | 08:21 | **1** | One finding, `assigned_secret` in `tests/mcp/test_proposals.py`: a file changed during this review, out of scope |
| `python3 -I .agent/validate_ledger.py` | 08:21 | 0 | 71 tasks, OK |
| `quantradar backtest audit --lookahead` (scratch `QR_DATA_DIR`) | 08:21 | 0 | 18 subjects, 0 findings, 0 errors, 100 s |

## Probes (`/tmp/qr_review_p3r7b/`)

| Probe | What it shows |
|---|---|
| `common7b.py` | Scratch `QR_DATA_DIR`, registries, plugin registration, `path_bars` (bars cut from one path) |
| `q01_fill_order.py`, `q02_fill_truth.py`, `q03_fill_min.py`, `plugins/limit_target_r7b.py` | R3r7-04: certified verdicts, the same trades on the true path, hand-made bars |
| `q07_intrabar_facts.py`, `q08_intrabar_bias.py`, `q21_reverting_bars.py`, `q22_safe_engine.py`, `copies/safe/` | R3r7-04: what OHLC determines, the bias of each convention, the safe rule in a scratch engine |
| `q04_workers_code.py`, `q09_state_code.py` | R3r7-05: a file edited after its import, with `workers` 2 and 1 |
| `q05b_code_search_dir.py`, `q05c_readback.py`, `q29_small.py` (`q05_code_search.py`: the same with a long-only variant as the second set, PASS 0, WARN 2 and FAIL 6 of 8, mostly through PBO) | R3r7-06: 96 edits count as 2 trials; the read-back; the DSR with every evaluation counted |
| `q26_int_peek.py`, `q27_int_certify.py`, `q28_int_standin.py`, `plugins/ticks_ahead_r7b.py` | R3r7-10: integer features, and the two-sided stand-in |
| `q13_notebook_search.py`, `plugins/idea_r7b.py` | R3r7-08 |
| `q11_columns.py` | R3r7-09 |
| `q06_false_alarms.py`, `q06b_every_bar_only.py`, `plugins/contract_r7b.py` | Strategies written to the contract, through the whole audit; R3r7-07 |
| `q14_data_file.py`, `q23_ffill.py`, `plugins/up_day_r7b.py` | R3r7-11, R3r7-12 |
| `q10_cross_section.py`, `q17_workers_hidden.py`, `q24_decoys_alone.py`, `q25_short.py` | No finding: cross-sectional features, one and two workers, choices kept in a helper module, very short data |
| `p21_price_leak_dilution.py`, `q15_backfill.py`, `q16_r7_fixes.py`, `r6/` | Earlier findings checked again (round 6's probes with their paths moved here) |
| `q18_engine_crosscheck.py`, `q19_allocators.py`, `q20_gbm_wicks.py`, `q12_time.py` | The books against a second implementation, the allocators, `gbm`'s wicks, timings |
| `m_mutate.py`, `m_run_tests.py` | Each fix reverted in a scratch copy, and the round-7 tests called against it |

VERDICT: CHANGES
