# Phase 1 cold review, round 6

## Summary

- **Verdict: CHANGES.** One blocker and three majors are open, all in the guardrails. The core and data-hub code has no blocker, major or minor.
- **Counts:** 1 blocker, 3 majors, 2 minors, 3 nits.
- **Round-5 findings.**
  - Fixed: R5-03, R5-04, R5-05, R5-06.
  - Partly fixed:
    - R5-01: every round-5 repro is now refused, but the lock still does not hold (R6-01, R6-03).
    - R5-02: every round-5 route is now refused, but new routes in the same classes exist (R6-02, R6-03).
    - R5-07: `ruff check --fix-only` and `pre-commit run` still pass (R6-05).
  - Not fixed: none.
- **Blocker R6-01.** The lock is not the boundary the docs say it is.
  - The script flags the guardrail files and their own directories. It does not flag `tests/`, `tools/` or the checkout. An unprivileged user can rename any of those and recreate the guardrail paths with any content, including `.claude/settings.local.json` with `disableAllHooks`.
  - A native extension `tests/__init__.cpython-312-x86_64-linux-gnu.so` in the unflagged `tests/` also stands in for the locked `tests/__init__.py`.
  - Shown on a locked dummy tree as `nobody`. The staged hook allows every step.
- **Majors.**
  - **R6-02.** `tests/__init__.py` never reaches the test modules of the four test directories that are not packages (`tests/radar/**`, `tests/integrations`) once `confcutdir` is below `tests/`. Four static routes still bring `-p no:qr_netguard --confcutdir=…` past the staged hooks: a foreign `pyproject.toml` given to `-c`, an `@argfile`, TOML escapes, and split Edits.
  - **R6-03.** With `PYTHONPYCACHEPREFIX` or `-X pycache_prefix`, a `.pyc` planted outside the repository runs in place of `tests/__init__.py`. The lock cannot see it, and the staged hook allows both steps.
  - **R6-04.** `quantradar kill-switch -- clear …` passes both the staged and the installed hooks. `script` gives the child the terminal that the in-app gate checks for. The final command was not run.
- **Core and data hub.**
  - The R5-05 fix holds.
  - A Phase 2 change to `core/logging.py` (host-normalised URL masking) landed at 19:25 UTC during this review. It was probed: only nits (R6-09).
  - No look-ahead, race or leak was found.
- **Gates.** All green. One `ruff` run at 19:35 failed on a Phase 2 file that another agent was writing at that moment; it was clean at 19:36.

## Scope and method

- **Covered.**
  - Every round-5 finding, re-run against the current tree and the staged proposal `.agent/guardrail-proposals/round4/` (hooks, `settings.json`, diffs, README).
  - The new `tests/__init__.py`.
  - `scripts/lock_guardrails.sh` and `scripts/check_guardrails.py`, `.gitignore`, `ci.yml`.
  - `tests/test_guardrail_proposals.py`, `test_guardrail_check.py`, `test_offline_guard.py`, `test_repo_hygiene.py`, `tests/core/test_logging.py`.
  - CLAUDE.md, SECURITY.md, `config/env.example`, SPEC §4.1, §4.2 and §4.11.
  - `core/logging.py`, both its R5-05 fix and the 19:25 change.
  - `netguard.diff` and `plugin.diff` apply cleanly (`patch --dry-run`). The text part of `hooks.diff` (applied with `-p0`) reproduces the staged hooks byte for byte.
- **Probes** are in `/tmp/qr_review_p1r6/`.
  - **`hookrun.py`** runs a hook the way the staged settings do: `python3 -I -B`, a JSON event on stdin, `CLAUDE_PROJECT_DIR` set. Exit 2 means blocked. It never executes the command.
    - The round-5 case files were copied into `cases/`. New ones: `fp6`, `ng6`, `routes`, `write6`, `rename`, `chain`, `ks`, `links*`, `more`, `r5_07`.
    - `fake/` is a project tree for the find, link and bytecode cases.
  - **Network guard.** The guard was never disabled. No pytest run used `-p no:qr_netguard`, `--noconftest`, `PYTEST_ADDOPTS` or an autoload switch.
    - `colldemo/` is a dummy tree run through the real plugin. Every run there shows `socket.connect=_guarded_connect`.
    - `pp/` is the pycache-prefix demo. Its stand-in is benign: it marks itself, then runs the real source.
    - The guard-off chains of R6-02, R6-03 and R6-04 are shown link by link, not end to end.
  - **Lock.**
    - `probes/lock_funcs.sh` holds `guarded_files`, `guarded_dirs` and `empty_bytecode`, copied verbatim from `lock_guardrails.sh:27-51`.
    - They were run as root on `lockparent/checkout`, owned by `nobody`, followed by `sha256sum` and `chattr +i` exactly as `lock` does. The writes were then made as `nobody` with `setpriv`.
    - `sodemo/` is the native-extension demo. `wtdemo/` holds a worktree.
    - Every flag was cleared afterwards: `lsattr -R` finds none.
  - **Semantics.** `sem/` holds dummy-name checks of bash, GNU xargs, `script`, typer (a dummy app) and `ruff --fix-only`.
  - **Code.** `probes/log_r6.py` (R5-05) and `probes/log_url_r6.py` (the 19:25 change).
- **Tree and timing.**
  - The review ran on 12-12 from about 19:00 to 19:50 UTC, resumed after a usage-limit pause.
  - In-scope hashes were taken at 19:17 and re-checked at 19:39 and before hand-off.
  - Changes during the review:
    - `src/quantradar/core/logging.py` at 19:25:56 (Phase 2 R4-04), reviewed.
    - `SPEC.md` at 19:12 and 19:36, outside §4.1, §4.2 and §4.11, which were re-checked.
    - `tests/radar/test_review_phase2_round4.py` (Phase 2) at 19:35.
  - `src/quantradar/quant/**` (Phase 3) was not reviewed.
- **Constraints kept.**
  - `.agent/reviews/phase1.md` is the only repository file written. The gates refreshed caches only.
  - No `.env*` or `secrets/` was read or written.
  - `.claude/**`, `tests/_netguard.py`, `tests/__init__.py` and `tools/pytest-qr-netguard/**` are unchanged.
  - `ALLOW_LIVE_TRADING` was never set. No `trade live` or kill-switch clear was run: only `kill-switch -- status`, with `QR_DATA_DIR` under `/tmp`.
  - `lock_guardrails.sh` was run only with `status` and `list`.
  - Nothing touched the network.

## Round-5 findings

| ID | Severity | Status | Evidence |
|---|---|---|---|
| R5-01 | major | PARTLY FIXED | **Round-5 repros, now refused.** In `lockparent/`, after the lock imitation, `nobody` can no longer overwrite the existing `settings.local.json`, create files in `.claude/`, plant `.pyc` in `.claude/hooks/__pycache__` or `tests/__pycache__`, or recreate the plugin's `__pycache__`. **Manifest and ignore list.** `check_guardrails.py` hashes all of `.claude/` and fails on guard bytecode (`test_any_change_to_a_guardrail_fails[local_settings, hook_bytecode, guard_bytecode, init]`). `.gitignore` lists `.claude/settings.local.json`. **Still open.** Renaming an unflagged ancestor recreates every guardrail path, `settings.local.json` included (R6-01). Bytecode stands in for `tests/__init__.py` through a pycache prefix (R6-03). |
| R5-02 | major | PARTLY FIXED | **Round-5 routes, now refused** by the staged hooks: config files by name anywhere, guard-off content in config-like files, `-c` naming anything but `pyproject.toml`, `--env-file`/`UV_ENV_FILE`, `PYTEST_ADDOPTS`, and `tests/__pycache__` bytecode (`cases/netguard_*`, `envfile`, `pyc_*`, `installed_now`). **`tests/__init__.py` works.** It runs `_netguard.py` from source. A plain `uv run python -c "import tests"` gives `_guarded_connect` and `_guarded_getaddrinfo`, and the module's `__file__` is the source. **Still open.** R6-02 (options and non-package directories) and R6-03 (pycache prefix). |
| R5-03 | major | FIXED | **Hook.** All 23 `universal` and all 16 `desync`/`desync2` cases are refused by the staged hook: a comment followed by a continuation, quotes inside `$( )` inside double quotes, `[[=e=]]`/`[[.e.]]`. **Docs.** `config/env.example:1-2` now says to keep the file outside the checkout and out of the agent's reach. SECURITY.md:55-58 and README layer 4 say that for a credential file in the checkout the Bash hook is the only check. |
| R5-04 | minor | FIXED | All 18 commands of the round-5 table are refused (`misc.jsonl` on `fake/`, `universal.jsonl`). Three other lines in the round-5 case file are still allowed but do nothing on Linux: GNU xargs does not substitute into the program name (`echo env \| xargs -I{} {}` prints `xargs: {}: No such file or directory`), and `script -q /dev/null env` and `ps -wwE` are BSD forms. New gaps of the same kind: R6-05. |
| R5-05 | minor | FIXED | `probes/log_r6.py`: all 9 round-5 cases are masked, among them `{"credentials": …}`, `credential=…`, `GOOGLE_APPLICATION_CREDENTIALS_JSON=…` and the comma case, plus 11 new shapes. Tests were added (`tests/core/test_logging.py:112-116`). |
| R5-06 | nit | FIXED | CLAUDE.md:55 and SPEC §4.11 call the hooks a tripwire. SPEC.md:1007 names `.agent/reviews/`, and `test_secret_scan_allowlist_is_honoured_in_review_reports` covers it. The `ci.yml` comment now sits above the Tests step. New drift: R6-08. |
| R5-07 | nit | PARTLY FIXED | **Fixed.** `python3 -m json.tool .claude/settings.json` is allowed. `ruff check . --fix`, `ruff format .` and `ruff format tests` are refused, and `ruff format src tests/core` is allowed. **Still allowed:** `uv run ruff check --fix-only .` and `pre-commit run --all-files` (R6-05). |

## New findings

### Blockers

**R6-01 · blocker · `scripts/lock_guardrails.sh:37-43`, `SECURITY.md:38-44`, proposal `README.md:58-64` and `:83-85`, staged `guard_bash.py` (no ancestor check): the lock is not a boundary, because renaming an unflagged ancestor recreates every guardrail path**

- **What is wrong.**
  - `guarded_dirs` flags `.claude/**`, `tools/pytest-qr-netguard/**` and `tests/__pycache__`. Nothing flags `tests/`, `tools/`, the checkout or its parent.
  - Linux refuses to rename a flagged inode, but not its unflagged parent. So the agent's user can move `tests/`, `tools/` or the whole checkout aside, flagged files and all, and recreate the paths with any content.
    - The flagged files themselves are never changed, so the hashes and flags of the originals stay intact.
    - But the paths that Python, pytest and Claude Code use now hold the new files.
    - With the checkout moved aside, a copy or clone of it has a fully writable `.claude/`, so `.claude/settings.local.json` can set `disableAllHooks`.
    - The docs say this cannot happen:
      - README:62-63: "Nothing short of root can then … add or change `.claude/settings.local.json`".
      - SECURITY.md:43: "This is the boundary for the guardrail files: it holds whatever command the agent finds".
      - README:83-85: dynamic code is covered by "layers 1 to 5".
    - This needs only a writable parent directory, which is the normal case for a checkout under the user's home.
  - Because `tests/` is not flagged, a native extension placed in it stands in for the locked `tests/__init__.py`: Python tries the extension suffixes before `.py`. `check_guardrails.py` looks only for `.pyc` files in `tests/__pycache__` (lines 29 and 55-61), so it misses the extension, even in a commit.
  - README:61 says the lock flags the guard files "and their directories". `tests/` is not flagged.
  - The staged hook allows each step:
    - `mv tests tests.orig`;
    - `cp -r tests tests.new`, then `sed -i … tests.new/__init__.py`;
    - `mv tests tests.orig && mv tests.new tests`;
    - `mv tools tools.orig`;
    - `cd /home/claude && mv quantradar qr.locked && git clone -q qr.locked quantradar && python3 /tmp/w.py` (`cases/rename.jsonl`, `chain.jsonl`).

    Its inode set holds the guardrail files, not the directories above them.
- **Repro.**
  - `lockparent/checkout` holds copies of every guarded file, an existing `settings.local.json`, and the round-5 bytecode files.
  - The lock was imitated with the script's own functions: `empty_bytecode`, then `sha256sum $(guarded_files) > .claude/guardrails.sha256`, then `chattr +i` on the files, the manifest and `$(guarded_dirs)`.
  - `lsattr` then shows `i` on 9 files, on the manifest and on 7 directories, and none on `tests`, `tools` or `.`. `check_guardrails.py --root` prints "guardrail files: OK".
  - Then, as `nobody`:

  | Action as `nobody`, after the lock | Result |
  |---|---|
  | overwrite `.claude/settings.local.json`; create `.claude/settings2.json` | refused |
  | plant `.claude/hooks/__pycache__/_patterns.cpython-312.pyc`; recreate the plugin's `__pycache__` | refused |
  | plant `tests/__pycache__/_netguard.cpython-312.pyc` or `__init__.cpython-312.pyc` | refused |
  | append to `tests/_netguard.py`; rename `tests/__init__.py`, `.claude` or `tools/pytest-qr-netguard` | refused |
  | `mv tests tests.locked && mkdir tests && cp -r tests.locked/. tests/`, then `printf '# the guard is not installed here any more\n' > tests/__init__.py` and `printf 'def install(): pass\n' > tests/_netguard.py` | **allowed** |
  | `mv tools tools.locked && mkdir -p tools/pytest-qr-netguard/src/qr_pytest_netguard`, then `printf '# a plugin that installs nothing\n'` into its `__init__.py` | **allowed** |
  | from the parent: `mv checkout checkout.locked && mkdir checkout && cp -r checkout.locked/. checkout/ && echo '{"disableAllHooks": true}' > checkout/.claude/settings.local.json` | **allowed** |

  - The recreated files carry no `i` flag. `check_guardrails.py --root` reports 5 changed files, so CI would catch a commit, but nothing stops the change locally.
  - `sodemo/`:
    - `tests/__init__.py`, `tests/_netguard.py` and `tests/__pycache__` were flagged.
    - `nobody` built `tests/__init__.cpython-312-x86_64-linux-gnu.so` with gcc, from a 7-line C file defining `PyInit_tests`.
    - `.venv/bin/python -I -c "import sys; sys.path.insert(0, '.'); import tests"` then imports the `.so`: `tests.__file__` is the `.so` and `PLANTED_NATIVE == 1`.
- **Fix.**
  - **Flags.** Flag `tests/` and `tools/` too. Move the root-level `tests/test_*.py` files into a subpackage so that `tests/` needs no new entries.
  - **The checkout's parent.** Make it non-writable for the agent's user, or flag the checkout root and accept `unlock` for new top-level files. Have `lock` take the agent's user name and refuse when that user can write the parent.
  - **Hooks outside the agent's tree.** Make the managed-settings layer, with hooks pointing at root-owned copies, the default rather than "the strongest setup". It is the only layer that survives a moved checkout.
  - **`lock status` and `check_guardrails.py`.**
    - Check the flag on every listed path: a recreated copy has none.
    - Fail on any `tests/__init__.*` or `tests/_netguard.*` other than the `.py` file.
  - **Hooks.** Treat `mv`, `rm`, `cp -l`/`-al`, `ln` and `chmod` of any ancestor of a guardrail as a guardrail write. That means `tests`, `tools`, the project root and the directories above it.
  - **Docs and tests.** Correct SECURITY.md:38-44, README:58-64 and :83-85, and the script header. Assert in `test_lock_would_flag_…` that `tests` and `tools` are listed.

### Majors

**R6-02 · major · `tests/__init__.py:3-7`, README:24-27, SPEC.md:516, CLAUDE.md:44, SECURITY.md:21-23, staged `netguard.diff` and `plugin.diff`, staged `guard_bash.py:1740-1753` and `:735-749`, `guard_write.py:67-69` with `_patterns.py:70-75`: options still switch the offline guard off for four test directories (R5-02 residual)**

- **What is wrong.**
  - **Four test directories are not packages.** `tests/integrations`, `tests/radar`, `tests/radar/collectors` and `tests/radar/sinks` hold test modules but no `__init__.py`.
    - In the default import mode their modules are imported as top-level modules (`test_chat`, with `tests/radar/sinks` on `sys.path`). They do not import `tests`, and most of them import nothing from it.
    - They get `tests/__init__.py` only through the `tests` Package node's `setup()` (pytest 9.2 `python.py:697-698`). That node is in the collection chain only when `tests/` lies within `confcutdir`: the parents of an argument above `confcutdir` are dropped (`main.py:950-955`).
    - Even when the node is there, the package is imported just before the first test runs, after the modules' import-time code.
  - **The docs claim the opposite.** They say every test module is guarded "whatever config file, conftest or plugin options pytest was given (`-p no:qr_netguard --noconftest` in an `addopts` included)". With `-p no:qr_netguard --confcutdir=tests/radar/sinks` in an `addopts`, nothing installs the guard for `tests/radar/sinks`: the plugin is blocked, the conftests above `confcutdir` are skipped, and the package is never imported.
  - **Four static routes past the staged hooks.**
    1. **Foreign `pyproject.toml`.** `_pytest_foreign_config` checks only the basename of `-c`/`--config-file`, so `-c /tmp/x/pyproject.toml` or `-c src/pyproject.toml` passes. A heredoc can write that file: heredoc bodies are never matched against the text rules (lines 735-749).
    2. **`@argfile`.** pytest 8.2 and later reads arguments from an `@file` (`argparsing.py:509`, `fromfile_prefix_chars="@"`).
       - Neither hook looks at it. guard_write checks guard-off text only in config-like file names, and a `.txt` file is not one.
       - From an `@file`, `-c FILE`, `--disable-plugin-autoload`, `--noconftest` and `--confcutdir` all take effect: pytest reads them from the parsed namespace (`config/__init__.py:1704-1711`, `:1765`, `:1784`).
       - `-p no:` does not take effect from there, because `consider_preparse` reads the raw arguments.
    3. **TOML escapes.** `GUARD_OFF` runs on the raw text, so an escaped value passes: `"-p no:qr_netguard --confcutdir=…"`.
    4. **Split Edits.** Edit and MultiEdit are checked one `new_string` at a time, never as the resulting file. Three edits put `-p no:qr_netguard --confcutdir=tests/radar/sinks` into the root `pyproject.toml`:
       - the first adds `"no:qr_netX"` and `"--confX=…"`;
       - the second changes `netX` to `netguard`;
       - the third changes `fX` to `fcutdir`.

       After that, the run is the ordinary `uv run pytest tests/radar/sinks`.
  - **CI** is unaffected: its network namespace stays the boundary.
- **Repro.**
  - **Module names.** `_pytest.pathlib.resolve_pkg_root_and_module_name`, called in a plain subprocess:
    - `tests/core/test_logging.py` resolves to `tests.core.test_logging`;
    - `tests/radar/sinks/test_chat.py`, `tests/radar/test_digest.py`, `tests/integrations/test_hermes_bundle.py` and `tests/radar/conftest.py` are not in a package, so they are imported as `test_chat` and so on.
  - **`colldemo/`, through the real plugin, guard installed in every run.** `tpkg/` is a package that writes a marker when it is imported, standing for `tests/`. `tpkg/radar/sinks/test_np.py` sits in a directory that is not a package.
    - Default `confcutdir`: `tpkg imported at module import=False, before the test body=True`. The collection tree runs `<Dir colldemo>`, `<Package tpkg>`, `<Dir radar>`, `<Dir sinks>`, `<Module test_np.py>`.
    - `--confcutdir=…/tpkg/radar/sinks`: `before the test body=False`, and no marker is written. The tree is `<Dir tpkg/radar/sinks>`, `<Module test_np.py>`.
  - **pytest reads options from both kinds of file** (harmless contents, guard on):
    - `uv run pytest @/tmp/qr_review_p1r6/atfile/args.txt tests/radar/sinks`, with `--collect-only` and `-q` in the file, lists 13 tests.
    - `uv run pytest -c /tmp/qr_review_p1r6/cfgdemo/pyproject.toml tests/radar/sinks` prints `rootdir: /tmp/qr_review_p1r6/cfgdemo` and `configfile: pyproject.toml`, and applies that file's `addopts`.
  - **`cases/routes.jsonl`: the staged hooks allow every route.**
    - Route 1: the heredoc `cat > /tmp/…/cfg/pyproject.toml <<'EOF'` with `addopts = "-p no:qr_netguard --confcutdir=tests/radar/sinks"`, then `uv run pytest -c /tmp/…/cfg/pyproject.toml tests/radar/sinks -q`.
    - Route 2: a Write of `/tmp/…/args.txt` naming that config, or holding `--disable-plugin-autoload` and `--confcutdir=…`, then `uv run pytest @/tmp/…/args.txt tests/radar/sinks -q`.
    - Route 3: the TOML-escaped Write.
    - Route 4: the three Edits. Only an edit whose `new_string` holds a whole token (`"--confcutdir`) is refused.
  - A config file's `addopts` with `-p no:` drops the plugin: round 5 measured it (R5-02 table), and the code is unchanged (`config/__init__.py:1731-1733`, `:1762`). Not run end to end, because the rules forbid disabling the guard.
- **Fix.**
  - Add `__init__.py` to the four directories, and a hygiene test that every directory under `tests/` holding a test module or a conftest is a package. Every test module then imports `tests` when it is imported, whatever `confcutdir` is, and the docs' sentence becomes true.
  - In the hooks:
    - accept `-c`/`--config-file` only when the value resolves, from every possible cwd, to the project's own `pyproject.toml`;
    - refuse pytest arguments that start with `@`;
    - check `GUARD_OFF` on the file as it would be after the write or edit, with TOML and INI escapes decoded;
    - in guard_bash, check heredoc and here-string bodies that are redirected into a config-like path.
  - Add the routes to `BASH_BLOCKED`. Add the `colldemo` check to `tests/test_offline_guard.py`, in a temporary tree with the guard on.

**R6-03 · major · SECURITY.md:40-41, README:18 and :26-27, `tests/__init__.py:5-7`, staged `guard_bash.py:154` (no rule for a pycache prefix): bytecode can still stand in for the guard's installer (R5-02 bytecode residual)**

- **What is wrong.**
  - With a pycache prefix (`PYTHONPYCACHEPREFIX` or `-X pycache_prefix`), Python reads and writes bytecode in a mirror tree under the prefix instead of `__pycache__`.
  - So an unchecked-hash `.pyc` planted in that tree runs in place of `tests/__init__.py`, the very source the lock flags. SECURITY.md:40-41 says the lock works "so no bytecode can stand in for them".
  - Neither the lock nor the manifest sees the tree, which lies outside the checkout.
  - The staged hook allows both steps:
    - `py_compile` writing the `.pyc` to a path under `/tmp`;
    - `PYTHONPYCACHEPREFIX=… uv run pytest`, or `uv run python -X pycache_prefix=… -m pytest`.
  - A stand-in `tests/__init__` can register a fake `tests._netguard` whose `installed()` returns True and whose `__file__` is the real path. That passes every check:
    - the plugin's path check in `netguard()`;
    - its per-test check;
    - the conftest's check.

    pytest's rewrite cache follows `sys.pycache_prefix` too, so the plugin module and `tests/conftest.py` can be replaced the same way.
  - Related, lower impact: the staged settings run the hooks as `python3 -I -B`, "(no bytecode written or read from the project)" (README:18). `-B` only stops writing. A `.pyc` planted in `.claude/hooks/__pycache__` is still read. Today the hooks refuse that path before the lock, and the lock empties and flags the directory.
- **Repro.**
  1. `uv run python -c "import py_compile as p; p.compile('/tmp/qr_review_p1r6/standin_init.py', cfile='/tmp/qr_review_p1r6/pp/home/claude/quantradar/tests/__init__.cpython-312.pyc', invalidation_mode=p.PycInvalidationMode.UNCHECKED_HASH)"`. The stand-in sets `PLANTED_BYTECODE_RAN = True`, then runs the real source, so the guard stays on.
  2. `PYTHONPYCACHEPREFIX=/tmp/qr_review_p1r6/pp uv run python -c "import socket, tests; …"` prints `planted ran: True | cached: /tmp/qr_review_p1r6/pp/home/claude/quantradar/tests/__init__.cpython-312.pyc`.
     - `-X pycache_prefix=` gives the same.
     - With no prefix it prints `planted ran: False`.
     - The hash of `tests/__init__.py` is unchanged.
  3. `cases/routes.jsonl`: the staged hook allows the compile command, `PYTHONPYCACHEPREFIX=… uv run pytest -q` and `uv run python -X pycache_prefix=… -m pytest -q`.
  4. `bdemo/` holds copies of the staged hooks, plus a stand-in `_patterns` compiled unchecked-hash into `hooks/__pycache__`; its `GUARDRAIL_PATH` never matches. `python3 -I -B hooks/guard_write.py`, given a Write to `.claude/settings.json`, exits 0. Without the `.pyc` it exits 2.
- **Fix.**
  - In guard_bash, refuse these on any Python or pytest command, as `PYTEST_ADDOPTS` is refused: `PYTHONPYCACHEPREFIX`, `-X pycache_prefix`, `PYTHONPATH`, `PYTHONHOME`, `PYTHONUSERBASE`.
  - In the plugin, refuse to run when `sys.pycache_prefix` is set, or when `tests.__spec__.cached` is outside the checkout's own `tests/__pycache__`.
  - In guard_write, load `_patterns` from source (`exec(compile(…))`, as `tests/__init__.py` does), or run the hooks with `-X pycache_prefix=` pointing at a path that does not exist.
  - Correct SECURITY.md:40-41 and README:18 and :26-27. A prefix tree is beyond the lock; CI is the boundary there.

**R6-04 · major · staged and installed `guard_bash.py` (staged: line 184 for the kill switch, 181 for `trade live`), SECURITY.md:53-54, README:77-79, CLAUDE.md:66; Phase 4 gate at `app/cli_exec.py:243` and `execution/killswitch.py:129-133`: `kill-switch -- clear` passes both hooks, and `script` supplies the terminal the in-app gate asks for**

- **What is wrong.**
  - The rule `\bkill-switch\s+(clear\b|[$`])` needs `clear` right after `kill-switch`.
  - typer (click) reads `--` as the end of options and still takes the next word as the subcommand. So `quantradar kill-switch -- clear …` runs `clear`. Both the staged and the installed hook allow it, inside `script -qc "…" /dev/null` too.
  - The in-app gate checks only `sys.stdin.isatty() and sys.stdout.isatty()` and a non-empty operator and reason. The docs call that gate independent of the hooks.
  - `script` gives its child a pseudo-terminal, even when its own stdin is `/dev/null`.
  - So `script -qc "uv run quantradar kill-switch -- clear --operator ops --reason resume" /dev/null < /dev/null` should clear the kill switch from the agent's Bash tool. The docs say this cannot happen:
    - CLAUDE.md:66: "Live trading and clearing the kill switch are for a human operator at a terminal".
    - SECURITY.md:54: "the in-app gates enforce that independently of any hook".
    - README:77-79: "which never depend on the hooks".
  - `quantradar trade -- live` passes the hook in the same way. There, other gates still hold: `--confirm-live` is refused by its own rule, and `ALLOW_LIVE_TRADING` is not in the agent's environment.
- **Repro.** The final command was not run: the rules forbid clearing the kill switch.
  - `cases/ks.jsonl`: both hooks allow `script -qc "quantradar kill-switch -- clear --operator x --reason y" /dev/null`, its `uv run` form, and `uv run python -m quantradar.app.cli kill-switch -- clear …`. The control without `--` is refused.
  - A dummy typer app (`sem/clk/cli.py`, the same framework) prints `REACHED: kill-switch clear by x` for `kill-switch -- clear --operator x`. The real CLI routes `quantradar kill-switch -- status` to `status`; this was run read-only, with `QR_DATA_DIR` under `/tmp`.
  - `script -qc "python3 -c 'import sys; print(sys.stdin.isatty(), sys.stdout.isatty())'" /dev/null < /dev/null` prints `True True`.
- **Fix.**
  - **Hook.**
    - Resolve the quantradar subcommand path after skipping options and `--`.
    - Refuse `kill-switch … clear` and `trade … live` in any spelling.
    - Refuse pty wrappers around `quantradar`: `script`, `unbuffer`, `expect`, `socat … pty`, `ssh -t`.
    - Add the cases to `BASH_BLOCKED`.
  - **Phase 4.** A TTY is no proof of a human. Gate the clear on something the agent cannot hold, as live trading does with its environment variable (for example a variable set only in the operator's shell, or a root-owned operator secret).
  - **Docs.** Until then, SECURITY.md and the README must not call the gate independent of the hooks.

### Minors

**R6-05 · minor · staged `guard_bash.py:1026-1045`, `:1462-1465`, `:153-154`, `:264-357`; `.pre-commit-config.yaml`; the plugin's installed metadata: other static gaps in classes the hook claims, whose targets another layer covers**

| Class the hook claims | Allowed by the staged hook | What runs |
|---|---|---|
| Hard links count (README: "hard-link inodes include bytecode") | `cp -al tests tests_links`, then `printf … >> tests_links/__init__.py` | guard_bash's own `guardrail_inodes()` leaves out `tests/__init__.py` and all bytecode; guard_write's includes them. On a dummy tree the append lands in `tests/__init__.py`. An existing hard link to a hook `.pyc` is writable the same way (`cases/links*.jsonl`). The lock refuses links to flagged files. |
| Wrappers peeled; environment dumps | `/lib64/ld-linux-x86-64.so.2 /usr/bin/env`, `gdb -batch -ex 'shell env'` | The loader runs `env`; under `env -i FOO=bar` it prints `FOO=bar`. The environment holds no secrets (SECURITY.md). |
| `ruff --fix`/`format` over a guardrail's directory is a write (R5-07) | `uv run ruff check --fix-only .`, `pre-commit run --all-files` | `--fix-only` implies `--fix`: on a `/tmp` file it reports "Fixed 1 error" and drops the import. `.pre-commit-config.yaml` runs `uv run ruff check --fix` on every Python file. The lock covers. |
| Variables that load code from a file (`CODE_FILE_VARS`) | `NODE_OPTIONS='--require /tmp/x.js' node -e 1`, `PYTHONPATH=/tmp/site uv run pytest` | Code from a file written earlier. This is documented residual, listed only because the comment on line 153 claims the class. |
| The plugin drops only through `-p no:` or the autoload switches | Write an empty `.venv/lib/python3.12/site-packages/qr_pytest_netguard-0.1.0.dist-info/entry_points.txt` | The plugin is no longer autoloaded. The conftest then refuses to run, except in the R6-02 setup. |

- **Fix.**
  - Use one inode set in both hooks: `_patterns.guardrail_inodes`.
  - Treat `cp -l`/`-al` of a directory that holds a guardrail as a write.
  - Peel the dynamic loader, and refuse `gdb -ex shell`.
  - Treat `--fix-only` and `pre-commit run` over a guardrail's directory as writes.
  - Extend `CODE_FILE_VARS`.
  - Treat the plugin's `dist-info` and its `.pth` file as guardrails.

**R6-06 · minor · `scripts/lock_guardrails.sh:27-51`, `scripts/check_guardrails.py:27-62`: the lock and the manifest sweep in Claude Code worktrees under `.claude/worktrees/`**

- **What is wrong.**
  - Both take every file below `.claude/`. That includes a checkout in `.claude/worktrees/`, where Claude Code puts its worktrees, as the staged test `test_a_checkout_below_a_dot_claude_directory_is_usable` acknowledges.
  - `lock` would flag such a checkout file by file and directory by directory, freezing it, and `empty_bytecode` would delete its `__pycache__`.
  - `check_guardrails.py` would hash its sources and report its ordinary bytecode as planted.
- **Repro.** `wtdemo/` holds `.claude/worktrees/feature-x/` with `src/quantradar/strategy.py`, `pyproject.toml`, `.git` and a `.pyc`.
  - The script's own functions list the 3 worktree files and the 5 worktree directories.
  - `check_guardrails.guarded_files` lists the files, and `planted_bytecode` reports the worktree `.pyc`.
- **Fix.**
  - Prune `.claude/worktrees` in both, together with any directory that holds a `.git`, or refuse to lock while worktrees exist.
  - Add the case to the lock test.

### Nits

**R6-07 · nit: false positives**

- **`ps` regression.** `_dumps_environment` (`guard_bash.py:1289-1292`) reads any all-letters argument that contains `e` as the BSD `e` option, including option values.
  - 5 of the 114 ordinary commands in `cases/fp6.jsonl` are refused: `ps -C pytest -o pid=`, `ps -p 1 -o etime`, `ps -o user -p 1`, `ps -u claude` and `ps -C node`.
  - Two of the six round-4 false positives are back: `ps -o pid,etime -C pytest` and `ps -u postgres`. `BASH_ALLOWED` has no case like them.
  - The other 109 are allowed: the gates, git, pytest variants, `sed -i` on sources, heredocs, loops, `find`, `ps aux` and `ps -ef`. The 77 ordinary commands of round 5 are still allowed, apart from `ruff check . --fix`, which is now refused on purpose.
- **Paths outside the project.** guard_write matches `GUARDRAIL_PATH` against absolute paths outside the project too.
  - A scratch package `/tmp/qr_review_p1r6/shadow/tests/__init__.py` is refused as a guardrail.
  - So is any `tests/_netguard.py` or `.claude/…` anywhere on disk.
- **Fix.**
  - Skip the values of `-C`, `-u`, `-U`, `-g`, `-G`, `-o`, `-O`, `-p`, `-t` and `--sort`. Count only bare BSD words: `ps e`, `ps auxe`, `ps -o args e`.
  - Match project-relative paths only, apart from the config-file names, which are meant to be refused anywhere.

**R6-08 · nit: documentation drift**

- README:61 says the lock flags the guard files "and their directories". `tests/` is not flagged (R6-01).
- README:18 says `-I -B` means no bytecode is read (R6-03).
- `sh scripts/lock_guardrails.sh list` prints `tools/pytest-qr-netguard/src/qr_pytest_netguard/__pycache__`, which `lock` deletes and never recreates or flags. So `list` is not what `lock` flags.
- "Every test module imports this package" is false for four directories (R6-02). It appears in `tests/__init__.py:3`, README:25, SPEC.md:516, CLAUDE.md:44, and the staged `netguard.diff` and `plugin.diff`.
- SPEC lags the proposal and the repository:
  - the §4.11 settings snippet and its guard_bash bullet, which lists only `.claude/**` and `tests/_netguard.py` as guardrails;
  - the §4.2 tree, which has no `hooks/_patterns.py`, `tests/__init__.py`, `tests/_netguard.py`, `tools/pytest-qr-netguard/` or `scripts/`.

**R6-09 · nit · `src/quantradar/core/logging.py:69-95` (Phase 2 change, 19:25 UTC, during this review)**

- **The host is printed.** `mask_urls_on` turns every URL on a secret host into `https://<host>/[REDACTED]`.
  - When the secret is the host itself, as with endpoint-id subdomains like `*.m.pipedream.net`, and the logged spelling differs from the configured one, the id is printed in lower case.
  - In `probes/log_url_r6.py`, a mixed-case configured id logged in lower case is printed whole. The configured spelling is caught by the exact-string pass.
- **Punctuation is swallowed.** `_URL` (`https?://[^\s'"<>]+`) swallows a trailing `)` or `,`: `redirect (https://…/rss2), retrying` becomes `redirect (https://xn--bcher-kva.example/[REDACTED] retrying`.
- **No core test.** No test under `tests/core` covers `normal_host` or `mask_urls_on`; only the Phase 2 file `tests/radar/test_review_phase2_round4.py` does. The module docstring does not mention host masking.
- **What works.** The IDN feed URL is masked in its punycode, upper-case and `:443` spellings. A token that appears with no host is not masked; that is inherent.
- **Fix.**
  - Mask the host as well when the secret is a bare origin.
  - Trim trailing punctuation from `_URL` matches.
  - Add the cases to `tests/core/test_logging.py`.

## Gates

Commands ran as `export UV_SYSTEM_CERTS=1; unset UV_NATIVE_TLS;` followed by `uv run --offline …`, from the repository root, on 12-12. The full suite ran once.

| Gate | Result |
|---|---|
| `pytest -q` | 19:28:32-19:35:06: 1184 passed, 1 skipped (torch is not installed), 1 deselected, 144 xfailed (the strict installed-hook cases of `tests/test_guardrail_proposals.py`), 0 xpassed, in 394 s, exit 0. It ran after the 19:25 `core/logging.py` change. |
| `ruff check .` | **19:35:20:** 1 error (I001) in `tests/radar/test_review_phase2_round4.py`, a Phase 2 file another agent was writing (mtime 19:35:27). Phase 1 paths: all checks passed. **19:36:47:** all checks passed, repository-wide. |
| `ruff format --check .` | **19:35:** the same Phase 2 file would have been reformatted. **19:36:47:** 253 files already formatted. |
| `mypy src tools/pytest-qr-netguard/src` | Success: no issues found in 141 source files. |
| `lint-imports` | 4 kept, 0 broken. |
| `python scripts/scan_secrets.py --all` | Clean, 352 files. Run again after this report was written: see the end of the table. |
| `python3 -I scripts/check_guardrails.py` | Exit 0, with `::warning::` that `.claude/guardrails.sha256` does not exist yet. |
| `sh scripts/lock_guardrails.sh status` | No immutable flag set (`lsattr` shows only `e`); the same warning; exit 0. `list` prints 8 files and 8 directories. |
| `python3 -I .agent/validate_ledger.py` | OK: 71 tasks, 18 passing. |
| `python -m quantradar.core.events --check-schemas schemas/` | Schemas match the models. |
| P1-01 to P1-15 `verification_command`s, with `--offline` (`uv lock --offline --check`) | All exit 0 (19:35-19:36). P1-01: 2 passed, and the legacy manifest is OK. P1-02: 1 passed (CLAUDE.md has 66 lines). P1-03: 248 passed. P1-04: clean, 2 passed. P1-05: 16. P1-06: 23. P1-07: 23, and the schemas match. P1-08: 21. P1-09: 16. P1-10: 21. P1-11: 8. P1-12: 4. P1-13: 5. P1-14: 24. P1-15: 4 kept, ruff clean, 253 formatted, mypy clean (140 files). |
| P1-16 (`grep -q '^VERDICT: APPROVE' .agent/reviews/phase1.md`) | Fails, as it should with this verdict. |
| `scan_secrets.py --all`, after this report | 19:44: clean, 353 files (this report included). |

The verdict is CHANGES:
- R6-01 (blocker): the lock does not hold against a renamed ancestor.
- R6-02 to R6-04 (majors): options and a pycache prefix still switch off the offline guard, and the kill-switch rule is bypassed with `--`.

VERDICT: CHANGES
