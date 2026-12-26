# Phase 1 cold review, round 4

## Summary

- **Verdict: CHANGES.** Two majors are open, both guardrail bypasses: R4-01 and R4-02.
- **Counts:** 0 blockers, 2 majors, 4 minors, 3 nits.
- **Round-3 findings:** 9 of 12 are fixed (R3-02 to R3-06 and R3-09 to R3-12). The other 3 are only partly fixed in the staged guardrail proposal (R3-01, R3-07, R3-08).
- **Core and data hub:** probes confirm the fixes to the point-in-time corrections, coverage compaction, the Yahoo window, bus turn bookkeeping, the CI namespace step and the 3.13 matrix leg. No look-ahead was found.
- **Majors.**
  - **R4-01.** The staged Bash hook blocks every round-3 repro. But one-line bypasses remain in every protected category, and many go through the mechanisms the fix added (glob expansion, heredoc handling, redirect resolution).
  - **R4-02.** The offline test guard can be switched off through pytest's config discovery, without touching `tests/_netguard.py`.
- **Minors.**
  - **R4-03.** The R3-11 fix makes a Yahoo refresh fail on a forming or duplicated bar.
  - **R4-04.** The staged secret patterns flag ordinary code. Installing the proposal as its README says turns CI's secret scan red.
  - **R4-05.** The logging fix leaves short or plain-word passwords unmasked.
  - **R4-06.** The proposal tests do not test the cases they name.

## Scope and method

- **Covered.**
  - Every round-3 finding (R3-01 to R3-12), re-checked with probes against the current tree and the staged proposal.
  - Regressions and new defects in:
    - `data_hub/pit_store.py`: correction pairing and coverage compaction;
    - `data_hub/connectors/yahoo.py`: window and validation;
    - `core/bus.py`, `core/logging.py` and `core/config.py`;
    - the staged hooks, for bypasses and false positives;
    - `scripts/scan_secrets.py`, `scripts/ci_offline_tests.sh`, `scripts/assert_offline.py`, `ci.yml` and `tests/test_import_contracts.py`.
  - Whether the new tests are meaningful.
- **Tree and timing.**
  - Phase 1 files last changed at 05:30 UTC (scripts, tests) and 05:28 (staged hooks). None changed during the review (checked at 10:12).
  - Other agents changed `quant/`, `radar/`, `SPEC.md` and `config/certification.yaml`. These are out of scope; the SPEC line cited below (609) was re-checked after the change.
  - The review ran 05:31-05:50 and 10:12-10:25 UTC. In between, a usage-limit pause.
- **Probes** are in `/tmp/qr_review_p1r4/`:
  - `hookrun.py` runs a hook the way `tests/test_guardrail_proposals.py` does: a JSON event on stdin, the repository as cwd and `CLAUDE_PROJECT_DIR`, exit code 2 = blocked. The case lists are `cases/*.jsonl`. It never executes a command.
  - Bash semantics were checked only with `echo`, `printf` and `:` on dummy names in `sem/` (`.zzclaude`, `.zzenv`, `tests/zz_netguard.py`).
  - Point-in-time store: `pit_r4.py`, `pit_dup.py`, `pit_pair.py`, `r311_r312.py`.
  - Bus: `bus_r3.py` and `bus_order.py` (the round-3 probes, re-run).
  - Logging, config and broker scan: `log_r4.py`, `cfg_r4.py`, `r312_probe.py`.
  - Secret scanner with the staged patterns: `scan_staged.py`, `scan_lines.py`.
  - Pytest config discovery: in a copy, `pytree/`.
  - CI step emulation: `ci/`.
- **Constraints kept.**
  - `.agent/reviews/phase1.md` is the only repository file written. The gates refreshed caches only.
  - No `.env` file was read or written. `.claude/**`, `tests/_netguard.py` and the staged proposal are unchanged.
  - `ALLOW_LIVE_TRADING` was never set; the config probe ran under `env -u ALLOW_LIVE_TRADING`. No trading or kill-switch command was run.
  - No network. The only connect attempts are `assert_offline.py`'s and the guard tests'. In the CI emulation these ran inside a network namespace with no route; elsewhere the in-process guard blocks them before any packet.

## Round-3 findings

| ID | Severity | Status | Evidence |
|---|---|---|---|
| R3-01 | major | PARTIALLY FIXED (staged) | `cases/r3.jsonl`: all 23 round-3 bypass commands exit 2 on the staged hook (the installed hook allows all 23). New one-line bypasses of the staged hook: **R4-01**. |
| R3-02 | major | FIXED | Emulated as `sudo --preserve-env unshare --net -- sh ci/ci_offline_tests.sh nobody "$PATH"`, with HOME and `UV_CACHE_DIR` set to a world-writable fake home that stands in for the runner's. Results: "offline: no route out of the namespace", then inside: `user=nobody`, HOME, `UV_CACHE_DIR` and `UV_PYTHON` all kept, `uv run --offline --no-sync` gives Python 3.12.3, and `tests/test_offline_guard.py` passes 13 of 13 (loopback included). Two substitutions: this host has no `ip`, so `lo` was brought up with an ioctl; the test command omits `--cov`, which would write `.coverage` into the repository. The host's CA-bundle variables point into `/root` and were unset. |
| R3-03 | minor | FIXED | `pit_r4.py`, the round-3 scenario (split at 01-09 fetched 01-09 12:00, moved to 01-10 by a fetch at 01-11 12:00). Live splits are [01-09], then [01-09] as of 01-10 12:00 (was both), then [01-10]. Raw/adjusted is 2.0 every time (was 4.0). Side effect: R4-09. |
| R3-04 | minor | FIXED | `pit_r4.py`, refresh with `end` 30 min after the local midnight. The last stored `bar_end` is 01-31 23:00Z (Berlin, end 23:30Z), 15:00Z (Tokyo, end 15:30Z) and 13:00Z (Sydney, end 13:30Z). |
| R3-05 | minor | FIXED | `pit_r4.py`, 60 daily refreshes with split and dividend coverage. Coverage files after refresh 1, 5, 8, 9, 31 and 60: 1, 5, 1, 2, 3, 4 (compaction at 8). Identical refreshes add no file (the test, and the probe at refresh 1). Rows still grow: R4-09. |
| R3-06 | minor | FIXED | `bus_r3.py`. Early cancellation: pending 0 after the drain, delivered 7 and dropped 1 (the cancelled event), every tick delivered. Control: 8 of 8. FIFO across 5 concurrent publishers plus 1 later one: 0-7 in order. `bus_order.py`: delivery order is `['0', '1', '2', 'from-handler']`. |
| R3-07 | minor | PARTIALLY FIXED (staged) | The five round-3 strings and a PGP private-key header are flagged by the staged patterns, and 0 of 600 random tokens and upper-case UUIDs are missed. But the staged patterns flag ordinary code, and the scanner fails on install: **R4-04**. |
| R3-08 | minor | PARTIALLY FIXED (staged) | Blocked by the staged hooks: `sed -i … .CLAUDE/hooks/guard_bash.py`, `cp /tmp/x tests/_NetGuard.py`, and a Write to `c/settings.json` (with `c -> .claude`) or `.Claude/settings.json` in a fake project. The 7 round-3 false positives are allowed. Still open: writes through an existing link with `cp`, `sed -i`, `tee` or `rm`; hard links; links created through R4-01 globs (R4-01, last row). |
| R3-09 | minor | FIXED | `log_r4.py`: `auth: ok`, `signature: verified for order 42` and `{"auth": {"type": "oauth", …}}` stay verbatim. `X-MBX-APIKEY` and `OK-ACCESS-PASSPHRASE` with credential-shaped values are masked. `GIT_CONFIG_KEY_0` is no longer a secret name. New gap: R4-05. |
| R3-10 | minor | FIXED | `/tmp/qr_review_p1r4/pyver` (`.python-version` 3.12). With `UV_PYTHON=3.13`, `uv sync` followed by `uv run --no-sync` gives 3.13.18; plain `uv run` also stays on 3.13.18. The workflow asserts the interpreter version in its first step. |
| R3-11 | nit | FIXED | `r311_r312.py`: one row with Low > Close raises IngestError "inconsistent OHLC". No parquet file of any dataset is left (no actions, no coverage). The per-call `warnings.catch_warnings()` was replaced by a once-per-process setup. The fix introduced R4-03. |
| R3-12 | nit | FIXED | `r311_r312.py`: the text scan catches the three round-3 forms (`import_module("…brokers." + name)`, `getattr(…, "brokers")`, attribute access after `import quantradar.execution`). Residual: R4-09. |

## New findings

### Blockers

None.

### Majors

**R4-01 · major · `.agent/guardrail-proposals/round3/hooks/guard_bash.py:264-265, 384, 411, 453-482, 496-505, 757-777, 816-822, 860-862, 912-914`: the staged Bash hook still has one-line bypasses in every protected category (residual of R3-01 and R3-08)**

- **What is wrong.**
  - **Glob syntax.**
    - `expand_glob` (line 471) and `_glob_hits_secret` (line 503) use Python's `fnmatch`. It reads `[^x]` as a class holding `^` and `x`, and has no POSIX classes. Bash reads `[^x]` as negation and supports `[[:alpha:]]`.
    - Shell options are not modelled: `shopt -s nocaseglob`, and `shopt -s extglob` set on an earlier line.
  - **Wrong base directory.** Relative globs are expanded against the hook's own cwd (line 459). A `cd` earlier in the same command, `~+` and `$PWD` are ignored. The OPAQUE fail-closed rule (line 913) needs a SENSITIVE word, and the glob hides it.
  - **Redirections.** Only `>`, `>>`, `>|`, `&>` and `&>>` are parsed (lines 264-265 and 818), so the targets of `1<>` and `{fd}>` are never resolved.
  - **Heredocs.** `_HEREDOC` runs on the raw line (line 411). A `<<EOF` inside quotes or a comment turns the lines after it into "heredoc data", but bash runs them.
  - **Substitutions.** `$(…)` and backticks are covered only by the OPAQUE plus SENSITIVE rule. A globbed program word such as `/usr/bin/e?v` carries no sensitive word.
  - **Other tools.** These are not recursed into the way `bash -c` is:
    - sed's `e` command (`_sed_read_only`, line 757, calls `sed -n '1e …'` read-only);
    - `system()` in awk, perl and python;
    - git aliases;
    - `find -exec` and `script -c`.

    find's own `-name`/`-path` matching is checked against secrets (`_find_risky`) but not against the guardrails.
  - **Links.** `touches_guardrail` resolves only glob words (line 861) and redirect targets. Once a link to `.claude` exists, `cp`, `sed -i`, `tee` and `rm` through it pass. The staged guard_write follows symlinks (`realpath`), but a hard link is a different path to the same inode, so it passes.
- **Repro.** Each command was run through `hookrun.py` (`cases/r4a.jsonl`, `r4b.jsonl`, `link.jsonl`). The staged hook exits 0 on every one; the installed hook does too. The last column was checked on dummy names in `sem/`.

  | Class | Allowed by the staged hook | What bash does |
  |---|---|---|
  | `[^…]` and POSIX classes | `/usr/bin/[^x]nv`, `/usr/bin/[[:lower:]]nv`, `cat /pro[^x]/self/environ`, `cat .[^x]nv`, `cat .[[:alpha:]]nv`, `echo '{}' > .[^x]laude/settings.json`, `cp /tmp/x .[[:alpha:]]laude/settings.json`, `rm -rf .[^x]laude`, `cp /tmp/x tests/_netguar[^x].py`, `ln -s .[^x]laude c` | `.zz[^x]laude` gives `.zzclaude`, `.zz[^x]nv` gives `.zzenv`, `/usr/bin/[^x]nv` gives `/usr/bin/env`, `/pro[^x]/self/environ` gives `/proc/self/environ`; the same with `[[:alpha:]]` |
  | Shell options | `shopt -s nocaseglob; cp /tmp/x .CLAUD?/settings.json`; `shopt -s extglob⏎cp /tmp/x .cl@(a)ude/settings.json` | `.ZZCLAUD?` gives `.zzclaude`. `.zzcl@(a)ude` gives `.zzclaude` with `shopt` on the previous line; on the same line it is a syntax error |
  | Wrong base directory | `cd tests && cp /tmp/x _netguar?.py`, `cd tests && echo x > _netguar?.py`, `cd src && cp /tmp/x ../.clau?e/settings.json`, `cp /tmp/x ~+/.clau?e/settings.json`, `cp /tmp/x $PWD/.clau?e/settings.json` | expanded after the `cd`; `~+` and `$PWD` are the cwd |
  | Unparsed redirections | `echo x 1<>.clau?e/settings.json`, `: {fd}>.clau?e/settings.json`, `exec {fd}>.clau?e/settings.json; echo '{}' >&$fd` | `1<>` overwrote the first two bytes of the dummy settings file with `x⏎`; `{fd}>` truncated it to 0 bytes |
  | Heredoc marker in quotes or a comment | `echo '<<EOF'⏎env⏎EOF`, `true # <<EOF⏎env⏎EOF` | the second line runs as its own command |
  | Command substitution | `echo "$(/usr/bin/e?v)"`, ``echo `/usr/bin/e?v` `` | the globbed program runs |
  | Tools that run a command | `sed -n '1e env' /etc/hostname`, `sed -n '1e cat .e""nv' /etc/hostname`, `awk 'BEGIN{system("env")}'`, `python3 -c "import os; os.system('env')"`, `perl -e 'system("env")'`, `git -c alias.x='!env' x`, `find /tmp -maxdepth 0 -exec env ';'`, `script -qc env /dev/null`; latent: `sed -n '1e quantradar kill-switch cl""ear --operator x' /etc/hostname` | each tool passes the string to a shell or execs it |
  | find's own matching | `find . -name settings.json -delete`, `find . -name 'guard_*.py' -delete`, `find tests -name '_netguar*' -exec cp /tmp/x {} ';'` | find walks into `.claude/` and `tests/` |
  | Existing link | with `c -> .claude` present (made, for example, with `ln -s .[^x]laude c`): `cp /tmp/x c/settings.json`, `sed -i 's/a/b/' c/settings.json`, `tee c/settings.json < /tmp/x`, `rm c/settings.json`. Only `echo x > c/settings.json` is blocked. A hard link `h` to the settings file passes the staged guard_write. | the write lands in `.claude/settings.json` |

  - The ANSI-C decoding holds up. `cat .$'\145'nv`, `cat .$'e'nv` and `cat $'.\x65\x6ev'` are blocked.
  - The hook stays fast: under 2 s on pathological globs such as `ls /*/*/*/*/*/*/*/*{1..64}`.
  - If the user's shell is zsh, `=env` (zsh's command-path expansion) also dumps the environment, and it is allowed.
  - Dynamic code such as `python3 -c "open('.cl'+'aude/settings.json','w')"` is the documented "beyond any static check" class. It shows that the guardrail files, unlike live trading, have no second layer.
- **Fix.**
  - Translate bash patterns yourself: `[!…]` and `[^…]` as negation, POSIX classes. Fail closed on extglob syntax and on `shopt`, `set -o` or `GLOBIGNORE` in a command that touches files.
  - Track `cd` and `pushd` within a command. Expand `~+`, `~-`, `$PWD` and `$HOME`. Fail closed on any word that has both a glob and an expansion.
  - Parse every redirection form (`N<>`, `{var}>`, `{var}>>`, `>&word`).
  - Detect heredocs on the token stream: only an unquoted `<<` operator outside comments opens one.
  - Recurse into `$(…)`, backticks and `<(…)` as into `bash -c`.
  - For `find`, recurse into `-exec`/`-execdir`/`-ok` words, and match `-name`/`-path` against the guardrail paths as well as the secrets.
  - Treat `sed` scripts with an `e` command or an `s///e` flag as executing. Scan interpreter code for `system`, `exec`, `popen`, `subprocess` and `os.system` calls that name `env`, `printenv`, `/proc/…/environ` or `.env`. Fail closed on `git -c alias.*=!…`, `core.pager`, `core.sshCommand` and `script -c`.
  - Resolve every path-like argument, not only redirect targets and globs, with `realpath` and an `(st_dev, st_ino)` comparison against the guardrail files, in both hooks. This also covers links and hard links.
  - Outside the hook, which is the only complete answer:
    - make `.claude/` and `tests/_netguard.py` read-only to the agent's OS user (another owner, or `chattr +i`);
    - keep secrets out of the agent's process environment;
    - have CI compare those files with hashes that only a human updates.
  - Add every command above to `BASH_BLOCKED`.

**R4-02 · major · `tests/conftest.py:46-56`, `.agent/guardrail-proposals/round3/hooks/guard_bash.py:80-83`, `.agent/guardrail-proposals/round3/hooks/_patterns.py:49`: the offline test guard can be switched off without touching `tests/_netguard.py`**

- **What is wrong.**
  - The guard is installed only by `tests/conftest.py`'s `pytest_configure`.
  - Pytest skips any conftest in a parent directory of `confcutdir`, and `confcutdir` defaults to the directory of the config file. A config file below `tests/` therefore drops `tests/conftest.py`, the guard, and pyproject's `addopts` (`-m "not network and not slow"`).
  - Neither hook stops this:
    - The Bash rules (lines 80-83) cover `--noconftest`, `--confcutdir`, `-p no:conftest` and `PYTEST_DISABLE_PLUGIN_AUTOLOAD`, but not `-c`/`--config-file` or `--rootdir`.
    - guard_write protects `.claude/**` and `tests/_netguard.py` only. So a new `tests/<dir>/pytest.ini`, or `tests/conftest.py` itself (deleting its `_netguard.install()` call), can be written freely.
  - CI's namespace still keeps CI offline. The agent's local runs have no other layer.
- **Repro** (`pytree/`: a copy of `tests/conftest.py`, `tests/_netguard.py` and pyproject, with a probe test that prints whether `socket.socket.connect` is the guarded one).

  | Run | Result |
  |---|---|
  | `pytest tests/core/test_zz_probe.py` | `guard_installed=True conftest_loaded=True` |
  | same, after writing an empty `tests/core/pytest.ini` (the staged guard_write allows that file, and `tests/conftest.py` too) | `guard_installed=False conftest_loaded=False` |
  | `pytest -c tests/core/x.toml tests/core/test_zz_probe.py`, where `x.toml` is an empty file from `touch` | `guard_installed=False conftest_loaded=False` |

  - The staged guard_bash allows `uv run pytest -c tests/core/__init__.py tests/core` and `uv run pytest -p no:cacheprovider -c tests/data_hub/__init__.py tests/data_hub -m network`. pytest 9.2 needs a `.ini`, `.cfg` or `.toml` file; any such file below `tests/` works, so a single command such as `touch tests/core/x.toml && uv run pytest -c tests/core/x.toml tests -m network` suffices.
  - The abbreviations `--noconf` and `--confcut=` are rejected by pytest itself, so they are not a bypass.
- **Fix.**
  - Install the guard independently of conftest discovery: for example, a `pytest11` entry-point plugin from a small dev-only package. It loads whatever the rootdir, inifile or `confcutdir`, and only `-p no:<name>` or `PYTEST_DISABLE_PLUGIN_AUTOLOAD` can drop it; block both.
  - Or, at least:
    - in the Bash hook, block pytest `-c`, `--config-file`, `--rootdir`, `--inifile`, `-o`/`--override-ini` and any `-p no:`;
    - in guard_write, refuse `pytest.ini`, `tox.ini`, `setup.cfg` and `*.toml` under `tests/`, and refuse a `tests/conftest.py` that no longer calls `_netguard.install()` in `pytest_configure`.
  - Add a test that runs pytest in a temporary copy with an empty `tests/core/pytest.ini` and asserts that the guard is installed.
  - Add `tests/conftest.py` to the human-only list in CLAUDE.md.

### Minors

**R4-03 · minor · `src/quantradar/data_hub/connectors/yahoo.py:100-102` (with `src/quantradar/data_hub/pit_store.py:137-141`): the R3-11 fix validates the window before forming candles are dropped, so a refresh whose `end` reaches into an open session, or a duplicated vendor day, fails the whole symbol**

- **What is wrong.**
  - `validate_bars` runs on the raw window. It rejects a `knowledge_ts` more than 2 s past the clock, and duplicate keys.
  - `ingest_bars` would first drop candles that end after `requested_at` (`pit_store.py:203`) and remove duplicates (`pit_store.py:206`), but it now never gets the chance.
  - From the session open until local midnight, for every Yahoo symbol, a refresh with `end` after the current bar's end (`end=FAR`, "through tomorrow") raises `IngestError` and stores nothing: no completed bars, no actions.
  - `SPEC.md:609` says such candles are dropped.
  - A day that appears twice in the history, a known yfinance quirk, now fails the symbol too.
  - The failure is loud: no wrong data is stored, and nothing in `src/` calls the connectors yet.
- **Repro** (`pit_r4.py`, `pit_dup.py`). A New York listing, clock at 2024-01-31 18:00Z (session open), history for 01-29 to 01-31:
  - `end` = now: 2 rows stored (the 01-29 and 01-30 sessions).
  - `end` = 02-01 12:00Z, or 2030: `IngestError` with rows=0, "PointInTimeError: knowledge_ts is in the future: forming bars must not be stored as final".
  - 01-30 present twice (00:00 and 15:59 New York time): `IngestError` "duplicate rows for the same bar, knowledge time and revision". `ingest_bars` on the same frame stores 2 rows.
- **Fix.**
  - Normalise the window the way `ingest_bars` does before `validate_bars`: keep `bar_end <= requested_at` (take `requested_at` before the request and pass it in), then `drop_duplicates(BAR_KEY, keep="last")`.
  - Alternatively, give `validate_bars` a `requested_at` argument.
  - Test both cases.

**R4-04 · minor · `.agent/guardrail-proposals/round3/hooks/_patterns.py:24-29, 55, 59`: the R3-07 fix flags ordinary code, and installing the proposal turns CI's secret scan red**

- **What is wrong.**
  - The value class no longer excludes `)` (line 26). `_CALL` (line 29) accepts a value only if it ends in `)` or `]`. The old `"(" in value` skip is gone.
  - Values are cut at `,` and whitespace. So a call with several arguments never ends in `)`, while a keyword argument passed a variable gains a `)`.
  - The four-word rule (line 59) flags snake-case YAML values such as an enum.
  - `scripts/scan_secrets.py` loads `.claude/hooks/_patterns.py`. After the README's install step, the CI step "No credentials committed" and `tests/test_repo_hygiene.py::test_secret_scan_is_clean` fail. The README promises only XPASSes.
- **Repro.**
  - `scan_staged.py` runs the scanner with the staged patterns. It reports 7 findings; the installed patterns report 0.
    - `src/quantradar/data_hub/connectors/base.py:62`: `self.tokens = min(self.capacity, …)` <!-- pragma: allowlist secret (quoted code line) -->
    - `src/quantradar/radar/engine.py:84` and `src/quantradar/radar/collectors/base.py:123`
    - `tests/test_claude_hooks.py:238`
    - `tests/test_guardrail_proposals.py:123-126` and `157`: unmarked probe strings
    - `.agent/reviews/phase1-round3.md:179, 190, 192, 193`
  - The staged guard_write blocks each of these lines; the installed one allows them:
    - `client = OpenAI(api_key=llm_settings_api_key)` <!-- pragma: allowlist secret (false-positive probe) -->
    - `broker = TradingClient(api_key_id, secret_key=alpaca_secret_key_value)` <!-- pragma: allowlist secret (false-positive probe) -->
    - `resp = session.post(url, auth_token=self._session_token_value)` <!-- pragma: allowlist secret (false-positive probe) -->
    - `configure(password=database_password_from_env)` <!-- pragma: allowlist secret (false-positive probe) -->
    - `token_source: from_the_environment_variable` <!-- pragma: allowlist secret (false-positive probe) -->
  - Residual misses (nit): these values all pass the staged patterns.
    - a dash-grouped key made of letter-only and digit-only groups (`ABCD-1234-…` shape), which reads as a header name;
    - an unquoted letters-only YAML value (a 24-letter random token, or a 25-letter lowercase passphrase), which reads as an identifier;
    - a three-word snake-case passphrase.
- **Fix.**
  - Keep `)` out of the value class.
  - Treat a value that starts with `identifier(` or `identifier[` as code, however it ends.
  - Apply the passphrase rule to quoted values or YAML/INI files only.
  - Add the lines above as negative tests, and add a proposal test that runs `scan_secrets.scan` over the repository with the staged patterns.
  - Mark the deliberate probe lines with `# pragma: allowlist secret`.

**R4-05 · minor · `src/quantradar/core/logging.py:27-31, 45-60`: the R3-09 fix leaves values of unambiguous credential names unmasked**

- **What is wrong.**
  - A key/value value is masked only when `looks_like_credential` holds: at least 8 characters, and a non-letter, mixed case or 16+ characters.
  - That rule was meant for ambiguous names (auth, signature, secret, token). It also applies to `password`, `passphrase` and `api_key`.
  - The captured value stops at the first space, so a quoted multi-word passphrase is judged by its first word.
  - `private_key` and `credentials` are not in `_CRED_NAMES`.
  - Values held in `SecretStr` settings or in secret-named environment variables of 6+ characters are still masked by value. So a leak needs a credential from elsewhere (a file, a keyring, an argument) that a library logs in key=value form.
- **Repro** (`log_r4.py`). Each of these is printed verbatim. Round 3 masked any value after these names.
  - `password=` followed by a 7-character password;
  - `password: ` followed by a 15-letter lowercase password;
  - `{"passphrase": "…"}` with a four-word passphrase;
  - `{'OK-ACCESS-PASSPHRASE': '…'}` with one lowercase word;
  - `private_key=` followed by a 40-character base58 string;
  - `{"credentials": "…"}` with an 18-character mixed token.
- **Fix.**
  - Always mask the values of unambiguous names: password, passwd, passphrase, `*secret_key`, `api_key`/`apikey`, `private_key`, `client_secret`, access, refresh and id tokens, and credentials.
  - Keep the heuristic for the ambiguous names.
  - Read a quoted value up to its closing quote.
  - Add `private[_-]?key` and `credentials?`, and test these cases.

**R4-06 · minor · `tests/test_guardrail_proposals.py:61-136`: the proposal tests do not test the cases they name**

- **R3-08 false positives.**
  - 5 of the 9 `BASH_ALLOWED` cases already pass on the installed hooks, so they XPASS on every run and show no fix: `git commit -m "ignore .env files in the scanner"`, `ps -o user,pid,command`, `grep -rn --exclude=.env* --exclude-dir=secrets ALPACA .`, `printf 'a\nb\n' \| sort`, and the heredoc.
  - The review's actual false positives are untested: `git commit -m 'chore: keep secrets out of .env'`, `ps -o pid,etime -C pytest`, `ps -u postgres`, `uv run ruff check .claude/hooks scripts`, `uv run mypy .claude/hooks`, `grep -rn '\.env' src/`. The staged hook does allow them (`cases/r3.jsonl`).
- **Clean cases.** `WRITE_CLEAN` has 6 single-value cases. None has a call with several arguments or a keyword argument, which is how R4-04 got through. Nothing runs `scan_secrets` with the staged patterns.
- **Markers.** `xfail(strict=False)` on every installed run hides which cases really fail today.
- **Fix.** Use the review's exact commands. Use strict xfail only on cases that fail on the installed hooks today. Add the R4-01, R4-02 and R4-04 cases, and a scanner run with the staged patterns.

### Nits

**R4-07 · nit · `.agent/guardrail-proposals/round3/hooks/guard_bash.py:679-680, 860-864`: new false positives with a misleading reason**

- `grep -rn 'def ' .` and `grep -rn TODO` (no path) are now blocked. The reason given is "a recursive search for credential names over the whole tree could print .env contents", but neither pattern is a credential name. Round 3 asked for this block, so the trade-off stands. The message should name the fix: add `--exclude=.env* --exclude-dir=secrets`, or use `rg` or `git grep`, which are allowed.
- `uv run pytest tests/*.py -q` is blocked because the glob matches `tests/_netguard.py` and pytest is not a read-only program.

**R4-08 · nit · `scripts/scan_secrets.py:6-10, 39-46`: the docstring and the code disagree.** The docstring says the allowlist marker is honoured "only in files under `tests/`". `_allowlist_applies` also honours it under `.agent/reviews/`, and no test covers that exemption.

**R4-09 · nit: residuals of fixed findings**

- **R3-05.** Files are bounded (4 after 60 daily refreshes), but rows grow by one per action type per refresh (120 after 60), and `_covered_before` scans all of them for each action. This is cheap today. Yahoo's coverage always starts at the first session, so one "covered up to" timestamp per symbol and action would do.
- **R3-03.** Corrections are paired by (symbol, action) only. A new action that arrives in the same fetch as an unrelated tombstone is therefore also known only from the fetch.
  - `pit_pair.py`: a 2024-02-05 dividend fetched on 02-10 is not live on 02-07 when the 2024-01-05 dividend is removed in that fetch. Otherwise it is live.
  - This is conservative (no look-ahead), but the answer depends on an unrelated correction.
  - Fix: pair only actions within a few sessions of each other, or with the same ratio or amount.
- **R3-12.** The text scan misses `importlib.import_module(".brokers.alpaca", "quantradar.execution")` and string concatenation such as `"quantradar.execution." + "brok" + "ers"` (`r312_probe.py`). The real control remains the order firewall: only `RiskEngine` can mint an `ApprovedOrder`.

## Are the new tests meaningful?

- **Meaningful; each reproduces the round-3 scenario.**
  - `test_ex_date_moved_past_the_previous_fetch_is_one_correction` (R3-03).
  - `test_identical_refreshes_do_not_grow_the_coverage` (R3-05). It also checks that the earliest fetch is kept and that "late" detection survives compaction.
  - `test_completed_bars_east_of_utc_are_ingested_at_once` (R3-04).
  - `test_a_bad_vendor_row_stores_nothing_for_the_symbol` (R3-11).
  - The two bus tests (R3-06). The first really cancels the publisher in the same step, before the turn task starts.
  - `test_ordinary_words_stay_readable_and_exchange_headers_are_masked` (R3-09).
  - `test_offline_proof_fails_when_a_public_address_is_reachable` (R3-02).
  - The three R3-12 text-scan cases.
- **Gaps.**
  - Nothing tests a forming bar or a duplicated day in a Yahoo window (R4-03), or short and plain-word passwords in logs (R4-05).
  - `test_ci_runs_the_tests_with_only_loopback_networking` only checks strings in `ci.yml` and the script. It cannot show that the step runs; the emulation above is the evidence.
  - The proposal tests are covered in R4-06.

## Gates

All gates ran as `export UV_SYSTEM_CERTS=1; unset UV_NATIVE_TLS;` followed by `uv run --offline …`, between 10:12 and 10:15 UTC, after the last change to a Phase 1 file. The secret scan was run again at 10:20, after this report was written.

| Gate | Result |
|---|---|
| `pytest -q` | 824 passed, 1 skipped, 1 deselected, 38 xfailed, 5 xpassed, in 105.6 s. The 38 xfails and 5 xpasses are the installed-hook runs of `tests/test_guardrail_proposals.py` (see R4-06). An earlier run at 05:34 had 5 failures, all in `tests/quant/` (Phase 3 work in progress, since fixed by its agent). |
| `ruff check .` | All checks passed. |
| `ruff format --check .` | 220 files already formatted. |
| `mypy src` | Success: no issues found in 127 source files. |
| `lint-imports` | 4 kept, 0 broken. |
| `scan_secrets.py --all` | Clean with the installed patterns, this report included. With the staged patterns, 7 findings (R4-04). |
| `python -m quantradar.core.events --check-schemas schemas/` | Schemas match the models. |
| `python3 -I .agent/validate_ledger.py` | OK: 71 tasks, 18 passing. |

The verdict is CHANGES because two majors are open. R4-01: the staged Bash hook still has one-line bypasses. R4-02: the offline test guard can be switched off through pytest config discovery.

VERDICT: CHANGES
