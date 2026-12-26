# Phase 3 cold review, round 4

Scope: `src/quantradar/quant/**`, `src/quantradar/app/cli_quant.py`, `tests/quant/**`, `config/certification.yaml`, SPEC §4.3 (the `quant` block) and §4.8. Round 3: `.agent/reviews/phase3-round3.md` (major R3r3-01, minors R3r3-02..05, nits N-a..N-f).

**Method.**
- I read CLAUDE.md, SPEC §4.3 (`quant`) and §4.8, then every in-scope file that changed after round 3 and the new or updated tests:
  - `audit/certify.py`, `audit/trials.py`, `audit/lookahead.py`, `runner.py`, `backtest/engine.py`;
  - `strategies/base.py`, `strategies/radar_overlay.py`, `allocators/base.py`, `config/certification.yaml`;
  - `tests/quant/test_review_phase3_round3.py`, `tests/quant/audit/test_certification.py`, and the strategy, ensemble, costs, metrics and CLI code they rely on.
- I rebuilt the round-3 repros from the archived report and its probes (`/tmp/qr_review_p3r3/`), then tried to break each fix. Every claim below comes from a probe or from running code, not from comments or tests.
- The probes are in `/tmp/qr_review_p3r4/`. Each imports `common.py`, which points `QR_DATA_DIR` at an absolute scratch directory under `/tmp/qr_review_p3r4/data/`, so no registry is written into the repository (after all probes and gates there is still no `data/` directory or `trials.db` in the repo). They run with `uv run --offline python <probe>` from the repo root. Probes marked FAST use `lookahead_cuts=1`; every PASS that matters below was re-run under the default policy, the one the store honours for LIVE.
- To see how a stored PASS is consumed I read `execution/modes.py` `admit` (lines 158-204) and grepped `execution/runner.py` for the strategy path it calls (`strategy.on_bar`, line 169). I did not review them. I did not read `legacy/`, `.env*`, `secrets/`, `.claude/**`, `tests/_netguard.py` or `tools/pytest-qr-netguard/**`.
- I modified no repository file except this report. Running the gates refreshes `.hypothesis/`, `__pycache__/` and the mypy and ruff caches.

**Tree changes during the review.**
- At 20:07Z I took a sha256 snapshot of the 66 in-scope files (code, tests, config, SPEC.md, CLAUDE.md). At 20:23Z and again at 01:31Z every code, test and config file still matched it.
- `SPEC.md` changed at 20:23:01Z in other sections (§4.4 and the storage table, per the coordinator). The §4.3 `quant` block (lines 667-710) is byte-identical, and §4.8 (now from line 878, was 869) is textually identical to what I reviewed.
- The session was paused by a usage limit from about 20:45Z to 01:30Z. Only out-of-scope files changed in that window (`src/quantradar/app/**`, `src/quantradar/radar/**`, `tests/execution/**`, `tests/radar/**`, `config/risk.yaml`, `.agent/guardrail-proposals/**`).

## Summary

**Verdict: CHANGES.** 0 blockers, 1 major, 5 minors, 7 nits, and two cross-plane notes.

**Round 3.** All five findings are fixed as reported, and so are the nits in scope (N-a, N-b, N-c's `perpetual` flag, N-e):
- R3r3-01: every round-3 PASS repro now FAILs (96-97 trials) or WARNs.
  - Residual: an unrecorded search followed by one ordinary, recorded look at the winner still certifies PASS (R3r4-02).
- R3r3-02: fixed for one symbol.
  - Residuals: in a universe, a radar-blind symbol hides behind a radar-rich one (R3r4-03); and influence is measured on the event path while the returns come from the vectorised one (part of R3r4-04).
- R3r3-03: fixed. One special weekend session still flips an equity calendar to 24/7 (nit N3).
- R3r3-04: fixed for the reported layouts.
  - Residuals: the version is read from the files on disk once per process, so a reload or a deploy under a running process escapes it; an in-scope module without `.py` source is silently left out (R3r4-05).
- R3r3-05: fixed.
- N-d (certification's audit of a universe) is fixed only for a leak inside one symbol's frame. The case it named, a leak across symbols, certifies PASS with a Sharpe of 18 (R3r4-06).

**What now holds, confirmed by probes:**
- **The notebook search is counted.**
  - The round-3 PASS cases (b3) `grid=[best, junk]` and (b4) `grid=[best, {}]` now FAIL after an engine search, with `n_trials` 96-97 and `search_not_covered` (p01).
  - (c2) an explicit default registry from another working directory is now WARN (`registry_depends_on_cwd`, `no_prior_search`).
  - A `record=False` search, or one into a throwaway registry, is WARN (`no_prior_search`).
  - The runner path (a) still FAILs: DSR 0.407 after 96 trials.
- **Radar coverage and influence.**
  - One signal at bar 10 (round 3: PASS) is now WARN `radar_sparse` (influence 0.0011).
  - A signal known only at the last bar is refused; one known at the last decision bar counts and WARNs (p03).
- **The calendar.** Hourly and 30-minute Monday-to-Friday equity bars are no longer called 24/7, exchange daily bars stamped at `bar_end` (Tuesday to Saturday) stay on 252, and 24/7 daily bars certified as equity still FAIL (p07).
- **Identity.**
  - A `Momentum` subclass defined in a script gets its own version, and `latest_for` no longer returns Momentum's PASS for it, nor for an ensemble holding it.
  - An `exec`'d class gets a different version on every call.
  - Flipping a rule in a sibling package that is not installed changes the version (p02).
- **Policy.**
  - A lax `config/certification.yaml` in the working directory is ignored.
  - A named lax policy's verdict is stored with its hash and not returned by the default lookup.
  - The shipped YAML hashes to the default, and rows from before migration 3 are not honoured (p06).
- **Nits.**
  - N-b: 0 sign flips in 20,000 capped books.
  - N-e: 4 spellings of 2 sets give 2 evaluations, fanned back out correctly.
  - `perpetual` WARNs (p08, test).
- **No regressions.**
  - The engine is unchanged: the round-3 probes re-run as is show causality 0/96, event/vectorised parity in 8 plain and 10 radar configurations, and 600 randomised protective-exit runs clean (`r3rerun/`).
  - The built-ins keep parity at random parameters: 307 (strategy, parameters, data) combinations, 0 mismatches (p04).
- **Concurrency.** Two processes that create the registry at once and record 100 engine runs each, with a certification running alongside, lose no row: 200/200 (p10).
- **Cost of recording.** About 6 ms per engine run: 96 runs take 1.40 s unrecorded and 1.99 s recorded.

**Major:**
- **R3r4-01.** Trials are counted per family, so the search behind a composite's members is never counted.
  - Tune momentum with the runner (96 sets, recorded), put a radar overlay on the winner, and certify the overlay's gate/tilt pair. On a driftless random walk this certifies selected noise **PASS** under the default policy: `n_trials=2`, DSR 0.972, flags `[]`.
  - Over 8 seeds it PASSes on 2 with a sparse opposing radar, and on 1 with a radar of random directions.
  - Counting the base search (98 trials) gives DSR 0.38-0.46: FAIL.

## Round-3 items

| Id | Status | Evidence |
|---|---|---|
| R3r3-01 selected noise PASS after an unrecorded search | **fixed** (residual R3r4-02) | **Engine search (p01).** The round-1 96-set momentum grid on driftless GBM (seed 1, 2,520 bars), searched with `BacktestEngine().run`, is recorded: 96 sets. The round-3 PASS calls now FAIL: (b) `params=best`, (b3) `grid=[best, junk]` (97 trials, DSR 0.405) and (b4) `grid=[best, {}]` (96 trials, DSR 0.407, PBO 0.008), all with `search_not_covered`. **Other registries.** (b5) a `record=False` search and (d) a search into a throwaway registry are WARN (`no_prior_search`). (c) and (c2), a relative `QR_DATA_DIR` used from another cwd with `registry=None` or with `TrialRegistry.default()` passed explicitly, are WARN (`registry_depends_on_cwd` + `no_prior_search`); in round 3 (c2) was PASS. (c3) the same cwd is FAIL, 97 trials. **Residual:** an unrecorded search followed by one recorded engine run of the winner is PASS (b6-b8), under the default policy too (p01b) → **R3r4-02**. New hole through composites → **R3r4-01** |
| R3r3-02 radar coverage | **fixed for one symbol** | **Coverage.** `radar_coverage` now counts only signals known by `index[-2]`. A signal known at the last bar is refused (p03 R2). **Influence.** One signal at bar 10 (influence 0.0011), and one at the last decision bar (0.0022), are now WARN `radar_sparse`; round 3 gave PASS. A radar under the overlay's `min_conviction` FAILs `radar_inactive` (test). **Residuals:** influence is pooled over a universe → **R3r4-03**, and it is measured on the event path while the certified returns come from the vectorised one (p03 R5) → **R3r4-04** |
| R3r3-03 24/7 rule | fixed | p07: Mon-Fri hourly equity (`periods_per_year` 1,764) and 30-minute equity (3,276) certify without `asset_class_mismatch`; round 3 FAILed both. 24/7 daily as equity: FAIL; as crypto: PASS. Exchange daily bars stamped at `bar_end` (Tue-Sat): 252, no flag. Edge: one Saturday session in ten years of Mon-Fri bars → FAIL and ppy 365 (nit N3) |
| R3r3-04 code fingerprint | **fixed for the reported layouts** (residual R3r4-05) | p02. **Script subclass.** The round-3 `LibraryMomentum` (rule inverted, inherits `id="momentum"`) has its own version (`1+da7e19e43685` against `1+9d509c3e51ec`), and `latest_for(it)` is None while Momentum's PASS stands. An ensemble holding it differs from the default ensemble and gets None too. **No source.** An `exec`'d class gets a different version on every call. **Sibling package.** Flipping a rule in a package on `sys.path` that is not installed changes the version. **Residuals:** a reload, or a file changed before the first `version` read, keeps or takes the wrong version; a sourceless helper module is invisible → **R3r4-05** |
| R3r3-05 policy | fixed | p06. **Lax working directory.** The same search and data give FAIL from the repo root and FAIL from a directory whose `config/certification.yaml` sets `dsr_fail_below: 0`; both reports carry the default hash, and `latest_for` gives FAIL. **Named lax policy.** It WARNs and is stored under its own hash: the default lookup returns FAIL, `policy_hash=None` returns WARN. **Shipped YAML.** Its hash equals the default, also with `30.0` written for an int. **Old stores.** A PASS row from before migration 3 (no hash) is not honoured by default; it is with `policy_hash=None` |
| N-a held radar | fixed as specified | A `RadarOverlay` subclass that fills `_history` is reported (test). The "cannot answer `held_radar()`" refusal cannot fire for a registered strategy (nit N4) |
| N-b allocator | fixed | The dead branch is gone, and `want_short` is clamped at 0 (`allocators/base.py:107`). p08: 20,000 random books at `max_gross == target` give 0 sign flips |
| N-c asset class, perpetual | **partly fixed** | `perpetual=True` → `perpetual` flag, WARN (test). The asset class is otherwise still the caller's word: crypto daily bars with the weekends dropped certify PASS as equity (p07 #4) → nit N5 |
| N-d audit of a universe | **partly fixed** | Up to 4 symbols are replayed, each alone, so a leak confined to one symbol's frame is caught (`PeekOnB` test). A leak across symbols, the case N-d named, certifies PASS (p08) → **R3r4-06** |
| N-e duplicates | fixed | p08: `[{}, defaults, {lookback: 30}, {lookback: 30, threshold: 0.02}]` → 2 evaluations recorded. Results come back at indexes 0-3 with identical returns per set |
| N-f `admit` keys | deferred to Phase 4 (out of scope) | `admit` still keys `_admitted` by (id, version) and passes the asset class only when given (`execution/modes.py:171-180`) |

## Findings

### Blockers

None.

### Majors

**R3r4-01 (major). Trials are counted per family, so a composite certified over a tuned member is deflated only by its own handful of parameter sets: selected noise certifies PASS through the radar-overlay workflow.**
- **Where:**
  - `quant/audit/certify.py:297`: `n_trials = reg.count(strategy_id)` reads the composite's own family only.
  - `:244` (`prior`), `:277` (`tried`) and `:299` (`n_datasets`): the same family only, on the composite's data fingerprint. That fingerprint includes the radar history, so a base search on the bars alone could never match it anyway.
  - `quant/audit/trials.py:197-201`: `count(family)`.
  - SPEC §4.8 encodes the gap: "Every parameter set ever evaluated for the strategy family counts as a trial".
- **Repro (p05, p09, p11; default policy, one registry, nothing opted out).**
  - Steps:
    1. Driftless GBM (`gbm(2520, seed, sigma=0.01, mu=0.0)`).
    2. `run_grid("momentum", 96 sets)`, recorded.
    3. Take the best set.
    4. Build `radar_overlay` with `base_params=best` and a sparse radar.
    5. Run its `[gate, tilt]` pair through `run_grid`.
    6. `certify("radar_overlay", data, grid=pair, radar=radar)`.
  - Seed 1, a radar opposing the base every 60 bars: **PASS**, `n_trials=2`, DSR 0.972, PBO 0.115, median OOS Sharpe 0.75, influence 0.016, flags `[]`. The registry holds 96 momentum sets and 2 overlay sets on this data.
  - Seeds 1-8 with that radar: PASS 2, WARN 1, FAIL 5.
  - With a radar that carries no information (random LONG/SHORT every 30 bars from a seeded RNG): PASS 1 (seed 1: DSR 0.956, PBO 0.060), WARN 1, FAIL 6. Seeds 3 and 5 reach DSR 0.967 and 0.960 but FAIL with a gate-versus-tilt PBO of 0.35 and 0.51, a property of this particular two-set grid.
  - The same certified returns deflated by the base search too (98 trials): DSR 0.38-0.46 for the PASS cases, 0.05-0.46 overall. All FAIL.
  - Ensembles (p05 e1): momentum (96 sets) and trend_following (40) tuned in their own families, then one ensemble of the winners: `n_trials` is 1-3.
- **Impact:**
  - R3r3-01's outcome is back: pure noise certified PASS under the default policy, stored, and honoured by LIVE's `admit`.
  - It comes through the workflow the overlay exists for: tune the base strategy, then overlay the radar.
  - Every run is recorded in one registry and every flag is clear. VR-2 requires a random walk to FAIL on at least 19 of 20 seeds; this route FAILs on 5 or 6 of 8.
- **Fix:**
  - Count a composite's trials over its own family and, recursively, its members' families (`radar_overlay.base`, `ensemble.members`): at least every distinct member parameter set evaluated on the same bars, at most every one ever.
  - Run `no_prior_search` and `search_not_covered` per member family on a bars-only fingerprint as well. WARN when a member family was searched on these bars more widely than the composite grid's member parameters cover.
  - Update §4.8's DSR bullet.
  - Test: a base-family search followed by an overlay certification of the winner must not PASS.

### Minors

**R3r4-02 (minor). `no_prior_search` is cleared by one recorded evaluation of a certified candidate, so an unrecorded search followed by a look at the winner certifies PASS.**
- **Where:**
  - `quant/audit/certify.py:244`, `:275-276`: any non-certify evaluation of the family on this data counts as "the search", including one of the very parameter sets being certified.
  - `backtest/engine.py:215`: `record` is a public constructor flag (the docstring says it is for the runner's workers).
  - `:284-305`: `run_targets` records nothing.
- **Repro (p01, p01b; default policy).** The 96-set search is unrecorded, either with `BacktestEngine(record=False)` (b6) or through `engine.run_targets(strategy.target_positions(data), data)` (b8, registry count 0). Then:
  - one default `BacktestEngine().run` of the winner (looking at its equity curve), then `certify(grid=[best, {}])`: **PASS**, `n_trials=2`, DSR 0.961, PBO 0.008, flags `[]`; stored, and `latest_for(best)` returns PASS;
  - (b7) a recorded run of the default instead of the winner: PASS;
  - without that one look (b5): WARN `no_prior_search`.
- **Impact:**
  - Narrower than R3r3-01: the search itself must skip recording (an explicit opt-out, or the raw-targets API).
  - But the flag meant to catch exactly that is cleared by the most routine follow-up.
  - Recording costs about 6 ms a run, so speed is no reason to opt out.
- **Fix:**
  - Make the opt-out private (`_record=False` for the runner's workers).
  - Count as the prior search only non-certify evaluations of parameter sets outside the certified grid, or require every certified candidate to have been evaluated before the call by a search, so one look does not clear the flag.
  - Document `run_targets` as unrecorded research.
  - Test (b6).

**R3r4-03 (minor). Radar influence is pooled over a universe, so a symbol the radar never touches is certified under the reader's name.**
- **Where:**
  - `quant/audit/certify.py:450-468`: `radar_influence` sums changed bars over every symbol.
  - `:284-287`: the FAIL and WARN thresholds apply to the pooled share.
  - `runner.py:83-98`: coverage counts any signal known by the last decision bar, including signals that can never count.
- **Repro (p03 R4, p03b with the default policy).**
  - Data: AAA with signals opposing the base every 5 bars; BBB with 120 signals at conviction 0.3, below the overlay's `min_conviction` of 0.5, so none ever counts.
  - Coverage: `{AAA: 174, BBB: 120}`.
  - Influence per symbol: AAA 0.532, BBB 0.000; pooled 0.266.
  - Result: **PASS**, flags `[]`.
- **Impact:**
  - BBB's half of the certified result is the base strategy's: R3r3-02's outcome, for one symbol of a universe.
  - LIVE then trades BBB with radar input the certification never exercised.
- **Fix:**
  - Compute influence per symbol: FAIL `radar_inactive` if any symbol's is 0, WARN `radar_sparse` if any is below `radar_min_influence` (or certify only the symbols the radar influences).
  - Report the per-symbol values.
  - Test the R4 case.

**R3r4-04 (minor). Certification evaluates the vectorised path, LIVE runs the event path, and nothing checks that they agree.**
- **Where:**
  - `quant/audit/certify.py:245-256` calls `run_grid` with its default `mode="auto"` (`runner.py:149`). The engine then uses `target_positions` whenever the strategy has one (`engine.py:235-249`).
  - `check_parity` is never called in certification.
  - The look-ahead audit compares each path with itself under perturbation, not with the other (`audit/lookahead.py:277-301`).
  - `radar_influence` replays the event path (`certify.py:464-465`).
  - SPEC §4.3 says vectorised strategies "must pass a parity test against the event path". Only the built-ins' defaults are tested (`tests/quant/test_strategy_base.py:78-86`).
  - The execution plane's runner calls `strategy.on_bar`, the event path (`execution/runner.py:169`).
- **Repro (p03, p03b; plugins registered the way the round-3 tests register theirs):**
  - **R6 `two_faced`.** A `FeatureSign` whose `rule` returns the opposite of `target_positions`, run through the planted four-feature grid: **PASS**, certified Sharpe 2.20. Its event path, what LIVE runs, has Sharpe −2.66. `check_parity` is False.
  - **R5 `half_deaf`.** An overlay whose `with_radar` drops the history: **PASS** with radar influence 0.54, measured on the event path. The certified Sharpe of 2.20 is the base alone; the event path with radar gives 0.40.
  - The built-ins are not affected: 307 random (strategy, parameters, data) combinations, radar readers with a synthetic history, show 0 mismatches (p04).
- **Impact:**
  - A plugin whose two paths disagree, the bug the parity rule exists for, is certified on code LIVE never runs.
  - Its stored PASS admits the `on_bar` behaviour.
- **Fix:**
  - In `certify`, run `check_parity` for the chosen parameters on every audited symbol (with its radar history), and FAIL on a mismatch. Alternatively, evaluate the candidates with `mode="event"`.
  - Measure `radar_influence` on the path that produced the returns.

**R3r4-05 (minor). The code fingerprint is read from the files on disk once per process, and an in-scope module without `.py` source is silently left out.**
- **Where:**
  - `strategies/base.py:240-262`: `_fingerprint` is `functools.cache`d by module names.
  - `:143-160`: `_source` reads whatever file is on disk when first asked, not the code that was loaded.
  - `:250-253`, `:259`: an in-scope module whose spec has no `.py` origin (a compiled extension, a sourceless `.pyc`) is stored as `""` and dropped from the hash. Only the MRO's modules fail closed (`:197-199`).
- **Repro (p02; plugin modules on `sys.path`, each case in a fresh `python -I` process):**
  - **#4 reload.** A module defines `SIGN = 1` and `Reloaded().version` is V1. The file is edited to `SIGN = -1` and reloaded with `importlib.reload`, which is what IPython's `%autoreload` does. The code in memory now uses −1, but the version is still V1. Only `_fingerprint.cache_clear()` changes it.
  - **#5 lazy read.** A process imports the `SIGN = 1` code, then the file is replaced before `version` is first read, as a deploy under a running process would do. The version equals the one a fresh process computes for the `SIGN = -1` file.
  - **#6 sourceless helper.** `acmepkg_r4/strat.py` imports `acmepkg_r4.rules`, shipped as `rules.pyc` only. Recompiling it from `SIGN = 1` to `SIGN = -1` leaves the version unchanged.
- **Impact:**
  - **Research kernel with autoreload.** A certification made after an edit is filed under the pre-edit version, so a deployment still running the old code is admitted under the new code's PASS. The same kernel admits the edited code under the old PASS.
  - **Running LIVE process.** `admit` reads `strategy.version` lazily (`execution/modes.py:171`), so a process still running old code after new files land is admitted under the new code's PASS.
  - **Compiled helpers.** A plugin with a compiled helper (Cython, mypyc, a sourceless wheel) changes behaviour without a new version.
  - In all three, §4.3's "a code change … is a new version" does not hold.
- **Fix:**
  - Fail closed (an unverifiable version) when an in-scope module has no `.py` source, as already done for the MRO.
  - Key the cache on the loaded module objects (`id(sys.modules[name])`), or drop it, so a reload makes a new version.
  - Detect a source file changed since its module was imported (record its hash or `stat` at first use and compare), and fail closed.

**R3r4-06 (minor; N-d not fixed for the case it named). A cross-symbol look-ahead leak certifies PASS with `lookahead: passed`.**
- **Where:**
  - `quant/audit/certify.py:331-335`: each symbol is replayed alone, through a fresh instance.
  - `backtest/engine.py:246-248` and `:318`: one instance is prepared on, and decides for, every symbol of a universe.
- **Repro (p08, default policy).**
  - A plugin, `cross_peek` (`lag` 1 or 2), keeps the closes it is prepared with, and trades each symbol on the other symbol's close `lag` bars ahead.
  - The universe is `{AAA, BBB}`, with BBB moving with AAA.
  - A two-set `run_grid`, then `certify(grid=...)`: **PASS**, Sharpe 18.3, DSR 1.000, PBO 0.000, `lookahead: passed`.
- **Impact:**
  - In this per-symbol protocol, a cross-sectional plugin can only share information between symbols through instance state.
  - A leak through that state, even an honest bug such as a full-sample cross-sectional normalisation, is certified causal and PASSes.
  - The `PeekOnB` test covers only a leak confined to one symbol's own frame.
- **Fix:**
  - Audit the universe the way the engine runs it: one instance, every symbol, both paths.
  - Perturb each symbol's bars after the cut (all symbols at once, and one at a time), and compare every symbol's targets at or before the cut.
  - Test with a cross-symbol leak.

### Nits

- **N1. Stale docstrings.**
  - `runner.py:10-11` still says "Evaluations made outside the runner (`BacktestEngine.run` in a notebook) are not trials: search through `run_grid`", the opposite of R3r3-01's fix.
  - `audit/certify.py:3-12` lists the old FAIL/WARN conditions. It lacks 24/7-as-equity and `radar_inactive` (FAIL), and `no_prior_search`, `search_not_covered`, `registry_depends_on_cwd`, `perpetual`, `radar_sparse` and `pbo_not_computed` (WARN). SPEC §4.8 has them all.
- **N2. Code outside `quantradar.quant` is not in the fingerprint.**
  - `strategies/base.py:222`, `:242`, `:275`: `quantradar.core.events` (`RadarSignalEvent`) and `core.types` (`Direction`), which the overlay reads, are neither hashed nor versioned.
  - The package is an editable install here, and `packages_distributions()` does not list it. p02 #7: the overlay's fingerprint covers 14 modules, all in `quant`.
  - This is as §4.3 documents. Still, a change to how a signal's fields validate changes the overlay without a new version. Hash the `quantradar` modules a strategy imports transitively, or include the distribution's version.
- **N3. One weekend session makes an equity calendar 24/7.**
  - `certify.py:302-303` and `backtest/metrics.py:33` count distinct weekdays.
  - Ten years of Mon-Fri daily equity bars with a single Saturday session (exchanges do hold the odd special session) FAIL `asset_class_mismatch` with a false reason, and `periods_per_year` becomes 365 instead of 252, which inflates every annualised Sharpe by 1.2× (p07 #5).
  - This fails safe. Prefer a minimum share of weekend bars.
- **N4. N-a residual.**
  - The refusal of a radar reader that cannot answer `held_radar()` (`lookahead.py:309`) cannot fire for a registered strategy: every plugin is a `BaseStrategy` (`strategies/__init__.py:40`) and inherits `held_radar()` (`base.py:522-527`), which reports only `signals` and members.
  - p08: a `BaseStrategy` plugin that reads radar and keeps its own history under another name answers `()` and gets 0 findings. The test reaches the refusal only by setting `held_radar = None` on an instance.
  - It takes a deliberately written plugin. Consider a default `held_radar()` that scans instance attributes for `RadarSignalEvent`s.
- **N5. N-c residual.**
  - Apart from the weekday rule, the asset class is still the caller's word.
  - Crypto daily bars with the weekends dropped certify PASS as equity, under equity's cheaper costs: commission 1 bp against 10, borrow 50 against 500 bp a year (p07 #4).
- **N6. Tearsheet.** The HTML tearsheet (`audit/tearsheet.py`) shows neither `radar_influence`, `policy_hash` nor `perpetual`. The JSON report has all three.
- **N7. Observation: `multiple_datasets` is now hard to avoid.**
  - Every engine run is recorded, so `multiple_datasets` (WARN) now fires for any family a researcher has looked at on other data, including the synthetic data of `quantradar backtest run`.
  - A PASS then in practice needs a registry that saw only the certified data. That pushes researchers toward throwaway registries, where `no_prior_search` applies unless the search is re-run there.
  - This is not a hole, but a policy decision worth documenting.

### Cross-plane notes (out of scope, not judged)

- **`admit` has no data constraint.** `admit` (`execution/modes.py:158-204`) passes no data constraint, and `CertificationStore.latest` ignores `data_hash` and the symbols. A PASS certified on synthetic data, such as the planted VR-2 panel, or on another symbol, admits LIVE trading of any symbol. Worth deciding with N-f in Phase 4.
- **`admit` reads the version lazily.** See R3r4-05.

## Are the tests meaningful?

Mostly yes. I checked each new test in `tests/quant/test_review_phase3_round3.py` against the round-3 code as the archived report describes it, and against the probes.
- **Would fail on the round-3 code:**
  - `test_an_engine_search_then_best_against_the_default_does_not_pass`: round 3's engine had no `registry=`, and an engine search left the registry empty;
  - `test_engine_runs_are_recorded_with_their_source_and_can_be_left_out`;
  - `test_a_hand_picked_pair_without_a_recorded_search_is_flagged`: `no_prior_search` only covered one candidate;
  - `test_an_explicit_default_registry_behind_a_relative_data_dir_is_flagged`;
  - `test_a_signal_known_only_at_the_last_bar_does_not_count`: round 3 counted it;
  - `test_a_radar_that_never_changes_the_target_fails`;
  - `test_a_radar_that_barely_changes_the_target_is_capped_at_warn`;
  - `test_intraday_equity_bars_are_not_taken_for_24_7`: round 3's false FAIL;
  - `test_a_subclass_in_a_script_or_without_source_has_its_own_version`;
  - `test_a_helper_package_that_no_distribution_provides_is_hashed`;
  - `test_a_policy_file_in_the_working_directory_is_ignored`;
  - `test_a_radar_history_under_any_name_or_none_is_reported`;
  - `test_perpetual_carry_is_flagged`;
  - `test_the_certification_audit_replays_every_symbol`: round 3 audited AAA only;
  - `test_run_grid_evaluates_each_distinct_set_once`;
  - `test_a_capped_book_at_its_gross_limit_never_turns_a_short_long`: round 3 produced +3e-16 shorts, and the test's seeded 3,000 books cover that case.
- **Weaker than they look:**
  - `test_an_editable_install_is_hashed_by_source` monkeypatches `_distributions` and `importlib.metadata.distribution` and asserts `_untracked`'s return value. It never shows an edited editable install changing a strategy's version end to end.
  - The `Mute` half of `test_a_radar_history_under_any_name_or_none_is_reported` reaches the refusal only by assigning `held_radar = None` to an instance, which no registered strategy can do (N4).
  - `test_the_certification_audit_replays_every_symbol` uses a leak inside one symbol's frame, not across symbols (R3r4-06).
- **Gaps that the findings fall through:**
  - no test certifies a composite after a search of its members (R3r4-01);
  - none covers an unrecorded search followed by one recorded evaluation (R3r4-02);
  - none covers a universe with a radar-blind symbol (R3r4-03);
  - none covers a plugin whose two paths disagree, at certification (R3r4-04);
  - none covers a reload, a file changed after import, or a sourceless module (R3r4-05);
  - none covers a cross-symbol leak (R3r4-06).
- **Config.** `test_the_shipped_policy_file_documents_every_default` holds: the YAML has every field and equals the defaults (p06 #3).

## Gates

Every command ran as `export UV_SYSTEM_CERTS=1; unset UV_NATIVE_TLS; uv run --offline …` from the repo root. The audit CLI ran with `QR_DATA_DIR` set to a scratch directory.
- First run: 20:14Z to 20:24Z (Dec 19), logs in `/tmp/qr_review_p3r4/gates/`.
- The main gates were re-run after the pause, from 01:35Z (Dec 20), logs in `/tmp/qr_review_p3r4/gates2/`.
- The Phase 3 scope did not change between the two runs.

| Command | Exit 20:14Z | Exit 01:35Z | Result |
|---|---|---|---|
| `ruff check .` | 0 | **1** | First run: all checks passed. Re-run: 4 errors, all in `.agent/guardrail-proposals/round6/hooks/guard_bash.py` (out of scope, added by the concurrent session). `ruff check src/quantradar/quant src/quantradar/app/cli_quant.py tests/quant`: exit 0 in both runs |
| `ruff format --check .` | 0 | **1** | First run: 269 files already formatted. Re-run: only `.agent/guardrail-proposals/round6/hooks/guard_bash.py` would be reformatted (out of scope). Phase 3 scope: exit 0, 63 files already formatted |
| `mypy src` | 0 | 0 | no issues in 140 source files, then in 150 (the concurrent session's new app modules) |
| `lint-imports` | 0 | 0 | 4 kept, 0 broken |
| `pytest -q tests/quant` | 0 | 0 | 206 passed, 1 skipped (torch), 1 deselected (slow); 122 s, then 181 s |
| `pytest -q` | 0 | **1** | First run: 1453 passed, 1 skipped, 1 deselected, 179 xfailed (all xfails in `tests/test_guardrail_proposals.py`, out of scope); 313 s. Re-run: 1679 passed, 180 failed, 1 skipped, 1 deselected, 179 xfailed; 336 s. Every failure is in an out-of-scope guardrail test: `tests/test_claude_hooks.py` 108, `tests/test_guardrail_proposals.py` 70, `tests/test_offline_guard.py` 1, `tests/test_guardrail_check.py` 1. The concurrent session was editing those tests during the run (01:32Z-01:43Z), along with what they check (`.agent/guardrail-proposals/`, round5 replaced by round6, and `.github/workflows/ci.yml`). No failure in `tests/quant` |
| `quantradar backtest audit --lookahead` | 0 | not re-run (scope unchanged) | 18 subjects (7 strategies with defaults and variants, 3 feature pipelines, fold scaler); cuts `[1, 10, 100, 243, 277, 449, 460, 572, 764, 898]`; 0 findings, 0 errors |
| P3-01 `pytest tests/quant/test_strategy_base.py -q` | 0 | covered by `pytest tests/quant` | 18 passed |
| P3-02 `pytest tests/quant/strategies -q` | 0 | covered by `pytest tests/quant` | 35 passed |
| P3-03 `pytest tests/quant/test_indicators.py -q` | 0 | covered by `pytest tests/quant` | 5 passed |
| P3-04 engine + accounting `&&` slow benchmark | 0 | covered by `pytest tests/quant` | 15 passed, then 1 passed |
| P3-05 `pytest tests/quant/test_costs.py -q` | 0 | covered by `pytest tests/quant` | 9 passed |
| P3-06 `pytest tests/quant/audit/test_lookahead.py -q` | 0 | covered by `pytest tests/quant` | 7 passed |
| P3-07 `pytest tests/quant/ml -q` | 0 | covered by `pytest tests/quant` | 5 passed, 1 skipped |
| P3-08 `pytest tests/quant/test_regime_explain.py -q` | 0 | covered by `pytest tests/quant` | 10 passed |
| P3-09 `pytest tests/quant/audit/test_cv.py -q` | 0 | covered by `pytest tests/quant` | 8 passed |
| P3-10 `pytest tests/quant/audit/test_stats.py -q` | 0 | covered by `pytest tests/quant` | 7 passed |
| P3-11 `pytest tests/quant/audit/test_certification.py -q` | 0 | covered by `pytest tests/quant` | 7 passed (VR-2 panel included), 53 s |
| P3-12 `pytest tests/quant/test_allocators.py -q` | 0 | covered by `pytest tests/quant` | 10 passed |
| P3-13 `pytest tests/quant/test_runner.py -q` | 0 | covered by `pytest tests/quant` | 4 passed |
| P3-14 `grep -q '^VERDICT: APPROVE' .agent/reviews/phase3.md` | 1 (run on this report) | n/a | this report ends with CHANGES |

Every gate passes within the Phase 3 scope. The re-run's three non-zero exits come from the concurrent session's out-of-scope guardrail work after the first run, so I note them but do not judge them: two from ruff, on a guardrail-proposal file, and one from the full suite, in guardrail tests.

## Probes (`/tmp/qr_review_p3r4/`)

| Probe | What it shows |
|---|---|
| `common.py` | Absolute scratch `QR_DATA_DIR`, a signal helper, fresh registries, the FAST policy (`lookahead_cuts=1`) |
| `p01_undercount`, `p01b_default_policy` | R3r3-01 repros: the runner path (a) FAILs. Engine searches (b)-(b4) FAIL with 96-97 trials. Opt-outs and other registries (b5), (c), (c2), (d) WARN. (c3) FAILs. An unrecorded search plus one recorded look (b6)-(b8) PASS, also under the default policy: stored, `latest_for` PASS (R3r4-02). Recording overhead (t) |
| `p02_identity` | R3r3-04 fixed for the script subclass, the ensemble holding it, `exec`'d classes and a sibling package. Reload (#4), lazy read (#5) and sourceless helper (#6) escape (R3r4-05). The overlay's fingerprint covers `quant` only (N2) |
| `p03_radar` (FAST), `p03b_radar_default_policy` | R1-R3: one signal, the last bar, the last decision bar. R4: pooled influence hides a radar-blind symbol (R3r4-03). R5/R6: plugins whose paths disagree certify PASS (R3r4-04) |
| `p04_parity_sweep` | Built-ins: 307 random (strategy, parameters, data) combinations, 0 parity mismatches |
| `p05_composite`, `p09_composite_seeds`, `p11_composite_random_radar` | Overlay over a tuned momentum: PASS with `n_trials=2` (R3r4-01); 8 seeds with an opposing radar and with a random one; the DSR with the base search counted. Ensembles of tuned members |
| `p06_policy` | R3r3-05: a lax cwd file is ignored; a named lax policy is stored under its hash; the shipped YAML equals the default; pre-migration-3 rows are not honoured |
| `p07_calendar` | R3r3-03: 24/7, hourly and 30-minute equity, `bar_end` stamps. Weekend-dropped crypto as equity (N5). One Saturday session (N3) |
| `p08_nits` | Cross-symbol leak PASS (R3r4-06); a `BaseStrategy` with a hidden history (N4); N-b 20,000 books; N-e duplicates |
| `p10_concurrent` | Two processes create the registry at once and record 100 engine runs each, beside a certification: 200/200 |
| `r3rerun/` | Round-3 p09, p10 and p11 run unchanged: engine causality 0/96; parity in 8 plain and 10 radar configurations; 600 protective-exit runs clean |
| `run_gates.sh`, `run_gates2.sh`, `gates/`, `gates2/` | Gate commands, logs and exit codes |

VERDICT: CHANGES
