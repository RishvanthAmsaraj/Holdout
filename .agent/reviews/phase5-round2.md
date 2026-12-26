# Phase 5 cold review, final, round 2: the app, my own findings checked

**Summary.** All five findings of round 1 are fixed as I reported them. The new account of a halt can say "all of it" while a position is still
held, and the new coin charts can mix currencies. Open: no blocker, 2 majors.

Checked 2026-12-24/25. Probes: `/tmp/qr_verify/<name>.py`, run from there with `/home/claude/quantradar/.venv/bin/python -B <name>.py`;
`web.sh` starts the real server and headless Chrome on loopback and stops them (output: `web.out`). Round 1 is in `phase5-round1.md`.

## My findings

| Finding | State | Evidence |
|---|---|---|
| R5-01 an assumed 100,000 dollars | fixed | `d1_numbers`: worth 9,476.82 and every limit as the engine has it. Before anybody asked the account the Desk says "Not known yet" (`web.out`) |
| R5-02 limits at the last fill's price | fixed | `d2_shadow_usage`: loss today 11.41 % on the page and in the engine |
| R5-03 yesterday's price, days off by one | fixed | `d3_last_price`: candles carry their session, the rail shows the quote of 20 s ago, a fill stands on its own day |
| R5-04 "Live trading is blocked" | fixed | `d4_live_blocked`: not said any more; the last order sent is shown |
| R5-05 a halt's failures vanish | fixed as reported, **broken in two variations** | `web.out`: still there after 17 s, and after leaving the page and coming back. See R5r2-01 |
| The schema without the token | fixed | `a1_routes`: 401, like every other route |
| `/ws/radar` never notices a reader leave | fixed | `web.out`: the server stops on SIGTERM |
| "Turned down by alice" | fixed | `w1_who`: her approval is named, also on the order's own sheet |
| Coins never on the chart | fixed, **but see R5r2-02** | `d5_coin_chart` |
| Very large numbers answer 500 | fixed | `a1_routes`: 422 |
| Old approvals, and modes mixed | fixed, by reading | `app/desk.py` (`_approvals` asks by id), `controls.py`, `routes/desk.py` |

Text from outside is still shown as text only: 88 answers with markup in every string, five pages, nothing created or run (`web.out`).

## Open

### R5r2-01 (major) After a halt the Risk page can say "all of it" while a position is still held, or after an order filled.
**Place:** `app/desk.py:323` counts a position as settled once our own close has filled and our book is empty, whatever the account holds;
`app/desk.py:318` counts an order that could not be cancelled as settled when it is over, also when it is over because it filled.
`views/risk.js` (`whatIsLeft`) then writes "What the halt did: all of it".
**Evidence:** `d6_after_halt.py`:
```
our book 10, the account 25 (15 bought by hand)
   the halt said: ['PAPER alpaca: AAPL is not closed (15 of 15 still held, our book says 0)']
   the page: {'left': [], 'settled': 1, 'flattened': False}
a cancel that fails: the halt said ['... order ord-69b3... may still fill (its cancel is not confirmed)']
   it FILLED after the halt; the page: {'left': [], 'settled': 1} | the account holds AAPL 10, MSFT 3
```
The terminal and the vault have it right; the page contradicts them. (The heading is from the script; I read the data, not this case in a browser.)
**A fix must:** settle a position only when the account is known not to hold it, and say of an order that it filled.

### R5r2-02 (major, narrow) Bars in euros are shown as the dollar price of a coin.
**Place:** `app/desk.py:182`: for a coin the first stored name by the alphabet is taken, whatever `execution.ccxt_exchange` and
`ccxt_quote` say. `kraken:BTC/EUR` comes before `kraken:BTC/USD`.
**Evidence:** `d5_coin_chart.py`, both stored, dollar bars that end at 100,000 and a quote of 100,500 dollars:
```
chart ends at 85000.0 | rail: {'last': 100500.0, 'change': 0.182} | what is traded: BTC/USD
```
A rise of 18 % that did not happen. Whoever fetched euro prices before the configuration refused them has both. A step is not affected: it
reads the configured pair. **A fix must:** show the pair that is traded, or name the one that is shown.

## Not checked
The Docker image; the demo from the start (a finished one was used); phones and the light theme; several dashboards at once; real vendors'
prices; a page that shows R5r2-01 in a browser.

VERDICT: CHANGES
