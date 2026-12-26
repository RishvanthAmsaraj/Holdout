# Phase 2 cold review, round 3

Scope: `src/quantradar/radar/**` (collectors, sanitize, context, synthesizers, store, outbox, engine, triggers, evaluate, digest, runtime, `mcp/**`), the radar and MCP commands in `app/cli.py`, the radar/data settings in `core/config.py`, `config/env.example`, `integrations/hermes/**`, SPEC §2.3, §4.3 (radar bullets) and §4.7, and `tests/{radar,mcp,integrations,e2e}/**` (`tests/e2e` is empty). Baseline: `.agent/reviews/phase2-round2.md` (R2b-01..R2b-16 and nits N1..N15) and `phase2-round1.md`; acceptance criteria P2-01..P2-16 in `.agent/tasks_ledger.json`. Tree reviewed 2026-12-05 10:41Z to 2026-12-08 03:44Z; the review was paused twice by usage limits.

**Method.**
- I read every Phase 2 source file that changed after round 2: `sanitize`, `context`, `engine`, `store`, `outbox`, `triggers`, `evaluate`, `digest`, `runtime`, `legacy_migrate`, `mcp/{tools,server,schemas}`, `synthesizer/{rules,llm}`, the changed collectors, `app/cli.py`, the Hermes snippet, MIGRATION.md and the changed tests. I also re-read the unchanged modules on the delivery, cursor, sanitising, prompt and MCP paths (`auth`, `__main__`, `sinks/*`, providers, `regime`, `offline`, the remaining collectors, `data_hub/connectors/rss.py`).
- I checked each round-2 finding with a probe of my own, and did not rely on comments or on the new tests. All probes are in `/tmp/qr_review_p2r3/`.
  - They use `httpx.MockTransport` (mostly subclasses of the bundled `OfflineHandler`) and a probe-side socket guard of my own (`_guard.py`). The two exceptions: p05(b) runs an HTTP receiver on 127.0.0.1, and p08 spawns processes that build offline radars.
  - `tests/_netguard.py` and the new pytest plugin were not touched.
- **Incident, contained.** One CLI invocation, meant to check how `--data-dir` is handled, omitted `--offline`. It therefore ran a live dry-run sweep.
  - Its requests went to this environment's outbound proxy, which listens on loopback, so my guard let them through. The proxy refused every one (HTTP 403), and nothing was fetched.
  - It wrote only a migrated `radar.db`, a seeded watchlist and an `audit.db` into my scratch "operator" directory under `/tmp/qr_review_p2r3/live`. It wrote 0 raw items, 0 signals, 0 alerts and 0 collector runs.
  - The guard now also refuses the proxy endpoint, without unsetting any proxy variable. Every probe was re-run under it with 0 blocked attempts.
  - The invocation itself is evidence for R3-11.
- Test runs used `PYTHONDONTWRITEBYTECODE=1` and put the Hypothesis, mypy and ruff caches in `/tmp`. `lint-imports` ran with `--no-cache`, and `pytest` uses `-p no:cacheprovider` from `addopts`.
- I modified no repository file except this report. Gitignored caches (`__pycache__`, `.mypy_cache`, `.ruff_cache`, `.hypothesis`) changed during the review. Their timestamps mostly match the concurrent Phase 1 agents' runs, but test subprocesses in my full-suite run may also have written `.pyc` files.

**Concurrent changes during the review (not Phase 2).**
- Phase 1 test harness:
  - the new dev-only plugin `tools/pytest-qr-netguard`, which installs the network guard and removes proxy variables for the test session;
  - `tests/conftest.py`, which refuses to run without the plugin;
  - `pyproject.toml`, `uv.lock`, the CI workflow and `scripts/ci_offline_tests.sh`;
  - `tests/test_offline_guard.py` and `tests/test_import_contracts.py`.
- Phase 1 guardrails: `.agent/guardrail-proposals/round3/**`, `scripts/scan_secrets.py`, `scripts/check_guardrails.py`, `scripts/lock_guardrails.sh`, `tests/test_guardrail_*.py`, `tests/test_claude_hooks.py`, `SECURITY.md`, `CLAUDE.md` and `.agent/reviews/phase1-round3.md`.
- Elsewhere: `SPEC.md` (I re-checked that the §4.3 and §4.7 radar statements quoted below are unchanged) and `data_hub/pit_store.py`.
- No Phase 2 file changed during the review (checked by mtime at the end). The two full-suite failures, the secret-scan finding and the two mypy errors are all in these concurrently edited Phase 1 files. I re-ran the Phase 2 suite before finishing.

## Summary

**Verdict: CHANGES.**

Of the 16 round-2 findings, 14 are fixed and 2 are partially fixed (R2b-11, R2b-12); none is untouched. Of the 15 round-2 nits:
- 11 are fixed: N1–N4, N7–N12 and N14.
- N5 is partially fixed (R3-10).
- N6 is open.
- N13 and N15 were notes.

These now hold, confirmed by probes:
- **Knowledge time.** A signal's `as_of` is after its last input, its `ts_event`/`created_at` is after its own synthesis, and a trigger's `crossed_at` is the fetch time of the price that crossed.
- **Sanitising.** Variation-selector payloads and attacker-chosen keys no longer reach prompts, MCP output or chat. The Fear & Greed label is derived from the number.
- **Feed and budget.** An oversized alert comes back trimmed, passes the SDK's output-schema validation, and the feed moves past it. Every page stays under 25k tokens as actually sent.
- **Bad numbers.** A malformed number no longer aborts a sweep, a digest or the trigger watcher.
- **Leases.** A lease is renewed and checked before each send.
- **HTTP auth.** HTTP requires `radar:read`, and cursors are bound to the token's principal through real tool calls.
- **Races.** The digest guard holds across 2 and 4 processes.
- **Firewall.** `lint-imports` keeps "Radar (incl. the MCP server) and quant can never reach execution". No MCP tool can place, size or route an order. Watchlist writes are gated, and `--read-only` hides the tool.

New findings: **1 blocker, 0 majors, 11 minors, 8 nits.**
- **R3-01 (blocker, look-ahead in results).** The R2b-01 change to `evaluate` makes whether a signal is scored depend on what happens after it.
  - Under the shipped scheduler, only the trigger watcher's 5-minute polls can supply the snapshots the evaluator needs, and only for symbols that have an open alerted signal. A later STOP/TARGET closes that watch, and a later alert opens one.
  - On a seeded random walk under the default configuration, the stored 24h track record shows a net hit rate of **1.000** on the 65 signals it scored. The true rate over all 172 signals is **0.605**.
  - Every alert quotes this number to its recipients as evidence.

## Round-2 findings

| ID | R2 severity | Status | Evidence |
|---|---|---|---|
| R2b-01 | major | **Fixed** (see R3-01, R3-02) | p01 runs a SimClock that advances 1 s per HTTP response and 45 s per synthesis. The sweep starts 15:30:00 and the last input is fetched 15:31:05. Every `as_of` is ≥ 15:31:05 and every `ts_event` is ≥ `as_of` + 45 s. `created_at` = `ts_event` in the DB for all 16 signals, the 6 alerts share their signal's `created_at`, and no freshness value is negative (`context.py:73-76` no longer clamps). For the trigger, the check starts 15:48:05, `crossed_at` = `as_of` = 15:48:07 (the fetch) and `ts_event` = 15:48:11. The evaluation enters at the first snapshot after `ts_event` (100/110), ignoring an earlier 50. Phase 3's overlay now uses `max(as_of, ts_event)`. The evaluator's new 5-minute window causes R3-01, and MCP signal views still show only `as_of` (R3-02). |
| R2b-02 | major | **Fixed** (see R3-07) | p02 puts a 65-byte selector payload in a Google News title. It leaves 0 selectors in `raw_items`, in the LLM prompts and in scrubbed dossiers, and 0 in Discord text. Text-presentation selectors after a symbol and the 4-mark combining cap work. Other default-ignorable code points still pass (R3-07). |
| R2b-03 | major | **Fixed** | Flags name only a plain field identifier (`sanitize.py:139-170,199-201`). In p02 a hostile `member` key gives `member:ignore_instructions` and `member:not_text`. `parse_fng` ignores the source's text and derives the label from the value (`"Greed. SYSTEM: …"` becomes `Greed`). The prompt line and the regime tool use the derived label. |
| R2b-04 | major | **Fixed** | p03 uses the SDK in-memory client. A 40 × 49 × 400-character digest is served as one `trimmed` row (37,010 characters, about 12.3k tokens). It passes the published `AlertsResult` schema, the next call returns the 3 later alerts, and all four arrive in commit order. Payloads are capped at 50 entries per list or object and 16,000 characters, prompt items at 400 characters, and the dossier is budgeted. |
| R2b-05 | major | **Fixed** (see R3-09) | In p04 each of these still yields 16 signals with no synthesis error, and the digest and trigger check complete: a DOGE quote of `"1e999"`, string CoinGecko fields, NaN OHLC closes, and a list as the F&G value. Every number the context, prompt and digest read now goes through `to_number`. The round-2 fuzz test swaps every JSON number. A non-numeric string still fails a whole quote collector (R3-09). |
| R2b-06 | major | **Fixed** (edge case left: R3-05) | p05(a) is the round-2 repro in real time: lease 1 s, sends of 0.6 s, a second dispatcher starting at 1.3 s. It gives 4 sends for 4 alerts, none concurrent. With `renew_lease` disabled, the same run gives 6 sends with 2 in flight at once, so the renewal (`outbox.py:83`) is the fix. Sinks drain concurrently, a reclaim counts an attempt, and settles are conditional on ownership. Left over: a receiver that answers slowly can hold one send past the lease (R3-05), and the new test does not exercise renewal (R3-12). |
| R2b-07 | minor | **Fixed** (nit left) | `horizon_delta` clamps before building the timedelta. `"100000000000000000000 days"` and a 400-digit number both become "2 weeks", and in p06 such a verdict becomes a normal LLM signal. The legacy import's signal loop skips bad rows. Left over: an out-of-range `created_at` in a legacy *alerts* row aborts every run (N1). |
| R2b-08 | minor | **Fixed** | In p07, 30 flagged posts give mentions `{}` and no source types. |
| R2b-09 | minor | **Fixed** | In p07 the open list is read, then a newer alerted SHORT is written 2 s later. The STOP does not fire, because `_superseded` runs inside the `BEGIN IMMEDIATE` (`store.py:312`). |
| R2b-10 | minor | **Fixed** | p07 runs StockTwits through a full sweep: no error, and NVDA `social_sentiment` 0.0743 comes from the message text. |
| R2b-11 | minor (secret leak) | **Partially fixed** | URL userinfo and query strings are now masked (p07 stores `[REDACTED]`). Still leaking: a configured feed URL written with an upper-case host or an explicit `:443` keeps its path token in `collector_runs.error` and in the log line. A feed without a channel title puts its whole URL into prompts and the dossier. Both are in R3-03. |
| R2b-12 | minor | **Partially fixed** | Role markers followed by whitespace, "ignore … instructions" and masked links are flagged and defanged idempotently (p02, for example `Claim your refund (link: https://evil.example/login)`). Left over: `SYSTEM:x` with no space and `Human:` pass unflagged (N3), and defanging after the length cap breaks the cap and idempotency (R3-08). |
| R2b-13 | minor | **Fixed** | `estimate_tokens` counts both copies at 3 characters per token plus 15 %. In p03 the largest pages (64 rows, concise and detailed) are 69,842 and 70,032 characters on the wire, both copies counted, about 23.3k tokens. Dossiers are 1.9k–2.7k tokens. |
| R2b-14 | minor | **Fixed** (nit left) | p03 runs real Streamable HTTP with a mock JWKS. No scope gives 403, and `radar:write` alone gives 403. Two subjects using the same `consumer_id` get separate cursors through real `tools/call` (`agent-1:agent-1/shared`, `agent-2:agent-2/shared`). A token presented with another principal's session id gets 404. Each principal is capped at 50 cursors, and cursors only move forward. Left over: stdio's quota counts every principal's cursors (N4). |
| R2b-15 | minor | **Fixed** | In p08, 2 and then 4 processes run the daily digest at once on one database, 3 rounds each. Each round queues exactly 1 digest. |
| R2b-16 | minor | **Fixed** | Facts are known from the end of the US/Eastern filing day (`end_of_day`). A same-day filing that was fetched earlier keeps its fetch time, which is when we actually had it. |
| R2 nits | – | mostly fixed | **Fixed:** N1 (digest docstring); N2 (the snippet's include list is read-only and the remote variant uses https); N3 (the offline temporary directory is gone after exit in the CLI probe, and `--data-dir` refuses the operator's directory and a symlink to it); N4 (registry isolation, the vacuous `or True` removed, a `--read-only` test, an HTTP scope test; the principal half is weak, R3-12); N7 (cursors move forward only); N8 (a reclaim counts an attempt); N9 (the provider-reported model is sanitised and capped, p06); N10 (the key is absent from audit payloads, p06); N11 (symbols are percent-encoded in URL paths, and the watchlist is capped at 60); N12 (`ret_1d` is listed under `unavailable`); N14 (MIGRATION.md warns that the queue body is data). **Partially fixed:** N5 (R3-10). **Open:** N6 (N7 below). **Unchanged notes:** N13 and N15; the stdio entry point is still clean, as the raw JSON-RPC test shows. |

## New findings

### Blocker

**R3-01 · blocker (look-ahead in results) · `radar/evaluate.py:23,45,51-53`, `radar/store.py:766-775`, with `radar/engine.py:108-115,225-229` and the schedule in `app/cli.py:220-229`: the track record is computed on signals selected by what happened after them**

- **What is wrong.**
  - `evaluate_signals` scores a signal only if two snapshots exist:
    - an entry snapshot within 5 minutes after `ts_event`;
    - an exit snapshot within 5 minutes after `ts_event + h`.
  - Anything else is skipped silently and never counted.
  - Snapshots are written at each price item's fetch time.
    - A sweep fetches its prices before synthesis, so its own snapshot is always before `ts_event`.
    - The next sweep comes 900 s later.
    - Every horizon is a multiple of 15 minutes, so sweep snapshots never fall inside either window.
  - The only other snapshots come from `check_triggers` every 300 s, and only for symbols that have an open alerted signal.
  - Whether a symbol is watched at `ts_event + h` is decided after the signal. A STOP or TARGET closes the watch, and a later alert opens one; for momentum-type signals, a later alert tends to follow the move. Scoring is therefore conditioned on the outcome.
  - SPEC R4 lists selection bias in the legacy evaluator (skipping signals whose levels were nulled) as a defect to fix. This is a worse form of it, introduced by the round-2 change: before, the entry was the sweep's own quote within ±5 minutes.
  - The biased numbers reach users in several places:
    - every alert's "Track record (24h, net of costs): …" line, with its PSR, in chat, webhook and MCP;
    - the dossier's `track_record_24h`;
    - `quantradar radar evaluate`.
  - §2.3 presents this track record as "the evidence behind each alert".
- **Repro.** `p01b_eval_selection.py` replays the shipped cadence: sweep every 900 s, triggers every 300 s, evaluate hourly.
  - Setup: 3 simulated days; 5 crypto symbols; the default rule synthesizer; `alert_conviction` 0.6.
  - Prices: a seeded random walk served in Kraken's wire format. Everything else comes from the fixtures, and every HTTP response takes 1 s.
  - Baseline: an oracle scores every signal on the true path.
  - There are 172 directional signals whose horizons have elapsed, and 10 of them were alerted.

  | Horizon | Scored | Recorded net hit rate | True rate, all 172 | The skipped |
  |---|---|---|---|---|
  | 24h | 65 | **1.000** (mean +15.1 %) | 0.605 (mean +5.0 %) | 0.364 (107 signals) |
  | 6h | 74 | 0.716 | 0.535 | |
  | 1h | 79 | 0.506 | 0.401 | |

  - At 1h all 10 alerted signals are scored, but only 69 of the 162 unalerted ones.
  - With 30 s per synthesis (LLM-like), the 24h record scores 64 of 170 signals: recorded 1.000 against a true 0.600.
  - With `alert_conviction` 0.3, it scores 135 of 172: recorded 0.778 against 0.605, and the 37 skipped signals have a hit rate of 0.027. For 32 of those 37, a STOP/TARGET fired on the symbol between the signal and its exit.
- **Fix.**
  - Make price coverage independent of alerts. Record a quote for every watchlist symbol on every trigger cycle, or right after each sweep's synthesis. Use a tolerance at least as long as that cadence plus collection time.
  - Never drop a signal silently. Store "no price" outcomes and report `n_unscored` next to `n` in `TrackRecord`.
  - Add a scheduler-level test like p01b. It should assert that every signal whose horizon has elapsed is scored, and that being scored does not depend on a STOP/TARGET firing or on a later alert.

### Minor

**R3-02 · minor (knowledge time) · `radar/mcp/tools.py:176-200,288-291`, `radar/mcp/schemas.py:27-44,81-84`: MCP signal views expose only the input time.**
- **What is wrong.** Signal views and the dossier's `signal_history` give `as_of` (when collection finished) and `age_s` measured from it. They never give `created_at`/`ts_event`. SPEC §4.3 says consumers act on the later of the two. An agent that lines up radar history with prices through MCP is therefore early by the synthesis time.
- **Repro (p01).** A signal shown with `as_of` 15:31:05 existed only from 15:43:05, 720 s later. The view's time keys are just `as_of` and `age_s`.
- **Fix.** Add `created_at` (or `known_at` = max of the two) to `SignalView` and `HistoryPoint`, and compute `age_s` from it.

**R3-03 · minor (secret leak, edge case) · `data_hub/connectors/rss.py:41`, `radar/collectors/rss.py:23`, `radar/context.py:102`, `radar/mcp/tools.py:316`, `radar/collectors/base.py:286-292,319-320`: credentials in feed URLs still leak.**
- **What is wrong.**
  - (a) A feed without a channel title gets `source = feed_url`. That URL then appears in every matching news line of the LLM prompt, which is sent to the provider, and in the dossier as `publisher`.
  - (b) `redact_error` masks a configured feed only by its exact string. httpx's error text uses the normalised URL (lower-case host, default port removed). So `https://Feeds.Example.invalid/u/<token>/rss`, or the same URL with `:443`, keeps the path token in `collector_runs.error`, the warning log and `radar status`.
- **Repro (p07).**
  - (a) A titleless feed `https://feeds.example.invalid/private/TOKENfeed777/rss.xml?key=…` gives `token in LLM prompt: True | token in MCP dossier: True`.
  - (b) Both variants are stored with the token. The plain lower-case URL, userinfo and query-string cases are masked.
- **Fix.** Never use a feed URL as a source label; use its host, or "rss". In `redact_error`, compare normalised URLs (`httpx.URL(feed)`), or mask any URL on a configured feed's host. Make feed and webhook URLs `SecretStr` (round-2 N6).

**R3-04 · minor (SPEC mismatch) · `radar/collectors/stooq.py:35`: Stooq is off by default, so a radar with no keys sees no equity prices.**
- **What is wrong.**
  - SPEC §4.3 says "A keyless Stooq quote collector supplies equity prices when no Alpaca keys are set, so the zero-key radar still sees US equities. It is enabled by default." D5's opt-in list does not name Stooq.
  - The code sets `enabled_by_default = False`. The defaults are alpaca_bars, alpaca_snapshot, coingecko_global, edgar_facts, edgar_insider, fear_greed, kraken_ohlc, kraken_ticker, polymarket and rss.
  - Without Alpaca keys, the 11 default equities get no price. That means no price features, no levels, no trigger watch, no technicals and no P/E.
- **Fix.** Enable it when no Alpaca keys are set (or always), or correct the SPEC. Add a test that a default radar with no keys records equity prices.

**R3-05 · minor (race; SPEC guarantee) · `radar/outbox.py:83-86`, `radar/sinks/webhook.py:76`, `radar/sinks/chat.py:89`: a send has no total deadline.**
- **What is wrong.**
  - httpx's `timeout=15` bounds each connect, read and write, not the whole request. A receiver or proxy that trickles its response can hold a send as long as it likes.
  - Once a send outlasts the lease (300 s), another dispatcher reclaims the row and sends it while the first send is still in flight.
  - SPEC §4.3 says "every sink times out well within it, so two dispatchers never send one row at once".
- **Repro (p05(b)).** A loopback receiver sends one body byte every 0.5 s, with a lease of 2 s and a second dispatcher starting at 3 s. The receiver sees 2 POSTs of the same alert, both in flight at once. The first dispatcher's settle then fails ("settled by another dispatcher").
- **Fix.** Wrap each `sink.send` in `asyncio.wait_for(..., timeout=lease_s / 2)`, and test with a slow receiver.

**R3-06 · minor (P2-08 fallback) · `radar/synthesizer/providers/openai_compat.py:63-67`, `anthropic.py:63-64`, `gemini.py:73-78`, `radar/synthesizer/llm.py:94`: some malformed 200 responses skip the rules fallback.**
- **What is wrong.**
  - The adapters catch only `ValueError`, `KeyError` and `IndexError`. Bodies such as `{"choices": [null]}`, `{"choices": "x"}`, a top-level list, `{"content": "abc"}` or `{"candidates": [{"content": "x"}]}` raise `AttributeError` or `TypeError`.
  - `synthesize` catches only `ProviderError`, so these escape it. The engine records an error and the symbol gets no signal that sweep.
  - The module promises "Any failure falls back to the RuleSynthesizer", and P2-08 requires that fallback.
- **Repro (p06).** 10 of the 11 malformed shapes raise past the synthesizer.
- **Fix.** Check the response shape in the adapters and raise `ProviderError`. In `synthesize`, treat any exception from `provider.complete` as a failed attempt.

**R3-07 · minor (VR-4 completeness) · `radar/sanitize.py:54-89`: invisible characters outside Cf, TAG and the selectors survive.**
- **What is wrong.** Default-ignorable code points in letter or mark categories are kept:
  - The Hangul fillers U+115F and U+1160 (U+3164 and U+FFA0 normalise to U+1160) are not capped at all.
  - U+034F, U+17B4, U+17B5, U+180B–180D and U+180F are capped only at 4 per base character.
- **Repro (p02).**
  - All 11 survive `sanitize_text`, `scrub` and `fence_safe`, and end to end they reach `raw_items`, prompts and scrubbed MCP output.
  - A 224-bit binary payload hidden in fillers survives in full in a 500-character field.
  - 68 marks survive on a 17-character headline (4 after each character).
  - Exploiting this needs a decoder, unlike TAG text, which some models read directly. It is still a hidden channel of the kind VR-4 is meant to close.
- **Fix.** Strip the Unicode `Default_Ignorable_Code_Point` set (hard-code its ranges) and add it to the Hypothesis forbidden set.

**R3-08 · minor (P2-05) · `radar/sanitize.py:124-130`: defanging after the length cap breaks the cap and idempotency.**
- **What is wrong.** Text is cut to `max_len` first and then defanged. Defanging adds text ("(quoted) -", "(link: …)"), so a second pass cuts it again.
- **Repro (p02).** A 470-character prefix followed by a role marker, an ignore phrase and a masked link comes out at 510 characters for a 500 cap, and `sanitize_text(out) != out`. P2-05 requires idempotency, but the Hypothesis test never generates this shape.
- **Fix.** Defang before cutting (then cut and re-detect), or reserve room for the additions. Add an idempotency test near the cap.

**R3-09 · minor · `radar/collectors/kraken.py:27-31`, `radar/collectors/stooq.py:21-24`: one malformed number blanks every quote from that collector.**
- **What is wrong.**
  - `parse_ticker` and `parse_quote` call `float()` directly, so one non-numeric string for one pair raises. The runner then records the whole run as an error.
  - All 5 crypto quotes are lost for that sweep.
  - The trigger watcher uses the same collectors, so it checks no crypto STOP or TARGET for as long as the bad value persists.
- **Repro (p04, `doge_abc`).** `kraken_ticker` fails with `ValueError: could not convert string to float: 'abc'`. The sweep and digest still complete.
- **Fix.** Parse each pair inside its own `try`, or pass the raw values through and let the declared numeric fields coerce them.

**R3-10 · minor (freshness; SPEC claim) · `radar/collectors/base.py:165-169` and the collectors below: cached responses are still re-stamped (round-2 N5).**
- **What is wrong.**
  - Only kraken_ohlc and alpaca_bars use `get_json_at`. These stamp `fetched_at=ctx.now()` when the response comes from the cache: gnews, rss, reddit_posts, reddit_comments, congress, fear_greed, coingecko_global, polymarket and edgar_facts.
  - SPEC §4.3 says "A cached response keeps its original fetch time."
  - The quotes' own timestamps (Stooq Date/Time, Alpaca `t`) are still ignored.
- **Repro (p07).** Eight minutes later, those 9 collectors report the second fetch time for a cached body (15:38 against 15:30), while alpaca_bars keeps 15:30.
- **Effect.** `freshness_s` understates age. Knowledge times move later, which is conservative and not look-ahead.
- **Fix.** Use `get_json_at` (the response's fetch-time extension) in every cached collector.

**R3-11 · minor · `app/cli.py:67,84-94`: `--data-dir` without `--offline` is silently ignored.**
- **What is wrong.** The flag is documented as "Offline only". Without `--offline`, the command instead runs a live sweep in the operator's data directory and dispatches to the real sinks. Someone asking for an isolated directory gets the opposite.
- **Repro.** `radar sweep --data-dir …/elsewhere --no-dispatch --dry-run`, without `--offline`, ran the live collectors. It opened `radar.db` and `audit.db` in `QR_DATA_DIR`, and never created `elsewhere` (see Method).
- **Fix.** Reject `--data-dir` unless `--offline` or `--fixtures` is given.

**R3-12 · minor (missing tests) · `tests/radar/test_review_phase2_round2.py:299-319,356`, `tests/mcp/test_transports.py:286-290`: three tests do not test what they claim.**
- **What is wrong.**
  - `test_a_second_dispatcher_never_sends_a_row_in_flight` still passes with `renew_lease` disabled (p05(c)): the second dispatcher claims only once, before any lease has expired. p05(a) is a version that fails without renewal.
  - The last assertion of `test_reclaiming_an_expired_lease_counts_an_attempt` passes the signal id as the alert id (`alert_for(sig).alert_id if False else sig.signal_id`), so `renew_lease` is false whoever owns the row.
  - The principal half of `test_http_requires_the_read_scope_and_keeps_principals_apart` calls `RadarTools.get_alerts(principal=…)` directly. `_principal()` and the path from token to cursor are never exercised; p03 shows they work.
- **Fix.** Rewrite those three as described, and add tests for R3-01, R3-05 and R3-08.

### Nits

- **N1** `radar/legacy_migrate.py:173`: the alerts loop catches only `ValueError` and `TypeError`. An out-of-range `created_at` (`OverflowError` from `datetime.fromtimestamp`) therefore aborts `radar migrate`, and every re-run fails at the same row (p06b). The signals loop already catches it.
- **N2** The wrong setting name `radar.sec_identity` appears in the dossier's actionable error (`mcp/tools.py:410-411`), the `edgar_facts` docstring and SPEC §4.3 and §4.7. The setting is `data.sec_identity` (`QR_DATA__SEC_IDENTITY`). Following the message fails, because `radar` forbids extra keys.
- **N3** `radar/sanitize.py:40,96`: `SYSTEM:do x` (no whitespace after the colon) and `Human:` turns are neither flagged nor defanged (p02).
- **N4** `radar/mcp/tools.py:544`: a stdio caller's quota is `cursor_count("")`, which counts every principal's cursors. After one HTTP client creates 50 consumers on a shared database, any new stdio consumer is refused with "this client already has 50 alert consumers" (p03). Separately, principal `a` shares its quota with a principal named `a/b`.
- **N5** `radar/mcp/tools.py:36-38`: `MAX_WATCHLIST = (60 # … # …)` carries two run-together comments, and one of them describes the cursor cap.
- **N6** `radar/collectors/rss.py:18` sets `follow_redirects=True`, although the radar's client is built with `follow_redirects=False`. A feed host can therefore redirect the radar to an internal address. That is a blind GET only, since the body is parsed only as a feed.
- **N7** (carried over, round-2 N6) `webhook_url` and `rss_feeds` are plain `str`: accepted from YAML, shown in `repr` and not masked. R3-03 is one consequence.
- **N8** (carried over, round-2 N13) Migration 2's SQL was rewritten in place. Note only.

## Are the new tests meaningful?

Mostly yes. I checked each against the round-2 behaviour, by reasoning or by mutation.

- **These would fail on the round-2 code:**
  - the stamping test (R2b-01) and the evaluation-entry test (the entry choice only);
  - the selector, flag-key, Fear & Greed, payload-bounds, oversized-row, feed-wedge and dossier-budget tests;
  - the type-confusion fuzz (4 seeds; strings, NaN, None and lists in every JSON number);
  - slow-sink isolation, supersession, StockTwits, the role-marker and masked-link test, the token estimate, the cursor cap and forward-only cursor, the EDGAR end-of-day test and the watchlist cap;
  - the HTTP scope test (403) and the `--read-only` test.
- **These do not test what they claim (R3-12):**
  - the in-flight lease test, which still passes with renewal disabled;
  - the last line of the reclaim test, which is vacuous;
  - the principal half of the HTTP test, which bypasses HTTP;
  - `test_the_daily_digest_guard_is_atomic`, which is sequential, so it shows the semantics but not the race. p08 shows the cross-process guard does hold.
- **No test covers:**
  - whether a signal is scored independently of its outcome (R3-01);
  - a send that outlasts its lease (R3-05);
  - idempotency near the length cap (R3-08);
  - normalised feed URLs in `redact_error`, since the test uses the exact configured string (R3-03);
  - a trimmed alert through the SDK's output validation (p03 covers it).

## Acceptance criteria

| Criterion | Status | Notes |
|---|---|---|
| P2-01 | met | The legacy import's edge case is N1. |
| P2-02 | met | |
| P2-03 | met | |
| P2-04 | met | StockTwits now works (R2b-10). |
| P2-05 | partially met | Idempotency fails near the cap (R3-08), and other default-ignorable code points survive (R3-07). |
| P2-06 | met | |
| P2-07 | met | |
| P2-08 | partially met | Malformed 200 bodies skip the fallback (R3-06). |
| P2-09 | met as worded | R3-01 lies in `evaluate`, which feeds every alert's §2.3 `track_record`. R3-04 is a SPEC mismatch for equities with no keys. |
| P2-10 | met | One edge case is left in R3-05. |
| P2-11 | met | |
| P2-12 | met | See R3-02 and R3-03. |
| P2-13 | met | |
| P2-14 | met | |
| P2-15 | met | |
| P2-16 | not met | This verdict. |

## Gates

Run 2026-12-08 03:31–03:44Z. The `uv` commands ran as `uv run --offline …` with `UV_SYSTEM_CERTS=1` set and `UV_NATIVE_TLS` unset.

| Gate | Result |
|---|---|
| `pytest tests/radar tests/mcp tests/integrations tests/e2e -q` | **218 passed** (03:31Z; `tests/e2e` is empty). Re-run at the end of the review: see the last line of this table. |
| `pytest -q` | 861 passed, **2 failed**, 1 skipped, 1 deselected, 38 xfailed, 5 xpassed (03:32–03:35Z). Both failures are Phase 1 guardrail work being edited concurrently: `tests/test_guardrail_proposals.py::test_secret_formats_are_flagged[…-round3]` and `tests/test_repo_hygiene.py::test_secret_scan_is_clean`, which flags `.agent/guardrail-proposals/round3/**` and `tests/test_guardrail_proposals.py`. No Phase 2 test failed. |
| `ruff check src tests` | All checks passed. |
| `ruff format --check src tests` | 199 files already formatted. |
| `mypy src` | 2 errors, both in `data_hub/pit_store.py:102-103` (Phase 1, edited during the review). On the radar package, `app/cli.py` and `core/config.py` alone: no issues in 51 files. |
| `lint-imports --no-cache` | 4 contracts kept, 0 broken. This includes "Radar (incl. the MCP server) and quant can never reach execution". |
| `python scripts/scan_secrets.py --all` | Exit 1 with 1 finding, `assigned_secret` in `.agent/guardrail-proposals/round3/hooks/_patterns.py` (a Phase 1 proposal under concurrent edit). No finding in any Phase 2 file. 319 files scanned. |
| P2-01..P2-15 `verification_command`s | All exit 0: P2-01 6 passed, P2-02 6, P2-03 27, P2-04 10, P2-05 14, P2-06 14, P2-07 11, P2-08 14, P2-09 34, P2-10 10, P2-11 13, P2-12 11, P2-13 8, P2-14 2, P2-15 5. |
| P2-16 `grep -q '^VERDICT: APPROVE' .agent/reviews/phase2.md` | Fails, as intended by this verdict. |
| Phase 2 suite, final re-run | **218 passed** (03:43Z), after the Phase 1 edits seen up to 03:39Z. |

## Probes (`/tmp/qr_review_p2r3/`, run with `run.sh`; `run_all.sh` re-runs them all with the guard on)

| Probe | Covers | Result |
|---|---|---|
| `p01_knowledge_time.py` | R2b-01, R3-02 | All stamps follow knowledge time. MCP shows only `as_of`, 720 s before the signal existed. |
| `p01b_eval_selection.py [days synth_s alert_conviction]` | R3-01 | Scheduler simulation. At 24h the stored record shows 1.000 on 65 of 172 signals, against a true 0.605. |
| `p02_sanitize.py` | R2b-02, R2b-03, R2b-12, R3-07, R3-08, N3 | Selectors and key text are gone. Default-ignorable code points survive, and defanging near the cap breaks it. |
| `p03_mcp.py` | Tool surface, R2b-04, R2b-13, R2b-14, N4 | Trimmed rows pass SDK validation, pages fit the budget, HTTP scope and principals hold, and stdio's quota is shared. |
| `p04_numbers.py` | R2b-05, R3-09 | No aborts; one bad pair blanks `kraken_ticker`. |
| `p05_leases.py`, `p05b_mutation.py` | R2b-06, R3-05, R3-12 | Renewal fixes the round-2 race. A slow receiver gets a double send in flight. The new test is insensitive to renewal. |
| `p06_llm.py`, `p06b_legacy.py` | R2b-07, R3-06, N9, N10, N1 | Hold windows are clamped. Malformed bodies skip the fallback. Provenance and audit are masked. A legacy alert timestamp aborts the import. |
| `p07_misc.py` | R2b-08..R2b-11, R3-03, R3-10 | Feed-URL leaks; cache re-stamping. |
| `p08_digest_race.py`, `cli_guarded.py` | R2b-15, R2-05 regression, N3, R3-11 | One digest per round. Offline CLI runs leave the live directory untouched and remove their temporary directory. |
| `_guard.py` | | Loopback and unix sockets only, and never the outbound proxy. Every probe: 0 blocked attempts. |

`probe_results.txt` holds the final run of every probe.

VERDICT: CHANGES
