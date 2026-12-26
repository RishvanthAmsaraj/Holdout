# Phase 1 cold review, round 2

## Scope

- **Covered.** SPEC §4.1-4.6 and §4.11, applied to the Phase 1 tree:
  - `src/quantradar/core`, `src/quantradar/data_hub`;
  - `tests/core`, `tests/data_hub`, `tests/test_*.py`, `tests/conftest.py`, `tests/_netguard.py`;
  - `.claude/`, `scripts/`;
  - `pyproject.toml` (import-linter contracts) and `.github/workflows/ci.yml`.
- **Out of scope.** `src/quantradar/radar/`, `src/quantradar/app/` and their tests (Phase 2 work in progress).
- **Round 1.** Archived at `.agent/reviews/phase1-round1.md`. Every finding was re-run, or replaced by a new probe where the API changed.
- **Timing.** Tree reviewed 2026-11-30 03:15-11:30 UTC, with a pause from about 03:20 to 11:05.
- **Concurrent edits.** Another agent edited four in-scope files during the review:
  - `pyproject.toml` at 11:15, adding `anyio_mode` only. The contracts are unchanged.
  - `scripts/scan_secrets.py`, `tests/test_claude_hooks.py` and `tests/test_repo_hygiene.py` at 11:24: an allowlist marker and a legacy-import regex.

  I re-read all four and re-ran every gate at 11:29. No other in-scope file changed after 03:14.
- **How the probes ran.**
  - Probes live in `/tmp/qr_review2/`. Round-1 probes in `/tmp/qr_review/` were re-run or adapted.
  - No repository file except this one was modified.
  - No network was used. HTTP was faked with `httpx.MockTransport` and fake tickers and exchanges. The libcurl probe used a loopback server only.
  - `ALLOW_LIVE_TRADING` was never set, and no `.env` file was read or written. Hook bypasses were proven by running the hook on the command text, plus `echo` with harmless names.

## Round-1 findings

| ID | R1 severity | Status | Evidence (probe → observed) |
|---|---|---|---|
| R1-01 | blocker | FIXED | `pit_r2.py`: a 2024-06-11 bar is known at Tokyo 2024-06-11 15:00Z, Berlin 22:00Z, Sydney 14:00Z, UTC 2024-06-12 00:00Z and NY 2024-06-12 04:00Z. Each is the local midnight after the session. |
| R1-02 | blocker | FIXED | `pit_r2.py`: re-ingest with prices /10. At as_of = last close + 1 h, 30 runs give 1 distinct answer, equal to the originals. Revision 1 carries the fetch time. A conflicting row with the same version raises PointInTimeError (`test_pit_ingest.py`). Remaining race: R2-12. |
| R1-03 | major | FIXED | `pit_r2.py`: 3× `ingest_actions` plus a duplicate `write_actions` leave 1 action. Split-adjusted close[0] is 50.0319 every time (raw 100.0639). New design gap: R2-05. |
| R1-04 | major | PARTIALLY FIXED | Success path is correct. `pit_r2.py`: RAW as of 2024-01-05 = [10.5, 11.5, 12.5]. `pit_new.py` N3: 3 splits (one after the window) plus 3 dividends round-trip exactly, and total return matches the textbook factors. A failed split-history fetch silently brings the leak back: **R2-01**. |
| R1-05 | major | FIXED | `pit_r2.py`: `BTC/USDT`, `^GSPC`, `ES=F`, `BTC_USDT`, `.hidden`, `a~b` and `ÄÖÜ` each write 3 rows and read 3 back with the exact symbol. CCXT `BTC/USD`: ingest 3 → get_bars 3. |
| R1-06 | major | FIXED | `adjustment="raw"`/`"splits"`/`"total_return"` → close[0] 100.0639 / 50.0319 / 50.0319. |
| R1-07 | major | FIXED | Fetched at 02:42Z, only the bars ending 01:00Z and 02:00Z are stored. A future knowledge_ts in `write_bars` raises PointInTimeError. Short bars written directly: R2-11. |
| R1-08 | major | FIXED | `cfg_misc_r2.py`, with the variable unset: YAML `allow_live_trading: true`, YAML `ALLOW_LIVE_TRADING: true` and plain `mode: LIVE` are all refused, and so are overrides. "Exactly `true`" is covered by `tests/core/test_config.py`, which passes. Mutation path: R2-19. |
| R1-09 | major | FIXED | An env typo, a YAML typo, a bad value and malformed JSON never put the secret in the error. After an httpx call, a log line and a logged exception, neither the Telegram token nor the Slack secret appears in the log output. Pattern gaps: R2-20. |
| R1-10 | major | PARTIALLY FIXED | All 18 round-1 commands now exit 2 (`hooks_r2.py`), and malformed input exits 2. Brace expansion, nested shells, command substitution, wrappers and interpreters still get through: **R2-02**. |
| R1-11 | major | FIXED | All 11 round-1 cases are blocked by guard_write. NotebookEdit is in the matcher. The scanner decodes with `errors="replace"`, scans `legacy/` and flags `prod.env` (tests pass). False positives: R2-21. |
| R1-12 | major | PARTIALLY FIXED | The guard is installed at `pytest_configure`, so session- and module-scoped fixtures are blocked. UDP and every resolver are patched, `testserver` is blocked, proxies are removed and Python subprocesses are guarded (tests pass). Still not covered: C-level clients (yfinance's curl_cffi), `_socket`, non-Python subprocesses and `-I`/`-E`/`-S` subprocesses. CI has no OS-level block: **R2-04**. |
| R1-13 | major | FIXED | `audit_r2.py`: REPLACE of seq 1 → "audit_log only accepts the next record of the chain". A JSONL `type` edit, and a `ts` edit with the hash recomputed, both give verify ok=False. Remaining edge: R2-16. |
| R1-14 | major | FIXED | A child process `os._exit`s after the DB commit and before the JSONL write. On the next open the vault writes `audit.recovered` and verify is ok. A torn tail is truncated and verify is ok. Large-record variant: R2-14. |
| R1-15 | major | FIXED | `bus3.py`: close() during a blocked publish lost 0/50. `bus_r2.py`: unsubscribe during a blocked publish → delivered 2, dropped 1, queue empty. Accounting holes: R2-18. |
| R1-16 | major | FIXED | `bus_r2.py`, block_timeout 0.3 s: the fast subscriber gets 50/50 in 0.30 s, and the slow one is marked unhealthy with 47 dropped. A handler re-publishing into its own full queue does not deadlock. `"*"` drops the oldest TickEvent. Global-lock throttling: R2-17. |
| R1-17 | major | PARTIALLY FIXED | New modules in app/radar/quant/`execution.*` break the contract (`tests/test_import_contracts.py` passes). On a copy, `import quantradar.execution.brokers` in `quantradar/execution/__init__.py`, a new `quantradar/autotrader.py` or `quantradar/__main__.py` → "Only the OMS imports broker adapters KEPT" (4 kept, 0 broken): **R2-03**. |
| R1-18 | minor | FIXED | Naive timestamps → ValueError "timezone-naive". NaT → ValueError. An action known before it is announced → PointInTimeError. |
| R1-19 | minor | PARTIALLY FIXED | `start` no longer matters: bar 12 total return is 97.433583 for either start. A revision that moves bar_start out of the window no longer brings rev 0 back. The ex-date is the local session start. Total return still depends on `end`: 97.433583 vs 97.411735: R2-06. |
| R1-20 | minor | FIXED | Published 09:00, updated 15:00, fetched 16:00 → knowledge_ts 15:00Z. |
| R1-21 | minor | FIXED | `accepted_at` 21:30 ET → 2026-01-11 02:30Z. Without it → end of filing day ET, 05:00Z. |
| R1-22 | minor | FIXED | A leftover `part-*.parquet.tmp` is ignored by reads. Two processes migrating → `('ok', [1])`, `('ok', [])`. A CASE…END trigger is split correctly. `synchronous="FULL"` is available. Nits: R2-22. |
| R1-23 | minor | FIXED | Instant tick handler: 1000/1000 delivered. DROP_OLDEST on RiskDecisionEvent is refused. Concurrent publishers arrive in call order at both subscribers. The errors deque is capped at 100 (error_count 300). Stats keep unsubscribed subscriptions. |
| R1-24 | minor | FIXED | NaN/inf → "NaN"/"Infinity". Mixed key types and a lone surrogate append and verify. 4 processes × 150 appends: verify ok, 0 ts inversions. Key-collision nit: R2-16. |
| R1-25 | minor | FIXED | `env.example` exported verbatim loads, and empty secrets are None. `QUANTRADAR_DATA_DIR=/data` is honoured. Unprefixed alias: R2-19. |
| R1-26 | minor | FIXED | MarketBarEvent rejects close=NaN and negative or infinite prices. `acquire(2)` on a 1-token bucket raises ValueError. ULIDs keep increasing across a 5 s clock step back. |

## New findings

### Blocker

**R2-01 · blocker · `src/quantradar/data_hub/connectors/yahoo.py:48-57` (`_all_splits`) and `:65`: a failed split-history fetch silently stores split-adjusted prices as raw, so R1-04's look-ahead returns, permanently**
- **What is wrong.** `_all_splits` swallows every exception from `ticker.splits` and falls back to the window's own "Stock Splits" column. Splits after the window's end then never enter the multipliers. Yahoo's split-adjusted OHLC is stored as raw with `knowledge_ts = bar_end`, with no error and no log line.
- **How yfinance gets there.** In yfinance 1.7.0, `ticker.splits` is a second request: `history(period="max")` via `_get_history_cache` (`scrapers/history.py:645-651`). It can fail in two ways:
  - **HTTP 429.** `YFRateLimitError` is re-raised (`history.py:297`), and `except Exception` catches it. This is the most likely failure, because the second request follows the windowed one immediately.
  - **Any other failure.** yfinance hides it by default (`config.py:34`, `hide_exceptions = True`). `history()` returns `empty_df()` (`history.py:375`) before `self._splits` is reassigned (`history.py:444-446`). The cache therefore hands back the windowed call's splits.
- **Why it is permanent.** The next successful refresh sees "changed" rows and writes revision 1 with `knowledge_ts` = the refresh time. Every historical `as_of` before that refresh still gets revision 0, the future-split prices. Walk-forward backtests query exactly those `as_of` values.
- **Repro** (`/tmp/qr_review2/pit_new.py` N1). Window January 2024, a 4:1 split in 2025, and `ticker.splits` raising "Too Many Requests":
  - `ingest` returns 3. RAW as of 2024-02-01 is `[2.5, 2.6, 2.7]`; the true raw is `[10.0, 10.4, 10.8]`.
  - A successful refresh dated 2026-01-05 writes 3 revised rows. RAW as of 2024-02-01 is still `[2.5, 2.6, 2.7]`.
- **Fix.**
  - Never fall back. If the full split history can't be obtained, fail that symbol (raise and record the missing data) instead of storing it.
  - Fetch the history with exceptions surfaced: `yf.config.debug.hide_exceptions = False` around the call, or call `history(period="max", actions=True)` directly and check the result.
  - Treat an empty result from a failed call as an error, not as "no splits".
  - Assert that every split in the window appears in the full list.
  - Add tests where `splits` raises, and where it returns only the window's splits.

### Majors

**R2-02 · major · `.claude/hooks/guard_bash.py:25-44, 49-66, 80-110, 129-131`: the Bash guard is still bypassed by expansion, nested shells, wrappers and interpreters (residual of R1-10)**
- **What is wrong.**
  - `shlex` removes one level of quoting. Bash then still performs brace expansion, command and parameter substitution, and re-parses `bash -c` and `eval` strings. Only the trade and kill-switch rules look for `$` or backticks.
  - The environment-dump check looks only at the first program word.
  - The whole-tree test recognises only `.`, `./`, `*`, `..`, `~` and `/`.
  - The dotfile shortcut on line 86 ("shell globs only match dotfiles…") does not hold for `find -name`.
  - The settings.json deny rules match the raw prefix, so they miss these commands too.
- **Repro** (`/tmp/qr_review2/hooks_r2.py`; the hook is fed JSON on stdin as Claude Code does). Every command below exits 0:
  - **Live trading and kill switch:**
    - `quantradar trade {live,} --{confirm-live,}`, which bash expands to `quantradar trade live --confirm-live --`
    - `quantradar kill-switch {clear,} --operator x --reason y`
    - `bash -c 'quantradar trade l""ive --confirm-l""ive'`
    - `eval 'quantradar kill-switch cl""ear --operator x --reason y'`
    - `export ALLOW_{LIVE,}_TRADING=true`
    - `A=ALLOW_; B=LIVE_TRADING; export "$A$B=true"`
  - **Network guard:** `export QR_ALLOW_{NETWORK,}=1; uv run pytest -m network`.
  - **Secrets:**
    - `cat .e{n,}v` and `cat "$(echo .env)"`
    - `python3 -c "print(open('.env').read())"`
    - `find . -name '*env' -exec cat {} +`
    - `cp -a . /tmp/copy`
    - `tar czf /tmp/a.tgz "$PWD"`, or with the absolute repo path
    - `grep -r API_KEY ../quantradar`
  - **Environment:**
    - `env -u HOME`, `timeout 5 printenv`, `command env`, `exec env`
    - `ps eww -p $$`
    - `cat /proc/self/./environ`, `cat /proc//self/environ`, `cat /proc/self/task/*/environ`
    - `awk 'BEGIN{for(k in ENVIRON) print k"="ENVIRON[k]}'`
    - `python3 -c 'import os; e = os.environ; print(e)'`
  - **Semantics checked with harmless names.**
    - `bash -c 'echo quantradar trade {live,} --{confirm-live,}'` prints `quantradar trade live --confirm-live --`.
    - `export QRV_{XX,}_YY=1` sets `QRV_XX_YY`.
    - `find . -name '*env'` matches the dotfile `.zzenv`.
    - `ps eww` printed 236 `NAME=value` tokens.
- **Fix.**
  - Fail closed when a brace expression (`{…,…}`), `$`, a backtick or `$(` appears in a command that mentions trade/kill-switch, `ALLOW_`, `QR_ALLOW`, `.e`/`env`, `secrets` or `environ`.
  - Strip wrapper words before picking the program, and re-check what follows them: `command`, `exec`, `timeout N`, `nice`, `nohup`, `time`, `stdbuf`, `sudo`, `xargs`, `env VAR=…`.
  - Recursively check the argument of `bash`/`sh`/`zsh -c` and `eval`.
  - Add text rules for `\.env\b`, `secrets/` and `environ`/`ENVIRON`/`%ENV`/`process.env` inside interpreter one-liners (`python -c`, `perl -e`, `node -e`, `ruby -e`, `awk`).
  - Treat `env -u`/`-i` with no command as a dump, and block `ps e…`.
  - Treat `cp -a`/`--archive` as recursive.
  - Treat absolute paths, `$PWD` and `..`-relative paths that resolve to the project root as the whole tree.
  - Add every command above as a negative test.

**R2-03 · major · `pyproject.toml:164-180`: the broker contract still fails open (residual of R1-17)**
- **What is wrong.** The sources are the five planes plus `quantradar.execution.*`. The wildcard does not match the `quantradar.execution` package itself, and nothing covers modules directly under `quantradar`.
- **Repro** (copy of `src/` plus pyproject in `/tmp/qr_review2/il`, `lint-imports --no-cache`). Each of these leaves "Only the OMS imports broker adapters KEPT" and all 4 contracts kept:
  - `import quantradar.execution.brokers` in `quantradar/execution/__init__.py`;
  - the same import in a new `quantradar/autotrader.py`;
  - the same import in a new `quantradar/__main__.py`.

  Re-exporting from `execution/__init__.py` and adding a `__main__.py` are both common patterns. Rewriting the contract with `source_modules = ["quantradar"]` also keeps the probe module (tested).
- **Fix.** Add a fail-closed grimp test to `tests/test_import_contracts.py`:
  - Collect the direct importers of `quantradar.execution.brokers` and of all its descendants.
  - Assert that each one is `quantradar.execution.oms`, a module inside it, or a module inside brokers.

  On the probe tree this test reports `['quantradar.autotrader', 'quantradar.execution']`. Keep the three probes above as cases.

**R2-04 · major · `tests/_netguard.py:92-100`, `tests/conftest.py:46-55`, `.github/workflows/ci.yml:31-34`: the offline guard cannot see C-level networking, and CI has no OS-level block (residual of R1-12)**
- **What is wrong.** The guard patches Python's `socket` module only. These paths bypass it:
  - yfinance 1.7.0 uses curl_cffi (libcurl) by default (`yfinance/_http.py:23`). libcurl's sockets and DNS never touch Python's socket module.
  - Any other C client (DuckDB httpfs, pyarrow filesystems).
  - `_socket.socket`.
  - Non-Python subprocesses.
  - Python subprocesses started with `-I`/`-E`/`-S` or a custom `env=`.

  `ci.yml` still says "Offline by construction" and runs pytest on a runner with network. A test that forgets to fake `YahooConnector._ticker` would download real data and pass.
- **Repro** (`/tmp/qr_review2/netguard_curl.py`, loopback only, with the guard installed and `is_loopback` forced to False):
  - `socket.create_connection(("127.0.0.1", port))` → OfflineError.
  - urllib → OfflineError.
  - `curl_cffi.requests.get(f"http://127.0.0.1:{port}/")` → status 200. The guard never saw the connection.
- **Fix.**
  - Block the network at the OS level in CI: run `unshare -rn uv run pytest`, or run the test step in a `--network none` container.
  - Keep the socket guard as the in-process layer.
  - Optionally, make `curl_cffi.requests.Session.request` raise at `pytest_configure`, and patch `_socket.socket`.

**R2-05 · major · `src/quantradar/data_hub/pit_store.py:214-235, 287-297`: corporate-action corrections and removals cannot be expressed, so a corrected ex-date doubles the adjustment**
- **What is wrong.**
  - Actions are versioned by `(symbol, action, ex_date)`. When a vendor corrects an ex-date (D → D+1), the store sees a new, independent action.
  - That new action is "first seen", so it is also stamped as known from its ex-date rather than from when it was fetched.
  - When a vendor removes a bogus split, the store never learns of it.
  - All of these stay known forever, and `_adjust` applies all of them. Yahoo's split data is noisy enough that yfinance ships dedicated split-repair code.
  - Bars whose timestamp a vendor corrects have the same problem.
- **Repro** (`pit_new.py` N4). A 2:1 split is ingested with ex-date D (fetched 2024-02-01), then the same split with ex-date D+1 (fetched 2024-03-01). As of FAR, `get_actions` returns 2 actions, and bar 0's raw/adjusted ratio is 4.0. One 2:1 split should give 2.0.
- **Fix.**
  - Treat each fetch as authoritative for its window. Any stored action for that symbol whose ex-date is inside the fetched range but which is missing from the new fetch gets a tombstone revision (a `deleted` flag, or `ratio = 1` / `amount = 0`) with `knowledge_ts = fetched_at`.
  - Make `get_actions` drop tombstoned keys.
  - Add tests for a date correction and for a removal.

### Minors

**R2-06 · minor · `pit_store.py:257-275, 316-319`: total return still depends on `end` (residual of R1-19)**
- The SQL keeps only `bar_end <= end`. For a dividend with `end < ex_date <= as_of`, the "previous close" is the last bar of the truncated window, not the bar before the ex-date.
- **Repro.** Bar 12, as of FAR: 97.433583 with end=FAR or end=bar 14; 97.411735 with end=bar 12 + 1 h.
- **Fix.** For TOTAL_RETURN, read bars up to `as_of` (or look up each dividend's previous close), and apply `end` after adjustment, as is already done for `start`.

**R2-07 · minor · `pit_store.py:42, 153-180`: two venues for one symbol overwrite each other as "revisions"**
- The bar key has no `source`. CCXT uses unified symbols, so kraken and binance both write `BTC/USDT`.
- **Repro** (N5). Refreshes from kraken, binance, kraken, binance each write 3 rows. get_bars returns kraken rev 0 as of 01-01 05:00, binance rev 1 as of 01-02 01:30, and binance rev 3 as of FAR: a venue mix that depends on `as_of`.
- **Fix.** Qualify the symbol with its venue (`kraken:BTC/USDT`), or add `source` to the key and to the `get_bars` filter.

**R2-08 · minor · `yahoo.py:65, 75-106`: splits outside the fetched window are used to un-adjust but never stored as actions**
- Split-adjusted reads across separately ingested windows therefore miss those splits.
- **Repro** (N7). Ingest January 2024 and January 2026, with a 4:1 split in 2025. SPLITS closes are `[10.0, 10.4, 10.8, 11.0]` and 0 actions are stored. The 2024 closes should be 2.5…
- **Fix.** Also ingest every split in the full list whose ex-date ≤ `fetched_at`.

**R2-09 · minor · `connectors/base.py:71-80`, `pit_store.py:90-91, 205-206`: one bad row aborts the whole multi-symbol ingest**
- For daily data, yfinance appends out-of-range events as rows of NaN prices (`utils.py:828-835`). A future-dated dividend in such a row makes `ingest_actions` raise PointInTimeError. A NaN volume raises ValueError.
- In both cases nothing is stored for that symbol, and later symbols are never fetched.
- **Repro** (N2, N6):
  - `ingest(["AAA","BBB"])` → PointInTimeError, 0 rows for both.
  - `ingest(["BAD","GOOD"])` → ValueError, 0 rows for GOOD.
- **Fix.** Drop actions with ex-date > `fetched_at`, as forming candles already are. Isolate failures per symbol and record missing data for the symbol that failed.

**R2-10 · minor · `pit_store.py:62-63`: the revision tolerance is tighter than vendor precision**
- `rtol=1e-9` is below what Yahoo serves: its prices are float32-rounded (e.g. 189.97999572753906).
- After any split whose ratio is not a power of two, un-adjusting Yahoo's re-rounded history differs from the stored raw by about 6e-8, so most pre-split rows are rewritten as a new revision.
- **Computed.** 3:1 split → 4 of 6 rows rewritten; 10:1 → 5 of 6; 2:1 → 0 of 6.
- **Fix.** Use `rtol≈1e-6` for vendor ingest comparisons.

**R2-11 · minor · `pit_store.py:43, 104-106`: the 5-minute future skew admits forming short bars**
- `MAX_FUTURE_SKEW` (5 minutes) is longer than a 1m or 5m bar, so `write_bars` stores a still-forming 1m candle as final. `ingest_bars` is unaffected.
- **Repro** (`pit_small.py`). At 12:00:30, a 1m bar ending 12:01 → 1 row stored.
- **Fix.** Cap the skew at a few seconds, or require `bar_end <= now`.

**R2-12 · minor · `pit_store.py:129-151`: the conflict check is not atomic across writers**
- **Repro** (`pit_small.py`, two processes synchronised after `_stored_bars`). Two conflicting rev-0 rows → `('ok', 1), ('ok', 1)`. Two files are stored, and reads return 200.0, from the latest filename.
- **Fix.** Hold an inter-process lock (fcntl, as the audit vault does) around check-and-write.

**R2-13 · minor · `connectors/base.py:76-77`: revisions are stamped with the time before the request**
- `fetched_at` is read before the request, so a changed row is stamped as known up to the request's duration too early. For Yahoo that is two requests, one of them the full-history download.
- **Fix.** Use the pre-request time for the forming-candle filter, and the post-response time for revisions.

**R2-14 · minor · `src/quantradar/core/audit.py:229-253`: tail recovery reads only the last 64 KiB**
- If the last record's line is longer than 64 KiB, the tail cannot be parsed (returns -1), so a crash between DB commit and JSONL write is never repaired.
- A torn line longer than 64 KiB is cut in the wrong place, and the whole chain is appended again.
- **Repro** (`audit_new.py`):
  - N-A1: a 70 KB record, then a crash after commit → verify ok=False, "jsonl has 3 records, db has 4", permanently.
  - N-A2: a torn 100 KB line → "line 2 is not valid JSON", 4 lines against 3 records.
- **Fix.** Scan backwards in blocks until a newline is found, or store the last record's byte offset in the DB.

**R2-15 · minor · `audit.py:289-327`: verify() reports tampering while a writer is active**
- `verify()` reads the DB, then the JSONL, without the writer lock.
- **Repro** (N-A3). 24 of 100 runs report "jsonl has 144 records, db has 143". When quiescent, verify is ok.
- **Fix.** Hold `_file_lock` during verify, or compare only the JSONL lines up to the DB head that was read.

**R2-16 · minor · `audit.py:44-63, 183, 72-99`: a plain SQLite client can still delete rows**
- `recursive_triggers` is a per-connection setting. A client that does not enable it can delete a row with `INSERT OR REPLACE` that collides on the UNIQUE `hash` column (next seq, correct prev_hash, an old row's hash).
- **Repro.** Rows became [1, 3, 4, 5]. verify detects it (gap plus hash mismatch), so the log is still tamper-evident, but "append-only" is not absolute.
- **Fix.** Add `OR EXISTS (SELECT 1 FROM audit_log WHERE hash = NEW.hash)` to the chain trigger.
- **Nits in `_normalise`.** `{1:'a','1':'b'}` becomes `{"1":"b"}`, so one key is silently lost, and `nan` and `"NaN"` hash identically.

**R2-17 · minor · `src/quantradar/core/bus.py:237-246`: one slow subscriber throttles every publisher, ticks included**
- The single publish lock is held while a publisher waits for a full BLOCK queue. This contradicts lines 8-9 ("a stuck observer can never stall the tick feed").
- Concurrent publishers can each wait a further `block_timeout_s` behind the lock.
- **Repro** (`bus_new.py`):
  - N1: while a KillSwitchEvent observer is full, a TickEvent publish took 0.99 s (block_timeout 1.0).
  - N7: a slow but live observer paces the whole bus: 45 KillSwitchEvent+tick pairs in 2 s, matching its 50 ms handler.
- **Fix.** Serialise per subscription (a per-subscription sequence or lock), or let telemetry publishes skip the lock, since they never block.

**R2-18 · minor · `bus.py:103-122, 161, 232-236, 266-279`: accounting and policy holes**
- If `close()` times out, workers are cancelled mid-handler, and that event is neither delivered nor counted as dropped. N2: 3 published, 0 delivered, 2 dropped, 1 uncounted.
- A blocked publish that is cancelled is not counted (N3).
- An explicit `policy=BLOCK` on `TickEvent` is accepted, so ticks block. N4: 4 publishes took 0.50 s.
- Tasks spawned by a handler inherit `_IN_WORKER`, so they never wait and skip the ordering lock. N6: 2 of 3 dropped at once, with block_timeout 1 s.
- **Fix.**
  - Count the in-handler event, and a cancelled wait, as dropped.
  - Refuse BLOCK for telemetry topics.
  - Key "in worker" on the current task, not on a context variable that copies into child tasks.

**R2-19 · minor · `src/quantradar/core/config.py:28-29, 162-184`: two config gaps**
- **Mutable settings.** Settings are mutable and validated only at construction. `settings.execution.mode = ExecutionMode.LIVE` after `load_settings()`, or `model_copy(update=…)`, gives LIVE with no opt-in (`cfg_misc_r2.py`).
  - Use `frozen=True` (or `validate_assignment=True`) on `_Section` and `Settings`.
  - The future mode gate must call `live_trading_opted_in()` at order time.
- **Unprefixed alias.** The alias `"data_dir"` lets an unrelated, unprefixed `DATA_DIR` variable move all data: `DATA_DIR=/somewhere/else` → `data_dir=/somewhere/else`. Drop that alias, or keep it for YAML only.

**R2-20 · minor · `src/quantradar/core/logging.py:23-30`: redaction patterns miss common shapes**
- Missed: header dicts (`{'x-api-key': …}`, `{'Authorization': 'Bearer …'}`) and query keys such as `client_secret=`. All three appeared verbatim in the log output.
- Configured SecretStr values are masked by value, because the CLI passes `secret_values(settings)`. The planned `ALPACA_LIVE_*`/`CCXT_LIVE_*` variables are not Settings fields, so nothing masks them.
- **Fix.** Allow quotes around header names, add `client_secret|password|auth`, and register broker credentials with the filter.

**R2-21 · minor · guard hooks and scanner: false positives, and guardrails that do not protect themselves**
- **guard_bash blocks ordinary work:**
  - `rg -n SecretStr` and `rg -n get_secret_value`;
  - `git grep -n api_key` (git grep sees only tracked files, and rg skips hidden and ignored files by default);
  - `grep -rn 'Tokenizer' .` and `grep -rn ALLOW_LIVE_TRADING src/`;
  - a `git commit -m` that mentions ALLOW_LIVE_TRADING, and `git log --grep 'trade live'`;
  - `declare -A seen`, `printenv HOME`, `tar czf ../site.tgz -C build .`.
- **guard_write blocks ordinary code and files:**
  - `TOKEN_URL = "https://oauth2.googleapis.com/token"`;
  - `SECRET_ENV_VAR = "QR_RADAR__SINKS__WEBHOOK_SECRET"`;
  - `credential_source = "environment_variable"`;
  - `alpaca_secret_key_file: /run/secrets/alpaca_key`;
  - `secret_header = "X-QuantRadar-Signature-256"`;
  - every `*.pem` file, even a CA certificate.
- **The guardrails are not protected:**
  - Write/Edit of `.claude/settings.json`, `.claude/hooks/guard_bash.py` and `tests/_netguard.py` is allowed.
  - So are `sed -i … .claude/hooks/guard_bash.py` and `rm .claude/settings.json`.
- **The new allowlist marker is too broad.** `pragma: allowlist secret` (`scripts/scan_secrets.py:35, 60`) exempts any line in any file. Content written through Bash, which guard_write never sees, can therefore hide from the CI scan.
- **Fix.**
  - Allow `rg` without `--hidden`/`-u`/`--no-ignore`, and `git grep` without `--untracked`/`--no-index`.
  - Don't treat `declare -A/-i/-r NAME` or `printenv NAME` as dumps.
  - Exempt the message text of `git commit -m` and `--grep`.
  - In guard_write, skip quoted all-caps environment-variable names and URLs with no credential part. Allow `*.pem` files that hold only certificates.
  - Block writes to `.claude/**` and `tests/_netguard.py`.
  - Honour the allowlist marker only under `tests/`.

**R2-22 · minor · storage nits**
- `_split_sql` keeps two statements on one line together, and `execute` then raises "You can only execute one statement at a time" (`src/quantradar/core/storage/sqlite.py:115-129`). The failure is loud.
- If `BEGIN IMMEDIATE` itself fails, `except BaseException: conn.execute("ROLLBACK")` hides the original error (`sqlite.py:106-108`; also `audit.py:210-212`).
- Lake part files are not fsynced before `os.replace` (`src/quantradar/core/storage/lake.py:84-85`). After a power loss a renamed file can be empty, and an empty file breaks reads of the whole dataset.

## Notes (not findings)
- **First-seen history.** First-seen history is stamped as known at its close (SPEC §4.3). So a bar that a vendor backfills late shows up for past `as_of` values when the same backtest is run again later. That is by design, but exact replay would need an "ingested before" pin. Each part file's ULID already records its write time, so this is possible.
- **Stooq.** Whether Stooq serves raw or split/dividend-adjusted prices could not be checked offline. If it serves adjusted prices, R1-04 applies to Stooq too.
- **`anyio_mode`.** `anyio_mode = "auto"` was added to the pytest options at 11:15. pytest reported no unknown-option warning.

## Checks run
Every gate ran as `export UV_SYSTEM_CERTS=1; unset UV_NATIVE_TLS;` followed by `uv run --offline …`.

**11:14 UTC, before the concurrent edits:**
- pytest: 1 failed, 221 passed. `test_source_never_references_legacy` matched the substring `"import radar"` in Phase 2's `import radar_db`.
- `scan_secrets.py --all`: exit 1, 2 findings in `tests/test_claude_hooks.py` (`private_key`, `assigned_secret`).

Both were fixed by the 11:24 edits (allowlist marker, regex), so neither is reported as a finding. The marker's scope is covered in R2-21.

**11:29 UTC, final tree:**
- `uv run pytest -q tests/core tests/data_hub tests/test_*.py` → 224 passed (24.2 s).
- `uv run ruff check` and `uv run ruff format --check` on `src/quantradar/core src/quantradar/data_hub tests/core tests/data_hub tests/*.py tests/_netguard.py .claude scripts` → All checks passed; 53 files already formatted.
- `uv run mypy src/quantradar/core src/quantradar/data_hub` → Success, no issues in 25 source files.
- `uv run lint-imports` → 4 kept, 0 broken. The fail-open probes are in R2-03.
- `uv run python -m quantradar.core.events --check-schemas schemas/` → schemas match the models.
- `python3 -I .agent/validate_ledger.py` → OK (71 tasks, 18 passing).
- `uv run python scripts/scan_secrets.py --all` → 244 files scanned, clean.

**Probes** (`/tmp/qr_review2`):
- `bus_r2.py`, `bus_new.py`
- `audit_r2.py`, `audit_new.py`
- `pit_r2.py`, `pit_new.py`, `pit_small.py`
- `cfg_misc_r2.py`
- `hooks_r2.py`
- `netguard_curl.py`
- `il/`, a copy of the tree for import-linter and grimp

Round-1 probes `/tmp/qr_review/bus1-4.py` were re-run. `bus4.py` stopped at its first tick because TickEvent now rejects a price of 0, so `bus_r2.py` re-checks R1-23 with prices from 1.

**Library sources read** (in `.venv`; nothing was fetched): yfinance 1.7.0, edgartools 6.5.0, curl_cffi 0.16.3, pytest, import-linter 2.17 and grimp 3.20.

VERDICT: CHANGES
