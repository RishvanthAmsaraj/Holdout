# Phase 3 cold review, round 6

Scope: `src/quantradar/quant/**`, `src/quantradar/app/cli_quant.py`, `tests/quant/**` (the round-1 to round-5 review tests included), `config/certification.yaml`, SPEC §4.3 (the `quant` block) and §4.8, and how a stored certification is consumed (`execution/modes.py` `admit`, read only). Previous round: `.agent/reviews/phase3-round5.md` (majors R3r5-01, R3r5-02; minors R3r5-03..06; nits N1..N4).

## Summary

**Verdict: CHANGES.** 1 blocker, 2 majors, 4 minors, 3 nits, and four cross-plane notes.

**Blocker:**
- **R3r6-01. The look-ahead audit never looks at an intent's prices.**
  - A plugin whose take-profit is the next bar's high (`high.shift(-1)` written for `high.shift(1)`) certifies PASS on a driftless random walk: Sharpe 8.6, `lookahead: passed`, `parity: passed`, no flags.
  - It passes on 8 of 8 seeds (FAST) and under the default policy. The stored PASS is what LIVE's lookup returns from a separate process.
  - The audit, the parity check and the state check compare targets and prepared features only. The engine fills at the intent's prices. This gap predates round 6.

**Majors:**
- **R3r6-02 (R3r5-02 residual). The state check cannot see a cache on disk.**
  - The round-5 leak (a centred moving average), with its features cached in files keyed by symbol and dates, certifies PASS under the default policy (Sharpe 5.67, `lookahead: passed`). The CI audit reports 0 findings.
  - The fresh processes share the disk with the research that warmed the cache. SPEC's "a memo cache keyed by symbol and dates fails" is false for this cache.
- **R3r6-03 (R3r5-04 residual). Patched module data, and helpers rebound or wrapped, keep the version.**
  - Certify with `DIRECTION = +1` patched in (PASS). A fresh, unpatched process (`DIRECTION = -1`, which trades against the signal) computes the same version, and `latest` returns PASS.
  - The unpatched code certified on its own FAILs. Five patch forms keep the version, `functools.partial` of a notebook function among them.

**Round 5, finding by finding:**

| Id | Status | Evidence (probe) |
|---|---|---|
| R3r5-01 member searched through a composite | **fixed for new rows** (residual R3r6-05) | `r5/p01_B_fast.out` (re-run): seeds 1-20 FAST, **20 FAIL** (round 5: PASS 4/20). Every seed has `n_trials=96` and `search_not_covered`, with DSR 0.001-0.518. On a registry written before migration 5 the same search PASSes 4/4 (p16 U) |
| R3r5-02 state outside the instance | **partly fixed** (residual R3r6-02) | `r5/p05b.out`: the memo plugin FAILs `state_outside_instance` under the default policy; `latest` from a separate process: FAIL. `r5/p05c.out`: the CI audit finds it (1 finding). p19: six checks from six threads all answer correctly. A cache on disk passes (R3r6-02) |
| R3r5-03 helper reload after a version read | **fixed** | `r5/p02_identity.out` #2: the version after the reload is `1+unverifiable-…`, and a fresh process gives a new version. `r5/p02b_identity_lazy.out` #9: a lazy helper replaced after admission is unverifiable |
| R3r5-04 monkeypatched functions | **partly fixed** (residual R3r6-03) | `r5/p02_identity.out` #5 and `r5/p02c.out` #5b: a method or module helper patched with a session function is unverifiable. Constants, rebinding, `partial`, in-place mutation and `__defaults__` are not (p13) |
| R3r5-05 dynamic imports | **fixed** | `r5/p02_identity.out` #7: after the rules module is edited, the version changes (`1+97a9eb7e9f77` → `1+eefa3a99f103`). A test covers computed names (unverifiable) |
| R3r5-06 raw-target search | **partly fixed** (residual R3r6-04) | `r5/p01_C_fast.out`: seeds 1-8 give **WARN 2** (`unattributed_research`) and FAIL 6 (round 5: PASS 2). `admit` needs PASS. The same search on the same bars plus one column: PASS 2/8 (p17) |
| N1 SPEC runner text | **fixed in §4.3**; §4.8 still stale (new N1) | SPEC.md:704 is current. SPEC.md:886 still calls `run_targets` "unrecorded research" |
| N2 stale bytecode | **fixed** (new false positive: R3r6-06) | `r5/p02_identity.out` #6: a stale timestamp `.pyc` makes the version unverifiable |
| N3 parent `__init__` | **fixed** | `r5/p02_identity.out` #8: editing `acme_c8/__init__.py` changes the version |
| N4 PASS for unverifiable code | **fixed** | `certify.py:449-460` FAILs `unverifiable_code`, and `test_a_certification_of_unverifiable_code_fails` covers it |

**What holds, confirmed by probes:**
- **VR-2** (`r5/p06_honest.out` V, the default policy): planted signal PASS 20/20 (DSR ≥ 0.999, PBO ≤ 0.003); random walk FAIL 19/20 (seed 2: WARN, DSR 0.961, PBO 0.225). This is unchanged from round 5, and `test_vr2_seed_panel` passes.
- **Honest strategies still PASS through the documented workflows, state check included** (p06 H and E):
  - the overlay with its member search covered: 4/4 PASS, 12 trials;
  - the ensemble: 3/3 PASS, 14 trials.
- **Built-ins.** The CLI look-ahead audit, which now runs the state check per strategy, covers 18 subjects with 0 findings and 0 errors.
- **Migration 5 is safe under concurrency** (p16 M):
  - a schema-4 registry was opened by 4 processes at once, each recording 30 overlay runs, with a certification alongside;
  - result: 120/120 overlay rows, 120/120 member rows, schema 1-5.
- **The helper interpreter** (p15, p19):
  - It loads 703 modules before any task: NumPy, pandas, pydantic, and of quantradar only `core.{clock,events,ids,types}`, `quant.strategies.base` and `quant.audit.lookahead`.
  - It lives as long as the research process, and exits with it, even when that process forked a child that outlives it.
  - Concurrent checks from threads are serialised and correct.

## Scope and method

- **Reading.** I read CLAUDE.md, SPEC §4.3 (`quant`) and §4.8, and the round-5 report. I read every in-scope file changed since round 5 in full:
  - `strategies/base.py`, `audit/lookahead.py`, `audit/certify.py`, `audit/trials.py`, `runner.py`, `backtest/engine.py`;
  - `tests/quant/test_review_phase3_round5.py`, and the changed test in `test_review_phase3_round4.py`.
  - I also read `admit` in `execution/modes.py` (it admits only `PASS`) and the intent builder in `execution/runner.py`.
- **Changed since round 5.** I compared my start snapshot with round 5's:
  - in scope: `base.py`, `lookahead.py`, `certify.py`, `trials.py`, `runner.py`, `engine.py`, `config/certification.yaml`, SPEC.md, the round-4 test file, and the new round-5 test file;
  - out of scope: `execution/modes.py` and CLAUDE.md.
- **Probes.** All are in `/tmp/qr_review_p3r6/` and run with `uv run --offline python <probe>` from the repo root.
  - `common.py` points `QR_DATA_DIR` at an absolute scratch directory under `/tmp/qr_review_p3r6/data/`. Children get an explicit scratch `QR_DATA_DIR`, and no `PYTHONPATH` is set.
  - Round 5's probes were copied to `/tmp/qr_review_p3r6/r5/`, with their paths moved under `/tmp/qr_review_p3r6/`, and re-run there.
  - Plugins are registered the way the tests register theirs (replacing `strategy_classes`), in the certifying process and in every read-back child.
  - FAST means `lookahead_cuts=1`. Every PASS that matters was re-run under the default policy, saved to a `CertificationStore`, and read back with `latest`/`latest_for` (what `admit` calls). Where identity matters, the read-back happens in a separate `python -I` process.
- **What I left alone.**
  - I modified no repository file except this report.
  - I did not read `legacy/`, `.env*`, `secrets/`, `.claude/**`, `tests/_netguard.py` or `tools/pytest-qr-netguard/**`.
  - Nothing reached the network. After the probes and gates, the repository has no `data/`, `research/` or `trials.db`.
  - Every process I started has ended; helper interpreters exit with their parent, and I checked `/proc` at the end.

**Tree changes during the review.**
- At 00:04Z (Dec 21) I took a sha256 snapshot of 69 files: the in-scope code, tests and config, plus SPEC.md, CLAUDE.md and `execution/modes.py` (`/tmp/qr_review_p3r6/snapshot_start.sha256`).
- A usage limit then paused the session until 04:33Z. At 04:33Z all 69 files matched the snapshot.
- At the end (04:59Z, `snapshot_end.sha256`), 67 files still matched. SPEC.md and CLAUDE.md had changed at 04:54Z, during my full-suite run; the concurrent Phase 1 session edits SPEC §4.1/§4.11 and CLAUDE.md.
  - Every SPEC section heading up to §4.9 is still on the same line (§4.3 at 572, §4.8 at 878, §4.9 at 912).
  - Every sentence this report cites (SPEC.md:688, 690, 704, 882, 886) is unchanged.
- Outside the snapshot, `pyproject.toml` and `uv.lock` changed at 00:08Z (Phase 1 CI work: `hatchling` in the dev group, re-locked offline). `uv run --offline` worked unchanged.
- At the end, the only quantradar processes running belonged to the other session's gate run (`/tmp/run_gates_p1r9.sh`: a pytest and its state-check helpers). I left them alone.

## Findings

### Blockers

**R3r6-01 (blocker). The look-ahead audit compares targets and prepared features, never an intent's prices, so a take-profit set at the next bar's high certifies PASS on a random walk (`quant/strategies/base.py:1068-1102`, `:1129-1168`; `quant/audit/lookahead.py:296-387`, `:470-484`).**
- **Where:**
  - The replays keep only `intent.target_weight` (`base.py:1100`, `:1166`). `order_type`, `limit_price`, `stop_price`, `stop_loss` and `take_profit` are dropped.
  - `audit_universe` compares prepared features and those target paths (`lookahead.py:340-386`). The state check compares the same outputs (`_run_outputs`, `:470-484`), and so does the parity check.
  - The engine fills at those prices (`backtest/engine.py:396-406`; the loop's protective exits), and the certified returns come from that event path (`certify.py:324`).
  - `StrategyIntent` documents the levels as part of the contract (`base.py:757-762`). SPEC §4.3 (SPEC.md:690) says "the look-ahead audit is what proves a strategy causal".
- **Repro** (`p12_price_leak.py`; plugin `plugins/dip_tp_r6.py`):
  - **The plugin:**
    - It buys the dip: after a close below the previous one, it goes long at the next open with a take-profit at "yesterday's high", and closes after `hold` bars.
    - The bug is the classic pandas sign error: `frame["high"].shift(-1)` (the next bar's high) instead of `shift(1)`.
    - The levels are per-run state set in `prepare`, as the built-in overlay keeps its own (`radar_overlay.py:183`); they are not features. The targets are causal, and `check_parity` passes.
  - **Anatomy** (`gbm(2520, seed=1, sigma=0.01, mu=0.0)`; `p12_anatomy.out`):
    - `audit_strategy` over 10 cuts (1 to 2251), with every perturbation: **0 findings**.
    - `state_carryover`: None.
    - Engine: 1279 closed trades, 1100 winners, Sharpe **8.61**. The same targets without the levels: Sharpe −0.32.
  - **Workflow:** `run_grid("dip_tp_r6", [{"drop": 0.0}, {"drop": 0.01}], data)`, then `certify` with the same grid.
    - FAST, seeds 1-8: **PASS 8/8** (DSR 1.000, PBO 0.000, Sharpe 8.6-9.0, `lookahead: passed`, `parity: passed`, flags `[]`; `p12_fast.out`).
    - Default policy, seeds 1 and 2: **PASS**. The report is saved, and a separate `python -I` process computes the same version (`1+6a1143063309`); `latest` returns **PASS** (`p12_default.out`).
    - CI: `audit_all` on the plugin passes with 0 findings (`p12_ci.out`).
- **Impact:**
  - A leaking strategy is certified under the default policy through the documented workflow (runner search, then the same grid certified), stored, and honoured by LIVE's lookup.
  - The plugin needs no state kept across runs, no private attribute and no deliberate cheating: one shifted series, used as an order level.
  - The same lines drop limit, stop and stop-loss prices, so a leak in any of them is invisible too. I found this by reading; only the take-profit case was run.
  - No earlier round tested intent prices. Round 1 checked only that protective exits fill inside the bar's range.
- **Fix:**
  - Record the full decision per bar and symbol in the replays: target, order type, limit, stop, stop-loss and take-profit (NaN when absent).
  - Have `audit_universe`, `_run_outputs` and `universe_parity` compare all of them at or before the cut.
  - Test with this plugin and with a limit-price variant.
  - Say in SPEC §4.8 VR-1 that the audit covers order prices and protective levels as well as targets.

### Majors

**R3r6-02 (major; R3r5-02 residual). The state check's fresh processes share the disk with everything before them, so the round-5 leak behind an on-disk feature cache certifies PASS (`quant/audit/lookahead.py:487-514`, `:642-654`, `:674-728`; `quant/audit/certify.py:433-447`).**
- **Where:**
  - The check assumes "a process that holds nothing of this one's memory" (`lookahead.py:642-643`). A cache in files, or in any store outside the process, is shared by the research process, the helper's children and every later process.
  - The runner search, the candidates' evaluation and the in-process audit fill the cache from the unperturbed bars. Both fresh runs then read the same entry, so they agree.
  - SPEC §4.8 VR-1 (SPEC.md:882) says "A memo cache keyed by symbol and dates fails". So does the module docstring (`lookahead.py:32-38`).
- **Repro** (`p11_disk_cache.py`; plugin `plugins/disk_memo_r6.py`):
  - **The plugin:**
    - `centred_disk_r6` is round 5's centred-moving-average leak, with its features saved as `.npy` files keyed by (symbol, first bar, last bar, length, window).
    - That is the usual way to share features across the runner's worker processes (the runner spawns them) or across sessions.
    - `centred_nocache_r6` is the same rule without the cache.
  - **The checks** (`p11_carry.out`):
    - `state_carryover` returns None whether the cache is empty or warm at the start.
    - `audit_strategy` at cuts 200 and 700: **0 findings** (uncached: 15).
  - **Certification** (`gbm(1500, seed=11, sigma=0.01, mu=0.0)`; runner search of `[{window: 21}, {window: 11}]`, then the same grid certified):
    - FAST: **PASS** (Sharpe 5.67, DSR 1.000, `lookahead: passed`); the uncached rule FAILs with `lookahead: failed` (`p11_fast.out`).
    - Default policy: **PASS**. The report is saved; a separate `python -I` process gives the same version (`1+e1336392cfa7`), and `latest` returns **PASS** (`p11_default.out`).
    - CI: `audit_all` reports 0 findings (uncached: 42; `p11_ci.out`).
- **Impact:** R3r5-02's outcome for any cache that outlives the process: a disk memo, `joblib.Memory`, a feature store keyed by dates. I rate it major, as round 5 rated R3r5-02: the plugin keeps state across runs, which the contract forbids. But the guarantee SPEC now states is false.
- **Fix:**
  - Break the identity a cache can key on.
    - Give each fresh task its own never-seen symbol labels, with radar signals relabelled to match. Then no cache keyed by symbol can carry an entry from earlier research, or from one task to the other.
    - Do the same per case in `audit_universe`.
    - A strategy whose output depends on the symbol's name would then differ between tasks. Accept that, and report it as a finding.
  - Otherwise, document that only content-keyed caches are safe.
  - Add a test with an on-disk memo.

**R3r6-03 (major; R3r5-04 residual). A module's data, and helpers rebound or wrapped, are outside the version: certified with a patched setting, the unpatched code is admitted (`quant/strategies/base.py:574-583`, `:627-674`, `:677-692`).**
- **Where:**
  - `_live_code` checks only Python functions. Anything else it reaches is skipped as data (`:651-653`): constants, dict contents, a `functools.partial` (`_python_function` returns None for it, `:574-583`), any callable object.
  - A function is accepted if its code appears anywhere in its module's source under its qualname (`:662`), not only where the source binds it. `__defaults__` are not compared.
  - `_live_state` notices the rebinding (`:419-423`, `:677-692`), but then reruns the same walk, which gives the same hash.
  - SPEC §4.3 Identity (SPEC.md:688) says "a method or helper patched in from a notebook, a script or a test … are unverifiable, and the version is checked again whenever a binding changes". Its residuals name dispatch tables, instance attributes and decorators that return non-functions, not these cases.
- **Repro** (`p13_identity.py`; package `pkgs/k/acme_r6k`; fresh `python -I` children):
  - **#1** (`p13_case1.out`). Five patches keep the version `1+9a26d69449ab`: before, after (cached) and with the cache cleared. Meanwhile the targets change on 600 of 600 bars.
    - `m.DIRECTION = 1`;
    - `m.TRANSFORM = m.same`;
    - `m.TRANSFORM = functools.partial(session_fn, s=1)`;
    - `m.SCALE["k"] = -1.0`;
    - `m.flip.__defaults__ = (1,)`.
    - Control: `m.TRANSFORM = lambda x: x` is unverifiable.
  - **#2** (`p13_case2.out`). Certify `signed_r6` under the default policy, on a planted signal (2520 bars, seed 3) after the VR-2 four-feature search.
    - In a process that set `m.DIRECTION = 1`: **PASS**, Sharpe 2.39, version `1+9a26d69449ab`; saved.
    - A fresh, unpatched process (`DIRECTION = -1`: it trades against the signal) computes **`1+9a26d69449ab`**, and `latest` returns **PASS**.
    - The unpatched code certified on its own: **FAIL** (DSR 0.227, PBO 0.45, median OOS Sharpe −0.004).
- **Impact:**
  - A notebook that tries a setting, then certifies and saves, files the PASS under the version of the code as written. LIVE (a fresh process) is then admitted for behaviour that was never certified and fails on its own.
  - Round 5 rated this route minor (R3r5-04). I rate the residual major because the fix now documents the guarantee, and it is false in a way that matters: a LIVE admission.
- **Fix:**
  - When a scope module finishes importing, snapshot its module-level bindings: identity, plus a content hash for JSON-able values and containers.
  - Make any later rebinding or mutation unverifiable, as a reload is.
  - Require each function reached to be the object its source binds, with `__defaults__`, `__kwdefaults__` and closure cells unchanged.
  - Treat any non-function callable reached (a partial, a callable instance) as unverifiable unless it and what it wraps come from versioned files.

### Minors

**R3r6-04 (minor; R3r5-06 residual). `unattributed_research` matches raw research by a fingerprint of every column, so the same raw search on the same market data with one more column, or on its first 80%, leaves no trace (`quant/backtest/engine.py:292-316`, `quant/audit/certify.py:360-363`, `quant/audit/trials.py:129-148`).**
- **Repro** (`p17_raw_variants.py`):
  - **X:** 96 momentum sets through `run_targets` on `data.assign(ret=close.pct_change())`, then one recorded look at each candidate on the bars, then certify `[best, {}]`. FAST seeds 1-8: **PASS 2** (seeds 1 and 3: DSR 0.961 and 0.975, round 5's C numbers), flags `[]`.
  - **S:** the same search on the first 2016 of the 2520 bars. FAST seeds 1-8: **PASS 1** (seed 3).
  - Each registry holds 96 raw rows.
  - Default policy: X seeds 1 and 3, and S seed 3, **PASS**; stored, and `latest_for` returns PASS (`p17_*_default.out`).
- **Impact:** R3r5-06's outcome, through two routine moves: a notebook frame with an analysis column, or an in-sample split.
- **Fix:**
  - Match raw research by the market data, not by the frame. Record the per-symbol OHLCV and timestamp fingerprint the engine actually uses.
  - Flag raw rows whose bars overlap the certified bars.
  - Or give `run_targets` a required `strategy_id`.

**R3r6-05 (minor; R3r5-01 residual). Composite searches recorded before migration 5 have no member rows, and nothing tells certification so: on an upgraded registry, round 5's repro PASSes again (`quant/audit/trials.py:95-101`, `quant/audit/certify.py:305-357`).**
- **Repro** (`p16_members.py` U):
  - Round 5's B search (96 overlay sets over momentum's grid, random radar), with its member rows deleted: that is what the round-5 code wrote, and migration 5 only adds a column.
  - Then `run_grid("momentum", [best, {}])` and certify.
  - FAST, seeds 1, 3, 14 and 17 (round 5's PASS seeds): **PASS 4/4**, `n_trials=2`, flags `[]`.
  - Default policy, seed 1: **PASS**, stored, and `latest_for` returns PASS.
- **Impact:** every registry written before the upgrade keeps the R3r5-01 hole for the searches already in it.
- **Fix:**
  - For composite rows without member rows, derive the member configurations at read time from `params_json` (`members_of`).
  - Or backfill them once, in Python, the first time a registry is opened after migration 5.
  - At least WARN when composite rows on the certified bars carry no member rows.

**R3r6-06 (minor). Honest code that the identity walk refuses: an `attrs` helper class, and a `.pyc` rewritten by another process before the first version read (`quant/strategies/base.py:517-549`, `:651-663`).**
- **Repro** (`p18_identity_false_positives.py`, fresh children):
  - **A.** A plugin whose helper is an `@attrs.define` class (attrs 26.1.0 is installed here). `Boxed().version` is `1+unverifiable-…` on every read.
    - attrs generates its methods by exec'ing text (filename `<attrs generated …>`), and `_live_code` rejects that code.
    - Control B, a dataclass with `__post_init__` and a default factory, has a stable version.
  - **C.** Three steps:
    1. Process A imports plugin v1 and reads no version.
    2. The helper file is edited, and process B imports it, so Python rewrites the `.pyc`.
    3. A then reads its version for the first time.
    - Result: `1+unverifiable-…`, twice, with different values. A still runs v1 (`SIGN = 1`), and a fresh v1 process says `1+c842f77d8576`.
    - The cause: `_bytecode_matches` reads `spec.cached` when it is first asked, not when the module was loaded.
- **Impact:**
  - This fails closed: nothing is admitted wrongly.
  - But an honest plugin that uses attrs can never be certified.
  - A long-running process whose first version read comes after a deployment rewrote a `.pyc` refuses its strategies.
  - It contradicts SPEC's "a file replaced under a running process changes nothing until it is reloaded".
  - The FAIL reason sends the user the wrong way in both cases: "keep the strategy in a module and certify it from a fresh process".
- **Fix:**
  - Accept generated code whose generator is versioned and whose class source is hashed, as `_members` already does for dataclasses.
  - Read the bytecode when the module is snapshotted, or rely on the live-code comparison, which already catches stale bytecode in every function reached.
  - Name the unverifiable module or function in the reason.

**R3r6-07 (minor). Every `version` read walks every loaded module and every binding in scope (1-6 ms), and any import anywhere makes the next read redo the whole scope walk (46-219 ms). The execution runner reads `version` once per intent (`quant/strategies/base.py:419-423`, `:677-692`).**
- **Repro** (`p14_version_perf.py`):
  - Cached reads, with 1461 modules loaded: momentum 1.0 ms, radar_overlay 2.2 ms, ensemble 4.1 ms.
  - With scipy and sklearn also loaded (1848 modules): 1.5, 3.2 and 5.9 ms.
  - The first read after importing any module: momentum 46-49 ms, ensemble 179-219 ms.
  - `execution/runner.py:209` builds each intent event with `strategy.version`.
- **Impact:** latency on the order path that grows with the process. A lazy import mid-session (a broker SDK, a report) adds about 0.2 s to the next intent of a composite. There is no correctness issue.
- **Fix:**
  - Check only the scope modules' identities and the bindings the walk actually read, not all of `sys.modules`.
  - Or let the execution plane read the version once at admission, and re-check it at a lower rate.

### Nits

- **N1.** SPEC §4.8's DSR bullet (SPEC.md:886) still says "raw-target backtests (`run_targets`) are unrecorded research". That contradicts §4.3's runner bullet and the code, which records them under `(raw targets)` and flags them.
- **N2. A state check that times out pays the timeout twice, and leaves a zombie.**
  - The two tasks run one after the other through one helper, so a strategy that is slow in a fresh process costs 2 × 600 s by default before `state_unchecked`.
  - The killed helper stays a zombie of the research process until its next subprocess call (`p15_timeout.out`: 10.0 s for 2 × 5 s, then a `Z` process, reaped by the next check).
  - Fix: `proc.wait()` after `killpg`, and one deadline for both tasks.
- **N3. Nested composites count trials twice.**
  - Member rows name only the outermost composite (`member_of`).
  - After an ensemble search of 3 overlay configurations, certifying an overlay counts 6 trials: 3 overlay and 3 momentum (`p16_N.out`). A direct overlay search counts 3.
  - This errs on the safe side, but an honest nested workflow is deflated twice.

### Cross-plane notes (out of scope, not judged)

- `execution/runner.py:209` reads `strategy.version` for every intent. R3r6-07 measures what that costs.
- `admit` (`execution/modes.py:232-278`) admits only `PASS`. So every WARN flag (`unattributed_research`, `state_unchecked`, `no_prior_search`) blocks LIVE without an override. That is why R3r5-06's direct route is closed.
- `admit` still has no data or registry constraint (the round-4 and round-5 note). A PASS made against a throwaway registry, or on synthetic data, admits LIVE.
- `execution/modes.py` changed between round 5 and this review. `admit` still calls `latest(id, version, params, asset_class=…)` under the default policy hash.

## Are the tests meaningful?

Mostly, yes. Each round-5 regression test would fail with its fix reverted. I judged this by reading each test against the code it guards; I did not revert code in the repository.
- `test_a_base_tuned_through_an_overlay_deflates_the_bases_certification`: without member rows, `n_trials` is 2, not ≥ 12.
- `test_a_composite_counts_its_own_evaluations_once`: it pins `count_all == 6`, so neither double counting nor missing member rows gets through.
- `test_a_search_through_raw_targets_is_flagged`: no flag without raw rows.
- `test_state_kept_outside_the_instance_is_found_in_fresh_processes`, `test_a_strategy_that_keeps_state_outside_its_instance_cannot_be_certified` and `test_the_ci_audit_runs_the_state_check`: the state check itself, including a cache warmed in the test's own process.
- `test_a_strategy_no_fresh_process_can_rebuild_is_capped_at_warn` and `test_a_script_without_a_main_guard_cannot_warm_the_check`: the `multiprocessing` trap.
- `test_a_helper_reloaded_after_a_version_read_changes_the_version`, `test_a_patched_method_or_helper_changes_the_version`, `test_a_function_whose_code_was_swapped_in_place_is_unverifiable`, `test_modules_a_plugin_loads_by_name_are_part_of_its_version` and `test_a_parent_packages_init_is_part_of_the_version`: R3r5-03/04/05 and N3.
- `test_a_certification_of_unverifiable_code_fails`: N4.

**Weaker than they look:**
- The state-check tests use only an in-memory memo, and the patch tests only functions defined in the test. Both residuals (R3r6-02, R3r6-03) sit just outside what they try.
- `test_a_composite_counts_its_own_evaluations_once` builds a fresh registry, never an upgraded one (R3r6-05).
- `test_vr2_seed_panel` still passes at the margin on the random-walk side (19 FAIL + 1 WARN).

**Gaps the findings fall through:**
- no test changes an intent's prices or levels in the audit (R3r6-01);
- no test caches outside the process (R3r6-02);
- no test patches data, rebinds a helper or wraps one in `partial` (R3r6-03);
- no test runs raw research on a different frame of the same bars (R3r6-04);
- no test opens a registry written before migration 5 (R3r6-05);
- no test uses `attrs`, or a `.pyc` rewritten by another process (R3r6-06).

## Gates

Every command ran as `export UV_SYSTEM_CERTS=1; unset UV_NATIVE_TLS; uv run --offline …` from the repo root, on Dec 21 from 04:48Z, through `/tmp/qr_review_p3r6/gates/run_gates.sh`. Logs and timings are in `/tmp/qr_review_p3r6/gates/`.

| Command | Time | Exit | Result |
|---|---|---|---|
| `ruff check .` | 04:48:57Z, <1 s | 0 | All checks passed |
| `ruff format --check .` | 04:48:57Z, <1 s | 0 | 299 files already formatted |
| `mypy src tools/pytest-qr-netguard/src` | 04:48:57Z, <1 s (cached) | 0 | No issues in 152 source files |
| `lint-imports` | 04:48:57Z, <1 s | 0 | 4 contracts kept, 0 broken |
| `python scripts/scan_secrets.py --all` | 04:48:57Z, 2 s | 0 | 408 files scanned: clean |
| `python3 -I .agent/validate_ledger.py` | 04:48:59Z, <1 s | 0 | 71 tasks across phases 0-5, 18 passing: OK |
| `pytest -q -p no:randomly tests/quant` | 04:48:59Z, 195 s | 0 | 240 passed, 1 skipped (torch), 1 deselected (slow). The VR-2 panel is included |
| `QR_DATA_DIR=<scratch> quantradar backtest audit --lookahead` | 04:52:14Z, 24 s | 0 | 18 subjects, 0 findings, 0 errors; cuts `[1, 10, 100, 243, 277, 449, 460, 572, 764, 898]`; state check included |
| `pytest -q -p no:randomly` | 04:52:38Z, 327 s | 0 | 1738 passed, 1 skipped, 1 deselected, 239 xfailed. Nothing failed, Phase 1 files included |

## Probes (`/tmp/qr_review_p3r6/`)

| Probe | What it shows |
|---|---|
| `common.py` | Absolute scratch `QR_DATA_DIR`, fresh registries, test-style plugin registration, a no-information radar, the FAST policy |
| `p11_disk_cache.py`, `plugins/disk_memo_r6.py` (`p11_*.out`) | R3r6-02. The on-disk memo passes the state check (cold and warm cache) and the audit (0 findings vs 15). Certified PASS under FAST and the default policy, stored, read back PASS in another process; CI audit 0 findings (42 uncached) |
| `p12_price_leak.py`, `plugins/dip_tp_r6.py` (`p12_*.out`) | R3r6-01. Take-profit at the next bar's high. Audit 0 findings over 10 cuts, state check None, Sharpe 8.61. PASS 8/8 FAST and under the default policy, stored, read back PASS in another process; CI audit 0 findings |
| `p13_identity.py`, `pkgs/k/acme_r6k` (`p13_case*.out`) | R3r6-03. Five patch forms keep the version. Certified with a patched constant (PASS); the unpatched code reads PASS from a fresh process, and FAILs on its own |
| `p14_version_perf.py` (`.out`) | R3r6-07. Cost of `version` reads, cached and after an import |
| `p15_helper_process.py`, `plugins/slow_r6.py` (`p15_*.out`) | What the helper imports; its lifetime with and without a forked child; a timed-out check (10 s for 2 × 5 s, a zombie until the next check) |
| `p16_members.py` (`p16_U.out`, `p16_M.out`, `p16_N.out`) | U: R3r6-05 on an upgraded registry, PASS 4/4. M: migration 5 under 4 writers plus a certification. N: nested composites count twice (N3) |
| `p17_raw_variants.py` (`p17_*.out`) | R3r6-04. Raw search on the frame plus a column (PASS 2/8) or on the first 80% (PASS 1/8); default-policy PASSes stored |
| `p18_identity_false_positives.py`, `pkgs/fp` (`.out`) | R3r6-06. An attrs helper is unverifiable; a dataclass control is stable; a `.pyc` rewritten by another process makes a running process unverifiable |
| `p19_threads.py` (`.out`) | Six state checks from six threads: all correct |
| `r5/` | Round 5's probes, re-run with paths moved here: `p01_B_fast.out` (20/20 FAIL), `p01_C_fast.out` (WARN 2, FAIL 6), `p02_identity.out`, `p02b_identity_lazy.out`, `p02c.out`, `p05_fast.out`, `p05b.out`, `p05c.out`, `p06_honest.out` (VR-2, honest overlay and ensemble), `p08.out` |
| `gates/` | `run_gates.sh`, one log per gate, `summary.txt` (start, duration, exit code) |
| `snapshot_start.sha256`, `snapshot_end.sha256` | The 69-file tree snapshots, taken at 00:04Z and 04:59Z; only SPEC.md and CLAUDE.md differ (changed at 04:54Z by the other session) |

VERDICT: CHANGES
