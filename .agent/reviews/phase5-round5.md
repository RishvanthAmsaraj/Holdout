# Phase 5 review, confirmation of round 4: the Lab, the rehearsal, the exposure and the pages

**Summary.** The blocker is cured: a halt lands within 0.7 s of the click, whatever else runs. Five of the seven majors are cured, and R5f-08 but for a minor. R5f-03 is
cured on its main path only: a look can still turn a WARN into a PASS, and opening the Lab can still cost a later PASS for good. **CHANGES:** no blocker, 2 majors.

Checked 2026-12-25. Probes: `/tmp/qr_r13/<name>.py`, run there with `QR_DATA_DIR=/tmp/qr_r13/data /home/claude/quantradar/.venv/bin/python -B`; those that drive Chrome with
`python3`, on servers of mine (`serve*.py`, now stopped). The repository is as I found it (checksums). `test_lab.py` and `test_review_phase3_round9.py`: 53 passed.

| Finding of round 4 | State | Evidence |
|---|---|---|
| R5f-01 blocker: the halt waits for the Lab | fixed | `b5_halt`: judge and six turns 0.5 s (was 19.7), nine values judged and ten turns 0.6 s. `b5e_halt`: ensemble judged, six changes 0.7 s (80.5). `c5_halt`: a sweep pending 0.5 s; every thread of the server taken by 60 slow requests 0.5 s; server killed: "Not halted: the server does not answer", with a terminal command that works. `b12_races`: 44 of 45 runs refused. Rest: R5g-04 |
| R5f-02: a split is a crash | fixed | `b1_split`, `b17_words`: the same figures with and without the split. `d1_fills`: fills the evening before, on the day, around two splits and a reverse one are where they belong |
| R5f-03: who keeps the glass shut loses the PASS | **partly** | `c1_judge` (prices to the present): PASS with the glass shut, as with looks and on the command line. `a2_actions`: also with dividends and a split behind it. Open: R5g-01, R5g-02 |
| R5f-04: "Nobody has looked" | fixed | `b2_seen`: 1 for another strategy, one share fewer, a shorter period, a day later, and after the glass was drawn back |
| R5f-05: coins at the costs of shares | fixed | `b4_coins`: $17,606 and Sharpe -1.27, as the judge charges |
| R5f-06: "It would go out" | fixed | `b7_rehearse`, `b17_words`, `e1_pages`: "Trading is halted: nothing goes out"; refused beside another order; 4% at an old price "would be refused, too large for a market order" |
| R5f-07: days off by one | fixed | `b8_days`: 0 of 37 months differ. `b9_pages`: calendar, risk and markets name the right day in New York and Berlin. One more place: R5g-05 |
| R5f-08: old prices are "today" | partly | `e2_pages`: "+1.22% on Dec 24", "As the account was on Mar 2, 10:00". Home in the simulation: R5g-03 |
| Minors 1 to 8 | fixed | `e1_pages` (1), `b17_words` (2), `i1_coin` (3), `b16_small` (4, 5, 7), `b7_rehearse` (6), `b11_leak` (8: a dividend behind the glass changes no digit), `b15_stop.sh` (8: Ctrl C ends with 0) |

**The questions you asked.** *(a)* Nobody can choose among datasets unseen: ten stops, ten starts, five shares, five definitions of a column and dropped months are all counted
(`a1_choose`); only a start moved by less than a fortnight is not. *(c)* 160 of 160 runs, looks and sweeps of all six strategies beside a judge at work are the same as alone (`c6_beside`).

## New findings

### R5g-01 (major). A look can still turn a WARN into a PASS
**Where.** `app/lab.py:275` runs on all of the bars only what this strategy tried on this very split; `fingerprints.py:185` wants prices no older than a fortnight.
**Reproduction.** The same tries on the same prices each time, with an edge planted in them:

| | Glass never lifted | Looked at |
|---|---|---|
| the ensemble, after its three members were run by themselves (`c3_members`) | WARN, `no_prior_search` | PASS |
| momentum swept at 25%, the glass drawn to 40%, the chosen value judged (`c2_flows F3`) | WARN, `search_not_covered` | PASS |
| momentum on stored prices that are 20 days old (`c1_judge 20`) | WARN, `multiple_datasets` | PASS |

The overlay loses `no_prior_search` by a look at its base too (`c6_beside`). SPEC 4.3 says "a look cannot improve it". There is a way out of each (judge the members first, sweep again, fetch), and nothing says so.
**A fix must** have the judge run all that was tried on any beginning of these bars, by the strategy and by each member's family (what `tried_before` counts), and treat old prices alike, or say beforehand that they cannot pass.

### R5g-02 (major). Opening the Lab costs the PASS on other shares, for good
**Where.** `views/lab.js:46` and `:60` run momentum on the first four symbols unasked; `:88` runs again at each symbol switched off. This is the last row of R5f-03 on a desk with more than one symbol.
**Reproduction.** (1) The README's own commands, prices of AAPL, MSFT and SPY: `backtest certify --symbol AAPL --symbol MSFT ...` says PASS; after Chrome opened `#lab` and touched nothing, WARN, "evaluated on
2 datasets", now and ever after (`c4_readme`, `open_lab`). (2) Eight shares: open the Lab, keep AAPL, sweep, judge: "Passed with doubts ... 4 datasets"; by "Test a strategy" on AAPL's page: "Passed" (`j1_pick`).
That other data counts is deliberate (SPEC 4.8), but here nobody chose it. Momentum is also a member of the ensemble and the overlay, so they lose it too.
**A fix must** record no run that the reader did not ask for, and let them pick the symbols before the first one: both ways of (2) then end alike.

### Minors
- **R5g-03.** Home, in the simulation, a week after the last quote (`main.py:139`, `portfolio.py:146`): positions are valued at what was paid, and the date goes. "$95,995.99, at the prices of Mar 4" with a loss of $4,003 becomes "$99,999.00" with a gain of $0.00 (`f1_loss`, `f2_page`). Minor because only the demo's and a replay's desk get there. Must keep the last known price and its date.
- **R5g-04.** `views/risk.js:195` takes every 500 for a halt. If the server answers "NOT ENGAGED", the dialog closes, the page says "Trading is on", and the answer is shown nowhere (`h1_not`). While a server hangs, "Halting" stands for good, with no way out and no word of the terminal (`c5_halt hung`). Must show the answer, and the terminal command after some seconds.
- **R5g-05.** A certificate names its first and last day a day late: "Apr 29, 2017 to Dec 25, 2026" for bars of Apr 28 to Dec 24, beside "to Dec 24, 2026" for the glass (`g1_cert`; `strategies.js:75`, `research.py:77`, the tearsheet).
- **R5g-06.** Words: the rehearsal does not say that a lockout is left out; a fill's `paid` is sent and not shown, though SPEC says so; with one step a day, "Needs you: the account was last asked ..." stands from midnight to the next step (by reading).

Not checked: real vendors, LIVE, Docker, phones and the light theme, the LSTM, several readers at once, the whole suite.

VERDICT: CHANGES
