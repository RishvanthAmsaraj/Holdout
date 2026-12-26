# Holdout: notes for coding agents

Read `SPEC.md` for the architecture. The task ledger is `.agent/tasks_ledger.json`. This file holds only what you can't infer from the code.

## Commands

```bash
uv sync --extra all                      # env: core + data/mcp/llm/brokers extras + dev group (Python 3.12)
uv sync --extra all --extra ml           # adds PyTorch for the LSTM (large download)
uv run pytest                            # offline suite (network and slow tests deselected)
uv run pytest -m slow                    # benchmarks
uv run ruff check . && uv run ruff format --check .
uv run mypy src                          # strict
uv run lint-imports                      # plane boundaries and the order firewall
uv run python -m quantradar.core.events --write-schemas schemas/   # after changing an event model
python3 -I .agent/validate_ledger.py     # ledger consistency
uv run quantradar demo --offline --out /tmp/qr-demo                 # end-to-end dry run
```

## Layout and ownership

| Path | Owns | Must not import |
|---|---|---|
| `src/quantradar/core` | config, events, bus, audit vault, storage, clock, ids | any other plane |
| `src/quantradar/data_hub` | point-in-time data, universes, connectors, synthetic data | radar, quant, execution, app |
| `src/quantradar/quant` | strategies, features, ML, allocators, backtest, audit referee | radar, execution, app |
| `src/quantradar/radar` | collectors, sanitizer, synthesizers, outbox, sinks, MCP server | execution, app |
| `src/quantradar/execution` | risk engine, modes, HITL, OMS, kill switch, brokers | app |
| `src/quantradar/app` | CLI, API, dashboard, journal, demo | |
| `integrations/hermes` | Hermes skill and config only; core code never mentions Hermes | |

`uv run lint-imports` enforces the table; CI runs `uv run python -I scripts/check_contracts.py`, which also refuses what the graph cannot see (a package directory without `__init__.py`, native code, anything else in `src/`). Only `execution.oms` may import `execution.brokers`. `execution.risk` never imports radar code, LLM SDKs, `mcp` or `httpx`.

## Conventions that matter

- **Point in time.** Read market data only through a `DataProvider` with an explicit `as_of_timestamp`. Stored timestamps are UTC-aware. `knowledge_ts` is when a value became knowable: filing date for insider data, bar close for prices.
- **Orders.** Strategies return `StrategyIntent`s; they never size against broker state or call a broker. Only `RiskEngine` can mint an `ApprovedOrder`, and `OMS.submit()` accepts nothing else.
- **No LLM in the order path.** LLM output may become a `RadarSignal`, never an order, a size or a risk limit.
- **Untrusted text.** Everything scraped passes through `radar.sanitize` before it reaches an LLM, a database row or an MCP response. MCP output marks third-party text under `external_text`.
- **Money.** Use `Decimal` in intents, orders and fills. Use floats in research and bars.
- **Costs.** Backtests and `SimulatedPaperBroker` share one `CostModel`. A zero-cost run is refused unless the research override is set, and the override is recorded in the certification.
- **Migrations.** Append-only, numbered, in `core.storage.migrate`. Never DROP or rewrite data at startup.
- **Tests.** Offline and deterministic. Every test directory is a package, so `tests/__init__.py` installs the network guard (`tests/_netguard.py`, executed from source) before any test module runs, and the `qr_netguard` pytest plugin (`tools/pytest-qr-netguard`, a dev dependency) adds proxy removal, guarded subprocesses and per-test checks; they block non-loopback sockets, DNS and curl_cffi. CI runs nothing of the change online, and every step after the install in a sandbox (`scripts/ci_offline.sh`): offline, as a throwaway user, with every file of the machine read-only and nothing left behind. A new file at the repository root (a `hatch.toml`, a `uv.toml`, a `conftest.py`) is code-owned: say why in the change. Use `respx` or fakes for HTTP. Build fake credentials at runtime (`"sk-" + "x" * 40`), because the write hook blocks literal keys; a deliberate fixture line in `tests/` can end with `# pragma: allowlist secret`.
- **Shell commands.** Write commands out literally. The Bash hook fails closed on `$X`, `$(...)` or brace expressions next to sensitive words (trade, env, secrets, `ALLOW_`), and checks inline interpreter code.
- **Optional extras.** Import optional libraries (yfinance, ccxt, edgar, mcp, torch, alpaca, LLM SDKs) inside functions, or in modules listed in `tests/test_packaging.py::EXTRA_GATED`.

## Ledger rules

- Set a task to `"passes": true` only after you have run its `verification_command` and seen exit code 0. Append the run to `history`.
- Each phase ends with a fresh-context cold review written to `.agent/reviews/phaseN.md`. The review ends with `VERDICT: APPROVE` or `VERDICT: CHANGES`.

## Safety

Deny rules (`.claude/settings.json`) and PreToolUse hooks (`.claude/hooks/`) are a tripwire; the boundaries are the agent's own OS user or sandbox, the human's lock on the guardrail files, the CI manifest and sandbox under branch protection, an operator-owned data directory for paper and live processes, and secrets kept out of reach (SECURITY.md). Never:

- read or write `.env*` or `secrets/`
- run `trade live`
- set `ALLOW_LIVE_TRADING`
- clear the kill switch (or touch its files: `KILL_SWITCH_ENGAGED`, `execution.db`, the audit vault), or run quantradar under a pseudo-terminal wrapper (`script`, `expect`, `unbuffer`)
- disable the test network guard, set Python's import or bytecode paths (`PYTHONPATH`, `PYTHONPYCACHEPREFIX`), or give pytest options from outside `pyproject.toml` (`-o addopts`, `@argfile`, another directory)
- move, delete or edit `.claude/**`, `tests/_netguard.py`, `tests/__init__.py`, `tools/pytest-qr-netguard/**`, `scripts/lock_guardrails.sh`, `scripts/check_guardrails.py`, the directories above them, or a pytest
  config file (`pytest.ini`, `pytest.toml`, `tox.ini`, `setup.cfg`, a `pyproject.toml` under `tests/`) (a human changes the guardrails; stage a fix in `.agent/guardrail-proposals/<round>/` with tests
  and say so), or run `lock`/`unlock` on this checkout (`tests/test_guardrail_lock.py` locks only throwaway trees,
  as root in a mount namespace of their own; see SECURITY.md)

Live trading and clearing the kill switch are for a human operator at a terminal.
