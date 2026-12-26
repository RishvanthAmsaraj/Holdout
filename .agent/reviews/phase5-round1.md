# Phase 5 cold review, final: the app

**Summary.** The door holds: every data route needs the token, the WebSocket and the Host check hold, and no text became markup in a real browser.
The numbers do not: in PAPER and LIVE the Desk and Risk pages show another book than the engine's. No blocker, 5 majors.

Reviewed 2026-12-24, cold: `app/**` (API, dashboard, demo), `docker/`, and the README's claims about them. Probes in
`/tmp/qr_final_exec/`; from the repository: `.venv/bin/python -B /tmp/qr_final_exec/<probe>.py`. The browser probes start the real
server and headless Chrome on loopback, and stop them by pid.

## Majors

### R5-01 (major) In PAPER and LIVE the dashboard shows an account of 100,000 dollars, whatever the real one holds.
**Place:** `api/main.py:64, 136` (`initial_cash`, which `serve` never sets), `routes/book.py:28`, `routes/desk.py:51, 74`.
The engine takes equity, cash and positions from the broker (R4r1-26). The Desk's "Worth" and "Cash" and every share of equity on the
Risk page come from an assumed 100,000 plus our fills. The profit in dollars is right; what it is a part of is not.
**Evidence:** `d1_numbers.py`, a practice account that began with 10,000 dollars:
```
the account: worth 9476.8180, holds 17.4394 AAPL at 70
Desk page:   worth 99,476.82, cash 98,256.06, P&L -523.18, mode PAPER
limit                    engine  Risk page   limit
max_position_weight      12.88%      1.74%     20%
drawdown_breaker          5.23%      0.00%     10%
```
A trader reads a tenth of the risk that is there. In LIVE it is the same code.
**A fix must:** show what the engine used: the account's own figures (or the last ones recorded, with their time), or say plainly that
the account is not known here and show no share of it.

### R5-02 (major) The Risk page values positions at the price of the last fill, so a loss does not show.
**Place:** `routes/desk.py:74` (`book_portfolio` without quotes); the Desk marks the same book at the newest quote (`routes/book.py:28`).
**Evidence:** `d2_shadow_usage.py`, 190 shares bought at 100 and quoted at 40:
```
Desk: worth 88,592.14, P&L -11,407.86
Risk: daily_loss 0.00% of 2% | drawdown_breaker 0.00% of 10% | max_position_weight 19.01% of 20%
what the engine is given for an approval now: {'daily_loss': '11.41%', 'drawdown_breaker': '11.41%'}
```
Both loss limits are long broken and the page shows them unused. By reading: orders on their way, which the engine counts toward
every exposure limit, are not in these figures either (`app/desk.py`, `usage`).
**A fix must:** work the page's figures out from the snapshot the engine would get, at the same marks and with the orders on their way.

### R5-03 (major) During the trading day the Desk shows yesterday's close as the price, and every candle one day late.
**Place:** `app/desk.py:173` (a bar is named by the UTC date of its end) and `:221` (a quote counts only if its date is later).
A daily bar from Yahoo or Stooq ends at the exchange's midnight, 05:00 UTC of the next day; a coin's at 00:00 of the next. So the bar of
the 23rd is called the 24th, and all day on the 24th no quote counts as newer. Fills are drawn on the candle of the day before.
The demo's bars end at 21:00 UTC, which hides it.
**Evidence:** `d3_last_price.py`, Thursday 2026-12-24, 12:30 in New York, bars through the connectors' own `daily_bar_frame`:
```
newest bars in the chart: ... ('2026-12-23', 99.74), ('2026-12-24', 100.0)    sessions they are of: ... 2026-12-22, 2026-12-23
rail: {'last': 100.0, 'at': '2026-12-24', 'change': 0.0026} | newest quote: 81.5, 20 s old | the engine would price it at 81.5
```
**A fix must:** name a bar by the session it covers, and show the newest price by its time, not by its date.

### R5-04 (major) In LIVE the Risk page says "Live trading is blocked" while orders for real money go out.
**Place:** `routes/controls.py:42`, shown by `views/risk.js:85` and below. The page asks the gate of the dashboard's own process, which never has the
typed confirmation, so the list is never empty. It says nothing about the terminal that trades.
**Evidence:** `d4_live_blocked.py` (a fake broker; the opt-in only in the mapping given to the gate):
```
the terminal's order for real money: FILLED | the broker got 1
the dashboard, mode LIVE -> 'Live trading is blocked': ['no live confirmation: run `quantradar trade live --confirm-live` ...']
```
**A fix must:** say what is known here (halted or not, the opt-in, the last live order and when), and never that trading is blocked
because this process could not trade.

### R5-05 (major) A halt that did not do everything says so for at most 15 seconds, then the page only says "Trading is halted".
**Place:** `app.js:62-65` (any later answer clears the banner; the status is asked every 15 s), `views/risk.js:115-120` (after an
error the page is not drawn again).
**Evidence:** `browser2.sh`, in Chrome; an order rests at a broker this server has no keys for:
```
 3 s later: button "Halt trading", Risk page "Trading is on", banner: "... a step failed: ... order ord-129d... may still fill
            (its broker cannot be asked)"
16 s later: button "Trading is halted", banner gone, Risk page "Trading is halted ... No order goes out."
```
What may still fill, and which position was not closed, cannot be read anywhere on the page any more; the order is listed only as
"Working at a broker". For the first seconds the page also contradicts the banner. **A fix must:** keep the halt's report on the Risk
page until it is cleared or settled, and redraw at once whether the halt succeeded fully or not.

## Minors
- `/api/openapi.json` answers without the token (`main.py:157`), though the docstrings say every `/api` route needs it. It holds the schema only, no data (`a1_routes.py`).
- `/ws/radar` never notices that a reader left (`ws.py:55-72`): each visit leaves a query every 5 s for good, and the server does not stop on SIGTERM (seen after 14 s).
- An order that alice approved and the engine then refused, or filed again, reads "Turned down by alice", in the vault too (`hitl.reject`); the sheet of an order she did approve names nobody (`w1_who.py`).
- Coins fetched with `data fetch BTC/USD --source kraken` never show on the chart: stored as `kraken:BTC/USD`, looked for as `BTC` (`d5_coin_chart.py`).
- `/api/proposals/9223372036854775807` and a `before` that large answer 500 (with the token; `a1_routes.py`).
- By reading: an approval older than the newest 500 reads "Waiting for a person" (`app/desk.py`, `_approvals`; `desk.js:30`).
- By reading: open orders and proposals of all modes stand in one list without their mode (`controls.py`, `app/desk.py`).

## Checked and found sound
- **Routes.** All 19 that the app documents, without a token and with a wrong one: 401 each time, the halt included; with the right one they answer. A Host that is not the bind: 400. No route clears, approves or places (`a1_routes.py`).
- **WebSocket.** No token, a wrong one, a message that is no object, a foreign Origin with the right token, a foreign Host: refused (1008). With the right token and its own Origin it streams.
- **Text from outside.** In Chrome, every string in 88 API answers was given a script, an image with an error handler and a `javascript:` link, on all five pages and in the finder: shown as text, nothing created, nothing run, no policy violation (`browser.sh`, `browser.out`). The scripts build no HTML, URL or selector from data.
- **What the queries take.** Quotes and markup in `symbol` find nothing and break nothing. Tearsheets are served sandboxed.
- **Docker, by reading.** An unprivileged user, a read-only root, no capabilities, the port on loopback only, no start without a token; secrets and data are kept out of the build. The app's container gets no broker keys, so a halt from there cannot cancel at a broker; it says so, for as long as R5-05 allows.
- `tests/app/test_dashboard_static.py` and `test_desk.py` pass.

## Not checked
The image was not built and the demo not run (I used a finished one). Real vendors' prices; the light theme; screen readers; the
phone layout beyond one size; the tearsheet's own text; a load of many readers; a proxy in front of the server.

VERDICT: CHANGES
