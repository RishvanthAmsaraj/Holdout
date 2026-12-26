# Phase 3 cold review, round 1

Scope: `src/quantradar/quant/**`, `src/quantradar/app/cli_quant.py`, `src/quantradar/data_hub/synthetic.py`, `config/certification.yaml`, `tests/quant/**`, `tests/fixtures/quant/legacy_signals.json`, and SPEC §4.3 (the `quant` block) and §4.8. Acceptance criteria: ledger tasks P3-01..P3-13. Tree reviewed 2026-12-05 09:55–10:38Z.

**Method.**
- I read every file in scope and the event contract it uses (`core/events.py`: `RadarSignalEvent`, `Envelope`).
- Every claim below was checked with a probe, not taken from comments or tests. The probes are in `/tmp/qr_review_p3r1/` (`p01`..`p19`) and run with `uv run --offline python <probe>`.
- I did not read `legacy/`, `.env*`, `secrets/`, `.claude/**` or `tests/_netguard.py`.
- I modified no repository file except this report. Running the gates refreshes `.hypothesis/` and `__pycache__/`.

**Concurrent changes during the review.**
- At 10:11Z, `quant/strategies/radar_overlay.py` and `quant/backtest/engine.py` changed under me. The overlay and the engine's radar delivery now use `known_at(signal) = max(as_of, ts_event)` instead of `as_of`, a response to Phase 2's R2b-01.
- I re-read both files. All probes ran on the new version.
- `allocators/shrinkage.py` lost an unused variable before the review started (per the coordinator).
- A sha256 snapshot of every in-scope file taken at 10:18Z was unchanged at 10:37Z.

## Summary

**Verdict: CHANGES.** 3 blockers, 5 majors, 8 minors, 8 nits.

**What holds, confirmed by probes:**
- **The engine is causal at the fill level.** I perturbed or shuffled bars after t. Equity, cash and fills up to t stayed identical in 0 of 144 checks with a difference: 6 built-ins, both paths, with and without end liquidation (p15). Market orders fill at the next open, and impact uses sigma/ADV from the decision bar.
- **Event/vectorised parity holds at the engine level**, with equal fills and equity. Cases: feature_sign (2 configs), forecast_sign (ridge, logistic), the ensemble votes, EMA trend, radar_overlay gate/tilt with constructor signals, two assets, and no-shorts (p08).
- **Accounting holds.** I ran 600 randomised event-path runs: market/limit/stop entries, stops/targets, flips, two assets, commission minimums and per-share fees, crypto funding, with and without liquidation. None raised `AccountingError`, and cash reconciles to the fill log computed independently (p06).
- **The ML pipeline is leak-free.** Scalers are fold-local, the walk-forward is purged with an embargo, and labels target t+1; the partial last block is causal. The strategy-level audit caught a global scaler injected into the walk-forward (33 findings) and passes the shipped code (p14).
- **The statistics match the papers.** PSR, DSR (SR0 from the false-strategy theorem), MinTRL and PBO-CSCV follow Bailey & López de Prado. Edge cases give `None`.
- **The VR-2 panel is honest, not tuned.**
  - On a random walk, 197 of 200 seeds FAIL, every one of them on DSR < 0.90 (p07b). The shipped 19/20 includes seed 2, one of only 3 WARN seeds in 200.
  - The planted signal PASSes 20/20 across every variation (p07):
    - at the SPEC's net daily Sharpe of 0.12 (beta 0.0016, minimum DSR 0.982);
    - with a 36-set grid;
    - on seeds 20–39;
    - with 10 decoys.
  - On a random walk with a 36-set grid, or on seeds 20–39, the FAIL rate is 20/20.
- **The runner is deterministic.** It gives bit-identical results with 1 and 4 workers, sklearn models included (p17). Failed evaluations are recorded as trials.
- **`Timestamp.value` is ns in pandas 3.1.1**, and every `asi8` use converts to ns first (p01). That conversion itself overflows after 2262 (R3q-07).

**Blockers:**
- **R3q-01. Trial under-count.** `certify(registry=None)` takes the trial count from the caller (`len(candidates)`), and `run_grid` records nothing by default. On pure noise, the best of 96 momentum parameter sets certifies **PASS** with `n_trials=1` (DSR 0.989). With an honest registry it FAILs (96 trials, DSR 0.407).
- **R3q-02. Cost bypass in certification.** `certify(costs=...)` accepts any model. The zero guard only catches models whose fields are all exactly zero. A 1e-12 bp model certifies PASS with zero costs and no flag, and the report never records the cost model.
- **R3q-03. Look-ahead in the regime breakdown.** Bar t's return is labelled by a regime computed from close[t], which already contains that return. Buy-and-hold on a driftless random walk scores Sharpe +1.06 "bull" and −0.89 "bear". With labels known at t−1 it scores ≈0. This feeds the WARN rule and flips verdicts.

**Majors:**
- **R3q-04.** Signals passed through `engine.run(radar=...)` never affect RadarOverlay's decisions, and `on_radar` makes reruns non-reproducible.
- **R3q-05.** The look-ahead audit misses leaks in bars before 260, a radar-alignment off-by-one, and leaks that need non-default parameters.
- **R3q-06.** Protective exits fill at prices the bar never traded: stale stop levels survive a flip, and levels are never checked against the bar's range.
- **R3q-07.** The P3-04 throughput gate is red: `as_unit("ns")` overflows on the benchmark's index.
- **R3q-08.** Certification keys and trial identity hash the caller's raw override dict, and every strategy is version `"1"`.

## Acceptance criteria

| Task | Criterion | Status | Evidence |
|---|---|---|---|
| P3-01 | Strategy Protocol (id, version, params, warmup, on_bar, optional on_radar) → `StrategyIntent` | met | `strategies/base.py:206-235`; `test_builtins_follow_the_protocol` |
| P3-01 | BarContext sliced at t; access beyond t raises | met | `base.py:150-183`; private attributes are reachable (N1) |
| P3-01 | Vectorised `target_positions` with a parity harness | met | `check_parity`; engine-level parity for every built-in (p08) |
| P3-02 | Legacy entry bars reproduced | met | Fixture compares exact entry bars and sides after warm-up, at least 5 entries per series |
| P3-02 | Exits honoured (ST1) | met | `test_exit_is_honoured_st1` |
| P3-02 | Explicit ensemble vote (ST2); a test fails if a param changes nothing (ST3) | met | `ensemble.py:27-34`; `CHANGES` covers every field |
| P3-02 | radar_overlay consumes a signal only when it is known at t | **partly** | The constructor path is causal and tested. The engine's `radar=` path is silently ignored, and the instance accumulates state (R3q-04). VR-1 never sees radar input (R3q-05) |
| P3-03 | Causal indicators (property test) | met | Hypothesis test, plus the `indicators` pipeline in the audit |
| P3-03 | RSI 100 with no losses; single Wilder smoothing in ADX matches reference | met | Independent by-the-book reference in `test_indicators.py:70-102` |
| P3-04 | numpy loop; next-open fills; intrabar stop/limit with gap rules | **partly** | Next-open fills and entry gap rules hold. Exits can fill outside the bar's range (R3q-06), and a held stop is skipped on resize bars (R3q-12) |
| P3-04 | Multi-asset accounting; calendar-aware annualisation | met | p06, p08. Latent calendar mis-inference for `bar_end`-stamped daily bars (R3q-10) |
| P3-04 | Σ trade P&L = Δ equity = Δ cash, all costs | met | p06: 600 randomised runs, plus an independent reconciliation |
| P3-04 | ≥ 100k bars/s on one core | **not met (gate red)** | The `-m slow` test raises `OutOfBoundsDatetime` (R3q-07). Speed itself is ~350k bars/s on an in-range index (p13) |
| P3-05 | Commission (bps, per share, minimum), spread, slippage, sqrt impact, borrow, funding | met | `costs.py`; `test_costs.py` |
| P3-05 | Non-zero defaults; all-zero refused without an override; the certification records it | **partly** | All-zero is refused. Near-zero and trading-free models pass, certification accepts them, and the report never records the cost model (R3q-02) |
| P3-05 | The same CostModel object is used by SimulatedPaperBroker | pending | Phase 4 |
| P3-06 | Perturb/shuffle/NaN after random cuts leaves strategies, features and scalers bit-identical, for every strategy and pipeline | **partly** | Cuts start at 260; default parameters only; radar inputs never perturbed (R3q-05); crashes on integer columns (R3q-09) |
| P3-06 | A deliberately leaky fixture is caught | met | Centred MA and `shift(-1)` caught on both paths |
| P3-06 | `quantradar backtest audit --lookahead` | met | Exit 0 on the tree, exit 1 on a leak (test) |
| P3-07 | Scalers fit inside each training fold; LSTM predicts t+1 from data up to t | met | `scalers.py`, `lstm_torch.py`; p14 |
| P3-07 | Purged walk-forward; sklearn baseline in core | met | `baselines.py:31-67` with `cv.walk_forward` |
| P3-07 | QP7 regressions without torch; torch tests skip | met | 1 skipped (torch absent) |
| P3-08 | Causal volatility-percentile and trend regimes, covered by the audit | met | `features:regime` in `feature_pipelines()`. The *breakdown* that uses them is not causal (R3q-03) |
| P3-08 | Every intent carries attribution and a one-line hypothesis | met | `test_every_intent_explains_itself` |
| P3-09 | Anchored/rolling WF; purged K-fold; CPCV with purge and embargo | met | `cv.py` |
| P3-09 | Tests: no overlap, embargo respected, path counts | met (gaps) | The CPCV embargo and `partial_last` are not asserted (R3q-16) |
| P3-10 | PSR, DSR (trial count from the registry), PBO-CSCV, MinTRL | **partly** | Formulas are correct. The registry count is optional (R3q-01) |
| P3-10 | Known-value and closed-form tests; explicit edge cases | met | `test_stats.py` |
| P3-11 | PASS/WARN/FAIL per the YAML; thresholds, trial count and flags in the report | **partly** | The trial count can come from the caller (R3q-01); the cost model is not recorded (R3q-02) |
| P3-11 | Regime breakdown; tearsheet JSON and HTML | **partly** | The breakdown has look-ahead (R3q-03). The tearsheet is escaped and self-contained |
| P3-11 | Survivorship-biased universe caps the verdict at WARN | met | `test_survivorship_missing_data_and_zero_costs` |
| P3-11 | VR-2: random walk FAILs on ≥ 19/20 seeds, planted signal PASSes on ≥ 19/20 | met | 20/20 PASS and 19/20 FAIL; honest and robust (p07, p07b) |
| P3-12 | EW, inverse vol, HRP, Ledoit-Wolf min-var/risk parity, CVaR, risk-budget caps | met | `allocators/*` |
| P3-12 | Finite weights summing to target; caps respected; long-only when configured | **partly** | Holds for long-only (p16). Long/short books lose their net target (R3q-11) |
| P3-12 | HRP reproduces a worked example | met | Hand-worked two-cluster example, plus the diagonal → IVP case |
| P3-13 | Deterministic seeds; identical results with 1 and N workers | met | p17, `test_runner.py` |
| P3-13 | The registry records every evaluated parameter set | **partly** | Only if the caller passes a registry (default `None`); a crashed pool records nothing (R3q-01, R3q-14) |

## Findings

### Blockers

**R3q-01 (blocker). The DSR trial count can come from the caller, and the runner records nothing by default.**
- **Where:**
  - `quant/audit/certify.py:200-203`: `n_trials = registry.count(...) if registry is not None else len(candidates)`.
  - `"no_trial_registry"` is only a data flag. The verdict logic (`:226-257`) never reads it.
  - `quant/runner.py:83,99-103`: `registry: TrialRegistry | None = None`, and without one nothing is recorded.
  - A brand-new registry file behaves like `None`.
  - The module docstring (`certify.py:13-15`) promises the count is "never from the caller".
- **Repro (p11b):**
  - Data: driftless GBM, seed 1, 2,520 bars.
  - `run_grid("momentum", 96 sets, data, workers=4)` is the default research call and records nothing. Its best set is `{'lookback': 70, 'threshold': 0.0}`, annualised Sharpe 0.72.
  - `certify("momentum", data, params=best)` → **PASS**: `n_trials` 1, DSR 0.989, no reasons, flags `['no_trial_registry']`.
  - The same search recorded into a registry → **FAIL**: `n_trials` 96, DSR 0.407.
  - p11 shows the same `n_trials=1` with a fresh `TrialRegistry(path)`.
- **Fix:**
  - Keep one registry in the data directory (taken from Settings).
  - `run_grid` should use it by default.
  - `certify` should require it: raise without one, or FAIL with `no_trial_registry`.
  - Record the registry path and its count in the report.
  - See also R3q-14.

**R3q-02 (blocker). Certification is not pinned to the default cost model, and near-free models pass the zero guard.**
- **Where:**
  - `quant/backtest/costs.py:46-57`: `is_zero` only fires when every field is exactly 0.0.
  - `quant/audit/certify.py:177`: `cost_model = costs or CostModel()` accepts any model, and `:195,231` check only `is_zero`.
  - `CertificationReport` (`:77-100`), the HTML and the store row carry no cost model.
- **SPEC.** §4.8 says "Everything is computed net of the default cost model". §4.3 says "Defaults are never free".
- **Repro (p05):**
  - `CostModel(commission_bps=0, half_spread_bps=0, slippage_bps=0, impact_coef=0)` is accepted without `research_override` (borrow keeps its 50 bp/yr default). A long-only momentum run under it pays 0.0 in every cost bucket.
  - `m2 = CostModel(commission_bps=1e-12, …all else 0)`. Then `certify("feature_sign", planted, params={"feature": "signal"}, costs=m2)` gives **PASS** with `costs_total` 0.0, no `zero_costs` flag, and nothing in the JSON showing which costs were used.
- **Default paths are fine.** Engine, runner, CLI and certify without `costs=` all use `CostModel()`. The bypass is an explicit argument, but certification is the referee and accepts it silently.
- **Fix:**
  - Certify with the asset class's default model (`CostModel.equity()` / `crypto()`).
  - FAIL any model whose per-fill friction or carry is below that default, or require the override and record it.
  - Treat "no per-fill friction" (commission, spread, slippage and impact all zero) as zero.
  - Write the full cost model (every field plus `research_override`) into the JSON, the HTML and the store row.

**R3q-03 (blocker). The regime breakdown labels each bar's return with a regime computed from that bar's close.**
- **Where.** `quant/audit/regimes.py:36-39`.
  - `regime_masks` gives the label at t from closes up to and including t. `trend_state` compares the close with its 200-bar mean. `vol_percentile` ranks a 20-bar realised vol that includes r_t.
  - The mask at t then selects the return of bar t, which accrues from close t−1 to close t. The label is only "known at t" after the return it classifies has happened.
- **Repro (p04).** Buy-and-hold on a driftless random walk, 200 seeds × 2,520 bars:

  | Regime | Shipped labels (annualised Sharpe) | Labels known at t−1 |
  |---|---|---|
  | bull | **+1.06** | −0.03 |
  | bear | **−0.89** | +0.17 |

- **Repro (p19).** Momentum on planted data, 10 seeds:
  - With the shipped labels, high-vol Sharpe is 0.6–1.1 lower and low-vol 0.6–1.8 higher.
  - Seed 4 is **WARN** with the shipped labels (high-vol −0.55 < −0.5) and **PASS** with lagged labels.
- **Impact.** The WARN rule (`certify.py:248-250`) and LIVE's PASS requirement consume these numbers. A long-biased book gets spurious WARNs. A book that is short in bear markets gets real regime weakness masked, which can turn a WARN into a PASS.
- **Fix.** Label the return of bar t with the regime known at t−1 (shift every mask by one bar). Add a test that buy-and-hold on a random walk has a regime Sharpe of about 0 in every bucket.

### Majors

**R3q-04 (major). Radar signals passed to the engine never reach RadarOverlay's decisions, `on_radar` mutates the strategy across runs, and certification cannot include radar.**
- **Where:**
  - `quant/backtest/engine.py:230` runs `strategy.prepare` once before the loop. That is where the overlay aligns its signals into `radar_dir`/`radar_conv`.
  - `:247-254` then delivers each signal to `on_radar`, which only appends it to `self.signals` (`strategies/radar_overlay.py:73-76`). The features the decisions read (`:99-103,118`) never change.
  - The docstring "it takes effect from the next decision" is false.
- **Repro (p02).** 74 opposing signals at conviction 0.95:
  - `engine.run(RadarOverlay(base), bars, mode="event", radar=sigs)` gives equity identical to no radar (39 fills in both).
  - The same signals passed to the constructor give 174 fills.
- **Repro (p02b).** The same instance, run twice on the same inputs, ends at equity 93,147 and then 80,846. The signals remembered from run 1 take effect through `prepare` in run 2, and `len(s.signals)` grows from 74 to 148.
- **Certification gap.** `run_grid` and `certify` build strategies from `(id, params)` only. So `certify("radar_overlay", …)` certifies the base strategy with no radar (gate = base, tilt = 0.5 × base), and stores the PASS under the overlay's key. Signals can only be smuggled in as a `params` entry, which pollutes the trial and certification hashes.
- **Test gap.** `test_radar_signals_reach_the_event_path_whatever_the_resolution` only checks that `on_radar` is called.
- **Fix:**
  - Make the radar features a function of the signals delivered so far. For example, `rule` reads the overlay's own per-run buffer filtered to `known_at <= ctx.ts`.
  - Keep per-run state out of the constructor list.
  - Add an engine-level test that `radar=` changes decisions.
  - Give `run_grid`/`certify` a radar-history input, or refuse to certify `RadarAware` strategies without one.

**R3q-05 (major). The look-ahead audit (VR-1 in CI and the CLI) has blind spots.**
- **Where:**
  - `quant/audit/lookahead.py:217` fixes the lowest cut at bar 260 (`default_cuts(len(data), 260, …)`).
  - `:219` audits default parameters only.
  - `perturb_after` (`:60-89`) changes bar columns only, so signal streams are never perturbed.
- **Repro (p03):**
  - **(a)** A strategy normalising by the mean of the first 250 closes, so bars 0–249 read up to bar 249. `audit_all` passes (cuts `[260, 432, …, 898]`); a cut at 100 finds it. Certification's own audit starts at the warm-up and would catch this case, but the CI gate does not.
  - **(b)** A RadarOverlay variant that aligns each bar to the *next* signal (`side="right"` without the −1), fed signals that know the next bar's direction. `audit_strategy` gives 0 findings and `audit_all` passes. Nothing in VR-1 can detect a radar-alignment off-by-one; only one unit test guards it.
  - **(c)** A leak that exists only for `centred=True`. `audit_all` (defaults only) passes; with that parameter there are 37 findings.
- **Fix:**
  - Start cuts at max(warm-up, 1), or always include a few early cuts.
  - For `RadarAware` strategies, perturb a seeded synthetic signal history after the cut: drop, delay or flip signals whose `known_at > ts[t]`, and inject new ones.
  - Audit each built-in with its defaults and with the ST3 `CHANGES` values.

**R3q-06 (major). Protective exits can fill at prices the bar never traded.**
- **Where:**
  - `quant/backtest/engine.py:413-416` keeps the old `protect[k]` when a signal fill flips the position without new levels; only `qty == 0` clears it.
  - `quant/backtest/fills.py:50-64` returns the level itself whenever the bar's range reaches it. It never checks that the level is on the right side of the price, or inside `[low, high]`.
- **Repro (p06).** Flat bars at 100. A long with stop 95 and target 110 flips short at bar 4 with no levels. The short inherits stop 95 and is "stopped" at **95**, on a bar whose whole range is 100.
- **Repro (p06b).** A long entered at 100 with `stop_loss=120` exits at **120** on a bar that only traded at 100. Equity goes from 100,000 to 120,000 at zero cost.
- **Exposure.** No built-in sets levels today, but `StrategyIntent` allows them and radar `levels` are an obvious future source.
- **Fix:**
  - Clear or replace `protect[k]` whenever a signal fill changes the position's sign.
  - At entry, require a long's stop below and target above the fill (mirrored for shorts), or treat a level that is already through as an immediate exit at the fill price.
  - Fill intrabar only when `low ≤ level ≤ high`.
  - Add tests for both cases.

**R3q-07 (major). The P3-04 benchmark gate fails: the "unit-safe" ns conversions overflow after 2262.**
- **Where.** `quant/backtest/engine.py:315` (`index.as_unit("ns").asi8`). The same pattern is at `engine.py:237`, `metrics.py:26` and `radar_overlay.py:87`.
- **Repro.** `uv run --offline pytest tests/quant/test_throughput.py -q -m slow` fails with `OutOfBoundsDatetime: Out of bounds nanosecond timestamp: 2262-04-14 21:00:00`.
  - `gbm(300_000)` starts in 2015, and its business-day index ends on 3164-12-03. pandas 3's default µs unit can represent that; ns cannot.
  - The P3-04 `verification_command` exits 1.
- **Speed is fine.** On an in-range hourly index the vectorised path runs at ~350k bars/s and the event path at ~80k bars/s (p13).
- **Fix.**
  - Use unit-agnostic arithmetic, e.g. `days = ((index - index[0]) / pd.Timedelta(days=1)).to_numpy()` plus an offset.
  - Compare radar times in the index's own unit: convert the signal times with `as_unit(index.unit)`, or use `DatetimeIndex.searchsorted`.

**R3q-08 (major). Certification keys and trial identity hash the caller's override dict, not the parameter set.**
- **Where:**
  - `quant/audit/certify.py:103-104,341` and `quant/runner.py:89` hash the raw dict through `params_hash` (`quant/audit/trials.py:47-50`).
  - Every strategy's `version` is the base class's `"1"` (`strategies/base.py:247`), and nothing ties it to the code.
- **Repro (p10):**
  - `{}`, `{"feature": "signal"}`, the full explicit dict and `{"feature": "signal", "threshold": 0}` are one strategy with identical returns, but they count as **4** trials. That over-count is harmless for DSR.
  - A certification saved for `{"feature": "signal"}` is **not found** by `latest()` when queried with the full validated parameters.
  - The dangerous direction: if a default changes without a version bump, the PASS stored under the partial dict silently covers parameters that were never certified.
  - SPEC §4.8 calls for "the latest verdict per (strategy, version, parameter hash)", which this key does not deliver.
- **Fix:**
  - Hash `strategy.params.model_dump(mode="json")` (canonical, defaults included) for trials, the report and the store.
  - Tie `version` to a hash of the strategy's source, or fail CI when the code changes without a version bump.

### Minors

**R3q-09 (minor). `perturb_after` crashes on integer columns, so `certify` crashes on integer volume.**
- `lookahead.py:69,86`: under pandas 3, assigning floats into an int64 column raises `TypeError: Invalid value …`.
- p09/p09b: `certify("momentum", gbm-with-int64-volume)` and `certify("momentum", regime_switching(...))` both raise.
- Vendor volume (yfinance) is int64. This fails closed, but certification cannot run on such data.
- Fix: cast the numeric columns with `astype(float)` before perturbing.

**R3q-10 (minor). Calendar inference turns daily equity bars stamped at the data hub's `bar_end` into 24/7.**
- `metrics.py:30`: any weekend timestamp switches the calendar to "24/7".
- SPEC §4.3 stamps a daily bar's `bar_end` at the next local midnight in UTC, so a New York Friday session ends Saturday 04:00/05:00Z.
- p12: 365 periods per year instead of 252. Annualised Sharpe is inflated ×1.20, and so are the regime Sharpe and the reported OOS Sharpe.
- Latent: nothing yet builds engine frames from the data hub.
- Fix: count distinct weekdays (6 or more means 24/7), or take the calendar from the listing.

**R3q-11 (minor). Long/short allocations lose their net target.**
- `allocators/base.py:59-60` rescales long/short books so that gross equals the target. MinVariance (`shrinkage.py:34`) and MinCVaR (`cvar.py:34`) solve for net equal to the target.
- p16, on a hedgeable universe: MinVariance gives net 0.378 and gross 1.000; MinCVaR gives net 0.303.
- `test_long_short_and_bad_inputs` passes only because its data produce no short weights.
- Fix: define the target for long/short books (net, with a separate gross cap) and use it in every optimiser and in `cap_weights`. Test with a hedge.

**R3q-12 (minor). A held position's stop is skipped on any bar where a limit or stop resize fills.**
- `engine.py:417` sets `intrabar_ok[k]` from `order_type == "market"`, which overrides `held_before`.
- p18(1): a long of 0.5 has a stop at 95. A limit add fills at 99 and the bar's low is 80. No stop fill happens that bar or the next, and the position rides on.
- Fix: `intrabar_ok[k] = held_before[k] or (market and qty != 0)`.

**R3q-13 (minor). `certify(params=...)` certifies a different parameter set when the requested one fails.**
- `certify.py:189-193`.
- p18(2): `params={"feature": "no_such_column"}` with a grid returns a report for `{"feature": "signal"}`, verdict PASS.
- A caller that only reads `verdict` gets a PASS for parameters it never asked about.
- Fix: raise when the requested parameters failed to evaluate.

**R3q-14 (minor). The trial registry lets dataset searches go uncounted, and a crashed pool records nothing.**
- `trials.py:97-101` deduplicates by parameters only.
  - Evaluating one parameter set on 50 tickers or periods and certifying the best one is not deflated.
  - This conforms to the SPEC, which counts "parameter sets", but it is a real selection channel.
- `runner.py:97-103` records only after every future has returned.
  - A `BrokenProcessPool` (seen in p11 when that probe lacked a main guard) discards the completed evaluations unrecorded.
- Fix: record each result as it completes, or in a `finally`. Report the number of datasets per family and flag certification when it exceeds one.

**R3q-15 (minor). Radar overlay edge cases.**
- `radar_overlay.py:81`: when the frame has no `attrs["symbol"]`, every symbol's signals apply. That is the case for direct `target_positions` calls, `replay_targets`, `check_parity` and `audit_strategy` on a plain frame.
- `engine.py:187` writes `attrs["symbol"]` into the caller's own frames. One frame object passed under two symbols ends up labelled with the last one.
- `:94` measures staleness from `known_at`, the production time, so a late-processed signal looks fresher than its information.
- `known_at = max(as_of, ts_event)` only helps once the radar stamps `ts_event` at production. The rule and LLM synthesizers still set `ts_event = ctx.as_of` (Phase 2 R2b-01).
- Fix: require the symbol (raise when it is missing), copy frames before writing attrs, and measure age from `as_of`.

**R3q-16 (minor). Test gaps behind the findings above.**
- No test covers:
  - regime-label timing (R3q-03);
  - certify without a registry (several tests rely on `registry=None` silently);
  - engine radar delivery changing decisions (R3q-04);
  - flips with protective levels, or levels outside the bar (R3q-06);
  - long/short allocator targets (R3q-11);
  - the CPCV embargo (only purged k-fold asserts it);
  - `walk_forward(partial_last=True)`;
  - audit cuts below 260.
- The throughput test is red (R3q-07).

### Nits

- **N1.** BarContext's guard is advisory. `ctx._cols`, `ctx._features` and `ctx.history(n).base` reach every bar, and the built-ins read `ctx._features` (`ensemble.py:74`, `radar_overlay.py:115`). The audit is the real guard; say so in the docstring.
- **N2.** `certify.py:139`: `_sharpe(...) or -math.inf` maps an in-sample Sharpe of exactly 0.0 to −inf.
- **N3.** `strategies/__init__.py:31-35` does not check a plugin class's `id` against its entry-point name. A plugin registered as `x` can report `id == "momentum"` at runtime.
- **N4.** The CLI's `--cuts` help says "plus the first, middle and last", but the first cut is bar 260 (R3q-05a).
- **N5.** `planted_signal` sets each open to the previous close plus noise, so the whole predicted return accrues after the next open. That is the most favourable case for next-open fills. It is fine for the SPEC's premise, but document it.
  - At the shipped beta the net daily Sharpe is 0.139, against the SPEC's "about 0.12".
  - At beta 0.0016 (0.117) the panel still passes 20/20 (p07).
- **N6.** The sub-contexts drop `target` (Ensemble, `ensemble.py:75`) and `target` plus `position` (RadarOverlay, `radar_overlay.py:116`). Harmless for today's members.
- **N7.** When two intents for one symbol arrive in one bar, the last wins. The `prev_target` used when a limit expires is then the intermediate one (`engine.py:444-452`).
- **N8.** `run_grid` seeds by grid position, so a stochastic strategy's result for a parameter set depends on where it sits in the grid. This is documented, and harmless for today's deterministic strategies.

## Gates

| Command (`export UV_SYSTEM_CERTS=1; unset UV_NATIVE_TLS; uv run --offline …`) | Result |
|---|---|
| `pytest tests/quant -q` | **pass**: 138 passed, 1 skipped (torch LSTM test, `[ml]` absent), 1 deselected (slow), 52 s |
| `pytest tests/quant/test_throughput.py -q -m slow` | **FAIL**: `OutOfBoundsDatetime` at `engine.py:315` (R3q-07) |
| `ruff check .` | pass: "All checks passed!" |
| `ruff format --check .` | pass: 222 files already formatted |
| `mypy src` | pass: no issues in 127 source files |
| `lint-imports` | pass: 4 kept, 0 broken |
| `quantradar backtest audit --lookahead` | pass, exit 0: `passed: true`, 11 subjects, cuts `[260, 432, 456, 579, 586, 667, 803, 898]`, 0 findings, 0 errors. Clean, but blind to the leaks in R3q-05 |
| Ledger `verification_command`s P3-01..P3-13 | All exit 0 except **P3-04** (exit 1, the slow gate) |
| For context: `pytest -q --ignore=tests/quant` | pass: 721 passed, 38 xfailed, 5 xpassed |

## Probes (`/tmp/qr_review_p3r1/`)

| Probe | What it shows |
|---|---|
| p01_units | pandas 3.1.1 units: `Timestamp.value` is ns, `asi8` is µs on default indexes |
| p02_overlay_engine_radar | `radar=` through the engine changes nothing; constructor signals do; instance state grows (R3q-04) |
| p02b_overlay_rerun | Same instance and inputs, two runs, different equity (R3q-04) |
| p03_audit_blindspots | Early-window, radar off-by-one and non-default-parameter leaks pass `audit_all` (R3q-05) |
| p04_regime_samebar | Same-bar regime labels: buy-and-hold bull +1.06 / bear −0.89 on a random walk (R3q-03) |
| p05_costs | Near-free cost models pass the guard and certify PASS with no record (R3q-02) |
| p06_engine_stops | Stale stop after a flip fills at 95 on a 100-only bar; 600 randomised accounting runs clean (R3q-06) |
| p06b_stop_wrong_side | Long stop at 120 fills at 120 on a 100-only bar (R3q-06) |
| p07_vr2_panel | VR-2 panel and its variations: planted 20/20 PASS everywhere, random walk ≥ 19/20 FAIL |
| p07b_rw_rate | Random walk over 200 seeds: 197 FAIL, all on DSR |
| p08_parity | Engine-level event/vectorised parity for 11 configurations |
| p09_perturb_int, p09b_certify_int | Integer columns crash the audit and certify (R3q-09) |
| p10_params_key | Raw-dict hashing: 4 trials for one parameter set; lookup by full parameters misses (R3q-08) |
| p11_undercount, p11b_undercount_pass | Noise certifies PASS with `n_trials=1` after a 96-set search (R3q-01) |
| p12_calendar | `bar_end`-stamped daily bars infer 365 periods per year (R3q-10) |
| p13_throughput | ~350k bars/s vectorised and ~80k event on an in-range index; the benchmark index ends in 3164 (R3q-07) |
| p14_scaler_leak | The audit catches a global scaler inside the walk-forward |
| p15_engine_audit | Engine equity, cash and fills up to t are unchanged by future bars (0/144) |
| p16_alloc | Long/short net target lost; long-only caps and risk caps hold (R3q-11) |
| p17_determinism | 1 vs 4 workers identical for the sklearn forecasters |
| p18_misc | Held stop skipped on a limit-resize bar (R3q-12); requested params swapped silently (R3q-13) |
| p19_regime_verdicts | Shipped vs lagged regime labels: Sharpe shifts and a WARN↔PASS flip (R3q-03) |

VERDICT: CHANGES
