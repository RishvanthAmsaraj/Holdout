# Phase 3 cold review, round 11: only what changed since round 10

**Summary.** Both findings of round 10 are fixed as reported, and `_turns`, the minors and `workers.py` hold. The new tolerance has a gap of its own: one extreme value in a column hides every difference in it.
**CHANGES:** no blocker, 1 major. A few lines of `continues` and `course`.

Previous round: `phase3-round10.md`. Read only, from the repository root, default policy. `quant/`, `data_hub/`, `radar/` and `core/` were the same before and after; `app/` and `execution/session.py` were edited meanwhile, not by me. Probes and logs: `/tmp/qr_r11_quant/`.

## What I checked

| Change | State | What I ran |
|---|---|---|
| Relative tolerance in `continues` (R3r10-01) | **fixed as reported; broken by an extreme value** (R3r11-01) | My reproduction names 60 datasets, WARN (`s1_units`). Ten pairs of different columns, in units from 1e-15 to 1e15, are told apart (`t3_apart`) |
| Honest renewals | **hold for bars at any rounding, and for ratios on exact prices** (minor 1) | 40 shares, of which some share pays a dividend on two days of three, 2 to 63 trading days later (`t5_columns`). With a radar history that grows, `momentum` keeps its PASS after 2, 15 and 50 days (`t1_renew`) |
| `levels._turns` (R3r10-02) | **fixed** (minor 2) | Sectors listed by turns of 2, 4 and 8: 99.9% of the bars (`t2_turns`); my reproduction: `price_level` 3 of 3 (`s5_sectors`); that of R3r8-04: 4 of 4 (`p7b_levels`). Built-ins that rest on returns are not flagged on 1, 2, 5 or 9 shares (`t6_false`) |
| Its running time | **fine** | 1, 2, 9 symbols, 2,520 bars: under half a second. 130 symbols: 15 s |
| Radar by the week | **fixed** | One signal changed, or the last two weeks: another dataset (`t3_apart`) |
| `tried_before` | **fixed** | A set that cannot run on day one, left out four days later: still PASS (`s4_e2e`) |
| `get_bars` without a vendor | **fixed** | Refuses only when one of the symbols has two vendors; two symbols with a vendor each are read as before (`t12_rest`). All three callers in `src` name a vendor or ask for symbols that have one |
| `quant/workers.py` | **fine** | One and two workers give the same returns, bit for bit; no process is left |

Seven test files that cover these changes: 102 passed. Through the CLI: 36 variants on driftless prices, PASS 0 of 3; a real edge, on day one and four days later, PASS 2 of 2.

## Finding

### R3r11-01 (major). One extreme value in a column makes every definition of it one dataset

**Where.** `quant/audit/fingerprints.py`, `continues`: `size = np.sqrt(np.mean(b**2, axis=0))`.

**What happens.** The tolerance of every quarter follows the size of the column over all quarters. One quarter that holds an extreme value therefore sets it for all of them, and nothing else in the column is compared. `np.nan_to_num`, a usual way to clean a factor, makes 1.8e308 of an infinity (3.4e38 in single precision), and a factor that divides by the day's volume is infinite on a day without a trade. `align` adds such a day for every holiday of another market. Fill values do it too: 1e12, 1e20, NetCDF's 9.97e36. The tolerance of round 10 lost only the quarter that held the value, so this came with the fix. It needs such a value in the column, which is why it is a major and not a blocker.

**Reproduction** (`t10_pass.py 1-14`, 4 minutes). Five driftless shares, one of which did not trade on one day in six years. Sixty definitions of a factor: the return of the last 2 to 61 days over the day's relative volume, through `np.nan_to_num`, in the column `signal`. Built-in `feature_sign`, direction [1, -1], the best one certified with `recorded(...)`.

| Seed 4 | The certificate says | Verdict |
|---|---|---|
| as it is | 1 dataset, 2 trials, no flag; Sharpe 1.07, DSR 0.982 | **PASS** |
| infinities made 0 (`4-4 zero`) | 60 datasets | WARN |
| the tolerance of round 10 (`4-4 old`) | 60 datasets | WARN |

Over the 14 seeds, 8 name one dataset: PASS 1, FAIL 7. In the other 6 the sums overflow, and they name 42 to 60. In single precision, or with a fill value of 1e12 or more, one value was enough in every draw (`t9_extreme`, `t11_fill`). A value of 1e9 in a factor of size 0.05 still hides nothing.

**What a fix must achieve.** A value out of all proportion hides nothing at other bars. I tried two steps together (`t14_cure`): a value over a billion times the column's median counts as not finite, as an infinity already does, and the size is that of the median quarter. All 20 of 20 definitions are then told apart in every case above. The median alone is not enough when every quarter holds such a value: a US and a German share in single precision are 2 datasets for 20 definitions, now and in round 10. The first step also saves honest renewals of such columns: in double precision their sums overflow today, and 3 of 6 fail (6 of 6 on two markets, `t13_markets`).

## Minors (all on the safe side but the last two)

1. An honest renewal with a column of one's own counts as a second dataset, so PASS becomes WARN, from the first dividend of any share on, in two cases (`t5_columns`). A return or ratio from adjusted prices that the vendor rounds (four digits, or single precision): as before. Anything in dollars: dollars traded as before, and now also Amihud's measure, which was renewed only because everything that small was. A tolerance of 1e-4 of the median quarter renews the first kind (shares of about $60), and still tells five families of 60 neighbouring definitions apart (`t15_wider`). A warm-up of 200 days on a window that moves along is another dataset each time, also as before (`t1_renew`, `t16_warmup`).
2. Among few shares the scales lie close together: two shares differ by a factor of two, one way only. A choice by price that never changes on the adjusted prices can go unflagged: with two shares, 112 of the 1,827 draws in which later splits change the choice, and none with the scales of round 10. The choice is then one fixed share, and 1 of all 4,000 draws had a Sharpe above 0.95 (`t8_two`).
3. The radar is compared by the week, a further column still only by whole quarters: definitions that differ only in the last, unfinished one are one dataset (`t3_apart`).

## Not checked

Anything outside these changes, among it the new edits in `app/` and `execution/`; the LSTM; the whole suite.

VERDICT: CHANGES
