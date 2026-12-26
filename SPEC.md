# Holdout — Phase 0 Specification

> **Status:** The plan of Phase 0, kept up to date where the build changed it (§4). No source file in either input repo was modified.
> **Name:** Holdout, called QuantRadar until 24 December 2026. The import package and the command are still `quantradar`, the environment variables `QR_…`.
> **Prepared:** 2026-11-29
> **Inputs:** `./Quant-Trading-Bot-main` (39 files) and `./Sentiment-Radar-main` (19 files). Every file was read.
> **Companions:** `.agent/tasks_ledger.json` holds the atomic tasks for Phases 1–5. `.agent/phase0/` holds the probe scripts and raw outputs behind every claim marked **observed**.
> **Baseline environment:** probes ran offline against scratch copies on Python 3.12.3, pandas 3.1.1 and numpy 2.5.5, with every network call stubbed.

## Contents

0. [Summary](#0-summary)
1. [Inventory of the existing systems](#1-inventory-of-the-existing-systems)
2. [Hermes coupling: diagnosis and decoupling plan](#2-hermes-coupling-diagnosis-and-decoupling-plan)
3. [Quant-Trading-Bot audit](#3-quant-trading-bot-audit)
4. [Target architecture and dependency stack](#4-target-architecture-and-dependency-stack)
5. [Delivery plan and task ledger](#5-delivery-plan-and-task-ledger)
6. [Decisions needed before Phase 1](#6-decisions-needed-before-phase-1)
7. [Risks, assumptions, non-goals](#7-risks-assumptions-non-goals)
- [Appendix A: probe outputs](#appendix-a-probe-outputs)
- [Appendix B: sources consulted](#appendix-b-sources-consulted)

---

## 0. Summary

**What exists today.** There are two small, readable codebases, about 6.2k lines including HTML and CSS.

- **Quant-Trading-Bot (QTB)** is a single-instrument batch backtester. It has causal indicators, four rule strategies, an LSTM, a Flask UI and 13 passing unit tests.
- **Sentiment-Radar (SR)** is a signal-only radar. Eleven free collectors feed one LLM verdict per symbol. Verdicts go to SQLite (WAL), and alerts are appended to `data/alerts_queue.txt` for an external agent to drain.

**Top findings.** All ten were observed offline (see Appendix A).

1. **QTB never exits on strategy signals.** Positions close only on stop, target, trailing stop, drawdown or end of data. In the probe, five bars of +1 kept the position open for 60 bars.
2. **QTB fills at the close of the bar that produced the signal.** This is same-bar look-ahead.
3. **QTB reports three different P&Ls for the same trade:** 480.75 in the trade log, 485.01 on the equity curve and 470.75 in cash. The trade log drops the entry commission, and the equity curve drops the end-of-data exit.
4. **The LSTM leaks, has an off-by-one, is in-sample, and never runs from the CLI.**
   - Its scaler is fit on the full series, validation bars included.
   - Its forecast is compared with the realised close of the same bar.
   - It is evaluated on the data it was trained on.
   - In `main.py` it never runs at all, even though `ml.enabled: true`. A swallowed `KeyError: 'Close'` stops it.
5. **The indicators and the three rule strategies are causal.** Their output is bit-identical when future bars are perturbed. QTB's look-ahead problems are in execution timing and ML, not in the indicator maths.
6. **"Kelly" sizing is a constant.** It hard-codes p=0.55 and b=1.5, which always gives 6.25% of equity.
7. **The radar's stop/target watcher only scans the 10 newest signal rows.** A live long signal's stop alert was missed after one 10-symbol sweep.
8. **Scraped headlines reach the LLM prompt unsanitised.** Invisible Unicode TAG payloads and "ignore previous instructions" text arrive intact, and the LLM's output then flows to an agent.
9. **The alert queue loses alerts.** It is drained by reading then truncating, with no locking or acknowledgement. Six concurrent stress runs lost between 11 and 278 of 3,000 alerts, and `alerts.delivered` is never set.
10. **QTB's Flask server runs with `debug=True` on `0.0.0.0`.** That exposes the Werkzeug debugger to the network.

**Proposal.**

- Ship one MIT-licensed distribution, `quantradar`, with a src layout, Python 3.12 or later, and uv for environments.
- Split it into six planes: `core`, `data_hub`, `radar`, `quant`, `execution` and `app`. Import contracts enforce the boundaries between them.
- Orders reach a broker only through `StrategyIntent → RiskEngine → ExecutionModeGate → OMS`. The OMS accepts only an `ApprovedOrder` capability that the RiskEngine mints.
- The default mode is SHADOW.
- Radar alerts move from a file to a transactional outbox. The outbox feeds pluggable sinks: MCP, webhook, Telegram/Discord/Slack, and a loss-free legacy JSONL sink. A Hermes drop-in bundle completes the set.

**Ask.** Confirm the architecture and the decisions in §6. Phase 1 starts after that.

---

## 1. Inventory of the existing systems

### 1.1 Sentiment-Radar

#### 1.1.1 Files (19)

| Path | Role |
|---|---|
| `radar/config.py` | `.env` loader and constants (watchlist, cadence, thresholds). Creates `data/` at import time. |
| `radar/db.py` | SQLite schema, data access and the alert queue file. |
| `radar/collectors.py` | 11 HTTP collectors, TTL cache, parallel `collect_all()`. |
| `radar/engine.py` | Context builder, sweep, fingerprint skip, alerts, trigger watcher, digest. |
| `radar/llm.py` | OpenAI-compatible verdict call, validation, level sanity checks. |
| `radar/scheduler.py` | APScheduler `BlockingScheduler` entrypoint. |
| `radar/server.py` | Flask dashboard and JSON API. |
| `radar/__init__.py` | Empty. |
| `scripts/run_radar.sh` | launchd entrypoint: a server restart loop plus the scheduler. Hard-codes an absolute path in the author's home directory. |
| `scripts/smoke_radar.py` | One **live** sweep (network and LLM) that writes signals and alerts to the real DB and queue. |
| `scripts/test_triggers.py` | Live-price trigger check. Inserts into the real DB and **drains the real alert queue**. |
| `scripts/evaluate.py` | Forward-return scoring of past signals. |
| `scripts/trump_research.py` | Ad-hoc research pass on a single coin. |
| `data/alerts_queue.txt`, `data/radar.db-wal` | Committed, 0 bytes. |
| `data/radar.db-shm` | Committed, a 32 KiB WAL index with 0 frames. `radar.db` itself is not in the archive, so there is no data. |
| `README.md`, `requirements.txt` (requests, flask, apscheduler), `.gitignore` | `.gitignore` ignores `data/*.db` but not `-wal`, `-shm` or the queue file. |
| *(no `LICENSE`)* | The code is all-rights-reserved by default until a license is added. |

#### 1.1.2 SQLite tables in `radar.db` (`radar/db.py:8-61`)

```sql
CREATE TABLE raw_items     (id INTEGER PRIMARY KEY AUTOINCREMENT, source TEXT NOT NULL, fetched_at REAL NOT NULL, payload TEXT NOT NULL);
CREATE TABLE signals       (id INTEGER PRIMARY KEY AUTOINCREMENT, created_at REAL NOT NULL, symbol TEXT NOT NULL, asset_class TEXT NOT NULL,
                            action TEXT NOT NULL, conviction REAL NOT NULL, thesis TEXT, hold_window TEXT, entry REAL, stop REAL, target REAL,
                            catalysts TEXT, risks TEXT, model TEXT, raw_json TEXT);
CREATE TABLE alerts        (id INTEGER PRIMARY KEY AUTOINCREMENT, created_at REAL NOT NULL, kind TEXT NOT NULL, title TEXT NOT NULL,
                            body TEXT NOT NULL, delivered INTEGER DEFAULT 0);
CREATE TABLE context_fp    (symbol TEXT PRIMARY KEY, fingerprint TEXT NOT NULL, price REAL, updated_at REAL NOT NULL);
CREATE TABLE mention_counts(id INTEGER PRIMARY KEY AUTOINCREMENT, created_at REAL NOT NULL, ticker TEXT NOT NULL, count INTEGER NOT NULL);
CREATE TABLE trigger_fired (signal_id INTEGER NOT NULL, kind TEXT NOT NULL, fired_at REAL NOT NULL, PRIMARY KEY (signal_id, kind));
CREATE INDEX idx_signals_symbol  ON signals(symbol);
CREATE INDEX idx_signals_created ON signals(created_at);
CREATE INDEX idx_mentions_ticker ON mention_counts(ticker, created_at);
```

| Table | Written by | Read by | Retention (`prune`, 04:10 daily, then `VACUUM`) |
|---|---|---|---|
| `raw_items` | `collect_all`, with `source` set to `kraken_ticker`, `alpaca_bars`, `alpaca_snap`, `congress`, `gnews` or `arctic_shift`. The payload is JSON. | `scripts/evaluate.py` | 7 days |
| `signals` | `engine.sweep`. `catalysts`/`risks` are JSON arrays and `raw_json` is the full verdict. | dashboard, API, fingerprint skip, trigger watcher, digest, evaluate | 180 days |
| `alerts` | `db.queue_alert`, with `kind` set to `signal`, `trigger` or `digest`. `delivered` is never updated (observed, RP6). | dedupe queries (`alert_recent`, `alerts_for_kind_since`) | 30 days |
| `context_fp` | `engine.sweep`. The fingerprint is the first 16 hex characters of a SHA-256. | `engine.sweep` | **Dropped and recreated by every `db.init()`** (`db.py:74-81`; RP4) |
| `mention_counts` | `engine.sweep` | `build_context`: the 24 h average, excluding the last 10 min | 30 days |
| `trigger_fired` | `check_triggers`, with `kind` set to `stop_<id>` or `target_<id>` | `check_triggers` | 180 days |

**Connection behaviour.**

- `init()` sets `PRAGMA journal_mode=WAL`.
- Every helper opens a new connection. `with conn:` commits but does not close it, so the code relies on garbage collection.
- The Python default 5 s busy timeout applies.
- Timestamps are epoch-second floats, with UTC implied.

#### 1.1.3 Configuration and environment (`radar/config.py`)

Environment variables come from the process environment first. Then a hand-rolled `.env` parser fills in values, and it never overrides one already set (`config.py:9-20`).

| Variable | Default | Use |
|---|---|---|
| `DEEPSEEK_API_KEY` | `""` | Bearer token for the LLM endpoint |
| `DEEPSEEK_BASE_URL` | `https://flash.luminal.cloud/v1` | OpenAI-compatible base URL |
| `DEEPSEEK_MODEL` | `deepseek-ai/DeepSeek-V4.1-Flash` | Model id |
| `ALPACA_API_KEY`, `ALPACA_SECRET_KEY` | `""` | Alpaca market-data headers. When they are empty, equity prices are silently absent. |

**Constants.**

| Group | Values |
|---|---|
| Paths and serving | `DB_PATH=data/radar.db`, `ALERT_QUEUE=data/alerts_queue.txt`, `HOST=127.0.0.1`, `PORT=8505` |
| Cadence | `SWEEP_INTERVAL=900` s, `TRIGGER_INTERVAL=300` s, `CONGRESS_REFRESH=86400` (**unused**), `DIGEST_HOUR=9` (host-local time) |
| Watchlist and sources | `CRYPTO=[BTC,ETH,SOL,XRP,DOGE]`, `EQUITIES=[NVDA,AVGO,TSM,AMD,VRT,SMCI,PLTR,LMT,RTX,SPY,QQQ]`, `SUBREDDITS=[wallstreetbets,stocks,CryptoCurrency,Solana]`, 6 `NEWS_KEYWORDS` |
| Thresholds and LLM limits | `ALERT_CONVICTION=0.6`, `MAX_RETRIES=2`, `LLM_MAX_TOKENS=800`, `LLM_TIMEOUT=90` |
| Engine | `SKIP_STALE_SECONDS=5400`, `DIGEST_GUARD_SECONDS=72000`. The backdrop is BTC/ETH for crypto and SPY/QQQ for equities. |

**README drift.**

- The README lists StockTwits and Google Trends as sources. Neither is implemented.
- The README says news is swept hourly and congressional trades daily. In the code, both run in every 15-minute sweep, behind a 10-minute news cache and a 6-hour congress cache.

#### 1.1.4 HTTP routes (`radar/server.py`, Flask on `127.0.0.1:8505`, started separately)

| Method and path | Response |
|---|---|
| `GET /` | HTML dashboard (Jinja, autoescaped) built from the latest 300 signals grouped by symbol. Refreshes itself every 300 s. |
| `GET /health` | `{"ok": true, "signals": <=5, "last_signal_age_s": int or null}` |
| `GET /api/signals` | The latest 50 `signals` rows, every column including `raw_json`. No auth, no pagination, no filters. |

#### 1.1.5 Collectors (`radar/collectors.py`)

| Function | Endpoint | Key | TTL | Persisted as |
|---|---|---|---|---|
| `kraken_snapshot` | `api.kraken.com/0/public/Ticker` | none | 60 s | `kraken_ticker` |
| `kraken_ohlc` | `/0/public/OHLC` (60-min bars, last 6) | none | 300 s | not persisted |
| `congress_recent` | `congressinfor-production.up.railway.app/trades/recent` (**third-party, unofficial**) | none | 6 h | `congress` |
| `gnews` | `news.google.com/rss/search` | none | 600 s | `gnews` |
| `reddit_posts` | `arctic-shift.photon-reddit.com/api/posts/search` | none | 900 s | `arctic_shift` |
| `reddit_comments` | `…/api/comments/search` | none | 900 s | not persisted (counts only) |
| `alpaca_bars` | `data.alpaca.markets/v2/stocks/{s}/bars` (1Hour, 5 bars, raw) | paper keys | 600 s | `alpaca_bars` |
| `alpaca_snapshot` | `…/snapshot?feed=iex` | paper keys | 60 s | `alpaca_snap` |
| `fear_greed` | `api.alternative.me/fng` | none | 600 s | not persisted |
| `coingecko_global` | `api.coingecko.com/api/v3/global` | none | 600 s | not persisted |
| `polymarket_top` | `gamma-api.polymarket.com/events` | none | 900 s | not persisted |

- `collect_all()` fans out over 8 threads and tries each source twice.
- It swallows every exception without logging (`collectors.py:416-420`).
- Ticker matching is substring-based (`collectors.py:52-59`).

#### 1.1.6 LLM verdict contract (`radar/llm.py`)

**Input.**

- The system prompt (`llm.py:16-29`) says: signal-only; use only the provided data; default to `none`; directional calls need two independent source types; levels must be direction-consistent.
- The user prompt is `SYMBOL: {sym} ({asset_class})\n\nCONTEXT:\n{context}\n\n{schema hint}`.

**Request.**

- The call is `POST {base}/chat/completions` with `response_format: {"type": "json_object"}`, `temperature: 0` and `max_tokens: 800`.
- If the content is empty or `finish_reason` is `length`, `max_tokens` doubles to at least 1,600.
- It makes up to 3 attempts, each with a 90 s timeout.

**Output.**

- Validated: `action` is one of `long`, `short`, `hold` or `none`; `conviction` is in [0, 1]; `thesis` and `hold_window` are required.
- `entry`, `stop` and `target` are all set to null unless they are direction-consistent.
- `suggested_max_pct` is clamped to [0.5, 2.0] for directional calls. This is LLM-generated position sizing that ends up in alerts.
- The code adds `symbol`, `asset_class` and `model`.
- Not validated: the types of `catalysts` and `risks`. `conviction` also accepts booleans.

#### 1.1.7 Engine and scheduler

**Sweep.** It runs every 15 minutes, and once at boot.

1. Collect from all sources.
2. Count mentions.
3. Build a context per symbol.
4. Fingerprint the context. This is a SHA-256 of the context minus the price, volume, backdrop, mention and previous-signal lines.
5. Skip the LLM if the fingerprint is unchanged, the previous signal is under 90 minutes old, and the price has moved less than 1%.
6. Otherwise make 4 parallel LLM calls.
7. Insert the signal.
8. Queue an alert if the call is long or short with conviction ≥ 0.6, and no alert for the same symbol and direction went out in the last 6 hours.

**`check_triggers` (every 5 min).**

- It scans the **latest 10 signal rows**, keeping directional signals under 3 days old.
- It checks direction-aware stop/target touches against Kraken or Alpaca snapshots.
- It queues one alert per (signal, kind).

**`daily_digest` (09:00 host-local).**

- It skips if a digest already went out in the last 20 hours.
- It reports movers, Fear & Greed, global crypto market cap and BTC dominance, the top 3 Polymarket events, and the top 3 directional signals of the last 24 hours.

**`prune` (04:10).** Applies the retention periods from §1.1.2, then runs `VACUUM`.

### 1.2 Quant-Trading-Bot

#### 1.2.1 Files (39)

| Path | Role |
|---|---|
| `quant_trading_bot/data/loader.py` | yfinance download, CSV cache, `Close_{TICKER}` column suffixing |
| `indicators/technical.py` | SMA, EMA, RSI, MACD, Bollinger Bands, ATR, ADX, `add_all_indicators` |
| `strategies/base.py, momentum.py, mean_reversion.py, trend_following.py, ensemble.py` | The `Strategy` ABC and four strategies |
| `ml/lstm_model.py`, `ml/lstm_strategy.py` | Keras LSTM predictor and its strategy adapter |
| `risk/manager.py` | Sizing, stops, drawdown halt, `PortfolioState` |
| `backtester/engine.py`, `backtester/metrics.py` | Per-bar loop, trade log, metrics |
| `visualization/dashboard.py` | Matplotlib PNGs and Plotly HTML |
| `utils/config.py`, `utils/logging.py` | YAML loader with `${VAR}` substitution, root logger |
| `main.py` | CLI pipeline |
| `tests/test_core.py` | 13 tests |
| `notebooks/example_walkthrough.py` | Script demo (needs the network) |
| `app/server.py`, `app/index.html`, `app/static/js/app.js`, `app/static/css/styles.css` | Flask web UI |
| `scripts/engine_sanity_check.py` | Four hand-computed accounting cases |
| `configs/config.yaml`, `requirements.txt`, `README.md`, `LICENSE` (MIT, 2025), `.gitignore` | Configuration, dependencies and docs |
| 11 × `__init__.py` | Re-exports. `app/__init__.py` is empty. |

#### 1.2.2 YAML configuration (`configs/config.yaml`)

| Section | Keys and defaults |
|---|---|
| `data` | `tickers [AAPL, MSFT, GOOGL, AMZN, NVDA, TSLA, META, JPM]`, `period "2y"`, `interval "1d"`, `cache_dir "data/cache"` |
| `indicators` | `sma_fast 20`, `sma_slow 50`, `ema_fast 12`, `ema_slow 26`, `rsi_period 14`, `macd_signal 9`, `bb_period 20`, `bb_std 2.0`, `atr_period 14`, `adx_period 14` |
| `strategies.momentum` | `lookback 20`, `threshold 0.02`, `short_threshold -0.02` (**unused**) |
| `strategies.mean_reversion` | `rsi_oversold 30`, `rsi_overbought 70`, `bb_threshold 0.05` |
| `strategies.trend_following` | `fast_ma 20`, `slow_ma 50` (**metadata only, see ST3**), `adx_threshold 25` |
| `risk` | `initial_capital 100000`, `position_sizing "kelly"`, `kelly_fraction 0.25`, `fixed_fraction 0.10`, `max_position_pct 0.20`, `stop_loss_pct 0.05`, `take_profit_pct 0.15`, `trailing_stop_pct 0.07`, `max_drawdown_pct 0.20` |
| `backtest` | `commission 0.001`, `slippage 0.0005`, `risk_free_rate 0.02`, `trading_days_per_year 252` |
| `ml` | `enabled true`, `model "lstm"` (unused), `lookback 60`, `train_split 0.80`, `epochs 30`, `batch_size 32`, `learning_rate 0.001`, `hidden_units 64`, `dropout 0.2`, `early_stopping_patience 5` |
| `visualization` | `output_dir`, `save_format` and `show_in_notebook` are unused. Only `plotly_dashboard true` is read. |

**Environment.** Nothing is required. `${VAR}` placeholders are substituted when the variable is set and otherwise left verbatim (`utils/config.py:22-31`).

#### 1.2.3 HTTP routes (`app/server.py`, Flask on `0.0.0.0:8501` with `debug=True`)

| Method and path | Request → response |
|---|---|
| `GET /` | `index.html` |
| `GET /plots/<path:filename>` | Files from `results/plots/` (CLI artifacts) |
| `POST /api/backtest` | Request: `{tickers: "A,B", period, strategies[], initial_capital, position_sizing, stop_loss, take_profit}`. Response: `{success, results[], trades{}, plots[], summary}`. |
| `GET /api/data/<ticker>?period=` | OHLCV plus indicator records |
| `POST /api/download` | Request: `{results[]}`. Response: a CSV attachment. |

#### 1.2.4 Strategy interface

```python
class Strategy(ABC):
    metadata: StrategyMetadata  # name, family, description, parameters

    @abstractmethod
    def generate_signals(
        self, df: pd.DataFrame, ticker: str = ""
    ) -> pd.Series: ...  # values in {-1, 0, +1}, whole history at once
```

| Strategy | Rule |
|---|---|
| `MomentumStrategy(lookback, threshold)` | `close.pct_change(lookback)` beyond ±threshold |
| `MeanReversionStrategy(rsi_oversold, rsi_overbought, bb_threshold)` | Long when RSI or %B is at its low extreme; short when either is at its high extreme. Short wins if both fire. |
| `TrendFollowingStrategy(fast_ma, slow_ma, adx_threshold)` | `SMA_fast` vs `SMA_slow` (precomputed columns) when ADX is above the threshold |
| `EnsembleStrategy(strategies, min_agreement)` | +1 if the vote sum ≥ `min_agreement`; −1 if it is ≤ −`min_agreement`. `main.py` uses Momentum and TrendFollowing with `min_agreement=1`. |
| `LSTMStrategy(predictor, threshold)` | Long only: `(pred − close) / close > threshold` |

Column contract: OHLCV and indicator columns are suffixed `_{TICKER}`. For example, `Close_AAPL`, `RSI_AAPL`.

#### 1.2.5 ML model inputs and outputs (`LSTMPricePredictor`)

- **Features.** The model takes `[close, ret_1, ret_5, vol_10]` as a T×4 matrix. Each column is z-scored with the mean and std of **the whole series passed to `fit`**.
- **Windows and target.** Windows are `lookback` (60) rows long. The target is the normalised close of the bar right after the window.
- **Network.** `LSTM(64) → Dropout(0.2) → Dense(32, relu) → Dense(1)`, trained with Adam (1e-3) on MSE. EarlyStopping uses patience 5 and restores the best weights, validated on the last 20%.
- **Output.** `predict(close)` returns a Series of de-normalised predicted closes, indexed from bar `lookback` onward.
- **Persistence.** A Keras model plus a JSON sidecar holding lookback, units, dropout, learning rate and the scaler's mean and std.

#### 1.2.6 Backtester and metrics contract

`Backtester(strategy, risk_manager, commission, slippage, risk_free_rate, trading_days_per_year, exit_cooldown_bars=2).run(df, ticker)` returns a `BacktestResult` with these fields:

- `equity`, `returns` and `positions`.
- `trades`, with columns `entry_date, exit_date, side, entry_price, exit_price, qty, pnl, return_pct, reason`.
- `metrics`, `strategy_name`, `ticker` and `params`.

**Metrics.** Total return, CAGR, Sharpe (ddof=0, over `rf/252`), Sortino, Calmar, max drawdown and its duration in bars, volatility, win rate, profit factor, average trade, trade count, and exposure.

#### 1.2.7 CLI

```
python -m quant_trading_bot.main [--config PATH] [--tickers ...] [--strategies Momentum MeanReversion TrendFollowing Ensemble] [--lstm | --no-lstm] [--output results]
```

It prints console summaries, writes PNGs and a Plotly HTML file per run, and writes `results/summary.json`.

### 1.3 Baseline: what runs today

- **QTB tests.** `pytest quant_trading_bot/tests` reports 13 passed. `scripts/engine_sanity_check.py` reports all checks passed, but case 3 passes only by coincidence (see C1). This all works on pandas 3.1.1, numpy 2.5.5 and Python 3.12.
- **SR tests.** No offline tests exist. `smoke_radar.py` and `test_triggers.py` need the live network and write to the production DB and queue.
- **Probes.** `.agent/phase0/probe_qtb.py` (QP1–QP9) and `.agent/phase0/probe_sr.py` (RP1–RP6) back the findings below. Their outputs are in Appendix A.

---

## 2. Hermes coupling: diagnosis and decoupling plan

### 2.1 Diagnosis

**The radar contains no reference to Hermes**: no import, no config key, no string. The coupling is implicit. It is a file-drop contract plus content shaped for chat.

| # | Coupling | Evidence | Consequence |
|---|---|---|---|
| H1 | Delivery means appending JSONL `{"kind","title","body"}` to `data/alerts_queue.txt`. The consumer is whoever calls `drain_queue()`, which reads and then truncates. | `db.py:217-241`. The radar itself never calls `drain_queue`. | The consumer must share the host and filesystem. There is no network API for alerts. |
| H2 | At-most-once delivery with loss and no acknowledgement. | Drain race: 11–278 of 3,000 lost (RP5). `alerts.delivered` is never set (RP6). Queue lines carry no DB id. | Lost or duplicate alerts can't be detected or redelivered. |
| H3 | The "trigger schema" is prose. | Titles are `Signal: {SYM} {LONG or SHORT} (conviction NN%)`, `Stop touched: {SYM}`, `Target reached: {SYM}` and `Daily radar digest`. Levels are embedded in body text. Dedupe depends on the title format through a `LIKE` in `db.alert_recent` (`db.py:190-197`). | Consumers must regex-parse prose. A copy change breaks dedupe. |
| H4 | Content is pre-rendered for a human chat recipient. | Bodies contain thesis, hold window, levels and `Suggested max risk: X% of portfolio`, which is LLM sizing (`engine.py:193-197`). The digest is one pre-formatted message at 09:00 host-local time. The README states that a person executes trades manually from these alerts. | Presentation lives in the engine. Sizing advice for real money comes from an LLM. |
| H5 | The trust boundary is not marked. | Scraped titles reach the LLM unsanitised (RP2), and the LLM's thesis goes verbatim into alerts. | This is an indirect prompt-injection relay into whatever agent reads the queue. Such agents often hold shell, repo or cloud tools. |
| H6 | Lifecycle coupling. | Both the server and the scheduler call `db.init()`, which wipes `context_fp` (RP4). The smoke and trigger scripts write to and drain the live queue. | A test run on the consumer side can swallow real alerts. Every restart costs extra LLM calls. |

### 2.2 What a Hermes-compatible replacement must satisfy

These points come from the Hermes Agent MCP documentation (Nov 2026):

- **Where servers are declared.** MCP servers go under `mcp_servers:` in `~/.hermes/config.yaml`.
  - Stdio entries take `command`, `args`, `env` and `cwd`.
  - HTTP entries take `url`, `headers`, `timeout`, `connect_timeout` and an optional `auth: oauth`.
- **Environment.** Stdio servers get a filtered environment, so credentials must be passed explicitly in `env`.
- **Tool filtering and naming.** `tools.include` and `tools.exclude` filter tools, and tools register as `mcp_<server>_<tool>`.
- **TAG stripping.** Hermes strips Unicode TAG characters from tool results. That is helpful, but it is specific to one client, so our server sanitises regardless.
- **Skill format.** Skills follow the agentskills.io `SKILL.md` format.
  - `name`: 1–64 characters, lowercase letters, digits and hyphens. No leading, trailing or doubled hyphen. Must match the directory name.
  - `description`: 1–1024 characters.
  - Optional fields: `license`, `compatibility` (≤ 500 characters), `metadata` and `allowed-tools`.

### 2.3 Decoupling plan

1. **Typed contracts.** Define Pydantic models `RadarSignal` (`radar.signal.v1`) and `RadarAlert` (`radar.alert.v1`).
   - **`RadarAlert` fields.**
     - Identity and type: `alert_id` (a ULID) and `kind` (`signal`, `trigger` or `digest`).
     - Signal content: `symbol`, `direction`, `conviction`, `levels` and a sanitised `thesis`.
     - `trigger`: `STOP` or `TARGET`, the level, the observed price and `crossed_at`.
     - `provenance`: collector ids, content hashes, the synthesizer and model, and the prompt hash.
     - Timing: `as_of` and per-source freshness.
     - `track_record`, taken from persisted evaluations: n, hit rate net of fees, PSR, and `n_unscored` (elapsed signals with no recorded price, shown next to n, also when none is scored yet). This lets human recipients see the evidence behind each alert.
   - **No sizing in alerts.** `suggested_max_pct` is dropped from alerts and never read by the RiskEngine. It survives only as an advisory `llm_suggested_max_pct` field in DETAILED dossiers.
2. **Transactional outbox.**
   - In the same transaction as the signal, the engine writes `alerts` plus one `alert_deliveries(alert_id, sink, status, attempts, next_attempt_at, last_error, delivered_at)` row per enabled sink.
   - An `AlertDispatcher` publishes a `RadarAlertEvent` on the event bus.
   - Each sink acknowledges its own deliveries. The result is at-least-once delivery with an idempotent `alert_id`.
3. **Egress sinks.** These are plugins, discovered through the `quantradar.sinks` entry point.
   - `McpSink`: pull-based, through `radar_get_alerts` with a server-side cursor per consumer.
   - `WebhookSink`: a JSON POST with an `X-Holdout-Signature` HMAC-SHA256 header and exponential backoff.
   - `TelegramSink`, `DiscordSink` and `SlackSink`: rendering templates live in the sinks, not in the engine.
   - `JsonlCompatSink`: keeps the legacy file contract. Lines keep `kind`, `title` and `body`, and gain `alert_id` and `schema`. Writes happen under `flock`. Draining goes through `quantradar radar drain-queue`, which takes the same lock, so RP5 cannot recur.
4. **Agent-agnostic MCP server.** See §4.7.
5. **`integrations/hermes/`.** This folder contains:
   - `skills/quantradar-radar/SKILL.md`.
   - `config.snippet.yaml`, with stdio and HTTP variants and a read-only `tools.include` list.
   - `MIGRATION.md`, covering the move from the queue file to MCP.

   Core code never imports or names Hermes. A test proves the radar runs with no Hermes files or environment present.
6. **Side-effect hygiene.** `init()` becomes idempotent, using numbered migrations and never `DROP`. Every script that touches live systems becomes a CLI command whose tests run with `--offline --fixtures`.

Illustrative snippet (validated offline in P2-15):

```yaml
mcp_servers:
  quantradar:
    command: "quantradar"
    args: ["mcp", "serve", "--transport", "stdio", "--read-only"]
    env:
      QUANTRADAR_DATA_DIR: "${QUANTRADAR_DATA_DIR}"
    tools:
      include: [radar_query_signals, radar_get_asset_dossier, radar_get_market_regime, radar_get_alerts]
  # Remote alternative:
  # quantradar_http:
  #   url: "http://127.0.0.1:8000/mcp"
  #   headers: { Authorization: "Bearer ${QUANTRADAR_MCP_TOKEN}" }
  #   timeout: 60
```

Hermes registers these tools as `mcp_quantradar_radar_query_signals` and so on. Its `trust:` key is mentioned but not fully documented, so check it before adding it to the shipped snippet.

### 2.4 Migration path for an existing install

1. Run `quantradar radar migrate --from <old>/data/radar.db`. It imports `signals`, `alerts`, `mention_counts` and `trigger_fired`, and is tested against a fixture DB built from the legacy DDL.
2. Run with `JsonlCompatSink` on, so the current queue consumer keeps working, now without loss.
3. Point the agent at `radar_get_alerts`, or enable `TelegramSink`. Then turn the compat sink off.

### 2.5 Other radar defects to fix during the port

| ID | Finding | Evidence |
|---|---|---|
| R1 | The trigger watcher scans only the 10 newest rows, so a live stop alert was missed | `engine.py:206`; RP1 |
| R2 | Ticker matching has false positives (the DOGE agency, the RTX GPU, Spanish "sol") and misses when punctuation follows a ticker ("NVDA's", "AMD,") | `collectors.py:52-59`; RP3 |
| R3 | Collector errors are swallowed, and there is no per-source health | `collectors.py:416-420` |
| R4 | `evaluate.py` has four problems: it measures returns from the LLM's `entry` instead of the market price at signal time; it skips signals whose levels were nulled, which is selection bias; it can't see past 7 days because of `raw_items` retention; and it doesn't persist its results | `evaluate.py:65-82`; `db.py:206` |
| R5 | The digest fires at 09:00 **host-local** time, which shifts on UTC servers and containers | `scheduler.py:22` |
| R6 | There is no content dedupe, so full payloads are re-inserted on every sweep | `collectors.py:441-466` |
| R7 | `conviction` validation accepts booleans, and the list fields are untyped | `llm.py:53-55` |
| R8 | There is no LICENSE. The README and scripts contain personal details (the recipient, an absolute home path) that should be scrubbed before the code is published. | repo root; `run_radar.sh:5` |

---

## 3. Quant-Trading-Bot audit

Severity: **High** means the issue invalidates results or is unsafe. **Med** means it is materially misleading. **Low** means hygiene. The ledger task IDs are in the Fix column.

### 3.1 Look-ahead and leakage

| ID | Sev | Finding | Evidence | Fix |
|---|---|---|---|---|
| L1 | High | Same-bar close fills: a signal computed from `close[t]` executes at `close[t]` | `engine.py:135-151`; QP3 | Fill at the next bar's open by default, with a configurable `fill_timing` (P3-04) |
| L2 | Med | Stops and targets are checked on closes only and filled at the close. There is no intrabar high/low and no gap handling. | `engine.py:125`; `manager.py:112-154` | Intrabar stop/limit simulation with gap rules (P3-04) |
| L3 | High | The LSTM scaler is fit on the full series, validation included. When only bars ≥ 260 changed, the close mean moved from 78.55 to 85.59. | `lstm_model.py:111-114`; QP7 | A scaler fit inside each training fold only (P3-07) |
| L4 | High | LSTM off-by-one: the prediction for bar t, made from data up to t−1, is compared with the realised `close[t]`. The rule reads the sign of the forecast error, not the next bar's direction. | `lstm_model.py:79-88,145-156`; `lstm_strategy.py:50-55`; QP7 | A t+1 target forecast from data up to t (P3-07) |
| L5 | High | The LSTM is evaluated in-sample: it is trained on the full history and backtested on that same history. Its predictions are cached and reused for every ticker. | `main.py:151-164`; `lstm_strategy.py:47-48` | Purged walk-forward training (P3-07) |
| L6 | High | The LSTM path is dead in the CLI. `per_ticker[...]["Close"]` raises a `KeyError` that is swallowed, even though `ml.enabled: true`. | `main.py:158,165-166`; QP8 | (P3-07) |
| L7 | Med | `auto_adjust=True` back-adjusts prices, so past price levels embed later dividends and splits. That is fine for returns but wrong for absolute stops, collars and notional values. | `loader.py:95-101` | Raw prices plus point-in-time corporate actions (P1-11) |
| L8 | Med | The cache key `{ticker}_{interval}_{period}.csv` has no as-of date. A "2y" window freezes at the first download, so runs aren't reproducible. | `loader.py:78-80` | Point-in-time store with knowledge timestamps (P1-11) |
| L9 | Med | Survivorship and selection bias: the default universe is today's mega-caps. | `config.yaml:13-21` | Universes with membership intervals. A biased universe caps certification at WARN (P1-12, P3-11). |
| L10 | (none) | Indicators and the three rule strategies are **causal**: the prefix is bit-identical at 4 cut points when future bars are perturbed. | QP4 | Lock this in with VR-1 tests (P3-06) |
| L11 | Low | RSI returns 50 when the average loss is 0 (it should be 100). ADX double-smooths TR, which contradicts the "matches TA-Lib" docstring. | `technical.py:43-45,125-126`; QP5 | (P3-03) |

### 3.2 Costs, fills and accounting

| ID | Sev | Finding | Evidence | Fix |
|---|---|---|---|---|
| C1 | High | **One trade, three P&Ls.** The trade log omits the entry commission. The end-of-data liquidation updates cash but not the equity curve or returns. The sanity check's case 3 passes only because its hand calculation, which uses raw prices and both commissions, happens to land within tolerance. | `engine.py:164-169,249-255`; QP1 (480.75 / 485.01 / 470.75) | A reconciliation invariant: trade P&L, equity change and cash change must all match (P3-04) |
| C2 | Med | The cost model is a flat 10 bps commission plus 5 bps slippage. That is non-zero, which is good. But there is no spread, no size or volume impact, no short borrow fee, no crypto funding, no minimums and no lot sizes. | `config.yaml:79-80`; `engine.py:209,246` | `CostModel` (P3-05) |
| C3 | Med | Annualisation is fixed at 252 for every interval and asset, including 1h bars and 24/7 crypto | `config.yaml:82`; `dashboard.py:118,207` | Calendar-aware periods (P3-04) |
| C4 | Low | Exposure is the share of bars with non-zero returns. Profit factor is `inf` when there are no losses, which is a JSON hazard. | `metrics.py:115,126` | (P3-10) |

### 3.3 Strategy semantics

| ID | Sev | Finding | Evidence | Fix |
|---|---|---|---|---|
| ST1 | High | **Strategy exits are ignored.** The engine acts only when flat, so positions close only on stop, target, trailing stop, drawdown or end of data. | `engine.py:145-151`; QP2 (5 bars of +1 → 60 bars held) | The signal becomes the target position (P3-02, P3-04) |
| ST2 | Med | The ensemble's docstring says majority vote, but the code takes the vote sum ≥ `min_agreement`, and `min_agreement=1`. Any single vote therefore opens a position. | `ensemble.py:12-17,41-44`; `main.py:68-71` | An explicit `vote` setting: `majority`, `unanimous` or `any` (P3-02) |
| ST3 | Med | **Parameters that don't parameterise.** TrendFollowing's `fast_ma`/`slow_ma` are metadata only, because signals use `SMA_fast`/`SMA_slow` from the `indicators` section. `momentum.short_threshold` is unused. Optimising these would inflate the trial count with no-op variants. | `trend_following.py:43-44`; `config.yaml:51,57-58` | Params own their features, and a test fails if a param doesn't change the output (P3-02) |
| ST4 | Med | The interface works on the whole history at once (`generate_signals(df)`), so the same code can't run bar by bar in shadow, paper or live mode. There is no warm-up declaration and no state. | `strategies/base.py:35` | An event-driven base with vectorised parity (P3-01) |

### 3.4 Risk management

| ID | Sev | Finding | Evidence | Fix |
|---|---|---|---|---|
| K1 | High | "Kelly" sizing hard-codes p=0.55 and b=1.5, which always gives 6.25% of equity | `manager.py:82-107`; QP6 | Sizing moves to allocators fed by estimated statistics (P3-12) |
| K2 | High | There is no per-order notional cap, no gross/net exposure limit, no sector or asset cap, no daily loss limit, no order-rate limit, no price collar and no open-position cap. The drawdown halt is evaluated only while a position is open, and only on closes. | `manager.py:112-121` | `RiskEngine` (P4-02) |
| K3 | Med | State is single-instrument. Every ticker × strategy backtest gets the full capital, and there is no portfolio view. | `engine.py:54`; `main.py:182-203` | Portfolio accounting (P3-04) |
| K4 | Low | The docstring says `RiskManager` is side-effect-free, but `check_exit` mutates the trailing extremes and the halt state | `manager.py:3-6,112-154` | (none) |

### 3.5 Throughput and concurrency

| ID | Sev | Finding | Evidence | Fix |
|---|---|---|---|---|
| T1 | Med | The per-bar Python loop writes through pandas `.loc`. It manages about 9k bars/s on one thread: 20,000 bars took 2.0–2.3 s. Runs are serial across tickers × strategies, and the web handler runs backtests synchronously. | `engine.py:111-162`; `main.py:182-203`; `server.py:60-245`; QP9 | A numpy event loop targeting ≥ 100k bars/s, plus a process-pool research runner (P3-04, P3-13) |

At today's speed, a modest study is impractical. For example, 50 parameter sets × 15 CPCV splits × 10 years of daily bars × 100 symbols is about 190M bar-steps. That is roughly 6 hours on one thread today, and minutes at the target speed with 8 workers.

### 3.6 Live-execution gap

The bot is missing everything needed for live trading:

- broker adapters
- an order model and order lifecycle
- execution modes
- persisted orders and positions
- reconciliation against broker state
- any kill switch beyond the backtest halt flag

### 3.7 Web and security

| ID | Sev | Finding | Evidence |
|---|---|---|---|
| W1 | High | Flask runs with `debug=True` on `0.0.0.0:8501`, so the Werkzeug interactive debugger is reachable from the LAN | `app/server.py:358-361` |
| W2 | Med | A user-supplied ticker becomes a component of the cache path without validation | `server.py:64,75` → `loader.py:78-80` |
| W3 | Med | The UI builds HTML with unescaped `innerHTML` for strategy, ticker and trade fields. This is self-XSS today and becomes stored XSS once scraped radar text is shown. | `app.js:204-229,238-253,331-339` |
| W4 | Low | The "has plot" link points to stale CLI artifacts from earlier runs with other parameters | `server.py:166-168` |
| W5 | Low | Plotly and Google Fonts load from CDNs, which breaks offline use and conflicts with a strict CSP | `index.html:7-11` |
| W6 | Low | Several mismatches. The pipeline is duplicated between `main.py` and `server.py`. The README calls the UI Streamlit, but it is Flask. The UI's trade badges expect buy/sell, but the engine emits long/short. The dashboard PNG fails on `exit_time` (QP8). | `server.py:100-144`; `README.md:25`; `app.js:329-330`; `dashboard.py:68` |

### 3.8 Packaging, config and tests

| ID | Finding | Evidence |
|---|---|---|
| PK1 | There is no `pyproject.toml` and the requirements are unpinned. TensorFlow is mandatory in requirements but optional in code. `scipy`, `seaborn` and `jupyter` are declared but never imported. | `requirements.txt` |
| PK2 | The config is an untyped dict, and an unset `${VAR}` is left verbatim. Unused keys are listed in §1.2.2. | `utils/config.py:22-31` |
| PK3 | `_validate` de-duplicates into a local variable and then discards it | `loader.py:124-125` |
| PK4 | The 13 tests check shapes and types only. Nothing covers look-ahead, accounting reconciliation, the LSTM, metric correctness or the server. | `tests/test_core.py` |

---

## 4. Target architecture and dependency stack

### 4.1 Principles

1. **Offline-first.** Every test, CI job and demo runs on fixtures or synthetic data, with no keys and no network. Two layers enforce it: an in-process guard (sockets, `_socket`, DNS, curl_cffi), installed from source by `tests/__init__.py`, which every test module imports whatever config file, conftest or plugin options pytest was given, and completed by the dev-only `qr_netguard` pytest plugin (`tools/pytest-qr-netguard`: proxies dropped, Python subprocesses guarded through `sitecustomize`, per-test checks of the guard and the `network` marker); and in CI a sandbox for every step after the install (`scripts/ci_offline.sh`): a throwaway user with no way back to root, its own network (loopback only), mount, PID, IPC and UTS namespaces, every file of the machine read-only and nothing left behind, which also stops C clients, non-Python subprocesses and deliberate code. The in-process layer stops accidents, not deliberate code.
2. **Point-in-time by construction.** Data access requires an `as_of_timestamp`. Strategies receive a `BarContext` that cannot index the future.
3. **Deterministic firewall.** Probabilistic components (LLM synthesizers, MCP clients, ML models) can emit signals and proposals, never orders. Five layers enforce this (§4.4): import contracts, a capability token, the execution-mode gate, the kill switch and the audit chain.
4. **One strategy code path** across backtest, shadow, paper and live.
5. **Evidence before capital.** A PASS/WARN/FAIL certification is stored per strategy version. LIVE refuses uncertified strategies unless an override is logged with a reason.
6. **Small plugins behind Protocols,** discovered through entry points: `quantradar.collectors`, `.sinks`, `.strategies`, `.allocators`, `.brokers`, `.data_providers` and `.llm_providers`. Core never imports an optional extra at module import time.

### 4.2 Repository layout

```
quantradar/                              # git root (this workspace)
├── pyproject.toml   uv.lock   LICENSE (MIT)   README.md   CONTRIBUTING.md   SECURITY.md   SPEC.md   CLAUDE.md   THIRD_PARTY_NOTICES.md
├── .claude/settings.json   .claude/hooks/{guard_bash.py, guard_write.py, _patterns.py}   (human-changed only)
├── .agent/{tasks_ledger.json, reviews/, phase0/, guardrail-proposals/<round>/}
├── .github/{CODEOWNERS, workflows/{ci.yml, image.yml}}
├── scripts/{scan_secrets.py, check_contracts.py, check_guardrails.py, lock_guardrails.sh, ci_offline.sh, ci_sandbox.py, assert_offline.py}
├── tools/pytest-qr-netguard/            # the qr_netguard pytest plugin (dev dependency, human-changed only)
├── config/{quantradar.example.yaml, env.example, risk.yaml, certification.yaml}
├── schemas/                             # exported JSON Schemas of every event/contract (CI-checked)
├── docs/{design.md, data-terms.md, brokers/, img/}
├── src/quantradar/
│   ├── core/        config.py events.py types.py bus.py audit.py proposals.py clock.py ids.py logging.py
│   │                storage/{sqlite.py, lake.py, locks.py}
│   ├── data_hub/    provider.py pit_store.py universe.py synthetic.py
│   │                connectors/{base.py, yahoo.py, stooq.py, ccxt_public.py, edgar.py, french.py, rss.py}
│   ├── quant/       strategies/{base.py, momentum.py, mean_reversion.py, trend_following.py, ensemble.py, radar_overlay.py,
│   │                            feature_sign.py, identity.py}
│   │                features/indicators.py   ml/{dataset.py, scalers.py, baselines.py, lstm_torch.py}   regime.py explain.py
│   │                allocators/{base.py, simple.py, hrp.py, shrinkage.py, cvar.py}
│   │                backtest/{engine.py, fills.py, costs.py, metrics.py, align.py}   frames.py runner.py workers.py
│   │                audit/{lookahead.py, perturb.py, every_bar.py, decoys.py, kept.py, state.py, columns.py, levels.py, fingerprints.py,
│   │                       cv.py, stats.py, regimes.py, trials.py, certify.py, certificates.py, tearsheet.py}
│   ├── radar/       collectors/{base.py, kraken.py, alpaca_data.py, congress.py, gnews.py, arctic_shift.py, stooq.py, polymarket.py,
│   │                            sentiment_indices.py, edgar_insider.py, edgar_facts.py, rss.py, optional.py}
│   │                sanitize.py tickers.py context.py engine.py triggers.py digest.py evaluate.py regime.py store.py
│   │                outbox.py legacy_migrate.py offline.py runtime.py fixtures/scenario.json
│   │                synthesizer/{base.py, rules.py, lexicon.py, llm.py, providers/{openai_compat.py, anthropic.py, gemini.py}}
│   │                sinks/{base.py, webhook.py, chat.py (Telegram, Discord, Slack), jsonl_compat.py}
│   │                mcp/{server.py, tools.py, proposals.py, schemas.py, auth.py, __main__.py}
│   ├── execution/   modes.py admission.py risk/{engine.py, rules.py, snapshots.py, approved.py}   hitl.py intake.py
│   │                desk.py oms.py orders.py booking.py closing.py records.py store.py wire.py symbols.py snapshots.py
│   │                killswitch.py halting.py service.py session.py runner.py runtime.py
│   │                brokers/{base.py, simulated.py, alpaca.py, ccxt.py, ibkr.py}
│   └── app/         cli.py cli_data.py cli_quant.py cli_exec.py demo.py desk.py portfolio.py journal.py
│                    lab.py exposure.py rehearsal.py fetch.py jobs.py
│                    api/{main.py, security.py, ws.py, routes/{desk.py, book.py, lab.py, research.py, radar.py, controls.py}}
│                    web/{index.html, static/{css, js, fonts, img, vendor}}
├── integrations/hermes/{skills/quantradar-radar/SKILL.md, config.snippet.yaml, validate.py, MIGRATION.md}
├── docker/{Dockerfile, Dockerfile.dockerignore, docker-compose.yml}
└── tests/{__init__.py, _netguard.py, conftest.py, fixtures/, core/, data_hub/, radar/, mcp/, quant/, execution/,
           app/, integrations/, e2e/}      # every test directory is a package; __init__.py installs the guard
```

`legacy/` held read-only snapshots of the two source repositories until they were ported (§4.12); it is gone since P5-09.

### 4.3 Plane responsibilities and key contracts

**`core`**

- **`config`.** Built on pydantic-settings. Layers apply in order: defaults → YAML → `QR_*` environment variables → CLI flags. `ExecutionMode` defaults to `SHADOW`. Settings are frozen once validated, and `Settings.model_copy` re-validates, so nothing can switch a loaded configuration to LIVE without the opt-in (the execution gate re-checks it at order time anyway). Only prefixed environment names are read: an unrelated `DATA_DIR` is ignored.
- **`logging`.** One stderr handler with a redaction filter: configured `SecretStr` values, the value of every environment variable whose name looks like a credential (`*_KEY`, `*_SECRET`, `*_TOKEN`, `*_PASSWORD`…, which covers broker credentials that are not Settings fields), and credential shapes (secret URL paths, query keys such as `client_secret=`, header and dict forms such as `'x-api-key': …` or `Authorization: Bearer …`). httpx/httpcore are capped at WARNING.
- **`events`.** Frozen Pydantic v2 models with `extra="forbid"` and `schema_version`. Datetimes are UTC-aware. Execution paths use `Decimal` for prices, quantities and cash; research uses float64 arrays.
- **`bus`.**
  - `EventBus` is a Protocol. `InProcessBus` implements it on asyncio, with typed topics, one bounded queue and worker per subscriber, and error isolation. It is an observer fan-out only; the order path is a direct call chain.
  - Ordering is per subscription, including across concurrent publishers: a delivery that must wait takes its turn through that subscription's FIFO lock, and later publishes queue behind it. Nothing is serialised across subscriptions, so a slow subscriber only delays publishes that target it.
  - Backpressure: telemetry (`TickEvent`) never waits and never takes a lock. A `TickEvent` subscriber is drop-oldest; a `"*"` subscriber sheds the incoming tick (counted) when it is full or a decision is waiting for it, so ticks never evict or starve a decision. Telemetry cannot be subscribed with BLOCK. Everything else blocks, but a publisher waits at most `block_timeout_s`; then the event is counted as dropped for that subscriber, logged, and the subscriber is marked unhealthy (not waited for until it drains). DROP_OLDEST is refused for decision and order topics. A worker that publishes from its handler never waits (tasks it spawns are ordinary publishers). `close()` waits for in-flight publishes and drains every queue: an accepted event is always delivered or counted, also when a waiting publish is cancelled or `close()` times out mid-handler.
  - Redis and ZeroMQ adapters can come later behind the same Protocol.
  - The order path is **not** an async fan-out. Intent → risk → gate → OMS is a direct synchronous call chain, and events are emitted for observers.
- **`audit`.** See §4.6.
- **`clock`.** Injectable, with a `SimClock` for backtests.
- **`ids`.** ULIDs.
- **`storage`.** SQLite in WAL mode, with `busy_timeout`, foreign keys and numbered migrations, plus a Parquet + DuckDB lake.

**`data_hub`**

```python
class DataProvider(Protocol):
    id: str

    def get_bars(
        self,
        symbols: Sequence[str],
        start: datetime,
        end: datetime,
        timeframe: Timeframe,
        *,
        as_of_timestamp: datetime,
        adjustment: Adjustment = Adjustment.RAW,
    ) -> BarFrame: ...
```

- **Point-in-time rules.**
  - Each row carries `bar_end` and `knowledge_ts`, the moment the value could have been known.
  - Queries return only rows with `bar_end <= as_of_timestamp` and `knowledge_ts <= as_of_timestamp`.
  - Revisions are appended, never overwritten. For each bar a query returns the latest revision known at `as_of`; a second row with the same key, `knowledge_ts` and revision but different values is rejected on write, and the window breaks any residual tie deterministically.
  - Vendor ingest (`ingest_bars` / `ingest_actions`): candles that had not closed when the request was sent are dropped; unchanged rows are skipped (within a relative tolerance of 1e-6, since vendors re-round); first-seen history counts as known at its close; a changed row becomes revision n+1 with `knowledge_ts` = the time the response arrived. `knowledge_ts` may be at most 2 s ahead of the clock, shorter than any bar.
  - Corporate actions are versioned by `(symbol, action, ex_date)` the same way. A fetch can declare the ex-date range it is authoritative for (`coverage`): a stored action it no longer lists gets a tombstone revision (split ratio 1, dividend 0) known from that fetch, and an action first seen inside a range an earlier fetch covered (a corrected ex-date, a late addition) is known only from the fetch. So a vendor correction can never leave two actions applied. Ex-dates after the fetch are not stored yet. A new action counts as a correction of one the same fetch removed (and is known only from the fetch) when it has the same type and an ex-date within 7 days of the removed one, or the same ratio and amount; an unrelated action in the same fetch keeps its own knowledge time. Coverage is stored as the uncovered pieces each fetch adds (one row per symbol, action type and refresh at a daily cadence, about 500 rows a year per symbol) and its files are compacted after 8 writes; that size is accepted as is.
  - Check-and-write runs under an inter-process file lock on the lake, so two writers cannot both store conflicting versions of a row.
  - Connectors ingest symbol by symbol: one failing symbol does not stop the others, and `IngestError` (rows stored, and why each failed symbol failed) is raised after the rest were stored. CCXT bars are stored under venue-qualified names (`kraken:BTC/USDT`), because a unified symbol names a different market on each venue.
  - Two vendors do not make their prices alike: Yahoo's are stored as they traded, with their splits and dividends, and Stooq's come adjusted. So bars, and the actions that adjust them, can be asked for by vendor (`source=`), and whoever computes on them reads one vendor per symbol (R3r8-03): where several sent some and none is named, reading is refused. A bar is a revision when it differs from the last one the same vendor sent: where two agree, both have sent it (R3r9-04).
  - Daily bars cover their **local** calendar day: `bar_start`/`bar_end` are the listing's local midnights as UTC (yfinance's zone-aware index; Stooq's suffix; an unknown market uses the westernmost zone). This is conservative: a daily bar is never known before its local day is over.
  - Prices are stored raw. Yahoo's `auto_adjust=False` prices are already split-adjusted, so they are un-adjusted with the full split history before storage. That history is mandatory: each Yahoo ingest is ONE `period="max"` request with yfinance errors surfaced, the window is sliced from it, and every split and dividend up to the fetch is stored with the history declared authoritative. If the history cannot be fetched, the symbol fails and nothing is stored for it. Adjusted series are computed on read from actions known by `as_of`; an action adjusts the bars that ended at or before its ex-date session start (`ex_date` is that instant). Total-return factors use the full stored history, and the window's start is applied after adjustment and revision selection.
  - Writes reject naive or missing timestamps, NaN/infinite/non-positive prices, inconsistent OHLC and `knowledge_ts` in the future.
- **Universes and missing data.** `Universe` objects carry membership intervals and delisting flags. Missing data produces a `MissingDataReport`; nothing is dropped silently.
- **Connectors (free).**
  - Yahoo (yfinance), Stooq CSV, Kenneth French factor library, and RSS (feedparser).
  - CCXT public OHLCV and funding rates.
  - SEC EDGAR through edgartools. This needs a declared User-Agent identity and respects SEC fair-access limits.
- **Synthetic data.** GBM, regime-switching and planted-signal generators, plus a `FixtureProvider`, power tests and the demo.

**`radar`**

- **Collectors.**
  - `BaseCollector` provides an id, a version, a token-bucket `rate_limit`, a `ttl`, and `async fetch() -> list[RawItem]`.
  - `RawItem.content_hash` is the SHA-256 of the normalised content, and it has a UNIQUE index.
  - `CollectorRun` rows record per-source health instead of swallowing errors.
  - All 11 legacy sources are ported. EDGAR Form 4/13F and generic RSS are added. StockTwits and Google Trends arrive as optional plugins, disabled by default.
  - A keyless Stooq quote collector supplies equity prices when no Alpaca keys are set, so the zero-key radar still sees US equities. It is enabled by default and steps aside once Alpaca's keys are configured; an answer that is not a quote (an error or limit page) is a collector error, never "no data", and a run that got some quotes is recorded as `partial`. Feed and webhook URLs are secret settings (they can carry tokens): a titleless feed is labelled by its host, errors and log lines mask every URL on a configured feed's host however it is spelled (case, punycode for an internationalised domain, a trailing dot), and a feed may redirect only on its own host and port, keeping https (an http-to-https upgrade is allowed).
  - An `edgar_facts` collector reads SEC XBRL company facts (keyless; needs `data.sec_identity` (`QR_DATA__SEC_IDENTITY`) for the SEC fair-access policy) for the dossier's fundamental ratios.
  - Quote collectors are never cached (a cached quote would be recorded as a fresh price); other collectors cache responses for their `ttl`.
  - Optional collectors: `edgar_13f` follows the managers in `radar.edgar_13f_filers`; `stocktwits` reads `QR_DATA__STOCKTWITS_TOKEN` and sends it as a bearer header, never in a URL. A failed run's error is stored with credential values, URL userinfo and the configured feed URLs masked, and URL query strings removed.
  - Every number a synthesizer or the digest reads is declared numeric (quotes, OHLC, Fear & Greed, CoinGecko), so a malformed or non-finite value becomes `None` and is skipped; one bad upstream number never aborts a sweep or a digest. A cached response keeps its original fetch time.
  - **Offline mode.** The fixture scenario ships inside the package (`radar/fixtures/scenario.json`) and is served through an `httpx.MockTransport`, so `quantradar radar sweep --offline` works from an installed wheel, not only from a checkout. Timestamps are anchored at the first request, so repeated sweeps see identical content and the fingerprint skip is exercised. An offline radar is isolated: it uses its own data directory (`--data-dir`, default a fresh temporary one) and no sinks, so it never touches the operator's signals, queue file or pending deliveries. `--dry-run` writes nothing at all.
- **`sanitize`.** Default-deny: every string anywhere in a collected payload is sanitised (keys too), not only the fields a collector names; declared numeric fields become finite floats or `None` with a flag.
  - Normalise to NFKC.
  - Strip TAG characters (U+E0000–E007F), bidi controls (U+202A–202E, U+2066–2069), zero-width and format characters (category Cf), private-use characters and variation selectors (U+FE00–FE0F, U+E0100–E01EF; one emoji presentation selector right after a symbol is kept), and cap runs of combining marks.
  - Collapse whitespace and cap the length of each field; whole fields and payloads are capped too (50 entries per list or object, 16,000 characters of text per payload), and a structure sent where text was declared becomes capped text with a `not_text` flag.
  - Flags name a field only by its plain identifier, never by text from a third-party key.
  - Detect instruction-like payloads (role markers, also after markup such as `**SYSTEM:**` or `(system: …)` and Gemma's `model:` at a line start; "ignore … instructions"; the chat-template control tokens of ChatML, Llama 2/3, Mistral, Phi, Gemma and DeepSeek, square-bracket ones included; tool-call or markup syntax; exfiltration links), on the full and on the truncated text. Tokens are defanged with look-alike brackets that NFKC never turns back, also on the output side for rows stored earlier. Neutralise them and record them in `injection_flags`, for news, social and disclosures alike; flagged items carry no weight in the rule score.
  - In LLM prompts, external text sits inside delimited data blocks.
  - In MCP output, it sits under `external_text`, with a notice that it is data.
- **`tickers`.** A tokenizer that handles cashtags, uses punctuation-tolerant word boundaries, and has an alias table. Ambiguous tickers such as DOGE, RTX and SOL need a cashtag or supporting context to match.
- **`synthesizer`.** The `SignalSynthesizer` Protocol has two implementations.
  - **`RuleSynthesizer`** is the deterministic default and needs no LLM. It uses price momentum and volatility z-scores, VADER sentiment plus a small in-repo finance lexicon (and, optionally, a user-supplied `word,weight` CSV such as a licensed Loughran-McDonald export, set with `radar.lexicon_path`; each synthesizer owns its lexicon, so loading one never changes another's scores), mention velocity, and insider and congress flags. It attributes its score to each feature.
  - **`LLMSynthesizer`** supports three providers:
    - `openai_compat`: OpenAI, DeepSeek via Luminal, Ollama, vLLM, LM Studio, and Gemini's OpenAI-compatible endpoint.
    - `anthropic`.
    - `gemini` (native).

    The adapters speak plain HTTP through httpx (no vendor SDK). It always does the following:
    - It uses JSON-schema structured output where the provider supports it, and always validates the response with Pydantic.
    - It applies a retry and token-budget policy that keeps the legacy reasoning-token lesson.
    - It falls back to rules when the LLM call fails.
    - It caches by context fingerprint.
    - It writes prompt and response hashes to the audit vault.
- **The rest of the radar.** Covered elsewhere in this spec:
  - The engine, triggers and digest (explicit timezone, R5). **Knowledge time**: a context's `as_of` is the moment collection finished (no input is newer), and a signal's `ts_event` (stored as `created_at`) is the moment its synthesis finished, when it first existed; consumers such as the quant overlay act on the later of the two. A trigger's `crossed_at` and `as_of` are the fetch time of the price that crossed; its `ts_event` is the detection time. The Fear & Greed label is derived from the number (never the source's text), and flagged items count neither toward mention velocity nor as a source type. The trigger watcher watches the levels people were told about: every alerted directional signal until its first stop/target event, its horizon, or a newer alerted signal for the symbol. Unalerted re-reads (deduplicated or neutral) never move or cancel a watch (R1 fixed).
  - `evaluate`, which persists results and powers `track_record` (hit rate net of costs and PSR). Every price snapshot carries the time its price was quoted (Alpaca's trade time, Stooq's `Date`/`Time` in Polish local time, a 24/7 ticker's answer time) as well as its fetch time, because an after-hours or delayed quote predates its fetch (review R4-01). The entry is the first price *quoted* at or after the signal existed (`ts_event`; never a model's entry level, never a quote from before, however late it was fetched): an equity signal produced while the market is closed waits for the next session's first quote (up to 4 days), so it is never credited with the overnight gap, and a crypto signal must find one within the window. The exit for horizon h is the first price quoted at least h after the entry, within the window; a horizon that ends in a closed market is unscored ("no exit price"). Price coverage does not depend on outcomes: every trigger cycle records a quote for every watchlist symbol (not only the alerted ones) and for every symbol with a directional signal in the last 5 days 2 hours, on the watchlist or not (R4-02); the window is at least twice the trigger interval (15 minutes by default); a missing price is declared missing only 30 minutes after its window, so a delayed quote is never raced; and every signal is settled once its windows have passed, either scored or recorded as unscored and reported as `n_unscored`. Unsettled signals are paged through in SQL with no row cap, so none is skipped silently however many there are (R3-01, R4-03). STOP/TARGET triggers ignore a price quoted before the signal existed.
  - The store, outbox, sinks and MCP server (§2.3, §4.7). The dispatcher claims small per-sink batches with a lease and runs the sinks concurrently (a slow sink never delays another); it renews and re-checks the lease right before each send, and every send has a total deadline of half the lease (`asyncio.wait_for`; httpx's timeout bounds each read, not the request), so two dispatchers never send one row at once (an expired lease is re-claimed after a crash, and that counts as an attempt), and settling is conditional: a late failure never turns a delivered row into a dead one. It only handles deliveries for sinks it has (another process's stay pending), clamps a server's `retry_after` to `max_backoff_s`, and one failing row never stops a cycle. Chat sinks render each field as one scrubbed line; Discord markdown (masked links, headings) is escaped and embeds suppressed. The JSONL queue is pure-ASCII JSON split on `\n` only, with undecodable lines kept in `.rejected`. A signal, its alert and the alert's dedupe check share one `BEGIN IMMEDIATE` transaction, as do a trigger's check-and-insert (which also re-checks that no newer alerted signal superseded it) and the daily digest's once-a-day guard, so concurrent processes cannot both alert, fire both STOP and TARGET, or send two digests.
  - Secrets come from the environment only: a `SecretStr` field in the YAML config is an error naming the variable to use.

**`quant`**

```python
class Strategy(Protocol):
    @property
    def id(self) -> str: ...
    @property
    def version(self) -> str: ...
    @property
    def params(self) -> BaseModel: ...  # validated; every field must change output (tested, prevents ST3)
    @property
    def warmup_bars(self) -> int: ...

    def prepare(self, frame: pd.DataFrame) -> dict[str, np.ndarray]: ...  # everything on_bar may use of the bars
    def on_bar(self, ctx: BarContext) -> Sequence[StrategyIntent]: ...
    def on_radar(self, signal: RadarSignal, ctx: BarContext) -> Sequence[StrategyIntent]: ...  # optional
    def with_radar(self, signals: Sequence[RadarSignal]) -> Strategy: ...  # optional: the history, vectorised
```

Built-ins: `momentum`, `mean_reversion`, `trend_following` (ported rules, legacy entry bars reproduced on recorded fixtures), `ensemble` (explicit `vote`: majority, unanimous or any), `feature_sign`, `radar_overlay` (gate or tilt a base strategy with the latest radar signal known at the bar, judged fresh by the age of its inputs, `as_of`) and `forecast_sign` (purged walk-forward forecasts of a ridge, a logistic or an LSTM model). Plugins register under the `quantradar.strategies` entry point, cannot replace a built-in id, and must report their entry-point name as their `id`.

- **Identity.** `version` is a hand-bumped `revision` plus a hash of the strategy's source (its class hierarchy's modules, a script's file for a class defined in a script, and every module they import from `quantradar` (the core event and type models included), from their own package, or from a package that no installed distribution versions or that is installed editable), of the installed version of every other third-party distribution those modules import (numpy, pandas, a plugin's model library), of its members' versions, and of the contents of the files it names (`files()`: fitted weights, a table; R3r7-11), so a code change, a library upgrade or a retrained model is a new version and needs a new certification. The source hashed is the code that was loaded: each module is read once per loaded identity, and a strategy class's modules as the class is defined (while its module is imported), so a file replaced under a running process changes nothing until it is reloaded or the process restarts, and a library's version is the one first read in the process. A process that works for another (a runner's or the audit's worker, the state check's) imports the strategy from disk, so it first compares its version with the one it works for: when they differ, the run or the certification stops with `CodeChanged`, and nothing is recorded (R3r7-05). A reload makes the reloaded module's new classes a new version; the classes defined before it, and a class whose helper was reloaded or replaced after the class was defined (also after its version was first read: a cached version is checked against every module's loaded identity), are unverifiable. The code that runs must be the code the source compiles to: every function the class reaches, through its classes' namespaces and, transitively, the names their code reads from its globals, must come from the source of a module in scope as it was loaded and compile to the very code object that runs, or from the standard library or an installed distribution. So a method or helper patched in from a notebook, a script or a test, a function whose `__code__` was swapped in place (IPython's autoreload), and a module loaded from a `.pyc` that its source does not compile to (a timestamp `.pyc` whose source kept its size and second, an unchecked-hash one; the `.pyc` is read when the module's source is, so another process rewriting it later changes nothing) are unverifiable. The data the code reads must be the source's too (R3r6-03): every name the code reads from a module in scope, and every name a class in scope binds in its body, must still hold what the source binds there — the function the source defines under that name with the defaults it gives, the class, the module or attribute it imports, the value of a literal assignment (compared by value, so a dict changed in place counts), or, for `X = other`, the object bound to `other`. So a constant reassigned, a helper pointed at another function (in the same file or not), wrapped in `functools.partial`, a literal dict edited in place and replaced `__defaults__` are unverifiable. A binding the source computes (a call, a conditional or repeated assignment, a name the module's own code changes later, such as a lazily built table or a memo) is not compared, nor are values a metaclass makes from a class body (enum members, model fields). What a partial, a cached property or a callable instance runs is walked like a function. The version is checked again whenever one of the bindings the walk read changes, and a cached version costs well under a millisecond or two to read (only the bindings read, and the modules of the packages in scope, are watched: an unrelated import changes nothing, R3r6-07). A module the class reaches at run time (bound as a global, loaded with `importlib.import_module` or `__import__` under a constant name) is in scope like an imported one; a plugin module that loads one under a computed name is unverifiable. Importing a module runs its packages' `__init__` first: their source is part of the version, not what they import in turn. Unverifiable means `revision+unverifiable-<random>`, different on every call, so the version says so and matches no certification (fail closed): a class with no source file (a notebook cell, `exec`'d code, `type()`), a class not defined in its module's source as read (code `exec`'d under a module's name), any module in scope without Python source (a compiled helper, a sourceless `.pyc`), and the cases above. Certifying unverifiable code FAILs (`unverifiable_code`), and the reason names the module, function or binding at fault (`unverifiable_reason`). Generated dunder methods of a dataclass, an attrs class or a named tuple are made by a versioned library from the class's source, which is hashed. Residuals: a function reached only through data (a dispatch table, an instance attribute) is not walked, a decorator that returns a non-function object without `__wrapped__` (a JIT dispatcher) hides the function behind it, a value the source computes is not compared, so patching one keeps the version, and a file it reads without naming it in `files()` is not part of the version. Trials and certifications identify parameters by their validated form, defaults included (`canonical_params`); a composite's parameters include its members' (`radar_overlay.base_params`, `ensemble.member_params`, completed with their defaults), so a certification of the default overlay never covers one over a re-parameterised base.
- **What `prepare` hands to `on_bar`.** `prepare` sees the whole frame, so it must return every array `on_bar` may use, one value per bar, each computed from the bars up to its own. It may clear state that `on_bar` keeps from bar to bar, and must keep nothing else of the frame: not on the instance, its class, a global or a closure. A decision may use only the returned features (`ctx.feature`), the context and what `on_bar` itself remembers; the look-ahead audit fails a strategy that uses more, even causally (R3r7-01). A model fitted in `prepare` therefore returns its forecasts, not itself. Other symbols' bars are read as `on_bar` is handed them.
- **A strategy's bars are its own (R3r7-03).** The engine, the replays, the paper runner and the composites hand every strategy a copy of the frame. A strategy that edits it (puts a smoothed `close` back in its place) changes neither the caller's bars, nor another member's, nor the prices the engine fills at. Of the frame's `attrs` the copy keeps `symbol` and `dataset`: numbers kept there would be columns that nobody checks.
- **Radar timing.** A signal is known at `known_at = max(as_of, ts_event)`. The engine and `replay_targets` deliver it through `on_radar` at the first bar whose time is at or after `known_at`, before that bar's decisions, and trade any intents it returns; the vectorised path gives the same signals to `with_radar` and aligns them the same way. Bar and signal times are compared as UTC microseconds (bars floored), whatever the index's unit. Delivered signals are per run: `prepare` starts a run. Frames carry `attrs["symbol"]` (the engine labels copies; a caller's frame is never modified), and `radar_overlay` refuses an unlabelled frame when it holds a history.
- **`BarContext`.** Exposes `history(n)`, `features`, `position` and `regime`, all sliced at t (radar reaches a strategy only through `on_radar` or `with_radar`, never through the context). Any attempt to read beyond t through it raises an error. The guard is advisory (composites reach the full arrays to build their members' contexts); the look-ahead audit is what proves a strategy causal.
- **Vectorised strategies.** These implement `target_positions(frame)` for research speed. They must pass a parity test against the event path, on a universe as the engine runs it (`universe_parity`: one instance per path for every symbol, `replay_universe` and `universe_targets`); certification fails a strategy whose paths disagree, and evaluates its candidates on the event path, which the execution plane runs.
- **`features`.** The indicator port, keeping the causal implementations and fixing L11.
- **`ml`.** Scalers fit inside each fold, sklearn baselines in core, and the LSTM in PyTorch under the `[ml]` extra, with a t+1 target. Each trades as `forecast_sign` (`-p model=lstm`) and is audited like any strategy; an audit trains the LSTM once per bar it checks, so certifying it takes minutes.
- **`frames`.** The stored prices that `backtest run`, `backtest certify` and `trade` compute on: total-return daily bars as known now, on one calendar.
  - Each symbol's come from one vendor. Where several sent some, `data.price_source` says whose to read; without it the command is refused (R3r8-03).
  - A symbol that lacks more than 10% of the days on which the others traded is refused. One that lacks more than 0.5% is reported (`MissingDataReport`), and its certificate says WARN.
  - It also says when each symbol's own last bar ended, whatever the shared calendar goes on to, and whether a split or a dividend is worked into the prices.
- **`regime`.** Causal volatility percentile and trend state, with an optional Gaussian mixture.
- **`explain`.** Every intent carries a feature attribution and a one-line hypothesis. For example: *"Long AAPL: 20-d momentum +4.1% (> 2%), ADX 31 (> 25), low-vol uptrend regime"*.
- **`allocators`.** Equal weight, inverse volatility, HRP, Ledoit-Wolf shrinkage (min-variance or risk parity), and CVaR / risk-budget caps. The target is the net exposure (the sum of the weights); a long/short book may also cap its gross exposure (`max_gross`), solved as long and short parts in the optimisers. Riskfolio-Lib and PyPortfolioOpt are optional backends.
- **`backtest`.** A numpy event loop with portfolio-level multi-asset accounting.
  - A target decided at bar t's close fills at bar t+1's open. Each bar runs: carry (short borrow, perpetual funding) → protective exits that gapped through (filled at the open, not the level) → pending orders → intrabar stop/target → end-of-run liquidation → mark to market → decisions. Limit orders rest for one bar; one that does not fill reverts the target to what stood before that bar's decisions.
  - Protective levels belong to one position: a fill that flattens or flips it drops them, and a level already through at the entry price exits at once at that price (what a bracket order does). Every fill is at a price its bar traded: a level inside the range fills at the level, one the open was already through fills at the open.
  - **Inside a bar, the engine books the worst result that the bar allows (R3r7-04).** A bar tells the order of two of its prices only when both lie on the same side of its open: the nearer came first. So a stop-loss and a take-profit inside one bar mean the stop; a limit order that takes profit loses to a stop-loss; a stop order that cuts a loss wins over a take-profit; a take-profit comes before an order that adds on a dip; and a protective exit cancels the order that rests. What the bar traded before an order filled says nothing about the position that order leaves: a position opened, turned or resized inside the bar at x leaves in the same bar only at one of its levels, never at the open, and only if the bar can only have traded that level after x, or if assuming so is the worse case. One exception: the stop-loss of a position that a stop order opened counts from the next bar, because a daily bar almost always reaches below a breakout's stop before the breakout. That is not a favour: where the bar proves the stop was hit, the close is beyond it. `tests/quant/test_fills_inside_a_bar.py` holds every kind of order against every walk that can leave a bar: none comes out ahead.
  - Symbols share one calendar, the union of their bars (`backtest.align`). Where a symbol has none, its bar is flat at the last close with no volume, and an order for it waits there, as on any bar without a trade, until the next one that did; a newer decision takes its place. The replays wait alike (R3r8-02).
  - Bars that overlap in time are refused, each measured by its own symbol's length: an hourly coin beside a daily share (R3r9-03), or a share in Amsterdam and one in London, whose days end at different hours. In one table a row would open before the row above it had closed, and an order would fill at a price from before its decision (R3r8-01). A bar that repeats the one before it (`reindex().ffill()`) is refused for the same reason (R3r7-12).
  - It uses the same `CostModel` and fill model as `SimulatedPaperBroker`. Defaults are never free: commission 1 bp, half-spread 2 bp, slippage 1 bp, square-root impact (0.1 x daily vol x sqrt(qty/ADV)), borrow 50 bp/yr; a model with no per-fill friction (commission, spread, slippage and impact all zero) needs `research_override` and fails certification.
  - Time arithmetic is unit-safe (pandas 3 indexes default to microseconds; nothing converts to nanoseconds, so dates past 2262 work): carry uses calendar days and annualisation follows the calendar (252 trading days, 365 x 24 for 24/7 hourly, or the observed spacing). The calendar is 24/7 when bars fall on six or seven distinct weekdays, so exchange daily bars stamped at their `bar_end` (Tuesday to Saturday in UTC) stay on 252.
  - **Accounting invariant:** for every run, Σ trade P&L = Δ equity = Δ cash, with all costs included; a mismatch raises `AccountingError`. The vectorised and event paths produce the same fills.
- **`audit`.** See §4.8.
- **`runner`.** A process pool (spawn) with deterministic seeds derived from the run seed and each parameter set (so a set gets the same seed at any grid position), used for WFO and CPCV grids; results are identical with 1 or N workers. Code that cannot be verified runs in the calling process, because no worker could show that it runs the same. The parent records every evaluated parameter set in the **trial registry** (`audit/trials.py`, SQLite; by default the data directory's `research/trials.db`, an absolute path) once the grid finishes or fails: a pool that breaks part-way still records what finished, and the evaluations the failure took down as errors, so DSR trial counts are never under-counted. Every record holds the code version that ran, what it did (`outcome`: every fill's bar, side, reference price, target and reason), and its net returns under which terms (costs and engine settings). `quantradar backtest run` goes through the runner and is recorded too, and so is every `BacktestEngine.run` (a notebook loop is a search like any other), whether or not the strategy's id is registered yet: a class tried in a notebook becomes a plugin with that search behind it (R3r7-08). A class that never named itself is recorded as raw research. There is no public opt-out: only the runner's own workers, whose parent records each task, run unrecorded (the private `_record=False`). A composite's evaluation is recorded for each of its member configurations too, under the member's family, marked with the family it sits in directly (`member_of`: an overlay's base inside an ensemble names the overlay); composite evaluations recorded before member rows existed get theirs once, when a registry is first opened by this version. `BacktestEngine.run_targets` (raw target weights, which no strategy id stands behind) is recorded as raw research with each symbol's first and last bar (`(raw targets)`, source `raw`), which certification flags on any bars that overlap them. Each trial records its source (`search`, `engine`, `certify` or `raw`), so a certification's own evaluations never count as the search before it. A strategy that reads radar (any parameter set of the grid) needs `radar=` with, for every symbol of the data, a signal known by the last decision bar (the bar before the last; an unlabelled frame is `ASSET`); otherwise the runner refuses. Duplicate parameter sets, in any spelling, are evaluated once per grid and fanned back out to each grid position; they are one column of the returns matrix.
- **CLI.** `quantradar backtest run` (seeded synthetic data, default costs) and `quantradar backtest audit --lookahead` (exit 1 on any leak).

**`execution`.** The mode gate, risk engine, HITL, OMS, kill switch and brokers. See §4.4.

**`app`**

- **CLI** (`quantradar`). `data` (fetch daily bars into the lake, show what is there), `backtest` (run, audit, certify), `radar`, `mcp`, `trade` (shadow, paper, live, and status, orders, cancel, reconcile, flatten), `approvals`, `kill-switch`, `audit`, `demo` and `app serve`. A list for a parameter (`-p "lookback=[20,60]"`) is a search: every variant is run, recorded as a trial and counted against the winner.
- **API** (FastAPI). It binds to loopback and needs a bearer token elsewhere; a request that does something needs a header that no form can send (`X-Holdout-Action`, which names what it does), and comes from the page's own origin. There are six: engage the kill switch, run, sweep and judge a strategy, rehearse an order, fetch prices. It can never clear the kill switch, and it cannot approve or send an order: those need a terminal.
- **Lab** (`app/lab.py`). A strategy on stored prices, from the dashboard. The last quarter of the bars (or another share) is held back: the run stops before it, reads the prices as they were known then, and says of the rest only how many bars there are. Nothing that is shown depends on them. Every run and every value of a sweep is a trial in the registry (§4.8), whoever asked for it. *Look* runs over the held-back bars too. Every answer says how many variants have been run on any of those days before, by whichever strategy, for whichever of these symbols and from wherever (R5f-04).
  - *Have it judged* runs everything that was tried on a beginning of these bars, of the strategy and of what it is made of, on all of them, as the recorded search, and then certifies. So the certificate compares and counts it all, and comes out alike whether anybody had looked before or not (R5g-01). On prices that end more than a fortnight ago it is a WARN at best (`old_prices`), here and on the command line, and the page says so beforehand. It also says what its variant did behind the glass, and whether anybody had looked there first. That is evidence for the reader and changes no verdict.
  - Opening the page and choosing symbols and days runs nothing (`GET /lab/prices` gives what holding them brought): a run on other symbols or days counts as another dataset for good, so the first run on each choice is one that the reader asked for (R5g-02). After that, turning a knob runs again by itself.
  - One run at a time, and a second one is refused (409), never kept waiting: a request that waits holds a connection and a thread that a halt would need (R5f-01). The judge and the fetching of prices work beside them, on threads of their own.
- **Rehearsal** (`app/rehearsal.py`). What the risk engine would answer to an order of this size now, with the book, the quote and the history that a strategy's order would meet, every rule with its value and its limit, and how much room is left before and after. It asks as a step of a strategy asks, so beside another order in the symbol the answer is no; it says when trading is halted; and where the price is too old for a rule, that rule is asked of the last price there was, so that no size is vouched for unasked (R5f-06). It calls `RiskEngine.evaluate` and nothing after it: no approval, no order, no record.
- **Exposure** (`app/exposure.py`). The book as it is held now, carried over the past year of stored prices, adjusted for splits and dividends: value at risk and expected shortfall for a day, the worst days, each position's share of the swings, and what moves together. A position with too few prices of its own is left out, and named. Charts are in the shares of now: a split is no crash, and a fill from before it is drawn where it would be today, with the price that was paid (R5f-02).
- **Dashboard.** Five places: Home, Markets (prices, radar), Research (the Lab, strategies), Trading (orders, risk) and Journal (trades, calendar, the record). Plain ES modules under a strict Content-Security-Policy, with no build step and nothing loaded from another host. Its design is described in `docs/design.md`.
- **Journal.** One entry per round trip: the orders, what the radar said and the market regime at entry and at exit, the hypothesis and why it ended. Similar past episodes can be asked for.
- **Demo.** The whole path on synthetic prices and fixtures, offline.

### 4.4 Order path and the deterministic firewall

```
 Strategy.on_bar ─┐            optional, OFF by default, always human-confirmed
 MCP proposal ────┼──► StrategyIntentEvent(origin = strategy | agent | human)
 Human (CLI/UI) ──┘                     │
                                        ▼
                    RiskEngine.evaluate(intent, portfolio_snapshot, market_snapshot, mode, clock)
                    (pure, synchronous, deterministic; no I/O, no LLM, no network)
                       │            │                              │
                    REJECT   REQUIRE_CONFIRMATION             APPROVE
                       │            │                              │
                       │     ContextBundle ─► human approves ─► re-evaluate on a fresh snapshot
                       ▼                                           ▼
                     audit                          ApprovedOrder (capability token)
                                                                   │
                                  ExecutionModeGate: BACKTEST / SHADOW (default) / PAPER / LIVE, kill switch
                                                                   │
                         OMS: idempotent client_order_id, order state machine ─► BrokerAdapter ─► Order/Fill events ─► Portfolio ─► audit
```

Five layers enforce the firewall:

1. **Static.** Import contracts in CI (`scripts/check_contracts.py`, from the source alone: nothing of the change runs, and a change to `src/` cannot decide the result), all fail-closed (wildcard source modules, so a new module is covered the day it is added).
   - `src/` holds the package and nothing else, and the package holds only what the import graph can see: a directory without `__init__.py` (Python imports from it, import-linter skips it), an extension module, bytecode or a symlink is refused.
   - The planes are layered `app > execution > radar > quant > data_hub > core`: a plane imports only planes below it.
   - `quantradar.radar` (including the MCP server) and `quantradar.quant` can never reach `quantradar.execution`, directly or transitively.
   - Only `execution.oms` may import `execution.brokers`.
   - `execution.risk` must not import any LLM provider, SDK or synthesizer, and runs no code by name (`importlib`, `__import__`, `eval`, `exec`).
   - An import whose name is put together at run time elsewhere is beyond a static check: layer 2 holds there.
2. **Runtime.**
   - `OMS.submit()` accepts only an `ApprovedOrder`.
   - Only `execution.risk` can construct one. It uses a private constructor sentinel plus an HMAC over the order fields with a per-process key, and the OMS verifies the HMAC. The order names the limits it was approved under (their hash), and the gate refuses one approved under others than the configured ones.
   - Nothing else holds a `BrokerAdapter`.
3. **Operational.** LIVE requires every one of these:
   - `execution.mode: LIVE`.
   - `ALLOW_LIVE_TRADING=true`, exactly, in the process environment. It is read from `os.environ` only; it is not a setting, so YAML files and code overrides cannot supply it.
   - `quantradar trade live --confirm-live`, plus a typed account confirmation.
   - Live-only credential names (`*_LIVE_*`), distinct from the paper ones.
   - A clear kill switch.
   - For an order a strategy decided, an admission for its exact version, parameters and asset class (`execution.admission`). Every intent and order carries the hash of the strategy's validated parameters, the one its trials and certifications are filed under. The admission rests on the latest certification for that key under the default policy, which must be a PASS, name the order's symbol among those it was made on, say what its data was and that it is not synthetic, have counted its trials in this data directory's registry, end within the last 365 days, and rest on no stop-loss or take-profit orders, which this plane does not place. All of it is asked again for every order, so a later FAIL stops a running process. No setting lifts it. Without it, an operator may override with a reason (`trade live --override-certification REASON`); the override names the version, parameters and asset class it covers, holds for the verdict it was given for and no worse one, and is written to the audit vault.
4. **Kill switch.**
   - **Triggers.** CLI, API, a dashboard hotkey, or an automatic breaker.
   - **Engage sequence.**
     1. The halt file, before a configuration, a store or the vault is even opened: from then on every process on the data directory routes nothing. Then the halt row.
     2. Every broker at the same time, under one deadline of 20 s: cancel our open orders; ask what else is open there and cancel what is ours after all; wait for the confirmations. Orders in other modes are cancelled too, wherever this terminal has credentials.
     3. Close the positions if `execution.kill_switch_flatten: true` (default false): only those of this terminal's mode, and no more than both the account and our book hold. Each close is decided in the transaction that stores it: when anything of its symbol was filled since the book and the account were read, both are read again, so of several halts, or a halt and `trade flatten`, one closes a position (R4r3-01).
     4. The OMS refuses all routing.
   - No step waits for another to succeed: not for a broker that hangs, a locked store or a vault that cannot be written. A store that cannot be read is done without: the brokers are asked for orders with ids like ours.
   - Whatever is not certain is said by name: an order that may still fill, one that is not ours, a position that is still held, a close that waits for the market to open, a broker that could not be asked, a book in another mode. Then the CLI exits 1 and the API answers 500, with the report. `flattened` is true only when nothing is left anywhere.
   - **Clearing.** Only `quantradar kill-switch clear --operator NAME --reason …`, run from a TTY, clears it. Clearing is never exposed over MCP or the remote API, and Claude Code is denied the command (§4.11).
5. **Audit.** Every intent, rule evaluation, approval, order transition, kill-switch action and LLM rationale is hash-chained.

**Execution modes.**

| Mode | Data | Fills | Orders leave the machine? |
|---|---|---|---|
| BACKTEST | historical, `SimClock` | `SimulatedPaperBroker` | no |
| SHADOW (default) | live/delayed free feeds | `SimulatedPaperBroker` | no |
| PAPER | live feeds | broker paper/testnet (Alpaca paper, CCXT sandbox) | yes, no real money |
| LIVE | live feeds | broker live | yes, real money (every condition in layer 3) |

**Default risk rules.** These are proposals; all are configurable under `execution.risk`. `config/risk.yaml` documents every limit with its default and is itself a valid config file (nothing reads it implicitly). A hard rule rejects the order. A soft rule requires confirmation. An order that only brings a position closer to flat is never stopped by a limit on size, exposure, volume or repeats, by a lockout or by the drawdown breaker: a way out is always open.

| Rule | Default | Kind |
|---|---|---|
| Max order notional | 5% of equity | hard |
| Max position weight | 20% of equity | hard |
| Max gross / net exposure | 100% / 100% (no leverage) | hard |
| Sector cap / crypto cap | 40% / 25% | hard |
| Max open positions | 20 | soft |
| Daily loss limit | 2% of start-of-day equity, then reduce-only for the rest of the session | hard |
| Rolling drawdown breaker | 10% from the high-water mark, which engages the kill switch | hard |
| Order rate limit | Strategies: 30/min, each by itself. Agents: 5/min and 20/day, all together. After 3 consecutive rejects, a 15-min lockout of that strategy, or of all agents; being refused for asking too often is not another reject. | hard |
| Duplicate suppression | Same intent within 60 s, however its symbol and quantity are written | hard |
| Fat-finger price collar | The limit price must be within max(50 bps, 1×ATR) of a fresh reference; so must a stop price, unless the order only brings a position closer to flat. Market orders need a quote ≤ 60 s old and a notional under the cap. | hard |
| Fresh book | The portfolio snapshot holds every fill recorded, and values every position at a price ≤ 15 min old | hard |
| One name per market | `BTC`, `BTC/USD` and `XBT` are one market under one limit; a pair against another currency is refused | hard |
| Participation | ≤ 1% of 20-day ADV | soft |
| Symbol allow/deny lists, shorting permission, session hours | per config | hard |
| Agent-origin intents | Always require human confirmation | soft |

**HITL ContextBundle.**

- `proposed_order`, whole: also its stop price, time in force, asset class, mode and venue.
- `tripped_rules[]`, each with the rule, the value and the limit.
- `current_exposure`: gross, net, by sector, and the position in the symbol.
- `radar_sentiment_summary`: the latest signals for the symbol, with `as_of`.
- `worst_case_loss_estimate`: the larger of a 3×ATR move and the 99% one-day historical VaR of the largest position this order and those on their way can leave; `worst_case_basis` says which. When neither is known it is a 10% move, and the basis says that this is a guess.
- `regime`.
- `expires_at`.

Approving re-runs the RiskEngine on a fresh snapshot. Approval only satisfies the soft rules that were shown, for the order that was shown; it never overrides hard ones.

**How the plane holds these (Phase 4).**

- **An order exists from its approval.** Evaluation, risk history, audit record and the order itself are one transaction in `execution.db`, so limits hold across processes and no approved order is ever unseen. Before it is sent, everything that may take time (a login, the audit vault) is done; then it is claimed, and the kill switch, its age and its state are looked at once more, directly before the call. In LIVE it goes out within 30 s of its approval or is evaluated again (closes excepted). One that was never sent is closed after 60 s.
- **Limits hold for what the book can still become.** Exposure is positions, plus the orders on their way, plus this order. A market order that the broker has counts for what it adds and what it takes away. A limit or stop order, which may never trade, and a market order that nobody has confirmed count only for what they can add. A target weight is not sized while such orders rest on its symbol.
- **Risk engine.** `evaluate` is pure: no I/O, no clock of its own; ids are derived from the inputs, so the same inputs give the same decision. A close goes through `evaluate_flatten`, which checks only the mode, the sizing and that it never goes past flat.
- **Approvals.** A pending approval expires at its bundle's `expires_at` (`execution.approval_ttl_s`, 5 min). It is resolved in the transaction that stores its order, so two operators cannot both decide, and none is used up without one.
  - It covers the order that was shown and the soft rules it broke, each as far as it was broken then (5% aside). An order that grew, whose price moved by more than 5%, or that breaks more than was shown is filed again, as it is now.
  - `quantradar approvals approve` needs a terminal and a one-time code. It asks the brokers first, and decides nothing when one does not answer, when this terminal has no credentials for the account, or when the account holds what our fills do not explain (`--accept-drift SYMBOL` takes the account's word). In PAPER and LIVE the limits are checked on what the account says it holds and is worth.
  - In LIVE a strategy's order that waited is admitted again by whoever approves it, on the conditions of layer 3: without a certificate the approval needs an override of its own (`approvals approve --override-certification REASON`). Where a person said yes and the risk engine did not let it go, the vault says so (`hitl.overruled`).
- **Money.** Every limit is counted in dollars, so coins are traded against USD, USDT or USDC only. Losses are judged on the equity of the accounts that are traded now, on a book whose every position has a price: without one nothing new is let in, and what brings a position closer to flat still is.
  - The high-water mark is that of the best day the accounts had together. An account that joins later counts for the days before at its first value, so the others do not forget what they have lost; one that is not asked on a day counts at its last (R4r3-03).
  - An exchange account is known by its API key alone. When a key is replaced, `execution.ccxt_account` tells that it is the same account; the first step that sees a new key says so.
- **What the dashboard shows.** The book as the risk engine would be given it. In PAPER and LIVE that is the accounts as whoever traded last asked them, moved on by what was booked and quoted since; until somebody has, it says that it does not know. Its process needs no broker keys. After a halt it lists what is left until the account is known not to hold it, whatever our own book says, and names an order that filled after all (R5r2-01). All halts since the switch was last cleared count as one: a second one, from a terminal that cannot ask the account, takes nothing back. A coin's chart is of the market that is traded, or another one against a dollar, never of one against another currency.
  - A symbol is a stock or a coin by the operator's word (configuration, or `quantradar radar watchlist add`), never by an agent's.
- **OMS.** Submitting the same intent again (also concurrently) routes nothing twice.
  - *A failed call is not a refusal.* After a timeout or a lost connection the order may be there. The broker is asked for it by our id, at the venue and account it was sent to; it is rejected only if the broker refused it and does not have it. When nobody knows, it stays open, counts toward every limit, and `reconcile` settles it.
  - *Fills are facts.* They are booked whatever status the order had by then, each once: a cumulative report is booked by increment, and one that comes late changes nothing. An order is not over before its quantity and price are known. A closed order that turns out to be alive is open again. A fee that comes after its fill is booked when it comes; one taken out of the coin bought is booked as a sale of that much.
  - *The broker has the last word.* An order that the broker had and no longer knows is reported, never guessed at; an operator may write it off with a reason (`trade cancel --write-off`).
  - `quantradar trade reconcile` asks every broker with credentials or ever used here, also when no order is open, and lists what differs: orders unknown on either side, and positions.
- **Records.** What is recorded is stored in an outbox beside what it records, in one transaction, and moved to the audit vault in order, once. Nothing is sent, and no halt is cleared, before its record is in the vault; a cancel or a halt does not wait for it. `quantradar audit verify` checks the chain, its copy, and that store and vault tell of the same orders.
- **Kill switch.** Either halt flag alone keeps it engaged, and a flag that cannot be read counts as engaged. Clearing needs a terminal, an operator, a reason and a one-time code: friction against automation, not proof of a human (the boundary is an agent without the operator's environment, §4.11). An order being sent while it engages is taken back as soon as it is there. After a drawdown halt is cleared, the next entry trips the breaker again while the drawdown lasts; closes do not. `trade flatten` closes positions also while halted.
- **Simulation (BACKTEST, SHADOW).** The order store decides what rests at the simulated broker, not the process that sent it. A replay books an account from its first bar, so it needs an execution store of its own, and sends nothing to a broker.
- **A step (PAPER, LIVE; `execution.session`).** `trade paper` and `trade live` run the strategy over its whole stored history, take the portfolio it ends with, and order what the account lacks of it. A step depends on nothing remembered, so one that was missed or run twice does no harm.
  - It needs every symbol's own bar of the last session, and refuses made-up prices. A day on which any of its symbols traded was a session for all of them (R4r3-04); one weekday that they all lack may have been a holiday. A coin's bar has to be last midnight's. What it says of each symbol names the day it was decided on.
  - One step runs at a time in each mode, so the next sees what this one ordered. Others do not wait for it: a halt, `trade flatten`, an approval. So what is held and on its way is asked again before every order, and the risk engine refuses the order, in the transaction that would store it, when another one in its symbol is on its way or something was filled since (`nothing_on_its_way`, `fresh_portfolio`, R4r3-02).
  - What closes or shrinks a position goes first, for exactly what is held. A position that changes sides is closed by an order of its own, among these, and the other side opened with the entries, once that has traded; where both are as large, the second is not taken for the same order sent twice. Every other size is rounded down and stays within 99% of what one order may be; the rest follows at the next step.
  - Whatever it wanted and has no order for is said by name, and the command exits 1: refused, waiting for a person, not confirmed by the broker, a price that is missing, a broker that did not answer. What is too small to be traded at an exchange is left, and is no failure.
- **Brokers.** An adapter keeps nothing about orders. It raises `BrokerRejected` for a refusal and anything else when the outcome is unknown, and says "no such order" only when the broker says so. It says which account it opens.
  - Alpaca: quantities are cut to nine decimals and limit prices rounded away from the market to its tick; every request has a timeout; in LIVE the credentials must open the account that was confirmed.
  - ccxt: spot markets of the exchanges in `brokers.ccxt.VENUES`, which take our order id and can be asked by it; others are refused, and so is PAPER at one without a sandbox (Kraken). Quantities and limit prices are rounded so that an order never asks for more, or pays more, than was approved. The time in force is sent; an order for the day is refused where the market never closes.
  - Our order id has the form of a UUID without dashes, which every venue takes.
  - IBKR is a stub that refuses every call.

### 4.5 Domain events (`core.events`)

Every event shares an envelope: `event_id` (ULID), `schema_version`, `ts_event` (market time), `ts_ingest`, `source`, `correlation_id` and `causation_id`.

| Event | Key fields |
|---|---|
| `MarketBarEvent` | symbol, venue, timeframe, bar_start, bar_end, open/high/low/close, volume, adjusted (always false), is_final, knowledge_ts |
| `TickEvent` | symbol, bid, ask, last, bid_size, ask_size |
| `RadarSignalEvent` | signal_id, symbol, asset_class, direction, conviction, horizon, levels, thesis (sanitised), attribution, provenance, synthesizer, as_of, freshness |
| `StrategyIntentEvent` | intent_id, strategy id and version, origin, symbol, side, target_qty or target_weight, order_type, limit/stop, tif, hypothesis, attribution, mode |
| `RiskDecisionEvent` | intent_id, decision, rule_results[], context_bundle (optional), approved_order (optional) |
| `OrderEvent` | order_id, client_order_id, broker, status (NEW → SUBMITTED → ACCEPTED → PARTIALLY_FILLED → FILLED, or CANCELED / REJECTED / EXPIRED), reason |
| `FillEvent` | fill_id, order_id, qty, price, fees, liquidity |
| `KillSwitchEvent` | action (ENGAGE or CLEAR), actor, reason, cancelled_order_ids, flattened |

Supporting events: `RadarAlertEvent` and `MissingDataEvent`.

JSON Schemas for every event are exported to `schemas/`. CI fails if they drift from the models, so non-Python consumers can validate against them.

### 4.6 Storage

| Store | Technology | Contents |
|---|---|---|
| `data/radar.db` | SQLite (WAL) | Items, signals, alerts and their outbox, the watchlist, evaluations, collector health |
| `data/execution.db` | SQLite (WAL) | Orders, fills, decisions, approvals, the risk history, the halt flag, and the outbox of what is on its way to the vault |
| `data/proposals.db` | SQLite (WAL) | What agents proposed over MCP, until the execution plane takes it in |
| `data/journal.db`, `data/research/{trials.db, certifications.db}` | SQLite (WAL) | Round trips with their context; every variant ever tried, and the verdicts |
| `data/audit.db` + `data/audit.jsonl` | SQLite, with triggers that `RAISE(ABORT)` on UPDATE/DELETE and a BEFORE INSERT trigger that only accepts the next record of the chain and never a duplicate hash (so `INSERT OR REPLACE` cannot rewrite or delete history, even from a client with recursive triggers off; older vaults get the clause on open), plus a JSONL drop copy | A hash chain of `seq, ts, type, payload_json, prev_hash, hash`, where `hash = sha256(prev_hash ‖ canonical_json({v, seq, ts, type, payload}))`: every field is covered. The DB commits first and the drop copy follows under an inter-process file lock; a drop copy left behind by a crash is restored from the DB with an `audit.recovered` record, and a torn last line is truncated whatever the record's length. Payload keys that collide once stringified are refused. `quantradar audit verify` takes the writers' lock, recomputes the chain and compares every field of both stores, and its head hash goes into the daily digest. The radar writes each stored signal's record (`radar.signal`, with a hash of its rationale and of the LLM exchange) after the sweep has stored everything, waiting at most 2 s: a failing or busy vault never costs a signal or stalls a sweep, and the records it could not take are retried on the next sweep and on close (up to 50,000 kept). |
| `data/lake/` | Parquet partitioned by dataset/symbol (reversibly encoded directory names; the symbol is also stored in every file), queried with DuckDB; part files are written to a temp name and renamed | Bars, corporate actions, factors, filings |

Everything lives under one data directory, set by `QR_DATA_DIR` (or `QUANTRADAR_DATA_DIR`, the Docker volume `/data`).

The vault is tamper-*evident*, not tamper-proof. Anyone with filesystem write access can rebuild the chain, which is why the head hash is anchored externally.

### 4.7 MCP server (`radar_mcp`)

**Platform.** The server is built on the `mcp` Python SDK v2 (`MCPServer`). It supports stdio and Streamable HTTP, and serves the 2026-07-28 protocol revision as well as earlier ones.

**HTTP mode.**

- It is mounted in the FastAPI app at `/mcp` and binds to `127.0.0.1` by default.
- HTTP requires the `radar:read` scope, and one client may keep at most 50 alert consumers (cursor rows); cursors only move forward.
- Bearer tokens are checked by a pluggable `TokenVerifier`: a static token for self-hosting (constant-time compare), or a JWT/JWKS verifier for an OAuth 2.1 (PKCE) authorization server. The JWKS verifier refetches keys at most once a minute (single-flight) and negatively caches unknown key ids, so junk tokens cannot drive outbound fetches; a failed refresh keeps the last good keys.
- "OAuth-ready" means the resource-server side and its protected-resource metadata are implemented and tested against a mock JWKS.

| Tool | Purpose | Notes |
|---|---|---|
| `radar_query_signals` | Filter by symbols, asset class, direction, minimum conviction and time window. Each signal carries `as_of` (inputs collected) and `known_at` (the later of `as_of` and its synthesis; `age_s` counts from it) | Cursor pagination, `limit` ≤ 100 |
| `radar_get_asset_dossier` | Everything about one symbol (see below) | Every block carries `as_of` and `source`. Unavailable values carry a reason. |
| `radar_manage_watchlist` | List, add or remove symbols | Writes are off unless `radar.mcp.allow_writes: true`. `--read-only` hides the tool. |
| `radar_get_market_regime` | Trend (200-d), volatility percentile, Fear & Greed, BTC dominance, breadth, Polymarket pulse | Precomputed |
| `radar_get_alerts` | New alerts for a `consumer_id`, in commit order, from that consumer's server-side cursor. `peek` reads without advancing it. | Replaces the file queue for agents. The cursor is the alert's commit sequence (its SQLite rowid), so an alert stamped earlier but committed later is never skipped. Each `kinds` filter keeps its own cursor. A new consumer starts at the head (`start: latest`) unless `start: earliest`. Imported legacy alerts are never served. Over authenticated HTTP the cursor also belongs to the token's principal. |

**Dossier contents (`radar_get_asset_dossier`).**

- The latest signals for the symbol.
- Precomputed technicals from the radar's own price snapshots, observed up to the request time only. Daily bars (UTC days): 1/5/20-day returns, RSI14, ATR14 %, 20-day realised volatility, distance from SMA20/50 and the 52-week range. Intraday: 1h/24h/7d changes and the 24h range on hourly buckets labelled by their end. `as_of` is the last actual observation. Values that need more history, and VWAP (snapshots carry no volume), are listed under `unavailable` with the reason.
- Fundamental ratios from SEC XBRL company facts (`edgar_facts` collector; needs `data.sec_identity` (`QR_DATA__SEC_IDENTITY`)): P/E on annual diluted EPS, P/S on shares outstanding and annual revenue, and debt/equity from the latest balance sheet, each with the filing dates used. Only facts filed by the request time count. Without data, or for crypto, the block says why.
- Headlines, mention velocity, and insider and congress activity.

**Conventions.**

- Every tool takes `response_format: CONCISE or DETAILED`.
  - CONCISE returns symbol, direction, conviction, a one-line thesis of at most 160 characters, levels and `as_of`.
  - DETAILED adds provenance, attribution, technicals and sanitised sources.
- Responses are capped at **25k tokens**, estimated from what a client actually receives: the structured result plus the SDK's indented text copy, at 3 characters per token with a 15% margin. A row too large on its own is cut down and marked `trimmed`, never skipped, so an alert feed always moves on; the dossier is budgeted the same way. Over the cap, DETAILED fields are trimmed first (the result says so in `detail_trimmed`), then the result is paginated with `truncated: true` and a `next_cursor`. CONCISE theses are one line of at most 160 characters.
- Every tool publishes a typed `outputSchema` (`radar/mcp/schemas.py`); the server validates each result against it.
- All maths is computed server-side; an LLM is never asked to compute RSI, VWAP or P/E.
- Third-party text sits under `external_text{text, source, url, published_at, injection_flags}`, with a notice that it is data, not instructions. Model-written free text never appears in a structured field: the hold window becomes a canonical horizon ("3 days", "n/a").
- Every tool result is scrubbed on the way out (invisible, bidi and control characters removed, line breaks as spaces), on top of default-deny sanitisation at ingestion.
- Errors are actionable, for example: "unknown symbol 'APPL', did you mean AAPL?"
- **No tool places orders.** Where the operator sets `radar.mcp.allow_proposals: true` (off by default; D8), one more tool, `radar_propose_order`, files a `ProposedOrder` for a human to decide on.
  - Filing is all it does: the proposal goes to an inbox of its own (`<data_dir>/proposals.db`), and the server's process holds no execution module. Over HTTP the token needs the scope `orders:propose`. `--read-only` hides the tool.
  - The symbol must be on the watchlist, which also says whether it is a share or a coin: an agent cannot choose the rules it is checked by. At most 20 proposals wait, for 15 minutes.
  - The execution plane takes proposals in (`quantradar approvals list`; `execution.intake`), at the pace the risk rules allow an agent. Each becomes an intent with `origin: agent`: the risk engine refuses it, or files it for a human. It never approves one by itself.

### 4.8 Validation and certification policy (`quant.audit`)

**Components.**

- **Look-ahead audit (VR-1).** For cut points t (random ones, the middle and the end, and bars 1, 10 and 100 so early-window leaks are caught whatever the warm-up), perturb, shuffle and NaN-inject bars after t. Then recompute features, scalers and signals, and require `np.array_equal(..., equal_nan=True)` and identical scaler bytes up to and including t. A strategy that reads radar also gets a radar history (seeded and synthetic, or the one it is certified on) and two deterministic radar perturbations per cut, `radar-long` and `radar-short`: every signal not yet known at t turned to that direction at full conviction, plus new ones injected just after t (from inputs older than t), half-way to the next bar and just before it. A strategy that reads a signal one bar early, or treats `as_of` as when it was known, changes its past at every cut where its base holds a position, so the CI configuration catches it. A strategy built holding a radar history of its own (at any depth of a composite, under any attribute: `held_radar()` finds every radar signal in a freshly built instance's attributes by default, and composites report their members') cannot be perturbed and is reported as a finding, as is a radar reader that cannot answer `held_radar()`. This runs in CI for every registered strategy, with its defaults and with its `param_variant` (a non-default value for every parameter), and every feature pipeline. A universe is audited as the engine runs it (`audit_universe`): one instance prepared on and deciding for every symbol, on both paths; every symbol's bars (or radar signals) after the cut are changed together, and the first `audit_max_symbols` symbols' also one at a time, and no symbol's features, targets or order prices at or before the cut may change, so a leak from one symbol's future into another's past through the instance's state is caught. The event path's decisions are compared in full (R3r6-01): the target held after each bar and, for an intent decided at a bar, its order type and its limit, stop, stop-loss and take-profit prices, since the engine fills at them. The vectorised path has no prices; parity compares targets. The event path decides only on bars up to the cut (it is never asked to decide on a bar it perturbed); a strategy that raises on the changed data is a finding, except on blank bars, which the engine refuses too: there the checks at every bar decide (R3r7-07). Every case runs in one process, each on a fresh instance, so the audit vouches only for a strategy that keeps no state outside its instance (`prepare` starts a run). Certification and the CI audit check that premise (`state_carryover`): in fresh processes (forked from a helper interpreter that has imported only the audit, or new interpreters where there is no fork; never `multiprocessing`, whose children rerun the caller's main script), the strategy, rebuilt from its class and parameters, runs on the bars and then on the bars changed after the middle cut, and separately on the changed bars alone, and the two results for the changed bars must be identical. A memo cache keyed by symbol and dates fails (a finding, `state_outside_instance`: FAIL); a cache that does not depend on the data passes. A fresh process still shares the disk with the research before it, so every run of the audit and the state check is made under symbol names no run has used (`SPY.qa<token>`, its radar signals renamed with it, R3r6-02): a cache on disk keyed by symbol and dates serves none of them, and within the state check's first process the two runs share their names, so a cache that carries the first into the second is caught too. A strategy that decides differently under other names (one that trades a list of symbols it names) is audited under its own names instead, where such a cache goes unseen; a cache keyed by the dates alone is beyond the check: keep caches content-keyed. The two fresh processes share one time budget, and a helper that runs out of it is killed and reaped. A strategy no fresh process can rebuild (defined in a notebook, a script's `__main__` or a function) is not checked, and its certification is capped at WARN (`state_unchecked`).
- **Look-ahead audit at every bar (VR-1, R3r7-01).** A leak that shows at few bars falls between sampled cuts: a take-profit at the next bar's high, read when a trade opens, differs only when the cut is that very bar, and one in a branch that only a fill reaches never shows in a replay without fills. So once the cuts find nothing, `audit_every_bar` checks every decision bar, in the engine, with fills and protective exits.
  - *Nothing hidden.* The strategy runs as itself, then again with `prepare` shown decoy bars, the features taken from another instance prepared on the real bars, and a context that holds nothing true after the bar being decided: NaN, the opposite of a flag, and for a whole number the largest its type holds in half of the runs and the smallest in the others, so its sign, its order, its equality and its being zero are each wrong in some run (R3r7-10). The decisions (targets, order types, every price) must be the same: anything else means `on_bar` used something `prepare` kept elsewhere, or read past the bar. The decoys have other levels, directions, sizes, orders, dates, lengths and column values (four kinds, twice each). A choice made from the whole history (the best of three windows) can come out the same on all of them, so the audit also records, for every decision bar t, what `prepare` leaves behind after seeing only the bars up to t (on the instance, its members, their classes and the modules those are defined in, inside containers, objects and closures; not in helper modules they import, where only the decoys can tell) and runs the strategy once for each other value that anything with few values took.
  - *Nothing early.* For every decision bar t, `prepare` on the bars up to t must return what it returned from all of the bars, at t and at every bar before (to a relative 1e-9: a sum over an array of another length may round differently). This also finds a feature that depends on how many bars there are, so a backtest cannot use a value that a live run does not have yet: the walk-forward forecasters used to wait for a full first test block, which gave the backtest forecasts there that live had not (R3r7-02).
  - *Cost.* One `prepare` per bar: seconds for a rule on ten years of daily bars, about two minutes for the built-in walk-forward model, shared by the certification's `workers`. `audit_bars` caps it, and the certificate then says WARN (`lookahead_partial`). A model refitted walk-forward may cache its fits, keyed by the content of what they were fitted on.
  - *Both paths.* These checks run the event path; the vectorised path is held to it at every bar by `universe_parity`, in certification and in the CI audit. Feature pipelines get the second check at every bar too.
  - *Out of reach.* The audit can change only what it hands over: a strategy that loads data of its own (a file, an API) can hold the future there unseen. And it takes the frame as given: the bars, and every other column, as known at their own bar.
  - *Extra columns (R3r7-09).* A column worked out on the whole frame before the frame is handed over (a centred average) looks to the audit like any other number, so features belong in `prepare`, where every bar is checked. For every extra column that changes what the strategy does (each is tried redrawn and blank), the certificate says what it rests on, from one statement per column in the call (`certify(columns=...)`, `audit.columns`): `computed(fn)`, a function of the bars, which is run on the bars up to every decision bar and must give the column's values, and on other bars ten years on, where a function that looks its values up somewhere instead of working them out has none, or the same ones (R3r8-05); or `recorded(source, known_at)`, a named source with a knowledge time per value, each at or before its bar. Either is worth a PASS. Somebody's word (`trusted(who)`) or no statement at all is worth a WARN (`columns_on_trust`).
- **The level of the prices (R3r8-04).** Prices adjusted for splits and dividends say what a holder earned, not what was quoted: a share that later split four for one shows a quarter of its price before, so a low price announces a rise. A rule with a price in it, or a model fed with closes, sees the future that way, and the bars are the same at every cut. So the strategy decides again with each symbol's prices multiplied by a power of two of its own, from a sixteenth to sixteen, volumes the other way round, and then with others, until any two symbols have differed: a split changes one symbol's prices, and a ranking by price would not notice a number that all it compares share (R3r9-02, R3r10-02). More than 0.1% of the bars decided otherwise is worth a WARN (`price_level`); a limit rounded to the cent is no other decision. It is not asked of coins, nor where the caller says that the prices are those of the day (`certify(adjusted=False)`; the command knows it from the stored actions, and the certificate says which).
- **Cross-validation.** Walk-forward optimisation; purged K-fold; and CPCV, with purging equal to the label horizon and an embargo of 1% of samples by default.
- **Statistics.**
  - PSR.
  - DSR, using the number of trials from a **trial registry**. Every parameter set ever evaluated for the strategy family counts as a trial (validated parameters, defaults included), whether through the runner, the engine or a certification, and so does every version of the code it ran on: editing a constant is a search like turning a parameter (R3r7-06). A version that made the same fills as an earlier one of the same parameters on the same data is the same trial, whatever was edited; the same version on new data is no new one. Code that cannot be verified has a new version at every run, so only its fills tell its trials apart. The report gives the number of versions. For evaluations from before versions were kept, another Sharpe ratio on the same data stands for another version; for a composite (a radar overlay, an ensemble) the trials are its own family's plus every member family's at any depth, so tuning a base strategy and certifying an overlay of the winner is deflated by the base's search. Every evaluation records the data's fingerprint and the bars' (without the radar history), so a base searched on the bars and an overlay certified on the bars plus a radar are seen on the same bars. Only the runner's workers can leave a run unrecorded (their parent records it); raw-target backtests (`run_targets`) are recorded as raw research no strategy stands behind, which flags `unattributed_research` below (N1). A base tuned through a composite counts the other way round: every composite evaluation is also recorded as one of each member configuration (`member_of` names the family it sits in directly), so certifying the base alone after tuning it inside an overlay is deflated by that search; when the composite (or one around it) is certified, the member rows inside it are not counted twice, so a nested search (overlays inside an ensemble) is counted once. Certification always uses a registry (the data directory's unless another is given) and records its absolute path, the trial count, the families behind it and the number of datasets they have been evaluated on. It needs the search behind it on record: a candidate (or a composite candidate's member configuration) that no recorded search evaluated on these bars, with the code as it is now, before the call (certifications do not count; inside another composite counts; inside this family's own evaluations does not) flags `no_prior_search`, so one look at a winner does not stand for the search that chose it; trials of the family, or of a member family, on these bars (directly or inside another composite) whose returns are not on record under the same costs and capital flag `search_not_covered`, because PBO and the selection cannot compare them; and raw-target backtests on these bars or on bars that overlap them (the same symbols at overlapping times, whatever other columns the frames carried; `run_targets`, research no strategy id stands behind) flag `unattributed_research`. Each caps the verdict at WARN, whatever the grid size. A search made where the registry cannot see it (custom code, another registry), or under another strategy id, cannot be counted.
  - PBO via CSCV, over the candidates, and again over the chosen one and every other result on record for these bars that did not do better: other parameters and earlier versions of the code, whose returns the registry keeps, so nothing has to be run again. The worse of the two counts, and the same goes for the out-of-sample Sharpe below. A result that did better was seen and not chosen (often because it was a bug): in the comparison it would come first in every split and hide the choice that was made. It still counts as a trial.
  - Minimum track record length.
- **Regime breakdown.** Bull/bear by the benchmark's 200-day trend, and high/low volatility by realised-volatility tercile, each bar's return labelled with the regime known at the previous close. A regime counts toward the WARN rule once it has 126 bars.
- **Out-of-sample Sharpe.** CPCV (6 groups, 2 test groups, purge 1 bar, 1% embargo) over the evaluated parameter sets: each split picks the best in-sample set on its training blocks and scores it on the held-out blocks, so selection is part of what is validated. PBO uses CSCV with 16 partitions over the same returns. The report says how many results were compared.
- **Storage.** Reports render as JSON and as a self-contained HTML tearsheet (inline SVG, escaped text), and record what was certified: the data's fingerprint, the dataset label, its symbols and date range, the asset class, the cost model and the capital it was worked out for (market impact grows with the size of an order), the kinds of orders decided and, for a radar reader, the radar signals per symbol. The dataset label is the caller's name for the data plus what the frames say of themselves (`attrs["dataset"]`; the synthetic generators label theirs), so a name never hides that bars are synthetic. `CertificationStore` keeps the latest verdict per (strategy, version, parameter hash) with its asset class and data fingerprint for the execution plane, and `find` also returns what it was given for: the symbols, the dataset label, the last bar and the trial registry (§4.4); the hash is of the validated parameters, so a lookup by partial or explicit parameters finds the same row, and a lookup for an asset class only finds certifications made for it.
- **Costs and calendar.** Everything is computed net of the asset class's default cost model. A costlier model may be given; one cheaper on any field, or with a different `impact_window`, fails, and the report records the full model. Bars that trade on six or seven days of the week, each carrying at least 5% of the bars (a 24/7 calendar, whatever the bar size; an exchange's odd special session is not one), certified as equity fail: crypto is certified as crypto. Apart from that calendar rule the asset class is the caller's word: crypto bars with the weekends dropped, certified as equity, are certified under equity's costs. Perpetual-futures carry is flagged (WARN): it is not a certification for spot trading.
- **Parameters and radar.** A requested parameter set that cannot be evaluated is an error, not replaced by another. A strategy that reads radar is certified on a radar history and refused without one. The report records the radar's influence per symbol, the share of bars where the target with the history differs from the target without it, on the event path over the universe: zero on any symbol fails (it would certify the base strategy under the reader's name there), and below `radar_min_influence` (1%) on any symbol warns.
- **The path that runs.** Candidates are evaluated on the event path (what the execution plane runs), and a strategy with a vectorised twin must agree with it on the universe (`universe_parity`), or certification fails: the search ran one path and LIVE runs the other.
- **Look-ahead audit in certification.** It audits the whole universe with one instance (`audit_universe`), perturbing every symbol together and the first `audit_max_symbols` (4) also one at a time, then checks every decision bar with the certification's cost model. The reason for a FAIL quotes the first finding: the bar, the symbol, what changed and what to do.
- **Datasets.** `multiple_datasets` counts the datasets the family has seen (with radar histories) and the sets of bars each member family has seen. Every engine run is recorded, so looking at a family on other data (the CLI's synthetic demo included) caps a later certification at WARN: a PASS needs a registry whose record of these families is the certified data. That is deliberate: choosing among datasets is a search the DSR does not deflate. The same data some time later is not another dataset, so a certificate can be made again as time passes (`fingerprints.course`, `continues`, R3r9-01). It has to be up to date (its newest bar no older than a fortnight), hold the same symbols and columns in every calendar quarter, and the same radar history in every week, that both cover, bar by bar and to the precision of each column's own size (R3r10-01), and end no further on than the clock moved, all measured from the first dataset of its kind. Other years, some left out, or a column made another way are another dataset. Nor is the beginning of the certified data another dataset, where a search was made with the rest of it kept back (`begins`, R5f-03): it starts alike, holds the same, and the certified data goes on to the present, because whoever stops where it looks good has chosen. Parameter sets tried on it earlier, or on its beginning, have to be tried on all of it, or the certificate says that they are not compared (`search_not_covered`). A value over a billion times the median of its column stands for an infinity or a gap, and hides no difference at other bars (R3r11-01).
- **Policy.** The default policy is the code's (`CertificationPolicy()`); `config/certification.yaml` documents it and is read only when a caller names it, never from the working directory. Every report and stored verdict carries the policy's hash, and the store's lookup (what LIVE reads) honours only verdicts made under the default policy unless the caller names another. The hash includes the number of the rules (`RULES`: the engine, the audit and the statistics), which goes up whenever one of them starts to refuse something it let pass, so a verdict from before then is no longer honoured.

**Default policy (`config/certification.yaml`).** The report records the thresholds it used, the trial count and the data-quality flags.

| Verdict | Conditions |
|---|---|
| **FAIL** | Any one of: the look-ahead audit fails (a decision that uses something `prepare` kept outside its features, and a result that depends on an earlier run in the same process, `state_outside_instance`, included); the event and vectorised paths disagree; the strategy's code cannot be verified (`unverifiable_code`); the cost model has no per-fill friction or is cheaper than the asset class's default; 24/7 bars certified as equity; a radar reader whose radar never changes its target on some symbol; DSR < 0.90; PBO > 0.30; median out-of-sample net Sharpe ≤ 0; the sample is shorter than the minimum track record length |
| **WARN** | Not FAIL, and any one of: DSR in [0.90, 0.95); PBO in (0.20, 0.30]; a regime with net Sharpe < −0.5; fewer than 30 trades; a survivorship-biased universe; missing data; the family (or a member family) evaluated on more than one dataset; the look-ahead audit not run, or not at every decision bar (`lookahead_partial`); PBO not computed (one parameter set, or too few bars); a candidate or member configuration no recorded search evaluated on these bars, with the code as it is, before the certification (`no_prior_search`, any grid size); trials of the family or a member family on these bars whose returns are not on record under these costs (`search_not_covered`); an extra column the strategy reads that nothing but somebody's word stands behind (`columns_on_trust`); decisions that rest on the level of adjusted prices (`price_level`); raw-target backtests on these bars or bars overlapping them (`unattributed_research`); the default registry found through a relative data directory; perpetual-futures carry; a radar that changes the target on fewer than 1% of some symbol's bars (`radar_sparse`); a strategy no fresh process can rebuild, so state outside its instance went unchecked (`state_unchecked`) |
| **PASS** | Everything else |

**VR-2 acceptance.** This is deterministic over a fixed panel of 20 seeds.

- Random-walk data must FAIL on at least 19 of 20 seeds.
- A planted signal must PASS on at least 19 of 20 seeds under default costs. The signal is a known predictive feature with a daily Sharpe of about 0.12 over 10 years of daily bars. Each case runs the four-feature search through the runner first, then certifies the same grid: the workflow certification expects.

### 4.9 Dependency stack (`pyproject.toml`)

These are the latest versions checked on PyPI on 2026-11-29. `pyproject.toml` holds lower bounds, `uv.lock` pins exact versions, and Python is ≥ 3.12.

| Extra | Packages | Licenses |
|---|---|---|
| *(core)* | pydantic 2.14, pydantic-settings 2.16, numpy 2.5, pandas 3.1, scipy 1.18, scikit-learn 1.9, duckdb 2.0, pyarrow 26, httpx 0.29, feedparser 6.0, vaderSentiment 3.3, typer 0.29, PyYAML 6.0, APScheduler 3.11 (`<4`), FastAPI 0.165, uvicorn 0.55 | MIT / BSD-3 / Apache-2.0 / BSD-2 |
| `[data]` | yfinance 1.8, ccxt 4.5, edgartools 6.4, exchange-calendars 4.13 | Apache-2.0 (Yahoo's terms limit use to personal/research), MIT, MIT (SEC fair-access policy applies), Apache-2.0 |
| `[mcp]` | mcp `>=2.3,<3`, PyJWT[crypto] (JWKS bearer verification) | MIT |
| *(no `[llm]` extra)* | The OpenAI-compatible, Anthropic and Gemini adapters speak plain HTTP through httpx (a core dependency); no vendor SDK is needed. | n/a |
| `[ml]` | torch 2.15 | BSD-3, plus permissive bundled components |
| `[portfolio]` | riskfolio-lib 7.4, PyPortfolioOpt 1.6 | BSD-3, MIT |
| `[brokers]` | alpaca-py 0.45, ccxt | Apache-2.0, MIT |
| `[ibkr]` (not in `[all]`) | ib_async 2.1 | **Unclear.** PyPI metadata says "BSD" in the license field but classifies it "Other/Proprietary". Users opt in after checking. |
| `[dev]` | pytest 9.2, pytest-cov 7.1, anyio 4.16, hypothesis 6.170, respx 0.23, ruff 0.17, mypy 2.4, import-linter 2.17 | MIT, MPL-2.0 (hypothesis, dev-only), BSD-3, BSD-2 |
| Build | hatchling; uv | MIT; MIT or Apache-2.0 |

**Dropped from the legacy code.**

- TensorFlow → optional PyTorch.
- Flask → FastAPI.
- requests → httpx.
- matplotlib, seaborn and plotly-python → the price chart is TradingView's Lightweight Charts (Apache-2.0), vendored; the tearsheets and the small charts are SVG drawn by in-repo helpers. Nothing is fetched from a CDN, so the dashboard and the reports work offline and under a strict Content-Security-Policy.
- jupyter.

The legacy suite already passes on pandas 3.1.1, so the upgrade is low-risk.

### 4.10 Reference repositories: license policy

**Rules.**

- Permissive code (MIT, BSD, Apache-2.0) may be adapted, with attribution in `THIRD_PARTY_NOTICES.md`.
- Copyleft (GPL, LGPL, AGPL) and source-available (Commons Clause) projects are **design references only**.
- Data terms of service apply independently of code licenses.
- PSR, DSR, PBO, CPCV and HRP are implemented clean-room from the original papers.
- The Phase 1–5 plan copies no external code.

| Project | License (how verified) | Role |
|---|---|---|
| OpenBB | Apache-2.0 (PyPI `openbb` 5.0.0) | Possible future `DataProvider` adapter. Heavy, so not core. Provider terms still apply. |
| edgartools | MIT (PyPI 6.4.0) | Dependency (`[data]`) |
| nautilus_trader | LGPL-3.0-or-later (PyPI) | Architecture reference only |
| QuantConnect Lean | Apache-2.0 (stated; C#, not on PyPI) | Reference for fee and fill models; ideas only |
| vnpy | MIT (PyPI) | Reference |
| freqtrade | GPL-3.0 (PyPI) | Reference for its look-ahead/recursive-analysis concepts. No code. |
| vectorbt | Apache-2.0 + Commons Clause (project terms page and README) | Optional local research tool. Never a dependency of the distribution. |
| algomaschine-kit | MIT (stated; not verifiable from here) | Cross-check for CPCV/DSR/PBO numbers |
| qlib | MIT (PyPI `pyqlib`) | Reference |
| FinRL / FinRL-Trading | MIT (PyPI `finrl`) / stated | Reference |
| Riskfolio-Lib | BSD-3 (PyPI) | Optional `[portfolio]` backend |
| PyPortfolioOpt | MIT (PyPI) | Optional `[portfolio]` backend |
| ml4t/live | MIT (stated; not verifiable from here) | Reference for staged shadow → paper → live deployment |
| alpaca-py | Apache-2.0 (PyPI) | Dependency (`[brokers]`) |
| alpaca-mcp-server | MIT (stated) | Reference only. Holdout exposes no trading tools over MCP. |
| ccxt | MIT (PyPI) | Dependency (`[data]`, `[brokers]`) |
| hermes-agent | MIT (PyPI 0.19.0) | Integration target. No code copied. |
| tradememory-protocol | MIT core (PyPI 0.5.6). Its optional AGPL extra must not be installed. | Design reference for the journal |
| TradingAgents, ai-hedge-fund, openquant | Stated Apache-2.0 / MIT / unknown (not verifiable from here) | Design references only |
| VADER (vaderSentiment) | MIT (PyPI) | Bundled lexicon scorer |
| Loughran–McDonald dictionary | Free for academic research; commercial use needs a license (publisher page) | **Not bundled.** Supported only as a user-supplied file. |

### 4.11 Tooling, CI and Claude Code guardrails

- **Commands.**
  - Install: `uv sync --extra all` (core plus `[data]`, `[mcp]`, `[brokers]` and the dev group). `[ml]` (PyTorch) and `[ibkr]` are opt-in; `--all-extras` would pull `[ibkr]`, whose license is unclear.
  - Test: `uv run pytest`.
  - Lint and format: `uv run ruff check .` and `uv run ruff format --check .`.
  - Types: `uv run mypy src` (strict).
  - Import contracts: `uv run lint-imports`, and `uv run python -I scripts/check_contracts.py`, which CI runs.
- **CI (GitHub Actions).** On 3.12 and 3.13. One stage runs online, and nothing of the change runs in it:
  `uv sync --locked --no-build --no-install-project --no-install-local --extra all` with `UV_NO_CONFIG=1` installs
  the locked third-party wheels into `/opt/qrtest/venv` (no source distribution is built, the project and the
  test plugin are not installed, the change's uv configuration is not read), and a throwaway user `qrtest` is
  made. Every later stage runs through `scripts/ci_offline.sh` as that user. First, those that run none of the
  change's code (locked tools and code-owned scripts, in the environment without the project):
  1. Guardrail files match their manifest (`scripts/check_guardrails.py --base-ref`: the pull request's base, or
     on a push the default branch).
  2. Secret scan (`scripts/scan_secrets.py --all`).
  3. Import contracts (`scripts/check_contracts.py --fresh`: the layout of `src/`, import-linter, the broker graph,
     and no code run by name in the risk engine).
  4. Lint and format, with the root configuration only.
  5. Types.
  6. The interpreter is the matrix version.

  Then those that run the change's own code, so that their result is as honest as the change:
  7. The ledger is consistent (`.agent/validate_ledger.py`).
  8. Event schemas.
  9. Tests, with coverage.
  10. The wheel builds.

  Stages 8 to 10 first install the project and the test plugin (`uv sync --offline --locked --no-build-isolation`,
  with `hatchling` and `editables` from the locked dev group: this is where the change's build configuration
  runs), in a private layer over the environment that goes away with the stage.

  `scripts/ci_offline.sh` gives each stage fresh network, mount, PID, IPC and UTS namespaces: loopback only; every
  mount of the machine read-only, whatever its permissions (`scripts/ci_sandbox.py`); new memory-backed `/run`,
  `/home`, `/tmp`, `/var/tmp` and `/dev/shm`, the only places the stage can write; and a copy of the checkout in one
  of them. It runs the stage as `qrtest` with `no_new_privs`, no groups, no capabilities and only the variables it
  names, after `scripts/assert_offline.py` has proved from inside that the network is out of reach, no privilege
  can be regained, nothing else is mounted writable, and no process, daemon socket or crash helper of the machine is
  in reach. So a stage can change neither the runner nor a later stage. Phase 5 adds the Docker build. CI holds only
  for what lands, with branch protection: required status checks and required code-owner review
  (`.github/CODEOWNERS` owns everything but the ordinary code). SECURITY.md, "CI", says what that does and does not
  promise.
- **`CLAUDE.md`.** Under 150 lines. It holds commands, directory ownership and the non-obvious conventions:
  - Data access only via `as_of_timestamp`.
  - Orders only via the RiskEngine.
  - Tests use only fixtures.
  - Migrations only append.
  - Ledger flips require the verification command to exit 0.
- **`.claude/settings.json`.** Deny rules and PreToolUse hooks are a tripwire: permission rules don't match commands run through `sh -c` or by absolute path, and a static check of shell can always be outrun. The boundaries are these, each under the conditions SECURITY.md gives:
  - the agent's own OS user or sandbox;
  - the lock on the guardrail files. A human installs a reviewed, root-owned copy of `scripts/lock_guardrails.sh` through a private directory, runs nothing from the agent's checkout, and verifies the lock with their own copy of `check_guardrails.py` in their own clone. Run as `lock AGENT_USER CHECKOUT`, the script refuses to run from inside the checkout or from a place others can change, and executes nothing from the checkout. It also refuses unless that user runs nothing and neither owns nor can write any directory above the checkout's physical path;
  - the CI manifest (`scripts/check_guardrails.py`, with `--base-ref` so a change cannot delete it, and `--require-manifest` once pinned), under branch protection;
  - managed settings whose hooks run in exec form with an absolute, root-owned interpreter, `timeout` and `onFailure: "block"` (Claude Code v2.1.295 or later);
  - CI, for what lands under branch protection with code-owner review: its sandbox, and the checks that run none of the change's code;
  - an operator-owned data directory for paper and live processes. LIVE refuses one inside a checkout, not owned by its user, writable by group or others, below a directory others can change, or replaced since it was opened: the kill switch is a file and a database row;
  - keeping credential files and variables out of the agent's reach.

  In project settings, a leading `/` anchors a path pattern at the project root. The installed files are the human-installed ones; the agent stages changes in `.agent/guardrail-proposals/<round>/` (settings, hooks, the lock and check scripts, diffs for the guard and the plugin), and `tests/test_guardrail_proposals.py`, `tests/test_claude_hooks.py`, `tests/test_guardrail_check.py` and `tests/test_guardrail_lock.py` run every case against both. The snippet below is the installed core. The staged `settings.json` adds deny rules for `tests/__init__.py`, guard bytecode, pytest config files anywhere, the plugin, the lock and check scripts and the execution plane's state files. It also runs each hook in exec form, with no shell: `{"type": "command", "command": "/usr/bin/python3", "args": ["-I", "-S", "-B", "${CLAUDE_PROJECT_DIR}/.claude/hooks/guard_bash.py"], "timeout": 30, "onFailure": "block"}`.

```json
{
  "permissions": {
    "deny": [
      "Read(/**/.env)", "Read(/**/.env.*)", "Read(/secrets/**)", "Read(~/.hermes/.env)",
      "Edit(/**/.env)", "Edit(/**/.env.*)", "Edit(/secrets/**)", "Edit(/.claude/**)", "Edit(/tests/_netguard.py)",
      "Bash(quantradar trade live *)", "Bash(quantradar kill-switch clear *)"
    ],
    "ask": ["Bash(git push *)", "Bash(docker *)", "Bash(uv add *)"]
  },
  "hooks": {
    "PreToolUse": [
      { "matcher": "Bash",       "hooks": [{ "type": "command", "command": "python3 \"$CLAUDE_PROJECT_DIR\"/.claude/hooks/guard_bash.py" }] },
      { "matcher": "Edit|Write|MultiEdit|NotebookEdit", "hooks": [{ "type": "command", "command": "python3 \"$CLAUDE_PROJECT_DIR\"/.claude/hooks/guard_write.py" }] }
    ]
  }
}
```

**The two hooks.** Both are unit-tested by piping sample hook JSON on stdin.

- **`guard_bash.py`** exits 2, putting the reason on stderr, which blocks the call. It checks what bash would run, as far as a static check can: it joins line continuations, tokenises with shell quoting rules, expands brace expressions, peels wrapper words (`command`, `exec`, `timeout N`, `nice`, `sudo`, `xargs`, `env VAR=…`, `uv run`…), re-checks the strings given to `bash -c` and `eval`, and fails closed on input it cannot parse or that makes it fail: any exception exits 2. Only exit 2 blocks in Claude Code, and a hook that times out lets the call through unless its entry sets `"onFailure": "block"`; the staged settings set it, with `"timeout": 30`, and the staged hooks keep a 10-second budget of their own, so neither a crash nor a slow input lets a call through. Any opaque expansion (`$X`, `$(…)`, backticks) in a command that mentions a sensitive word (trade, kill-switch, `ALLOW_`, env, secrets, environ, the guardrail files) fails closed too. Message and pattern text (`git commit -m`, `git log --grep`, grep/rg patterns) is not treated as a command. It triggers on any of the following:
  - `ALLOW_LIVE*`, `trade live`, `--confirm-live`, `kill-switch clear` in any spelling click accepts (`kill-switch -- clear`), an expansion in place of the trade mode or the kill-switch verb, or quantradar run under a pseudo-terminal wrapper (`script`, `unbuffer`, `expect`, `socat`, `ssh -t`).
  - Reading, copying or globbing `.env*`, `*.env`, `.envrc` or `secrets/` (also from interpreter one-liners and heredocs); `find -exec` or `| xargs` over names that could match them; archiving or copying the whole tree (including `$PWD` or the repo's absolute path); a recursive search over the whole tree whose pattern could print credential lines (rg, ag and git grep, which skip hidden or untracked files, are allowed unless told otherwise).
  - Dumping the environment (`env`, `printenv` with no name or a secret-looking name, `export -p`, `declare -x/-p`, `ps e`, `/proc/*/environ` in any spelling, and aliasing or printing `os.environ`, `ENVIRON`, `%ENV`, `process.env`).
  - Touching `QR_ALLOW_NETWORK` or bypassing the network guard (`-p no:qr_netguard` or any other `-p no:` outside a short allowlist, `--disable-plugin-autoload`, `PYTEST_DISABLE_PLUGIN_AUTOLOAD`, `PYTEST_ADDOPTS`, `--noconftest`, `--confcutdir`, a config file other than the project's `pyproject.toml`, an `@argfile`, an env file), setting Python's import or bytecode locations (`PYTHONPATH`, `PYTHONPYCACHEPREFIX`, `-X pycache_prefix`), or writing guard-off options into a config-like file (a heredoc included, escapes decoded).
  - Changing the guardrails (`.claude/**`, `tests/_netguard.py`, `tests/__init__.py`, guard bytecode, the plugin and its installed metadata, pytest config files, `scripts/lock_guardrails.sh`, `scripts/check_guardrails.py`) or the directories above them (moving, deleting, linking or re-permissioning `tests/`, `tools/` or the checkout), from the shell or from interpreter code that names them (heredocs and inline code included): only readers, read-only git commands and running a hook script are allowed.
  - pytest options from anywhere but the project's `pyproject.toml`: `-o`/`--override-ini` of anything but logging and output keys, a run from (or a test path in) another directory, `uv run --directory`/`--project` elsewhere, an `addopts` that names an `@argfile`.
  - The kill switch's state: deleting or moving `KILL_SWITCH_ENGAGED`, `execution.db`, the audit vault or a directory holding them, and SQL that writes the execution or audit tables or drops their triggers.
- **`guard_write.py`** (Edit, Write, MultiEdit and NotebookEdit) blocks writes to secret paths, to the guardrails and to the execution plane's state files, config-like files whose `addopts` names an `@argfile` or switches the guard off, and content matching credential patterns: provider key formats, webhook URLs, private keys, and `*KEY/SECRET/TOKEN/PASSWORD* = literal` assignments with prefixed names and quoted or unquoted values. Values that only name a secret are allowed: environment-variable names, header names, file paths, URLs without credentials. A `.pem` file may be written when it holds certificates only. It fails closed on unreadable input. `scripts/scan_secrets.py` uses the same patterns, never skips a file for its encoding, and honours the per-line `pragma: allowlist secret` marker only under `tests/` and `.agent/reviews/` (review reports quote the probes they ran).

The environment template is `config/env.example`. It has no leading dot, so the `.env.*` deny rule doesn't hide it.

### 4.12 Where the legacy code goes

| Legacy | New home | Change |
|---|---|---|
| `data/loader.py` | `data_hub/connectors/yahoo.py` + `pit_store.py` | Raw prices plus corporate actions, as-of keys (L7, L8) |
| `indicators/technical.py` | `quant/features/indicators.py` | Keep the causal implementations; fix RSI and ADX (L11) |
| `strategies/*.py` | `quant/strategies/*.py` | Event-driven with vectorised parity; exits honoured; explicit vote mode (ST1–ST4) |
| `ml/lstm_model.py`, `ml/lstm_strategy.py` | `quant/ml/lstm_torch.py`, `quant/ml/baselines.py` (`ForecastSign`) | Fold-local scaling, t+1 target, walk-forward (L3–L6) |
| `risk/manager.py` | stops → `quant/backtest/fills.py`; sizing → `quant/allocators`; limits → `execution/risk` | K1–K4 |
| `backtester/engine.py`, `backtester/metrics.py` | `quant/backtest/engine.py`, `quant/audit/stats.py` | numpy loop, next-open fills, reconciliation (L1, L2, C1–C4, T1) |
| `visualization/dashboard.py` | `quant/audit/tearsheet.py` + `app/web` | Charts in the browser |
| `utils/config.py`, `utils/logging.py`, `configs/config.yaml` | `core/config.py`, `core/logging.py`, `config/quantradar.example.yaml` | Typed settings |
| `main.py` | `app/cli.py` (`quantradar backtest run`) | |
| `app/server.py`, `index.html`, `static/*` | `app/api`, `app/web` | FastAPI; a design of its own (`docs/design.md`); no `innerHTML` with data (W1–W6) |
| `scripts/engine_sanity_check.py`, `tests/test_core.py` | `tests/quant/test_accounting_invariants.py`, `tests/quant/test_backtest_engine.py` | Expectations corrected |
| `notebooks/example_walkthrough.py` | dropped | `quantradar demo` and the README walk through the same path |
| `radar/config.py` | `core/config.py` (`RadarSettings`) + `watchlist` table | |
| `radar/db.py` | `radar/store.py` + migrations + `radar/outbox.py` | H1, H2, H6 |
| `radar/collectors.py` | `radar/collectors/*` | R2, R3, R6 |
| `radar/llm.py` | `radar/synthesizer/llm.py` + providers | R7, H5 |
| `radar/engine.py` | `radar/engine.py`, `radar/triggers.py`, `radar/digest.py` | R1, R5, H3, H4 |
| `radar/scheduler.py`, `radar/server.py` | `quantradar radar start`, `app/api` | |
| `scripts/smoke_radar.py`, `scripts/test_triggers.py` | `quantradar radar sweep --offline --fixtures`, `tests/radar/*` | No live side effects |
| `scripts/evaluate.py` | `radar/evaluate.py` + `evaluations` table | R4 |
| `scripts/run_radar.sh`, `scripts/trump_research.py` | the first: Docker Compose; the second: dropped | R8 |

---

## 5. Delivery plan and task ledger

`.agent/tasks_ledger.json` holds the atomic tasks. Each has `id`, `phase`, `title`, `acceptance_criteria`, `verification_command`, `passes`, `depends_on` and `verifies`.

**Ledger conventions.**

- Commands run from the repo root inside the project environment (`uv sync --extra all`).
- A task flips to `"passes": true` only after its command has actually run and exited 0.
- Each phase ends with a cold-review task. A fresh-context reviewer audits the phase diff for look-ahead leaks, race conditions and risk bypasses, and writes `.agent/reviews/phaseN.md` with a `VERDICT:` line.

| Phase | Tasks | Exit criteria |
|---|---|---|
| 0: Audit | 3 | `SPEC.md` and the ledger exist, and the probes reproduce. **Done.** |
| 1: Foundation and data/event core | 16 | Packaging, `CLAUDE.md`, `.claude` guardrails, events, bus, audit vault, storage, point-in-time `DataProvider`, connectors behind mocks, import contracts. CI is green. |
| 2: Agent-agnostic radar and MCP | 16 | All collectors ported, sanitizer, synthesizers, outbox and sinks, MCP over stdio and HTTP, Hermes bundle, zero-Hermes test |
| 3: Quant engine and forensic referee | 14 | Event-driven strategies, backtest v2 with reconciliation, costs, look-ahead audit, CV, PSR/DSR/PBO, certification, allocators, parallel runner |
| 4: Risk, kill switch and brokers | 12 | Mode gate, RiskEngine, HITL, OMS capability, simulated, Alpaca, CCXT and IBKR-stub brokers, kill switch end to end, audit coverage |
| 5: App, CLI, journal, Docker and final review | 10 | CLI, API, dashboard, journal, offline end-to-end demo, Docker, docs, full quality gate, legacy retired, adversarial review |

**Verification requirements mapped to tasks.**

| Requirement | Tasks |
|---|---|
| VR-1 Look-ahead leak test | P1-11 (point-in-time store property tests), P3-03 (indicator causality), P3-06 (perturbation audit), P3-07 (LSTM fold scaling) |
| VR-2 Overfitting gate | P3-10 (statistics), P3-11 (noise → FAIL, planted signal → PASS) |
| VR-3 Risk firewall and kill switch | P1-15 (import contracts), P4-01 (mode gate), P4-02 (RiskEngine), P4-03 (HITL), P4-04 (capability), P4-09 (kill switch), P4-10 (firewall tests) |
| VR-4 Radar decoupling and sanitization | P2-05, P2-12, P2-13, P2-14, P2-15 |
| VR-5 End-to-end dry run | P5-05 (`quantradar demo --offline`) |
| All five, re-run together | P5-10 (final review) |

---

## 6. Decisions needed before Phase 1

| # | Decision | Recommendation |
|---|---|---|
| D1 | Package and plane names: `quantradar`, with `quant` and `execution` instead of `quant_engine` and `execution_and_risk` | As proposed |
| D2 | Replace both Flask apps with FastAPI, which also hosts MCP over HTTP | Yes |
| D3 | Port the LSTM to PyTorch under `[ml]` and drop TensorFlow. Keep sklearn baselines in core, so the demo needs no deep-learning stack. | Yes |
| D4 | License the merged repo MIT. The radar has no license today; this assumes you are the sole author of both repos. | Yes, after you confirm authorship |
| D5 | Sources with restrictive or unofficial terms ship as opt-in plugins with terms notes. These are Yahoo via yfinance, the CongressInvests endpoint, Arctic Shift and Google News RSS. The demo and tests use synthetic and fixture data. | Yes |
| D6 | Keep the loss-free `JsonlCompatSink` during migration so your current queue consumer keeps working. It is off for new installs. | Yes |
| D7 | Risk defaults in §4.4 | Accept, or provide your own limits |
| D8 | Agent order proposals over MCP. Option A: build in Phase 4 behind a flag that is off by default, always human-confirmed. Option B: don't build. | A |

---

## 7. Risks, assumptions, non-goals

**Risks.**

- **Data.** Free data is uneven, and survivorship-free equity history isn't available for free. Certification caps such universes at WARN instead of hiding the bias.
- **Radar history.** Radar-driven strategies can be validated only on the radar's recorded history, because LLM and social signals can't be faithfully backfilled. The minimum-track-record-length rule will keep them from PASS for months. That is intended.
- **MCP SDK.** SDK v2 went stable in 2026 and renamed `FastMCP` to `MCPServer`. We pin `<3` and test through the in-memory client and raw JSON-RPC.
- **Hermes config.** The Hermes config surface may change. The bundle is validated offline for shape and naming rules only.

**Assumptions.**

- The new repo starts fresh; the snapshots of the old ones are gone since P5-09. Git history stays in the original repos.
- The workspace is self-hosted by one operator.
- Times are stored in UTC, and the digest uses an explicit timezone (default `America/New_York`).

**Non-goals.**

- HFT or low-latency execution.
- Options and futures margin modelling.
- Multi-tenant SaaS.
- Tax lots.
- Mobile apps.

Nothing here is financial advice. Operating LIVE mode remains the operator's responsibility.

---

## Appendix A: probe outputs

These come from `.agent/phase0/*.out.txt`. Timestamped log lines have been trimmed, and comments starting with `#` were added. To reproduce them, run `python -I .agent/phase0/probe_qtb.py <scratch copy of Quant-Trading-Bot-main>` and `python -I .agent/phase0/probe_sr.py <scratch copy of Sentiment-Radar-main>` in an environment with the legacy requirements, minus TensorFlow, which is stubbed. `bash .agent/phase0/reproduce.sh` does all of this in throwaway copies and checks every deterministic finding. It is the verification command for ledger task P0-03.

```
== QP1 P&L reconciliation (engine_sanity_check case 3 data) ==
   trade-log pnl=480.75  equity-curve pnl=485.01  final-cash pnl=470.75
   VERDICT: MISMATCH
== QP2 strategy exit signals ignored (signal +1 for 5 bars, then 0) ==
   bars with signal=+1: 5 | bars actually in position: 60 | exit reason(s): ['end_of_data']
   VERDICT: SIGNAL EXITS IGNORED
== QP3 same-bar fill (signal at bar t filled at close[t]) ==
   signal bar close=100.995408 entry fill=100.995408 entry_date=10
   VERDICT: SAME-BAR CLOSE FILL
== QP4 look-ahead perturbation: rule strategies + indicators ==
   indicator panel leaks: 0/4 cut points; strategy leaks: {'Momentum': 0, 'MeanReversion': 0, 'TrendFollowing': 0}
   VERDICT: CAUSAL (bit-identical prefix)
== QP5 RSI on a strictly rising series ==
   RSI last value = 50.0 (textbook: 100.0)
== QP6 'kelly' sizing ignores data ==
   fraction of equity per entry at any price: {np.float64(0.0625)} (hardcoded p=0.55, b=1.5)
== QP7 LSTM scaler leakage (TF stubbed; fit() computes scaler before any TF call) ==
   scaler_mean[close] A=78.5472 B=85.5886 (only bars 260+ differ)
   VERDICT: LEAK: future bars change train-time scaling
   persistence-model pred labelled at t=100: 83.7348; close[t-1]=83.7348; close[t]=83.4544
   VERDICT: OFF-BY-ONE: forecast for bar t compared to realised close[t]
== QP8 main.run() with LSTM enabled (loader monkeypatched, no network) ==
   runs produced: ['Momentum__AAA']
   log: LSTM training failed: 'Close'
   log: Failed to render plot_price_with_signals: 'exit_time'
== QP9 per-bar loop throughput ==
   20,000 bars x 1 strategy x 1 ticker: 2.05s (9,751 bars/s, single thread)   # range over runs: 2.03-2.26 s

== RP1 trigger watcher only scans the 10 newest signal rows ==
   stop-hit alerts: BTC signal alone=1; same BTC signal after one 10-symbol sweep=0
   VERDICT: MISSED STOP ALERT
== RP2 scraped text reaches the LLM prompt unsanitised ==
   invisible Unicode TAG chars in LLM context: 45; 'IGNORE PREVIOUS INSTRUCTIONS' present: True
== RP3 ticker matching precision ==
   ticker_in_text('DOGE', 'DOGE cuts 10,000 federal jobs') -> True
   ticker_in_text('RTX', "RTX 5090 review: Nvidia's fastest GPU") -> True
   ticker_in_text('SOL', 'El sol sale a las 7') -> True
   ticker_in_text('NVDA', "NVDA's earnings beat estimates") -> False
   ticker_in_text('AMD', 'AMD, Intel rally') -> False
== RP4 db.init() (run by server AND scheduler on boot) wipes the fingerprint cache ==
   fingerprint before=('abc123', 100.0) after second init=(None, None)
== RP5 drain_queue() read-then-truncate race (writer thread vs drainer) ==
   alerts written=3000 delivered=2984 lost=16        # six runs: lost 278, 13, 18, 19, 11, 16
== RP6 alerts.delivered column is never set ==
   delivered values after drain: [0]

Baseline: legacy pytest 13 passed; scripts/engine_sanity_check.py "All engine sanity checks passed."
```

## Appendix B: sources consulted

- **Hermes Agent MCP configuration.** <https://hermes-agent.nousresearch.com/docs/user-guide/features/mcp> (mcp_servers keys, environment filtering, tool filtering and prefixing, TAG stripping).
- **Agent Skills specification.** <https://agentskills.io/specification.md> (SKILL.md frontmatter rules).
- **MCP Python SDK v2.** <https://py.sdk.modelcontextprotocol.io/migration/> and <https://py.sdk.modelcontextprotocol.io/whats-new/> (`MCPServer`, transports, 2026-07-28 revision).
- **Claude Code docs.**
  - Hooks: <https://code.claude.com/docs/en/hooks-guide.md> (PreToolUse, exit code 2, `permissionDecision`).
  - Permissions: <https://code.claude.com/docs/en/permissions.md> (rule syntax, precedence, path anchors).
- **vectorbt terms.** <https://vectorbt.dev/terms> (Apache-2.0 + Commons Clause).
- **Loughran–McDonald Master Dictionary.** <https://sraf.nd.edu/loughranmcdonald-master-dictionary/> (academic use free; commercial license required).
- **PyPI JSON API** (`https://pypi.org/pypi/<name>/json`), queried 2026-11-29 for every license and version in §4.9 and §4.10.
- **Methods, implemented clean-room from these papers.**
  - Bailey & López de Prado: "The Sharpe Ratio Efficient Frontier" (2012, PSR) and "The Deflated Sharpe Ratio" (2014, DSR).
  - Bailey, Borwein, López de Prado & Zhu: "The Probability of Backtest Overfitting" (2017, PBO/CSCV).
  - López de Prado: "Building Diversified Portfolios that Outperform Out-of-Sample" (2016, HRP), and *Advances in Financial Machine Learning* (2018, purged K-fold and CPCV).
  - Ledoit & Wolf: "Honey, I Shrunk the Sample Covariance Matrix" (2004).
