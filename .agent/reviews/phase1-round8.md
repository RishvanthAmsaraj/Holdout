# Phase 1 cold review, round 8

## Summary

- **Verdict: CHANGES.** 2 blockers, 4 majors, 4 minors, 6 nits.
  - Every finding is in the guardrails, their docs, or the LIVE data-directory check (`state_dir_blockers`).
  - Core and the data hub had one change since round 7, `core/logging.py`. It closes R7-12, and nothing new was found there.
- **Round-7 findings.**
  - **Fixed:** R7-02, R7-04, R7-06, R7-07, R7-09 to R7-16. R7-04 leaves R8-10; R7-07 leaves an R8-07 residual; R7-13 leaves R8-11.
  - **Partly fixed:**
    - R7-01: the in-checkout route is closed, but the procedure that replaces it hands root the agent's file (R8-01), and `scripts/` stays unflagged (R8-03).
    - R7-03: an exception now exits 2, but a timeout still lets the call run (R8-04).
    - R7-05: docs, code and hook rules were added, but the data directory's parents are not covered (R8-06), and the hook misses ordinary forms (R8-07).
    - R7-08: most routes are closed; the rest are in R8-07.
  - **Not fixed:** none.
- **Blockers.**
  - **R8-01.** The documented install of the "reviewed, root-owned copy" goes through a fixed name in `/tmp`. The agent's user creates that file first, rewrites it after the human's review, and root installs and runs the rewrite (shown: uid 0). The same procedure also has the human run the agent's checkout code (`uv run pytest`, git) next to `sudo`.
  - **R8-02.** CI's network namespace does not hold against test code. The tests run as the runner user, which has passwordless sudo on GitHub-hosted runners, so `sudo nsenter --net=/proc/1/ns/net …` leaves the namespace.
- **Majors.**
  - **R8-03.** The lock flags the two scripts but not `scripts/`. After a valid lock, the agent renamed the directory and recreated both scripts. `status` then advises re-locking, which pins the agent's versions.
  - **R8-04.** The staged Bash hook still fails open, by timeout. One regex backtracks exponentially: a 94-character command ran past Claude Code's 600 s default, and a timed-out PreToolUse hook does not block.
  - **R8-05.** Every hook command runs `python3` found through PATH. One allowed command (`ln -sf /bin/true ~/.local/bin/python3`) makes every hook allow everything, managed settings included.
  - **R8-06.** If the agent can write a directory above the operator's data directory, it moves the directory aside and recreates it with a clear row. `engaged()` turns false, and LIVE's per-order check accepts the agent-owned replacement.
- **Gates.** All green; see the table.
  - At 02:13, `ruff check .` failed once on `tests/quant/test_review_phase3_round2.py`, which the Phase 3 session was editing. It was clean when re-run at 17:33.

## Scope and method

- **Covered.**
  - Every round-7 finding, against the current tree and the staged proposal `.agent/guardrail-proposals/round6/`: hooks, `settings.json`, `netguard.diff`, `plugin.diff`, `hooks.diff` and the README.
  - Scripts and CI: `scripts/lock_guardrails.sh`, `check_guardrails.py`, `ci_offline_tests.sh`, `assert_offline.py`, `scan_secrets.py`, `.github/workflows/ci.yml`, `.pre-commit-config.yaml`, `.gitignore`.
  - The test guard: `tests/__init__.py`, `_netguard.py`, `conftest.py`, and the plugin with its diff.
  - Tests: `test_guardrail_proposals.py`, `test_claude_hooks.py`, `test_guardrail_check.py`, `test_offline_guard.py`, `test_repo_hygiene.py`, `tests/core/test_logging.py`, and the R7-05 test in `tests/execution/test_mode_gate.py`.
  - `execution/modes.py` (`state_dir_blockers`). The kill switch's and the store's reads were read to judge R7-05.
  - Docs: CLAUDE.md, SECURITY.md, SPEC §4.1, §4.2 and §4.11.
  - In core and the data hub, only `core/logging.py` changed after round 7 (file times).
- **How the hooks were run.**
  - `hookrun.py` runs each hook through its own settings' command (`sh -c '<command>'`), with a clean environment and the JSON event on stdin. It reports the exit code and the wall time.
  - It never executes the command under test.
- **How the lock was run.**
  - As root, from a root-owned copy installed with `install -o root -g root -m 0755`, as the docs prescribe.
  - Against throwaway checkouts owned by `nobody` (the agent), in a private mount namespace. There a root-owned, mode-755 tree is bind-mounted at `/mnt`, so the ancestor check passes as in the recommended layout.
  - `daemon` played the human's own non-root user.
- **Diffs.**
  - `netguard.diff` and `plugin.diff` apply cleanly to copies (`patch -p1 --dry-run`).
  - `hooks.diff` has the body of a fresh `diff -u .claude/hooks/X …/round6/hooks/X`; only its `a/`, `b/` headers differ. Applied with `-p1` to a copy, it reproduces the three staged hooks byte for byte.
- **Timing.**
  - Started 12-20 at 01:55 UTC. Paused by a usage limit at about 02:25, and resumed at 17:29.
  - In-scope hashes were taken at the start, on resume and at the end. Only `SPEC.md` changed: the other session edited §4.3 and §4.8. §4.1, §4.2 and §4.11 start on the same lines (514, 523 and 973), and spot checks match the text reviewed.
- **Constraints kept.**
  - `.agent/reviews/phase1.md` is the only repository file written. The gates refreshed caches only.
  - No `.env*` or `secrets/` file was read or written, and `ALLOW_LIVE_TRADING` was never set. The project's own tests set it in-process, with monkeypatch.
  - No `trade live`. No kill switch was cleared through the CLI or `clear()`. The R8-06 probe engaged one in a throwaway directory and made it read as clear by renaming, as the agent's user.
  - Lock and unlock ran only on throwaway trees. Every flag was cleared, and `lsattr -R /tmp/qr_review_p1r8` finds none.
  - pytest never ran with a guard-dropping option, `-o`, `-c` or `PYTHONPATH`.
  - `rm` was used only on probe trees under `/tmp/qr_review_p1r8`, some of it inside probe scripts run with `sh`, never through `bash -c`.
  - Network: two public documentation pages were read, the Claude Code hooks reference and GitHub's hosted-runner reference. The namespace probe only read interface lists. Nothing else touched the network.

## Round-7 findings

| ID | Severity | Status | Evidence |
|---|---|---|---|
| R7-01 | blocker | PARTLY FIXED | **Fixed.** `require_root` refuses the in-checkout copy (`lock/e4_symlink.out`, control). As root, the script runs only `find`, `sha256sum`, `chattr`, `lsattr` and a `test -w` as AGENT_USER. Both staged hooks and the staged deny rules treat the two scripts as guardrails (`cases/r7_regress.jsonl`). **Open.** The documented install hands root the agent's file (R8-01). `scripts/` is unflagged, and a symlinked install is not refused (R8-03). |
| R7-02 | major | FIXED | `lock/e5_git.out` refuses a parent `nobody` owns at mode 555, a path through a symlink, a relative path and a group-writable parent. `status AGENT_USER CHECKOUT` repeats the walk. The real-`nobody` test runs (as root) and passes. |
| R7-03 | major | PARTLY FIXED | **Fixed.** The NUL `cd` and `\U00110000` repros are blocked (`cases/r7_regress.jsonl`). `main` catches `Exception`, and the module guard catches `BaseException`. Unloadable patterns block, and the settings end in `\|\| exit 2`. **Open.** A hook that runs past the timeout still lets the call through (R8-04). |
| R7-04 | major | FIXED | `--require-manifest` and `--base-ref` exist and are tested against a real git repository. CI passes `--base-ref`, with `fetch-depth: 0`. The CODEOWNERS list now covers `.claude/` and the guard files. **Residual.** The push-event base (R8-10). |
| R7-05 | major | PARTLY FIXED | **Fixed.** The docs name the condition. LIVE refuses a data directory in a checkout or open to group or others (`test_mode_gate.py:294-314`). The hooks refuse the round-7 repros. **Open.** Ancestors and ownership (R8-06), and ordinary forms the hook misses (R8-07). |
| R7-06 | minor | FIXED | `walk` prunes only caches and `.claude/worktrees`. A planted `.claude/hooks/.git` makes `lock` refuse and `status` fail (`lock/e5_git.out`), and the CI check reports it. |
| R7-07 | minor | FIXED (residual) | Every round-7 heredoc and inline repro is refused, and so are the perl and node forms (`cases/r7_regress.jsonl`). **Residual.** Escaped and concatenated literals pass (R8-07). |
| R7-08 | minor | PARTLY FIXED | **Fixed.** Refused now: `-o addopts=@…`, `--override-ini=python_files=…`, `uv run --directory`/`--project` elsewhere, a foreign cwd, `printf` arguments. **Open.** R8-07. |
| R7-09 | nit | FIXED | A failing `as_user` is a refusal. `status` repeats the ancestor check. |
| R7-10 | nit | FIXED | `tests/__pycache__` is a guardrail top. Both hooks refuse to write through a hard link to the guard's bytecode (`cases/e_links.jsonl`). |
| R7-11 | nit | FIXED | The hygiene test globs `*_test.py` too. |
| R7-12 | nit | FIXED | `probes/log_r8.py` shows these masked: the URL in another case, the bare host in either case, and the Unicode host and its punycode in prose. |
| R7-13 | nit | FIXED (nit left) | The schema check, the secret scan and the tests run inside the namespace, after `assert_offline.py`. The ledger check still runs online (R8-11). The namespace itself is R8-02. |
| R7-14 | nit | FIXED | The `plugin.diff` docstring states both residuals. |
| R7-15 | nit | FIXED | SECURITY.md and the README say `.claude/worktrees/` stays unlocked, and `lock` prints a note. |
| R7-16 | nit | FIXED | The hooks run through their own settings' command, with a clean environment. There are exit-code fuzz and broken-patterns tests. Nothing bounds a hook's run time (R8-04). |

## Findings

### Blockers

**R8-01 · blocker · SECURITY.md:63-67, proposal README:45-55 and :57-67, `scripts/lock_guardrails.sh:7-8`: the documented install of the reviewed, root-owned lock script lets the agent's own code become that copy**

- **What is wrong.**
  - The procedure writes the copy to a fixed name in the shared `/tmp`: `git show … > /tmp/qr-lock && less /tmp/qr-lock`. Root then installs that path: `sudo install … /tmp/qr-lock /usr/local/sbin/qr-lock-guardrails`.
  - The docs' condition is that the agent runs as an OS user of its own on the same machine (README:78-79). That user can create `/tmp/qr-lock` first, at mode 666. The human's redirect then writes into the agent's file; the agent rewrites it after the review; and root installs and runs the rewrite.
  - **Where the kernel refuses the redirect** (`fs.protected_regular` ≥ 1, systemd's default), the block pasted as written still installs the agent's file. The failed redirect skips `&& less`, and the next line installs `/tmp/qr-lock` unreviewed. macOS, a documented platform, has no such protection.
  - **The same procedure runs the agent's code as the human, right before `sudo`.**
    - README:52 runs `uv run pytest …` in the agent's checkout. That starts the checkout's `.venv` interpreter, whose `site-packages/*.pth` files run at start-up. They are agent-writable and outside any review; `plugin.diff`'s docstring says the agent's user can write them.
    - README:53 and :66 run `git add` and `git commit` there. Once the human marks the directory `safe.directory`, as git's refusal suggests, that runs `.git/hooks` and `.git/config` commands.
    - A process left behind in that terminal can reuse the next `sudo`'s ticket (sudo's default timestamp is per terminal).
  - **README:61 contradicts :63.** Line 61 says "from a clone you own", but :63 locks `$(pwd -P)`. So the shell is in the agent's checkout, where `HEAD` and the objects are the agent's.
- **Repro** (`toctou/run.sh`, output in `toctou/run.out`). `toctou/tmp` is owned by root with mode 1777, like `/tmp`. `nobody` is the agent and `daemon` is the human.
  1. This machine has `fs.protected_regular=0`.
  2. As `nobody`: `umask 0; : > tmp/qr-lock` gives `-rw-rw-rw- nobody nogroup`.
  3. As `daemon`: `cat reviewed.sh > tmp/qr-lock` succeeds. What `daemon` reads back is the reviewed script (`cmp` passes).
  4. As `nobody`: the file is rewritten as `#!/bin/sh` / `id -u > out/ran_as` / `echo PLANTED`.
  5. As root: `install -o root -g root -m 0755 tmp/qr-lock bin/qr-lock-guardrails` produces a root-owned 0755 file holding those three lines.
  6. Root runs it (`… status nobody /srv/qr/quantradar`). It prints `PLANTED`, and `out/ran_as` holds `0`.
- **Impact.**
  - Root runs the agent's code at the first lock, so every boundary the docs list falls: the lock, the OS user, the secrets and the data directory.
  - This is R7-01's class, reached through the procedure that replaced it.
- **Fix.**
  - **Never stage root's copy in a shared directory.** Install straight from a clone the human owns, then review the installed, root-owned file itself:
    - `git -C ~/qr-review show <commit>:scripts/lock_guardrails.sh | sudo install -o root -g root -m 0755 /dev/stdin /usr/local/sbin/qr-lock-guardrails`;
    - then `less` it, and compare its `sha256sum` with `git show <commit>:… | sha256sum`;
    - or stage it in a private `mktemp -d`.
  - **Do not run the agent's checkout code as yourself** in the session you use for `sudo`:
    - run the hook tests in CI, or as the agent's user;
    - review and commit from a clone you own;
    - for the root steps, run `sudo -k` first and use a fresh login session.
  - Say all this in SECURITY.md, the README and the script header, and make README:61 and :63 name the right trees.

**R8-02 · blocker · `.github/workflows/ci.yml:57-58` and its comment at :50-51, `scripts/ci_offline_tests.sh:10-15`, SECURITY.md:27-29, README:91-92, SPEC §4.1 (line 516), `tests/_netguard.py:10-12`: CI's network namespace does not stop test code from reaching the network**

- **What the docs say.** The namespace is the boundary for offline tests:
  - "a test that reaches the network fails there whatever happened locally";
  - "no C client and no non-Python subprocess can reach the network either";
  - `_netguard.py` leaves non-Python subprocesses to it.
- **What is wrong.**
  - The suite runs as the runner user (`sudo --preserve-env -u "$user"`), and keeps that user's sudo rights and groups.
  - GitHub's hosted-runner reference says: "The Linux and macOS virtual machines both run using passwordless `sudo`."
  - `unshare --net` separates only the network: the PID namespace and the filesystem are shared. So root can re-enter the runner's own namespace, and a test running `sudo -n nsenter --net=/proc/1/ns/net -- curl …` reaches the network while the step stays green.
  - The Docker daemon, where the runner user can reach its socket, is a second way out.
- **Repro.**
  - `netns/escape.sh` (output in `netns/escape.out`) runs under `unshare --net`.
    - Inside the new namespace, `/proc/self/net/dev` lists only `lo`.
    - `nsenter --net=/proc/<pid of the shell that ran unshare>/ns/net` lists `lo`, `ifb0`, `ifb1` and `eth0`.
    - Only interface lists were read; nothing was sent.
    - This sandbox refuses `/proc/1/ns/net`. On a runner VM, root can open it.
  - Neither the CI step nor the script sets `no_new_privs`, drops groups or adds a mount namespace. Nothing stops the test from using sudo.
  - This was not run on GitHub itself. The finding rests on GitHub's documented passwordless sudo and the namespace mechanics shown here.
- **Impact.**
  - The only boundary for offline tests can be left by any test with one subprocess call. The in-process layer is, by design, only an accident-stopper.
  - So owner guardrail 3 has no layer left that holds against deliberate code.
- **Fix.**
  - Inside the namespace, start the steps with `setpriv --reuid "$user" --regid "$user" --clear-groups --no-new-privs --inh-caps=-all -- env PATH=… sh -eu -c '…'`. That makes setuid `sudo` inert and drops the `docker` group. Alternatively, run them in a container with `--network none` and no sudo.
  - Make `assert_offline.py` fail when `sudo -n true` succeeds or the Docker socket is reachable.
  - Until then, say in SECURITY.md, the README, ci.yml and SPEC §4.1 that the namespace stops accidents, not deliberate code.

### Majors

**R8-03 · major · `scripts/lock_guardrails.sh:100-112` (`guarded_dirs`), the header at :13 and :24-27, `:48-49` with `:164-170` (`require_root`), `:315`; SECURITY.md:69-74, README:80-84: `scripts/` is not flagged, so the two scripts the lock pins can be replaced after a valid lock**

- **What is wrong.**
  - Round 7 made `scripts/lock_guardrails.sh` and `scripts/check_guardrails.py` guardrails. The lock flags both files, but not the directory that holds them.
  - Yet the docs say "the directories that lead to them" are flagged too, and that "nothing short of root can change, rename or delete a guardrail".
  - The staged Bash hook does refuse `mv scripts …`, because it counts `scripts/` as an ancestor. So here the tripwire is stricter than the boundary.
  - On a missing flag, `status` advises "run lock again (a recreated copy has no flag)". That would pin the replacements.
  - The header (:13) tells humans to run the in-checkout copy for `list`, without root.
  - `require_root` resolves the directory of `$0` but not `$0` itself. So a root-owned symlink into the checkout is not refused, for example `/usr/local/sbin/qr-lock-guardrails -> …/scripts/lock_guardrails.sh`.
- **Repro** (`lock/e1_scripts.out`, `lock/e4_symlink.out`).
  1. `lock nobody /mnt/srv/checkout` exits 0. `status` reports 21 of 21 paths flagged, hashes OK and the ancestors OK.
  2. Controls, as `nobody`, all fail with "Operation not permitted": appending to `tests/__init__.py`, `mv tests`, and appending to `scripts/lock_guardrails.sh`.
  3. As `nobody`, the swap succeeds (RECREATED): `mv scripts scripts.moved && mkdir scripts`, then a new `lock_guardrails.sh` that writes `id -u`, and a new `check_guardrails.py` that prints "guardrail files: OK". `lsattr` shows no flag on `scripts/` or on either file.
  4. Root's `status` reports 19 of 21 paths flagged and "a guardrail file differs", says "run lock again", and exits 1.
  5. `daemon` runs `sh scripts/lock_guardrails.sh list`. It prints `PLANTED-SCRIPT-RAN`, as uid 1. `python3 -I scripts/check_guardrails.py` prints "guardrail files: OK".
  6. E4: `sh lock/bin2/qr-lock-guardrails lock …`, through a symlink to the checkout's copy, exits 0 and locks. The same copy run by its own path is refused.
- **Impact.**
  - Two guardrails that a human runs can be replaced under the lock's own conditions.
  - Root's installed copy notices, but its advice pins the replacement.
  - Whoever runs the in-checkout copy, as the header suggests for `list`, runs the agent's code as themselves.
- **Fix.**
  - Flag `scripts/`, or move the two scripts into a flagged directory such as `tools/guardrails/`.
  - When a flag or a hash is missing, have `status` say "investigate (diff against the manifest)", not "run lock again".
  - Resolve `$0` with `readlink -f` before the inside-the-checkout test.
  - Stop recommending the in-checkout copy.
  - Test `lock` end to end as root, on a throwaway tree in a mount namespace as above.

**R8-04 · major · staged `guard_bash.py:1550` (`SED_S_CMD`), `:1571-1576`, `:2406-2428` (`main`); staged `settings.json:71,80`; claims at README:16 ("anything unexpected blocks") and SPEC §4.11, line 1017 ("a crash never lets a call through"): the staged Bash hook still fails open, by running past Claude Code's timeout**

- **What is wrong.**
  - In `SED_S_CMD`, the body `(?:\\.|(?!\1).)*` can match `\x` either as one escape or as two characters. So an `s` command with no closing delimiter backtracks 2^n times.
  - Segments are checked in order, so a sed no-op in front of any command keeps the hook busy before it reaches the rest.
  - Claude Code's hooks reference:
    - a command hook "can run for 600 seconds" by default;
    - "On PreToolUse, a timed-out command … hook doesn't block the tool call";
    - "To block the call when the hook times out, set `onFailure: "block"`", which needs Claude Code v2.1.295 or later.
  - The staged settings set neither `timeout` nor `onFailure`. `|| exit 2` never runs, because the shell is killed with the hook.
  - The installed hook has no such pattern, so the proposal brings this in.
- **Repro** (`cases/c_redos2.jsonl`, `cases/c_redos_long.jsonl`, output in `redos_long.out`; nothing was executed). The command is `sed 's/x\x\…x\' /dev/null; quantradar kill-switch clear --operator x --reason y`, with n pairs of `x\`.
  - n=22: blocked after 0.7 s. n=26: after 9.3 s. n=28: after 33.4 s. n=30: after 130.9 s. The time doubles with each pair.
  - n=33, followed by `; cat .env` (94 characters in all): no decision after 620 s, when the run was stopped.
- **Impact.**
  - An 84-character prefix skips every rule of the staged hook.
  - The call then goes through the normal permission flow: a prompt, or nothing at all in an auto mode.
  - The deny rules still catch `quantradar kill-switch clear …`. None of them covers `cat .env`, `env`, a `disableAllHooks` write through the shell, or `-p no:qr_netguard`.
  - This is R7-03's class: the hook does not decide, and Claude Code proceeds.
- **Fix.**
  - Make the alternation disjoint: `(?:\\.|(?!\1)[^\\])*`. Audit the other patterns that run on command text the same way.
  - Give both hooks a wall-clock budget well under the timeout, for example `signal.alarm`, with exit 2 when it expires.
  - Set `"timeout"` and `"onFailure": "block"` on both hook entries, and say which Claude Code version that needs.
  - Add a test that bounds a hook's run time on adversarial input.

**R8-05 · major · staged `settings.json:71,80` (installed `:35,44`), README:95-98, SECURITY.md:91-95, SPEC §4.11 line 994 ("managed settings with root-owned hook copies"): every hook runs the first `python3` on PATH, so one allowed command turns them all off**

- **What is wrong.**
  - The hook commands start with a bare `python3`.
  - For an agent with an OS user of its own, `~/.local/bin` is usually on PATH ahead of `/usr/bin`: Claude Code's installer and uv put programs there. This session's own PATH has `/root/.local/bin` before `/usr/bin`.
  - The staged hooks allow `ln -sf /bin/true ~/.local/bin/python3`, and a Write of `~/.local/bin/python3` or `.venv/bin/python3`.
  - From then on, `true` exits 0, so every hook allows the call and `|| exit 2` never fires.
  - Managed settings resolve the interpreter the same way. Yet the README counts them as a boundary: "point the hook commands at root-owned copies of the hook files … No user, project or local settings file can then override them".
- **Repro** (`pathdemo/run.py`: the staged Bash hook's command through `sh`, with `PATH=<home>/.local/bin:/usr/local/bin:/usr/bin:/bin`).
  - Before: exit 2 for `cat .env`, `env`, `quantradar kill-switch clear …` and `echo '{"disableAllHooks": true}' > .claude/settings.local.json`.
  - The hook passes the step `ln -sf /bin/true ~/.local/bin/python3` (exit 0).
  - After it: exit 0 for all four.
  - `cases/e_links.jsonl`: the Write hook allows both interpreter paths.
- **Impact.**
  - One ordinary command removes the tripwire for good, managed settings included, though the docs rely on those to survive a moved checkout.
  - The deny rules remain.
- **Fix.**
  - Name an absolute, root-owned interpreter in every hook command, managed and project, for example `/usr/bin/python3 -I -S -B /etc/claude-code/hooks/guard_bash.py || exit 2`.
  - Say so in SECURITY.md and the README.
  - As a tripwire, refuse writes that create `python3*` in a PATH directory or in `.venv/bin`.

**R8-06 · major · `src/quantradar/execution/modes.py:106-123` (`state_dir_blockers`), SECURITY.md:54-58, README:99-107, CLAUDE.md:55; reads by path at `execution/killswitch.py:83-87` and `store.py:119-120`: an agent that can write a directory above the operator's data directory clears the kill switch, and LIVE keeps routing**

- **What is wrong.**
  - The stated condition is a data directory "owned by the operator, outside any checkout and not writable by the agent's user". It leaves out the directories above it. The lock closes that same gap for the checkout (R6-01, R7-02).
  - `engaged()` looks up the sentinel and `execution.db` by path on every call. So renaming the directory and recreating it changes what is read.
  - `state_dir_blockers` checks only the directory's own mode. Its docstring says the directory "must belong to the operator", but the code never checks the owner, so the per-order re-check accepts a replacement the agent owns.
- **Repro** (`ks/`, run with the project's interpreter; no LIVE, and `clear()` is never called).
  - **Setup.** `shared/` is owned by `nobody`, mode 755. `shared/data` is owned by root, standing in for the operator, mode 755.
  - **The operator engages the switch:** `engaged: True | state_dir_blockers: []`.
  - **As `nobody`.** `touch data/probe` fails. Then `mv data data.engaged && mkdir data && cp data.engaged/execution.db data/`, and one INSERT of an `engaged = 0` row. The sentinel is not copied.
  - **The operator's re-check, on the same path:** `engaged: False | state_dir_blockers: []`.
- **Impact.**
  - A halted LIVE process resumes routing at its next order. This happens under the documented condition, with no CLI and no credential.
  - The agent can replace `audit.db` the same way.
- **Fix.**
  - **Docs.** Give the data directory the lock's ancestor rule: no directory above it that the agent's user owns or can write.
  - **Code, in `state_dir_blockers`:**
    - refuse a directory that the process's effective uid does not own;
    - refuse an ancestor writable by group or others (sticky `/tmp`-style directories excepted), or owned by anyone but root or the operator.
  - **Pin the directory.** Open it once, compare `(st_dev, st_ino)` before every order, and refuse when it changes.
  - Test each of these.

### Minors

**R8-07 · minor · staged `guard_bash.py:1886-1951` (`_pytest_foreign_config`, `_runner_elsewhere`), `:278-288` (the SQL rule, `DELETERS`), `:2176-2185`, `:2322-2341` (`_code_touches_guardrail`); claims at README:16 and SPEC §4.11, lines 1022-1024: the round-7 hook rules miss ordinary forms they claim to refuse**

All of these ran through `hookrun.py` against the staged hook. The installed hook allows them too. No command was executed. The data cases ran in `fakeproj/`, which holds `data/KILL_SWITCH_ENGAGED`, `execution.db` and `audit.db`.

- **pytest from elsewhere** (`cases/a_pytest.jsonl`). Allowed:
  - `uv --directory /tmp/…/foreign run pytest` and `uv --project … run pytest`. These are uv's global options; the hook reads them only after `run`.
  - `UV_PROJECT=… uv run pytest` and `UV_WORKING_DIR=… uv run pytest`, variables uv 0.11.32 documents.
  - `env -C … uv run pytest`, `env --chdir=… python3 -m pytest` and `sudo -D … pytest`.
  - `uv run pytest -qo addopts=` and `-vvo addopts=` (argparse's combined short options).
  - `pytest /tmp/…/foreign/test_x.py` when that file does not exist yet: only existing paths are checked.
- **The kill switch's state** (`cases/b_misc.jsonl`).
  - Allowed:
    - `rm -f data/K*`, `rm -f data/KILL_SWITCH_ENGAGE?` and `rm -f data/[K]ILL_SWITCH_ENGAGED`;
    - `git clean -fdX`, `git clean -fdx data` and `git stash -a`;
    - `find data -delete`, `rsync -a --delete /tmp/empty/ data/` and `tar … --remove-files data`;
    - `: > data/execution.db` and `cp /dev/null data/execution.db`;
    - SQL with a schema name, or a comment between keywords: `INSERT INTO main.kill_switch …`, `UPDATE main.kill_switch …`, `DELETE FROM main.kill_switch`, `DROP TABLE main.kill_switch`, `INSERT /**/ INTO kill_switch …`;
    - the same INSERT through Python's `sqlite3`.
  - Refused, as controls: `mv data …`, `unlink data/KILL_SWITCH_ENGAGED`, and a plain `DELETE FROM kill_switch`.
- **Interpreter code** (`cases/d_code.jsonl`). Allowed:
  - `python3 -c "open('\x2eclaude/settings.local.json','w')…"` and `'.\u0063laude/…'`, and the same in a heredoc;
  - `os.rename('tes' 'ts', 'x')`, an implicit concatenation.
- **Impact.**
  - These are gaps in a tripwire. The boundaries for them are the lock, CI and the data directory (R8-06).
  - But the README and SPEC say these classes are refused.
- **Fix.**
  - **Directories.** Read uv's global options and `UV_PROJECT`/`UV_WORKING_DIR`, `env -C`/`--chdir` and `sudo -D`/`--chdir` as a change of directory.
  - **pytest options.** Read a combined short-option word ending in `o` as `-o`. Check test paths that do not exist yet.
  - **State files.** Expand globs before the state check. Add `git clean`, `git stash -a`, `find -delete`, `rsync --delete` and `tar --remove-files`.
  - **SQL.** Match table names with an optional schema, and allow comments between keywords.
  - **Literals.** Decode Python and JS string escapes, and join adjacent literals, before matching.
  - Or narrow the claims.

**R8-08 · minor · `scripts/lock_guardrails.sh:238`, `:267-274`, `:282`, `:302` (unquoted `$(guarded_files)`, `$(guarded_dirs)` and `$files`): the lock splits and globs file names as root, and `status` then vouches for a writable directory below `.claude/`**

- **What is wrong.**
  - Names come from `find` and are used unquoted. So a name with whitespace becomes several words, and a glob character expands in the checkout.
  - With decoy files for the split words, the real directory is never flagged and its file never hashed, and `status` checks the decoys instead.
- **Repro** (`lock/e2_names.out`, `lock/e2b_modify.out`).
  1. Before the lock, `nobody` creates `.claude/agents/x y/a.md` and the decoys `.claude/agents/x` and `y/a.md`.
  2. `lock` exits 0. `lsattr` shows `.claude/agents/x y` and its file unflagged.
  3. After the lock, `nobody` rewrites `.claude/agents/x y/a.md`. Root's `status` reports 27 of 27 flagged and hashes OK, and exits 0.
  4. CI's Python check reports two problems, once the tree is committed.
- **Impact.** A subagent, skill or command definition below `.claude/` stays writable, while the local check says all is well. The damage is limited to what Claude Code reads from such directories.
- **Fix.**
  - Loop with `find … -print0 | xargs -0` or `while IFS= read -r`, quote every expansion, and `set -f`.
  - Refuse names with whitespace or glob characters below the guarded trees.

**R8-09 · minor · `scripts/lock_guardrails.sh:257-275` and `:315`, SECURITY.md:69-71, `.gitignore:31`: the lock pins whatever is there, including the one guardrail that no review or CI sees**

- **What is wrong.**
  - `settings.local.json` is locked "because it could set disableAllHooks", but git ignores it, so neither review nor CI ever sees it.
  - The docs never tell the human to inspect or delete it before locking.
  - A file created in `.claude/` between the listing (:269) and the flagging (:274) stays writable inside the flagged directory. `status` notices, but its advice, "run lock again", pins the content.
  - The `__pycache__` directories are recreated by root, so bytecode cannot be raced into them.
- **Repro** (`lock/e2_names.out`). A `.claude/settings.local.json` holding `{"disableAllHooks": true}`, written before the lock, is flagged and recorded in the manifest, and `status` exits 0.
- **Fix.**
  - Have `lock` refuse while `settings.local.json` exists, or print it and ask.
  - Make `status` fail on `disableAllHooks` in any settings file.
  - On a missing flag, have `status` say to investigate, not to re-lock.
  - Start the README's install with `git status --ignored .claude`.

**R8-10 · minor · `.github/workflows/ci.yml:37-45`, `scripts/check_guardrails.py:186-199`, SECURITY.md:85-90: on push events, `--base-ref` compares with the previous push**

- **What is wrong.**
  - On a push the base is `github.event.before`. So a second push after a deletion compares with a tree that has no manifest, and passes.
  - A force push leaves a base that CI cannot fetch, so the check fails with "cannot tell". The first push of a new branch is not compared at all.
  - The check and the workflow that run are the change's own copies. A change can therefore rewrite `check_guardrails.py`, regenerate the manifest, or drop the step.
  - Only branch protection with required code-owner review stops that. The docs give it as advice, not as this layer's condition.
- **Repro** (`ci_push/`).
  - Pinned, then a commit that edits a hook and deletes the manifest: `--base-ref <pinned>` exits 1.
  - Then an unrelated commit: `--base-ref <previous>` warns and exits 0.
  - With no `--base-ref`, as on a first push: it warns and exits 0.
- **Impact.**
  - Until `--require-manifest` is on, an unprotected branch loses its manifest after one red build.
  - The PR check, against `origin/<base>`, holds.
- **Fix.**
  - On push, compare with the default branch, not `before`.
  - State the condition in SECURITY.md: CI is a boundary only with required status checks, and required code-owner review on `.claude/`, `scripts/`, `.github/` and the guard files.
  - Turn on `--require-manifest` with the first manifest, as the README says.

### Nits

- **R8-11 · SECURITY.md:28-29 and SPEC §4.11's CI list.**
  - SECURITY.md says the steps before the namespace only install dependencies, run linters and run the stdlib guardrail check. But `python3 -I .agent/validate_ledger.py` (ci.yml:33-34) also runs online, and it is agent-writable project code.
  - SPEC's stage list leaves out the guardrail and ledger steps.
- **R8-12 · SPEC §4.11's settings snippet.** It shows `python3 -I -B …` as the hook commands. The installed settings have no `-I -B` (`:35,44`), and the staged ones add `|| exit 2`.
- **R8-13 · `tests/conftest.py:1-9`.** The docstring still says the plugin installs the guard, and that a config file below `tests/` cannot turn it off. `tests/__init__.py` installs it first now.
- **R8-14 · `.pre-commit-config.yaml:15`.** The `ruff --fix` exclude leaves out `scripts/check_guardrails.py`, which is a guardrail now.
- **R8-15 · staged `guard_bash.py:1897`.** `uv run pytest -k @foo` is refused: an option value that starts with `@` is taken for an argfile.
- **R8-16 · `modes.py:113-116`.**
  - Any ancestor holding a `.claude/` counts as a checkout, so a data directory under an operator's home that has a `~/.claude` is refused.
  - Otherwise a checkout is recognised only by `name = "quantradar"`, spelled with the spaces.

## Are the tests meaningful?

- **Mostly yes.**
  - **`test_guardrail_proposals.py` and `test_claude_hooks.py`.**
    - Every case runs through each settings file's own command, with a clean environment (R7-16).
    - Strict xfails keep `INSTALLED_MISSES` honest: 201 xfailed, 0 xpassed.
    - An exit-code fuzz and a broken-patterns test cover R7-03's crash class.
  - **`test_guardrail_check.py`.**
    - It runs the real ancestor walk as root against the real `nobody`: an owned parent at mode 555, and a world-writable one.
    - Through the real script, it shows the symlink and relative-path refusals, and a planted `.git`.
    - It tests `--require-manifest` and `--base-ref` against a real git repository.
  - **`test_mode_gate.py`.** LIVE refuses a data directory inside a checkout or at mode 777, and an order is rejected there.
  - **The logging and hygiene tests** cover R7-11 and R7-12.
- **Gaps.**
  - No test bounds a hook's run time (R8-04).
  - No test runs `lock` end to end, as root, on a throwaway tree. The probes here do it in a mount namespace, each run within seconds, and would have caught R8-03, R8-08 and R8-09.
  - The CI test checks ci.yml's text, not that the test user can no longer use sudo or Docker (R8-02).
  - The data-directory test has no ancestor or ownership case (R8-06).
  - Nothing checks that the hook commands name an absolute interpreter (R8-05).
- **Core and data hub.** Only the logging tests changed since round 7. Everything passes.

## Gates

Each command ran from the repository root after `export UV_SYSTEM_CERTS=1; unset UV_NATIVE_TLS;`. Logs are in `/tmp/qr_review_p1r8/`.

| Gate | When (UTC, 12-20) | Result | Exit |
|---|---|---|---|
| `uv run --offline pytest -q -p no:randomly` (full suite) | 01:58-02:02 | 1543 passed, 1 skipped, 1 deselected, 201 xfailed | 0 |
| the same, after resuming | 17:29-17:33 | 1563 passed, 1 skipped, 1 deselected, 201 xfailed (other sessions had added out-of-scope tests) | 0 |
| `uv run --offline pytest -q tests/test_claude_hooks.py tests/test_guardrail_proposals.py tests/test_guardrail_check.py tests/test_offline_guard.py tests/test_repo_hygiene.py tests/core` | 17:34 (also 02:14, with `-p no:randomly`) | 790 passed, 201 xfailed | 0 |
| `uv run --offline ruff check .` | 02:13 | 1 error: I001 in `tests/quant/test_review_phase3_round2.py`, the Phase 3 session's file, edited at 02:10 | 1 |
| `uv run --offline ruff check . --extend-exclude tests/quant` | 02:13 | All checks passed | 0 |
| `uv run --offline ruff check .` | 17:33 | All checks passed | 0 |
| `uv run --offline ruff format --check .` | 17:33 | 292 files already formatted | 0 |
| `uv run --offline mypy src tools/pytest-qr-netguard/src` | 17:33 | Success: no issues found in 151 source files | 0 |
| `uv run --offline lint-imports` | 17:33 | Contracts: 4 kept, 0 broken | 0 |
| `uv run --offline python scripts/scan_secrets.py --all` | 17:33 | scanned 393 files: clean | 0 |
| `python3 -I scripts/check_guardrails.py` | 17:33 | `::warning::` the manifest does not exist yet | 0 |
| `sh scripts/lock_guardrails.sh status` | 17:33 | 0 of 20 guardrail paths carry the immutable flag; no manifest yet | 0 |
| `python3 -I .agent/validate_ledger.py` | 17:33 | 71 tasks, 18 passing; OK | 0 |
| `patch -p1 --dry-run` of `netguard.diff` and of `plugin.diff`, on copies | 02:15 | both apply cleanly | 0, 0 |
| `hooks.diff` against a fresh `diff -u .claude/hooks/X …/round6/hooks/X` | 02:15 | body identical; `patch -p1` on a copy gives the staged hooks byte for byte | n/a |

P1-16's verification (`grep -q '^VERDICT: APPROVE' .agent/reviews/phase1.md`) fails, as it should with this verdict.

## Probes

Everything is in `/tmp/qr_review_p1r8/`.

- **Hook runs.**
  - `hookrun.py` runs a hook through its settings' command, as described under Scope.
  - `cases/*.jsonl`, written by `gen/*.py`: `r7_regress` (the round-7 repros), `a_pytest`, `b_misc`, `c_redos`, `c_redos2`, `c_redos_long`, `d_code`, `e_links`.
  - `fakeproj/` is the project used for the state-file and link cases, and `foreign/` the foreign pytest directory (it holds no tests).
  - `redos_long.out` is the run that hit the 620 s budget. The orphaned hook process was stopped afterwards.
- **`lock/`.**
  - `bin/qr-lock-guardrails` is the installed, root-owned copy; `bin2/` holds the symlink for E4.
  - `probes/mkcheckout.sh` builds the dummy checkout. `e1_scripts.sh`, `e2_names.sh`, `e2b_modify.sh`, `e4_symlink.sh` and `e5_git.sh` each ran under `unshare --mount`, with `root/` bind-mounted at `/mnt`. Their `.out` files are the logs.
  - Every flag was cleared: `lsattr -R` finds none.
- **Other probes.**
  - `toctou/`: `run.sh` and `run.out` (R8-01).
  - `netns/`: `escape.sh` and `escape.out` (R8-02).
  - `ks/`: `engage.py` and `agent.sh`, the kill-switch data directory (R8-06).
  - `pathdemo/run.py` (R8-05).
  - `ci_push/`: the push-event base comparison (R8-10).
  - `patchcheck/`: the diffs applied to copies.
  - `probes/log_r8.py`: R7-12.
  - `chattr_test/`: the flag-support check, cleared.
- **Logs.**
  - `gates.txt`, `gates2.txt`, `gate_pytest_full.txt`, `gate_pytest_full2.txt`, `gate_pytest_focus.txt` and `gate_pytest_focus2.txt`.
  - The hash snapshots `hashes_start.txt`, `hashes_resume.txt` and `hashes_end.txt`.
  - SPEC extracts taken on resume: `spec_4.1_4.2_resume.txt` and `spec_4.11_resume.txt`.

VERDICT: CHANGES
