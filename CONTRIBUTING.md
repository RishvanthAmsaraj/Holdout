# Contributing

Five things can be added without touching the core: a collector, a strategy, an allocator, a broker and an alert sink.
Each section below is a complete, working example; the test suite runs every one of them (`tests/test_docs.py`).

## Set up

```sh
uv sync --extra all
uv run pytest -q
uv run ruff check . && uv run ruff format --check . && uv run mypy src && uv run lint-imports
```

Tests run offline, on fixtures, without keys. A test that reaches for the network fails. Read [CLAUDE.md](CLAUDE.md) for
the rules that hold for people and coding agents alike, and [SPEC.md](SPEC.md) for why things are as they are.

A change needs a test that fails without it. A fix for something that can cost money needs one that shows how.

**What you may copy.** Code under MIT, Apache-2.0 or BSD can go into the core, with its notice in
[THIRD_PARTY_NOTICES.md](THIRD_PARTY_NOTICES.md). GPL, LGPL and Commons Clause projects are for reading, or for an
optional plugin of its own; none of their code comes in here.

**Layers.** `app > execution > radar > quant > data_hub > core`: a module imports only from below its own. Only
`execution.oms` may import a broker adapter. The import contracts check this.

## A strategy

Say what the target should be at one bar, from features of the bars up to it. `prepare` must keep to the past: the
value at bar *t* may use bars up to *t* and nothing later. An audit changes the future and fails the strategy if any
earlier decision moves.

```python
import numpy as np
import pandas as pd
from pydantic import Field

from quantradar.quant.strategies.base import BarContext, BaseStrategy, StrategyParams, variant


class BreakoutParams(StrategyParams):
    window: int = Field(55, ge=2, le=1000, description="bars in the channel")


class Breakout(BaseStrategy):
    """Long above the highest close of the last ``window`` bars, short below the lowest, else as before."""

    id = "breakout"
    Params = BreakoutParams
    params: BreakoutParams
    param_variant = variant(window=20)  # a second setting, for the audits

    @property
    def warmup_bars(self) -> int:
        return self.params.window + 1

    def prepare(self, frame: pd.DataFrame) -> dict[str, np.ndarray]:
        before = frame["close"].shift(1).rolling(self.params.window)
        return {"high": before.max().to_numpy(), "low": before.min().to_numpy()}

    def rule(self, ctx: BarContext) -> tuple[float, str, dict[str, float]]:
        close, high, low = ctx.value("close"), ctx.feature("high"), ctx.feature("low")
        target = 1.0 if close > high else -1.0 if close < low else ctx.target
        return target, f"close {close:.2f} against {low:.2f} to {high:.2f}", {"close": close}
```

Register it from your own package, then ask the audit:

```toml
[project.entry-points."quantradar.strategies"]
breakout = "my_package.breakout:Breakout"
```

```sh
quantradar backtest audit --lookahead -s breakout
quantradar backtest certify --symbol SPY -s breakout -p "window=[20,55,100]"
```

If your strategy reads files of its own (weights, tables), list them in `files()`, so that a certificate knows them. A
column that is not price or volume needs a word on where it comes from (`columns=` of `certify`), or it is not certified.
If you make the audits or the certification stricter, raise `RULES` in `quant/audit/certificates.py`: older verdicts
then stop counting.

## An allocator

From a table of past returns to weights. `Constraints` carry the target, the caps and whether shorts are allowed.

```python
import pandas as pd

from quantradar.quant.allocators.base import DEFAULT, Constraints, cap_weights, clean_returns


class InverseRange:
    """Less of what moved over a wider range."""

    id = "inverse_range"

    def weights(self, returns: pd.DataFrame, constraints: Constraints = DEFAULT) -> pd.Series:
        clean = clean_returns(returns)
        raw = 1.0 / (clean.max() - clean.min())
        capped = cap_weights(raw.to_numpy(), constraints.target, constraints.max_weight, constraints.long_only)
        return pd.Series(capped, index=clean.columns)
```

## A collector

It asks one source and returns items. Use the context's HTTP client, which is rate limited, cached and offline in tests,
and `make_item`, which cleans every text. Name the source's terms: people see them before they turn it on.

```python
from typing import Any

from quantradar.radar.collectors.base import BaseCollector, CollectorContext, RawItem, make_item


class PuzzleCollector(BaseCollector):
    """The difficulty of mining a coin, as one number."""

    id = "puzzle"
    kind = "macro"
    ttl_s = 3600
    terms_note = "Example API: public, attribution requested."
    enabled_by_default = False

    async def fetch(self, ctx: CollectorContext) -> list[RawItem]:
        body, fetched = await self.get_json_at(ctx, "https://api.example.com/difficulty")
        value: Any = body.get("difficulty") if isinstance(body, dict) else None
        payload = {"difficulty": value}
        return [make_item(self.id, self.kind, None, payload, fetched_at=fetched, numeric_fields=("difficulty",))]
```

```toml
[project.entry-points."quantradar.collectors"]
puzzle = "my_package.puzzle:PuzzleCollector"
```

A price that is delayed must say when it was quoted (`quoted_at` in the payload), or the radar takes it for new.

## An alert sink

It sends one alert. Raise `SinkError` when that failed: the outbox tries again later, with the same id, so whoever
receives it can drop a repeat. Say `retryable=False` when trying again cannot help.

```python
from quantradar.core.events import RadarAlertEvent
from quantradar.radar.sinks.base import SinkError, title


class PrinterSink:
    """Alerts on paper."""

    name = "printer"

    def __init__(self, print_line: object = print) -> None:
        self._print = print_line

    async def send(self, alert: RadarAlertEvent) -> None:
        if not callable(self._print):
            raise SinkError("there is no printer", retryable=False)
        self._print(f"{alert.alert_id}  {title(alert)}")
```

Add it to `build_sinks` in `radar/sinks/__init__.py`, with its settings in `SinkSettings`.

## A broker

This is the one place where a mistake moves money, so the contract is strict (`execution/wire.py`):

- `submit` raises `BrokerRejected` only when the broker **said no**. A timeout, a reset or an answer you cannot read
  raises anything else: the order may be there, and the OMS will ask for it.
- `refresh` and `cancel` return `None` only when the broker **said** that it has no such order, asked by our id. If it
  cannot be asked by a client's own order id, it cannot be supported: an order whose answer was lost could never be found.
- `filled_quantity` is `None` when the report does not say. Quantities and fees are cumulative.
- `account` names the account behind the credentials, so that no order is settled by what another account says.
- Every call ends within a time limit of its own.
- Round so that no order asks for more, or pays more, than was approved.
- PAPER must reach the broker's practice environment or refuse. Never fall back to the live one.

Put the adapter in `execution/brokers/`, wire it in `OMS._build` and give paper and live credentials different names. Copy
`tests/execution/brokers/test_alpaca.py` and make every test in it pass.

**Another crypto exchange** needs no adapter: add its ccxt id to `VENUES` in `execution/brokers/ccxt.py` and to `SHAPES` in
`tests/execution/brokers/test_ccxt_venues.py`. Those tests show, with ccxt's own classes, that our order id is sent and that
the exchange can be asked by it. Without both, it stays out.

## Pull requests

One concern each. CI runs the tests without a network on Python 3.12 and 3.13, the type checker, the linters, the import
contracts and a secret scan. Changes to the guardrails (`.claude/`, the network guard, `pyproject.toml`, the workflows) need
a person's approval: see [SECURITY.md](SECURITY.md).
