# Phase 1 cold review

Scope: SPEC §4.1-4.6, §4.11; the Phase 1 files listed in the task. Reviewed tree as of 2026-11-30 02:46 UTC.
Another agent edited files during the review: `data_hub/connectors/edgar.py`, `core/clock.py` and `tests/data_hub/connectors/test_connectors.py` at 02:34; `core/config.py` (LLM settings only) and `core/ids.py` (`ulid_for`) at 02:41; `pyproject.toml` (extras only) and `tests/test_packaging.py` at 02:43. I re-read all of them, and every finding below was re-run against the 02:46 tree.
Throwaway probes live in `/tmp/qr_review/*.py`. No repository file except this one was modified. No network access was used: HTTP was faked with `httpx.MockTransport` and fake exchange/ticker objects.

## Findings

### Blockers

**R1-01 · blocker · `data_hub/connectors/base.py:100-102,114` (daily_bar_frame), `data_hub/connectors/yahoo.py:43-46`: daily bars are stamped as known before they happen (look-ahead)**
- **What is wrong.** yfinance labels each daily bar with local midnight in the exchange timezone (installed yfinance 1.7.0, `scrapers/history.py:497`). `daily_bar_frame` converts that to UTC, then calls `normalize()`. For every exchange east of UTC, the date moves back a day. It then stamps `bar_end = knowledge_ts = day 21:00 UTC` for every instrument, whatever the exchange.
- **Repro.** A Tokyo or Berlin bar for trading date 2024-06-11 gets `bar_start 2024-06-10 14:30Z` and `knowledge_ts 2024-06-10 21:00Z`, before the Tokyo session opens (2024-06-11 00:00Z). A UTC-day crypto bar (BTC-USD, whose index is in UTC) for 2024-06-11 closes at 2024-06-12 00:00Z but gets `knowledge_ts 2024-06-11 21:00Z`, 3 h early. `_store_actions` shifts ex-dates the same way. So `get_bars(as_of=2024-06-10 22:00Z)` returns the whole 2024-06-11 OHLC for any European or Asian symbol. BTC/ETH/SOL/XRP/DOGE are default radar symbols.
- **Fix.**
  - Take the calendar date in the bar's own timezone: `idx.tz_localize(None)` before normalising, or `idx.date`.
  - Derive `bar_end` from that exchange's close. `exchange_calendars` is already in `[data]`. For 24/7 venues use the next local midnight.
  - Add tests with Europe, Asia and UTC indexes.

**R1-02 · blocker · `data_hub/connectors/base.py:114-116`, `data_hub/connectors/ccxt_public.py:72-74`, `data_hub/pit_store.py:101-103`: a re-ingest cannot be told apart from the original, so results are nondeterministic and later revisions leak backwards**
- **What is wrong.** Every ingest writes `knowledge_ts = bar_end` and `revision = 0`. `CachingConnector.get_bars(refresh=True)` re-ingests on every call. A re-fetch of revised vendor history therefore produces rows identical in `(symbol, timeframe, bar_end, knowledge_ts, revision)` to the originals. `row_number() … ORDER BY knowledge_ts DESC, revision DESC` then picks between them arbitrarily.
- **Repro.** Write 5 bars, then write the same bars with prices /10 (a vendor back-adjustment fetched later). Then run `get_bars(as_of = last bar_end + 1h)`, a time before the re-ingest happened, 30 times. It returned **2 different answers** (original closes and /10 closes).
  - So the same backtest is not reproducible.
  - Values first fetched weeks later are visible as of the original close.
- **Why the tests miss it.** The base.py docstring says "later revisions get their real ingest time", but nothing implements it. The Hypothesis property test (`tests/data_hub/test_pit_store.py:56-87`) never generates ties.
- **Fix.**
  - On ingest, compare against the latest stored row for each key. Skip identical rows.
  - Write changed rows as `revision = max+1` with `knowledge_ts = fetched_at`. Only first-seen history may use `bar_end`.
  - In `write_bars`, reject identical `(key, knowledge_ts, revision)` rows that carry different values.
  - Add a deterministic tiebreak to the window, e.g. `source, ingest_ts`.

### Majors

**R1-03 · major · `data_hub/pit_store.py:118-129,142-153`, `data_hub/connectors/yahoo.py:40-66`: corporate actions are never de-duplicated or versioned, so every re-ingest compounds the split**
- **What is wrong.** `write_actions` appends, and `_adjust` applies every row. `YahooConnector` rewrites every action in the window on every `ingest` or `refresh`.
- **Repro.**
  - Using the repo's own Yahoo test fixture with `refresh=True`, the adjusted `close[0]` was 5.25, then 2.625, then 1.3125 (correct: 5.25).
  - Writing the synthetic split twice gives 25.02 instead of 50.03.
- **Fix.** Key actions by `(symbol, action, ex_date)`. Choose the latest-known version as of T with the same window pattern used for bars. Make ingest idempotent.

**R1-04 · major · `data_hub/connectors/yahoo.py:1-4,29-31,38`, `tests/data_hub/connectors/test_connectors.py` (test_yahoo_stores_raw_prices_and_actions): Yahoo prices are stored as "raw" but are already split-adjusted**
- **What is wrong.** `auto_adjust=False` does not return raw prices. Yahoo's OHLC and Volume are split-adjusted at the source. yfinance 1.7.0 has a repair pass for exactly this (`_fix_bad_stock_splits`, `scrapers/history.py:2953-2960`: "This indicates Yahoo failed to apply a new stock split to old price data").
- **Consequences.**
  - `Adjustment.SPLITS` divides a second time.
  - `RAW` history for an `as_of` before a split already carries the future split.
- **Why the test misses it.** The unit-test fixture feeds an unadjusted Close (12.5 → 6.8 across a 2:1 split), so it encodes the wrong vendor model.
- **Fix.** Either un-adjust before storing (multiply each pre-split bar by the cumulative ratio of later splits), or store the series flagged as split-adjusted and skip split adjustment for it. Make the fixture split-adjusted, as Yahoo's is.

**R1-05 · major · `core/storage/lake.py:44,47,70-74`, `data_hub/pit_store.py:65,79`: symbols are mangled on write and cannot be read back**
- **What is wrong.** Partition values pass through `_safe()`, and the partition column is dropped from the Parquet file. The symbol read back is the sanitised directory name, so any symbol outside `[A-Za-z0-9._-]` is written "successfully" and never returned.
- **Repro.**
  - `'BTC/USDT'`, `'^GSPC'` and `'ES=F'` each report `write_bars` → 3 rows, then `get_bars` → 0 rows.
  - `CCXTPublicConnector.ingest(['BTC/USD'], …)` → 3 rows, then `get_bars(['BTC/USD'])` → 0 rows. All CCXT data is lost.
  - `'BTC/USDT'` and `'BTC_USDT'` share one partition and are treated as revisions of each other: 3 rows returned, chosen arbitrarily.
- **Fix.** Keep the original value as a column in the file, or use a reversible encoding such as percent-encoding. Filter on the stored column. Reject or flag collisions.

**R1-06 · major · `data_hub/pit_store.py:114,148`: `adjustment` is compared by identity (`is`), so a plain string gives the wrong prices**
- **What is wrong.** `"raw" == Adjustment.RAW` is true, but `"raw" is Adjustment.RAW` is false.
- **Repro.** `get_bars(..., adjustment="raw")` returned split-adjusted closes (50.03 against raw 100.06). `"total_return"` silently skips dividends.
- **Why it matters.** CLI, YAML, JSON and MCP callers pass strings, and `timeframe` already accepts `str`.
- **Fix.** Convert with `adjustment = Adjustment(adjustment)` on entry, then compare with `==`.

**R1-07 · major · `data_hub/connectors/ccxt_public.py:51`, `data_hub/connectors/base.py:93-119`, `data_hub/pit_store.py:47-66`: candles that are still forming are stored as final, with a `knowledge_ts` in the future**
- **What is wrong.**
  - `fetch_bars` keeps every candle with `start < end`. With `end ≈ now` that includes the in-progress candle, which exchanges return.
  - Yahoo also returns today's live row while the market is open (yfinance `utils.py:687-690`).
  - Both get `knowledge_ts = bar_end`, which is in the future. After `bar_end` they are served as the final bar, and the real final bar later ties with them (R1-02).
  - `write_bars` accepts `knowledge_ts` later than now.
- **Repro.** Fetched at 02:42Z, the stored row has `bar_end 03:00Z` and `knowledge_ts > now`, and it was accepted.
- **Fix.**
  - Drop rows with `bar_end > fetched_at`.
  - Set `knowledge_ts = max(bar_end, fetched_at)`.
  - Reject future `knowledge_ts`, allowing a small clock skew.

**R1-08 · major · `core/config.py:152-154,160-164,175-178`: LIVE mode is reachable without `ALLOW_LIVE_TRADING` in the environment**
- **What is wrong.** The validator trusts `allow_live_trading` from any source. The docstring and SPEC §4.4 say the opt-in comes from the environment.
- **Repro.** No env var was set in any of these, and each yields `mode LIVE`:
  - A YAML file containing `allow_live_trading: true` (or `ALLOW_LIVE_TRADING: true`) plus `execution: {mode: LIVE}`.
  - `load_settings(allow_live_trading=True, execution={"mode": "LIVE"})`.
  - `Settings(...)` with the same arguments.
- **How it connects to the hooks.** `guard_write.py` lets an agent write that YAML. `guard_bash` only looks for the variable name in commands, so the YAML route avoids it.
- **Looser than documented.** The opt-in also accepts `1`, `yes`, `on`, `t` and any letter case of the name. `config/env.example` says "exactly true".
- **Fix.** In the validator, read the opt-in only from `os.environ.get("ALLOW_LIVE_TRADING") == "true"`, and reject the key in YAML and in init kwargs. Add tests for the YAML and override paths.

**R1-09 · major · `core/config.py:149` (no `hide_input_in_errors`), `core/logging.py:11-18`: secrets reach logs and stderr despite SecretStr**
- **Vector 1: validation errors.** A mistyped secret variable trips `extra="forbid"`, and pydantic prints the value. `QR_RADAR__LLM__APIKEY=sk-live-…` produces `Extra inputs are not permitted [… input_value='sk-live-ZZZ…']`. The same happens for a YAML key typo.
- **Vector 2: request logging.** `configure_logging("INFO")` leaves the `httpx` logger at INFO, and httpx logs every full request URL.
  - **Repro.** Offline via `MockTransport`, the log output contained the Telegram bot token (`HTTP Request: POST https://api.telegram.org/bot1234567890:AAH…/sendMessage`) and the Discord webhook secret. Both are configured as SecretStr.
- **Fix.**
  - Set `hide_input_in_errors=True` on `Settings` and `_Section`.
  - Set the `httpx` and `httpcore` loggers to WARNING.
  - Add a redaction filter seeded with all SecretStr values and URL credential patterns, and test both vectors.

**R1-10 · major · `.claude/hooks/guard_bash.py:13-25`: shell quoting or expansion defeats every rule**
- **What is wrong.** The rules are literal regexes over the raw command string.
- **Repro.** Run through stdin JSON exactly as Claude Code does, each of these exits 0 (allowed):
  - Live trading: `quantradar trade "live" --confirm-"live"`, `quantradar trade l''ive`, `M=live; quantradar trade $M`, `env ALLOW_LIVE_TRAD''ING=true …`
  - Kill switch: `quantradar kill-switch "clear" …`, `kill-switch \<newline>clear`
  - Secret files: `cat .en?`, `cat ".e""nv"`, `grep -rn API_KEY .`, `cd secrets && cat *`, `tar czf /tmp/all.tgz .`
  - Environment dumps: `env -0`, `export -p`, `cat /proc/self/environ`
  - Network guard: `QR_ALLOW_NETWORK='1' uv run pytest -m network`, `uv run pytest --noconftest`, `-p no:conftest`, `--confcutdir=tests/core`
- **Fails open.** Malformed input exits 1, which Claude Code treats as a non-blocking error, instead of 2.
- **Why the tests miss it.** `tests/test_claude_hooks.py` has no bypass cases.
- **Fix.**
  - Normalise with `shlex`: strip quotes and backslash-newlines, split on `;&|`. Then match tokens.
  - Block globs or expansions next to the sensitive tokens; recursive `grep`/`tar`/`rsync` of the repo; and `env`, `export -p`, `declare -x`, `/proc/*/environ`.
  - Block any value of `QR_ALLOW_NETWORK`, plus `--noconftest`, `--confcutdir` and `-p no:`.
  - Exit 2 on parse errors, and add the list above as negative tests.

**R1-11 · major · `.claude/hooks/_patterns.py:7,14-19`, `.claude/settings.json:29`, `scripts/scan_secrets.py:20,52`: credential detection misses the project's own secret formats**
- **Missed variable names.** `assigned_secret` needs a word boundary before the name, and `_` is a word character. So every prefixed name in `config/env.example` is missed (`ALPACA_LIVE_SECRET_KEY`, `QR_RADAR__LLM__API_KEY`, …).
- **Missed values.** `assigned_secret` also needs a quoted value, so unquoted `.env`/YAML values are missed. `openai_key` needs 32 consecutive alphanumerics, so keys containing `-` or `_` (`sk-proj-…`, `sk-svcacct-…`) are missed.
- **No patterns at all for:** Discord/Slack webhook URLs (SecretStr in config), `github_pat_`, `ENCRYPTED PRIVATE KEY`.
- **Path and tool gaps.** `SECRET_PATH` misses `.ENV` (the same file on case-insensitive macOS), `.envrc` and `prod.env`. NotebookEdit is not in the hook matcher.
- **Scanner skips.** `scan_secrets` silently skips any file that is not valid UTF-8 (one latin-1 byte hides the whole file), and it skips the committed `legacy/` directory.
- **Repro.**
  - All 11 credential and secret-path cases passed `guard_write.py`.
  - A scratch-root scan found only the control file: it missed the latin-1 file and the `prod.env` assignment.
- **Fix.**
  - Use a prefix-tolerant pattern that also accepts unquoted values, e.g. `(?i)(?:^|[^A-Za-z0-9])(?:\w*_)?(api[_-]?key|secret(?:_key)?|token|password)\s*[:=]\s*['"]?[^\s'"]{16,}`.
  - Use `sk-(?:proj-|svcacct-|admin-)?[A-Za-z0-9_-]{32,}` for OpenAI keys, and add patterns for webhooks, `github_pat_` and encrypted keys.
  - Make `SECRET_PATH` case-insensitive and include `*.env`/`.envrc`.
  - Add NotebookEdit to the matcher.
  - Decode with `errors="replace"`, and do not skip `legacy/`.

**R1-12 · major · `tests/conftest.py:29,60-70`, `tests/test_packaging.py:72`: the offline guard does not cover large parts of a test run, and CI relies on it alone**
- **Scope gaps.** The guard is a function-scoped autouse fixture. Measured without making any network call, it is inactive at import/collection time and inside session- and module-scoped fixtures; it is active only in test bodies.
- **Socket gaps.** Only TCP `connect`/`connect_ex`/`getaddrinfo` are patched. UDP `sendto`/`sendmsg` and `_socket.socket` are not.
- **Subprocess gaps.** Subprocesses run unguarded. The packaging test imports every module in a fresh interpreter.
- **DNS gap.** `"testserver"` is passed to the real resolver.
- **Why it matters.** CI has no OS-level block. `ci.yml` says "the conftest socket guard blocks the network".
- **Fix.**
  - Install the patches in `pytest_configure` or a `-p` plugin, so they cover collection and every fixture scope.
  - Patch `sendto`/`sendmsg`/`_socket`.
  - Propagate the guard to subprocesses through a `sitecustomize`, or run CI tests under `unshare -n` or a container with no network.
  - Drop `"testserver"` from the allowlist.

**R1-13 · major · `core/audit.py:29-42,63-64,177`: record type and timestamp are unauthenticated, and the append-only triggers can be bypassed with plain DML**
- **What is wrong.**
  - The hash covers only `prev_hash‖payload`. `seq`, `ts` and `type` are not hashed, and `verify()` compares only `(hash, payload)` between the JSONL copy and the DB.
  - `INSERT OR REPLACE` deletes the old row without firing the DELETE trigger. SQLite fires delete triggers on REPLACE only when `recursive_triggers` is on.
- **Repro.**
  - REPLACE rewrote row 1 from `kill_switch.engage` to `note`, with a new `ts`. Result: `verify ok=True`, head unchanged. Even an externally anchored head cannot detect this.
  - Rewriting the payload of seq 2 and rebuilding the chain with DML only (no `DROP TRIGGER`), plus rewriting the JSONL: `verify ok=True`.
  - Editing `type`/`ts` in the JSONL alone: `ok=True`.
- **Fix.**
  - Hash a canonical `{seq, ts, type, payload}` together with `prev_hash`.
  - Add a `BEFORE INSERT` trigger requiring `NEW.seq = max(seq)+1` and `NEW.prev_hash =` the last hash. This also blocks REPLACE of existing rows.
  - Compare every field between JSONL and DB.

**R1-14 · major · `core/audit.py:116-125`: a crash between the JSONL write and COMMIT breaks verify() permanently**
- **What is wrong.** The JSONL line is written and fsynced before `COMMIT`. A crash, or a failure at COMMIT, leaves a JSONL record the DB never committed, and the next append reuses that `seq`. Nothing reconciles the two afterwards, and a crash looks the same as tampering.
- **Repro.** A child process exits via `os._exit` right after the fsync. After two normal appends, `verify ok=False` with 5 errors ("jsonl has 4 records, db has 3", …).
- **Fix.** Commit the DB first, then write the JSONL. On open, reconcile the JSONL tail from the DB and write a "recovered" record. Test with a crash injector.

**R1-15 · major · `core/bus.py:128-155,83-96`: close() and unsubscribe() lose events that publish() accepted**
- **What is wrong.** `publish` checks `_closed` once and then awaits a full BLOCK queue. Meanwhile `close()` drains, joins and cancels the workers. The pending event then lands in dead queues. `publish` returns normally, nobody receives the event, and it is not counted as dropped. `close()` can also cancel a handler mid-execution. `unsubscribe()` during a blocked publish strands the event in the retired queue (`unfinished_tasks=1`).
- **Repro.** With a `"*"` watcher, a slow `maxsize=1` subscriber and `close()` during the blocked publish, the event reached nobody in **50/50** runs. The unsubscribe case reproduces the same way.
- **Fix.**
  - Track in-flight publishes; `close()` waits for them before draining.
  - Re-check `active`/`_closed` after the await, and raise or count a drop.
  - Do not cancel a worker that is inside a handler.

**R1-16 · major · `core/bus.py:3-4,77-78,136-143`, `tests/core/bus_contract.py:31-46`: one slow subscriber stalls the whole topic, and a handler can deadlock its own worker**
- **What is wrong.** Under BLOCK, a full queue blocks `publish()`, so every other subscriber of the topic stalls. This contradicts the docstring ("a slow subscriber never blocks the others").
- **Repro.**
  - A fast subscriber got 3 of 50 events while a `maxsize=2` subscriber was stuck. The contract test passes only because `maxsize=1000` is larger than its 50 events.
  - A `"*"` subscription defaults to BLOCK even for `TickEvent`. So one stuck dashboard or websocket observer stalls the tick feed, and will stall the OMS and kill switch once they publish to the bus.
  - A handler that publishes to its own topic deadlocks permanently once its queue is full (handled `['0']` after 0.5 s, worker stuck).
- **Fix.**
  - Set backpressure policy per event type, so telemetry is always drop-oldest even for `"*"`.
  - Bound BLOCK waits with a timeout: count, log and mark the subscriber unhealthy.
  - Make publishes from inside a worker non-blocking.
  - Use a burst larger than `maxsize` in the contract test.

**R1-17 · major · `pyproject.toml:164-171`: the "Only the OMS imports broker adapters" contract fails open for any new module**
- **What is wrong.** The contract lists the modules that may not import brokers, instead of the ones that may. Any module not on the list can import brokers.
- **Repro.** On a `/tmp` copy, a new `quantradar/execution/portfolio.py` with `import quantradar.execution.brokers` passed all 4 contracts ("Contracts: 4 kept, 0 broken").
- **Why it matters now.** `execution/oms.py`, `risk/` and `runner.py` were appearing during this review.
- **Fix.** Write the contract so that `quantradar.execution` is forbidden from importing `quantradar.execution.brokers`, with `ignore_imports` (or `allow_indirect_imports`) for `quantradar.execution.oms` only. Add a test that a probe module importing brokers breaks the contract.

### Minors

**R1-18 · minor · `data_hub/pit_store.py:35-37,54-57,68-80`: bad timestamps are accepted on write without error**
- `pd.to_datetime(utc=True)` treats naive timestamps as UTC. A naive 16:00 New York close is stored as 16:00Z, about 5 h early. Scalars, by contrast, are rejected by `ensure_utc`.
- NaT `knowledge_ts` passes the checks, because NaT comparisons are false. In the repro 3 rows were written and 2 were readable, which contradicts "nothing is dropped silently".
- `write_actions` does not check `knowledge_ts >= announced_at`.
- **Fix.** Reject naive and NaT values; validate actions.

**R1-19 · minor · `data_hub/pit_store.py:99-108,131-158`: adjustment and revision edge cases**
- The total-return `prev_close` comes from the queried window, so the adjusted value depends on `end` (98.0396 vs 98.0629 for the same bar).
- The `start` filter runs before revision selection. A revision that moves `bar_start` out of the window brings back the superseded revision (rev 0 returned, rev 1 exists).
- The ex-date is compared at 00:00 UTC. A Monday 19:00 ET after-hours bar (pre-split) stays unadjusted for a Tuesday ex-date; an ASX session starting before 00:00 UTC would be adjusted on the ex-day.
- **Fix.** Use the full stored history for `prev_close`; select revisions first, then filter; compare session dates in exchange-local time.

**R1-20 · minor · `data_hub/connectors/rss.py:23,34`: updated feed entries keep their original publish time**
- `published_parsed or updated_parsed`, combined with `min(published, fetched_at)`, stamps an entry updated at 15:00 as known at 09:00.
- **Fix.** Use `max(published, updated)`, capped at `fetched_at`.

**R1-21 · minor · `data_hub/connectors/edgar.py:44-50` (changed during review): the new acceptance-time path reads an unreliable field**
- It reads `filing.acceptance_datetime`. In edgartools 6.5.0 that is a deprecated alias of `reported_acceptance_datetime`, documented as "Not reliably UTC … served it hours off" (`edgar/entity/filings.py:55-69`).
- It is timezone-aware, so the naive-ET branch the test exercises never runs against the real library.
- **Fix.** Use `filing.accepted_at` (`edgar/_filings.py:2089`, exact time, ET), or keep the end-of-day-ET fallback.

**R1-22 · minor · storage robustness**
- **Torn Parquet files.** `lake.py:48` writes Parquet files in place, with no temp file and rename. A torn `symbol=B` file made a query for `symbol='A'` fail ("No magic bytes found").
- **Migration race.** `sqlite.py:76` reads applied versions outside the transaction. Two processes migrating at startup gave one `ok` and one `OperationalError('table t already exists')`.
- **SQL splitting.** `sqlite.py:100-116` splits a trigger at a `CASE … END;` line.
- **Durability.** `sqlite.py:26` sets `synchronous=NORMAL`, which can lose committed rows on power loss. That is acceptable for caches, not for the orders/approvals DB.
- **Fix.** Write to a temp file and `os.replace` it; re-check the version inside `BEGIN IMMEDIATE`; split with `sqlite3.complete_statement`; use `synchronous=FULL` for execution state.

**R1-23 · minor · `core/bus.py:128-143,93-96,118-120`: smaller bus issues**
- **Starvation.** `publish()` never yields when there is room. An instant TickEvent handler received 5 of 1000 events (995 counted as "dropped"), and 500 BLOCK publishes ran the subscriber 0 times.
- **Unprotected decisions.** DROP_OLDEST is accepted on `RiskDecisionEvent` (4 decisions silently dropped).
- **Reordering.** Concurrent publishers are reordered by asyncio.Queue barging (8 inversions in 30 events).
- **Housekeeping.** `errors` grows without bound; `stats()` forgets unsubscribed subscriptions; `unsubscribe()` with no running loop cancels without draining.
- **Fix.** Yield periodically; refuse DROP_OLDEST outside telemetry; use a ring buffer for errors.

**R1-24 · minor · `core/audit.py:45-60,103`: canonical JSON and timestamp edge cases**
- `NaN`/`Infinity` are emitted as non-JSON tokens.
- Mixed-type dict keys raise `TypeError`.
- A lone surrogate (possible in scraped text) raises `UnicodeEncodeError`, so one bad string makes the append fail.
- `ts` is taken before the lock, so it went backwards relative to `seq` 11-12 times in 600 multi-process appends. Chaining itself stayed gapless across 4 processes.
- **Fix.** `allow_nan=False` with explicit handling; stringify keys; sanitise surrogates; take `ts` inside the transaction.

**R1-25 · minor · `config/env.example`, `core/config.py:151`: the env template and data-dir name don't work as documented**
- Exported verbatim (Docker `env_file`, or `set -a; . .env`), the template makes Settings fail to load: `ALLOW_LIVE_TRADING=""` and `QR_RADAR__LLM__PROVIDER=""` are invalid. Every empty secret becomes `SecretStr('')`, which is not `None`, so it counts as configured.
- **Fix.** Set `env_ignore_empty=True`.
- The code reads `QR_DATA_DIR`, but SPEC §4.6 names `QUANTRADAR_DATA_DIR` (the Docker volume). The default `data` is relative to the working directory.

**R1-26 · minor · `core/events.py:58-75`, `data_hub/connectors/base.py:30,37-50`, `core/ids.py:31-36`: input validation gaps**
- `MarketBarEvent` accepts `close=NaN` (NaN passes the min/max OHLC check), `inf` and negative prices. `write_bars` does no OHLC or finite-value validation at all.
- `RateLimiter.acquire(tokens > burst)` never returns.
- `new_ulid()` is not monotonic when the clock steps back, contrary to its docstring.

## Checks run
- `export UV_SYSTEM_CERTS=1; unset UV_NATIVE_TLS; uv run pytest -q` → **101 passed** (02:46 UTC; also at the start of the review).
- `uv run mypy src` → **exit 1, 13 errors in 5 files, all under `src/quantradar/radar/`** (out of Phase 1 scope, being edited concurrently). `uv run mypy src/quantradar/core src/quantradar/data_hub` → no issues in 25 files. The CI "Types" gate is currently red.
- `uv run lint-imports` → 4 kept, 0 broken. A probe on a `/tmp` copy shows the broker contract fails open (R1-17).
- `uv run ruff check` on the Phase 1 scope → clean. `ruff format --check` → `tests/data_hub/connectors/test_connectors.py:150-151` would be reformatted (edited mid-review), so the CI "Lint" gate is red.
- `uv run python -m quantradar.core.events --check-schemas schemas/` → match. `python3 -I .agent/validate_ledger.py` → OK (71 tasks, 18 passing).
- `python3 -I scripts/scan_secrets.py --all` → clean (132 files). `legacy/` scanned explicitly → clean. Scratch-root probe → false negatives (R1-11).
- Probes in `/tmp/qr_review/`:
  - `pit1.py`, `pit2.py`, `pit3.py`: R1-01/02/03/05/06/18/19.
  - `misc1.py`: R1-03 Yahoo refresh, R1-07, R1-09 logging, R1-20.
  - `misc2.py`: R1-22/26.
  - `bus1-4.py`: R1-15/16/23.
  - `audit1.py`, `audit2.py`: R1-13/14/24, plus 4-process append (gapless, verify ok).
  - `cfg1.py`: R1-08/09/25.
  - `hooks1.py`: R1-10/11, 35/35 bypass cases allowed.
  - `offline/test_scope.py`: R1-12, guard active only in test bodies.
- yfinance 1.7.0 and edgartools 6.5.0 source in `.venv` was read for R1-01/04/07/21. Nothing was fetched.

VERDICT: CHANGES
