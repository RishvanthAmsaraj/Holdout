# Interactive Brokers (IBKR)

Holdout ships an IBKR adapter **stub** (`quantradar.execution.brokers.ibkr.IBKRBroker`). It implements
the whole broker protocol, and every method raises `NotConfigured`, so nothing is ever routed to IBKR until
someone finishes and configures it. Orders reach any broker only through the risk engine, the execution-mode
gate and the OMS.

## License caveat: read this before installing `[ibkr]`

The adapter would use [`ib_async`](https://pypi.org/project/ib_async/), installed with the `[ibkr]` extra:

```bash
uv sync --extra ibkr
```

`[ibkr]` is deliberately **not** part of `[all]`, and `uv sync --all-extras` would pull it in. The
reason is its license metadata: PyPI lists "BSD" in the license field but classifies the package
"Other/Proprietary License". Until that is clarified upstream, check the project's actual license
yourself and decide whether it fits your use before installing it. Holdout does not vendor or copy any of
its code.

## Setting it up

1. Install and run IB Gateway or Trader Workstation, and enable the API (Configure, then API, then Settings):
   socket port 4002 for paper, 4001 for live, "Read-Only API" off only when you intend to trade.
2. Use a paper account first. In Holdout, PAPER mode is the default way to try a broker; LIVE needs every
   condition of the execution-mode gate (`ALLOW_LIVE_TRADING=true`, `quantradar trade live --confirm-live`
   with the typed account id, live-only credentials, a clear kill switch and a PASS certification).
3. Implement the five methods of `BrokerAdapter` in `ibkr.py` on top of `ib_async` (`placeOrder`,
   `cancelOrder`, `openTrades`, `positions`, and order status updates mapped to `OrderStatus`), keeping
   the `client_order_id` as the order reference so the OMS stays idempotent, and add mocked tests like
   `tests/execution/brokers/test_alpaca.py`.
4. Set `execution.equity_broker: ibkr` in your config file.

Until then, selecting `ibkr` keeps every order on the simulated broker in SHADOW mode and refuses PAPER and
LIVE routing with a clear reason.
