# Phase 5 cold review, final, round 3: the app

**Summary.** Both majors of round 2 are fixed, also in variations and in a real browser, and nothing I had checked before has gone back.
Open: no blocker, no major.

Checked 2026-12-25. Probes: `/tmp/qr_last/<name>.py` and, for the older ones, `/tmp/qr_verify/<name>.py`, run from their directory with
`/home/claude/quantradar/.venv/bin/python -B <name>.py`. `w.sh` starts the real server and headless Chrome on loopback and stops them
(output: `w.out`). Round 2 is in `phase5-round2.md`.

## My findings

| Finding | State | Evidence |
|---|---|---|
| R5r2-01 "all of it" after a halt that was not | fixed | in Chrome: "not everything ... AAPL: 15 still held" (`w.out`). `e4_after_halt`: an order partly filled and then cancelled is settled; one that filled more is named with how much; a close that trades at the next open leaves the 15 that were not ours; a broker that was down; the simulation |
| R5r2-02 euros shown as dollars | fixed | `d5_coin_chart`: the chart ends at 100,000 and the rail shows +0.5 % |
| R5-01 to R5-04 | still fixed | `d1_numbers`, `d2_shadow_usage`, `d3_last_price`, `d4_live_blocked`, run again on this tree |
| The door | still shut | `a1_routes`: 19 of 19 routes refuse without the token and with a wrong one; the WebSocket refuses a foreign origin, a foreign host and a wrong token |

The tests of the desk, the API and the command line pass (191 with those of the order path I ran).

## Open
Nothing that counts as a blocker or a major.

## Minors
- A second halt from a terminal without keys replaces the report of the first: the page then says that the broker cannot be asked, and no longer names the 15 shares the first one found (`e4_after_halt`, third case). It still says "not everything".

## Not checked
The Docker image; the demo from the start; phones and the light theme; many readers at once; real vendors' prices. Text from outside was tested in
Chrome in round 2 and not again now.

## After the change to `after_halt` (2026-12-25)
The verdict stands. The minor above is fixed: after a second halt without keys the page still names the 15 shares, and the orders that the first halt
left (`/tmp/qr_r5/e4_after_halt.py`, `m1_merge.py`, `m2_order.py`). Merging the reports brought three new minors, and none of them hides a position that is held: an older
reason can replace a newer one, "every position was closed" can stand above a position named as still held, and an order that the second halt cancelled
can stay listed as "may still fill". One older minor does hide something, but only with two exchanges under one data directory, which a step refuses.
The details are in `phase4.md`. I read the API's answers and `risk.js` for this, and did not open a browser again.

VERDICT: APPROVE
