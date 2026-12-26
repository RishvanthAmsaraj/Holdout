# Phase 3 cold review, round 12: the cure of R3r11-01

**Summary.** The major is cured: the reproduction names 60 datasets and gets WARN, where it named one and passed; honest renewals that failed in
round 11 now hold. The wider tolerance opens one new minor, and nothing of the weight of a major.

Checked 2026-12-25, only `course`, `_in_proportion` and `continues` in `quant/audit/fingerprints.py`. The probes of round 11 (`/tmp/qr_r11_quant/`), run
again on this code, and one of mine (`/tmp/qr_r12/jobA/a1_level.py`); output in `/tmp/qr_r12/logs/`. Previous round: `phase3-round11.md`.

## What I ran

| Question | Seen | Probe |
|---|---|---|
| The reproduction of R3r11-01, seed 4 | 60 datasets, `multiple_datasets`, **WARN** (round 11: 1 dataset, PASS) | `t10_pass 4-4` |
| The same on draws 1 to 8 | 60 datasets in each: PASS 0, WARN 1, FAIL 7 | `t10_pass 1-8` |
| One fill value, from 9999 to 3.4e38 | 20 of 20 definitions told apart in every draw | `t11_fill`, `t13_markets` |
| 0 to 20 days without a trade, double and single precision | 20 of 20 | `t9_extreme` |
| A US and a German share, an extreme value in every quarter | 20 of 20 in both precisions (round 11: 2 in single); renewed eight bars later: 6 of 6 in both (round 11: 0 of 6 in double) | `t13_markets` |
| Neighbouring definitions, five families of 60 | 60 of 60 each | `t15_wider` |
| Different columns, units from 1e-15 to 1e15, one rare event a day later, one radar signal | told apart as before, but for minor 1 | `t3_apart` |
| Renewals with a ratio on prices in four digits or in single precision | kept after 2 to 63 days (round 11: lost from the first dividend on) | `t5_columns` |
| Renewals of `momentum` with a radar history that grows | PASS after 2, 15 and 50 days | `t1_renew` |
| Columns with a large level: logs and means of the price and of the dollars traded, 1 + a return | 60 of 60 each | `a1_level` |

The test file of these changes (`tests/quant/test_review_phase3_round9.py`): 28 passed.

## Open minors

1. **New.** The definitions of a column whose level is thousands of times what it varies by are one dataset: 60 of "a walk on a million" are 1 (round 10's
   rule: 53), 60 of a date in seconds since 1970 are 52. The one built-in that reads a column trades its sign, which such a column never changes, so it
   takes a strategy of one's own. Where the later data has no newer bar, no tolerance is needed: exact there, it would close most of this.
2. A column in dollars (dollars traded, Amihud's measure, a mean of the price) is a second dataset from the first dividend on, so PASS becomes WARN; so
   is a warm-up of 200 days on a window that moves along (`t5_columns`, `t16_warmup`).
3. With two shares, a choice by price that never changes on the adjusted prices can go unflagged by `price_level` (round 11, `t8_two`; not run again).
4. Definitions that differ only in the last, unfinished quarter are one dataset (`t3_apart`).

Not checked: anything else of phase 3; the LSTM; the whole suite. How the Lab's runs count in a certificate is in `phase5-final.md` (R5f-03).

VERDICT: APPROVE
