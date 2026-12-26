# Phase 3 cold review, round 3

Scope: `src/quantradar/quant/**`, `src/quantradar/app/cli_quant.py`, `tests/quant/**`, `config/certification.yaml`, SPEC §4.3 (the `quant` block) and §4.8. Round 2: `.agent/reviews/phase3-round2.md` (R3r2-01..R3r2-09, N1..N4).

**Method.**
- I read every in-scope file that changed after round 2 and the new and updated tests:
  - `strategies/base.py`, `radar_overlay.py`, `ensemble.py`;
  - `audit/certify.py`, `trials.py`, `lookahead.py`, `tearsheet.py`;
  - `runner.py`, `backtest/engine.py`, `costs.py`, `allocators/base.py`, `app/cli_quant.py`;
  - `tests/quant/test_review_phase3_round2.py` and the round-1 test file.
- I re-ran the round-2 repros (rebuilt from `/tmp/qr_review_p3r2/`), then tried to break each fix. Every claim below comes from a probe or from running code, not from comments or tests.
- The probes are in `/tmp/qr_review_p3r3/`. Each imports `common.py`, which points `QR_DATA_DIR` at an absolute scratch directory, so no registry is written into the repository. They run with `uv run --offline python <probe>` from the repo root.
- I did not read `legacy/`, `.env*`, `secrets/`, `.claude/**`, `tests/_netguard.py` or `tools/pytest-qr-netguard/**`. To see how a PASS is consumed, I read `execution/modes.py` (lines 75-215, at about 19:25Z) but did not review it.
- I modified no repository file except this report. Running the gates refreshes `.hypothesis/`, `__pycache__/` and the mypy cache.

**Tree changes during the review.**
- The review started at 19:22Z, when I took a sha256 snapshot of the 66 in-scope files (code, tests, config, SPEC.md, CLAUDE.md). At 01:37Z and again at 01:48Z every code, test and config file still matched it.
- `SPEC.md` changed at 19:36:44Z and 01:47:26Z. Its §4.3 `quant` block (now from line 667) and §4.8 (now from line 869) are textually identical to what I reviewed (lines 664 and 866 at the start), compared non-blank line by line. The edits are in other sections and shift these down three lines.
- `CLAUDE.md` changed at 01:47:03Z. The changes are safety notes (pseudo-terminal wrappers, `PYTHONPATH`, test packages) with nothing about the quant plane.
- The session was interrupted from about 19:45Z to 01:37Z (usage limit, then a machine restart). The probe processes that were running were lost and re-run. Only out-of-scope files changed in that window (execution/**, radar/**, tests/radar/**, `.agent/guardrail-proposals/**`).

## Summary

**Verdict: CHANGES.** 0 blockers, 1 major, 4 minors, 6 nits (one of them a cross-plane note).

**Round 2.** 6 of the 9 findings and all four nits are fixed; 3 are partly fixed:
- fixed: R3r2-02, R3r2-04, R3r2-05, R3r2-06 (as specified), R3r2-07, R3r2-08, N1-N4. R3r2-05's new calendar check misfires on intraday equity (R3r3-03). N2: `run_grid` still evaluates every duplicate (nit N-e).
- partly fixed:
  - R3r2-01: the exact round-2 repro now WARNs, but selected noise still certifies **PASS** through any two-candidate certification (R3r3-01).
  - R3r2-03: the reported doors are closed, but one signal per symbol is enough, even one that can never be delivered (R3r3-02).
  - R3r2-09: a library upgrade now changes the version. A helper package that is not an installed distribution still does not, and classes defined in a script or notebook contribute nothing (R3r3-04).

**What now holds, confirmed by probes:**
- **The runner path counts the search.** The round-1 p11b search through `run_grid`, then certify: FAIL, `n_trials=96`, DSR 0.407 (p01 a).
- **Composite identity.** A composite's parameters now carry its members' canonical parameters, also when nested (overlay → ensemble → overlay → momentum(200)):
  - `latest_for` misses the default composite's PASS for re-parameterised overlays and ensembles (p02 #1, #2).
  - Params and an instance that disagree are rewritten to the instance (p02 #3).
- **The radar refusal's round-2 doors are closed.** p03 1a-1c and 4a are all refused:
  - a mixed ensemble grid;
  - signals for another symbol;
  - a labelled frame with signals under `ASSET`;
  - a universe missing one symbol's signals.
- **The radar look-ahead audit is deterministic** (p04).
  - In the CI configuration (`strategy_factories` + `audit_all`, cuts=5) it catches a one-bar-early overlay on 20/20 seeds (round 2: 16/20, and not at seed 0). It also catches AsOf (`as_of` taken as the knowledge time) 5/5, two bars early 5/5 and half a bar early 5/5.
  - Certification's audit (`lookahead_cuts=2`, the certified history) catches NextBar, AsOf and TwoBars 3/3 at every density: a signal every bar, every 20 bars, or a single signal, on daily and hourly bars.
  - The honest overlay is flagged 0/18 times.
- **The cost and calendar checks fire.**
  - 24/7 daily bars certified as equity FAIL (`asset_class_mismatch`); as crypto they pass.
  - `impact_window` is pinned (p05).
- **A broken pool records every task.**
  - A real spawn pool broken by `os._exit` records 6/6 tasks on 2 workers and 40/40 on 4 and 8 workers, three runs each (p06).
  - The tasks it took down are recorded as errors (N1).
  - Two writer processes and a reader lose no rows (300/300).
- **The engine did not regress.** This round's `engine.py` changes (the OHLC-range check and the context without radar) left it intact:
  - `impact_inputs` is causal, and the engine is causal: 0 of 96 perturbation checks moved anything at or before the cut.
  - Event/vectorised parity holds in 8 configurations without radar, with reruns identical (p09).
  - With radar, the engine's `radar=` equals a constructor history (174 fills against 39 without), and parity holds in 10 configurations: gate, tilt, variant, an ensemble holding an overlay, and an overlay over an overlay, each on one and two symbols (p11).
  - 600 randomised protective-exit runs: 0 `AccountingError`, 0 fills outside the bar, 0 reconciliation mismatches (p10).
- **The nits hold.**
  - Canonical duplicates are one candidate and one returns column (N2).
  - Open or close outside [low, high] is refused (N3).
  - In 20,000 random long/short books, no hedge flips beyond floating-point dust (3.2e-16) and no weight exceeds its cap (N4, p06/p07).
  - `BarContext` has no `radar` slot (R3r2-08).

**Major:**
- **R3r3-01.** A parameter search through `BacktestEngine.run` (unrecorded by design) followed by `certify(..., grid=[best, {}])` certifies 96-set-selected noise **PASS**:
  - `n_trials=2`, DSR 0.961, PBO 0.008, no flags.
  - A throwaway registry, or an explicit `registry=TrialRegistry.default()` from another working directory, does the same.

## Round-2 items

| Id | Status | Evidence |
|---|---|---|
| R3r2-01 trials outside the runner; cwd-relative registry | **partly fixed** | Fixed: `backtest run` goes through `run_grid` and is recorded (test). `TrialRegistry.default()` is absolute; the report records the absolute path. p01 (b), the round-2 repro, is now WARN (`no_prior_search`, `pbo_not_computed`); p01 (c), a cwd split with a relative `QR_DATA_DIR`, is WARN (`registry_depends_on_cwd`). Not fixed: `no_prior_search` applies only to a single-candidate call, and `registry_depends_on_cwd` only to `registry=None`. Selected noise is PASS with `grid=[best, {}]` (b4), `grid=[best, junk]` (b3), after a search into a throwaway registry (d), and from another cwd with `registry=TrialRegistry.default()` passed explicitly (c2) → **R3r3-01** |
| R3r2-02 composite identity | fixed | p02 #1: the round-2 repro's custom overlay and ensemble now differ in params, and `latest_for(custom)` is None while `latest_for(default)` is PASS. #2: nested composites hash apart; the instance-built nesting equals the param-built canonical form. #3: disagreeing params are rewritten to the instance's |
| R3r2-03 shallow radar refusal | **partly fixed** | p03 1a-1c, 4a: every round-2 door is refused (mixed grid, `ZZZ` signals on an `ASSET` frame, `AAPL` frame with `ASSET` signals, a symbol missing in a universe). Certify reports `radar_signals` per symbol. Residual: one signal per symbol suffices, including one known exactly at the last bar, which is never delivered (0/900 bars differ from the base, identical final equity) → **R3r3-02** |
| R3r2-04 probabilistic radar audit | fixed | `perturb_radar_after` is deterministic (test). p04, CI configuration (`strategy_factories` + `audit_all`, cuts=5): NextBar 20/20 seeds; AsOf, TwoBars and HalfBar 5/5 each. Certification's audit (`lookahead_cuts=2`): NextBar, AsOf and TwoBars 3/3 at densities 1, 20 and a single signal, daily and hourly; the honest overlay 0/18. A held history is reported at any depth (test). A history held under another attribute name and read alone escapes (nit N-a, p12) |
| R3r2-05 asset class; `impact_window` | fixed (new defect) | p05 #1: 24/7 daily as equity → FAIL `asset_class_mismatch`; as crypto → no flag. #5: `impact_window=10` → `['impact_window']`. The check uses periods per year > 300, so intraday equity also FAILs as "24/7" → **R3r3-03** |
| R3r2-06 PBO silently absent | fixed as specified | `pbo_not_computed` + WARN on a single candidate (p01 b, b2). Bypassed by a two-candidate grid whose PBO says nothing about the selection that chose the best → part of **R3r3-01** |
| R3r2-07 what was certified | fixed | `data_hash` (= `data_fingerprint(data, radar)`), dataset, symbols, start/end and `radar_signals` are on the report and in the tearsheet (test). They are escaped: a `<script>` dataset label and `<b>`/`"><svg onload=…>` symbol names render inert (p12). Store migration 2 adds `asset_class` and `data_hash`; an old store migrates and its rows never match an asset-class lookup (test). The store path resolves to an absolute one (test). Cross-plane: see the note under Nits |
| R3r2-08 `BarContext.radar` | fixed | `radar` is gone from `__slots__` and the constructor (p06 #6). Radar reaches a strategy only through `on_radar`/`with_radar` |
| R3r2-09 fingerprint scope | **partly fixed** | Installed distributions imported by the strategy's modules now enter the hash (the test monkeypatches numpy's version). p02 #5: the round-2 repro (rule in sibling package `acme_rules`, on `sys.path` but not an installed distribution) still leaves `Plug().version` unchanged. p02 #4: a class defined in `__main__` contributes nothing → **R3r3-04** |
| N1 pool-killed tasks | fixed | p06 #2/#3: 6/6 recorded on 2 workers and 40/40 on 4 and 8 workers, three runs each. The tasks the failure took down (1-3 per run, the killer included) are recorded with no Sharpe. The round-1 test would fail on the round-2 code (5 of 6) |
| N2 duplicates | fixed (residue) | Certify dedupes candidates by canonical params (test). `returns_matrix` has one column per distinct set. p06 #4: a 4-entry grid, three of them spelling the defaults: 2 trials, 2 returns columns. But `run_grid` still evaluates and records all 4 entries, against §4.3's "evaluated once per grid" → nit N-e |
| N3 inconsistent OHLC | fixed | `as_universe` refuses open or close outside [low, high] (test); `high < low` is refused implicitly |
| N4 `_net_book` flips | fixed | p06 #5, p07: 20,000 random books (caps 0.3-2, `max_gross` none, 1, 1.5 or 3): 0 over cap. 146 sign "flips", all on the `max_gross == target` branch and all at most 3.2e-16 (dust, nit N-b). Under-target books when the no-flip rule leaves no room are documented |

## Findings

### Blockers

None.

### Majors

**R3r3-01 (major). Selected noise still certifies PASS: `no_prior_search` only covers a single-candidate call, and `registry_depends_on_cwd` only a call without a registry argument.**
- **Where:**
  - `quant/audit/certify.py:229`: `prior = reg.evaluations(strategy_id)` counts any earlier evaluation of the family, on any data.
  - `:258-261`: `no_prior_search` requires `len(candidates) == 1 and prior == 0`; `registry_depends_on_cwd` requires `registry is None`.
  - `:289-294`: PBO and the CPCV selection run over the caller's grid only.
  - SPEC §4.8's WARN row ("no search recorded before a single-set certification") encodes the same gap.
- **Repro (p01).** Driftless GBM (seed 1, 2,520 bars). The round-1 96-set momentum grid was searched with `BacktestEngine().run`, which is not a trial by design (§4.3). Best `{'lookback': 70, 'threshold': 0.0}`, annualised Sharpe 0.72.
  - (b) `certify(params=best)`: WARN (`no_prior_search`, `pbo_not_computed`). The round-2 repro is fixed.
  - (b4) `certify(grid=[best, {}])`, a natural "best against the default" call: **PASS**, `n_trials=2`, DSR 0.961, PBO 0.008, OOS Sharpe 0.66, flags `[]`.
  - (b3) `grid=[best, {"lookback": 20, "threshold": 10.0}]` (never trades): **PASS**, PBO 0.026.
  - (d) the search through `run_grid` into a throwaway registry, then certify with the default registry and two candidates: **PASS**.
  - (c2) a relative `QR_DATA_DIR`, the search from one cwd, certification from another passing `registry=TrialRegistry.default()`: **PASS**, flags `[]` (with `registry=None` the same call is WARN, (c)).
  - For contrast, the runner path (a): FAIL, `n_trials=96`, DSR 0.407.
- **Impact:**
  - The round-1 blocker's outcome, pure noise certified PASS and honoured by LIVE's `admit`, is reachable through the most natural certification call after a notebook search, the workflow §4.3 now explicitly allows.
  - A PBO computed over {best, default} says nothing about the 96-set selection, so R3r2-06's flag is bypassed by the same call.
- **Fix:**
  - Count the search where it happens: record `BacktestEngine.run` evaluations of registered strategies (id, canonical params, data fingerprint) in the default registry. Then the registry, not the caller, says how many sets were tried.
  - If engine runs stay unrecorded, make `no_prior_search` independent of the grid size. WARN unless the registry holds evaluations of the family on this data fingerprint that predate the call and are not its own candidates: tag certification-made evaluations and exclude them, so certifying twice does not clear it.
  - Compute PBO and the CPCV selection over the family's recorded trials on this data, or WARN when the grid is smaller than the registry's count for this data.
  - Raise `registry_depends_on_cwd` whenever the registry used is the default one and the data directory is relative, not only when `registry is None`.
  - Update the §4.8 WARN row.
  - Test that an engine search followed by `grid=[best, {}]` does not PASS.

### Minors

**R3r3-02 (minor). Radar coverage counts one signal, even one that is never delivered, so a radar reader can still be certified radar-blind.**
- **Where:**
  - `quant/runner.py:87-90`: `micros(known_at(s)) <= last` counts a signal known at the last bar's stamp. One signal per symbol suffices.
  - `backtest/engine.py:492-493`: no decision is taken at the last bar, so such a signal is never delivered.
- **Repro (p03, p03b).** `planted_signal(900, seed=4)`, `radar_overlay` over `feature_sign`:
  - one signal at bar 10: coverage `{ASSET: 1}`. The overlay's target differs from the base's on 1/900 bars, and `certify(grid=[{base: feature_sign}, {base: momentum}])` gives **PASS** with `radar_signals={ASSET: 1}` and no flag.
  - one signal known exactly at the last bar: coverage `{ASSET: 1}` and `run_grid` accepts it. The target differs on 0/900 bars, and the event-path final equity is identical to the base's: 340,053.42 with 104 fills each.
  - a universe with AAA dense and BBB's only signal at the last bar: coverage `{AAA: 174, BBB: 1}`, accepted.
- **Impact:**
  - R3r2-03's outcome, the base strategy's PASS filed under the radar reader's key, remains reachable through a history that barely overlaps the bars, such as a radar that has run for weeks against years of bars.
  - The last-bar case also contradicts §4.3 ("signals known before the last bar").
- **Fix:**
  - Count only signals delivered by the last decision bar (`known_at <= bars[-2]`).
  - Report the share of decision bars at which a fresh signal counts. WARN (`radar_sparse`) below a policy minimum and FAIL at zero, or restrict the certification window to the radar history's span.
  - Test the last-bar case.

**R3r3-03 (minor). The 24/7 check FAILs every intraday equity certification, with a false reason.**
- **Where:** `quant/audit/certify.py:276-277`: `calendar_24_7 = ppy_inferred > 300 and asset_class == EQUITY`. `periods_per_year` itself defines 24/7 by the number of weekdays (`backtest/metrics.py:31-33`).
- **Repro (p05):**
  - equity hourly bars (7 per session, Monday to Friday, 1,764 periods a year): **FAIL** "the bars trade every day of the week (24/7) but are certified as equity";
  - 30-minute bars (13 per session, 3,276 a year): the same.
  - The 24/7 daily case behaves as intended.
- **Impact:**
  - No intraday equity strategy can be certified as equity, and the stated reason is false. This is the fail-safe direction.
  - The workaround, certifying as crypto, files an equity strategy's PASS under asset class `crypto`.
- **Fix:** Test the weekday rule (`index.day_of_week.nunique() >= 6`) or the inferred calendar instead of the period count, and add an hourly-equity test.

**R3r3-04 (minor). The code fingerprint is blind to classes without a findable source module and to helper packages that are not installed distributions.**
- **Where:**
  - `quant/strategies/base.py:125-133`: `_source` returns None when `find_spec` raises or has no `.py` origin, as for `__main__` in a script or a notebook.
  - `:176-181,189`: such modules are hashed as `""` and dropped.
  - `:200-212`: only installed distributions are versioned.
- **Repro (p02):**
  - #4: `class LibraryMomentum(Momentum)` is defined in a script with its rule inverted, and inherits `id="momentum"`. Its version equals `Momentum().version`, and its final equity is 73,360 against 98,025, yet `store.latest_for(evil)` returns Momentum's **PASS**. An `Ensemble` holding it has the default ensemble's version, and its lookup is PASS as well.
  - #5: the round-2 R3r2-09 repro. A rule kept in `acme_rules`, on `sys.path` but not installed, is flipped, and `Plug().version` is unchanged. An editable install edited in place is invisible the same way: only its version string is hashed.
- **Impact:**
  - A strategy subclassed in a script inherits the parent's id and version, so the Python API's `admit` would accept it under the parent's PASS.
  - §4.3's "a code change ... is a new version" does not hold for these layouts.
- **Fix:**
  - Fail closed. When a module in the MRO has no readable source, hash `inspect.getsource(cls)` (which works for scripts and IPython cells), or make the version unmatchable.
  - Hash the source of imported non-stdlib modules that no distribution provides or that are installed editable.

**R3r3-05 (minor). The honoured verdict does not depend on the policy the caller chose, and the default policy file is resolved against the working directory.**
- **Where:**
  - `quant/audit/certify.py:66`: `DEFAULT_POLICY_PATH = Path("config") / "certification.yaml"`, a relative path.
  - `:86-91`: `load()` reads it from the cwd when present.
  - `:214`: any `policy=` is accepted.
  - `CertificationStore.save` and `latest` keep and return the verdict whatever policy produced it.
- **Repro (p08).** The p01 (a) runner-path search (96 sets recorded), then `certify("momentum", data, grid=[best, {}])` with the same data and the same absolute registry:
  - from the repo root: FAIL, "DSR 0.407 < 0.9 after 96 trial(s)";
  - from a directory whose `config/certification.yaml` sets `dsr_fail_below: 0.0` and `dsr_pass_at: 0.0`: **PASS**, `n_trials=96`, DSR 0.407, reasons `[]`.
  - Both reports were saved to one store; `latest_for(best)` returns PASS.
- **Impact:**
  - Run from a directory whose `config/certification.yaml` is laxer (another checkout or project), certification applies that policy and stores a PASS that LIVE honours. The report records the policy, but the store's lookup ignores it.
  - This is R3r2-01(c)'s cwd-dependence in another file.
- **Fix:**
  - Resolve the policy from the package or an absolute configured path.
  - Store a hash of the policy with the verdict, and have `latest()` accept only verdicts made under the default (or a configured) policy.

### Nits

- **N-a.** `_holds_radar` (`audit/lookahead.py:304-308`) recognises a held radar history only under the attribute name `signals`.
  - p12: a RadarOverlay subclass that builds the round-1 next-return oracle into `_history` at construction, leaves `signals` empty and ignores the radar it is given gets 0 findings. Its final equity is 2,738,674 against 81,856 for the honest overlay.
  - The same oracle that also reads the supplied radar is caught (9 findings), through the injected signals.
  - This takes a deliberately written plugin. Prefer an explicit protocol (`held_radar()`) that composites forward, and refuse radar readers that cannot answer.
- **N-b.** In `allocators/base.py`:
  - `:70-71`: `np.sign(w) * cap if not long_only` is unreachable, because the branch is long-only.
  - `:107`: with `max_gross == target`, `want_short` can be −1e-16, so shorts become +3e-16 instead of 0 (p07). Clamp `want_short` at 0.
- **N-c.** Apart from the 24/7 rule, the asset class and `perpetual` are still the caller's word:
  - crypto daily bars with the weekends dropped certify PASS as equity (p05 #4);
  - `perpetual=True` makes short carry cheaper than spot without a flag (p05 #5: `['borrow_bps_annual']`), and the store records `crypto` without the perpetual flag. The cost dict in the report has it.
- **N-d.** Certification's look-ahead audit runs on the first symbol's frame only (`certify.py:300-307`). A cross-sectional plugin that leaks across symbols is never exercised.
- **N-e.** `run_grid` (`runner.py:151-155`) makes one task per grid entry, so canonical duplicates are evaluated and recorded once per spelling (p06 #4: 4 evaluations for 2 distinct sets). §4.3 says "evaluated once per grid". Trial counts are unaffected, but compute is wasted and `evaluations()`, which feeds `prior`, is inflated. Dedupe the tasks by canonical hash and fan the result back out to each grid position.
- **N-f (cross-plane, out of scope, not judged).** The asset-class filter that R3r2-07 added to the store only takes effect when the caller passes it. `execution/modes.py` `admit()` (as read at about 19:25Z) calls `latest(id, version, params)` without an asset class, and its `_admitted` map is keyed by (id, version) without parameters. Worth checking in the Phase 4 review.

## Are the tests meaningful?

Mostly yes. I checked each new test against the round-2 code and the probes:
- **Would fail on the round-2 code:**
  - `test_the_ci_audit_configuration_catches_a_radar_read_one_bar_early`: round 2's random audit passed NextBar at seed 0;
  - `test_radar_perturbations_are_deterministic_and_bracket_the_next_bar`;
  - `test_a_strategy_holding_its_own_radar_history_is_reported`;
  - `test_composites_are_identified_with_their_members_parameters`;
  - `test_radar_readers_need_signals_for_every_symbol`: a mixed grid, an unlabelled frame, a missing symbol, a signal after the last bar;
  - `test_the_cli_backtest_is_recorded_as_a_trial`;
  - `test_a_relative_data_directory_gives_an_absolute_registry`;
  - `test_bars_that_trade_every_day_cannot_be_certified_as_equity`;
  - `test_the_impact_window_is_pinned_to_the_default`;
  - `test_reports_and_the_store_record_what_was_certified`;
  - `test_a_store_from_before_the_asset_class_column_still_reads`;
  - `test_a_library_upgrade_changes_the_strategy_version`;
  - `test_duplicate_parameter_sets_are_one_candidate`: round 2 deduped raw dicts and gave two returns columns for one set;
  - `test_open_or_close_outside_the_bar_range_is_refused`: round 2's n05 O filled at 120 on a [95, 105] bar;
  - the round-1 file's `test_a_pool_that_breaks_part_way_still_records_what_finished` (6 recorded, against 5 on the round-2 code).
- **Targets the fix, but not run against the round-2 code:** `test_capping_a_long_short_book_never_flips_a_hedge` uses other inputs than round 2's repro, so I could not confirm it would have failed. p07's 20,000-book sweep backs the fix.
- **Gaps that the findings above fall through:**
  - `test_a_lone_certification_is_flagged_and_pbo_not_computed_is_said` covers only the single-candidate path. It also asserts that a second identical certification drops `no_prior_search`. That is harmless today, because `pbo_not_computed` still WARNs, but it shows the flag is cleared by the certification's own evaluations. Nothing covers a multi-candidate certification after an unrecorded search (R3r3-01) or an explicit default registry from another cwd.
  - No test covers a signal known exactly at the last bar, or a one-signal history (R3r3-02).
  - No test covers intraday equity bars (R3r3-03).
  - No test covers a non-distribution helper package or a `__main__` subclass (R3r3-04).
  - `test_bar_context_has_no_radar_field` is a trivial slot check, but adequate for what it guards.

## Gates

Every command ran as `export UV_SYSTEM_CERTS=1; unset UV_NATIVE_TLS; uv run --offline …` from the repo root.
- First run: 19:26Z to 19:34Z, logs in `/tmp/qr_review_p3r3/gates/`.
- The seven main gates were re-run after the restart, 01:44Z to 01:47Z, logs in `/tmp/qr_review_p3r3/gates2/`.
- The Phase 3 scope did not change between the two runs.

| Command | Exit 19:26Z | Exit 01:44Z | Result |
|---|---|---|---|
| `ruff check .` | 0 | **1** | First run: all checks passed. Re-run: 7 errors, all out of scope: 5 × I001 in `tests/radar/**` and 2 × SIM102 in `.agent/guardrail-proposals/round5/hooks/guard_bash.py`. `ruff check src/quantradar/quant src/quantradar/app/cli_quant.py tests/quant`: exit 0 |
| `ruff format --check .` | 0 | **1** | First run: 252 files already formatted. Re-run: only `.agent/guardrail-proposals/round5/hooks/guard_bash.py` would be reformatted (out of scope). The Phase 3 scope: exit 0, 62 files already formatted |
| `mypy src` | 0 | 0 | no issues in 140 source files |
| `lint-imports` | 0 | 0 | 4 kept, 0 broken |
| `pytest tests/quant -q` | 0 | 0 | 188 passed, 1 skipped (torch), 1 deselected (slow); 148 s, then 125 s |
| `pytest tests/quant/test_throughput.py -q -m slow` | 0 | 0 | 1 passed |
| `quantradar backtest audit --lookahead` | 0 | 0 | 18 subjects (7 strategies with defaults and variants, 3 feature pipelines, fold scaler); cuts `[1, 10, 100, 243, 277, 449, 460, 572, 764, 898]`; 0 findings, 0 errors |
| P3-01 `pytest tests/quant/test_strategy_base.py -q` | 0 | not re-run (subset of `pytest tests/quant`, which passed) | 18 passed |
| P3-02 `pytest tests/quant/strategies -q` | 0 | not re-run (subset of `pytest tests/quant`, which passed) | 35 passed |
| P3-03 `pytest tests/quant/test_indicators.py -q` | 0 | not re-run (subset of `pytest tests/quant`, which passed) | 5 passed |
| P3-04 engine + accounting `&&` slow benchmark | 0 | not re-run (subset of `pytest tests/quant`, which passed) | 15 passed, then 1 passed |
| P3-05 `pytest tests/quant/test_costs.py -q` | 0 | not re-run (subset of `pytest tests/quant`, which passed) | 9 passed |
| P3-06 `pytest tests/quant/audit/test_lookahead.py -q` | 0 | not re-run (subset of `pytest tests/quant`, which passed) | 7 passed |
| P3-07 `pytest tests/quant/ml -q` | 0 | not re-run (subset of `pytest tests/quant`, which passed) | 5 passed, 1 skipped |
| P3-08 `pytest tests/quant/test_regime_explain.py -q` | 0 | not re-run (subset of `pytest tests/quant`, which passed) | 10 passed |
| P3-09 `pytest tests/quant/audit/test_cv.py -q` | 0 | not re-run (subset of `pytest tests/quant`, which passed) | 8 passed |
| P3-10 `pytest tests/quant/audit/test_stats.py -q` | 0 | not re-run (subset of `pytest tests/quant`, which passed) | 7 passed |
| P3-11 `pytest tests/quant/audit/test_certification.py -q` | 0 | not re-run (subset of `pytest tests/quant`, which passed) | 7 passed (VR-2 panel included), 133 s |
| P3-12 `pytest tests/quant/test_allocators.py -q` | 0 | not re-run (subset of `pytest tests/quant`, which passed) | 10 passed |
| P3-13 `pytest tests/quant/test_runner.py -q` | 0 | not re-run (subset of `pytest tests/quant`, which passed) | 4 passed |
| P3-14 `grep -q '^VERDICT: APPROVE' .agent/reviews/phase3.md` | 1 | 1 | this report ends with CHANGES |

Within the Phase 3 scope every gate passes in both runs. The two ruff exits of the re-run come from out-of-scope files edited after the restart by the concurrent session, so they are noted, not judged.

## Probes (`/tmp/qr_review_p3r3/`)

| Probe | What it shows |
|---|---|
| `common.py`, `leaky.py` | Absolute scratch `QR_DATA_DIR`, signal helper, fresh registries. Leaky overlays (vectorised history path): NextBar (one bar early), TwoBars, AsOf (`as_of` as the knowledge time), HalfBar |
| `p01_undercount` | Runner path FAIL (96 trials). Engine search then single-set certify: WARN (fixed). Engine search then `grid=[best, {}]` or `[best, junk]`, a throwaway registry, or an explicit default registry from another cwd: PASS (R3r3-01) |
| `p02_identity` | Composite and nested identity fixed. `__main__` subclass inherits version and PASS; non-distribution helper still invisible (R3r3-04) |
| `p03_radar_coverage`, `p03b_radar_influence` | Round-2 radar doors refused. One signal, or one at the last bar, passes coverage: 1/900 and 0/900 bars influenced, PASS (R3r3-02) |
| `p04_radar_audit` (`p04_A.out`, `p04_B.out`, `p04_radar_audit.out`) | Deterministic radar audit. CI configuration: NextBar 20/20, AsOf, TwoBars and HalfBar 5/5. Certification's audit: every leak 3/3 at every density, daily and hourly. Honest overlay 0/18 |
| `p05_asset_class` | 24/7-as-equity FAIL. Intraday equity falsely FAILs as 24/7 (R3r3-03). Weekend-dropped crypto as equity; perpetual carry (N-c) |
| `p06_pool_and_nits` (`.out.tmp` holds the three pool runs), `p07_n4_flips` | Concurrent registry writers. Broken spawn pools (6/6, 40/40 recorded). N2 duplicates (N-e); N4 random books (dust only); no `BarContext.radar` |
| `p08_policy_cwd` | Same data and registry: FAIL from the repo root, PASS from a directory with a laxer `config/certification.yaml`; the store returns PASS (R3r3-05) |
| `p09_engine_causal_parity`, `p10_protective`, `p11_radar_engine` | Round-2 n04, r06 and r04 re-run on the current engine: causality 0/96; parity in 8 plain and 10 radar configurations; 600 randomised accounting runs clean |
| `p12_hidden_history_and_html` | A history held outside `signals` and read alone escapes the audit (N-a). Tearsheet escaping of the new fields |
| `run_gates.sh`, `gates/` | Gate commands, logs and exit codes |

VERDICT: CHANGES
