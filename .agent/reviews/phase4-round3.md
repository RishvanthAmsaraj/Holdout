# Phase 4 cold review, round 3: the order path, my own findings checked

**Summary.** All ten findings of round 2 are fixed as I reported them; three break again in a variation. Two halts that overlap can sell a
position twice, which I had called sound. Open: 1 blocker, 3 majors.

Checked 2026-12-24/25 on the tree as it stands. Probes: `/tmp/qr_verify/<name>.py`, run from there with
`/home/claude/quantradar/.venv/bin/python -B <name>.py` (harness: `qr.py`). LIVE only on fake brokers, with the opt-in in the mapping given
to the gate. Round 2 is in `phase4-round2.md`.

## My findings

| Finding | State | Evidence |
|---|---|---|
| R4r2-01 a turn sells nothing | fixed | `s1_flip`: long to short and back, shorting allowed or not, sold exactly, then opened. `n7_turn_dies`: killed at three points of a turn, each order there once |
| R4r2-02 sales rounded up | fixed | `s3_rounding`: 12 of 12 coins sold in full; odd shares, long and short, too. A remnant: see the minors |
| R4r2-03 dead prices beside fresh ones | fixed as reported, **broken for one session** | `s4_late_symbol`: 2, 5 and 9 sessions late are refused, and so are a coin's bars of 45 and 97 h ago (25 h passes: the 26 h are in the code; which ages the probe shows depends on the hour). See R4r3-04 |
| R4r2-04 two steps at once | fixed as reported, **broken for others than steps** | `s5_two_at_once`: 0 of 8 ordered twice (5 of 8 before). See R4r3-02 |
| R4r2-05 another currency | fixed | `s6_currency`: the configuration refuses all but USD, USDT and USDC |
| R4r2-06 a missing key is a loss | fixed as reported, **the peak can be lost now** | `s9_two_accounts`: no halt, nothing sold. See R4r3-03 |
| R4r2-07 a halt waits for the vault | fixed | `h2_vault_locked`: the close leaves at 0.0 s with 1, 3 and 5 open orders; the halt returns after 1.0 s |
| R4r2-08 `flattened: true` too early | fixed | `h1_flattened`: closed market, traded in part, two brokers, halted again, `trade flatten`: false, named, exit 1 |
| R4r2-09 ways out that need a person | fixed | `r1_exits`: closes pass the volume rule, entries do not. In LIVE a strategy's order can be approved with a certificate or an override, not after a FAIL, nor on a symbol it was not certified on |
| R4r2-10 exits need others' prices | fixed | `s8_crash` (last line), `f2_ways_out` |
| Minors | fixed | the README's command buys; a mistyped flatten exits 1; an unknown order's symbol is left alone; 30 a minute for each strategy; made-up bars are refused; a ruined account can sell |

**Can anything that is not a way out pass a limit now?** I found nothing: `f1_rules_fuzz`, 60,000 random books and orders against an oracle of
its own, 3,927 let through, none against a limit. With `reduces` broken on purpose, the oracle notices (`f1b_power`).

## Open

### R4r3-01 (blocker) Two halts that overlap close a position twice, and leave the account short.
**Place:** `closing.py:98-99` reads the book and the account once, before all positions; the transaction at `closing.py:159` looks only for
closes that are still open. One that traded and was booked in between is in neither, so the position is sold again. `hold` in the process
that trades and `trade flatten` go the same way. `allow_shorting: false` does not stop it.
**Evidence:** `h5_halt_race.py`; B has asked the account, then A's close trades:
```
halt and halt: sales sent ['10', '10']; the account holds {'AAPL': '-10'}
   A: done, flattened True     B: flattened False, ['PAPER alpaca: AAPL is not closed (-10 of -10 still held)']
two halts at once, nothing arranged, four positions: some closed twice in 4 of 12      (a broker that answers in 5 ms)
```
With a broker that takes 120 ms I saw none in 24 (`h4_two_halts.py`). I do not think the fixes brought it in: the reading before the loop
looks old, and in round 2 I wrote "sound" after one good run. That was wrong.
**A fix must:** decide on what is held as of the transaction that stores the close: refuse or read again when a fill was booked since the
snapshot (`fills` against `last_fill`, as entries are), for every position and not once for all.

### R4r3-02 (major) A step does not see what others order while it runs.
**Place:** `session.py:161` reads the open orders once, before the first symbol. The lock keeps out other steps only, not
`trade flatten`, `approvals approve` or a halt's closes. With six symbols the gap lasts seconds, and grows with each symbol.
**Evidence:** `n2_concurrent.py`, real processes, a broker that answers in 0.15 s:
```
the operator flattens XOM 3 s in: XOM's orders buy 15.0689, sell 15.0689, sell 15.0689, held now -15.0689    (shorting allowed)
a person approves an agent's 15 XOM 3.5 s in: buy 15, buy 15.0689, held 30.0689                              (wanted: 1.5 %, 15 shares)
```
**A fix must:** refuse a strategy's order, in the transaction that stores it, when its symbol has another on its way.

### R4r3-03 (major, from the fix of R4r2-06) The drawdown breaker forgets the peak when an account joins or an API key is replaced.
**Place:** `snapshots.py:162-184` (the peak is taken over the days on which all of today's accounts were seen); `brokers/ccxt.py:123` (an
exchange account is named after its key).
**Evidence:** `n4_peaks.py`, an account that loses 1 % of its start a day, limit 10 %:
```
stocks alone: ... fall 18.0%; the breaker trips on day 10
the coin account's key (a steady 50,000) is there from day 9 on: peak given to the engine 141,000, fall 6.4%; never trips
coins alone, the API key replaced on day 9: peak given to the engine 91,000, fall 9.9%; never trips
```
**A fix must:** keep each account's own peak when another joins (what is not known of the new one counts as its first value), and let an
operator say that a new key opens the same account, or name the exchange account by something that outlives a key.

### R4r3-04 (major) A symbol that lacks only the last session is traded beside one that has it.
**Place:** `session.py:46-61`. One missing weekday passes as a holiday, also when another symbol of the same step has a bar for that very day.
SPEC §4.4: "every symbol's own bar of the last session (a weekday's holiday aside)". One failed download is enough.
**Evidence:** `n5_one_session.py`; MSFT fell 40 % yesterday, and yesterday's bar arrived for AAPL only:
```
MSFT wants +1.0049% | APPROVE | buy 16.7486 market -> FILLED        (with that bar: "it wants to be short", no order)
the output or the errors name MSFT's missing day: False
```
**A fix must:** count a day as a session once any symbol of the step has a bar for it, and show which day each decision rests on.

## Minors
- What a venue is too coarse to sell (0.0000004 BTC) is ordered and refused at every step, so the command exits 1 for good (`s3_rounding`, last lines).
- Another spelling: AAPL held, bars fetched again as `aapl`: "holds 0", the exit is not made, exit 0 (`n8_alias_exit`). The replay refuses such names; a step does not.
- Exit 0 when an order waits for a person, or its answer was lost; the help and SPEC say 1 for what was not ordered (`n6_outcomes`).
- `except TimeoutError` (`cli_exec.py:366`) covers the whole step: one from a broker reads "refused: another step is still running", after an order had left (`n6_outcomes`). I saw no adapter that raises it.
- More than 30 orders in a minute, shorting allowed: a turn whose new side is larger comes after the entries, and its way out is refused by the rate (`n6_outcomes`; it is named, exit 1).

## Not checked
Real brokers and the real `ccxt` and `alpaca-py` against these cases; `trade live` itself (its step is the one tested here); strategies
with limit or stop orders; IBKR; how often R4r3-01 happens at a real broker; the changes in `quant/` beyond the stored prices a step reads.

VERDICT: CHANGES
