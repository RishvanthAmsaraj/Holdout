# Phase 4 cold review, round 1: the execution plane

Reviewed 2026-12-24, cold: `src/quantradar/execution/**`, `core/proposals.py`, `radar/mcp/{proposals,server}.py`,
`app/cli_exec.py`, `app/api/routes/controls.py`, `config/risk.yaml`, `tests/execution/**`, `tests/mcp/test_proposals.py`,
against SPEC §4.4 and §4.7 and SECURITY.md.

## Summary

The core is well built. The capability and idempotent submits held against what I tried; once any one LIVE condition is
taken away the next order is refused; each fill is booked once, also with four runtimes at work; and a process killed at any step
of a submit leaves the store and the broker in agreement after a reconcile. What does not hold is the edge where something
is **late, lost or unknown** (some broker reports are booked wrongly too: 17, 18, 33), and the moment of a **halt**:

- An approval covers any size and price once an order has been shown a second time (R4r1-01).
- The kill switch can hang on the audit vault before it has set any flag, reports "flattened" for a close that never
  reached the broker, can be followed by one more order, and pressed twice can close a position twice (02 to 05).
- Orders with an unknown outcome lift limits instead of counting toward them, and are written off where the search for them
  cannot find them (06, 07). Once the store has no open order, nothing asks a broker again (08).

8 blockers, 19 majors, 12 minors, 1 set of nits. Most fixes are small; several findings share a cause and are grouped so.

Findings rest on probes in `/tmp/qr_review_p4r1/`: the real classes with fake brokers, and the installed `ccxt` and
`alpaca-py` with their HTTP answered in memory, each on a temporary data directory of its own. What rests on reading alone
says so. All 51 ran at the end (`run_all.sh`, `all_probes.out`). Run one from the repository:
`UV_SYSTEM_CERTS=1 uv run --offline python /tmp/qr_review_p4r1/<probe>.py`. Line numbers are those of the reviewed files
(`oms.py` sha256 `eb2b660b…`). My probes use LIVE only on a fake broker, with the opt-in in the mapping given to the gate;
the repository's own tests, which I ran from a copy, set the variable in their process while they validate a `Settings`
(`tests/execution/helpers.py:244-257`).

## Blockers

### R4r1-01 Once an order has been shown a second time, approving it approves any size and any price.
**Place:** `service.py:374-383` (`_shown`), `risk/engine.py:167-171`.
An order that changed since it was shown is filed again, and `as_shown` is among its tripped rules. `_shown` copies every
soft rule of the bundle into the next `Confirmation`, so on the second approval the rule that compares the order with what
was shown is itself accepted.
**Evidence:** `p01_second_approval.py`:
```
2nd shown: buy 200.000000 at 100.0; rules ['agent_origin', 'as_shown']
    alice approves, equity reads 4M by now -> APPROVE failed ['agent_origin', 'as_shown']
    ORDERED: ('buy', '4000.000000', 'ACCEPTED')
```
A plain 10 shares whose price doubled is ordered too; the same change on a *first* approval is asked again.
**A fix must:** make `as_shown` impossible to satisfy by a confirmation (hard on approval, or never part of the accepted
rules), however often the order was shown.

### R4r1-02 The kill switch waits for the audit vault's file lock without a limit; from the CLI it waits before any halt flag is set.
**Place:** `core/audit.py:182-193` (`flock(LOCK_EX)`, no timeout), `cli_exec.py:359-361` with `runtime.py:54` (the vault
is opened before `engage`), `oms.py:233, 484-505` (a record after each cancel). `audit verify` holds that lock for its
whole run (`p46_verify_time.py`: 3 to 8 s for 40,000 records here, depending on load), and so does any process that is
stopped or stuck inside an append. `flock` needs no more than a readable file, so any user who can only *read* the data
directory (which SECURITY.md does not rule out) can hold it for ever.
**Evidence:** `p03_vault_lock.py`, the lock held by uid 65534 ("writable: False"):
```
CLI running: True | halt file written: False | engaged: False      (after 5 s and after 10 s)
```
and in a running process: "after 3 s: halt file True | cancels sent [('AAPL', 0.0)]", the other two orders are cancelled only
once the lock is free ("('MSFT', 8.0), ('TSLA', 8.0)"). SPEC §4.4 and `killswitch.py:14-16` promise the opposite.
**A fix must:** write the halt file before anything else is opened, and let no step of a halt block on the vault (a bounded
wait; records kept and written later). The order path needs a bounded wait too.

### R4r1-03 A halt that flattens reports success for a close nobody confirmed; halting again then does nothing, silently.
**Place:** `service.py:303-309` (everything not REJECTED counts as sent), `327-331` (it then counts as a close on its way),
`281-282` (`still_open` leaves closes out).
**Evidence:** `p02_flatten_unknown.py` A, the broker times out and does not have the order:
```
engage      : SUCCESS flattened=True
the store   : ('AAPL', 'sell', '10', 'market', 'flatten', 'SUBMITTED', '0', 'outcome unknown: TimeoutError: no answer')
engage again: SUCCESS flattened=False | closes sent 1
10 min later, broker healthy, engage again: SUCCESS flattened=False
the book still holds {'AAPL': Decimal('10')} | closes sent 1
```
B: a protective stop at 60 that cannot be cancelled counts as the close of the whole position; nothing is sent, and the
error names the order, not the position left open.
**A fix must:** treat a close with an unknown outcome as a failed step that names the position; settle earlier closes with
the broker before counting them; name every position that is skipped, for whatever reason.

### R4r1-04 Nothing is checked again right before sending: an order can leave after the halt has finished, and a LIVE order any time after its approval.
**Place:** `oms.py:335` asks the gate; then the order is stored, two records wait for the vault, the first order builds the
adapter (a login; `load_markets` for ccxt), and `oms.py:354` sends without reading the halt flag, the order's own status or
its age again. The cancel that follows a send (`oms.py:361`) is too late for a market order.
**Evidence** (abridged): `p28_sent_after_halt.py`, a broker that fills market orders at once. A, the halt runs while the
order waits to be stored; B, the halt cancels the stored order, whose sender hung for 61 s:
```
A  the operator was told: halted, no error, cancelled 0 | sent afterwards: [('buy', '10')]
   position opened after the halt: {'AAPL': Decimal('10.0')}
B  the order's path: ['NEW', 'SUBMITTED', 'CANCELED', 'FILLED']
```
`p15_live_age.py`: "while the adapter is built (a slow login): ACCEPTED; sent to the live broker [1200] s after its approval"
(the same behind the vault's lock; the control, late before the gate, is refused). SPEC §4.4: "goes out within 30 s of its
approval or is evaluated again". A machine that slept does the same.
**A fix must:** check flag, status and age as the very last step before the adapter call, with nothing in between that can
wait.

### R4r1-05 A reservation lapses after 60 s while its order is still on its way: two halts close a position twice, and orders break a limit together.
**Place:** `snapshots.py:19, 177-178` (`RESERVE_FOR`), `service.py:352-365` and `205-227`: what was approved is
reserved, then a record is written (which can wait without limit, R4r1-02), and only then is it stored.
**Evidence:** `p04b_double_close_real.py`, nothing patched, the real clock, the vault's lock held for 65 s by another
process, the operator halts and halts again after a minute:
```
first halt: returned after 65 s
second halt: returned after 65 s
closes the broker received for a position of 10: [('sell', '10'), ('sell', '10')]
```
`p04_double_close.py` is the same with a simulated clock (30 s: one close; 61 s: two). `p44_lapsed_reservation.py` (PAPER; in
LIVE the gate's 30 s catch this one): "hangs 61 s: the second order APPROVE | at the broker ... = 180% gross under a limit of
100%".
**A fix must:** store the order in the transaction that approves it (then there is no window), or refuse to send what is no
longer reserved; a close must also check, just before it goes out, that no other close of the position did.

### R4r1-06 A market order nobody can account for makes room it may never make: limits, the short ban and reduce-only pass on the strength of it.
**Place:** `snapshots.py:94-97` (`reach`), fed by `service.py:154-168`: every open market order counts as certain to
fill, also one that is SUBMITTED with "outcome unknown" and one that is only reserved.
**Evidence** (abridged): `p05_lost_market_orders.py`:
```
gross limit 100%: 1st ('AAPL', sell, 1000) -> SUBMITTED | outcome unknown ... 2nd ('MSFT', buy, 1000) -> APPROVE ACCEPTED
   after reconcile, 1st: REJECTED | it never reached the broker       (the 2nd order alone: REJECT max_gross_exposure)
shorting off, nothing held: buy 100 (lost), then sell 100 -> APPROVE | at the broker: [('AAPL', 'sell', '100')]
```
The account ends at 200% gross, or short. SPEC §4.4 says such an order "counts toward every limit"; here it lifts them.
**A fix must:** count an order as certain only once the broker has acknowledged it; before that, only for what it can add, on
either side.

### R4r1-07 At a ccxt exchange an order whose answer was lost is written off as "it never reached the broker", or told as cancelled by the kill switch, while it rests or has filled there.
**Place:** `brokers/ccxt.py:179-185` (`_find` searches the first page of open and closed orders and answers None, "no such
order", when our id is not in it), `oms.py:532-533, 634-637`.
**Evidence** (abridged): (a) Where the exchange keeps no client id the search can never succeed: `'clientOrderId': None`
in the installed ccxt's hollaex, deribit, bitvavo, luno and bitflyer, and `ccxt_exchange` takes any id.
`p13_no_client_id.py`, the real `ccxt.hollaex`, 61 s after a lost answer:
```
reconcile    the store: REJECTED | it never reached the broker      at the exchange: [('buy', '0.01', '59900', 'new')]
kill switch  engage: no error; cancelled_order_ids names our order: True   at the exchange: [('buy', '0.01', '59900', 'new')]
```
(b) At Kraken, the default, once a page of later orders has closed (50, from memory of Kraken's API and not checked
here; my stub answers so): `p11_kraken_lost.py`: "after an hour and 50 other trades, reconcile: REJECTED | 'it never
reached the broker' | fills booked 0", while Kraken answers "['closed']" when asked for the id itself. SPEC §4.4: "the
broker is asked for it by our id"; "says 'no such order' only when the broker says so".
**A fix must:** ask for the id where the exchange can (`params={"clientOrderId": ...}`), refuse an exchange that cannot
return it, and never conclude "no such order" from not finding it on a page.

### R4r1-08 Without an open order in the store, `trade reconcile`, the kill switch and approvals ask no broker at all, and report success over an order that is live there.
**Place:** `oms.py:607-609`: only brokers of orders that are open here, or whose adapter this process has already built
(a CLI process has none); `oms.py:553`: `cancel_all` knows only the store's list.
**Evidence:** `p07_reconcile_blind.py` A, an order the store closed as "it never reached the broker" arrives after all:
```
`quantradar trade reconcile` -> exit 0, printed '[]', brokers asked []
`quantradar kill-switch engage` -> exit 0, cancelled [], brokers asked []
still live at the broker: 1
```
The account's 500 unknown TSLA are not listed either. With one unrelated open order the same command lists both. SPEC §4.4:
reconcile "lists what differs: orders unknown on either side, and positions", also after a restart; the halt will "cancel
all open orders at every broker".
**A fix must:** in PAPER and LIVE always ask every broker that has credentials or that the store has ever used in that mode;
a halt must cancel, or name, what the broker itself lists as open.

## Majors

### The halt

**R4r1-09 With a LIVE configuration, `quantradar kill-switch engage` refuses to halt unless that terminal has ALLOW_LIVE_TRADING=true.**
`cli_exec.py:359` loads the settings before the fallback that starts one line later; `core/config.py:201-204` refuses LIVE
without the opt-in, which SECURITY.md says to keep out of environments. `p08_halt_live_config.py`: "kill-switch engage ->
exit 1 | ValidationError ... requires ALLOW_LIVE_TRADING=true ... halt file: False"; `status` fails the same way, and any
other mistake in the file has the same effect. A fix must: halt (and show the status) with nothing but the data directory; no
error in a configuration may keep the halt file from being written.

**R4r1-10 The API's halt sets no flag at all when the store or the vault cannot be opened; the CLI's cancels nothing when only the vault cannot.**
`controls.py:64-66` builds the runtime (`api/main.py`, `AppContext.runtime`, on the first request) before `engage`, with
no fallback; the CLI's fallback (`cli_exec.py:362-365`) covers every failure with the file alone.
`p09_halt_broken_state.py`: "API, execution.db unreadable -> HTTP 500 'Internal Server Error' | halt file: False", the
same for audit.db; "CLI, only the vault unreadable (store and broker fine) -> exit 1 | halted by file only ... | still
open at the broker: 1". A fix must: write the halt file first in both, then cancel with whatever parts do open.

**R4r1-11 The halt does not say what it halted: it succeeds in a directory it has just created, and flattens only the mode of its own terminal.**
The default directory is `data` below wherever the terminal stands, and `cli_exec.py:371` prints the event only.
`p33_wrong_directory.py`: "exit 0 ... 'cancelled_order_ids': [] | says which directory, mode or broker it halted: False | it
halted ['data'] which it had just created; the trading directory: False | still routing: True". `p43_other_mode.py`, the
right directory and flatten configured, but no QR_EXECUTION__MODE in that shell: "exit 0 | flattened: False | the PAPER book
still holds {'AAPL': 10} | closes sent 0 | said so: False". A fix must: name the directory, the mode, the open orders and
positions found (other modes' too); a halt where there was no `execution.db` ends in an error, after writing the file.

**R4r1-12 One broker that hangs, or a locked store, holds up the halt everywhere else, and the flatten, for minutes.**
`oms.py:553-568` cancels and books one order after the other; `CANCEL_WAIT_S` is looked at only between rounds; the
flatten starts after all of it. `p24_hanging_broker.py`, 12 orders at an exchange whose requests time out (10 s in
`alpaca.py` and in ccxt; scaled from 0.5 s): "the healthy broker's order is cancelled after 122 s, its position closed
after 244 s". `p31_locked_store.py`: with `execution.db` locked "the last of four orders is asked to cancel after 120
s". `alpaca.py:7-9` says "a connection that hangs must not hold up the kill switch". A fix must: ask every broker first,
in parallel and with one deadline, and book afterwards.

**R4r1-13 An order the broker had acknowledged and does not know now is told as cancelled.**
`oms.py:530-533` closes on "no such order" and `cancel_all` counts it. The store keeps "alpaca" or "ccxt", not the
account or exchange, so with other keys or another `ccxt_exchange` the wrong place is asked: `p39_other_account.py`:
"kill switch: no error, told as cancelled: True | live at the first exchange: 1" (`reconcile` rightly reports
`missing_at_broker`). SPEC §4.4: a cancel "is recorded only once the broker confirms it". A fix must: name such orders
as not confirmed; store exchange and account id with each order.

**R4r1-14 After a flatten, what the account still holds is not mentioned.**
`service.py:332-337` uses the account's holdings only to cap each close, and asks no account when the book is empty.
`p30_disagree.py`: "book AAPL 10, account {'AAPL': '25'}: no error, flattened=True | closes [('AAPL', 'sell', '10')]"; 500
unknown TSLA are not mentioned either. SPEC §4.4: "a position our book and the account disagree about is reported, not
traded"; 10 against 7 is traded and not reported. Lost fills (07, 08) end up here. A fix must: whatever the account holds
that is not on its way out is a failed step, by name.

**R4r1-15 A slow send that the store has given up on ends live at the broker and closed in the store, also during a halt; and a reconcile during a halt reopens an order without cancelling it.**
`orders.py:30` leaves SUBMITTED (Alpaca's "pending_new", an ordinary first answer) out of what may reopen a closed order; the
check after sending (`oms.py:360-362`) calls `cancel`, which returns at once because the store says closed (`oms.py:519`);
`_may_still_arrive` counts from when the order was stored, not sent. `p16_slow_send.py` (61 s in flight): "halted meanwhile,
then the broker answers SUBMITTED: submit raised IllegalTransition: CANCELED -> SUBMITTED ... the store: CANCELED | live at
the broker: 1 ... engaged: True"; the next `reconcile` fails for the whole broker with the same error, since `oms.py:622-651`
guards only the asking, not the booking. `p32_after_the_stop.py` B: "engaged: True | reconcile: updated 1 | the store:
ACCEPTED | cancels sent: 0 | live at the broker: 1". A fix must: let any report that an order lives reopen it; cancel by what
the broker said; cancel what a reconcile finds alive while halted; guard each order.

### Limits and books

**R4r1-16 A book from before a fill passes for fresh, and the position is then counted nowhere.**
`oms.py:406` reads the time that stamps a fill before it waits for the write lock (up to 30 s). `p17_fresh_book.py`, 20%
position limit: "B's book as of 15:00:00.050000 holds nothing | B buys 19% more -> APPROVE [] | ... 38% of equity". In
SHADOW a fill carries its bar's time, so it needs no race. A fix must: compare books by content (the last fill's row,
read with the positions), or stamp the booking inside the transaction, apart from the market's time.

**R4r1-17 A report that arrives out of order misprices the next fill, for good.**
`oms.py:465-474` stores the report's average even when its quantity is below what is booked; the next increment is
priced from it (`oms.py:421`). `p18_out_of_order.py`: "stale report applied: True | last fill 100 at 200.00 | the book
paid 119000, the broker says 110000" (without it: 110.00 and 110000). Two processes asking about one order are enough;
the daily loss and drawdown rules read this book. A fix must: take nothing but a note from a report below what is
booked.

**R4r1-18 An order reported FILLED without a quantity is closed for ever with nothing booked.**
`oms.py:429` knows only a missing price as "not known yet". Same probe: the ccxt adapter says "FILLED 0" for `closed` with
`filled: None`; "the store: FILLED filled 0 | after reconcile, which has the numbers: nothing booked". A fix must: keep it
open and ask again, as for a fill without a price.

**R4r1-19 A target weight is sized as if every resting order will fill, so a position with a protective stop is bought a second time.**
`rules.py:92` nets all buys and sells on their way, stops and limits included. `p06_target_weight_stop.py`, shipped
limits, 3% held with its stop, target 4%: "APPROVE BUY 40.000000 | position if it fills: 7.0%" (10 were missing); and
"close everything (target 0) -> APPROVE SELL 50.000000 of 100" beside a resting sell limit. Agents' proposals are the
only users of target weights today, and a person sees the quantity; it is still the intent's documented contract. A fix
must: net only what is certain; with resting orders on the symbol refuse, or ask.

**R4r1-20 ccxt orders lose their time in force: what was approved as DAY or IOC rests until it fills.**
`brokers/ccxt.py:158-161` never reads `order.tif`. `p10_ccxt_tif.py`, the installed `ccxt.kraken`: "approved DAY -> request
{ordertype: limit, price: 50000, timeinforce: None}", IOC the same, "Resting now: 3 of 3". DAY is every intent's default,
agents' proposals included. A fix must: send it, and refuse what the exchange cannot do.

**R4r1-21 Under the shipped limits nobody can get out of a position the rules allowed; after a drawdown, not at all.**
The per-order caps, the duplicate rule, the lockout and the breaker (`rules.py:203-205, 284-321, 339-349`) make no
exception for orders that only bring a position closer to flat. `p27_exit.py`, 20% held: sold at once, by market, limit
or as a protective stop: `max_order_notional`; in the 2% slices a market order may have, one a second: "['APPROVE',
'duplicate', 'duplicate', 'duplicate', 'duplicate/lockout', ...]": 15 minutes locked out with 18% held, a person too.
`p26_small_ones.py` E, after a drawdown halt was cleared: "sell all 100 held -> REJECT ['drawdown_breaker'] | engaged
again: True", which cancels the protective stops as well. The kill switch's own flatten is the only way out, and in LIVE
an operator does not have it: `p49_live_flatten.py`: the terminal is told "not closed: AAPL (no live confirmation ...)",
and the confirmed process, whose breaker trips afterwards, does nothing because the switch is engaged already
(`service.py:215`): "closes sent 0 | still held: {'AAPL': 10}". A test fixes the first half as intended; SPEC §4.4, step
3, does not say it. A fix must: exempt closes from all four rules (never past flat stays), and give an operator in LIVE
a way to close.

**R4r1-22 A lockout never ends for an origin that keeps asking.**
`engine.py:296-302` counts the lockout's own refusals as rejects. `p36_lockout.py`: three rejects, then one valid order
a minute for four hours: "approved in minutes: none | locked out until +255 min"; agents: "good proposals that reached
the operator in two hours: 0 of 30", each taken from the inbox and burned. The count is kept per origin, so one
strategy's rejects lock out all strategies, exits included. SPEC §4.4: "a 15-min lockout". A fix must: not count
refusals for the lockout or the rate; leave proposals in the inbox meanwhile.

### LIVE, approvals, agents, records

**R4r1-23 `execution.require_certification: false` lifts a LIVE condition with no operator, no reason and no record.**
`admission.py:117-119`. `p19_admission.py` (fake broker): "admit an uncertified strategy, no override, no reason: admitted |
order: ACCEPTED | vault records about it: none". SPEC §4.4 lists the admission among what LIVE "requires every one of", §4.1
says "unless an override is logged with a reason"; neither names this switch. A fix must: remove it for LIVE, or treat it as
an override with an operator and a reason, on record.

**R4r1-24 An agent that may write to the watchlist chooses the rules its proposal is checked by.**
`radar/mcp/tools.py:466-479` lets a client remove a symbol and add it again with the other asset class;
`mcp/proposals.py:26` takes the class from there; `radar_market` prices by name alone. `p20_what_is_shown.py` B
(`allow_writes` and `allow_proposals` on, shipped limits): the coin DASH at 30 USD becomes a share; "the operator reads:
{'symbol': 'DASH', 'side': 'buy', 'quantity': '65', 'order_type': 'market', 'reference_price': '30.0'}"; "sent to
ALPACA: buy 65 DASH (equity); checked as 1.95% of equity", for a share (DoorDash) that trades at several times that
price (from memory). SPEC §4.7: "an agent cannot choose the rules it is checked by". A fix must: take proposals only for
symbols whose class the operator set; key quotes by asset class.

**R4r1-25 The approver is not shown the stop price, the time in force, the asset class, the mode or the broker.**
`engine.py:325-338`. Same probe, A: a stop-limit with its stop at 99.5 for the day and one at 100.4 good till cancelled are
"identical to the operator: True". Approving orders something that was not shown. A fix must: show every field of
`BrokerOrder`, plus mode, broker and target weight.

**R4r1-26 `approvals approve` checks the limits on a book it has just found to be wrong, and does not say so.**
`cli_exec.py:305-313` drops what `reconcile` found (drift, orders missing or unknown); equity is `--cash` (100,000
unless given) plus our fills, never the account's; held positions are marked at radar prices up to seven days old.
`p21_approve_cli.py` B, shipped limits, the account holds 3 BTC unknown to the book (180% of the assumed equity):
"APPROVE | order ACCEPTED ... what reconcile found just before: {'BTC': ['0', '3']} | told to the operator: False".
`p35_old_marks.py`: "equity it was checked on: 99856 | real equity ... about 70000", and the 10% breaker stays quiet. A
fix must: refuse, or have the operator accept by name, when book and account differ; take equity from the account;
require fresh marks for what is held.

**R4r1-27 A fill or transition whose record fails at that moment is never recorded, and its listeners never hear of it; `audit verify` finds nothing.**
`oms.py:409-510`: booked in one transaction, recorded after it, listeners last. `p25_vault_holes.py`: the vault is busy
for one record: "again, the vault is fine: no error | booked 1 | fill records: 0 | transitions to FILLED recorded: 0 |
listeners heard: [] | audit verify ok: True"; the same when the process is killed in between. SPEC §4.4, layer 5: "every
... order transition ... is hash-chained". A fix must: keep what is to be recorded in the same transaction (an outbox in
`execution.db`), drain it also after a restart, and let `audit verify` compare the two.

## Minors

- **R4r1-28 A FAIL that comes after an override does not stop the strategy.** `admission.py:159-160`;
  `p19_admission.py`: overridden for a WARN, "the strategy FAILs now, next order: ACCEPTED" (admitted on a PASS it is
  refused). An override should cover the verdict it was given for, or SPEC's "a later FAIL stops a running process" must
  say so.
- **R4r1-29 In LIVE an approval can never be executed from the CLI, but is used up; and approving needs no terminal.**
  `p21_approve_cli.py`: "the approval: approved by alice | the order: REJECTED | no live confirmation"; B ran without a
  terminal under `--operator whoever`. Clearing the switch asks for a terminal and a code, approving does not, so an
  agent with a shell can approve what it proposed over MCP. Say so before the approval is resolved; give approvals the
  same friction.
- **R4r1-30 The rules compare spellings: one market under two names has two limits.** `rules.py:181-186` and every
  per-symbol sum. `p22_two_names.py`: "deny list [BTC, AAPL]: BTC REJECT | BTC/USD APPROVE | aapl APPROVE"; 18% held as
  BTC under a 20% limit, another 18% "as BTC/USD APPROVE"; 10 and 10.0 are not duplicates. `p40_alias_flatten.py`: an
  account of 1 BTC is sold twice. Normalise symbols and decimals once, before the rules.
- **R4r1-31 A clear that cannot be recorded clears all the same, while the command fails.** `killswitch.py:210-216`;
  `p23_clear.py`: "clear raised OSError disk full | engaged now: False | records of the clear in the vault: 0 | the next
  order is routed: ACCEPTED". Record first; clear nothing that cannot be recorded.
- **R4r1-32 An order too small for the market's precision is stored as "outcome unknown", though nothing was sent.**
  `brokers/ccxt.py:140` is outside the `try`, and the real library raises there; `p14_ccxt_dust.py`: "SUBMITTED |
  outcome unknown: InvalidOrder ... | requests sent 0". As a kill-switch close it counts as sent (R4r1-03).
- **R4r1-33 An overfill is booked without a word, and a fee that arrives after the last fill never is.**
  `oms.py:419-428`; `p18_out_of_order.py`: "asked 10, booked 25 | nothing in the vault, no error"; "fees booked: ['0']
  of 2.5". For a fee taken in coins the book then holds more than there is to sell (`p47_spec_sentences.py`: "the book:
  1.0 | the account has 0.998").
- **R4r1-34 Five smaller holes** (`p26_small_ones.py`): A, `now` in another zone than UTC makes an expired approval
  executable (`hitl.py:123, 171` compare ISO text; the CLI passes UTC); B, a soft rule is accepted by name whatever it
  became (participation shown as 1.11, ordered at 100); C, a process that dies between `resolve` and `submit` leaves an
  approval "approved" whose order does not exist, and nothing lists it; D, `ReplayRunner` runs on a PAPER service
  ("orders the paper broker got from a replay of old bars: 7"); F, a simulated order whose process died before ACCEPTED
  neither fills nor expires and counts toward every limit for good (`oms.py:589-591`).
- **R4r1-35 The approver gets less than SPEC lists, and a guess that is not marked as one.** `p29_bundle.py`: `approvals
  list` shows neither exposure nor radar summary (`hitl.py:49-59`); the loss estimate of every order approved on the
  command line is a flat 10% of its notional (`radar_market` gives no ATR, returns or regime), shown as
  "worst_case_loss: 180.17999999999998".
- **R4r1-36 "Reduce-only for the rest of the session" leaves resting entries alone.** `p32_after_the_stop.py` A: the
  limit trips, "then the resting entry fills: [('buy', '100', 'AAPL')]".
- **R4r1-37 Nothing keeps a derivative out: its amount counts contracts, and the rules read it as coins.**
  `p34_derivative.py`: a perpetual with ten coins a contract is "checked as 60000 USD; one contract is 10 coins, 600000
  USD"; `positions()` would never show it. The adapter should take spot markets only.
- **R4r1-38 The capability proves that some `RiskEngine` approved, not the configured one; a certification may end in
  the future.** `p45_capability.py`: 100% of equity, refused by the service, "minted by another RiskEngine with limits
  of its own, handed to the same OMS: ACCEPTED"; `admission.py:187`: "a PASS on data that ends in ten years: admitted".
  Sign a hash of the limits; bound the date on both sides.
- **R4r1-39 The suite is red.** `test_kill_switch.py::test_clearing_is_reachable_only_from_the_cli` refuses the word
  "execution" in any MCP module, and `radar/mcp/proposals.py:2` has it in its docstring. The test should look at
  imports, not at prose.

## Nits

- **R4r1-40** `oms.py:123` says a live adapter exists only under LIVE's conditions; `cancel` and `reconcile` build one
  for a LIVE order in any mode (`p47_spec_sentences.py`; harmless, they only ask and cancel). ccxt limit prices are
  rounded to the nearest tick, so a buy approved at 50000.06 goes out at 50000.1 (`p10_ccxt_tif.py`), where Alpaca's are
  cut away from the market; its minimum cost is not checked for market orders. A status word `alpaca-py` does not know
  raises in the library, so "unknown words are open too" (`alpaca.py:29`) never applies and a halt cannot cancel that
  order (`p42_alpaca_real_client.py`; it says so). An order that was found again keeps "outcome unknown" as its reason
  when FILLED (`p11_kraken_lost.py`). By reading: `trade orders` shows neither the limit or stop price nor the time in
  force (`cli_exec.py:136-149`), and SECURITY.md:17 still says the MCP server exposes read-only tools only.

## SPEC against the code

Sentences of §4.4 and §4.7 that are not true today, and where: LIVE "requires every one of these" (23); "a later FAIL
stops a running process" (28); "cancel all open orders at every broker" (08); "no step waits for another" (12); "every
... order transition ... is hash-chained" (27); a "15-min lockout" (22); `current_exposure` "by sector" and the
"stop-distance loss" (neither exists: `engine.py:94-113, 341-350`); approval is "for the order that was shown" and one
that changed "is filed again" (01, 25); "goes out within 30 s of its approval" (04); an unknown order "counts toward
every limit" (06); "asked for it by our id", "'no such order' only when the broker says so" and an id "which every venue
takes" (07); a cancel "recorded only once the broker confirms it" (13); reconcile "lists what differs" (08); "a halt
does not wait for the vault" (02); a disagreement "is reported, not traded" (14); adapters "built only for the route the
gate allows", "minimum amount and cost", "never holds more than there is to sell" (33, 40); "end within 365 days of now"
(38); "an agent cannot choose the rules it is checked by" (24). The diagram's "Human (CLI/UI)" has no command in
`cli_exec.py` (by reading): nobody can place an order, or close a position, by hand.

## Checked and found sound

- **Crashes.** The process killed at each of seven points of a submit (stored, recorded, SUBMITTED, sent, answered,
  booked), then a restart and `reconcile` at once and after 61 s: store and broker agree every time; only the record of
  a fill can be missing (`p37_crashes.py`, R4r1-27).
- **Concurrency.** Four runtimes on one directory sending, cancelling and reconciling against a broker that fills in random
  parts and loses a fifth of its answers: three seeds, 167 orders, every quantity and cost booked exactly once
  (`p38_stress.py`). The same intent submitted concurrently is routed once.
- **LIVE conditions.** After one admitted order, taking away the opt-in (or writing it "True"), a live key, the
  confirmation, the certification, its PASS, the directory's permissions, the directory itself (replaced by a copy), or
  writing only the halt file: the next order is refused each time with its own reason (`p41_live_matrix.py`).
- **The capability** (the repository's tests, read and run). Building, replacing or changing an `ApprovedOrder` outside the
  engine is refused; handing a changed one to the OMS is recorded.
- **Halt flags.** Either flag alone, an unreadable file and an unreadable row all halt; on a full disk routing stops as
  long as the file or the row gets there, and the error says which did not (`p48_halt_file.py`); two halts within 60 s
  send one close (`p04_double_close.py`); clearing without a terminal is refused.
- **The Alpaca adapter through the real `alpaca-py`** (`p42_alpaca_real_client.py`): 403 is a refusal; a read timeout, a 504
  retried and then refused as a duplicate, and a failed inquiry each end in the right state; every request carries a timeout.
- **Sandboxes.** All 105 exchanges of the installed ccxt: those without a sandbox are refused; okx, bitget and weex use
  a demo mode on the same hosts and switch it on (`p12_sandbox.py`, `p12b_weex.py`).
- **Agents** (the repository's tests, read and run). The tool is off by default, hidden by `--read-only`, needs its
  scope over HTTP; a proposal cannot set its mode or origin; the inbox is bounded; an agent's intent is never approved
  by the engine alone; approving is not held up by the agent's rate limits.
- **Contracts.** `lint-imports --no-cache`: 4 kept, 0 broken.

## Tests

Run from a copy with a small runner that keeps the network guard (`mut/runner.py`): 326 cases of the 14 modules, green
apart from R4r1-39. Then 94 changes to the source, each taking one safety property away (`mut/mutants.py`,
`mut/extra.py`; results `mut/all.log`, `mut/more.log`): 53 were noticed, 41 were not (one of them, R05, cannot matter; a
few are boundaries). The OMS's states, lost answers, forged orders, the steps of a halt, the gate and the admission are
well covered. A search of the other test directories found no cover for the ones below.

**What no test notices** (mutant ids in brackets)
- `kill_switch_flatten` ignored by the CLI's halt, by the API's and by the drawdown breaker (X05, X04, V12, X01).
- Orders cancelled before routing is halted; a clear that removes the file before it writes the row; a halt file that is not
  synced (K04, K03, K06).
- Every ccxt order sent as a buy: no test sends a sell through the adapter (B06). Key and secret swapped, no rate limit
  (B07, B05).
- Alpaca day and IOC orders sent as good till cancelled: only GTC is tested (B04, B03).
- Alpaca's client built without its timeout (B01): `test_every_request_has_a_timeout` checks the helper on a stand-in,
  not the client that the adapter builds.
- `trade live` without a terminal or without the code (C04, C02): no test gets that far. For `clear`, each of the two checks
  hides the absence of the other (C01, C03).
- A part of the live account id typed instead of the whole (G06).
- "Only reduces" judged without the orders on their way (R01, R02); a flip into a large short that passes the position limit
  (R10); a sell limit counted as certain (R14); a target weight that forgets the sales on their way (R13); the loss limits at
  exactly their value (R11, R12).
- Two modes in one directory: orders and fills of the other mode count, or make room (V02, V04); a paper adapter serves
  a LIVE order (O09).
- An order sent before its approval is used up (V13); an approval that expires while it is evaluated (H01, H02).
- A reconcile that does not report the orders it could not ask about, on which `approvals approve` relies (O13).
- A proposal that becomes a person's order in PAPER (P01): the intake is only tested in SHADOW.
- `us_equity_session_open` has no test at all (X03), nor has flattening a pair such as BTC/USDT (V09).

**Tests that look past a fault, or hold it in place**
- `test_what_changed_since_it_was_shown_is_asked_again` approves the second showing at the very price it showed (R4r1-01).
- `test_a_flatten_closes_no_more_than_the_account_holds` expects silence for 10 against 7 and 10 against 25 (R4r1-14), and
  `test_ccxt.py:126` asserts that nothing but the client id is sent (R4r1-20).
- `test_an_order_nobody_can_place_stays_open_and_counts` tries only the direction in which the lost order adds (R4r1-06).
- The vaults of the tests fail at once and their brokers answer at once: nothing in the suite ever waits (R4r1-02, 04,
  05, 12).
- The fakes are kinder than what they stand for: `FakeBroker` finds every order by our id immediately; `FakeExchange` always
  gives the client id back, has no pages, and answers "0.0000" where ccxt raises (R4r1-07, 32).

VERDICT: CHANGES
