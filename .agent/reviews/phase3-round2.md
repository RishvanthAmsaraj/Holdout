# Phase 3 cold review, round 2

Scope: `src/quantradar/quant/**` (including the new `backtest/engine.py::impact_inputs` helper), `src/quantradar/app/cli_quant.py`, `src/quantradar/data_hub/synthetic.py`, `config/certification.yaml`, `tests/quant/**`, SPEC §4.3 (the `quant` block) and §4.8. Acceptance criteria: ledger tasks P3-01..P3-13. Round 1: `.agent/reviews/phase3-round1.md` (R3q-01..R3q-16, N1..N8).

**Method.**
- I read every file in scope and the round-1 report, then re-ran every round-1 repro against the current tree (copied or rebuilt from `/tmp/qr_review_p3r1/`) and probed the fixes for new defects. Every claim below comes from a probe or from running code, not from comments or tests.
- The probes are in `/tmp/qr_review_p3r2/`. Each imports `common.py`, which points `QR_DATA_DIR` at a scratch directory so that no default trial registry is written into the repository. They run with `uv run --offline python <probe>` from the repo root.
- I did not read `legacy/`, `.env*`, `secrets/`, `.claude/**`, `tests/_netguard.py` or `tools/pytest-qr-netguard/**`. I modified no repository file except this report. Running the gates refreshes `.hypothesis/`, `__pycache__/` and the mypy cache.

**Tree changes during the review.**
- The review started at 00:56Z. One in-scope file changed: `quant/backtest/engine.py` at 01:05:29Z. That change factored the impact inputs into `impact_inputs()`; every other in-scope file kept its 00:56Z sha256 until 06:37Z.
- `SPEC.md` changed at 06:38Z. Its §4.3 `quant` block (lines 664-707) and §4.8 (lines 866-895) read the same as when I first read them, so the change is in other sections.
- The session was interrupted between about 01:10Z and 06:22Z (the machine restarted), and I resumed at 06:22Z. The rest of the tree (execution/**, Phase 4 tests) changed concurrently and is out of scope.
- The full `pytest tests/quant -q` gate ran once, at 00:58Z, before the refactor. I re-verified the engine after the refactor in three ways:
  - P3-04's verification command, slow benchmark included;
  - probe n04: `impact_inputs` is bit-identical to the pre-refactor inline formula and causal, engine causality holds (0/96), and engine parity holds;
  - probe r06: the protective-exit and accounting stress test.

## Summary

**Verdict: CHANGES.** 0 blockers, 4 majors, 5 minors, 4 nits.

**Round 1.** 20 of the 24 round-1 items are fixed, including two of the three blockers (R3q-02, R3q-03). R3q-01 is fixed as reported: the runner and certify now count the search. Four items are only partly fixed:
- R3q-01: noise still certifies PASS through another door (R3r2-01).
- R3q-04: the radar refusal it added is shallow (R3r2-03).
- R3q-05: the radar part of VR-1 is probabilistic (R3r2-04).
- R3q-08: composite strategies are under-identified (R3r2-02), and the fingerprint has gaps (R3r2-09).

**What now holds, confirmed by probes:**
- **Radar reaches decisions.** Signals passed through `engine.run(radar=...)` change RadarOverlay's decisions: 174 fills against 39 without radar, and the same equity as a constructor history.
- **Reruns repeat.** Running the same instance twice gives identical equity.
- **Event/vectorised parity holds at the engine level with radar**, with equal fills and zero equity difference. Cases: gate, tilt, the parameter variant, an ensemble holding an overlay, and an overlay over an overlay, each on one and two symbols, with mixed directions, convictions, stale inputs and late production (r04).
- **No signal is ever delivered before `known_at`.** I checked 270 signals placed at ±1 µs around sub-microsecond bar stamps, on ns, µs, ms and s indexes, naive, UTC and New York. The engine, `replay_targets` and the overlay's history alignment all deliver 0 signals early (n01).
- **Protective exits are fixed.** The round-1 repros now fill only at prices their bars traded. Over 600 randomised event runs (two assets; market, limit and stop entries; levels on either side of the price; flips; two intents per bar; three cost models; shorts on and off; liquidation on and off), r06 found:
  - 0 `AccountingError`;
  - 0 fills outside the bar's [low, high];
  - 0 mismatches against an independent cash and equity reconciliation from the fill log.
- **The engine is causal**, `impact_inputs` included: 0 of 96 perturbation checks moved equity, cash or fills at or before the cut. Parity without radar holds for 8 configurations, and reruns are identical (n04).
- **Trials are counted on the runner path.** `run_grid` without a registry argument now counts: the round-1 p11b search gives FAIL with `n_trials=96` and DSR 0.407 (r01a).
- **The registry is safe across processes.** Two concurrent writer processes and a reader lose no rows (300 of 300). A real spawn pool killed by a worker still records every evaluation that completed (r14).
- **Costs and regimes are fixed.** A 1e-12 bp model FAILs with `costs_below_default`, and the full model is recorded (r02). The regime breakdown is lagged: buy-and-hold on a random walk scores bull −0.03 and bear +0.17, against +1.06 and −0.89 with same-bar labels (r03).
- **Allocators keep the net target.** Long/short books keep net = target under the gross cap and per-asset caps. Long-only risk caps hold (r11).
- **The throughput gate is green.** The benchmark runs at 340k bars/s vectorised and 71k bars/s on the event path, on the benchmark's own 2015–3164 index (r07).

**Majors:**
- **R3r2-01.** Noise still certifies **PASS** with `n_trials=1` when the parameter search goes through `BacktestEngine.run` (or `quantradar backtest run`), or runs from another working directory.
- **R3r2-02.** A composite's identity drops its members' parameters, so `CertificationStore.latest_for` returns the default composite's PASS for a configuration that was never certified.
- **R3r2-03.** The radar refusal checks only the first grid entry and only that `radar=` is non-empty. `certify("radar_overlay", frame, radar=<signals for another symbol>)` certifies the base strategy: **PASS**.
- **R3r2-04.** VR-1's radar perturbation is random and sparse. The CI gate's exact call passes a RadarOverlay that is one bar early, and certification's audit catches it 4/10 on a sparse history.

## Round-1 items

| Id | Status | Evidence |
|---|---|---|
| R3q-01 trial under-count | **partly fixed** | The runner and certify default to `TrialRegistry.default()`. r01a (round-1 p11b): FAIL, `n_trials=96`, DSR 0.407. The same search through the engine, or from another cwd, still gives PASS with `n_trials=1`, DSR 0.989 (r01b/c) → **R3r2-01** |
| R3q-02 cost bypass | fixed | r02: free trading is refused. A 1e-12 bp model FAILs (`costs_below_default`, all five cheaper fields named), and `rep.costs == model.model_dump()`. Residue → R3r2-05 |
| R3q-03 same-bar regime labels | fixed | `regimes.py:29-35` shifts every mask one bar. r03 over 200 seeds: shipped bull −0.025 / bear +0.168 / high-vol +0.073 / low-vol +0.071; same-bar labels +1.061 / −0.886. Bar 0 is unlabelled |
| R3q-04 radar never reaches the overlay; state across runs | **partly fixed** | r04: 174 fills with `radar=` against 39 without, equal to the constructor history; reruns and post-radar runs repeat; parity everywhere. The certification refusal it introduced is bypassable → **R3r2-03** |
| R3q-05 audit blind spots | **partly fixed** | r05: (a) early-window leak caught (cuts start at 1, 10, 100; 22 findings). (c) variant-only leak caught (`param_leak[variant]`). (b) The round-1 p03(b) radar leak, with its oracle history held by the instance, still passes `audit_all`. A one-bar-early overlay passes the CI configuration (n02b) → **R3r2-04** |
| R3q-06 exits at prices never traded | fixed | r06: round-1 p06 fills only at 100, with no stop at 95; p06b exits at 100 with equity 100,000. 600 randomised runs: 0 fills outside [low, high] |
| R3q-07 ns overflow after 2262 | fixed | The slow gate passes. r07: index 2015→3164 (unit µs), 340k bars/s. n01: every unit from s to ns works |
| R3q-08 raw-dict hashing; constant version | **partly fixed** | r08: four spellings make one trial; lookup by full parameters finds the row; the version is `1+<hash>` and a bare `"1"` misses. Composites → **R3r2-02**; fingerprint scope → R3r2-09 |
| R3q-09 integer columns | fixed | Probe `r09_r10_r13_r15`: `perturb_after` works on int columns. `certify` runs on int64 volume and on `regime_switching` (lookahead passed) |
| R3q-10 calendar for `bar_end` daily bars | fixed | Probe `r09_r10_r13_r15`: New York and Tokyo `bar_end` daily → 252; 24/7 daily → 365; hourly → 8760; equity hourly (7 bars a day) → 1764 |
| R3q-11 long/short net target | fixed | r11 (round-1 p16): MinVariance net 1.0000 (B −0.823), MinCVaR net 1.0000 (B −1.151). Gross caps hold |
| R3q-12 held stop skipped on a resize bar | fixed | r06 (round-1 p18(1)): limit add at 99, then `stop_loss` at 95 on the same bar |
| R3q-13 requested parameters swapped | fixed | Probe `r09_r10_r13_r15`: `ValueError: the requested parameters {...'no_such_column'...} could not be evaluated` |
| R3q-14 dataset searches; crashed pool | fixed | `datasets()` with WARN when it exceeds one (test). r14: counts survive concurrent processes, and a real broken pool records the 3 completed sets. Nit N1 |
| R3q-15 overlay edges | fixed (Phase-3 part) | Probe `r09_r10_r13_r15`: an unlabelled frame with a history is refused; caller frames keep `attrs == {}`; a stale-input signal is ignored, a fresh one applied. Out of scope and unchanged: the Phase-2 synthesizers still stamp `ts_event=ctx.as_of` (`radar/synthesizer/rules.py:158`, `llm.py:189`) |
| R3q-16 test gaps | fixed | `tests/quant/test_review_phase3_round1.py` covers every listed gap; the throughput test is green. The new findings have no tests |
| N1 advisory guard | fixed | Documented, `base.py:258-260` |
| N2 Sharpe 0 → −inf | fixed | `_or_floor`, with a test |
| N3 plugin id | fixed | `strategies/__init__.py:32-46` skips mismatched or built-in ids, with a test |
| N4 `--cuts` help | fixed | The help text matches `default_cuts`; the CLI cuts are `[1, 10, 100, …]` |
| N5 planted premise | fixed | Documented in `synthetic.py` |
| N6 sub-contexts drop target | fixed | `_base_ctx` and `_member_ctx` pass position, target, regime and radar |
| N7 intermediate `prev_target` | fixed | `standing = list(target)`, with a test |
| N8 seed by grid position | fixed | `task_seed(seed, params)`, with a test |

## Acceptance criteria

| Task | Criterion | Status | Evidence |
|---|---|---|---|
| P3-01 | Strategy Protocol (id, version, params, warmup, on_bar, optional on_radar) → `StrategyIntent` | met | `base.py:341-378`; gate 18 passed |
| P3-01 | BarContext sliced at t; access beyond t raises | met | `base.py:252-338`. The guard is advisory and documented as such. The `radar` field is never populated (R3r2-08) |
| P3-01 | Vectorised path with a parity harness | met | `check_parity` with radar; engine parity in r04 and n04 |
| P3-02 | Legacy entry bars; ST1; ST2/ST3 | met | Gate: 33 passed |
| P3-02 | radar_overlay consumes a signal only when it is known at t | met | n01: 0 early deliveries in 1,620 checks (270 signals × 6 index flavours) on each path. Certification can still run it radar-blind (R3r2-03) |
| P3-03 | Causal indicators; RSI 100; single Wilder ADX | met | Gate: 5 passed |
| P3-04 | numpy loop, next-open fills, intrabar stop/limit with gap rules | met | r06; round-1 R3q-06 and R3q-12 repros fixed. Inconsistent OHLC is not validated (N3) |
| P3-04 | Multi-asset accounting; calendar-aware annualisation | met | r06; probe `r09_r10_r13_r15` |
| P3-04 | Σ trade P&L = Δ equity = Δ cash | met | r06: 600 runs, 0 errors, 0 reconciliation mismatches |
| P3-04 | ≥ 100k bars/s | met | Slow gate passes; 340k bars/s (r07) |
| P3-05 | Commission, spread, slippage, impact, borrow, funding | met | `costs.py`; gate 9 passed |
| P3-05 | Non-zero defaults; all-zero refused without override; the certification records it | met | r02 #1-2. Cheaper-than-default fails. Asset class and `impact_window` residue: R3r2-05 |
| P3-05 | Same CostModel in SimulatedPaperBroker | pending (Phase 4) | `impact_inputs` is documented as shared; the broker side was not reviewed |
| P3-06 | Perturb/shuffle/NaN after random cuts leaves everything bit-identical, every strategy and pipeline | **partly** | Bars: met (cuts from bar 1; defaults and variants; int columns). Radar inputs: the perturbation is random and misses a one-bar-early alignment in the CI configuration (R3r2-04) |
| P3-06 | Leaky fixture caught; CLI | met | Gate 7 passed; CLI exit 0 with 0 findings |
| P3-07 | Fold-local scalers, purged walk-forward, QP7 | met | Gate: 5 passed, 1 skipped (torch absent) |
| P3-08 | Causal regimes in the audit; attribution and hypothesis | met | Gate 10 passed; r03 |
| P3-09 | WF, purged K-fold, CPCV; overlap, embargo and path tests | met | Gate 8 passed; CPCV embargo and `partial_last` are now tested |
| P3-10 | PSR, DSR (trial count from the registry), PBO, MinTRL | **partly** | The registry is always used, but evaluations outside the runner are not counted (R3r2-01). PBO is silently absent with one candidate (R3r2-06) |
| P3-10 | Known-value tests; edge cases | met | Gate: 7 passed |
| P3-11 | PASS/WARN/FAIL per the YAML; thresholds, trial count, flags | **partly** | The trial count can still be understated (R3r2-01). Radar strategies can be certified radar-blind (R3r2-03). The data certified is not recorded (R3r2-07) |
| P3-11 | Regime breakdown; tearsheet JSON/HTML | met | r03; gate |
| P3-11 | Survivorship caps at WARN | met | Gate |
| P3-11 | VR-2: random walk FAIL ≥ 19/20, planted PASS ≥ 19/20 | met | `test_vr2_seed_panel` passed in both runs |
| P3-12 | Allocators; finite weights at target; caps; long-only; HRP worked example | met | r11; gate 10 passed. An under-target book when caps cannot hold is documented |
| P3-13 | Deterministic seeds; 1 vs N workers | met | Gate 4 passed |
| P3-13 | The registry records every evaluated parameter set | met (runner) | r14. A pool-killing set is not recorded (N1); evaluations outside the runner are not counted (R3r2-01) |

## Findings

### Blockers

None.

### Majors

**R3r2-01 (major). Trials evaluated outside the runner are never counted, and the default registry path is relative to the cwd.**
- **Where:**
  - `quant/backtest/engine.py:205-231` and `app/cli_quant.py:83` evaluate parameter sets and record nothing.
  - `quant/audit/trials.py:128-133`: `TrialRegistry.default()` builds `Path(load_settings().data_dir) / "research/trials.db"`, and `data_dir` defaults to the relative path `data`.
  - `quant/audit/certify.py:250`: `n_trials = reg.count(...)`.
  - `quant/audit/certify.py:334`: `trial_registry=str(reg.path)`, which is relative.
- **Repro (r01).** Round-1 p11b: driftless GBM (seed 1, 2,520 bars) and a 96-set momentum grid. The best set is `{'lookback': 70, 'threshold': 0.0}` with annualised Sharpe 0.72.
  - (a) `run_grid` then `certify`: **FAIL**, `n_trials=96`, DSR 0.407. Fixed.
  - (b) The same 96 sets through `BacktestEngine().run(...)`, then `certify("momentum", data, params=best)`: **PASS**, `n_trials=1`, DSR 0.989, `pbo=None`, `reasons=[]`. These are exactly round-1's numbers.
  - (c) `run_grid` with the cwd in one directory, then `certify` with the cwd in another: **PASS**, `n_trials=1`. The report says `trial_registry="data/research/trials.db"`.
- **Impact:**
  - The round-1 blocker's outcome, pure noise certified PASS, is still reachable. It takes the backtest API that every notebook and `quantradar backtest run` use, or simply running research and certification from two directories.
  - The report's registry path does not say which file was read.
  - SPEC §4.8 says "every parameter set ever evaluated ... counts as a trial" and §4.3 says "never under-counted".
- **Fix:**
  - Record every `BacktestEngine.run` evaluation (strategy id, canonical params, data fingerprint) in the default registry, or have `certify` FAIL or WARN when the registry holds no earlier evaluation of the family.
  - Resolve the default registry to an absolute, cwd-independent path and record that path.
  - Add a test that a search through the engine is counted.

**R3r2-02 (major). A composite's identity drops its members' parameters, so a store lookup can match the wrong row.**
- **Where:**
  - `strategies/radar_overlay.py:79-80`: `overrides["base"] = base_strategy.id`.
  - `strategies/ensemble.py:62-63`: `overrides["members"] = tuple(m.id ...)`.
  - `strategies/base.py:405-409`: `version` is code plus the members' versions, with no parameters.
  - `audit/certify.py:417-419`: `latest_for`.
- **Repro (r08 #2).** I saved PASS rows for the default `radar_overlay(base=momentum)` and the default `ensemble`, then looked up composites built over other members:
  - `RadarOverlay(base_strategy=momentum(lookback=200, threshold=0.3))`;
  - `Ensemble(member_strategies=[momentum(lookback=5, threshold=0), mean_reversion(oversold=45, overbought=55), trend_following(fast=5, slow=10)])`.

  In both cases the params and the version equal the defaults', but the behaviour differs (110 vs 22 fills; 84 vs 90), and `store.latest_for(custom)` returns **PASS**.
- **Impact:**
  - A configuration that was never certified passes the LIVE lookup. The constructors advertise this way of building composites, and the tests use it (e.g. `RadarOverlay(base_strategy=build_strategy("momentum", threshold=0.0))`).
  - The trial registry cannot tell such configurations apart either.
- **Fix:**
  - Carry the members' canonical parameters in the composite's params (e.g. `base_params`, `member_params`), or fold a hash of them into `version` and the key.
  - Alternatively, make `latest_for` refuse composites whose members differ from `build_strategy(id)` defaults.
  - Add a test.

**R3r2-03 (major). The radar refusal is shallow: radar-reading strategies can be evaluated and certified radar-blind.**
- **Where:**
  - `quant/runner.py:123-128` checks `valid[0]` only, and only that `radar` is non-empty.
  - `backtest/engine.py:172` labels an unlabelled frame `"ASSET"`. So the overlay's unlabelled-frame refusal (`radar_overlay.py:133-140`) never fires on the engine, runner or certify path.
  - `audit/certify.py:279-280` audits with `own == []`.
- **Repro (n03, n03b):**
  - `run_grid("ensemble", [{"members": ["momentum"], "vote": "any"}, {"members": ["radar_overlay"], "vote": "any"}], data)` runs both entries without radar. The radar-member ensemble returns exactly what momentum alone returns.
  - `certify("ensemble", grid=[plain], params=<radar member>)` returns a verdict instead of refusing (FAIL, on PBO).
  - `certify("radar_overlay", planted_signal(1000, seed=4), params={"base": "feature_sign"}, radar=<190 signals for "ZZZ">)` gives **PASS**, with look-ahead "passed" and returns identical to `feature_sign` alone. A plain frame plus signals for its real ticker (say "AAPL") behaves the same way, because the frame is labelled "ASSET".
- **Impact.** This is R3q-04's certification gap again: the base strategy's PASS is stored under the overlay's (or the ensemble's) key, and LIVE then runs it with radar.
- **Fix:**
  - Check every valid grid entry, or refuse grids that mix radar readers and non-readers.
  - Require `radar=` to hold signals for every symbol in the data, and record per-symbol signal counts in the report.
  - Refuse or FAIL when a radar reader received no signal during evaluation.
  - Test both doors.

**R3r2-04 (major). The look-ahead audit's radar check is probabilistic and misses a one-bar-early alignment in the CI configuration.**
- **Where:**
  - `audit/lookahead.py:140-153`: the synthetic history has one signal per 7 bars.
  - `:169-197`: per signal after the cut, 30% are dropped, 35% flipped and 35% delayed. The injected signals are spread over the whole remaining sample, so few land just after the cut.
  - `:242-243`: signals the instance already holds are never perturbed.
  - The module docstring (`:13-17`) says a strategy "that aligns a signal one bar early ... is caught".
- **Repro (n02, n02b).** `leaky.NextBarOverlay` is a RadarOverlay that, on both paths, uses at bar t every signal known before bar t+1's stamp:
  - With the CLI's exact call (`audit_all` on `planted_signal(900, seed=0)`, `cuts=5`, `seed=0`): `passed=True`, 0 radar findings.
  - Over seeds 0-19 on daily and hourly bars, it is caught 16/20.
  - Certification's audit (`lookahead_cuts=2`) catches it 10/10 with a signal every 1 or 3 bars, 4/10 with one every 7 bars, and 7/10 with one every 20 bars.
  - r05(b): the round-1 p03(b) leak, whose oracle history is held by the instance, passes `audit_all`.
- **Impact:**
  - VR-1 cannot be relied on to stop the canonical radar off-by-one in a plugin or a regression.
  - Certification's protection depends on the density of the history and on the seed.
- **Fix.** Make the check deterministic at every cut:
  - inject signals produced at `bars[t] + 1µs` and just before `bars[t+1]`, with fresh `as_of` and conviction 1.0, in both directions;
  - flip every signal known in (`bars[t]`, `bars[t+1]`];
  - perturb histories held by the instance, or refuse them.

  Test that the CI configuration catches NextBarOverlay.

### Minors

**R3r2-05 (minor). Certification takes the caller's word for the asset class, and `impact_window` is never compared.**
- **Where:**
  - `audit/certify.py:190,209-210,241-245`: `asset_class` defaults to equity.
  - `backtest/costs.py:31-40,73-75`: `cheaper_than` covers neither the asset class nor `impact_window`.
- **Repro (r02):**
  - #3: 24/7 daily bars (the engine infers 365 periods a year) certified with the default asset class pay equity costs: 180,960, against 384,615 as crypto (2.1×). No flag is raised.
  - #4: `impact_window=2` charges 31,387 of impact against 38,178 at the default (−18%), and `cheaper_than` returns `[]`.
- **Fix:**
  - FAIL or WARN when the inferred calendar is 24/7 and the class is equity, or require an explicit asset class.
  - Pin `impact_window` to the default, or compare realised cost totals.

**R3r2-06 (minor). PBO and the selection check degrade silently when certify evaluates one parameter set.**
- **Where.** `audit/certify.py:264-268,297-302`: PBO is `None` for a single column, and the CPCV "OOS Sharpe" then scores the strategy's own blocks with no selection.
- **Repro.** r01b: PASS with `pbo=None` and `reasons=[]`.
- **Fix.** Flag `pbo_not_computed` and WARN, or compute PBO over the family's recorded trials (store their returns).

**R3r2-07 (minor). Certification does not record what it certified.**
- **Where:**
  - `audit/certify.py:93-121,391-404`: the report and the store row have no data fingerprint, dataset label, symbols or date range.
  - The runner computes the data hash (`runner.py:132`), but certify drops it.
  - `trial_registry` is stored relative (r01c).
  - `latest()` ignores data and asset class.
- **Impact.** A PASS on synthetic `planted_signal` data is indistinguishable from one on the traded market.
- **Fix.** Record the data fingerprint and label, the symbols, the date range and the absolute registry path. Let the LIVE lookup filter by asset class.

**R3r2-08 (minor). `BarContext.radar` is documented but never populated.**
- **Where:**
  - `strategies/base.py:276,283` documents it as "the latest radar signal known at this bar".
  - `backtest/engine.py:284-294` and `base.py:481-484` never pass it.
- **Repro (n05 F).** 11 signals were delivered, and `ctx.radar` is `None` at every bar on both the engine path and `replay_targets`.
- **Impact.** A plugin that reads `ctx.radar` and has no `on_radar` is radar-blind, and `reads_radar` is False for it, so the runner and certify do not refuse it.
- **Fix.** Populate the field causally on both paths, or remove it.

**R3r2-09 (minor). The version fingerprint does not see a plugin's own dependencies.**
- **Where.** `strategies/base.py:149-175`: the roots are `quantradar.quant` plus the class's own top-level package. Third-party libraries (sklearn for `forecast_sign`) are not included either.
- **Repro (r08 #3).** A plugin `acme_strats` keeps its rule in `acme_rules.core`. Flipping the rule's sign leaves `Plug().version` unchanged.
- **Impact.** This is documented in SPEC §4.3, but a certification then outlives a behaviour change.
- **Fix:**
  - Include the plugin distribution's version and the versions of the key libraries in the fingerprint, or hash every non-stdlib module the strategy module imports transitively.
  - Otherwise, document that `revision` must be bumped.

### Nits

- **N1.**
  - A worker that kills the pool is not recorded: r14 records k = [0, 1, 2] when k = 3 died.
  - `runner.py:7-9` and SPEC §4.3 say trials are recorded "as each one completes", but recording happens once, in a `finally` (`runner.py:152-163`). A parent killed mid-grid records nothing. This is harmless, because its results are lost too.
- **N2.** Duplicate parameter sets reach PBO/CPCV:
  - `certify` deduplicates candidates by comparing raw grid dicts with the canonical requested set (`certify.py:213-215`);
  - `run_grid` evaluates canonical duplicates as separate columns: n05 P gives a (800, 2) returns matrix for one parameter set.

  The registry count is unaffected.
- **N3.** `as_universe` (`engine.py:168-196`) accepts bars whose open or close lie outside [low, high]. A market fill then lands outside the bar: n05 O fills at 120 on a bar whose range is [95, 105]. `MarketBarEvent` validates this; the engine does not.
- **N4.** `cap_weights` on a long/short book with per-asset caps (`allocators/base.py:87-108`) meets the net target by turning a hedge into a long: with raw weights [2, −1, 0.5] and cap 0.4, r11 moves B to +0.215. This is documented, but it removes the hedge silently, while the long-only branch stays under target.

## Gates

| Command (`export UV_SYSTEM_CERTS=1; unset UV_NATIVE_TLS; uv run --offline …`) | Result |
|---|---|
| `pytest tests/quant -q` | **pass**: 169 passed, 1 skipped (torch), 1 deselected (slow), 164.65 s. Ran 00:58–01:01Z, before the `impact_inputs` refactor; the engine was re-verified after it (P3-04, n04, r06) |
| `pytest tests/quant/test_throughput.py -q -m slow` | **pass**: 1 passed. r07 measures 340,272 bars/s vectorised on the 2015–3164 index |
| `ruff check .` | **exit 1**: 4 × E501, all in `tests/execution/helpers.py` (Phase 4 work in progress, modified 06:29Z, out of scope). The Phase 3 scope passes |
| `ruff format --check .` | **exit 1**: `tests/execution/helpers.py` would be reformatted (Phase 4). The Phase 3 scope reports 62 files already formatted |
| `mypy src` | pass: no issues in 140 source files |
| `lint-imports` | pass: 4 kept, 0 broken |
| `quantradar backtest audit --lookahead` | pass, exit 0: 18 subjects (7 strategies with defaults and variants, 3 feature pipelines, fold scaler), cuts `[1, 10, 100, 243, 277, 449, 460, 572, 764, 898]`, 0 findings, 0 errors. Blind to R3r2-04 |
| P3-01 `pytest tests/quant/test_strategy_base.py -q` | exit 0: 18 passed |
| P3-02 `pytest tests/quant/strategies -q` | exit 0: 33 passed |
| P3-03 `pytest tests/quant/test_indicators.py -q` | exit 0: 5 passed |
| P3-04 engine + accounting `&&` slow benchmark | exit 0: 15 passed, then 1 passed |
| P3-05 `pytest tests/quant/test_costs.py -q` | exit 0: 9 passed |
| P3-06 `pytest tests/quant/audit/test_lookahead.py -q` | exit 0: 7 passed |
| P3-07 `pytest tests/quant/ml -q` | exit 0: 5 passed, 1 skipped |
| P3-08 `pytest tests/quant/test_regime_explain.py -q` | exit 0: 10 passed |
| P3-09 `pytest tests/quant/audit/test_cv.py -q` | exit 0: 8 passed |
| P3-10 `pytest tests/quant/audit/test_stats.py -q` | exit 0: 7 passed |
| P3-11 `pytest tests/quant/audit/test_certification.py -q` | exit 0: 7 passed (VR-2 panel included), 47.7 s |
| P3-12 `pytest tests/quant/test_allocators.py -q` | exit 0: 10 passed |
| P3-13 `pytest tests/quant/test_runner.py -q` | exit 0: 4 passed |

## Probes (`/tmp/qr_review_p3r2/`)

| Probe | What it shows |
|---|---|
| `common.py`, `leaky.py` | Scratch `QR_DATA_DIR`, a signal helper and fresh registries; `NextBarOverlay` (one bar early on both paths) |
| `r01_undercount` | The runner path is counted (FAIL, 96 trials). An engine-path search or a cwd split certifies noise PASS with `n_trials=1` (R3r2-01) |
| `r02_costs` | A 1e-12 bp model FAILs and is recorded. 24/7 data at equity costs; `impact_window=2` cuts impact by 18% unflagged (R3r2-05) |
| `r03_regimes` | Lagged regime labels give no edge to buy-and-hold on a random walk (200 seeds) |
| `r04_radar_engine` | Engine `radar=` changes decisions; reruns repeat; parity in 10 radar configurations |
| `r05_audit_blindspots` | Round-1 p03: (a) and (c) caught; (b) with an instance-held oracle history still passes `audit_all` |
| `r06_protective` | Round-1 p06, p06b and p18(1) fixed; 600 randomised runs clean (no errors, no fills outside the bar, reconciliation exact) |
| `r07_throughput` | 340k bars/s vectorised and 71k bars/s event on the post-2262 index |
| `r08_identity` | Canonical params and code version work for plain strategies; composite wrong-row match (R3r2-02); fingerprint scope (R3r2-09) |
| `r09_r10_r13_r15` | Integer columns, `bar_end` calendars, requested-params error, overlay edges and staleness: fixed |
| `r11_alloc` | Long/short net target, gross caps, risk caps; adversarial raw weights (N4) |
| `r14_registry_race` | Concurrent SQLite writers lose nothing; a real broken pool records the completed sets (N1) |
| `n01_radar_units` | No early radar delivery on any index unit or zone, on any path |
| `n02_audit_radar_dateleak` (prints `n02_audit_radar_nextbar.out`), `n02b_nextbar_detection` | Detection rate of a one-bar-early radar leak by the CI gate and certification's audit (R3r2-04) |
| `n03_radar_refusal`, `n03b_radar_wrong_symbol` | The radar refusal is bypassed through grid order and through a history for another symbol, which certifies PASS (R3r2-03) |
| `n04_engine_causal_parity` | `impact_inputs` is bit-identical to the old formula and causal; engine causality 0/96; parity without radar |
| `n05_misc` | `ctx.radar` never set (R3r2-08); duplicate columns (N2); inconsistent OHLC accepted (N3) |
| `gates/`, `gate_pytest_quant.txt`, `run_gates.sh` | Gate logs |

VERDICT: CHANGES
