<img src="https://raw.githubusercontent.com/RishvanthAmsaraj/Holdout/main/docs/img/wordmark.svg" alt="Holdout" width="220">

[![License: MIT](https://img.shields.io/badge/License-MIT-blue.svg)](LICENSE)
[![CI](https://github.com/RishvanthAmsaraj/Holdout/actions/workflows/ci.yml/badge.svg)](https://github.com/RishvanthAmsaraj/Holdout/actions/workflows/ci.yml)

An open-source quant desk you host yourself: a market radar, a backtester that is hard to fool, and an order path with
one risk gate in it.

In quant research, the holdout is the data you keep back so that a strategy cannot fool you. That is the rule of this
platform: **nothing trades until it has worked on data it was never shown, and every order passes the same gate**,
whether a strategy, a person or an AI agent asked for it.

![The Lab: a backtest whose last quarter is covered by a pane of glass, with the knobs of the strategy beside it](https://raw.githubusercontent.com/RishvanthAmsaraj/Holdout/main/docs/img/lab.jpg)

## Try it

No account, no key, no money. You need [uv](https://docs.astral.sh/uv/) and Python 3.12 or later.

```sh
git clone https://github.com/RishvanthAmsaraj/Holdout && cd Holdout
uv sync --extra all
uv run quantradar demo --offline --out demo-data
uv run quantradar app serve --data-dir demo-data
```

Open <http://127.0.0.1:8000>. The demo runs the whole pipeline on synthetic prices in about a minute: radar signals, a
strategy search, its certification (it fails, as it should), more than 600 proposed orders, those that the risk engine
refused, and an audit chain.

The project was called QuantRadar until December 2026. The package and the command still are.

## See it

All of this is the demo above: synthetic prices, shadow orders, one strategy that failed its certification, as it should.

| Home: the desk at a glance | The Lab: the last 152 days stay behind glass | The book: every order and every rule it met |
|---|---|---|
| ![Home](https://raw.githubusercontent.com/RishvanthAmsaraj/Holdout/main/docs/img/screenshots/home.jpg) | ![Lab](https://raw.githubusercontent.com/RishvanthAmsaraj/Holdout/main/docs/img/screenshots/lab.jpg) | ![Orders](https://raw.githubusercontent.com/RishvanthAmsaraj/Holdout/main/docs/img/screenshots/book.jpg) |

| The radar: signals with where each came from | The journal: every round trip in context | Limits: how near each boundary is |
|---|---|---|
| ![Radar](https://raw.githubusercontent.com/RishvanthAmsaraj/Holdout/main/docs/img/screenshots/radar.jpg) | ![Journal](https://raw.githubusercontent.com/RishvanthAmsaraj/Holdout/main/docs/img/screenshots/journal.jpg) | ![Settings](https://raw.githubusercontent.com/RishvanthAmsaraj/Holdout/main/docs/img/screenshots/settings.jpg) |

## What it does

<img src="https://raw.githubusercontent.com/RishvanthAmsaraj/Holdout/main/docs/img/phone.jpg" alt="The same desk on a phone: what the book is worth, what needs you, how near the limits are" width="240" align="right">

**Radar.** Eighteen collectors read prices, filings, news, congressional trades and prediction markets. A rule-based or
an LLM synthesizer writes down ideas with where each came from. Agents can read them over MCP. Text from the internet is
marked as such everywhere, and nothing it says can place an order.

**Research.** An event-driven backtester with costs, and a certification that asks the questions people skip: does
anything look ahead, how many variants were tried, how likely is the best one luck, does it hold on every split of the
data. Each verdict is kept with the version of the code that ran.

**Dashboard.** Prices with your own fills on them, the radar's ideas, every order with every rule it met, the book's risk
over the past year, a journal and a calendar. In the **Lab** you turn a strategy's knobs and see what it would have done,
except for the last quarter: that stays behind glass until you look, and every look is on record. When you have it
judged, the certificate says what it did on those days, and whether anybody had seen them before. You can rehearse an
order and hear what the risk engine would say. You cannot send one: the page has no way to.

**Execution.** Four modes: `BACKTEST`, `SHADOW` (the default: a simulation), `PAPER` (your broker's practice account) and
`LIVE`. Every order is checked against more than 20 rules by a deterministic engine that no model can reach. Orders that trip a
soft limit, and all orders from agents, wait for a person at a terminal. One button halts everything.

**Record.** Every decision, order and fill stands in a hash chain. `quantradar audit verify` recomputes it.

## Use it on real prices

```sh
quantradar data fetch AAPL MSFT SPY        # or "Add symbols" in the dashboard
quantradar backtest certify --symbol AAPL --symbol MSFT -s momentum -p "lookback=[20,60,120]"
QR_EXECUTION__MODE=PAPER quantradar trade paper --symbol AAPL --symbol MSFT --strategy momentum
```

The last one needs `ALPACA_PAPER_API_KEY` and `ALPACA_PAPER_SECRET_KEY` in the environment. It makes one step: what the
strategy wants to hold after the newest daily bar, and orders for the difference. Run it once a day, after fetching.

`quantradar --help` lists everything. [config/quantradar.example.yaml](config/quantradar.example.yaml) and
[config/risk.yaml](config/risk.yaml) show every setting, [config/env.example](config/env.example) every key.

## Run it in Docker

```sh
export QR_API_TOKEN=$(openssl rand -hex 32)
docker compose -f docker/docker-compose.yml up --build
```

The dashboard listens on 127.0.0.1:8000 and asks for the token. `--profile llm` adds a local Ollama for the radar.

## Before you trade

This is software for research and education, not advice. Backtests are guesses about a past that will not repeat. A
certification lowers the odds of fooling yourself; it does not make money. Markets can move further and faster than any
limit here can act, and software fails.

LIVE needs `ALLOW_LIVE_TRADING=true` in the environment, `--confirm-live`, your account id typed at a terminal, a passed
certification of the exact strategy, and live-only keys. Do not remove any of that. Start in SHADOW, then PAPER, for
months. You alone answer for your orders, your taxes and your broker's rules. See the warranty disclaimer in
[LICENSE](LICENSE).

Data has owners too: [docs/data-terms.md](docs/data-terms.md) says what each source allows.

## Go further

- [SPEC.md](SPEC.md): how it is built, and why.
- [CONTRIBUTING.md](CONTRIBUTING.md): add a collector, a strategy, an allocator, a broker or an alert sink.
- [SECURITY.md](SECURITY.md): what is protected against what, and how to report a hole.
- [docs/design.md](docs/design.md): how the dashboard is designed.
- [integrations/hermes](integrations/hermes): the radar inside an existing Hermes agent.

MIT licence. Built with the work of others: [THIRD_PARTY_NOTICES.md](THIRD_PARTY_NOTICES.md).
