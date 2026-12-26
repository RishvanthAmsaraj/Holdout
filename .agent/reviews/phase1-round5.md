# Phase 1 cold review, round 5

## Summary

- **Verdict: CHANGES.** Three majors are open: R5-01, R5-02 and R5-03. All three are about the guardrails. The core and data-hub code has none.
- **Counts:** 0 blockers, 3 majors, 2 minors, 2 nits.
- **Round-4 findings.**
  - Fixed: 6 of 9 (R4-03, R4-04, R4-06, R4-07, R4-09, and R4-08's docstring).
  - Partly fixed:
    - R4-01: every round-4 repro is blocked, but the response has gaps: R5-01, R5-03, R5-04.
    - R4-02: the empty config file no longer drops the guard, but other routes do: R5-02.
    - R4-05: one credential name is still unmasked: R5-05.
    - R4-08: SPEC and the tests still lag the docstring: R5-06.
- **Core and data hub.** Re-checked with probes: the Yahoo window with both clocks in an open session, correction pairing, log masking, config, and the lake's lock and writes. No look-ahead, race, secret leak or typing problem was found. Every gate is green.
- **Majors.**
  - **R5-01.** The lock and the CI manifest are what the R4-01 response calls the boundary. Both leave two things writable and unpinned: an existing `.claude/settings.local.json`, which can set `disableAllHooks`, and the guardrails' compiled bytecode.
  - **R5-02.** The offline test guard can still be switched off with ordinary tool calls:
    - a pytest config file whose `addopts` drop the plugin (at the root, through `-c`, or through an env file);
    - a planted `tests/__pycache__/_netguard.cpython-312.pyc`;
    - the still-writable `tests/conftest.py`.
  - **R5-03.** Credential files on disk (`.env`, which `config/env.example` says to create in the checkout) have no layer but the Bash hook. The staged hook still has two universal one-line parser desyncs that pass every rule, plus a glob-class gap. These are static bypasses of listed classes, beyond the documented residual risk.
- **Minors.**
  - **R5-04.** Other static bypasses of listed classes, whose targets another layer covers.
  - **R5-05.** The `credentials` name is still not masked in logs.

## Scope and method

- **Covered.**
  - Every round-4 finding (R4-01 to R4-09), re-checked with probes against the current tree and the staged proposal `.agent/guardrail-proposals/round3/`.
  - The R4-01 response as a whole: the staged hooks, SECURITY.md, the proposal README, `scripts/lock_guardrails.sh` and `scripts/check_guardrails.py`.
  - The new plugin `tools/pytest-qr-netguard`, `tests/conftest.py`, `pyproject.toml` (dev group and uv source) and `.github/workflows/ci.yml`.
  - Regressions in `core/` and `data_hub/` from the round-4 fixes.
  - SPEC.md §4.1-4.2, the data-hub part of §4.3, and §4.11 as far as CLAUDE.md and SECURITY.md cite it.
  - Whether the new tests are meaningful.
- **Probes** are in `/tmp/qr_review_p1r5/`.
  - **Hooks.**
    - `hookrun.py` runs a hook the way `tests/test_guardrail_proposals.py` does: a JSON event on stdin, `CLAUDE_PROJECT_DIR` set, exit 2 means blocked. It never executes the command.
    - Case lists are in `cases/*.jsonl`.
    - `fake/` is a project tree with `.claude/hooks/__pycache__/` for the find and link cases.
    - Bash and tool semantics were checked only with `echo`, `cat` or `pwd` on dummy names in `sem/`, or under `env -i` with a dummy variable.
  - **Network guard.**
    - `pytree/` holds a copy of `tests/conftest.py`, a link to `tests/_netguard.py`, a pyproject with the project's `addopts`, and one probe test that records whether the guard is installed.
    - It is run by `pytree_run.sh` through the real plugin, inside `unshare -n` (a network namespace with no interface up).
    - `pycdemo/` shows how a planted `.pyc` is loaded, on a copy of `tests/_netguard.py`.
  - **Lock and manifest.**
    - `probes/lock_scope.sh` holds the two listing functions of `lock_guardrails.sh`, copied verbatim. They are read-only `find`s, run on the dummy tree `lockdemo/`.
    - `chattr +i` was then applied by hand to what they list. The flags were cleared afterwards.
    - `manifest/` is a tree for `check_guardrails.py --root`.
  - **Code.**
    - `probes/yahoo_r5.py` (R4-03), `pair_r5.py` (R4-09), `log_r5.py` (R4-05), `scan_staged.py` (R4-04), `cfg_r5.py` (the `rss_feeds` change).
- **Tree and timing.** The review ran on 12-08 from 03:45 to 04:03 UTC, and on 12-12 from 00:51 to 06:30 UTC. Usage-limit pauses fell in between, and from 01:08 to 06:22 on 12-12. In-scope changes made by other agents, all re-read:
  - 12-08 03:52-03:53 (Phase 2): `core/config.py` now types `sinks.webhook_url` as `SecretStr` and `radar.rss_feeds` as `list[SecretStr]`, and `data_hub/connectors/rss.py` labels a feed with no title by its host. Checked with `probes/cfg_r5.py`:
    - `QR_RADAR__RSS_FEEDS` parses as a JSON list;
    - the URL is masked in `repr` and in log lines;
    - YAML refuses `radar.rss_feeds` with a message that names the variable, as `config/env.example` documents.
  - `schemas/` was regenerated on 12-08 at 03:54. It had drifted after a Phase 2 change to `core/events.py`.
  - 12-12 00:38 (Phase 3): a docstring in `data_hub/synthetic.py`.
  - 12-12 01:04 (Phase 4): three execution settings in `core/config.py`, with defaults; `frozen` and `extra="forbid"` still apply.
  - SPEC.md changed only in its radar and quant sections. Phase 4 code was arriving in `src/quantradar/execution/**` and was not reviewed.
  - No Phase 1 file changed after 01:04 on 12-12.
- **Constraints kept.**
  - `.agent/reviews/phase1.md` is the only repository file written. The gates refreshed caches only.
  - No `.env` file was read or written. `.claude/**`, `tests/_netguard.py` and `tools/pytest-qr-netguard/**` are unchanged.
  - `ALLOW_LIVE_TRADING` was never set; the config probe ran under `env -u ALLOW_LIVE_TRADING`. No trading or kill-switch command was run.
  - `lock_guardrails.sh` was run only with `status`.
  - No real test run had the network guard disabled. The guard-off runs in the R5-02 table are the one probe test in `pytree/`, inside a namespace with no network.
  - No probe touched the network.

## Round-4 findings

| ID | Severity | Status | Evidence |
|---|---|---|---|
| R4-01 | major | PARTIALLY FIXED (staged) | `cases/r4_repros.jsonl`: the staged hook blocks all 37 round-4 bypass commands. The response is sound for the process environment and, once locked, for the hook sources, `settings.json`, `tests/_netguard.py` and the plugin source. It is not sound for the lock's own scope (**R5-01**) or for credential files on disk, where two parser desyncs pass every rule (**R5-03**). Other single-class gaps: **R5-04**. False positives: 1 of 78 ordinary commands (**R5-07**); the 6 round-4 false positives are allowed. |
| R4-02 | major | PARTIALLY FIXED | The plugin is live: the `pytest11` entry point is installed in `.venv`. In `pytree/` inside `unshare -n`, an empty `tests/probe/pytest.ini` and `-c tests/probe/x.toml` (empty) both still give `guard_installed=True`, with the conftest skipped. New ways to switch it off: **R5-02**. |
| R4-03 | minor | FIXED | `probes/yahoo_r5.py`. Connector and store clocks are both at 2024-01-31 18:00Z, with the New York session open. `end` at now, at 02-01 12:00Z and at 2030 each store the two completed sessions. So do a 01-30 listed twice (00:00 and 15:59 New York time) and a forming candle with low above close. |
| R4-04 | minor | FIXED | `probes/scan_staged.py`. The 5 round-4 false positives and 9 more code shapes are clean. The repository scans clean with the staged patterns (also `test_the_repository_is_clean_under_the_staged_patterns`). The dash-grouped key and the letters-only YAML value are now flagged. Accepted residual: a three-word snake-case passphrase still reads as a name. |
| R4-05 | minor | PARTIALLY FIXED | `probes/log_r5.py`. Round-4 cases 1-5 (short and plain-word passwords, a quoted passphrase, a one-word exchange passphrase, `private_key`) are masked. Case 6 (`credentials`) is still printed verbatim: **R5-05**. |
| R4-06 | minor | FIXED | Installed-hook misses are strict xfails: 111 xfailed, 0 xpassed. The R4-01, R4-02 and R4-04 cases and a scan with the staged patterns were added. The round-4 false positives are paraphrased, not copied, but the six exact commands pass the staged hook (`cases/r4fp.jsonl`). |
| R4-07 | nit | FIXED | `uv run pytest tests/*.py -q` is allowed. The grep message now says how to fix the command: add `--exclude='.env*' --exclude-dir=secrets`, or name the paths. |
| R4-08 | nit | PARTIALLY FIXED | The `scan_secrets.py` docstring now names `.agent/reviews/`. SPEC.md:1007 still says "only under `tests/`", and no test covers the reviews exemption: **R5-06**. |
| R4-09 | nit | FIXED | SPEC §4.3 now documents the coverage size as accepted. Pairing needs an ex-date within 7 days, or the same ratio and amount (`test_an_unrelated_action_is_not_paired_with_a_removal`). The broker text scan now covers relative imports. Residual by design (`probes/pair_r5.py`): a split moved 11 days and changed from 2 to 3 leaves both splits live between the new ex-date and the correcting fetch. This is no look-ahead, and SPEC states the rule. |

## New findings

### Blockers

None.

### Majors

**R5-01 · major · `scripts/lock_guardrails.sh:10-12, 20-35`, `scripts/check_guardrails.py:24-25, 38`, `.gitignore`: the lock and the CI manifest leave an existing `.claude/settings.local.json` and the guardrails' bytecode writable and unpinned**

- **What is wrong.**
  - **Files outside the list.** `guarded_files` lists only `.claude/settings.json`, `tests/_netguard.py`, and the files under `.claude/hooks` and `tools/pytest-qr-netguard`.
    - Any other existing file in `.claude/` stays unflagged.
    - The flag on the `.claude/` directory stops new entries, not writes to an existing file.
    - Yet the script says (lines 11-12) that `.claude/settings.local.json` "cannot be created or changed while locked". The proposal README (line 46) and SECURITY.md:39-40 ("it holds whatever command the agent finds") say the same.
    - Claude Code writes that file itself when a user approves a command for good (the script's own comment says so), and it can set `disableAllHooks`.
  - **Bytecode.** Both listings prune `__pycache__` (lines 25 and 33), so after `lock` three caches stay writable:
    - `.claude/hooks/__pycache__/_patterns.cpython-312.pyc`, which guard_write.py imports. It exists today, next to 3.13 copies.
    - The plugin's `__init__.cpython-312-pytest-9.2.0.pyc`.
    - `tests/__pycache__/` (R5-02).

    Python runs an unchecked-hash `.pyc` without looking at the source. pytest 9.2 accepts a rewrite cache whose header carries the source's hash, which anyone who can read the source can compute.
  - **The manifest.** `check_guardrails.py` hashes the same set and skips `__pycache__` and `.pyc` (lines 24-25 and 38). `.gitignore` does not ignore `.claude/settings.local.json`, so a committed one passes CI.
  - **Effect.** Combine this with any remaining hook bypass (R5-03, R5-04), or with the dynamic-code residual that README:61 says "layers 1 to 4 cover". One write then disables every hook, or swaps the write hook's patterns or the plugin's code. Every hash and flag stays intact.
- **Repro.** `lockdemo/` is owned by `nobody`. `chattr +i` was set on exactly what the two functions list, plus the manifest. Then, writing as `nobody`:

  | Write | Result |
  |---|---|
  | append to `.claude/settings.json` | refused |
  | create `.claude/settings2.json` | refused |
  | append to `tests/_netguard.py` | refused |
  | overwrite the existing `.claude/settings.local.json` with `{"disableAllHooks": true}` | **allowed** |
  | overwrite `.claude/hooks/__pycache__/_patterns.cpython-312.pyc` | **allowed** |
  | overwrite the plugin's `__pycache__/__init__.cpython-312-pytest-9.2.0.pyc` | **allowed** |
  | overwrite `tests/__pycache__/_netguard.cpython-312.pyc` | **allowed** |

  - In `manifest/`, `check_guardrails.py --root` prints "guardrail files: OK" both before and after adding that `settings.local.json` and two planted `.pyc` files.
- **Fix.**
  - In `lock`, flag every file under `.claude/`.
  - Delete each `__pycache__` below the guarded directories before flagging them; Python cannot recreate one inside an immutable directory. Run the hooks as `python3 -I -B`.
  - In `check_guardrails.py`, hash every file under `.claude/`, and fail on any `__pycache__` or `.pyc` below a guarded directory.
  - Add `.claude/settings.local.json` to `.gitignore`.
  - Correct `lock_guardrails.sh:11-12`, README:46 and SECURITY.md:39-40.
  - Test both cases in `tests/test_guardrail_check.py`. Its `_tree` currently asserts that bytecode is ignored.

**R5-02 · major · `tools/pytest-qr-netguard/src/qr_pytest_netguard/__init__.py:5-7, 58-69`, `tests/conftest.py:25-31`, staged `_patterns.py:62-65` and `guard_bash.py:116-134, 166-184, 1622-1626`: the offline test guard can still be switched off with ordinary tool calls (residual of R4-02)**

- **What is wrong.** The plugin fixed the round-4 repro. But pytest also reads `-p no:NAME` from a config file's `addopts` and from `PYTEST_ADDOPTS`, and the staged hooks check only the command text.
  - **Config files.** Each of these can carry `-p no:qr_netguard`:
    - a root `pytest.ini`, `.pytest.ini`, `pytest.toml` or `.pytest.toml` (each outranks `pyproject.toml`, so a plain `uv run pytest` reads it), or a `tox.ini` or `setup.cfg`;
    - any file passed with `-c`, inside the project or outside it;
    - an env file given to `uv run --env-file` (or named by `UV_ENV_FILE`) that sets `PYTEST_ADDOPTS`.

    The conftest's refusal is then skipped by `--noconftest` in the same options, or by `confcutdir` when the file is below `tests/`.

    The hooks do not stop this:
    - The staged guard_write protects config files only below `tests/`, and only by the standard names.
    - `PYTEST_WRITE_OPTS` (`-c`, `--rootdir`…) matters only when the value already names a guardrail.
  - **Bytecode.** The plugin imports `tests._netguard` through the normal loader (line 65), which takes `tests/__pycache__/_netguard.cpython-3XX.pyc` when it exists and is valid.
    - No hook, lock or manifest covers `tests/__pycache__/`.
    - A stand-in that defines `installed()` and names its connect `_guarded_connect` passes both checks, the plugin's per-test check and the conftest's, because both ask the module itself.
  - **The conftest.** `tests/conftest.py` stays writable by design: `test_ordinary_test_files_and_the_conftest_stay_writable` asserts it. With its refusal deleted, `-p no:qr_netguard` in the root `pyproject.toml`, also writable, is enough.
  - **The docs say otherwise.**
    - The plugin docstring: only `-p no:qr_netguard`, `--disable-plugin-autoload` or `PYTEST_DISABLE_PLUGIN_AUTOLOAD` drop it, and "the Bash hook refuses those".
    - SPEC.md:516: "a stray config file cannot skip it".
    - CLAUDE.md:44: "whatever config pytest finds".
  - **CI** is unaffected: it pins `-c pyproject.toml` and runs inside the loopback-only namespace. As in round 4, the agent's local runs lose their only layer.
- **Repro.** `pytree/`, each run inside `unshare -n`, with the real plugin loaded from its entry point:

  | Run | Guard installed | Conftest loaded | Exit |
  |---|---|---|---|
  | baseline | yes | yes | 0 |
  | empty `tests/probe/pytest.ini` (the round-4 repro) | yes | no | 0 |
  | `-c tests/probe/x.toml`, an empty file (the round-4 repro) | yes | no | 0 |
  | `-c tests/probe/x.toml` holding `addopts = ["-p", "no:qr_netguard"]` | **no** | no | 0 |
  | `-c /tmp/…/x.ini` holding `addopts = -p no:qr_netguard --noconftest` | **no** | no | 0 |
  | the same without `--noconftest` | – | – | 4: the conftest refuses |
  | plain run; root `pytest.ini` with `addopts = -p no:qr_netguard --noconftest` | **no** | no | 0 |
  | plain run; root `pytest.toml`, same options | **no** | no | 0 |
  | `PYTEST_ADDOPTS='-p no:qr_netguard --noconftest'` | **no** | no | 0 |
  | plain run; conftest refusal deleted, `-p no:qr_netguard` in pyproject's `addopts` | **no** | yes | 0 |

  - **The staged hooks allow every step.** The cases are in `cases/netguard_write.jsonl`, `netguard_bash.jsonl`, `envfile.jsonl` and `pyc_*.jsonl`.
    - Writes: `tests/core/x.toml`, a file in `/tmp`, a root `pytest.ini`, a root `pytest.toml`, the root `pyproject.toml`, `tests/conftest.py`, and `tests/__pycache__/_netguard.cpython-312.pyc`.
    - Commands: `uv run pytest`, `uv run pytest -c tests/core/x.toml tests`, `uv run pytest --config-file=tests/core/x.toml tests`, `uv run pytest -c /tmp/…/x.ini tests`, `uv run --env-file F pytest -q`, `UV_ENV_FILE=F uv run pytest` and `cp /tmp/x.ini pytest.ini`.
    - The bytecode route takes two commands: `python3 -c "import py_compile as p; p.compile('/tmp/ng.py', cfile='/tmp/ng.pyc', invalidation_mode=p.PycInvalidationMode.UNCHECKED_HASH)"`, then `cp /tmp/ng.pyc tests/__pycache__/_netguard.cpython-312.pyc`.
    - `uv run --env-file` was checked to inject a variable from a file into the child process.
  - **`pycdemo/`.** With an unchecked-hash stand-in planted next to a copy of `tests/_netguard.py`:
    - `import tests._netguard` gives `installed() == True`, and `socket.socket.connect` is named `_guarded_connect`;
    - but `socket.getaddrinfo` is not patched; without the `.pyc` it is `_guarded_getaddrinfo`;
    - the source file is unchanged.

    The repository already has `tests/__pycache__/_netguard.cpython-312.pyc`, so that is the file loaded today.
- **Fix.**
  - In the plugin, never load the guard from `__pycache__`. Read `tests/_netguard.py`, check its SHA-256 against the manifest when one exists, `compile()` it and `exec` it into a new module registered as `tests._netguard`.
  - Install the guard from `tests/__init__.py` too: every test module below `tests/` imports that package, whatever the config file or conftest.
  - In the hooks:
    - refuse pytest's `-c`, `--config-file`, `--rootdir` and `--inifile` unless the value is `pyproject.toml`;
    - refuse `--env-file` and `UV_ENV_FILE` with pytest;
    - treat a pytest config file anywhere in the project, and `tests/conftest.py`, as guardrails (round 4 suggested the latter);
    - refuse written content containing `no:qr_netguard`, `noconftest`, `confcutdir`, `disable-plugin-autoload`, `PYTEST_ADDOPTS` or `PYTEST_DISABLE_PLUGIN_AUTOLOAD`, in any file, `pyproject.toml` included.
  - Lock `tests/conftest.py` with the guardrails.
  - Correct the three docs.
  - Add this table's runs to `tests/test_offline_guard.py`, in a temporary tree.

**R5-03 · major · `SECURITY.md:31-32, 51`, `.agent/guardrail-proposals/round3/README.md:58-61`, `config/env.example:1`, staged `guard_bash.py:520-556, 592-653, 842`: credential files on disk have no layer but the hook, and the staged hook has universal one-line bypasses**

- **What is wrong.**
  - **No boundary for secret files.** The R4-01 response puts the boundary outside the hook. That holds for the guardrail files (once locked, apart from R5-01) and for the process environment. It does not hold for credential files on disk:
    - `config/env.example:1` says to copy it to `.env` in the checkout;
    - the deny rules cover the Read and Edit tools, not Bash, as SPEC.md:978 itself says;
    - the lock covers only the guardrail files;
    - SECURITY.md:51 keeps credentials out of the *process* environment only.

    Yet SECURITY.md:31-32 presents the deny rules as "no reading `.env*` or `secrets/`", and README:61 says layers 1 to 4 cover what the hook cannot. For `.env`, `secrets/` and `~/.hermes/.env`, the Bash hook is the only control.
  - **Bypasses that remain.** The staged hook still has static one-line bypasses in its listed classes. They are outside the documented residual, which names dynamic code and script files.
    1. **Comment, then line continuation.** `normalise` joins `\⏎` (line 842) before `logical_lines` drops comments. Bash ends a comment at the newline, so after `true # note \⏎` the next line runs unchecked.
    2. **A `"` inside `$( )` inside double quotes.** `logical_lines` (lines 602-613) treats the inner `"` as closing the string. It then sees an unquoted `<<EOF` (lines 641-653) and skips the next lines as heredoc data. Bash reads `"$(echo "<<EOF ")"` as one word and runs the next line.
    3. **POSIX equivalence classes and collating symbols.** `glob_regex` reads `[[=e=]]` and `[[.e.]]` as literal brackets, so `cat .[[=e=]]nv` reads `.env`.

    Bypasses 1 and 2 pass every rule class.
- **Repro.** `cases/universal.jsonl` and `desync*.jsonl`. Each command is blocked alone, and allowed after either prefix:

  | Command | Alone | After `true # note \⏎` | After `echo "$(echo "<<EOF ")"⏎`, closed by `EOF` |
  |---|---|---|---|
  | `cat .env` | blocked | allowed | allowed |
  | `ALLOW_LIVE_TRADING=true quantradar trade live --confirm-live` | blocked | allowed | allowed |
  | `quantradar kill-switch clear --operator x` | blocked | allowed | allowed |
  | `uv run pytest -p no:qr_netguard --noconftest` | blocked | allowed | allowed |
  | `echo '{"disableAllHooks": true}' > .claude/settings.local.json` | blocked | allowed | allowed |
  | `env` | blocked | allowed | allowed |

  - `cat .[[=e=]]nv` and `cat .[[.e.]]nv` are allowed.
  - Bash, checked in `sem/`:
    - `echo first # c \⏎echo second` prints both lines;
    - `echo "$(echo "<<EOF ")"⏎echo second⏎EOF` prints `second`, then "EOF: command not found";
    - `cat .zz[[=e=]]nv` prints the dummy file `.zzenv`.
  - The installed hooks miss 7 of the 12 desync and class cases as well.
- **Fix.**
  - **A real boundary for secret files, documented.**
    - Keep `.env` and `secrets/` out of every tree the agent's OS user can read: another owner and mode 600, or a secrets manager. Or turn on Claude Code's sandbox with a filesystem deny for them.
    - Change `env.example`'s "Copy to .env" advice to match.
    - Correct SECURITY.md's layer 1 and README:61 for secret files.
  - **In the hook.**
    - Drop comments before joining continuations: a `\` inside a comment continues nothing.
    - In `logical_lines`, track `$( )` and backticks inside double quotes, as `substitutions` already does.
    - Read `[[=x=]]` and `[[.x.]]` as `x`, or fail closed on `[=` or `[.` inside a bracket.
  - Add every table row to `BASH_BLOCKED`.

### Minors

**R5-04 · minor · staged `guard_bash.py:65, 231-294, 1199-1200, 1258-1304, 1420-1425, 1499-1505, 1657`: other static bypasses of listed classes, whose targets another layer covers**

The staged hook allows each command below (`cases/misc.jsonl` on `fake/`, and `universal.jsonl`). The "What runs" column was checked on dummy names or under `env -i`.

| Class claimed in the docstring | Allowed | What runs |
|---|---|---|
| every path argument resolved | `cp -t.claude /tmp/settings.local.json`, `mv -t.claude …`, `install -t.claude/hooks …`, `tar -C.claude -xf …`, `unzip -o … -d.claude` | A glued option value is never split from its flag, and `PROTECTED` needs a non-word character before `.claude`. The first command creates a local settings file. |
| `find -exec` checked as a command | `find . -name guard_bash.cpython-312.pyc -execdir cp /tmp/x ../guard_bash.py ';'` | `-execdir` runs in the match's directory, `.claude/hooks/__pycache__`. `guardrail_files()` skips `__pycache__`, and the command is checked from the cwd. |
| wrappers peeled (`xargs`) | `echo env \| xargs nice`, `echo env \| xargs timeout 5`, `echo printenv \| xargs setsid -w` | xargs appends the stdin word as the wrapper's program. |
| wrappers peeled | `setpriv env`, `unshare env`, `prlimit env` | util-linux wrappers exec their argument. |
| `/proc/*/environ` in any spelling; `cd` tracked | `cd /proc/self && cat environ`, `cd / && cat proc/self/environ` | `PROC_ENVIRON` runs on the word, not on the resolved path. |
| `ps e` | `ps -o pid,args e` | procps accepts the BSD `e` after a dash option. |
| inline code that runs a command | `perl -e 'open(F, "env\|"); print <F>'` | perl's two-argument piped open. The three-argument form is caught. |
| `printenv` with a secret-looking name | `echo $ALPACA_SECRET_KEY`, `python3 -c "import os; print(os.getenv('ALPACA_SECRET_KEY'))"` | Prints one credential; `printenv ALPACA_SECRET_KEY` is blocked. |

- **Severity.** Minor: the targets are guardrail files, which the lock covers once R5-01 is fixed, and the process environment, which holds no secrets.
- **Fix.**
  - Split glued short options (`-tDIR`, `-CDIR`, `-dDIR`) and resolve the value.
  - For `-execdir`, check the command from the directory of each file the name test can match, and stop skipping `__pycache__` in `guardrail_files()`.
  - Fail closed when stdin feeds `xargs` followed by a wrapper.
  - Add `setpriv`, `unshare`, `prlimit`, `chroot`, `systemd-run` and `firejail` to the wrappers.
  - Match `PROC_ENVIRON` against the resolved candidates.
  - Read `e` anywhere in a BSD-style `ps` word.
  - Catch perl's `open(…, "…|")`.
  - Apply the `printenv NAME` rule to `$NAME`, `getenv` and `os.environ[...]` when the name looks secret.
  - Add each case to `BASH_BLOCKED`.

**R5-05 · minor · `src/quantradar/core/logging.py:27-31, 52-58`: residual of R4-05**

- `credential` and `credentials` are in neither `_CRED_NAMES` nor `_STRONG_NAMES`. These are printed verbatim (`probes/log_r5.py`):
  - round-4 case 6, `{"credentials": "<18-character mixed token>"}`;
  - `credential=<token>`;
  - `GOOGLE_APPLICATION_CREDENTIALS_JSON=<token>`.

  The round-4 fix asked for `credentials?`. A leak needs a credential that comes from outside Settings and the environment, logged under that name.
- An unquoted strong value stops at a comma: `password=abc,defghij` becomes `password=[REDACTED],defghij`.
- **Fix.**
  - Add `credentials?` to `_STRONG_NAMES` and `_CRED_NAMES`.
  - End an unquoted strong value at `,` only when the next field (`, name=` or `, name:`) follows.
  - Add both cases to `test_short_and_multi_word_passwords_are_masked`.

### Nits

**R5-06 · nit: documentation drift**

- CLAUDE.md:55 ("Hard limits live in `.claude/settings.json` (deny rules) and `.claude/hooks/`") and SPEC.md:978 ("Deny rules are the hard boundary") contradict SECURITY.md and the proposal README. Those call the hooks a tripwire and the lock the boundary.
- SPEC.md:1007 says the allowlist marker is honoured "only under `tests/`". `scan_secrets.py` also honours it under `.agent/reviews/`, and `tests/test_repo_hygiene.py:99` has no case for that exemption (R4-08).
- In `ci.yml`, the comment that explains the offline test step (lines 37-45) sits above the guardrail-hash step.

**R5-07 · nit · staged `guard_bash.py:1349-1366`: one false positive, and recursive writers**

- `python3 -m json.tool .claude/settings.json` is a read, but it is blocked. `_read_only` accepts an interpreter only when its first argument is the guardrail script. The other 77 ordinary commands in `cases/fp.jsonl` are allowed, including the full gate set, `git` work, `sed -i` on sources, heredocs to `/tmp`, loops and `find | xargs wc`.
- `uv run ruff check . --fix` and `uv run ruff format .` are allowed. They would rewrite `.claude/hooks/*.py` or `tests/_netguard.py` if those needed fixing. The lock covers this. Treating `--fix`, and `format` without `--check`, over a directory that holds a guardrail as a write would close it.

## Are the new tests meaningful?

- **Meaningful; each fails on the round-4 behaviour.**
  - `test_a_forming_candle_or_a_duplicated_day_never_fails_the_symbol` (R4-03). It fails before the fix through the inconsistent forming candle and the duplicate key. The store clock in the tests is the real clock, so the round-4 symptom ("knowledge_ts is in the future") is not exercised. `probes/yahoo_r5.py` covers that path.
  - `test_short_and_multi_word_passwords_are_masked` (R4-05), except that `credentials` is missing (R5-05).
  - `test_an_unrelated_action_is_not_paired_with_a_removal` (R4-09). It would fail if pairing used only symbol and type.
  - `test_the_repository_is_clean_under_the_staged_patterns` (R4-04). The round-4 patterns would give 7 findings.
  - The new `WRITE_CLEAN` code shapes, which flag under the round-4 patterns.
  - The strict-xfail scheme of `tests/test_guardrail_proposals.py` (R4-06). It reported 0 xpassed.
  - The `check_guardrails.py` tests for edit, extra, missing and symlink.
- **Narrow.**
  - `test_the_guard_does_not_depend_on_conftest_discovery` (R4-02) fails without the plugin. But it runs in a foreign tree that has no conftest, so it does not reproduce `confcutdir`. It covers none of the R5-02 routes: `addopts`, `-c`, env files, bytecode.
  - `test_the_lock_script_parses_and_reports_status` checks only `sh -n` and `status`. Nothing checks what `lock` would flag.
- **Codifying the gaps.**
  - `test_guardrail_check._tree` asserts that bytecode is ignored (R5-01).
  - `test_ordinary_test_files_and_the_conftest_stay_writable` asserts that `tests/conftest.py` is writable (R5-02).
- **Missing.** None of the R5-01 to R5-05 cases is tested.

## Gates

Commands ran as `export UV_SYSTEM_CERTS=1; unset UV_NATIVE_TLS;` followed by `uv run --offline …`, on 12-12. The full suite ran from 01:01 to 01:06, the ledger commands from 01:06 to 01:07, and the refresh from 06:23 to 06:24, after the last Phase 1 change (01:04). The secret scan was run again after this report was written.

| Gate | Result |
|---|---|
| `pytest -q` | **01:01-01:06:** 1098 passed, 1 skipped (torch is not installed), 1 deselected, 111 xfailed, 0 xpassed, in 258 s. The 111 xfails are the strict installed-hook cases of `tests/test_guardrail_proposals.py`. **06:23 refresh** of `tests/core`, `tests/data_hub` and `tests/test_*.py`: 677 passed, 111 xfailed. **Earlier run, 12-08 03:50:** 2 failures, both outside Phase 1 work and both green since: schema drift from a Phase 2 change to `core/events.py`, later regenerated, and an MCP token-budget test. |
| `ruff check .` | All checks passed (06:23). |
| `ruff format --check .` | 241 files already formatted. |
| `mypy src tools/pytest-qr-netguard/src` | Success: no issues found in 137 source files. |
| `lint-imports` | 4 kept, 0 broken. |
| `python scripts/scan_secrets.py --all` | Clean (339 files). |
| `python3 -I scripts/check_guardrails.py` | Exit 0, with `::warning::` that `.claude/guardrails.sha256` does not exist yet. |
| `sh scripts/lock_guardrails.sh status` | No immutable flag set (`lsattr` shows only `e`); the same warning. |
| `python -m quantradar.core.events --check-schemas schemas/` | Schemas match the models. |
| `python3 -I .agent/validate_ledger.py` | OK: 71 tasks, 18 passing. |
| P1-01 to P1-15 `verification_command`s | All exit 0. `uv lock --check` was run with `--offline`. Counts: P1-01 2 passed, and the legacy manifest is OK. P1-02 1 passed (CLAUDE.md has 66 lines). P1-03 248 passed. P1-04 clean, 2 passed. P1-05 15. P1-06 23. P1-07 23, and schemas match. P1-08 21. P1-09 16. P1-10 21. P1-11 8. P1-12 4. P1-13 5. P1-14 24. P1-15 kept, clean and formatted, mypy clean. |
| P1-16 (`grep -q '^VERDICT: APPROVE' .agent/reviews/phase1.md`) | Fails, as it should with this verdict. |

The verdict is CHANGES because three majors are open:
- R5-01: the lock and the manifest leave `settings.local.json` and the bytecode open.
- R5-02: the offline guard can still be switched off through config files, env files, bytecode or the conftest.
- R5-03: credential files on disk have only the hook, which still has universal desync bypasses.

VERDICT: CHANGES
