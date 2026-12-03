# PRE-REGISTRATION — KXGOLD15M Section 2 data capture

Status: **WRITTEN BEFORE ANY NEW DATA IS ANALYSED.** Any change to this document
after the first shadow fill is recorded must be logged as an amendment with its
own hash, and the original hash stays in force for the primary analysis.

Series: KXGOLD15M (Kalshi "Gold Up/Down", 15-minute).
Settlement: Pyth gold 1-minute candle close, "at or above" the prior window's
reference close; a tie resolves YES. Verified against Kalshi's own rules.

All thresholds below are DERIVED from breakeven arithmetic. None are chosen for
convenience. The fee facts used are VERIFIED from the official Kalshi fee
schedule (effective July 7, 2026): taker `roundup(1 x 0.07 x C x P x (1-P))`,
maker `roundup(0 x 0.0175 x C x P x (1-P))` = **$0**, because KXGOLD15M is absent
from all 87 non-standard fee series and therefore takes the general schedule with
maker multiplier 0.

---

## 1. Breakeven identities (the only thresholds used)

For a binary contract that pays $1, buying YES at price `p` with fee `f` and
slippage `s` has expected value `q - p - f - s`, where `q` is the true YES
probability. The lane is only tradable when

    lower_bound_95(q) > p + f + s        (the ECONOMIC gate)

At 50c:

| lane  | fee   | slip | breakeven |
|-------|-------|------|-----------|
| taker | 0.02  | 0.01 | **0.5300** |
| maker | 0.00  | 0.00 | **0.5000** |

Note the maker slippage is 0 here, unlike Section 1 where a 1-tick charge was
applied to a passive order. A resting order does not cross the spread, so the
correct maker assumption is `s = 0`. Section 1's 81.9% "fee drag" on the maker
lane was therefore an artifact of misapplying taker slippage to a maker fill.
This is an AMENDMENT to the Section 1 reporting, not to the fee facts.

---

## 2. Sample size (derived, not chosen)

Let alpha = 0.05 with Holm over 3 hypotheses, so the smallest gets
alpha_eff = 0.05/3 = 0.0167, and let power = 0.80.

For a one-sided test of a proportion against breakeven `p0` with target `p1`:

    n = (z_{1-alpha_eff} + z_{1-beta})^2 * p1(1-p1) / (p1 - p0)^2

With z(0.9833) = 2.394 and z(0.80) = 0.8416, the multiplier is 10.47.

| hypothesis | p0 (breakeven) | p1 (target) | n required |
|---|---|---|---|
| H1 stale-tie YES | 0.5300 | 0.9000 | 10.47 * 0.09 / 0.1369 = **7 flat windows** |
| H2 calibration gap 5pp | bucket price | price +/- 0.05 | 10.47 * 0.25 / 0.0025 = **1047 per bucket** |
| H3 adverse selection 5pp | unconditional q | q - 0.05 | 10.47 * 0.25 / 0.0025 = **1047 fills** |

The binding constraint is not the arithmetic, it is the BASE RATE. Weekend ties
were 8/131 = 6.11% of weekend windows (VERIFIED, Section 1). To accumulate even
30 flat windows you need roughly 490 weekend windows. Kalshi lists about 96
windows/day and roughly 40/day on weekends, so 490 weekend windows is about
**12 weekends (84 days)**. H2 at 1047 per bucket x 10 buckets = ~10,470 windows,
about **109 days** of continuous capture. A 2pp effect at 50c needs ~20,000
windows (~208 days) per the Section 1 power analysis. Plan for **120 days** and
treat H2/H3 as underpowered until then.

---

## 3. Hypotheses and tests (fixed now)

### H1 — STALE-TIE YES
Statement: when the last K=3 one-minute Pyth candles before a window's close are
exactly flat (no tick change), the window resolves YES at a rate above breakeven.
Statistic: Wilson one-sided 95% lower bound on the YES rate in that subset.
Kill: lower bound <= 0.5300 (taker) or <= 0.5000 (maker).
Also report: P(tie | flat) and the market's YES price in those windows. If the
market already prices >= 0.90, there is no edge even if the outcome is certain.

### H2 — CALIBRATION GAP
Statement: for some YES-price bucket at t = 0-60s, 5, 10 or 14 min, the realized
YES frequency differs from the mean price by more than the fee.
Statistic: Wilson 95% interval on the bucket frequency vs the bucket mean price;
EV = frequency - price - fee. Holm across the 4 time points x the populated buckets.
Kill: no bucket has a one-sided 95% lower bound on EV above zero after Holm.

### H3 — MAKER ADVERSE SELECTION
Statement: fills on the maker side win less often than the unconditional rate,
i.e. the resting order is picked off.
Statistic: conditional win rate on fills minus unconditional win rate, with a 95%
CI on the difference. Fill only when a trade prints THROUGH the resting price.
Kill: the 95% CI on the difference excludes 0 in the adverse direction, AND the
conditional rate's upper bound falls below breakeven.

---

## 4. Analysis discipline (fixed now)

1. The first 60% of captured windows are the FIT set; the last 40% are held out
   and read ONCE. Reporting on the held-out set more than once invalidates it.
2. Every gate is Holm-adjusted across all gates tried, and the raw p-value is
   reported beside the adjusted one.
3. The ECONOMIC gate always uses a one-sided 95% LOWER BOUND, never a point
   estimate. A point estimate above breakeven is not a pass.
4. If power < 0.8 at the achieved N, or the lower bound <= breakeven, the verdict
   is **"not proven"** — never "weak edge".
5. Ties resolve YES. A flat window is not a "down".

---

## 5. Verdict rules (fixed now)

| outcome | verdict |
|---|---|
| any hypothesis's lower bound <= breakeven | NOT PROVEN |
| achieved power < 0.8 | NOT PROVEN |
| held-out edge < breakeven | NOT PROVEN |
| held-out edge > breakeven AND power >= 0.8 AND Holm p < alpha_eff | PROVEN (paper lane only) |

No live orders under any outcome. A PROVEN verdict authorises a paper-trading
lane only, and the paper lane's own shadow ledger must clear the same gate.

---

## 6. What this document does NOT authorise

No order placement. No API keys in the repository. No extrapolation from the 16
observed ties (8 weekend) to a tradable rate. No re-use of the held-out set.
