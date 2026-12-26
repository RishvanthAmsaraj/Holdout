# Third-party notices

## In this repository

| What | Where | Licence |
|---|---|---|
| Lightweight Charts™ 5.4.0, Copyright (c) 2026 TradingView, Inc. (<https://www.tradingview.com/>) | `src/quantradar/app/web/static/vendor/lightweight-charts/` | Apache-2.0 (`LICENSE` beside it) |
| Special Gothic, Copyright 2023 The Special Gothic Project Authors (<https://github.com/AlistairMcCready/Special-Gothic>) | `src/quantradar/app/web/static/fonts/` | SIL Open Font License 1.1 (`special-gothic-OFL.txt` beside it) |

The dashboard links to TradingView at its foot, as the Lightweight Charts licence asks. Keep that link.

The logo is drawn from Special Gothic's outlines.

## Installed with it

These are dependencies: installed from PyPI, not copied here.

| Package | Licence | Needed for |
|---|---|---|
| apscheduler | MIT | core |
| duckdb | MIT | core |
| fastapi | MIT | core |
| feedparser | BSD-2-Clause | core |
| httpx | BSD-3-Clause | core |
| numpy | BSD-3-Clause and others | core |
| pandas | BSD-3-Clause | core |
| pyarrow | Apache-2.0 | core |
| pydantic | MIT | core |
| pydantic-settings | MIT | core |
| pyyaml | MIT | core |
| scikit-learn | BSD-3-Clause | core |
| scipy | BSD-3-Clause | core |
| typer | MIT | core |
| uvicorn | BSD-3-Clause | core |
| vadersentiment | MIT | core |
| yfinance | Apache-2.0 | `[data]` |
| ccxt | MIT | `[data]`, `[brokers]` |
| edgartools | MIT | `[data]` |
| exchange-calendars | Apache-2.0 | `[data]` |
| mcp | MIT | `[mcp]` |
| pyjwt | MIT | `[mcp]` |
| alpaca-py | Apache-2.0 | `[brokers]` |
| torch | BSD-3-Clause | `[ml]`, not in `[all]` |
| riskfolio-lib | BSD-3-Clause | `[portfolio]`, not in `[all]` |
| pyportfolioopt | MIT | `[portfolio]`, not in `[all]` |
| ib_async | BSD-2-Clause | `[ibkr]`, not in `[all]` |

## Read, not copied

SPEC §4.10 lists the projects that were studied, with their licences. No code of a GPL, LGPL or Commons Clause project is
in this repository.
