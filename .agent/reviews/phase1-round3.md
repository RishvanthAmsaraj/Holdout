# Phase 1 cold review, round 3

## Scope

- **Covered.**
  - Every round-2 finding (R2-01 to R2-22), re-run against the fixed tree.
  - New defects introduced by the fixes in:
    - `data_hub/pit_store.py` and `data_hub/connectors/{base,yahoo,ccxt_public}.py`;
    - `core/storage/{locks,sqlite,lake}.py` and `core/{audit,bus,config,logging}.py`;
    - `.claude/` and `scripts/scan_secrets.py`;
    - `tests/_netguard.py`, `.github/workflows/ci.yml` and `tests/test_import_contracts.py`.

  Areas that round 2 found clean and that the fixes did not touch were not re-audited.
- **Tree.**
  - In-scope files last changed at 2026-12-01 00:12 UTC, before this review started.
  - The review ran 2026-12-05 00:01-00:35 UTC.
- **Concurrent edits.** Other agents changed these files during the review:
  - `src/quantradar/core/config.py` (00:16). It adds `SecretRefusingYamlSource`, which is not a round-2 fix. `Settings` and `model_copy` are unchanged, and `cfg_r3.py` gives the same results after the change.
  - `pyproject.toml` (00:18) and `SPEC.md` (00:24).
  - Radar and integrations files, and the Phase 3 `quant/` files. These are ignored.

  Every gate ran after 00:25, so it covered the current in-scope tree.
- **How the probes ran.**
  - Probes are in `/tmp/qr_review3/`. The round-2 probes were copied to `/tmp/qr_review3/r2/` and re-run. The Yahoo probes were rewritten for the new single-request API.
  - Hooks ran the way Claude Code runs them: JSON on stdin, `CLAUDE_PROJECT_DIR` set, the repository as cwd.
  - Bash semantics were checked only with `echo`/`ls` on dummy names in `/tmp/qr_review3/sem`.
  - The CI step was emulated on this Ubuntu 24.04 host (sudo 1.9.15p5), with the `nobody` user standing in for `runner`.
- **Constraints kept.**
  - `.agent/reviews/phase1.md` is the only repository file this review created or modified. The gates refreshed ignored caches only, and pytest ran with `-p no:cacheprovider`. `uv.lock`, `.venv` and `.python-version` are unchanged.
  - No network was used. Servers were loopback only, and HTTP, yfinance and CCXT were faked.
  - `ALLOW_LIVE_TRADING` was never set; the config probe ran under `env -u ALLOW_LIVE_TRADING`.
  - No `.env` file was read or written.

## Round-2 findings

| ID | Severity | Status | Evidence |
|---|---|---|---|
| R2-01 | blocker | FIXED | `pit_r3.py`: when `history()` raises "Too Many Requests", the result is `IngestError(rows=0, failed=[AAPL])` and no bar, action or coverage file is written. With `raise_errors=True`, yfinance 1.7.0 raises on every failure path (`scrapers/history.py:179, 204, 297-301, 369, 600`), and an empty history raises DataUnavailableError. A later split un-adjusts the window and is stored too (see R2-08). |
| R2-02 | major | PARTIALLY FIXED | `hooks_r2.py` passes all its cases (74, including the guard_write ones). Every round-2 bypass is blocked and every round-2 false positive is allowed. One exception: the hook allows `pytest -p no:<abs>/tests/conftest.py`, but pytest 9.2 refuses it itself ("conftest.py files are not plugins"). New one-line bypasses: **R3-01**. |
| R2-03 | major | FIXED | The grimp check in `tests/test_import_contracts.py:56-101` lists every direct importer of `execution.brokers` and its descendants across the whole package. The three round-2 probes (`execution/__init__.py`, `autotrader.py`, `__main__.py`) are test cases and pass, and the real tree has no illegal importer. It sees static imports only (R3-12). |
| R2-04 | major | PARTIALLY FIXED | `netguard_r3.py` (loopback server, guard told every host is remote): Python sockets, raw `_socket.socket`, `socket.getaddrinfo`, `curl_cffi.requests.get` and `Session.get` all raise OfflineError, curl_cffi through the lazy import hook. `Curl().perform()`, `Session.ws_connect()` and `_socket.getaddrinfo` still get through. The new CI network-namespace step cannot run as written: **R3-02**. |
| R2-05 | major | PARTIALLY FIXED | `pit_r3.py`, ex-date moved from 01-09 to 01-10 within the covered range: as of T1 the store has one split at 01-09, as of T2 one at 01-10, and raw/adjusted is 2.0 both times. A removed split leaves 0 actions as of FAR. A correction that moves the ex-date past the earlier fetch still applies both splits for a while: **R3-03**. |
| R2-06 | minor | FIXED | Bar 12 total return is 96.425513 for end = FAR, end = bar 14 and end = bar 12 + 1 h. |
| R2-07 | minor | FIXED | Kraken and binance store under `kraken:BTC/USDT` and `binance:BTC/USDT`. Rows per refresh are [3, 3, 0, 0], and each venue reads back its own closes (100.0, 101.0) and source. |
| R2-08 | minor | FIXED | Windows January 2024 and January 2026 with a 4:1 split in 2025: split-adjusted closes are [2.5, 2.6, 2.7, 2.75, 2.8], with 1 action stored. |
| R2-09 | minor | FIXED | `ingest([BOOM, NANVOL, FUT])` raises `IngestError(rows=6, failed=[BOOM])`. NANVOL stores 3 bars, with the NaN volume stored as 0. A NaN-price dividend row dated 2099 stores nothing. |
| R2-10 | minor | FIXED | After 3:1, 7:1 and 10:1 splits, float32 re-rounding rewrites 0 rows (`VENDOR_RTOL` 1e-6). |
| R2-11 | minor | FIXED | A 1m candle ending 12:01, written at 12:00:30, raises PointInTimeError (`MAX_FUTURE_SKEW` is 2 s). |
| R2-12 | minor | FIXED | `lock_r3.py`: two processes write conflicting rev-0 rows with a 0.5 s check window. Results: `[('error','PointInTimeError'), ('ok',1)]`, 1 file. The flock on `<lake>/.pit.lock` also excludes threads, is re-entrant, is released on an exception, and the relative and absolute names share it. On Windows it falls back to a single-process lock, as the audit vault does (documented). |
| R2-13 | minor | FIXED | The clock reads 10:00:00 at the request and 10:00:40/41 after it. The revision is stamped 10:00:41, the response time; the forming-candle filter uses `requested_at`. |
| R2-14 | minor | FIXED | `audit_new.py` N-A1 (70 KB record, crash after commit): verify ok, and `audit.recovered` is written. N-A2 (torn 100 KB line): verify ok, 3 lines for 3 records. |
| R2-15 | minor | FIXED | N-A3: 0 of 100 `verify()` calls report tampering during concurrent appends. |
| R2-16 | minor | FIXED | `audit_r3.py`: a plain sqlite3 client (`recursive_triggers=0`) tries `INSERT OR REPLACE` with an old row's hash and gets "audit_log only accepts the next record of the chain"; verify ok. `{1:'a','1':'b'}` now raises ValueError. Leftover nit: NaN and `"NaN"` still canonicalise identically. |
| R2-17 | minor | FIXED | `bus_new.py` N1: a tick publish takes 0.00 s while a KillSwitchEvent observer is stuck. `bus_r3.py`: 20 ticks take 0.000 s while a KillSwitchEvent publisher waits, and 5 concurrent publishers plus 1 later one are delivered in order. |
| R2-18 | minor | FIXED | Each hole is closed: on a close() timeout, dropped is 3 and uncounted 0 (N2); a cancelled blocked publish is counted (N3); BLOCK on TickEvent is refused (N4); tasks spawned by a handler are ordinary publishers (N6). New holes in the turn bookkeeping: R3-06. |
| R2-19 | minor | FIXED | Assignment raises a frozen ValidationError, and 3 forms of `model_copy` to LIVE are refused. `DATA_DIR` is ignored; `QR_DATA_DIR` and `QUANTRADAR_DATA_DIR` are honoured. `ExecutionSettings.model_copy(mode=LIVE)` on the section alone is unchecked, so the order-time gate must still call `live_trading_opted_in()`. |
| R2-20 | minor | FIXED | `{'x-api-key': …}`, `{'Authorization': 'Bearer …'}` and `client_secret=` are masked, and so are the values of secret-named environment variables (`ALPACA_LIVE_*`, `CCXT_LIVE_*`). The new patterns over- and under-match: R3-09. |
| R2-21 | minor | PARTIALLY FIXED | Every round-2 false positive now passes. The allowlist marker applies only under `tests/` (`scan_secrets.py:39-45`), and exact-spelling writes to `.claude/**` and `tests/_netguard.py` are blocked. Still open: case variants, symlinks and new false positives (R3-08); the allow rules let secrets through (R3-07). |
| R2-22 | minor | FIXED | `_split_sql` splits two statements on one line and the migration applies. A failing `BEGIN IMMEDIATE` surfaces "database is locked". Part files are fsynced before the rename and the directory after it (`lake.py:102-105`). |

## New findings

### Blockers

None.

### Majors

**R3-01 · major · `.claude/hooks/guard_bash.py:35, 38-43, 278-294, 301-317, 329-371, 449-491, 556-623`: the rewritten Bash guard is still bypassed by one-line commands (residual of R2-02)**

- **What is wrong.**
  - **Hidden program word.** The program checks look only at the first word of a segment: environment dumps, `bash -c`/`eval` recursion and interpreter code rules. Three constructs hide the real program:
    - A newline is shlex whitespace, so `"\n"` in `SEPARATORS` (line 35) never fires, and a second line is just more arguments.
    - `unwrap` peels wrappers, but not keywords or group openers (`{`, `!`, `if`, `then`, `else`, `do`, `while`, `until`).
  - **ANSI-C and locale quoting.** For `$'…'` and `$"…"`, shlex keeps `$` plus the literal text, so it sees `.en$v` where bash runs `.env`. The literal rules miss it. SENSITIVE (line 40) no longer finds its word, so the fail-closed rule (line 641) stays silent.
  - **Globs.** Globs are compared only with `SECRET_NAMES`, while bash resolves them against the filesystem: `/proc/self/env*`, `/usr/bin/e?v`, `.clau?e/…`, `.c*`.
  - **Recursive grep.** `_search_risky` judges the pattern, but `grep -r` reads dotfiles. Any pattern that matches `.env` lines without being a credential word prints them.
- **Repro** (`hooks_r3.py`; every command below exits 0):
  - **Environment dump:**
    - `{ env; }`, `! env`, `if true; then env; fi`, `true⏎env`
    - `$'\x65nv'`, `/usr/bin/e?v`
    - `cat /proc/self/env*`, `cat /pro?/self/environ`
    - `{ python3 -c 'import os; print(os.environ)'; }`
  - **`.env` contents:** `cat .en$'v'`, `cat $'\x2eenv'`, `grep -rn ALPACA .`, `grep -r = .`, `grep -rh '' .`
  - **Guardrails:**
    - `echo '{}' > .clau?e/settings.json`, which replaces every hook and deny rule
    - `cp /tmp/x.py .clau?e/hooks/guard_bash.py`
    - `sed -i … .cla$'u'de/hooks/guard_bash.py`
    - `rm -rf .c*`
  - **Network guard:** `export QR_ALLO$'W'_NETWORK=1; uv run pytest -m network`
  - **Live trading and kill switch** (latent, because the CLI has no such commands yet):
    - `{ bash -c 'env ALLOW_LI""VE_TRADING=true quantradar trade l""ive --confirm-l""ive'; }`
    - `! eval 'quantradar kill-switch cl""ear …'`
    - `quantradar kill$'-'switch clear …`, `quantradar kill-switc$"h" clear …`
  - **Semantics, checked harmlessly:**
    - bash prints `.zzenv kill-switch QR_ALLOW_NETWORK .zzenv kill-switch` for `.zzen$'v' kill$'-'switch QR_ALLO$'W'_NETWORK $'\x2ezzenv' kill-switc$"h"`.
    - `{ …; }`, `!`, `then` and a second line all run, and `$'\x65cho'` runs echo.
    - `/pro?/self`, `/usr/bin/e?v` and `/proc/self/env*` expand to `/proc/self`, `/usr/bin/env` and `/proc/self/environ`.
  - **Beyond any static check:** `printf 'quantradar kill-switch cl%sar …' e > /tmp/k.sh` followed by `sh /tmp/k.sh`. Both are allowed.
- **Fix.**
  - Split segments on unquoted newlines. Peel `{ } ! if then elif else do while until time coproc` in `unwrap`, and re-check what follows.
  - Decode `$'…'` escapes and drop the `$` of `$"…"` before matching (or fail closed on them). Match SENSITIVE on text with quotes, `$` and backslashes removed.
  - The hook runs on the same machine, so expand each glob word with `glob.glob(word, root_dir=cwd, include_hidden=True)`, the program word included. Apply the path rules to the matches, and fail closed on globs under `/proc`.
  - Block `grep -r`/`-R` over the root unless it has `--exclude=.env*` and `--exclude-dir=secrets`.
  - Add every command above as a negative test.
  - Document that script files defeat any static check. Live trading and clearing the kill switch need an in-app human gate, such as an interactive TTY confirmation; the hook only backs it up.

**R3-02 · major · `.github/workflows/ci.yml:35-38` (claims in `tests/_netguard.py:10-12` and `CLAUDE.md:44`): the network-namespace test step cannot run on GitHub's Ubuntu runners, so CI has no OS-level offline layer and the test job cannot pass (residual of R2-04)**

- **What is wrong.**
  - The outer `sudo unshare …` applies sudo's default `env_reset`: HOME becomes `/root`, and the `UV_CACHE_DIR` that setup-uv sets is dropped.
  - The inner `sudo --preserve-env -u "$1"` keeps that environment. `uv` therefore runs as `runner` with HOME=/root, tries to create `/root/.cache/uv` (mode 700), and fails.
  - The step fails closed (CI is red), but the layer that `_netguard.py` and CLAUDE.md rely on never runs. The in-process gaps listed under R2-04 are therefore not backstopped.
- **Repro.** The same command shape on Ubuntu 24.04 with sudo 1.9.15p5 (the `ubuntu-latest` versions), with `nobody` as the inner user:
  - Inside: user `nobody`, `HOME=/root`, `UV_CACHE_DIR` unset.
  - `uv cache dir` gives `/root/.cache/uv`.
  - `uv run --offline …` fails with "Failed to initialize cache at `/root/.cache/uv` … Permission denied (os error 13)".
  - With `--preserve-env` on the outer `sudo` too, HOME and `UV_CACHE_DIR` survive and `uv run --offline` works. A connect to 1.1.1.1 inside fails with "Network is unreachable".
- **Fix.**
  - Use `sudo --preserve-env unshare --net -- sh -c 'ip link set lo up && exec sudo --preserve-env -u "$1" env "PATH=$2" uv run --offline pytest …' sh "$USER" "$PATH"`, or pass HOME and `UV_CACHE_DIR` explicitly.
  - Start the namespace script by asserting that a non-loopback connect fails, so the step proves its claim.
  - Optionally guard `Session.ws_connect`/`AsyncSession.ws_connect` as well, and say in `_netguard.py` that low-level `Curl` and `_socket.getaddrinfo` are left to the OS layer.

### Minors

**R3-03 · minor · `src/quantradar/data_hub/pit_store.py:296, 306, 349-369`: an ex-date correction that moves the date past the previous fetch applies both actions until the correcting fetch (residual of R2-05)**

- **What is wrong.**
  - A first-seen action is stamped "late" (known from the fetch) only when its ex-date lies inside an earlier fetch's coverage, and that coverage ends at the earlier fetch time T1.
  - When a vendor moves an ex-date from D ≤ T1 to D′ > T1, the new action is not late, so it is known from D′. The old action's tombstone is known only from T2, the correcting fetch.
  - For every `as_of` in [D′, T2), both actions are live. A fresh store would show only the new action; a store holding only what it had fetched by then, only the old one.
- **Repro** (`pit_corr.py`). A 2:1 split is listed at 2024-01-09 by a fetch at 01-09 12:00Z, then moved to 01-10 by a fetch at 01-11 12:00Z.
  - As of 01-09 13:00: live splits [01-09], raw/adjusted 2.0.
  - As of 01-10 12:00: live splits [01-09, 01-10], raw/adjusted **4.0**.
  - As of 01-11 13:00: live splits [01-10], raw/adjusted 2.0.
- **Fix.** Treat a tombstone and a first-seen action of the same symbol and type in one fetch as a single correction: stamp both at `fetched`, or back-date the tombstone to the new action's knowledge time. Add this case as a test.

**R3-04 · minor · `src/quantradar/data_hub/connectors/yahoo.py:90-92`: the Yahoo window is sliced by UTC date, so completed bars of listings east of UTC are not ingested**

- **What is wrong.**
  - `lo, hi = start.date(), end.date()` are UTC dates, but they are compared with local dates.
  - For a UTC+x listing, the bar of local date D ends before UTC midnight of D. It is skipped whenever `end` falls on UTC date D at or after (24 − x):00, even though it lies inside [start, end].
  - With `end = now`, the latest Tokyo bar is missing for 9 h every day, a Sydney bar for 10-11 h and a Berlin bar for 1 h. `get_bars(…, refresh=True)` returns stale data silently.
- **Repro** (`pit_r3.py`). A Europe/Berlin listing with `get_bars(end=2024-01-31 23:30Z, refresh=True)` returns bars ending 01-29 23:00Z and 01-30 23:00Z. The 01-31 bar ended at 23:00Z but is never stored.
- **Fix.** Slice with the predicate `get_bars` applies: `bar_start >= start` and `bar_end <= end`, computed with `local_day_bounds`. Alternatively, keep every row of the downloaded history.

**R3-05 · minor · `src/quantradar/data_hub/pit_store.py:313-314, 349-369, 371-386`: every refresh writes a coverage part file, and every ingest reads all of them**

- **What is wrong.**
  - `_record_coverage` writes one Parquet file per symbol per ingest, even when nothing changed.
  - `_covered_before` runs on every Yahoo ingest that has any action, because the full history is sent each time, and it queries all those files.
  - The number of files and the cost of each ingest grow linearly with the number of refreshes: a daily refresh of 500 symbols adds 500 files a day. Re-ingesting is idempotent for rows, not for the lake.
- **Repro** (`pit_r3.py`). After 5 identical refreshes, rows written are [10, 0, 0, 0, 0], and the lake holds 1 bars file, 1 actions file and 5 coverage files.
- **Fix.** Skip the write when the range is already covered, merging ranges per symbol and action, or keep one compacted coverage file per symbol.

**R3-06 · minor · `src/quantradar/core/bus.py:253-265, 280-288`: two holes in the new turn bookkeeping**

- **What is wrong.**
  - **A leaked pending count.** `sub.pending` goes up when `publish` builds the turn coroutine (line 285), but comes down only inside the coroutine's body (line 265). If the publisher is cancelled in the loop iteration in which it reached `gather`, the child task is cancelled before its first step, its body never runs, and `pending` stays up forever.
    - That event is neither delivered nor counted, contrary to lines 24-25.
    - Every later tick to a `"*"` subscriber is dropped (line 210), even when its queue is empty.
  - **Queue-jumping from handlers.** A publish from a handler uses `_offer_now` without checking `pending` (lines 280-281). It jumps ahead of a publish already waiting its turn, contrary to lines 4-6 and line 74.
- **Repro.**
  - `bus_r3.py`: a `"*"` subscriber with maxsize 1 is full, and a waiting KillSwitchEvent publish is cancelled in the same iteration. After draining, pending is 1, and delivered/dropped are 2/5 for 3 KillSwitchEvents plus 5 ticks. KillSwitchEvent 2 is unaccounted for, and every tick is dropped. The control run without the cancel delivers 8 of 8, with pending 0.
  - `bus_order.py`: publish order is 0, 1, 2, from-handler; delivery order is `['0', '1', 'from-handler', '2']`.
- **Fix.**
  - Create each turn task in `publish` itself and decrement `pending` in a done-callback, which runs even if the task never started. If the task was cancelled before delivering, count a drop there.
  - In a worker, if `pending` is not 0, count a drop instead of jumping ahead.

**R3-07 · minor · `.claude/hooks/_patterns.py:18, 27-35, 44-54` (used by guard_write and scan_secrets): the new allow rules let common secret formats through**

- **What is wrong.**
  - `_HEADER_NAME` (`^[A-Z][A-Za-z0-9]*(-[A-Za-z0-9]+)+$`) also matches:
    - any base64url token that starts with a capital letter and contains a dash but no underscore;
    - every upper-case UUID whose first hex digit is A-F.
  - `_SNAKE_NAME` matches word-list passphrases.
  - `_PLAIN_URL` matches webhook URLs whose path carries the secret.
  - Passwords that contain `(` are skipped too.
  - The private-key pattern misses `-----BEGIN PGP PRIVATE KEY BLOCK-----`. <!-- pragma: allowlist secret (quoted probe) -->
- **Repro** (`hooks_r3.py`, 2,000 samples per row through `find_credentials`):

  | Line written | Not flagged |
  |---|---|
  | `SECRET_KEY = "<token_urlsafe(24)>"` | 8.8% |
  | `API_TOKEN: <token_urlsafe(32)>` | 9.8% |
  | `API_KEY = "<upper-case uuid4>"` | 36.9% |
  | `API_KEY = "<token_hex(20)>"` | 0% |

  Each of these returns `[]`:
  - `API_KEY = "Gz4-pQ7wK2-xV9mR3nT8bL5yH1cJ6"` <!-- pragma: allowlist secret (quoted probe) -->
  - `password: correct_horse_battery_staple` <!-- pragma: allowlist secret (probe string quoted by the review) -->
  - `DB_PASSWORD="hunter2(super)secret!x"` <!-- pragma: allowlist secret (quoted probe) -->
  - `WEBHOOK_SECRET = "https://hooks.zapier.com/hooks/catch/1234567/abcdefg/"` <!-- pragma: allowlist secret (quoted probe) -->
  - a PGP private-key header
- **Fix.**
  - Accept a header name only when every dash-separated group is a capitalised word or all digits. `X-QuantRadar-Signature-256` still passes; random tokens and UUIDs do not.
  - Accept a snake-case name only below an entropy threshold.
  - Accept a plain URL only for `*_URL`/`*_ENDPOINT` names.
  - Add `PGP PRIVATE KEY BLOCK` to the private-key pattern.

**R3-08 · minor · `.claude/hooks/guard_bash.py:45, 510-511, 546-553, 561-568` and `.claude/hooks/_patterns.py:41`: guardrail self-protection is case-sensitive and path-only, and ordinary commands are still blocked (residual of R2-21)**

- **What is wrong.**
  - `GUARDRAIL_PATH` and `PROTECTED` are case-sensitive. On macOS (APFS) and Windows (NTFS), `.Claude/settings.json` and `tests/_NETGUARD.py` are the guardrail files themselves.
  - guard_write checks the path string, not the file it resolves to. A symlink made with `ln -s .cla?de c` (which guard_bash allows) makes `c/settings.json` writable.
  - False positives:
    - `_read_only` admits only a fixed reader list, so ruff, mypy and `sed -n` on a hook are blocked.
    - The secret-path scan runs on every word, commit messages included.
    - The `ps` rule treats any letters-only option value containing `e` as BSD `e`.
- **Repro** (`hooks_r3.py`):
  - **Allowed:**
    - Write to `.Claude/settings.json`, `.CLAUDE/hooks/guard_bash.py`, `tests/_NETGUARD.py` and `c/settings.json`.
    - `sed -i … .CLAUDE/hooks/guard_bash.py` and `cp /tmp/x tests/_NetGuard.py`.
  - **Blocked:**
    - `uv run ruff check .claude/hooks scripts`, `uv run mypy .claude/hooks`, `sed -n '1,40p' .claude/hooks/guard_bash.py`
    - `git commit -m 'chore: keep secrets out of .env'`, `grep -rn '\.env' src/`
    - `ps -o pid,etime -C pytest`, `ps -u postgres`
- **Fix.**
  - Compare guardrail paths case-insensitively, after `os.path.realpath`, in both hooks.
  - Treat linters, type checkers, and `sed`/`awk` without `-i` as read-only.
  - Run the secret-path scan on `_rule_words`.
  - Apply the `ps` rule only to the first non-option argument.

**R3-09 · minor · `src/quantradar/core/logging.py:27-45`: the new redaction patterns over-mask ordinary log text and still miss exchange headers**

- **What is wrong.**
  - `auth`, `signature` or `secret` followed by `:` or `=` masks whatever token comes next. A JSON object value is cut in the middle.
  - The environment-name rule treats `_KEY_` anywhere in a name as secret. Git's `GIT_CONFIG_KEY_<n>` variables, which hold config key names, are masked in every line.
  - The `(?<![A-Za-z0-9_-])` lookbehind skips dash-prefixed header names. These are masked only when the same value also sits in a secret-named environment variable:
    - `X-MBX-APIKEY`, `OK-ACCESS-KEY`, `OK-ACCESS-PASSPHRASE`, `KC-API-KEY`, `KC-API-SECRET`;
    - camelCase `apiSecret`.
- **Repro** (`cfg_r3.py`):
  - **Over-masked:**
    - `auth: ok` → `auth: [REDACTED]`
    - `signature: verified for order 42` → `signature: [REDACTED] for order 42`
    - `secret: rotated 2 keys` → `secret: [REDACTED] 2 keys`
    - `{"auth": {"type": "oauth", …}}` → `{"auth": [REDACTED]"type": …`
    - with `GIT_CONFIG_KEY_0=http.sslCAInfo`, "loaded http.sslCAInfo and credential.helper" is masked twice
  - **Printed verbatim:** `{'OK-ACCESS-PASSPHRASE': 'hunter2hunter2', …}`, `{'KC-API-KEY': …}` and `headers={'X-MBX-APIKEY': …}`.
- **Fix.**
  - Mask a value only when it looks like a credential: at least 8 characters, not a common word, not starting with `{`.
  - Anchor the environment-name rule at the end of the name, and skip `GIT_CONFIG_KEY_\d+`.
  - Allow a `-` before the name in the header pattern, and add `apikey`, `access-key`, `passphrase` and `api-secret`.

**R3-10 · minor · `.github/workflows/ci.yml:13, 17-22`: the 3.13 matrix leg runs on Python 3.12**

- **What is wrong.** `uv sync --python ${{ matrix.python }}` builds a 3.13 venv. The next `uv run` follows `.python-version` (3.12): it deletes that venv and creates a new one without `--extra all`. The 3.13 leg therefore tests 3.12, with fewer packages.
- **Repro** (`/tmp/qr_review3/pyver`, offline). With `.python-version` 3.12, `uv sync --python 3.13` gives a 3.13.18 venv. `uv run python` then prints "Removed virtual environment … Creating virtual environment" and reports 3.12.3.
- **Fix.** Set `UV_PYTHON: ${{ matrix.python }}` at job level, and pass `--no-sync` to the `uv run` calls after the install step.

### Nits

**R3-11 · nit · `src/quantradar/data_hub/connectors/yahoo.py:10-14, 58, 89`: actions and coverage are stored before the bars are validated**

- **What is wrong.**
  - `fetch_bars` calls `_store_actions`, with coverage, before `ingest_bars` validates the window. If one inconsistent vendor row fails the symbol, its actions and coverage record stay stored. The facts are correct, but the module docstring says nothing is stored for a failed symbol.
  - `warnings.catch_warnings()` (line 58) changes process-global state and is not thread-safe.
- **Repro** (`pit_r3.py`). One row with Low > Close raises IngestError "inconsistent OHLC". Afterwards the lake has 0 bars files, 1 actions file (2 actions visible) and 1 coverage file.
- **Fix.** Validate the bar frame before storing actions, or update the docstring. Set `yfinance.config.debug.hide_exceptions = False` once, instead of filtering warnings on every call.

**R3-12 · nit · `tests/test_import_contracts.py:56-65`: the broker check sees static imports only**

- **What is wrong.** grimp and import-linter both miss two ways an app module can reach a broker:
  - `importlib.import_module("quantradar.execution.brokers." + name)`;
  - attribute access such as `quantradar.execution.brokers` after `import quantradar.execution`.
- **Repro.** A probe module in a copy of `src` returns `[]`.
- **Fix.** Add a text scan that fails on the string `execution.brokers` outside `execution/oms.py` and `execution/brokers/`.

## Gates

All gates ran as `export UV_SYSTEM_CERTS=1; unset UV_NATIVE_TLS;` followed by `uv run --offline …`, between 00:25 and 00:28 UTC.

| Gate | Result |
|---|---|
| `pytest -q` | 492 passed in 36.6 s. This includes Phase 3 tests that another agent added. |
| `ruff check .` | 2 E501 errors, both in `src/quantradar/quant/audit/lookahead.py` (Phase 3, out of scope). The Phase 1 scope (`core`, `data_hub`, their tests, `tests/test_*.py`, `_netguard.py`, `conftest.py`, `.claude`, `scripts`) passes all checks. |
| `ruff format --check .` | 2 files would be reformatted: `src/quantradar/quant/audit/{cv,lookahead}.py` (Phase 3). The Phase 1 scope has 53 files, all already formatted. |
| `mypy src` | 3 errors, all in `src/quantradar/quant/audit/lookahead.py` (Phase 3). `mypy src/quantradar/core src/quantradar/data_hub` succeeds, with no issues in 26 files. |
| `lint-imports` | 4 kept, 0 broken. |
| `scan_secrets.py --all` | 265 files scanned, clean. |
| `quantradar.core.events --check-schemas schemas/` | Schemas match the models. |
| `python3 -I .agent/validate_ledger.py` | OK: 71 tasks, 18 passing. |

The verdict is CHANGES because two majors remain: R3-01 (residual of R2-02) and R3-02 (residual of R2-04).

VERDICT: CHANGES
