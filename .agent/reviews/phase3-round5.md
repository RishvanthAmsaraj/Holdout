# Phase 3 cold review, round 5

Scope: `src/quantradar/quant/**`, `src/quantradar/app/cli_quant.py`, `tests/quant/**` (round-1 to round-4 review tests included), `config/certification.yaml`, SPEC §4.3 (the `quant` block) and §4.8. Previous round: `.agent/reviews/phase3-round4.md` (major R3r4-01; minors R3r4-02..06; nits N1..N7; two cross-plane notes).

## Summary

**Verdict: CHANGES.** 0 blockers, 2 majors, 4 minors, 4 nits, and three cross-plane notes.

**Majors:**
- **R3r5-01. Trials made through a composite are not counted for its member's family.**
  - This is the mirror image of R3r4-01. Tune momentum's parameters through the radar overlay (96 recorded overlay sets). Then run the documented two-set runner search `[best, {}]` on momentum and certify that grid.
  - On a driftless random walk this certifies noise PASS on 4 of 20 seeds, under the default policy too, with `n_trials=2` and no flags. Each stored PASS is what LIVE's lookup returns.
  - Counting the overlay's search of momentum's parameters gives DSR 0.38-0.52: FAIL.
- **R3r5-02. The look-ahead audit cannot see state kept outside the strategy instance.**
  - An honest leak (a centred moving average) behind a module-level feature cache keyed by symbol and date range certifies PASS under the default policy: Sharpe 5.7, `lookahead: passed`. The stored PASS is honoured from a separate process, and the CI audit reports 0 findings.
  - The same rule without the cache FAILs.

**Round 4, finding by finding:**

| Id | Status | Evidence (probe) |
|---|---|---|
| R3r4-01 composite counted per family | **fixed** (mirror route: R3r5-01) | p01 A: the round-4 repro (96-set momentum search, overlay over the winner, gate/tilt certified) on seeds 1-8. All 8 FAIL, with `n_trials=98`, `families=['radar_overlay','momentum']` and `search_not_covered`. Round 4: PASS 2/8 |
| R3r4-02 one look clears `no_prior_search` | **partly fixed** (residual: R3r5-06) | **One look (p01 D):** a `_record=False` search plus one recorded look at the winner gives `no_prior_search` on 8/8 seeds (WARN 2, FAIL 6). **One look per candidate (p01 C):** a search through the public `run_targets`, then one look at each certified candidate, certifies PASS on 2/8 seeds |
| R3r4-03 pooled radar influence | **fixed** | p03 R4: influence is AAA 0.532, BBB 0.000. Verdict FAIL `radar_inactive`, naming BBB. The report carries `radar_influence_by_symbol` |
| R3r4-04 vectorised certified, event path run | **fixed** | p03 R5/R6: `half_deaf` and `two_faced` FAIL with `parity: failed`. The certified Sharpe equals the event path's (0.402 and 0.343), and candidates run with `mode="event"` (`certify.py:304`) |
| R3r4-05 fingerprint read lazily, sourceless helpers dropped | **partly fixed** (residual: R3r5-03) | p02, fresh `python -I` children. **Holds:** <br>• #1: after the strategy's own module is reloaded, the old class is unverifiable and the new class gets a new version. <br>• #3: a helper replaced before the first version read leaves the version of the loaded code. <br>• #4: a sourceless helper makes the version unverifiable (3 reads, 3 versions). <br>• #9 (p02b): a lazily imported helper replaced after admission is unverifiable. <br>**Residual:** after a version read, a reloaded helper keeps the cached version (#2) |
| R3r4-06 cross-symbol leak | **fixed** (new hole: R3r5-02) | p08: `cross_peek` FAILs with `lookahead: failed` (round 4: PASS, Sharpe 18.3). `audit_universe` replays the universe through one instance |
| N1 stale docstrings | **fixed in code**, SPEC stale (nit N1) | `runner.py:10-13` and `certify.py:5-42` are current. SPEC §4.3 (line 704) still documents a public `BacktestEngine(record=False)` |
| N2 core models outside the fingerprint | **fixed** | p02b: Momentum's scope has 7 modules, including `quantradar.core.{clock,events,ids,types}`; the overlay's has 18 |
| N3 one weekend session makes the calendar 24/7 | **fixed** | `WEEKDAY_MIN_SHARE` (`metrics.py:20-35`); covered by a test |
| N4 `held_radar()` | **fixed** | A history held under any attribute is found (test). Round 4's `OracleReader` (a dict of future returns keyed by time, not radar signals) still gets 0 findings: state outside the frames, the deliberate form of R3r5-02 |
| N5 asset class is the caller's word | **documented** (SPEC §4.8 "Costs and calendar") | Accepted as policy |
| N6 tearsheet | **fixed** | Test: radar influence per symbol, policy hash, perpetual and parity are on the page |
| N7 `multiple_datasets` | **documented** (SPEC §4.8 "Datasets") | Accepted as policy |

**What holds, confirmed by probes:**
- **VR-2.** Measured over the panel, not only asserted (p06 V): planted PASS 20/20 (DSR ≥ 0.999, PBO ≤ 0.003), random walk FAIL 19/20 (seed 2: WARN, DSR 0.961, PBO 0.225).
- **Honest strategies still PASS through the documented composite workflow** (p06 H, E):
  - an overlay with the member search covered: 4/4 PASS, 12 trials;
  - an ensemble: 3/3 PASS, 14 trials.
- **Migration 4 is safe.**
  - An old (pre-`bars_hash`) registry was opened by 4 processes recording 50 engine runs each, with a certification running alongside: 200/200 rows, schema 1-4.
  - A pre-migration row is found by bars hash through `COALESCE(bars_hash, data_hash)` (p10).
- **Built-ins.** The CLI look-ahead audit covers 18 subjects with 0 findings and 0 errors. The universe parity test passes.

## Scope and method

- **Reading.** I read CLAUDE.md, SPEC §4.3 (`quant`) and §4.8, the round-4 report, and every changed in-scope file in full:
  - `strategies/base.py`, `audit/certify.py`, `audit/trials.py`, `audit/lookahead.py`, `runner.py`, `backtest/engine.py`, `backtest/metrics.py`;
  - `strategies/radar_overlay.py`, `strategies/ensemble.py`, `strategies/__init__.py`, `ml/baselines.py`, `config/certification.yaml`;
  - `tests/quant/test_review_phase3_round4.py` and `tests/quant/audit/test_certification.py`.
- **How a PASS is consumed.** I read `execution/modes.py` `admit`, `execution/runtime.py` (the store LIVE reads, `<data_dir>/research/certifications.db`), `execution/runner.py` and `app/demo.py`. Phase 3 has no certify CLI: certifications are made and saved programmatically, so whatever a research process has loaded or patched is on the documented path.
- **Probes.** All are in `/tmp/qr_review_p3r5/` and run with `uv run --offline python <probe>` from the repo root.
  - `common.py` points `QR_DATA_DIR` at an absolute scratch directory under `/tmp/qr_review_p3r5/data/`, and child processes get a scratch `QR_DATA_DIR` explicitly. After all probes and gates the repository has no `data/`, `research/` or `trials.db`.
  - Plugins are registered the way the tests register theirs (replacing `strategy_classes`).
  - Identity cases run in fresh `python -I` children, with the plugin directory added to `sys.path` inside the child; no `PYTHONPATH` is set.
  - FAST means `lookahead_cuts=1`. Every PASS that matters was re-run under the default policy, saved to a `CertificationStore` and read back with `latest`/`latest_for`, which is what `admit` calls.
- **What I left alone.** I modified no repository file except this report. I did not read `legacy/`, `.env*`, `secrets/`, `.claude/**`, `tests/_netguard.py` or `tools/pytest-qr-netguard/**`.

**Tree changes during the review.**
- At 02:24Z (Dec 20) I took a sha256 snapshot of 68 files: the in-scope code, tests and config, plus SPEC.md, CLAUDE.md, `cli_quant.py` and `execution/modes.py`. The session was then paused by a usage limit until 17:29Z.
- At 17:29Z and again at 17:59Z, every Phase 3 file matched the snapshot.
- `execution/modes.py` (out of scope; snapshotted only because `admit` reads the store) changed at 17:44Z. `admit` still calls `CertificationStore.latest(id, version, params, asset_class=…)` under the default policy hash.
- A concurrent session created `.agent/guardrail-proposals/round7/` (17:48Z) and edited `tests/test_guardrail_proposals.py` and `tests/test_claude_hooks.py` during my full-suite run (17:55Z, 17:57Z). See Gates.

## Findings

### Blockers

None. R3r5-01 and R3r5-02 come close to the blocker definition: a PASS for selected noise, or for a leaking strategy, under the default policy.
- I rate R3r5-01 major on the same grounds as round 4's R3r4-01: the selection is made through a composite, outside the documented search-then-certify-the-same-grid protocol, although every step it uses is documented.
- I rate R3r5-02 major because it needs a plugin that breaks the strategy contract ("`prepare` starts a run: a strategy keeps no state from an earlier run", `strategies/base.py:9-10`), which nothing checks.
- Either way, the owner should treat both as must-fix.

### Majors

**R3r5-01 (major). A family's parameters searched through a composite (as a radar overlay's base, an ensemble's member) are not trials of that family: certifying the member after the documented runner search deflates by 2 trials and passes selected noise.**
- **Where:**
  - `quant/audit/trials.py:226-234` (`count`, `count_all`) and `:255-276` (`params_on`): rows are matched by the family they were recorded under.
  - `quant/runner.py:202-215` and `backtest/engine.py:259-286`: a composite's evaluation is recorded under the composite's family only, although its parameters name every member configuration (`base_params`, `member_params`, SPEC §4.3).
  - `quant/audit/certify.py:280-294`, `:331-333`, `:353`: member families are looked up only downward, from a composite candidate.
  - SPEC §4.8 (line 886) promises "every parameter set ever evaluated for the strategy family counts as a trial".
- **Repro (p01_search.py B, p01b_default_store.py):**
  - Steps:
    1. `gbm(2520, seed, sigma=0.01, mu=0.0)`.
    2. A radar with no information: random LONG/SHORT every 30 bars from a seeded RNG.
    3. `run_grid("radar_overlay", [{"base": "momentum", "base_params": p, "mode": "gate"} for p in 96 momentum sets], radar=…)`, recorded.
    4. Take the best overlay's `base_params`.
    5. `run_grid("momentum", [best_base, {}])`, the search through the runner.
    6. `certify("momentum", data, grid=[best_base, {}])`.
  - FAST, seeds 1-20: **PASS 4** (seeds 1, 3, 14, 17), FAIL 16. VR-2 allows at most 1 non-FAIL in 20.
  - Default policy, seeds 1, 3, 14 and 17: **PASS**.
    - `n_trials=2`, `families=['momentum']`, flags `[]`.
    - DSR 0.961 / 0.975 / 0.979 / 0.956; PBO 0.008 / 0.001 / 0.087 / 0.004.
    - Saved, and `latest_for(build_strategy("momentum", **params))` returns PASS (version `1+a422c6ee51a1`).
  - The registry holds 96 overlay rows (each a momentum configuration, on these bars) and 2 momentum rows.
  - The same certified returns deflated by 98 trials: DSR 0.404 / 0.485 / 0.515 / 0.382, all FAIL.
- **Impact:**
  - R3r4-01's outcome through the opposite door: "tune the overlay, then certify the base without the radar" (for example because the radar did not help, or for a market with no radar).
  - Noise is certified, stored and admitted by LIVE, with every run recorded in one registry and every flag clear. Ensembles are affected the same way: member parameters tuned inside `ensemble` grids are never trials of the member family.
- **Fix:**
  - When the runner or the engine records a composite's evaluation, also record each member configuration from `families_of` under the member's family, on the same data and bars hashes (for example with source `member`). Then `count`, `params_on` and `bar_sets` see them:
    - the DSR deflates by 98;
    - `search_not_covered` flags 95 momentum sets not covered;
    - a later look at a member counts as a search, as it should.
  - Update §4.8's DSR bullet.
  - Test: p01 B seed 1 must not PASS.

**R3r5-02 (major). The look-ahead audit cannot see state kept outside the instance: a leak behind a module-level memo cache certifies PASS with `lookahead: passed`, and the CI audit reports 0 findings.**
- **Where:**
  - `quant/audit/lookahead.py:306-319`, `:342-357`: each case builds a fresh instance with `factory()`, but every case runs in one process, and the unperturbed base runs first (`:319`). So a cache kept at module or class level serves the base run's features to every perturbed run, and nothing at or before the cut can change.
  - `quant/audit/certify.py:295-307`, `:393-402`: the candidates are evaluated in the same process just before, which fills such a cache too.
  - The contract the audit relies on is not checked: "`prepare` starts a run: a strategy keeps no state from an earlier run" (`strategies/base.py:9-10`). SPEC §4.8 VR-1 says the audit "recompute[s] features, scalers and signals".
- **Repro (p05_audit_state.py, p05b_memo_store.py, p05c_memo_ci_audit.py; the plugin is `plugins/memo_plugin_r5.py`):**
  - The plugin, `centred_memo`:
    - target = sign(centred 21-bar moving average − close). This is the classic honest bug: it uses the next 10 bars.
    - The features are computed once into a module-level dict keyed by (symbol, first bar, last bar, length, window), the usual way to avoid recomputing a ticker's features during a grid search.
  - Data and workflow: `gbm(1500, seed=11, sigma=0.01, mu=0.0)`; `run_grid` over `[{"window": 21}, {"window": 11}]`; certify the same grid.
  - Default policy: **PASS**.
    - DSR 1.000, PBO 0.000, median OOS Sharpe 5.79, Sharpe 5.67.
    - `lookahead: passed`, `parity: passed`, flags `[]`.
  - Saved. A separate `python -I` process computes the same version (`1+cd3924db343e`), and `CertificationStore.latest` returns PASS.
  - Control: the identical rule without the cache (`centred`) FAILs with `lookahead: failed`. `audit_strategy` at cuts 200 and 700 gives 15 findings against 0 with the cache.
  - CI path: `audit_all(strategies=…)` in a fresh process with nothing cached beforehand gives `passed True`, 0 findings. The audit's own base run fills the cache.
  - Round 4's `OracleReader` (p08: a precomputed future-return table built in `__init__`) gets 0 findings for the same reason: its decisions do not come from the frames it is given.
- **Impact:**
  - `lookahead: passed` is the certification's proof of causality (SPEC §4.3 `BarContext`: "the look-ahead audit is what proves a strategy causal").
  - A common caching idiom silently disables it for any leak behind the cache: within a symbol, across symbols, in features or targets. The result is stored and honoured by LIVE.
- **Fix:**
  - Enforce the contract. In a fresh spawned process, snapshot the state reachable outside the instance: mutable containers among the globals of the modules in `code_scope(cls)`, the `__dict__` of the classes in the MRO, and the `cache_info()` of any `functools` caches. Run `prepare` and the event path once, and report a finding ("keeps state outside the instance: the audit cannot vouch") if any of it changed.
  - Alternatively, run the base case and each perturbed case in separate fresh processes.
  - Test with `centred_memo`.

### Minors

**R3r5-03 (minor; R3r4-05 residual). The per-class fingerprint cache hides a helper reload: after one version read, a reloaded helper leaves the version unchanged while the code runs the edited helper.**
- **Where:**
  - `quant/strategies/base.py:389-398`: a cached fingerprint is reused while `_GENERATION` is unchanged, and only a new snapshot bumps it (`:188`).
  - A reload makes no snapshot unless the reloaded module defines a strategy class (`__init_subclass__` → `_observe_loaded`) or something else asks for one.
  - SPEC §4.3 Identity promises that "a class whose helper was reloaded or replaced after the class was defined" is unverifiable.
- **Repro (p02_identity.py #2, fresh `python -I`):**
  - Package `acme_c2`: `rules.py` holds `SIGN = 1`; `strat.py` defines `Helped(Momentum)`, which multiplies its features by `rules.SIGN`.
  - `Helped().version` gives `1+82e2ee03c850`. Then write `SIGN = -1` and `importlib.reload(rules)` (what `%autoreload` does).
  - `Helped().version` is still **`1+82e2ee03c850`** while `rules.SIGN == -1`.
  - An uncached `_fingerprint(Helped)` says `unverifiable-…`, and a fresh process on the edited file gives `1+d871e84f8a2d`.
  - Without the earlier read (#2b), the version is unverifiable, which is correct.
- **Impact:**
  - This is R3r4-05's research-kernel case for helper modules. A notebook that certified once, edits a helper and certifies again files the second certification (made on the edited code) under the first version.
  - A deployment still running the old helper is then admitted under the new code's PASS. `certify` reads the version last (`certify.py:490`), so the first certification is what caches it.
- **Fix:**
  - Store, with each cached fingerprint, the loaded identity of every module in its scope (`id(sys.modules[name].__spec__)`), and recompute on any difference. Or bump the generation whenever such an identity changes.
  - Test: read the version, reload a helper, read it again: unverifiable.

**R3r5-04 (minor). Functions replaced at run time are not part of the fingerprint: a monkeypatched strategy keeps the unpatched version, and `build_strategy` builds the patched class.**
- **Where:**
  - `quant/strategies/base.py:338-355`: `_defined_where_said` skips every function whose `__qualname__` is not under the class's (`:351-352`).
  - `code_scope` (`:412-440`) hashes module source text and never the functions bound at run time.
- **Repro (p02 #5, p02c #5b, fresh children):**
  - **Class methods.** `Momentum.rule` and `Momentum.target_positions` are replaced by inverting wrappers defined in the session.
    - The version is `1+a422c6ee51a1` before, after (cached), and after `_FINGERPRINTS.clear()`.
    - `build_strategy("momentum")` builds the patched class.
  - **A module-level helper.** `quantradar.quant.strategies.mean_reversion.rsi` is replaced by an inverted RSI.
    - The version is `1+a78a013ac02a` before and after (cache cleared).
    - The targets differ on 25 of 400 bars.
- **Impact:**
  - A notebook experiment that patches a strategy or a helper and then certifies and saves files a certification of the patched code under the unpatched code's version.
  - LIVE, running the unpatched code, is admitted by it.
- **Fix:** compare the live functions with the code compiled from the snapshot:
  - Compile `snap.text` and match code objects by qualname, both for every function in the MRO classes' `__dict__` and for the module-level functions of every module in scope.
  - Fail closed on a function the source does not define, or defines differently.
  - This also covers stale `.pyc` files (nit N2) and IPython's in-place `__code__` swaps.

**R3r5-05 (minor). Modules imported dynamically are outside the fingerprint: a plugin that loads its rules with `importlib.import_module` keeps its version when they change.**
- **Where:**
  - `quant/strategies/base.py:272-297`: `_imports` and `_imported` read only static `import` and `from` statements, and the scope BFS follows nothing else (`:436-439`).
  - SPEC §4.3 promises a hash of "every module they import from … their own package".
- **Repro (p02 #7):**
  - `acme_c7/strat.py` does `rules = importlib.import_module("acme_c7.rules")`, and the strategy reads `rules.SIGN`.
  - Fresh processes report version `1+41a36ee312c3` both with `SIGN = 1` and after `rules.py` is edited to `SIGN = -1`. The code runs −1.
  - `code_scope` lists only `acme_c7.strat`, although `_observe_loaded` read `acme_c7.rules` when the class was defined.
- **Impact:** a plugin that picks rule sets or model modules dynamically (a common plugin pattern) carries its certification over to code it did not run.
- **Fix:**
  - Put in scope every loaded module of the class's own top-level package, not only the statically reachable ones. They are already snapshotted.
  - Or fail closed when a loaded module of that package lies outside the static scope.

**R3r5-06 (minor; R3r4-02 residual). A search through the public `run_targets`, followed by one recorded look at each certified candidate, certifies selected noise PASS.**
- **Where:**
  - `backtest/engine.py:288-310`: `run_targets` is public and unrecorded, documented as "unrecorded research".
  - `audit/certify.py:290`: `no_prior_search` is satisfied by any non-certify row for each candidate.
- **Repro (p01 C, p01b):**
  - Steps:
    1. 96 momentum sets through `BacktestEngine(registry=reg).run_targets(s.mask_warmup(s.target_positions(data)), data)`. The registry count stays 0.
    2. One recorded `BacktestEngine(registry=reg).run` of the winner and of the default.
    3. `certify("momentum", grid=[best, {}])`.
  - FAST, seeds 1-8: **PASS 2** (seeds 1, 3), FAIL 6.
  - Default policy, seeds 1 and 3: PASS (DSR 0.961 and 0.975, flags `[]`). Stored, and `latest_for` returns PASS.
  - Round 4's stated case, one look at the winner only (p01 D), now gives `no_prior_search` on 8/8.
- **Impact:**
  - The search must avoid recording, but through a public engine method, not a private flag.
  - Comparing the winner with the default is the routine follow-up that clears the flag.
- **Fix:** make raw-target research leave a trace, then flag it.
  - Record `run_targets` calls as unattributed rows on the bars hash (for example family `<raw>`, source `raw`).
  - WARN (for example `unattributed_research`) when any exist on the certified bars.
  - Alternatively, give `run_targets` a required `strategy_id`.

### Nits

- **N1. SPEC §4.3 still documents the old public opt-out.**
  - The runner bullet (SPEC.md:704) says "`BacktestEngine(record=False)` opts out, and then certification cannot count it".
  - The code makes it private (`_record`, `engine.py:205-224`), and §4.8 says "only the runner's workers can leave a run unrecorded".
- **N2. The stale-bytecode residual is wider than documented.**
  - SPEC §4.3 names only "a stale unchecked-hash `.pyc`". A default (timestamp) `.pyc` goes stale the same way when an edit keeps the size and the mtime second.
  - p02 #6: the second process runs `SIGN = +1` from the stale bytecode under the version of the `SIGN = -1` source (`1+5944c63a453f`), the same version a third process reports while running −1. R3r5-04's fix covers it.
- **N3. A parent package's `__init__` is not hashed** unless the strategy imports it by name.
  - `import a.b.c` adds only `a.b.c` (`base.py:283-297`).
  - p02 #8: editing `acme_c8/__init__.py` changes the behaviour, not the version, and the scope is just `acme_c8.sub.strat`.
- **N4. Certification reports PASS for code whose version is unverifiable.**
  - When a class is unverifiable (a notebook class, or a module run with `runpy`), `certify` still returns PASS under a random version that no lookup will ever match (p05 default-policy run through `runpy`: PASS, then `latest` gives None).
  - This fails safe, but the report misleads. Flag it (`unverifiable_code`, FAIL) in the report.

### Cross-plane notes (out of scope, not judged)

- **The execution plane never delivers radar through `on_radar`.**
  - `ReplayRunner` (`execution/runner.py:97-201`) calls only `prepare` and `on_bar`.
  - The demo (`app/demo.py:196-210`) certifies the overlay, whose candidates run with `on_radar` delivery, and then executes `overlay.with_radar(radar)` with `on_bar`: a held history.
  - Certification never evaluates that combination, and the look-ahead audit refuses held histories. For the built-in overlay, universe parity makes the two equivalent; for a plugin, `on_bar` with a held history is unchecked.
- **`admit` has no data or registry constraint** (round-4 note, unchanged). A PASS made against a throwaway registry (SPEC: "another registry … cannot be counted") or on synthetic data admits LIVE. `trial_registry` and `data_hash` are stored but not consulted.
- **`execution/modes.py` changed during this review** (17:44Z); the store lookup in `admit` is unchanged.

## Are the tests meaningful?

Mostly yes. Each round-4 regression test would fail on the round-4 code as that report describes it:
- `test_an_overlay_over_a_tuned_base_is_deflated_by_the_base_search`: `n_trials` was 2;
- `test_an_ensemble_of_tuned_members_counts_every_member_family`;
- `test_a_member_configuration_no_search_evaluated_is_flagged`;
- `test_every_evaluation_records_the_bars_it_ran_on`: migration 4;
- `test_an_unrecorded_search_and_one_look_at_the_winner_is_flagged`: (b6);
- `test_a_symbol_the_radar_never_moves_fails_the_certification`;
- `test_a_plugin_whose_paths_disagree_fails_on_what_live_runs`: it also checks that the certified Sharpe is the event path's;
- `test_a_file_replaced_under_a_running_process_does_not_change_its_version`;
- `test_a_sourceless_helper_makes_the_version_unverifiable`;
- `test_code_not_written_in_its_module_is_unverifiable`;
- `test_a_leak_across_symbols_fails_the_audit`;
- `test_a_causal_strategy_is_never_asked_to_decide_on_perturbed_bars`;
- `test_one_special_session_does_not_make_an_equity_calendar_24_7`;
- `test_a_history_held_under_any_name_is_found`.

The round-1 file's `test_a_strategy_version_follows_its_code` covers a reload of the strategy's own module. `test_a_version_is_the_same_in_every_process` guards LIVE's admission of unchanged code.

**Weaker than they look:**
- `test_raw_target_backtests_are_unrecorded_research` asserts that nothing is recorded and that the docstring says "unrecorded". It documents the residual behind R3r5-06; it does not test a defence.
- `test_vr2_seed_panel` passes at the margin on the random-walk side: 19 FAIL plus 1 WARN (p06 V). It is deterministic, so this is not flaky, but any change that turns one more seed into a WARN breaks it.

**Gaps the findings fall through:**
- no test searches a member family through a composite and then certifies the member (R3r5-01);
- no test keeps state outside the instance (R3r5-02);
- no test reloads a helper after a version read (R3r5-03), monkeypatches a strategy or a helper (R3r5-04), or imports a module dynamically (R3r5-05);
- no test searches through `run_targets` and then looks at every candidate (R3r5-06).

## Gates

Every command ran as `export UV_SYSTEM_CERTS=1; unset UV_NATIVE_TLS; uv run --offline …` from the repo root, Dec 20 between 17:38Z and 17:59Z. Logs are in `/tmp/qr_review_p3r5/gates/`.

| Command | Exit | Result |
|---|---|---|
| `ruff check .` | 0 | All checks passed |
| `ruff format --check .` | 0 | 292 files already formatted |
| `mypy src tools/pytest-qr-netguard/src` | 0 | No issues in 151 source files |
| `lint-imports` | 0 | 4 contracts kept, 0 broken |
| `python scripts/scan_secrets.py --all` | 0 | 399 files scanned: clean |
| `python3 -I .agent/validate_ledger.py` | 0 | 71 tasks across phases 0-5, 18 passing: OK |
| `pytest -q -p no:randomly tests/quant` | 0 | 226 passed, 1 skipped (torch), 1 deselected (slow); 138 s. The VR-2 panel is included |
| `pytest -q -p no:randomly` | **1** | 1179 passed, **413 failed**, 1 skipped, 1 deselected, 201 xfailed; 241 s. See below |
| `QR_DATA_DIR=<scratch> quantradar backtest audit --lookahead` | 0 | 18 subjects, 0 findings, 0 errors; cuts `[1, 10, 100, 243, 277, 449, 460, 572, 764, 898]` |

The full-suite failures are all outside Phase 3, with none in `tests/quant`:
- `tests/test_guardrail_proposals.py`: 290;
- `tests/test_claude_hooks.py`: 123.

They are of the kind "no guard_bash.py hook in .agent/guardrail-proposals/round7/settings.json". A concurrent session created `round7/` at 17:48Z and edited both test files during the run (17:55Z, 17:57Z).

## Probes (`/tmp/qr_review_p3r5/`)

| Probe | What it shows |
|---|---|
| `common.py` | Absolute scratch `QR_DATA_DIR`, fresh registries, a signal helper, a no-information radar, the FAST policy |
| `p01_search.py` (A-D; `p01_*_fast.out`), `p01b_default_store.py` | A: R3r4-01 re-run, 8/8 FAIL. B: member search through the overlay, PASS 4/20 (R3r5-01). C: `run_targets` search plus a look at each candidate, PASS 2/8 (R3r5-06). D: one look, `no_prior_search` 8/8. b: the PASS seeds of B and C under the default policy, stored and read back |
| `p02_identity.py`, `p02b_identity_lazy.py`, `p02c_identity_module_patch.py`; package trees in `pkgs/` | Identity in fresh children. #1 own-module reload, #3 file replaced, #4 sourceless helper and #9 lazy helper are correct. #2 helper reload hidden by the cache (R3r5-03). #5/#5b monkeypatches (R3r5-04). #7 dynamic import (R3r5-05). #6 stale timestamp `.pyc` (N2). #8 parent `__init__` (N3). N2 scopes |
| `p03_r4_radar_rerun.py` (round-4 `p03b`, unchanged) | R1-R3 radar coverage; R4 per-symbol influence FAIL; R5/R6 parity FAIL |
| `p05_audit_state.py`, `p05b_memo_store.py`, `p05c_memo_ci_audit.py`, `plugins/memo_plugin_r5.py` | R3r5-02: the memo-cached centred-MA leak PASSes (FAST and default), is stored and read back from another process, and gets 0 findings in CI's `audit_all`; the uncached control FAILs |
| `p06_honest.py` | VR-2 panel margins (20/20 PASS planted, 19 FAIL + 1 WARN random walk); honest overlay 4/4 PASS; honest ensemble 3/3 PASS |
| `p08_r4_nits_rerun.py` (round-4 `p08`, unchanged) | Cross-symbol leak FAIL (R3r4-06); `OracleReader` 0 findings; N-b 0 sign flips; N-e duplicates |
| `p10_migration4.py` | Migration 4 under 4 concurrent writers plus a certification: 200/200 rows, schema 1-4, pre-migration rows matched by bars |
| `gates/` | Gate logs and exit codes; `snapshot_start.sha256` is the tree snapshot |

VERDICT: CHANGES
