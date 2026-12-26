# Phase 5 cold review, final: the Lab, the rehearsal, the exposure and the new dashboard

**Summary.** No new way to an order, and nothing behind the glass leaks into what is shown. But a busy Lab keeps the halt button waiting, for minutes if
the judge takes that long, and seven things that the Lab, the rehearsal and the pages say are wrong. **CHANGES:** 1 blocker, 7 majors.

Checked 2026-12-25, cold. Probes: `/tmp/qr_r12/<name>.py`, run there with `QR_DATA_DIR=/tmp/qr_r12/data /home/claude/quantradar/.venv/bin/python -B`; b5, b9, b10,
b17 and b20 drive Chrome (`python3`) on servers of mine (`serve*.py`, now stopped). Previous review: `phase5-round3.md`.

## What I checked

| Question | Answer | Evidence |
|---|---|---|
| Can a new route or the page place, approve, resume or change an order, or what the engine says later? | no | `b14_door`: six acting routes: 401 without the token, 400 without their own header or under a foreign host, 415 as text, no CORS. After a run, a look, a sweep, a judge, a rehearsal and a fetch: order store, audit vault, halt file and risk history as before |
| Does an answer without a look depend on what is held back? | no (but minor 8) | `b11_leak`: six strategies, runs and sweeps, other bars and other radar signals behind the split: the same to the last digit |
| Does the judge count the runs and the sweep? | yes | `b3_judge`: 4 values and 2 runs are 6 trials. What else it makes of them: R5f-03 |
| Races | hold, but for R5f-01 | `b12_races`: twelve runs at once give the figures of twelve in a row; prices corrected and a halt during runs: no error. `b15_stop.sh`: a server stopped during a judge and a fetch leaves databases and prices whole |
| Does a rehearsal match the engine? | sizes, shorts, PAPER seen and not seen: yes | `b7_rehearse`. The rest: R5f-06 |
| Text as markup; the demo; tests | none; as the README says (624 proposals, FAIL, 37 s); 91 passed | `grep`, `logs/demo.out`, the four files in `tests/app` |

## Findings

### R5f-01 (blocker). The halt button waits for the Lab
**Where.** `app/lab.py:34` (`_ALONE`), `api/routes/lab.py:68-88`, `views/lab.js:105` (`ask` drops no request), `views/risk.js:173`.
**What happens.** While the judge works, each run waits for the lock with its connection open. A browser keeps six connections to a server, so after six turns
of a knob ("you may go on", the page says) *Halt trading* is not even sent. The dialog closes, nothing is said, and orders still go out.
**Reproduction** (`b5_halt`, `b5e_halt`), from the click to `KILL_SWITCH_ENGAGED`: idle 0.5 s; five turns 0.7 s; six turns 19.7 s (momentum, nine values, four shares);
six runs and an ensemble 80.5 s. With eight shares that judge takes 270 s (`b6_long`). Five seconds after the click the button still says "Halt trading", no banner
(`b20_last`). Without a browser, 45 waiting runs hold the server's threads: the route itself took 12.1 s (`b13_500`).
**A fix must** let a halt through at once whatever else runs: no run may wait on a connection or a thread, the halt must not share theirs, and the page has to say that it is halting until it knows.

### R5f-02 (major). A split in the past year is shown as a crash
**Where.** `app/desk.py:214` reads prices as paid on the day (`RAW`); `app/exposure.py:47` and `views/markets.js:83` work out returns and ranges from them.
**Reproduction** (`b1_split`, `b17_words`): two shares, 20% of equity each, one split 4 for 1 in January. Risk says it would have lost $14,713.83 (14.71%) that day; nothing had
happened, and the true worst day is 1.48%. The average of the bad days 2.00% (0.92%), swings a year 16.4% (7.2%), its share of them 92% (50%). Markets: 73.4% below its high (4.5%), 62.7% under its 200-day average (18.2% over it).
**A fix must** take returns, ranges and averages from prices adjusted for splits, as `quant/frames.py` does; the daily change and the chart have the same step.

### R5f-03 (major). Who keeps the glass shut loses the PASS; who looks loses nothing
**Where.** `app/lab.py:213` certifies without running the grid as a search first (`cli_quant.py:201` does), and the visible part counts as a second dataset (`certify.py:624`).
**Reproduction** (`b3_judge`, `b19_peek`, `b22_open`): shares with a planted edge, four values of momentum.

| | Verdict |
|---|---|
| the command line, the same four values | PASS (2 of 2) |
| the page as it is meant: a sweep, then "Have it judged" | WARN (7 of 7): "no recorded search on this data evaluated 4 of 4", "2 datasets" |
| the same, but every value looked at behind the glass first | WARN (5 of 5), with one doubt fewer |
| every value run on all of the data, the visible part never | PASS (2 of 2) |
| the command line, after `#lab` was opened once (the page runs momentum by itself) | WARN, for good |

Only a PASS may trade in LIVE. README ("looking counts") and `docs/design.md` ("from then on this data can prove less") promise the opposite.
**A fix must** count a search on the beginning of the same bars as the search behind the candidates, not as another dataset, and never let a look improve a certificate.

### R5f-04 (major). "Nobody has looked at them yet", after somebody has
**Where.** `app/lab.py:252` counts one strategy's runs on exactly the same bars; `views/lab.js:199` says it. SPEC 4.2: "every answer says how many of those there have been".
**Reproduction** (`b2_seen`): after a look `seen` is 1, and 0 again for another strategy, for one share fewer, for a shorter period, and for the same question a day later. With no look at all: glass at 40%, at 10%, at 40% shows 240 of the 320 bars behind it.
**A fix must** count whoever saw these days of these symbols, by any strategy and window that overlaps, and by drawing the glass back.

### R5f-05 (major). Coins are charged what shares cost
**Where.** `app/lab.py:164` and `:194` pass no cost model, so a fill costs 4 bps; the judge charges a coin 14.
**Reproduction** (`b4_coins`): BTC, 128 trades, "costs included": $5,465 and Sharpe -1.01 on the page; with a coin's costs $17,606 and -1.27. **A fix must** charge what the judge will.

### R5f-06 (major). The rehearsal says "It would go out" of an order that would not
**Where.** `app/rehearsal.py:66` asks the engine alone, as a person's order and without `alone`; `views/orders.js:117` puts it in words.
**Reproduction** (`b7_rehearse`, `b10_words`, `b17_words`, `b18_rest`). "It would go out": while trading is halted (nothing does); beside another order in the symbol (a step is refused, `nothing_on_its_way`); of a strategy that is
locked out. "Not now, but its size is fine": 4% at the market with a price over 60 s old, though a market order may be 2%, because the engine leaves that rule and the collar out while the price is old.
**A fix must** say first that trading is halted, ask as a strategy's order is asked or say what is left out, and vouch for a size only when its rules were checked.

### R5f-07 (major). Days are off by one
**Where.** (a) `app/lab.py:174`, `:273` and `quant/frames.py:48` take the UTC date of a bar's end, which for Yahoo is New York's midnight; `core.clock.bar_day` is not used. (b) `js/format.js:51-52` writes plain dates in the reader's zone.
**Reproduction** (`b8_days`, `b9_pages`): (a) the Lab's Fridays are Saturdays, and 32 of 37 months in "Month by month" are wrong (January 2024: +2.6% instead of +0.9%). (b) In New York the calendar's cell 24 opens "Dec 23, 2026", and the worst day, 27 January, is "Jan 26".
**A fix must** name each bar by its own day, write plain dates as they are, and test both (bars that end at New York's midnight, a browser west of Greenwich).

### R5f-08 (major). Old prices are "today", and an old account has no date
**Where.** `views/markets.js:55`; no view uses a price's `at` or `mark_time`, and `views/home.js:83` looks at `seen_at` only when it is null.
**Reproduction** (`b9_pages`, `b20_last`): three weeks after the last price, "NVDA 190.28 +1.22% today"; a PAPER account asked three weeks ago is "$12,345.00", "Nothing needs you". **A fix must** say from when a price or an account is, unless it is of this session.

## Minors
1. A range in which no value trades leaves the page at "Trying 9 values" for good (`lab.js:214`; `b10_words`).
2. A vendor that has nothing of a symbol: the answer in "Add symbols" stays empty (`b17_words`).
3. Coins: "Swings a year" is 17% too low (252 days for 365), and "the last 175 days" are 125 (`lab.js:150`, `:200`; `b16_small`). A coin's weekend gains are in the month's sum and in no cell (`charts.js:366`, `b21_weekend`).
4. "Return a year" behind the glass leaves out its first day: 36% instead of 116% after a jump on it (`b16_small`).
5. A certificate "after 6 tries" draws one line under "Every variant that was tried": the Lab's others ran on the visible part (`b16_small`).
6. Rehearsal: a coin that is not on the radar's watchlist is taken for a share (market closed, on a Saturday); less than 0.0001 of a coin is refused as too small (`b7_rehearse`).
7. One position with under forty days of prices takes away the whole book's past year, though `without` exists for it (`b16_small`).
8. A dividend that falls behind the glass moves the shown Sharpe in the fourth digit; SPEC says nothing shown depends on it (`b11_leak`). Ctrl C during a job ends with an abort (134), nothing damaged (`b15_stop.sh`).

Not checked: real vendors; Docker; phones and the light theme; the LSTM; `glass.js`; several readers at once; the whole suite.

VERDICT: CHANGES
