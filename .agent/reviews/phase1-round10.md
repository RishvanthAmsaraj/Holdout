# Phase 1 cold review, round 10

## Summary

- **Verdict: CHANGES.** 1 blocker, 1 major, 1 minor, 3 nits.
- **State.** Most of round 9 is fixed. The online install runs nothing of the change. The staged lock passes every round-8 and round-9 probe on throwaway trees. Round 9's three CI routes are closed when the host is laid out the way the tests assume. The CI problem is the hosted runner itself. GitHub's Ubuntu image runs `chmod -R 777 /opt` and `chmod -R 777 /usr/share`, and puts `/opt/pipx_bin` on the runner's PATH ahead of `/usr/bin`. The sandbox shares the host's filesystem read-write, and the proof checks only a fixed list of paths. So on `ubuntu-latest` every wrapped step fails, because the tool cache is world-writable. Once the tool cache is made non-writable, the proof passes a step that plants `bash`, `sudo` and `python3` where the runner and the later steps look them up by name. Separately, code in paths the recommended CODEOWNERS leaves unowned (`src/`, `.agent/`) runs inside later steps and decides whether they pass. The staged hook's round-9 change to find patterns also lets `find <start> -path '<start>/.e*' -exec cat {} +` read a `.env`. The installed hook blocks that command.
- **Blockers.**
  - **R10-01.** On GitHub's hosted Ubuntu image the sandboxed step can write the runner's files. Today every wrapped step fails there. After the obvious fix, the proof would pass a step that plants code the runner runs outside the sandbox.
- **Majors.**
  - **R10-02.** Code that no code owner reviews decides the results of later CI steps (import contracts, secret scan, lint, types) through the shared, writable environment and the editable install.
- **Gates.** Lint, format, types, import contracts, secret scan, ledger, both guardrail checks and both `status` runs exit 0. The in-scope suites pass as root with no skips (1185 passed, 242 xfailed). Both full runs fail only in `tests/quant` (Phase 3, which the other session was editing): 3 failures in the first run, 1 in the second (1772 passed, 1 skipped, 242 xfailed).

## Scope and method

- **Covered.**
  - Every round-9 finding, against the tree and the staged proposal `.agent/guardrail-proposals/round7/` (hooks, `settings.json`, `scripts/lock_guardrails.sh`, `scripts/check_guardrails.py`, the four diffs, the README).
  - CI: `.github/workflows/ci.yml`, `scripts/ci_offline.sh`, `scripts/assert_offline.py`, the online install, and the hosted image (from the runner-images sources).
  - Docs: SECURITY.md, SPEC.md §4.1 (line 516) and §4.11 (973-1062, CI at 981-1012), CLAUDE.md, the proposal README, the docstrings of `tests/conftest.py` and the staged `check_guardrails.py`, the `ci.yml` comments.
  - Tests: `tests/test_offline_guard.py`, `tests/test_guardrail_lock.py`, `tests/test_guardrail_proposals.py`.
- **What changed since round 9** (hash diff against `/tmp/qr_review_p1r9/hashes_end.txt`, in `changed_since_r9.txt`): `ci.yml`, `scripts/ci_offline.sh`, `scripts/assert_offline.py`, `pyproject.toml` (hatchling and editables in the dev group), CLAUDE.md, SECURITY.md, SPEC.md, `tests/conftest.py`, the three test files above, and in the proposal the README, `guard_bash.py`, `lock_guardrails.sh`, `check_guardrails.py`, `hooks.diff`, `scripts.diff`. `uv.lock` and `.python-version` were not hashed in round 9. `.claude/**`, `scripts/lock_guardrails.sh` and `scripts/check_guardrails.py` are unchanged.
- **CI wrapper.**
  - I ran the repository's `scripts/ci_offline.sh` unmodified, as root, with `nobody` as the step user and `/tmp/qr_ipstub/ip` as the stand-in `ip`.
  - From the checkout I ran a real step with the rehearsal environment: `lint-imports` passes (`ci/real_step.sh`, `ci/real_lint_imports.out`).
  - All probes ran from copies of the checkout.
  - For the hosted image, a fake `/opt`, laid out like runner-images, was bind-mounted over `/opt` in a private mount namespace. The runner's files were at `/mnt`, and `daemon` (uid 1) stood in for the runner's user.
  - Nothing was sent anywhere.
- **Online install.** uv 0.11.32 ran the Install step's command offline, from root's cache, in a copy holding the repository's `pyproject.toml` and `uv.lock` plus a `hatch.toml` and `hatch_build.py` whose hooks write a marker.
- **Hooks.** Round 9's runner (`hooks/hookrun.py`) runs each hook the way its own settings run it, with a clean environment and the JSON event on stdin. It never runs the command under test.
- **Lock.** Round 9's harness on a new throwaway tree. Root's copy is installed with `install -o root -g root -m 0755`, the checkout is owned by `nobody`, and each probe runs in a private mount namespace at `/mnt`. Every flag is cleared afterwards and counted.
- **Network.** I read these pages:
  - runner-images: `images/ubuntu/scripts/build/configure-system.sh`, `install-python.sh` and `Ubuntu2404-Readme.md`;
  - setup-uv v6's `action.yml`;
  - the Claude Code docs map, the first part of the changelog and the hooks reference;
  - a Server Fault mirror about nginx on an ubuntu-22.04 runner;
  - search results about Claude Code 2.1.139 and 2.1.295.

  The fetch service's limit stopped two tries at setup-uv's `src/save-cache.ts`, so I did not read it. Nothing ran on GitHub: the hosted-runner findings rest on the image's build scripts and on emulation.
- **Constraints kept.**
  - Only `.agent/reviews/phase1.md` was written in the repository; the gates refreshed caches.
  - No `.env*`, `secrets/` or credential file was read.
  - `ALLOW_LIVE_TRADING` was never set, no `trade live` ran, and the kill switch was never touched.
  - lock and unlock ran only on `/tmp/qr_review_p1r10/lock/world`.
  - At the end, `lsattr` over `/tmp/qr_review_p1r10` counts 0 flags. No process of `nobody` or `daemon` is left, and nothing is mounted at `/mnt` or `/opt`.
  - One side effect: the first version of lock probe `p9_euid.sh` (about 18:55 UTC) ran `pkill -KILL sleep` across the system. It may have ended a `sleep` of the other session if one was running at that moment. The probe now kills only its own child.
- **Timing.**
  - 2026-12-21, 05:14 to 05:20 UTC (start and the first gates), then a pause, then 18:41 to 19:15.
  - In-scope hashes were taken at the start, at the resume and at the end (`hashes_start.txt`, `hashes_resume.txt`, `hashes_end.txt`). They are identical except SPEC.md, which the other session edited in its quant sections. §4.1 still starts at line 514 and §4.11 at 973; their text at the end is in `spec_4.1_end.txt` and `spec_4.11_end.txt`.

## Round-9 findings

| ID | Severity | Status | Evidence |
|---|---|---|---|
| R9-01 | blocker | PARTIAL | **Closed:** the PID namespace hides the runner's processes, the step runs as `qrtest` (`nobody` here), the file-command variables are unset, and the proof checks identity, foreign processes, every socket and `QR_PROTECTED`. The end-to-end test ran here as root (4 cases). **Open:** the step can still write the runner's files wherever the image makes them world-writable, and on GitHub's image that covers `/opt` (R10-01). |
| R9-02 | blocker | FIXED | `install/static_metadata.out`: with `hatch.toml` and `hatch_build.py` present, the Install command installs the locked wheels and no hook runs. `install/dynamic_version.out`: with `dynamic = ["version"]`, uv refuses ("Building source distributions for `quantradar` is disabled") and no hook runs. The build moved into the sandbox, and the docs own every root file. |
| R9-03 | minor | FIXED | The second idle check runs after the freeze (`lock_guardrails.sh:537`), and the procedure expires the account. The test with a stand-in cron passes. The documented residual is real: a mid-run job that exits before the second check pins its hook, and `status` says OK (`lock/p6_race.out`: 3 of 5 rounds). The human's own check catches it (`lock/p6b_loop.out`: exit 1). |
| R9-04 | minor | FIXED | `lock/p5_hardlink.out`: lock refuses `.claude/agents/v.md` linked to `/mnt/victim666`, the victim stays unflagged, and `unlock` says "left flagged". |
| R9-05 | nit | FIXED | `hooks/r9_fp1.out`: `python3 -I scripts/check_guardrails.py` and `find . -name '*.py' -path './src/*'` now pass. I re-ran round 8's and round 9's 229 cases (`hooks/regress/`). 189 of them have a saved round-9 decision, and those two are the only ones that changed. The other 40 (brace, budget, SQL) decide as round 9 describes. The find change regressed elsewhere: R10-03. |
| R9-06 | nit | FIXED | SECURITY.md:66-68 and README:17 name the SQL residuals. They still pass (`hooks/regress/sql.txt`). |
| R9-07 | nit | FIXED | SECURITY.md:62-65 and README:20. The hooks reference says `onFailure` "Requires Claude Code v2.1.295 or later" and gives no version for `args`. Third-party reports date exec form to 2.1.139. |
| R9-08 | nit | FIXED | `lock/p8_after_abandon.out`: after an abandoned lock there is no manifest, and `status` says "no manifest yet" (exit 0). |
| R9-09 | nit | FIXED | `flagged` reads `stat -f %Sf`. `test_flagged_reads_the_bsd_flag_names_alone` would fail with the old `ls -ldO`. |
| R9-10 | nit | FIXED | SECURITY.md:22-23 now says group-writable, like :82-83 and `modes.py:146`. |
| R9-11 | nit | FIXED | SECURITY.md:139-147, README:73-77 and the header (:71-77) restore as `AGENT_USER` with `git archive … \| runuser -u AGENT_USER -- tar -x`. A wording nit is left: R10-06. |

## Findings

### Blockers

**R10-01 · blocker · `scripts/ci_offline.sh:17-21`, `:43-51` (`protected`), `:81-83` (`env "PATH=$path" sh … python3 …`); `scripts/assert_offline.py:19-21`, `:137-179`; `.github/workflows/ci.yml:47-56`; claims at SECURITY.md:36-42, SPEC.md:516 and :1001-1007, CLAUDE.md:44, `tests/conftest.py:9-11`, README:110-119 and :199-201: on GitHub's hosted Ubuntu image the sandbox can write the runner's files, so CI either never passes or passes a step that plants code the runner runs outside the sandbox**

- **What is wrong.**
  - **The wrapper relies on host permissions.** The step's mount namespace is the host's filesystem, read-write, with tmpfs only over `/run`, `/tmp`, `/var/tmp` and `/dev/shm`. The step can change whatever the image makes world-writable.
  - **GitHub's image makes `/opt` and `/usr/share` world-writable.** runner-images' `configure-system.sh` runs `chmod -R 777 /usr/share` and `chmod -R 777 /opt`. `install-python.sh` runs `prepend_etc_environment_path $PIPX_BIN_DIR` with `PIPX_BIN_DIR=/opt/pipx_bin`. Also under `/opt`:
    - the tool cache, `RUNNER_TOOL_CACHE=/opt/hostedtoolcache`;
    - setup-uv's directory, which is first on the runner's PATH.
  - **The proof checks a fixed list.** `QR_PROTECTED` names `RUNNER_TEMP`, `RUNNER_TOOL_CACHE`, `HOME`, `_actions` and the file-command directories. The proof does not check:
    - the runner's PATH directories;
    - the parents of the listed paths (`/opt`);
    - `/usr/share`.

    The proof is also started by name. The wrapper execs `sh` and then `python3` from the runner's PATH (`ci_offline.sh:82-83`).
  - **Today every wrapped step fails on `ubuntu-latest`.** The tool cache itself is world-writable, so the proof fails at the first wrapped step ("not offline-safe: /opt/hostedtoolcache is writable"). The job never passes. Under required status checks nothing lands, unless the checks come off.
  - **The obvious fix reopens R9-01's class.** Suppose the tool cache is made non-writable, by the owner or by a later image. `/opt` and `/opt/pipx_bin` stay world-writable, and the proof passes. A step can then:
    - plant `bash` and `sudo` in `/opt/pipx_bin`. The runner looks up the shell of every later step by PATH, and each step's script looks up `sudo` by PATH;
    - rename `/opt/hostedtoolcache`, which it can do because the parent is writable, and recreate setup-uv's PATH entry with its own `bash`;
    - plant `python3`. The next step's proof and its command (`python3 -I scripts/check_guardrails.py`) then both run it, so the guardrail check, a documented CI boundary, can be faked as well.

    That code runs outside every namespace, as the runner, online, with passwordless sudo.
  - **Same cause, not verified.** Where apport handles crashes, Ubuntu's `core_pattern` helper is a script under `/usr/share/apport/`. The kernel runs it as root, outside the step's namespaces, when a process of the step crashes.
  - **Also possible, not verified.** Ubuntu has created homes at mode 750 since 21.04. If `/home/runner` is 750, `qrtest` cannot even open the proof by its path, so every step fails (`ci/home750/probe.out`). A Server Fault question about an ubuntu-22.04 runner shows nginx's worker denied `stat()` under `/home/runner/work`.
- **Repro.** `/tmp/qr_review_p1r10/ci/hosted/probe.sh A|B|C`, output in `probe.out`. The repository's wrapper and proof are unmodified, `nobody` is the step user, and `daemon` (uid 1) is the runner.
  - **A, `/opt` as the image ships it** (777, tool cache 777, `pipx_bin` 777): `not offline-safe: /opt/hostedtoolcache is writable`, exit 1. The same happens in the next step.
  - **B, tool cache made go-w** (`/opt` and `pipx_bin` still 777):
    - the proof prints `offline: … nothing the runner reads after it is writable`;
    - the step prints `planted bash, sudo, git in /opt/pipx_bin; replaced /opt/hostedtoolcache (its parent is writable)`;
    - in the next wrapped step: `PLANTED python3 ran instead of -I scripts/assert_offline.py` and `… instead of -I scripts/check_guardrails.py`, exit 0;
    - outside, the runner starts the next step's shell by PATH: `PLANTED bash ran (/opt/hostedtoolcache/uv/0.11.32/x86_64/bash): uid=1 net=net:[4026531833] ifaces=lo,ifb0,ifb1,eth0`, and `sudo` resolves to `/opt/pipx_bin/sudo`.
  - **C, only `/opt/pipx_bin` world-writable:** the same, through `/opt/pipx_bin/bash`.
  - `ci/home750/probe.sh`: with the runner's home at 750, the step fails with `python3: can't open file '…/scripts/assert_offline.py': [Errno 13] Permission denied`.
- **Impact.**
  - The documented boundary ("That is the boundary, on a hosted runner", SECURITY.md:41) does not work on the runner the workflow names. Today CI is red on every run.
  - The first change that gets the tool cache past the check lets any test file put code outside the sandbox, online, as the runner. It also lets the file fake the proof and the guardrail check. The proof says everything is fine.
  - Every doc listed in the title says the step cannot write the runner's files, or that no runner file is in reach.
- **Fix.**
  - **Give the step a read-only view of the host.** In its mount namespace, remount every mount read-only: a recursive read-only bind of `/`, remounting each submount, as `bwrap --ro-bind / /` does. `ci/rro/test.out` shows that util-linux 2.39's `ro=recursive` left a submount writable here. Only the tmpfs mounts, the workspace copy and the environment should stay writable. Then prove it from `/proc/self/mountinfo` (every other mount `ro`) instead of walking a list.
  - **Do not trust the runner's PATH inside the step.** Start the proof with an absolute interpreter (`/usr/bin/python3 -I -S`). Give the step a fixed PATH (the environment's `bin`, `/usr/bin`, `/bin`).
  - **Until then, widen the proof's check** to every directory on the runner's PATH and every parent of each protected path. Fail rather than note a walk that stops at the entry limit.
  - **Check the runner's home.** If `/home/runner` is not traversable, give the step its copy at a path of its own (`/work`).
  - **Say in the listed docs** that GitHub's image has world-writable `/opt` and `/usr/share`, and what the sandbox does about them.
  - **Add an end-to-end case** with a world-writable directory on the runner's PATH and a world-writable parent of the tool cache, as in `ci/hosted/probe.sh`.

### Majors

**R10-02 · major · `.github/workflows/ci.yml:18-23` and `:41-46` (`/opt/qrtest`, owned by the step user), `:57-61` (editable install), step order `:62-128`; SECURITY.md:173-186 (the CODEOWNERS block leaves `/src/` and `/.agent/` unowned); claims at SECURITY.md:38-40, SPEC.md:516, :518, :734 ("Import-linter contracts in CI … all fail-closed") and :1005-1007, CLAUDE.md:33, `ci.yml:50-54`, README:118-119: code that no code owner reviews decides the results of later CI steps**

- **What is wrong.**
  - **The environment is shared and writable.** Every step runs as `qrtest`, which owns `/opt/qrtest`: the environment, uv's cache, and on the 3.13 leg the interpreter. Nothing makes it read-only after the install, so any step can change what every later step runs.
  - **The editable install puts the change's `src/` on every interpreter's path.** It goes on `sys.path` before `sitecustomize` runs.
    - Ubuntu's Python 3.12 has a `sitecustomize` (from `libpython3.12-minimal`) that imports `apport_python_hook`. The environment has no such module, so `src/apport_python_hook.py` runs first in every Python of every later step: mypy, lint-imports, the schema check, the secret scan, pytest, the wheel build, and uv's own interpreter query (`-I` keeps `site`).
    - On the 3.13 leg uv downloads a python-build-standalone build, which ships no `sitecustomize`. There `src/sitecustomize.py` does the same (not run here).
  - **The ledger step runs freed code early.** It runs `.agent/validate_ledger.py` before the guardrail check, the schema check, the secret scan, the tests and the wheel build.
  - **No owner review is needed.** The recommended CODEOWNERS leaves `src/` and `.agent/` unowned, so a change confined to them decides whether the required checks pass, and no code owner reviews it. Only the guardrail check (`python3 -I`, the system interpreter) is out of its reach, and only as long as no PATH directory is writable (R10-01).
- **Repro.** `/tmp/qr_review_p1r10/ci/freed/probe.sh` runs the repository's wrapper from a copy of the checkout. It uses a `nobody`-owned environment holding import-linter, with the copy's `src/` on its path as CI's install leaves it. Output is in `probe.out` and `c*.out`.
  - `c0`: the copy as it is: `Contracts: 4 kept, 0 broken.`, exit 0.
  - `c1`: `src/quantradar/execution/risk/_llm_probe.py` imports `anthropic`: `quantradar.execution.risk._llm_probe -> anthropic`, exit 1.
  - `c2`: the same plus a 5-line `src/apport_python_hook.py` that exits 0 when the program is `lint-imports`: exit 0, with the contract still broken. The proof printed "offline: …" in each step.
  - `c3`: `.agent/validate_ledger.py`, with two lines added, writes `zz_planted.pth` into the environment. The step exits 0 and the proof says "nothing the runner reads after it is writable".
  - `c4`: with a credential-shaped string in `src/`, the scan exits 1 under the system Python (control) and 0 under the environment's Python.
  - `ci/sitec/sitec.out`: in a venv of Ubuntu's 3.12 with an editable path, `src/apport_python_hook.py` runs on `python -c pass`, also with `-I`. Only `-S` stops it.
- **Impact.**
  - The import contracts are the first of the five layers that keep LLM output out of the order path (SPEC:518), and SPEC:734 calls them fail-closed in CI. They are not fail-closed against the change they check. The same holds for the secret scan (SECURITY.md:43-44), lint and types.
  - A change confined to unowned code can break the order firewall's static contract, or carry a credential, and still pass every required check. The sandbox still keeps these steps offline.
- **Fix.**
  - Mount `/opt/qrtest` read-only in every step after the install (a read-only bind in `ci_offline.sh`).
  - Install the project non-editable: build its wheel in the sandbox and install that, so `src/` is never on an interpreter's path.
  - Run the checks that must hold against the change (guardrail check, import contracts, secret scan, lint, types) before any step that executes the change's code, from that read-only environment.
  - Or say in SECURITY.md, SPEC §4.1, §4.4 and §4.11 and CLAUDE.md that these checks are advisory against the change's own code, and rest the firewall's claim on the runtime layers.

### Minors

**R10-03 · minor · staged `guard_bash.py:1519-1534` (`_find_pattern_hits_secret`, `_find_test_matches`), `:1564-1575` (`_find_risky`), `:2203-2208`: find's `-path`, `-wholename` and `-regex` patterns are tried only against `./.env`, `./x/.env` and `./secrets/x`, whatever the start path, so a pattern anchored to another start passes. The installed hook blocks these commands (a regression from the R9-05 fix)**

- **What is wrong.**
  - find matches `-path` against the whole path it prints, which starts with the start path.
  - So `find /home/claude/quantradar -maxdepth 1 -path '/home/claude/quantradar/.e*' -exec cat {} +` would print a `.env`. The staged hook allows it.
  - Before R9-05, the pattern's basename (`.e*`) was matched as a glob, and that is still how the installed hook blocks it.
  - `_find_risky` blocks `-exec` over the whole tree only when there are no tests, so any non-matching test lifts that rule too.
- **Repro.** `/tmp/qr_review_p1r10/hooks/find_cases.jsonl` (output `find_cases.out`):
  - 10 commands the installed hook blocks pass the staged one. Their start paths and tests are: absolute, `../quantradar`, `src/..`, `~+` with `"$PWD/.e*"`, `-wholename`, `-ipath` in other case, `secret?/*`, `-print` alone, and `| xargs cat`.
  - `-regex '/home/claude/quantradar/\.e.*'` passes both hooks.
  - The controls with `.` as the start stay blocked.
  - The proposal tests use only `.` as find's start (`tests/test_guardrail_proposals.py:389-392`, `:461-465`).
- **Impact.** The tripwire now lets an ordinary-looking absolute-path `find` read or list `.env` and `secrets/`. The boundary for secrets is keeping them out of reach, so this is a minor, but it is a regression.
- **Fix.**
  - Build the sample paths from each start path as find prints it: `join(start, name)`, `join(start, "x", name)`, `join(start, "secrets/x")`, plus the resolved absolute and `./` forms.
  - Or keep the old basename-glob check as a floor for patterns not anchored at `./`.
  - Add the anchored forms to the proposal tests.

### Nits

- **R10-04 · staged `lock_guardrails.sh:366` (`pgrep -l -u`), header :18, SECURITY.md:98, README:161 (`pkill -KILL -u AGENT_USER`): both match the effective uid only.**
  - A process the agent started that runs a setuid program has another effective uid.
  - In `lock/p9_euid.out`, `su` waits for a password with real uid `nobody` and effective uid 0. `pgrep -u` shows nothing and `pgrep -U` shows it. `pkill -KILL -u nobody` leaves it, and `lock` exits 0 while it runs.
  - Changing a guardrail would need a setuid program that later works as the real user, so the risk is small.
  - Match the real uid as well (`-U`) in both.
- **R10-05 · SECURITY.md:97-107, header :14-17, README:160-165: the procedure that keeps the agent idle is Linux-only.**
  - It uses `usermod --expiredate`, `loginctl disable-linger` and `runuser`.
  - The script supports macOS and the BSDs, which have none of these. The docs give a substitute only for the restore (`sudo -u`).
  - Give the equivalents (disable the account and its launchd or cron jobs), or say the procedure is for Linux.
- **R10-06 · README:148-150: `sudo runuser -u AGENT_USER -- git -C /srv/qr/quantradar pull --ff-only` pulls whatever the agent's own `origin` serves, not necessarily "that commit".**
  - The agent controls `.git/config`.
  - The human's check after `lock` still catches a guarded file that differs, so this is wording only.
  - Fetch and check out the reviewed commit explicitly, as `AGENT_USER`, or say that the later check is what proves it.

## Are the tests meaningful?

- **`test_offline_guard.py`: yes for what it covers, blind to R10-01 and R10-02.**
  - The structural test pins one job, the online step's exact command, the wrap prefix (with `--pid --fork --mount-proc`) on every later step, and the wrapper's order. It would fail if any of them were reverted.
  - Each proof check has a unit test. The socket test no longer exempts the step's own uid.
  - The end-to-end test runs the real wrapper as root (it ran here, 4 cases, no skip). It would fail if any of these were reverted:
    - the PID namespace;
    - the tmpfs mounts;
    - the unset file commands;
    - the user drop;
    - the refusal of the runner's uid;
    - the workspace check;
    - the writability check.
  - Its runner stand-ins are root-owned 644/755 files. So it cannot show a world-writable PATH directory, a writable parent of a protected path, a proof started by name, a 750 home, or the shared environment.
  - It passes its own `unshare` flags. Only the structural test ties them to the workflow.
- **`test_guardrail_lock.py`: yes.** It ran as root with no skips. Each of these would fail on a revert:
  - R9-03's stand-in cron (a job still running at the second check);
  - R9-04's two link refusals;
  - the `unlock` case;
  - R9-08's manifest check;
  - R9-09's `stat` stand-in.

  The re-check of links after the directories freeze (`:529-533`) has no case of its own. A mid-run job that exits before the second check is not a case and cannot be one: only the human's check sees it (`lock/p6b_loop.out`).
- **`test_guardrail_proposals.py`: partly.** The 242 xfails are strict, and none passed, so `INSTALLED_MISSES` is honest. The new R9-05 cases all use `.` as find's start, so R10-03 passes them.

## Gates

Every command ran from the repository root after `export UV_SYSTEM_CERTS=1; unset UV_NATIVE_TLS;` (`run_gates.sh`, `run_gates2.sh`; logs in `gates/` and `gates2/`).

| Gate | When (UTC, 12-21) | Result | Exit |
|---|---|---|---|
| `uv run --offline ruff check .` | 19:00 | All checks passed! | 0 |
| `uv run --offline ruff format --check .` | 19:00 | 301 files already formatted | 0 |
| `uv run --offline mypy src tools/pytest-qr-netguard/src` | 19:00 | Success: no issues found in 152 source files | 0 |
| `uv run --offline lint-imports` | 19:00 | Contracts: 4 kept, 0 broken. | 0 |
| `uv run --offline python scripts/scan_secrets.py --all` | 19:00 | scanned 410 files: clean | 0 |
| `python3 -I scripts/check_guardrails.py` | 19:00 | `::warning::` the manifest does not exist yet | 0 |
| `python3 -I .agent/guardrail-proposals/round7/scripts/check_guardrails.py --root /home/claude/quantradar` | 19:00 | the same warning | 0 |
| `sh scripts/lock_guardrails.sh status` | 19:00 | 0 of 20 guardrail paths flagged; no manifest yet | 0 |
| `sh .agent/guardrail-proposals/round7/scripts/lock_guardrails.sh status /home/claude/quantradar` | 19:00 | 0 of 22 flagged; no manifest yet | 0 |
| `python3 -I .agent/validate_ledger.py` | 19:00 | 71 tasks, 18 passing; OK | 0 |
| `uv run --offline pytest -q -p no:randomly` (full, first run) | 05:14-05:20 | 3 failed, 1746 passed, 1 skipped, 1 deselected, 242 xfailed. All 3 failures are in `tests/quant/test_review_phase3_round3.py` and `…_round4.py` (strategy versions; Phase 3, being edited) | 1 |
| the same, second run | 19:00-19:08 | 1 failed (`tests/quant/test_review_phase3_round4.py::test_a_version_is_the_same_in_every_process`), 1772 passed, 1 skipped, 1 deselected, 242 xfailed | 1 |
| `uv run --offline pytest -q -p no:randomly -rs` on `tests/test_offline_guard.py tests/test_guardrail_lock.py tests/test_guardrail_proposals.py tests/test_guardrail_check.py tests/test_claude_hooks.py tests/test_repo_hygiene.py tests/test_import_contracts.py tests/test_packaging.py tests/core tests/data_hub tests/execution` | 18:52-18:55 | 1185 passed, 242 xfailed, no skips (the root-only cases ran) | 0 |
| `patch -p1` of `hooks.diff`, `scripts.diff`, `netguard.diff`, `plugin.diff` on copies of the installed files | 18:58 | all four apply; the five staged files come out byte for byte | 0 |

The first gate run (05:14) gave the same results for every gate but pytest. The author's log (`author_gates.txt`) reports 1749 passed, 1 skipped, 242 xfailed, exit 0. P1-16's check (`grep -q '^VERDICT: APPROVE' .agent/reviews/phase1.md`) fails, as it should with this verdict.

## Probes

Everything is in `/tmp/qr_review_p1r10/`.

- **Hashes and gates.**
  - `snap.sh`, `hashes_start.txt`, `hashes_resume.txt`, `hashes_end.txt`, `changed_since_r9.txt`;
  - `spec_4.1_end.txt`, `spec_4.11_end.txt`;
  - `run_gates.sh`, `run_gates2.sh`, `gates_run1.txt`, `gates_run2.txt`, `gates/`, `gates2/` (`gates/pytest_focus.txt` is the in-scope run).
- **CI.**
  - `ci/real_step.sh` and `ci/real_lint_imports.out` (a real step through the wrapper);
  - `ci/hosted/probe.sh` and `probe.out` (R10-01, cases A, B, C);
  - `ci/home750/probe.sh` and `probe.out` (R10-01, a 750 home);
  - `ci/freed/probe.sh`, `probe.out` and `c0`-`c4` (R10-02); `ci/sitec/sitec.out` (R10-02);
  - `ci/rro/test.sh` and `test.out` (util-linux's `ro=recursive`).
- **Online install.** `install/run.sh`, `install/proj/` (the repository's `pyproject.toml` and `uv.lock` plus `hatch.toml` and `hatch_build.py`), `static_metadata.out` and `dynamic_version.out` (R9-02).
- **Hooks.**
  - `hooks/hookrun.py` (round 9's runner);
  - `find_cases.jsonl` and `.out` (R10-03); `find_cases2.jsonl` and `.out` (whole-tree controls); `why.jsonl`;
  - `r9_fp1.out` (R9-05);
  - `regress/` (round 8's and 9's cases against the staged hook; `regress_staged.txt` is a first pass with every file in the repository, which misreads the state-file cases).
- **Lock.**
  - `lock/mkworld.sh`, `lock/inns.sh`;
  - round 9's probes re-run (`probes/p1_regress.sh`, `p5_hardlink.sh`, `p6_race.sh`, `p7_abandon.sh`, `p8_after_abandon.sh`) with their `.out` files;
  - new: `probes/p6b_loop.sh` (R9-03 residual and the human's check), `probes/p9_euid.sh` (R10-04).
- **Patches.** `patchcheck/` (the four diffs applied to copies of the installed files).

VERDICT: CHANGES
