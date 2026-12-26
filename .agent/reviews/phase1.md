# Phase 1 cold review, round 11

## Summary

- **Verdict: APPROVE.** 0 blockers, 0 majors, 2 nits.
- **State.** Round 10's blocker (R10-01) and major (R10-02) are both genuinely fixed, with mechanisms that hold
  when I attack them, not just claims. The CI sandbox now makes the whole host mount tree read-only with one
  `mount_setattr(AT_RECURSIVE)` call (`scripts/ci_sandbox.py`) and proves it from `/proc/self/mountinfo`
  (`scripts/assert_offline.py`); every write to a world-writable host path returns `EROFS`, and the read-only
  mounts hold even against full `CAP_SYS_ADMIN` in a child user namespace (locked-mount `EINVAL`). The workflow's
  steps now pass on a mock-up of GitHub's hosted image (world-writable `/opt`), so CI is no longer red there. The
  checks that must hold against a change run before the project is installed, from code-owned scripts, under
  `python -I`/`-I -S` where neither cwd nor the script directory is on `sys.path`, so freed code (`src/`,
  `.agent/` except `validate_ledger.py`) cannot decide their result. The staged hook's find regression (R10-03)
  is closed and tested; the three lock-script nits (R10-04..06) are fixed in code and docs. Core and the data hub
  have no look-ahead, race, tamper or unsafe-default defect: probes confirm point-in-time reads, the audit chain
  and the LIVE gate.
- **Nits.** R11-01 (the staged Bash hook over-blocks read-only `find . -exec <reader>`, fails closed); R11-02
  (CLAUDE.md's one-line CI description of `check_contracts.py` is slightly inaccurate).

## Scope and method

- **Covered.**
  - Every round-10 finding (R10-01..R10-06), re-checked by running something against the current tree and the
    staged proposal `.agent/guardrail-proposals/round7/`.
  - The rewritten CI: `scripts/ci_offline.sh`, `scripts/ci_sandbox.py` (new), `scripts/assert_offline.py`,
    `.github/workflows/ci.yml`, `.github/CODEOWNERS` (new), `scripts/check_contracts.py` (new).
  - The staged hook's find rules (`hooks/guard_bash.py`) and the lock script's idle check
    (`scripts/lock_guardrails.sh`).
  - Tests: `tests/test_offline_guard.py`, `tests/test_import_contracts.py`, `tests/test_guardrail_proposals.py`,
    `tests/test_guardrail_lock.py`, `tests/test_claude_hooks.py`; whether they fail on a revert.
  - Docs vs code: SPEC §4.1 (line 513) and §4.11 (984-1075), SECURITY.md, CLAUDE.md, the proposal README.
  - Fresh eyes on `core/` (audit, bus, config, storage/locks, events) and `data_hub/` (pit_store, provider).
- **Machine.** Ubuntu 24.04, kernel 6.18, root, 2 cores. `unshare`/`setpriv` from util-linux 2.39.3; uv 0.11.32.
- **How the probes ran.**
  - The CI sandbox was run for real with `/tmp/qr_step.sh` (the repository's `scripts/ci_offline.sh`, unmodified,
    `nobody` as the step user, the trial environment at `/opt/qr_ci_trial`).
  - The whole workflow was rehearsed on a mock hosted runner with `/tmp/qr_p1r11/rehearse.sh` (world-writable
    `/opt`, the user `qrtest` created and deleted, `/home/runner` at 750).
  - Hooks ran through `/tmp/qr_p1r11/hookrun.py`, each the way its own `settings.json` runs it; it never runs the
    command under test.
  - The lock was run end to end as root on a throwaway tree bind-mounted at `/mnt` in a private mount namespace.
  - Core/data-hub probes used the library against throwaway `tempfile` dirs, never the real data directory.
  - "Would the test fail if reverted?" was shown by running a step through a copy of the wrapper with
    `read_only_tree()` neutered (copies in `/tmp`, never the repository).
- **What changed under me** (hash diff `hashes_start.txt` -> `hashes_end.txt`): only the author's announced Phase-4
  edits — `src/quantradar/core/events.py` (`StrategyIntentEvent.strategy_params_hash`),
  `schemas/StrategyIntentEvent.json`, `src/quantradar/data_hub/synthetic.py` (`attrs["dataset"]`) — plus SPEC.md's
  quant/execution sections (ignored). Both code edits are benign and additive; reviewed below.
- **Constraints kept.**
  - Only `.agent/reviews/phase1.md` was written in the repository; the gates refreshed caches. Every probe,
    copy and mutation is under `/tmp/qr_review_p1r11/` or on throwaway trees.
  - No `.env*`, `secrets/` or credential file was read. `ALLOW_LIVE_TRADING` was never set, no `trade live` ran,
    the kill switch and the real audit vault/execution.db were never touched.
  - `lock`/`unlock` ran only on `/tmp/qr_review_p1r11/lock/world`. No `uv` ran without `--offline`; pytest got no
    guard-dropping option, no `-o`/`-c`/PYTHONPATH.
  - One auto-mode denial: a lock probe that needed `pkill -u/-U` by uid was blocked (it would have hit the
    concurrent session's `nobody` processes); I did not retry it and confirmed R10-04 by code inspection instead.
  - At the end: no `qrtest` user, nothing mounted at `/mnt` or `/opt`, 0 immutable flags under the probe dir, no
    stray process of mine.
- **Network.** None used for probing. I did not need to read external pages this round (the hosted-image facts
  were exercised directly in the rehearsal and sandbox, not re-derived from runner-images sources).

## Round-10 findings

| ID | Severity | Status | Evidence |
|---|---|---|---|
| R10-01 | blocker | **FIXED** | `scripts/ci_sandbox.py` makes the whole tree read-only (`mount_setattr`, `AT_RECURSIVE`). In the real sandbox every host path (`/opt`, `/usr/share`, `/`, `/etc`, ...) returns `EROFS` and `/proc/self/mountinfo` shows "non-tmpfs mounts still rw: NONE" (`ci/ro_probe.py`). A child user namespace gets `CapEff=1ff...` but remount-rw/umount of the locked host mounts return `EINVAL`, and `/proc` is read-only so uid_map cannot be written either (`ci/userns_probe.py`). The workflow's steps pass on the mock hosted image with world-writable `/opt` (`ci/rehearse_static_312.out`, all exit 0). If `read_only_tree()` is reverted, the proof reads the mount table, flags every host mount writable, and exits 1 — the step never runs (`ci/mutant`, shown). |
| R10-02 | major | **FIXED** | The static checks (guardrail hashes, secret scan, import contracts, lint, types, ledger) run before any `--project` step, so `src/` is not installed; they use `/usr/bin/python3 -I -S` (or `python -I` for contracts), under which `sys.path` is only the stdlib dirs — neither cwd nor the script dir is on it, so a planted `scripts/json.py` loads stdlib `json` and a planted module at the checkout root is not importable (`core/sp` probe). `scripts/`, `.claude/`, `pyproject.toml`, `tools/` are code-owned; `.agent/validate_ledger.py` is re-owned in CODEOWNERS; `src/`, `tests/`, `config/`, `schemas/`, `docs/` are freed. `check_contracts.py` reads `src/` as data (copies it, builds the import graph statically), it never imports it. The environment is read-only in every step, so no step can leave a `.pth` for a later one. |
| R10-03 | minor | **FIXED** | The staged hook now matches find's `-path`/`-regex`/`-wholename`/`-ipath` against the path find prints (the start path as written). Every round-10 bypass is blocked: `find /abs -path '/abs/.e*' -exec cat`, the relative, `$PWD`, `src/..`, `secrets/`, listing and `\| xargs cat` forms (`hooks/find_cases_r10.out`, `hooks/find_more.out`). The R9-05 false positive still passes. The anchored forms are in the proposal's block list (`tests/test_guardrail_proposals.py:394-403`), so a revert fails them. |
| R10-04 | nit | **FIXED** | `agent_idle` now loops over `-u` and `-U` (`lock_guardrails.sh:372-383`), so a setuid program the agent started (real uid the agent, effective uid root) is seen; the refusal message and the header name both `pkill -KILL -u` and `-U`. Confirmed by reading the code; the end-to-end setuid case was not run (it needs a uid-wide `pkill` that would hit the concurrent session). |
| R10-05 | nit | **FIXED** | The header names the Linux-only steps and the macOS/BSD substitutes (`lock_guardrails.sh:29-30`: "usermod, loginctl and runuser are Linux's. On macOS and the BSDs ... use `sudo -u AGENT_USER` for runuser"). |
| R10-06 | nit | **FIXED** | The install uses `git archive ... \| tar -x` (not `pull --ff-only`); the README warns "A `git pull` in that checkout would fetch whatever the agent's own remote serves, and run its hooks (R10-06). Your check at the end is what proves the result." No `pull --ff-only` remains in the docs. |

## Findings

No blocker, major or minor. Two nits.

### Nits

**R11-01 · nit · `.agent/guardrail-proposals/round7/hooks/guard_bash.py` (`_find_risky`, `:1618-1629`): the staged
Bash hook blocks read-only `find . -exec <reader>` over a tree that includes guardrail `.py` files or (for
`-type f`) could include `.env`, even though reading those is allowed**

- **What is wrong.** The hook treats any `find` with `-exec`/`-ok` whose start path is the whole tree and whose
  match set can include a guardrail file as a guardrail-modification attempt, and any `-type f -exec` as a
  possible secret read, regardless of the exec command being a pure reader. SPEC §4.11 and the never-list are
  about *editing* guardrails and *reading* secrets; reading a guardrail file is explicitly allowed ("only
  readers, read-only git commands and running a hook script are allowed").
- **Repro** (`hooks/overblock.out`, via `hookrun.py` against the staged hook):
  - `find . -name '*.py' -exec wc -l {} +` -> BLOCK, reason "the guardrails (.claude/, ...)".
  - `find . -type f -exec grep -l TODO {} +` -> BLOCK, reason "find -exec over files that could include .env".
  - `find . -name '*.md' -exec wc -l {} +`, `find src -name '*.py' -exec wc -l {} +`,
    `find . -name '*.py' | xargs wc -l`, `find . -name '*.py' -print` -> all allowed.
- **Impact.** Usability only, and it fails **closed** (the safe direction for a tripwire). A common command
  (`find . -name '*.py' -exec wc -l {} +`) is refused; the workaround is to scope the start path (`find src ...`)
  or pipe to `xargs`. It is slightly inconsistent with the hook's own "readers are allowed" rule for guardrail
  paths. Not a security gap.
- **Fix.** When the `-exec`/`-ok` command is a pure reader (`wc`, `grep -l`, `cat` is already covered by the
  secret rule) and the only concern is guardrail paths (not `.env`/`secrets/`), allow it; or document in SPEC
  §4.11 that tree-wide `find -exec` is refused and the start path should be scoped.

**R11-02 · nit · `CLAUDE.md:33`: the one-line description of the CI import-contracts command is inaccurate**

- **What is wrong.** CLAUDE.md says "CI runs `uv run python -I scripts/check_contracts.py`". CI actually runs it
  inside the sandbox as `python -I scripts/check_contracts.py --fresh` (`.github/workflows/ci.yml:79`): no
  `uv run`, and with `--fresh` (which refuses any bytecode on a new checkout). SPEC §4.11 and the script's own
  docstring have it right; only CLAUDE.md's summary omits `--fresh` and adds a `uv run` prefix CI does not use.
- **Impact.** Documentation only; a reader of CLAUDE.md alone would not know CI adds `--fresh`.
- **Fix.** Drop `uv run` and add `--fresh` in CLAUDE.md:33 (`scripts/check_contracts.py --fresh`), matching SPEC.

### The two concurrent Phase-4 edits (reviewed as asked)

- `core/events.py:174` adds `strategy_params_hash: str = Field(default="", max_length=64)` to
  `StrategyIntentEvent`; `schemas/StrategyIntentEvent.json` regenerated to match. Optional, additive, on a frozen
  `extra="forbid"` model. `--check-schemas` passes and `tests/core/test_events.py` is green.
- `data_hub/synthetic.py:40` sets `frame.attrs["dataset"] = f"synthetic:{name}"`. Additive metadata;
  `tests/data_hub/test_synthetic.py` is green. No issue in either.

## Are the tests meaningful?

- **`test_offline_guard.py`: yes, and broadened for R10-01/02.**
  - `test_offline_proof_reads_what_is_writable_from_the_mount_table` feeds crafted `mountinfo` and asserts a
    world-writable `/opt`, a stray tmpfs, a wrong overlay upperdir and unreadable input are all flagged — it
    would fail if `writable_mounts` went back to a fixed path list. I confirmed the backstop independently:
    neutering `read_only_tree()` makes the proof fail closed (`ci/mutant`).
  - `test_the_ci_sandbox_holds_end_to_end` runs the real wrapper as root on a GitHub-like layout (world-writable
    `/opt`, a PATH dir, the tool cache, a daemon socket, a process outside) and asserts every host write is
    `EROFS`, no socket/process is reachable, the environment is restored, and the step runs on a copy. It ran
    here (it needs root + `unshare`/`setpriv`, which are present) and is not skipped in CI-as-root.
  - `test_ci_runs_nothing_of_the_change_online_and_every_step_in_the_sandbox` and
    `test_ci_checks_the_change_before_and_apart_from_running_it` pin the workflow shape, the online step's exact
    command, the sandbox prefix on every later step, the before-`--project` ordering of the static checks, and
    the CODEOWNERS ownership of each config/script path — a revert of any of these fails the test. The CODEOWNERS
    helper mirrors GitHub's last-match-wins.
- **`test_import_contracts.py`: yes.** It plants a broker import (including in modules import-linter's sources do
  not name), an `__init__`-less directory hiding an LLM SDK, an extension module, bytecode, and run-time
  broker/`importlib` access, and asserts each is caught. It drives the real `scripts/check_contracts.py`.
- **`test_guardrail_proposals.py`: yes for R10-03.** The anchored find cases (`:394-403`) are in the block list
  and the staged hook blocks them; a revert of the find fix fails them. The 246 xfails are strict and honest
  (installed-hook misses).
- **`test_guardrail_lock.py` / `test_claude_hooks.py`: yes.** The lock cases ran as root on a throwaway tree
  (lock refuses edits/renames, unlock leaves 0 flags). R10-04's `-u`/`-U` change is covered by the idle-check code
  and the suite's running-process cases.

## Gates

All run from the repository root after `export UV_SYSTEM_CERTS=1; unset UV_NATIVE_TLS` (`gates/gates_run1.txt`).

| Gate | Result | Exit |
|---|---|---|
| `uv run --offline ruff check .` | All checks passed! | 0 |
| `uv run --offline ruff format --check .` | 311 files already formatted | 0 |
| `uv run --offline mypy src tools/pytest-qr-netguard/src` | no issues in 157 files | 0 |
| `uv run --offline lint-imports` | 4 kept, 0 broken | 0 |
| `uv run --offline python scripts/scan_secrets.py --all` | scanned 421 files: clean | 0 |
| `uv run --offline python -I scripts/check_contracts.py` | 4 kept, 0 broken; OK | 0 |
| `uv run --offline python -m quantradar.core.events --check-schemas schemas/` | schemas match the models | 0 |
| `python3 -I scripts/check_guardrails.py` | `::warning::` no manifest yet | 0 |
| `python3 -I .agent/guardrail-proposals/round7/scripts/check_guardrails.py --root .` | same warning | 0 |
| `sh scripts/lock_guardrails.sh status` | no manifest yet | 0 |
| `sh .agent/guardrail-proposals/round7/scripts/lock_guardrails.sh status .` | no manifest yet | 0 |
| `python3 -I .agent/validate_ledger.py` | 71 tasks, 18 passing; OK | 0 |
| in-scope suite (`test_offline_guard, test_import_contracts, test_guardrail_proposals, test_guardrail_lock, test_claude_hooks, test_guardrail_check, test_repo_hygiene, test_packaging, tests/core, tests/data_hub`) | 1050 passed, 246 xfailed, 0 failed (`gates/pytest_focus2.txt`) | 0 |
| full workflow rehearsed on the mock hosted image (3.12), Install..Tests..Wheel | every step exit 0 (`/tmp/qr_p1r11/all_313.out`, `ci/rehearse_static_312.out`) | 0 |

The first in-scope run (`gates/pytest_focus.txt`) had 1 failure, `tests/core/test_events.py::test_schemas_match_checked_in_files`, from transient schema drift while the author's `strategy_params_hash` edit was landing (model updated, `schemas/` not yet regenerated). Once both landed, `--check-schemas` and the test pass; the second run is clean. P1-16's own check (`grep -q '^VERDICT: APPROVE'`) passes with this verdict.

## Probes

Everything is in `/tmp/qr_review_p1r11/`.

- **Hashes/gates.** `snap.sh`, `hashes_start.txt`, `hashes_end.txt`, `changed_since_r10.txt`, `gates/`.
- **CI.** `ci/ro_probe.py` (every host path EROFS, mount table), `ci/userns_probe.py` (locked mounts vs a child
  userns), `ci/rehearse_static_312.out` (the workflow on the mock hosted image), `ci/mutant/` was the reverted
  wrapper (removed after use; its output is quoted in R10-01).
- **Hooks.** `hooks/find_cases_r10.out`, `hooks/find_more.out` (R10-03), `hooks/overblock.jsonl`/`.out` (R11-01).
- **Lock.** `lock/mkworld.sh`, `lock/inns.sh`, `lock/p_basic.sh`/`.out` (lock/status/unlock end to end).
- **Core/data hub.** `core/pit_audit_probe.py` (point-in-time revisions + un-ex'd split; audit concurrent gapless
  append; audit payload tamper detected).

VERDICT: APPROVE
