# Guardrail proposal (Phase 1 review rounds 3 to 10)

The agent may not change `.claude/`, `tests/_netguard.py`, `tests/__init__.py`, the `qr_netguard` plugin or the
lock and check scripts, so the fixes for the review findings that live there are staged here for a human to
review and install. The cases are in `tests/test_guardrail_proposals.py`, `tests/test_claude_hooks.py`,
`tests/test_guardrail_check.py` and `tests/test_guardrail_lock.py`. They run every case against these staged
files and against the installed ones; each hook runs the way its own `settings.json` runs it (exec form or
`sh -c`, a clean environment, Claude Code's decision on a timeout or crash). Cases the installed files still miss
run as strict expected failures until you install this; after that they pass and their markers drop away.

This round supersedes round 6 (everything in it is included).

## What changes

| File | Change | Findings |
|---|---|---|
| `hooks/guard_bash.py` | Rounds 3 to 7 (see `hooks.diff`: bash syntax, wrappers, interpreters, pytest switches, config files, guardrail paths and their ancestors, the kill switch's state, SQL on the execution tables, fail-closed on anything unexpected). **Round 8:** the sed `s` command pattern no longer backtracks exponentially, and the hook has a wall-clock budget (10 s, exit 2) and a size limit (100 000 characters), with a watchdog that exits if even the alarm cannot run; creating or replacing a `python3*` in a PATH directory, `~/.local/bin`, `~/bin` or a virtual environment's `bin` is refused; uv's global options before `run`, `UV_PROJECT`/`UV_WORKING_DIR`, `env -C`/`--chdir` and `sudo -D`/`--chdir` count as running from another directory; combined short pytest options (`-qo addopts=`) are read like argparse reads them, and test paths outside the project are refused whether or not they exist yet (an option value starting with `@` is no longer taken for an argfile); globs on the kill switch's state are expanded first, and `git clean -x/-X`, `git stash -a/--all`, `find -delete`, `rsync --delete`, `tar --remove-files`, `: >`, `cp /dev/null` and writers' targets are covered; SQL with a schema name or comments between keywords is refused; adjacent string literals are joined and Python/JS escapes decoded before matching **Round 9:** options that take no value may precede a guardrail script (`python3 -I scripts/check_guardrails.py` runs, like `python3 scripts/check_guardrails.py`), and find's own patterns (`-path './src/*'`) are read the way find matches them, not as shell globs. Known gaps of the tripwire: SQL built at run time against the execution database (`'INS' + 'ERT …'`, `bytes.fromhex(…).decode()` in a Python one-liner); the operator-owned data directory is the boundary there. **Round 10:** find's patterns are tried against the paths find prints, which begin with each start path as written (`find /abs/repo -path '/abs/repo/.e*' -exec cat {} +` passed), and a negated test counts for what it keeps (`find . -not -path './.git/*' -exec grep …` reads `.env`) | R8-04, R8-05, R8-07, R8-15, R9-05, R9-06, R10-03 |
| `hooks/guard_write.py` | Round 7, plus the same budget and watchdog, and a Write or Edit that creates a `python3*` where it would run by name | R8-04, R8-05 |
| `hooks/_patterns.py` | Round 7, plus `INTERPRETER_NAME`, `bin_dirs()` and `replaces_interpreter()` | R8-05 |
| `settings.json` | Each hook in exec form, with no shell: `"command": "/usr/bin/python3", "args": ["-I", "-S", "-B", "${CLAUDE_PROJECT_DIR}/.claude/hooks/guard_bash.py"]`, so no `python3` planted on PATH can stand in for the interpreter; `"timeout": 30` and `"onFailure": "block"`, so a hook that times out or fails blocks the call. This needs **Claude Code v2.1.295 or later**: check `claude --version` first. Exec form (`args`) arrived in v2.1.139, and a version before it ignores `args` and runs `/usr/bin/python3` alone, which reads the event as a program: every call goes ahead and no hook does anything. `onFailure` arrived in v2.1.295, and a version before it runs the call when a hook times out. Once installed, try a command the hooks refuse (`cat .env`): if it runs, they are off. If your root-owned interpreter is elsewhere, change the `command` path; a missing interpreter then blocks every call, it never lets one through | R8-04, R8-05, R9-07 |
| `scripts/lock_guardrails.sh` | See below | R8-01, R8-03, R8-08, R8-09, R9-03, R9-04, R9-08, R9-09, R9-11, R10-04, R10-05 |
| `scripts/check_guardrails.py` | A `.git` in `scripts/` fails the check too; the docstring says how a human verifies a lock with it, and that CI is a boundary only for what lands, with branch protection and code-owner review of everything but the ordinary code | R8-03, R8-10, R9-02 |
| `netguard.diff` | Docstring of `tests/_netguard.py`: `tests/__init__.py` installs it from source, and the plugin too | R4-02, R5-02 |
| `plugin.diff` | The `qr_netguard` plugin refuses to run with a bytecode prefix and when the `tests` package was not loaded from the checkout's `tests/__init__.py`; its docstring lists what can drop it and what it cannot see | R5-02, R6-01, R6-03, R7-14 |

`hooks.diff` and `scripts.diff` are the full diffs of `hooks/` against `.claude/hooks/` and of `scripts/` against
the repository's `scripts/`.

### The lock script

- **No staging in a shared directory, and nothing run from the agent's checkout** (R8-01). The header's install
  procedure writes the reviewed copy into a private `mktemp -d`, installs it as root, and compares the installed
  file's hash with the one you read. Then it checks the lock from your own clone: copy the manifest there and run
  your `check_guardrails.py`. OK means every locked file is the reviewed commit's, byte for byte, and that
  nothing else is locked. Do all of it in a fresh login session, after `sudo -k`.
- **`scripts/` is flagged**, with the two scripts in it, so they cannot be swapped after a valid lock (R8-03).
  While locked, the root of `scripts/` takes no new file, like the root of `tests/`: unlock to add a script.
  As root the script refuses a copy of itself reached through a symlink into the checkout (`$0` is resolved), and
  a copy that anyone but root could replace (the file, or a directory above it, not owned by root, or writable by
  others without the sticky bit). When a flag or a hash is missing, `status` says to investigate and not to lock
  again. The header no longer suggests running the copy in the checkout for anything.
- **Names are literal** (R8-08): `set -f`, a newline as the only field separator, every expansion of a list split
  on lines only, and `lock` refuses any name below the guarded trees with whitespace or a glob character.
- **What no review sees is refused** (R8-09): `lock` refuses while `.claude/settings.local.json` exists or a
  settings file mentions `disableAllHooks`, and `status` fails on either.
- **Found while fixing these:** as root, the old script followed what the agent planted. A symlink under
  `.claude/` named a file that `chattr +i` then flagged, or that the manifest redirect then overwrote (a planted
  `.claude/guardrails.sha256 -> /etc/...`), and hashing a planted FIFO hung. Now:
  - `lock` refuses symlinks and special files on every guarded path;
  - it refuses while the agent's user runs any process, and gives up if one appears before everything is frozen;
  - it empties the bytecode caches and creates the manifest as the agent's user, never as root;
  - it flags directories parents first, then files;
  - only then does it check what it froze (every path is still what it listed, every cache is empty, the
    manifest is one plain file), hash it, and write the manifest into that frozen plain file;
  - any failure takes off exactly the flags this run set, children first, and `unlock` also works children
    first and never through a symlink.
- **Round 9:**
  - **A second name is refused** (R9-04). `chattr +i` acts on the file itself, so a hard link the agent planted
    below `.claude/` made root flag (and `unlock` clear) a file outside the checkout. `lock` refuses a guarded
    file with more than one name, checks again once the directories are frozen (no name can be added then) and
    before any file is flagged, and `unlock` leaves such a file flagged and says so.
  - **A process that starts mid-run** (R9-03). The idle check ran once, at the start, so a cron or `at` job of
    the agent's user could rewrite a guardrail before the freeze, and `status` said OK. `lock` now checks again
    once everything is frozen and gives up if a process of that user appeared; the procedure expires the account
    while it runs (`usermod --expiredate 1`), so cron, `at` and logins start nothing; and `lock` and `status` say
    that they record what is frozen, and that only your own check shows it is what you reviewed. A process that
    starts and ends between the two checks is beyond the script: that is what the expired account and your check
    are for. Killed processes linger a moment as zombies, so the first check waits up to three seconds for them.
  - **A failed lock leaves no manifest** (R9-08): `abandon` removes the one it began, as the agent's user, so
    `status` says nothing is locked instead of telling you to investigate.
  - **macOS and the BSDs read the flag with `stat -f %Sf`** (R9-09): the flag names alone. `ls -lO` also printed
    the file's name and owner, so "schg" in either counted, and the BSDs spell that option `-o`.
  - **Restore as the agent's user** (R9-11): after a failed `status`, the reviewed files go back into the agent's
    checkout as `AGENT_USER`, from your clone, without the agent's `.git`:
    `git -C ~/qr-review archive <commit> -- PATHS | sudo runuser -u AGENT_USER -- tar -x -C /srv/qr/quantradar`
    (`runuser` works while the account is expired). As yourself or as root, a link planted in the checkout would
    lead the write elsewhere.
- **Round 10:** the idle check matches the agent's processes by effective and by real user (R10-04), so a setuid
  program it started (`su` waiting for a password) counts, and the header says which steps are Linux's (R10-05).

`tests/test_guardrail_lock.py` runs `lock`, `status` and `unlock` end to end as root on throwaway trees, each in
its own mount namespace with `nobody` as the agent's user. It covers:

- every swap, edit and plant the lock must stop, and the files that must stay writable;
- each refusal above, with a victim file outside the tree that must stay unflagged and unchanged;
- a running agent process, one that starts mid-run, a planted hard link (also through `unlock`), and a writable
  ancestor;
- copies of the script in untrusted places;
- the investigate message, and a second lock;
- your own check passing on the result.

Those cases skip without root (CI runs unprivileged). The flag reader for macOS and the BSDs is checked without
root, with stand-ins for `uname` and `stat`.

## Already in the repository

The agent may change these, and did:

- **The kill switch's data directory** (R8-06, R8-16): LIVE refuses a data directory that the process's effective
  user does not own, or that is writable by group or others. It also refuses one with an ancestor owned by anyone
  but root or that user, or writable by group or others without the sticky bit. The directory is pinned by device
  and inode when the kill switch opens it, and every order re-checks it, so a directory renamed and recreated
  under the running process stops trading. A checkout is recognised by `src/quantradar` beside `.claude/`, or by
  its `pyproject.toml` read as TOML, so `~/.claude` alone no longer counts.
- **CI** (R8-02, R8-10, R8-11, R9-01, R9-02, R10-01, R10-02). One step runs online, and nothing of the change runs in
  it: only locked third-party wheels are installed, without the project and the test plugin, and a throwaway user
  `qrtest` is made. Every later step runs through `scripts/ci_offline.sh` as that user.
  - **The step cannot write the host, whatever its permissions** (R10-01). GitHub's image makes `/opt` and
    `/usr/share` world-writable and has a directory of `/opt` on the runner's PATH, so a step could leave a `bash`
    or a `python3` there for the runner, outside the sandbox, or for the next step's own proof. Now one
    `mount_setattr` call makes the whole mount tree read-only for the step (`scripts/ci_sandbox.py`); it writes only
    to new memory-backed mounts, on a copy of the checkout, and the proof reads the kernel's mount table instead of
    walking a list of paths. Root runs only the system's own programs, the step gets a fixed PATH and only named
    variables, and a crash runs no helper of the host's.
  - **No step changes a later one, and the change does not decide its own checks** (R10-02). The environment is
    read-only too; a step that needs the project installs it in a private layer that goes away with it. The guardrail
    hashes, the secret scan, the import contracts, the lint and the types run first, without the project installed,
    from code-owned scripts and configuration. `scripts/check_contracts.py` also refuses what the import graph cannot
    see: a package directory without `__init__.py` hid an LLM SDK from every contract.
  - `.github/CODEOWNERS` now exists, and owns everything but the ordinary code.
  - `tests/test_offline_guard.py` runs the sandbox for real as root, on a host laid out like GitHub's image with
    everything on it mode 777, and tries to plant a program on the PATH, move the tool cache, write the file commands
    and the environment, and reach a daemon and a process outside.
  - Not run on GitHub itself. The workflow's own lines were rehearsed, unedited, against a mock-up of its image.
- `.pre-commit-config.yaml` keeps `ruff --fix` off `scripts/check_guardrails.py` (R8-14), and the docstring of
  `tests/conftest.py` says `tests/__init__.py` installs the guard (R8-13).
- SECURITY.md, CLAUDE.md and SPEC.md say which layers are boundaries and under which conditions (R8-01, R8-02,
  R8-05, R8-06, R8-10, R8-11, R8-12), now with the CI sandbox and the code-owner rule (R9-01, R9-02, R10-01, R10-02:
  SECURITY.md has a section on what CI promises and what it does not), the Claude Code versions (R9-07),
  group-writable ancestors (R9-10) and who restores what (R9-11).

## Install

Review this in a clone you own (for example from a pull request), never by running anything in the agent's
checkout: its `.venv` runs `.pth` files at every interpreter start, its `.git` runs config commands and hooks, and
the agent can change all of them. Let CI run the tests, or run them as the agent's user, never as yourself in
the session you use for `sudo`. In your clone, at the commit that carries this proposal:

```sh
p=.agent/guardrail-proposals/round7
cp "$p"/hooks/*.py .claude/hooks/
cp "$p"/settings.json .claude/settings.json
cp "$p"/scripts/lock_guardrails.sh "$p"/scripts/check_guardrails.py scripts/
patch -p1 < "$p"/netguard.diff
patch -p1 < "$p"/plugin.diff
git add .claude scripts tests/_netguard.py tests/__init__.py tools/pytest-qr-netguard
git commit -m "Install guardrail proposal (Phase 1 rounds 3-10)"
```

Push it and let CI pass. Then put the files of that commit into the agent's checkout from your clone, as
`AGENT_USER`, never as yourself or as root (whom a link planted there would lead elsewhere):
`git -C ~/qr-review archive HEAD | sudo runuser -u AGENT_USER -- tar -x -C /srv/qr/quantradar`. A `git pull` in that
checkout would fetch whatever the agent's own remote serves, and run its hooks (R10-06). Your check at the end is
what proves the result. Then stop the agent and lock, following the header of `scripts/lock_guardrails.sh`, in a
fresh login session (`sudo -k` first):

```sh
d="$(mktemp -d)"
git -C ~/qr-review show HEAD:scripts/lock_guardrails.sh >"$d/qr-lock" && less "$d/qr-lock"
sudo install -o root -g root -m 0755 "$d/qr-lock" /usr/local/sbin/qr-lock-guardrails
sha256sum /usr/local/sbin/qr-lock-guardrails "$d/qr-lock"       # the same hash twice
sudo usermod --expiredate 1 AGENT_USER                          # no cron, at or login starts its processes
sudo pkill -KILL -u AGENT_USER; sudo pkill -KILL -U AGENT_USER  # lock refuses while it runs anything
sudo qr-lock-guardrails lock AGENT_USER /srv/qr/quantradar      # the physical path of the agent's checkout
cp /srv/qr/quantradar/.claude/guardrails.sha256 ~/qr-review/.claude/
(cd ~/qr-review && python3 -I scripts/check_guardrails.py)      # your copy: OK, or do not trust the lock
sudo usermod --expiredate '' AGENT_USER                         # once your check says OK
# add --require-manifest to the guardrail step in .github/workflows/ci.yml, then in ~/qr-review:
git add .claude/guardrails.sha256 .github/workflows/ci.yml && git commit -m "Pin the guardrails"
```

`~/qr-review` is your clone, and `/srv/qr/quantradar` the agent's checkout; the lock refuses a checkout whose
parent or any directory above it the agent's user owns or can write. Claude Code reloads `settings.json` when it
changes; restart running sessions to be sure the new hooks run.

## What is a boundary, and when

A static check of bash keeps losing to new shell syntax, and in-process checks lose to code running in the same
process. Each review round has found a new class. So the hooks and the in-process test guard are tripwires: they
stop accidents and the ordinary forms, and they say why. The boundaries are these, each under its condition (see
`SECURITY.md`):

1. **The agent's own OS user, or a sandbox or container.** An agent that runs as you can do whatever you can,
   including moving your checkout aside. Run it as a user of its own, with no passwordless `sudo`.
2. **Immutable guardrail files.** The lock flags every guardrail file and the directories that lead to them
   (`tests/`, `tools/`, `scripts/`, `.claude/`). It does so only after checking that `AGENT_USER` runs nothing
   (and again once everything is frozen) and neither owns nor can write any directory above the checkout's
   physical path; otherwise it refuses and says what to change. Under that condition nothing short of root can change, rename or delete a guardrail, or
   plant a file next to one. Root runs only the installed, reviewed copy of the script, and your own check
   proves that what it locked is the reviewed commit. Run `unlock` before editing a guardrail and `lock` again
   after; if `status` fails, investigate instead. `.claude/worktrees/` stays unlocked: never start a session
   there. A pycache prefix tree outside the checkout and the plugin's metadata in the virtual environment are
   beyond any flag here; the plugin refuses to run with a prefix, and CI is the boundary there.
3. **CI**, for what lands, under branch protection: required status checks, and required code-owner review
   (`.github/CODEOWNERS` owns everything but the ordinary code). `scripts/check_guardrails.py` fails when a guardrail
   file differs from `.claude/guardrails.sha256`, when a `.git`, bytecode or an extension module sits next to one, or
   when a change deletes a manifest the default branch has. Add `--require-manifest` once you have pinned. A run
   executes the change's own workflow and scripts, so a pull request's own run proves nothing about a change to
   those. SECURITY.md, "CI", says what each check promises.
4. **Managed settings.** Copy the deny rules and hooks into a root-owned `/etc/claude-code/managed-settings.json`
   (macOS: `/Library/Application Support/ClaudeCode/`), with `"disableAllHooks": false`. Run the hooks there in
   exec form: an absolute, root-owned interpreter (`/usr/bin/python3 -I -S -B`), root-owned copies of the hook
   files, `timeout` and `onFailure: "block"`. No user, project or local settings file can then override them, no
   program on the agent's PATH can stand in for the interpreter, and they survive a moved or recloned checkout.
   This applies to every project on the machine.
5. **Secrets and state out of reach.** Keep credentials and `ALLOW_LIVE_TRADING` out of the agent's environment,
   and keep no credential file its OS user can read: put `.env` files outside the checkout, owned by another user
   with mode 600, or use a secrets manager, or Claude Code's sandbox with a filesystem deny for them. The deny
   rules cover the Read and Edit tools only.
   Every paper or live process needs a data directory (the kill switch, `execution.db`, the audit vault) that:
   - the operator owns;
   - is outside any checkout;
   - has no directory above it that the agent's user owns or can write.

   LIVE refuses one that breaks the parts it can see. The kill switch is a file and a database row, and whoever
   can write them can clear it. The in-app gates for live trading and for clearing the kill switch add friction:
   a terminal, an operator, a reason and a one-time code typed back. But a program can give a child a
   pseudo-terminal. What holds is that the agent lacks the environment and credentials LIVE needs, and cannot
   write the operator's data directory.
