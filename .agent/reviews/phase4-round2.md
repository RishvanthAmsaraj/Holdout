# Phase 4 cold review, round 2: the order path

**Summary.** Nothing here gets an order past the RiskEngine, the gate or the halt, and approvals, crashes and the last review's worst five hold.
What fails is `trade paper` / `trade live`: a step stays in what the strategy wants out of, buys on dead prices, and orders twice. 4 blockers, 6 majors.

Reviewed 2026-12-24, cold: `execution/**`, `app/cli_exec.py`, `app/cli_data.py`, `core/proposals.py`, `radar/mcp/proposals.py`,
against SPEC §4.4 and §4.7. Round 1 is in `phase4-round1.md`. Every finding was run: the real command or the real classes, with a
fake account behind the OMS. From the repository: `.venv/bin/python -B /tmp/qr_final_exec/<probe>.py` (harness: `qr.py`).
LIVE was used only in `r1_exits.py`, on a fake broker, with the opt-in in the mapping handed to the gate.

## Blockers

### R4r2-01 (blocker) When the strategy turns from long to short, the step sells nothing and the account stays long.
**Place:** `session.py:66` (the model may be short whatever the limits say), `session.py:127-135` (one order for the whole turn).
The turn is one order of position plus short. As shipped (`allow_shorting: false`) `shorting` refuses all of it, the part that closes
too. With shorting allowed, the same order is twice the size and `market_order_notional` refuses it. Momentum, mean reversion and trend
following all turn like this. The command exits 0, so a cron job hears nothing.
**Evidence:** `s1_flip.py`:
```
day 0 (rising): AAPL wants +1.1945% | APPROVE | buy 11.9455 market -> FILLED
day 1 (-12%):   AAPL wants -1.0000% holds +1.0527% | REJECT | no order | shorting: ... can leave a short position
day 4 (-3%):    AAPL wants -0.9119% holds +0.9617% | REJECT | no order | lockout ...      still held: 11.9455 at 80.32
shorting allowed, day 1 (-12%): AAPL wants -1.5000% holds +1.3224% | REJECT | market_order_notional: 0.0282
```
**A fix must:** always send the part that closes, by itself and as a way out, whatever becomes of the short; and not want a short that
the limits forbid.

### R4r2-02 (blocker) A position with more than four decimals cannot be sold: the step rounds the sale up, past what is held.
**Place:** `session.py:172` (`quantize(Decimal("0.0001"))`, to the nearest).
Where the fee is taken out of the coin bought (`brokers/ccxt.py` says "often"), the account holds a little less than the round
number that was ordered. Selling rounds back up to it, so the order goes past flat and `shorting` refuses it, every day.
**Evidence:** `s3_rounding.py`, a fee of 0.1 % in kind, twelve prices:
```
holds 0.0195804 BTC, wants +0.0000%: REJECT shorting: ... can leave a short position -> left 0.0195804
exits refused: 12 of 12
```
**A fix must:** never ask for more than is held when closing: sell exactly the position, and round every other size toward zero.

### R4r2-03 (blocker) A symbol whose prices stopped is traded on them as soon as it stands beside a fresh one.
**Place:** `quant/frames.py:68` (`align`) before `session.py:106-108` (the check for stale bars).
`align` fills the missing days flat up to the newest bar of any symbol, so every frame ends today and the check sees nothing. Alone
the same symbol is refused. For coins the check itself is too wide: five days (`session.py:32`) is made for a long weekend.
**Evidence:** `s4_late_symbol.py`; MSFT's last bar is nine days old and it has lost 40 % since:
```
alone:        refused: the newest bar of MSFT is from 2026-12-15: fetch prices first
beside AAPL:  MSFT wants +1.6462% | APPROVE | buy 27.4375 market -> FILLED
a coin whose newest bar ended 4 days ago: BTC wants +1.7025% | APPROVE | buy 24.3209 market -> FILLED
```
**A fix must:** judge each symbol by its own last stored bar, before anything is filled in; and allow a market that never closes no
weekend.

### R4r2-04 (blocker) Two steps at the same time order the same position twice.
**Place:** `session.py:110, 119` (open orders are read once, at the start), `session.py:125-135`.
Each process decides on an account that does not show the other's order yet. The risk engine counts that order as exposure, but both
fit under the limits, and the duplicate rule compares exact quantities, which differ when the account's worth moved by cents.
SPEC §4.4: a step "that was missed or run twice does no harm".
**Evidence:** `s5_two_at_once.py`, two real processes, a broker that trades after 0.4 s, equity that varies by up to 20 dollars:
```
trial 0: at the broker [('buy', '15.9005'), ('buy', '15.9001')]; process 0: APPROVE | process 1: APPROVE
ordered twice in 5 of 8   (worth that never moves: 0 of 6; the duplicate rule caught 4, twice a process met a locked new database)
```
**A fix must:** let one step run at a time per data directory and mode, or refuse, in the transaction that stores an order, a
strategy's order for a symbol that already has one on its way.

## Majors

### R4r2-05 (major) With an account in another currency than the dollar, sizes and limits are worked out at dollar prices.
**Place:** `snapshots.py:182` (quotes from the radar, whose Kraken collector asks for `...USD` only), `session.py:127`, for any
`execution.ccxt_quote`. Bars, cash and the exchange are in that currency; the price that sizes and checks the order is not.
**Evidence:** `s6_currency.py`, `ccxt_quote: JPY`, asked for 1 %:
```
APPROVE | ordered 1.8754 BTC = 29,443,780 yen; the account had 15,700,000 yen: 188% of it; checked at 100000.0
```
The order caps passed. With euros the error is the exchange rate: smaller orders, and holdings valued too high in both loss rules.
`approvals approve` reads the same quotes. **A fix must:** price in the account's currency or refuse any other than the dollar.

### R4r2-06 (major) A missing key looks like a loss: the drawdown breaker halts, and with `kill_switch_flatten` sells everything.
**Place:** `oms.py:119-127` (`accounts`: whichever brokers have keys now), `snapshots.py:149-168` (one high-water mark per mode).
**Evidence:** `s9_two_accounts.py`: one terminal has the keys of a 100,000 stock account and of a 50,000 coin account never traded
here; the next step runs where only the first are set:
```
Alpaca only: AAPL ... sell 5.9961 | MSFT ... REJECT | drawdown_breaker | halted: True | held at Alpaca: {}
```
**A fix must:** keep start of day and peak per account, and compare only what was added up from the same accounts.

### R4r2-07 (major) A halt still waits for the audit vault: with it locked, five open orders keep the positions from being closed.
**Place:** `oms.py:263` (`apply` flushes with the default 5 s, `records.py:31, 113`), called for each answer in `halting._Visit._booked`.
The cancels go out at once, but each answer booked costs 5 s before the close is sent, and the deadline is 20 s. In the CLI the
waiting thread then ends with the process. SPEC §4.4: no step waits "for ... a vault that cannot be written" (R4r1-02).
**Evidence:** `h2_vault_locked.py`, another process holds the lock, nothing shortened:
```
1 open order:  returned after 16.0 s; close sent at 5.0 s
3 open orders: returned after 22.0 s; close sent at 15.0 s; told: it did not answer within 20 s
5 open orders: returned after 22.0 s; no close was sent; the account holds {'AAPL': 10}
```
It also tells orders whose cancel was confirmed at once as "may still fill". **A fix must:** touch the vault once, after everything.

### R4r2-08 (major) `flattened: true`, exit code 0, and the position is still held.
**Place:** `killswitch.py:239`; `closing._left` counts a close the broker has accepted as gone.
**Evidence:** `h1_flattened.py`, the market is closed, the broker accepts the close and holds it for the open:
```
error: None | flattened: True | failed: [] | closing {'AAPL': 'ord-...'} | the account still holds: {'AAPL': 10}
```
SPEC §4.4: "`flattened` is true only when nothing is left anywhere", and a position still held is named. Outside market hours that
is every halt that closes something. **A fix must:** say "flattened" only for what has traded, and name what still waits.

### R4r2-09 (major) A close above 1 % of the day's volume waits for a person, and in LIVE no person can approve it.
**Place:** `rules.py:438-443` (`participation` has no exemption for `sizing.reduces`; SPEC §4.4 lists volume among the limits that never
stop a way out); `cli_exec.py:506-540` (`approvals approve` never calls `gate.admit`; only `trade live` does, line 435).
**Evidence:** `r1_exits.py`:
```
sell all 15 held, average volume 1400: REQUIRE_CONFIRMATION [('participation', 0.0107)]      (unknown volume: the same)
approving it: it cannot be ordered here, and still waits: momentum 1+test was not admitted for LIVE ...      sent: 0
```
(The second line is a runtime built as `approve` builds it.) By the same path `confirm_required: true` stops every strategy order in
LIVE for good. **A fix must:** let closes pass this rule, and give `approve` the admission the strategy needs, checked anew.

### R4r2-10 (major) An exit is refused because something else that is held has no recent price.
**Place:** `cli_exec.py:294-300, 328`: a step asks for quotes of the symbols it trades, not of what the account holds; `fresh_marks`
then refuses everything. It happens with one command per strategy, or after a symbol is dropped from the command.
**Evidence:** `s8_crash.py`, last line: `AAPL wants +0.0000% holds +1.1945% | REJECT | fresh_marks: no fresh price for what is held: MSFT`
**A fix must:** ask for the prices of everything held before a step (and before an approval).

## Minors
- As shipped the README's `trade paper` never opens a position: `--weight` 0.02 comes out at 2.00002 % or more, the cap on market orders is 2 % (`s2_default_weight.py`, `s2b_fresh_signal.py`).
- `trade flatten APPL` (a typo) closes nothing, says nothing and exits 0 (`s8_crash.py`).
- A step does not mention open orders at the broker that the store does not know, and buys on top of them; `approve` shows them (`s8_crash.py`).
- `rate_per_min` counts all strategies together (`rules.py:378`); SPEC says each by itself (`s11_spot.py`).
- With equity at or below zero a step says "it holds what it should" of 100 shares that the strategy wants to sell (`session.py:112-114`, `s11_spot.py`).
- A step drops the data's label (`cli_exec.py:326`): the demo's made-up bars are traded without a word (`s10_made_up.py`).

## Checked and found sound
- Round 1's 01, 02 (the flag and the cancels do not wait; but see R4r2-07), 03, 04, 05: asked again in other words, they hold (`s11_spot.py`, `h2_vault_locked.py`, `h3_flag.py`). `test_review_phase4.py` and `test_session.py` pass.
- Two operators approve at once in two processes: one order in 8 of 8. An approval against a halt: none left in 8 of 8; the halt came first each time (`s12_approve_races.py`).
- A step killed before its order was sent, or after it was sent and before it was booked, then run again: one order each (`s8_crash.py`).
- The bar being formed is never stored, so a step decides on closed bars. A position our fills do not explain stops a step until it is accepted by name. An order still open is left alone. With negative equity nothing is bought.

## Not checked
Real brokers (whether Alpaca takes one order that turns a long into a short); the `ccxt` and `alpaca-py` libraries with these cases;
strategies that place limit or stop orders (none is shipped); IBKR; `quant/` beyond what a step calls; the hooks and guardrails.

VERDICT: CHANGES
