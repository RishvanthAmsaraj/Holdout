# Security

Holdout can place real orders and handles broker and data credentials. This page says how to report a
problem and how the project protects money, secrets and the test suite, including from AI coding agents that
work in the repository.

## Reporting a vulnerability

Please do not open a public issue. Use GitHub's private vulnerability reporting on the repository (Security →
Report a vulnerability) and include a minimal reproduction. You should get a reply within a week.

## Invariants the code enforces

- **No direct order path for language models.** An LLM, the radar synthesizer or an MCP client can only produce
  a `StrategyIntentEvent` or `ProposedOrder`. Every order passes synchronously through the deterministic
  `RiskEngine` and the execution-mode gate; only the `RiskEngine` can mint the signed `ApprovedOrder` that broker
  adapters accept. The MCP server exposes research tools. Where the operator allows it (off by default), an
  agent may also file a proposal; the risk engine refuses it or passes it on to a person, and never approves it.
- **Safe default mode.** `ExecutionMode` defaults to `SHADOW` or `PAPER`. `LIVE` needs `ALLOW_LIVE_TRADING=true`
  in the environment and an interactive confirmation on the command line (the account id and a one-time code
  typed back on the terminal). It refuses to start, and rejects every order, when its data directory (the kill
  switch, `execution.db`, the audit vault) is inside a Holdout checkout, not owned by the process's user,
  writable by group or others, below a directory owned by anyone but root and that user or writable by group or
  others (sticky directories such as `/tmp` excepted), or no longer the directory the kill switch opened. The
  kill switch can only be cleared through the CLI by a named operator at a terminal, with the same kind of code.
- **The dashboard cannot trade.** It can halt trading, test a strategy, ask what the risk engine would say to an order,
  and fetch prices; each needs a header that no other site's page can send, and the bearer token wherever there is one.
  It has no route that places an order, approves one, or starts trading again.
- **Offline tests.** Every test and `smoke_radar` check runs on fixtures and mocks, with no API keys and no
  network: `tests/__init__.py` (every test directory is a package, so every test module imports it first) and the
  `qr_netguard` pytest plugin block non-loopback sockets, DNS and HTTP clients. Both are in-process layers that
  stop accidents: code run on the developer's machine can always reach the original sockets, and pytest options
  or a bytecode prefix can be bent against them. What holds against code is CI's sandbox (below).
- **Secrets stay out of the repository.** Credentials come from the environment or a secrets manager; logs and
  errors redact them; `scripts/scan_secrets.py` runs in CI.

## Guardrails for AI coding agents

`CLAUDE.md` tells agents the rules; these layers enforce them, from weakest to strongest. Only the last ones are
boundaries, and only under the conditions they state: an agent that runs as your own OS user can do whatever you
can, so give it a user (or a sandbox, or a container) of its own.

1. **Permission deny rules** in `.claude/settings.json`: the Read and Edit tools may not open `.env*` or
   `secrets/`, no live-trading or kill-switch commands, no edits to the guardrail files. They do not cover what a
   Bash command reads.
2. **PreToolUse hooks** (`.claude/hooks/`): they parse shell commands and file writes and block secret reads,
   environment dumps, live trading, clearing the kill switch, bypasses of the network guard and changes to the
   guardrails. They catch the ordinary and the obfuscated forms, but a static check of shell can always be
   outrun (a script written in one step and run in the next, a path computed at run time). A tripwire, not a
   wall. A hook that times out or crashes must block, not let the call run: the proposal in
   `.agent/guardrail-proposals/round7/` runs each hook in exec form, with an absolute, root-owned interpreter
   (`/usr/bin/python3 -I -S -B`, so no `python3` planted on the agent's PATH can stand in), a time budget inside
   the hook, and `"timeout"` with `"onFailure": "block"` in `settings.json`. Exec form (`args`) needs Claude Code
   v2.1.139 or later: an older one ignores `args` and runs `/usr/bin/python3` alone, which reads the event as a
   program, and every call goes ahead, so no hook does anything. `onFailure` needs v2.1.295 or later: before it, a
   hook that times out lets the call through. Run v2.1.295 or later, and once the hooks are in place, try a
   command they refuse (`cat .env`): if it runs, they are off. The tripwire's known gaps include SQL built at run
   time against the execution database (`'INS' + 'ERT …'`, `bytes.fromhex(…).decode()` in a Python one-liner):
   there the boundary is the operator-owned data directory (layer 3).
3. **In-app gates** for the money-moving actions: LIVE needs `ALLOW_LIVE_TRADING=true` in the environment, live
   credentials, `--confirm-live`, the typed account id and a one-time code typed back on the terminal; clearing
   the kill switch through the CLI needs a terminal, an operator, a reason and the same kind of code. The code is
   friction against automation, not proof of a human: a program can give a child a pseudo-terminal and read the
   code from it. What an agent cannot get round is what it does not have:
   - keep `ALLOW_LIVE_TRADING` and the live credentials out of its environment and out of every file its user
     can read (this is what keeps it from trading live);
   - keep the data directory of every paper or live process (`QR_DATA_DIR`: the kill switch's sentinel and
     `execution.db`, the audit vault) owned by the operator and outside any checkout, with no directory above it
     that the agent's user owns or can write. The kill switch is a file and a database row: whoever can write
     that directory can clear it without the CLI, and whoever can write a directory above it can move it aside
     and put a copy without the switch in its place. LIVE refuses what it can see: a data directory inside a
     Holdout checkout (the default `data/` is one), one its own user does not own, one writable by group or
     others, one below a directory owned by anyone but root or that user or writable by group or others without
     the sticky bit, and one renamed or replaced since the process opened it (every order re-checks its device and
     inode). That the agent's user is not the operator is yours to arrange.
4. **Immutable guardrail files.** The lock script runs as root, so a human runs only a reviewed copy of it,
   and nothing at all from the agent's checkout. The agent can change every file there, including its `.venv`,
   whose `.pth` files run when any of its Python starts, and its `.git`, whose config and hooks run with git.
   Review and commit from a clone you own, and let CI run the tests (or run them as the agent's user). In a fresh
   login session (`sudo -k` first), install the copy through a private directory, so no other user can swap the
   file between your review and root's install:

   ```sh
   d="$(mktemp -d)"
   git -C ~/qr-review show <reviewed-commit>:scripts/lock_guardrails.sh >"$d/qr-lock" && less "$d/qr-lock"
   sudo install -o root -g root -m 0755 "$d/qr-lock" /usr/local/sbin/qr-lock-guardrails
   sha256sum /usr/local/sbin/qr-lock-guardrails "$d/qr-lock"          # the same hash twice
   sudo usermod --expiredate 1 AGENT_USER                             # no cron, at or login starts its processes
   sudo pkill -KILL -u AGENT_USER; sudo pkill -KILL -U AGENT_USER     # nothing of the agent's may run meanwhile
   sudo qr-lock-guardrails lock AGENT_USER /srv/qr/quantradar
   cp /srv/qr/quantradar/.claude/guardrails.sha256 ~/qr-review/.claude/
   (cd ~/qr-review && python3 -I scripts/check_guardrails.py)         # your copy: OK, or do not trust the lock
   sudo usermod --expiredate '' AGENT_USER                            # once your check says OK
   ```

   The account stays expired while `lock` runs because cron and `at` start no job for an expired account (nor
   does a login); without that, remove its crontab and `at` jobs and turn off its linger (`loginctl
   disable-linger`) instead, and run no system service as it. The check in your own clone is the proof: it finds
   every locked file identical to the reviewed commit and nothing else locked. Then commit the manifest there.

   As root the script refuses to run from inside the checkout (a symlink to that copy included) or from a place
   anyone but root could change, and it executes nothing from the checkout. It makes immutable for everyone but
   root (`chattr +i` on Linux, `chflags schg` on macOS):
   - every file under `.claude/` and the `qr_netguard` plugin, `tests/_netguard.py`, `tests/__init__.py`,
     `scripts/lock_guardrails.sh` and `scripts/check_guardrails.py`;
   - the directories that lead to them: `.claude/`, `tests/`, `tools/` and `scripts/`. So none can be renamed and
     no file, such as a native extension, can be planted next to a guardrail; while locked, the roots of `tests/`
     and `scripts/` take no new file.

   Their `__pycache__` directories are emptied and flagged. It records the SHA-256 of every file in
   `.claude/guardrails.sha256`. `list` prints exactly what it flags; `status AGENT_USER CHECKOUT` checks every flag,
   the hashes, the settings and the ancestors again.

   A flag cannot stop someone who can write, or owns (and so can chmod), a directory above the checkout from
   moving the whole checkout aside and recreating its paths. So `lock` refuses unless `AGENT_USER` neither owns
   nor can write the checkout's parent or any directory above it, on the physical path: give the path without
   symlinks and start Claude Code there. It also refuses, and changes nothing, while:
   - `AGENT_USER` runs any process (it checks again once everything is frozen, and gives up, taking off every flag
     it set, if a process of that user appeared meanwhile; one that started and ended in between is beyond any
     check of the script, which is why the account stays expired and your own check is the proof);
   - `.claude/settings.local.json` exists (git ignores it, so no review or CI ever sees it, and it can set
     `disableAllHooks`), or a settings file mentions `disableAllHooks`;
   - a `.git` sits below the guardrails anywhere but `.claude/worktrees/`, which stays unlocked (never start a
     session in a worktree there);
   - a guarded path is a symlink, a special file or a file with a second name (a hard link: the flag goes on the
     file itself, which may be one outside the checkout), or has whitespace or a glob character in its name.

   It works on what it froze, so what it records is what is locked; whether that is what you reviewed, only your
   own check says (`status` compares with the manifest `lock` wrote). **If `status` fails, do not lock again**
   (that pins whatever is there now): unlock, compare the guarded files with the reviewed commit from your own
   clone, and restore them from it as `AGENT_USER`, never as yourself or as root, whom a link planted in the
   checkout would lead elsewhere, and without the agent's `.git`:

   ```sh
   git -C ~/qr-review archive <reviewed-commit> -- PATHS | sudo runuser -u AGENT_USER -- tar -x -C /srv/qr/quantradar
   ```

   (`runuser` works while the account is expired; elsewhere than Linux, use `sudo -u AGENT_USER`.) Lock again once
   your check says OK.

   Under those conditions this is the boundary for the guardrail files. It does not cover bytecode in a pycache
   prefix tree (`PYTHONPYCACHEPREFIX`) outside the checkout, nor the plugin's installed metadata in the virtual
   environment: the plugin refuses to run with a prefix, the hooks refuse to set one, and CI is the boundary there.
   Give the agent's user no passwordless `sudo`.

   The script in `scripts/` today predates Phase 1 review round 8. Install the proposal in
   `.agent/guardrail-proposals/round7/` first: it adds the `scripts/` flag, the refusals of planted settings,
   links (hard links too), odd names and running processes (before and after the freeze), the trusted-copy check,
   and the freeze-then-check order.
5. **CI**, for what lands under branch protection. `scripts/check_guardrails.py` fails the build when a guardrail
   file differs from the recorded hashes, when a `.git`, bytecode or an extension module sits next to one, or when
   a change deletes a manifest the base has (`--base-ref`: a pull request's target branch, and on a push the
   default branch). Add `--require-manifest` to the CI step in the commit that adds the first manifest. The next
   section says how CI holds, and what it does not promise.
6. **Managed settings.** Claude Code reads policy from a root-owned `managed-settings.json` (`/etc/claude-code/` on
   Linux, `/Library/Application Support/ClaudeCode/` on macOS). Nothing in user, project or local settings
   overrides a managed key. Put the deny rules and hooks there, with `"disableAllHooks": false`, and run each hook
   in exec form:
   - an absolute, root-owned interpreter as the `command` (`/usr/bin/python3`, with `-I -S -B` in `args`), never a
     bare `python3`: the first `python3` on the agent's PATH may be one the agent wrote, in `~/.local/bin` or a
     virtual environment;
   - root-owned copies of the hook files;
   - `"timeout"` and `"onFailure": "block"`.

   Both need Claude Code v2.1.295 or later (layer 2). This is the only layer that survives a moved or recloned
   checkout.

Keep real credentials out of the agent's reach entirely: out of its process environment, and out of every file
its OS user can read. A `.env` file in the checkout is protected only by the hooks (a tripwire) from a Bash
command; keep it outside the checkout, owned by another user with mode 600, or in a secrets manager, or run
Claude Code's sandbox with a filesystem deny for it.

## CI

What lands on the default branch has passed CI, if you turn on branch protection: required status checks, and
required review from code owners. Without those two settings nothing below holds. A run executes the workflow and
the scripts the change carries, so a pull request's own green run says nothing about a pull request that changes
them: your review of those files does. `.github/CODEOWNERS` asks for it on everything but the ordinary code
(`src/`, `tests/`, `config/` and the like), so a new file at the root (a `hatch.toml`, a `uv.toml`, a `conftest.py`)
or a new top-level directory needs it too. Check that the login in that file is yours: GitHub ignores a line whose
owner it does not know.

**One step runs online, and nothing of the change runs in it.** `Install` puts the locked third-party wheels in an
environment and makes a throwaway user. No source distribution is built, the project and the test plugin are left
out, and the change's uv configuration is not read.

**Every other step runs in a sandbox** (`scripts/ci_offline.sh`), which holds for code that tries to leave it:

- It is offline: a network namespace with loopback only, and no socket of a daemon outside in reach (Docker, D-Bus,
  systemd or systemd-resolved would use the network on the step's behalf).
- It can change nothing outside. Every file of the machine is read-only for the step, whatever its permissions:
  GitHub's Ubuntu image makes `/opt` and `/usr/share` world-writable, and puts a directory of `/opt` on the PATH of
  every later step. The step writes only to memory that goes away with it, on a copy of the checkout, so it cannot
  change a later step either: not its files, not the environment, not what the runner runs after it.
- It cannot get out: a throwaway user with no groups, no capabilities and `no_new_privs`, in its own process, mount
  and IPC namespaces, with none of the runner's variables or tokens.
- It proves all that from inside (`scripts/assert_offline.py`) before the step's command runs, reading what is
  writable from the kernel's mount table.

**Not every check means the same thing.**

- The guardrail hashes, the secret scan, the import contracts, the lint and the type check run none of the change's
  code. They run locked third-party tools and code-owned scripts, with code-owned configuration, in an environment
  the project is not installed in. A change confined to the ordinary code cannot decide their result. They are
  static: the contracts see no import whose name is put together at run time (the runtime firewall holds there),
  the secret scan knows the formats it knows, and a `noqa` or `type: ignore` is visible in the diff.
- The tests, the schema check, the ledger check and the wheel build run the change's own code, so a change that sets
  out to fake them can. They tell you about an honest change; the sandbox keeps a dishonest one from reaching
  anything else.

It was built and tested on Linux, and rehearsed against a mock-up of GitHub's image; it needs a kernel from 5.12.
