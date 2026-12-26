# Phase 5 review, final: the Lab, the rehearsal, the exposure and the pages

**Summary.** Both majors of round 5 and its four minors are cured, and with them everything that round 4 found. The changes opened nothing of the weight of a blocker or a major.
Four new minors, one of them the narrow rest of R5g-01. **APPROVE:** no blocker, no major is open.

Checked 2026-12-25, beside a run of the whole suite. Probes: `/tmp/qr_r13/<name>.py`, run there with `QR_DATA_DIR=/tmp/qr_r13/data /home/claude/quantradar/.venv/bin/python -B`; those
that drive Chrome with `python3`, on servers of mine (now stopped). The repository is as I found it (checksums), but for this file.

| Finding | State | Evidence |
|---|---|---|
| R5f-01 (blocker), R5f-02, 04, 05, 06, 07, the minors of round 4 | fixed | as in `phase5-round5.md`. The halt timed again, since its script changed: 0.7 s with a judge and ten turns, 0.6 s with a sweep pending, 0.4 s with every thread of the server taken (`b5_halt`, `c5_halt`) |
| R5f-03, R5f-08 | fixed | by R5g-01 and R5g-02, and by R5g-03 |
| R5g-01 (major): a look turns WARN into PASS | fixed, but for R5h-01 | The three cases of round 5, shut and looked at: the ensemble PASS and PASS (`c3_members`), the glass moved PASS and PASS (`c2_flows F3`), prices 20 days old WARN and WARN (`c1_judge 20`). Six more flows give the same verdict, DSR and PBO both ways, among them a day later, the glass drawn back, and members swept (`v2_more` M1, M2, M3, M6, M7, M8). Old prices are WARN in `backtest certify` too, and the page says so before the judge is asked (`old_page`); after fetching newer ones, PASS (`c2_flows F6`) |
| R5g-02 (major): opening the Lab costs a PASS | fixed | `j2_pick`: opened, symbols, period, glass and strategy changed: nothing sent, no trial on record. One share of eight picked in the Lab, "Run it", a sweep, the judge: "Passed"; by "Test a strategy" on its page: "Passed". The README's `certify` after opening and playing with `#lab`: PASS, as without |
| R5g-03: Home forgets a loss | fixed | `l1_words`: the demo three weeks on shows the worth of the last day, "At the prices of Dec 24, 2026"; `f3_lake_only`: stored prices count without a radar. Rest: R5h-03 |
| R5g-04: a failed halt is not told | fixed | `c7_dialog`: "NOT ENGAGED" and a bare 500 stay in the dialog, with the terminal command; after 5 s without an answer it says so and can be closed; closed and then halted, the page shows it; closed and then refused, it opens again |
| R5g-05: a certificate's days | fixed | `g1_cert`: "Apr 28, 2017 to Dec 24, 2026" in New York, Berlin and Los Angeles. Rest: R5h-02 |
| R5g-06: words | fixed | `l1_words`: the rehearsal names the lockout, the chart its fills from before a split; "Needs you" is silent the morning after a step, and there two sessions later |

The new `GET /api/lab/prices` needs the token like the rest (`b14_door`: 20 of 20 answer 401 without it), and leaves no trial behind.

## New findings, all minor

- **R5h-01.** The rest of R5g-01. `app/lab.py:299` runs again the settings of the judged family, and not the composites it was tried in. After the ensemble, the radar overlay and one more momentum, with that one judged alone, PBO is lower in 12 of 13 runs
  when they had been looked at, and for one seed the verdict goes from FAIL (0.33) to PASS (0.11) (`v2_more` M4 and M9: without and with momentum's default run first). It takes the radar and a single variant: with a sweep judged, 4 of 5 seeds are the same and one is worse for the look (MB); without the overlay, 5 of 5 are the same (MA).
  A fix must run on all of the bars every evaluation on a beginning of them that has the family in it, composites too: what `search_on` would have found.
- **R5h-02.** `routes/research.py:48`: one certificate whose bars have no time zone, or a row from before `n_bars` or `start` was kept, makes `GET /api/certifications` a 500, and the Strategies page is blank without a word (`k1_certs`, `l1_words`). The command line, the Lab and the demo write no such row;
  `certify` from Python does, and `certificates.py` takes bars without a zone for UTC. A fix must read both as before, and lose no other row over one.
- **R5h-03.** `api/main.py:144` falls back to the stored bars although a newer quote is on record: a quote of 60 on Mar 4 gives way to the bar of Mar 2 at 73.97, and the loss shrinks from $4,003 to $2,606 (`f1_loss`). It is dated, and Markets does the same. A fix must take the newer of the two.
- **R5h-04.** `certificates.py:28`: `RULES` is still 4, though `old_prices` now refuses what passed. By its own comment and SPEC 4.8 the number goes up then; as it is, a PASS made before on old prices is still what LIVE honours.

**Not checked in any round of phase 5:** real vendors' prices; LIVE, and a halt at a real broker; the Docker image; phones beyond one size, the light theme and screen readers; browsers other than Chrome; the LSTM; many readers at once; a proxy in front of the server.

VERDICT: APPROVE
