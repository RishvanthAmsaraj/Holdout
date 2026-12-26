# Phase 4 cold review, round 4: the order path

**Summary.** The blocker and the three majors of round 3 are fixed, and held against variations. One fix to a minor brought in a new major: with
Alpaca's usual first answer, a step says "not done" of an order that it has placed. Open: no blocker, 1 major.

Checked 2026-12-25. Probes: `/tmp/qr_last/<name>.py`, run from there with `/home/claude/quantradar/.venv/bin/python -B <name>.py`.
Round 3 is in `phase4-round3.md`.

## My findings

| Finding | State | Evidence |
|---|---|---|
| R4r3-01 two halts close twice | fixed | `c2_tight`: two halts, `trade flatten`, `hold` and a step that wants out, all at once, shorting allowed or not, the gap held open: 0 of 75 past flat, book and account agree each time. With the new check switched off in memory: 41 of 75. `c1_chaos` (partial fills, lost answers, random delays): 0 of 96 |
| R4r3-02 a step does not see others' orders | fixed | the same runs; the rule sits in the storing transaction (`rules.nothing_on_its_way`) |
| R4r3-03 the peak is forgotten | fixed | `e3_peaks`: 681 random looks at up to three accounts, with gaps and late joiners, agree with an oracle of my own. A new key is told of; until `execution.ccxt_account` is set, its losses count from that day, as the warning says |
| R4r3-04 one session late | fixed | the rule read in `session.py`; its tests pass. I did not vary it further |
| A turn | fixed | `e5_steps`: a way out that trades in two parts over 9 s: the other side waits for the next step. 18 longs turning in one minute: all 18 closed, then the shorts up to the rate limit, the rest named |
| An error in one symbol | fixed | `e5_steps`: the symbols after it are still ordered |
| Can anything else pass a limit? | nothing found | `f1_rules_fuzz`, again on this tree: 20,000 orders, 1,283 let through, none against a limit |

## Open

### R4r4-01 (major, from the fix of a minor in round 3) A step says "not done" of an order that Alpaca has taken.
**Place:** `session.py:156` (`Move.failed`: every order that is SUBMITTED counts as failed), `cli_exec.py:404-408`.
`brokers/alpaca.py:44` reads `pending_new` as SUBMITTED. That is an answer: Alpaca has the order and gave it a number. It is not the same as
"nobody confirmed it", which also is SUBMITTED but carries the reason "outcome unknown". The two are told apart nowhere here.
**Evidence:** `e2_alpaca_first_answer.py`, the real adapter over a client in memory; the order trades 0.3 s later:
```
first answer 'accepted':     buy 10.0496 market -> ACCEPTED | exit 0
first answer 'pending_new':  buy 10.0496 market -> SUBMITTED | (no reason) | exit 1 | not done: AAPL (see why above)
   the step again: it holds what it should | held {'AAPL': 10.0496}
```
Why major: the message is there to make a person act, and what they would do is place the order by hand, a second time. It also drowns the
failures that are real. Running the step again does no harm.
**What it rests on:** round 1 (`phase4-round1.md`, R4r1-15) calls `pending_new` an ordinary first answer, and I remember it so. I could not ask
Alpaca. If it is rare, this is a minor.
**A fix must:** count an order as not done only when it was refused or nobody could confirm it; or ask once more after a moment, as is done for
a way out. Then `e2_alpaca_first_answer.py` exits 0 both times, and a lost answer still exits 1 (`e5_steps.py`, MSFT).

## Minors
- When both halves of a turn have the same size to the last digit, the second is refused as a duplicate for 60 s (`e5_steps`, first case). It is named, and a later step opens it.

## Not checked
Real brokers, and so Alpaca's real first answers; `trade live` itself; strategies with limit or stop orders; IBKR; several processes instead of
threads in the stress tests (round 3 used processes); a data directory from before this round's store changes.

VERDICT: CHANGES
