# BTC-Edge Security Audit Log

Running record of findings, status, and fix summaries. Updated after each fix.

## Scope: FastAPI routes + auth (web layer)

### A1 — No authentication on the dashboard/API  — **FIXED**

- **Severity:** Critical
- **file:line:** `src/btc_edge/web/app.py` (all `/api/*` routes + `/ws/live`)
- **What was wrong:** Every endpoint (including kill-switch control and the paid LLM endpoint) was reachable with no auth. Anyone who found the Render URL could read state and toggle halt/resume.
- **Fix:** Added `require_auth` dependency (`app.py`) reading `DASHBOARD_API_KEY` from the environment. Applied to all `/api/*` routes and `/ws/live`. `/api/health` stays public (Render probe) but now returns only `{"status":"ok"}`. When the key is unset (local dev) auth is skipped; production must set it.
- **Public API change:** Yes — protected endpoints now require `X-API-Key: <DASHBOARD_API_KEY>`.
- **Also changed:** `config.py` (new `dashboard_api_key` field), `render.yaml` (`DASHBOARD_API_KEY` env, `sync:false`), `.env.example`, `index.html` (prompts for key, stores in localStorage, attaches header).
- **Test:** `tests/test_auth.py` (4 tests) — fails before fix, passes after.
- **Verification (pasted):**
  - `pytest`: **76 passed**
  - `bandit`: 7 findings, all pre-existing (SHA1 dedup hash, `0.0.0.0` bind, empty-string default, `assert`, XML parsing) — none introduced by this change
  - `ruff check`: All checks passed
  - `pip-audit`: `pip 25.0.1` → 12 known CVEs (PYSEC-2026-*), fixed in >=26.2.0 (build-time tool, not a runtime dependency)

## Open findings (from first-pass table)

| ID | Severity | Status | Note |
|----|----------|--------|------|
| A1 | Critical | **FIXED** | this turn |
| A2 | High | open | resume must require auth (covered by A1 now — resume is authed; may add separate operator credential later) |
| A3 | High | open | rate-limit `/api/assistant` |
| A4 | High | open | Telegram bot token leaks into logs on error |
| A5 | Low-Med | open | validate `AI_BASE_URL` scheme/host |
| A6 | Low-Med | open | prompt injection via scraped news |
| A7 | Med | open | WS auth (covered by A1 now — `/ws/live` requires key) |
| A8 | Low | open | `live_trading_allowed()` reads raw env vs parsed field |
| A9 | Low | open | `/docs` + `/openapi.json` public |
| A10 | Low | open | `engine_state` global singleton, no locking |
| A11 | Low | open | dependency CVEs (see `pip` finding above; run pip-audit in CI) |

---

# Gold audit — Section 1: `market_mechanics_and_quant_validation`

**Scope:** can the existing short-horizon binary engine be extended to trade
Kalshi Gold event contracts, and is the observed "continuous downs" pattern an
exploitable edge or an artifact?

**Artifacts:** `src/btc_edge/gold/gold_quant.py`, `src/btc_edge/gold/gold_shadow.py`,
`scripts/verify_gold_edge.py`, `tests/test_verify_gold_edge.py`.

## G1 — Mechanics verified against the live exchange (2026-11-10) — VERIFIED

Live, unauthenticated reads of `api.elections.kalshi.com/trade-api/v2`:

| Series | Title | `strike_type` | Strike | Settlement source | Timer |
|---|---|---|---|---|---|
| `KXGOLD15M` | "Gold price up in next 15 mins?" | `greater_or_equal` | **RELATIVE** (== previous 15m close) | **Pyth GOLD** 1-min candle | 1 s |
| `KXGOLDH` | "Will the gold close price be above the strike…" | `greater` | **FIXED** (e.g. 4011.99) | **Pyth GOLD** 1-min candle | 60 s |

- `KXGOLD15M` ticker suffix is the close minute (`…1345-45` == 13:45).
- `expected_expiration_time` is ~5 min after close, but `latest_expiration_time`
  is a **full week** later (168 h) — dead capital, now a kill criterion.
- Tick structure is **not flat**: `price_ranges` = 0.001 below 0.10, 0.01 in
  0.10-0.90, 0.001 above 0.90.
- A settled sample confirms the relative mechanic: `KXGOLD15M-26NOV101330-30`
  had `floor_strike` 4018.22 (the 13:15 close) and `expiration_value` 4022.94
  (the 13:30 close) -> `yes`.

**Risk (Critical):** the settlement basis is **Pyth GOLD**, not CME `GC=F` and not
spot `XAUUSD`. Benchmarking the edge against a futures/spot feed measures **basis
risk**, not the traded asset. Any lead-lag study must treat `GC=F`/`DXY` as
*predictive* inputs only, never as the settlement reference.

## G2 — "Continuous downs" is NOT theta for the 15m contract — VERIFIED

- **file:line:** `src/btc_edge/gold/gold_quant.py` (`binary_theta`, `GoldMechanics.theta_applies`)
- **What was wrong:** the working hypothesis was that continuous downs are binary
  theta decay bleeding the price. For `KXGOLD15M` that is arithmetically
  impossible: the strike is the *previous close*, so the fair value is a
  martingale pinned at 0.50 for every tau and the analytic theta is **exactly 0**.
  Only the **fixed-strike** `KXGOLDH` digital has real time decay.
- **Failure mode:** deploying a theta-fade strategy on a contract with zero theta
  -> it trades underlying momentum while believing it harvests decay.
- **Severity:** High
- **Fix:** `binary_theta(..., relative=True)` returns 0.0; `GoldMechanics.theta_applies`
  is False for the relative contract; `decompose_theta_vs_serial` attributes any
  drift to serial correlation and says so in `decomposition_note`.
- **Test:** `test_binary_theta_is_zero_for_a_relative_contract`,
  `test_decomposition_attributes_relative_contract_drift_to_serial_not_theta`.

## G3 — Kill-criteria were INVERTED (a significant VR aborted the edge) — FIXED

- **file:line:** `src/btc_edge/gold/gold_quant.py` (`evaluate_gold_edge` breach block)
- **What was wrong:** the first draft treated `|variance-ratio z| > 2.58` as a kill.
  But the hypothesis *requires* serial correlation to exist -- `P(down|down) > 0.5`
  is the edge. The tool therefore aborted **exactly when an edge was present** and
  passed on pure noise. Caught by running the CLI on synthetic AR(1) paths.
- **Failure mode:** silently rejects every genuine opportunity; the symmetric
  reading would also wave a mean-reverting series through as tradeable.
- **Severity:** Critical
- **Fix:** `KILL_MIN_VR_Z = 1.96` is now a **minimum** (structure must exist), plus
  an explicit sign check -- a **negative** VR z aborts as
  `serial_correlation_wrong_sign` because mean reversion is the opposite trade.
  The runs test now only kills in the anti-persistent direction (`runs.z > 0`).
- **Tests:** `test_momentum_series_is_deployable_end_to_end`,
  `test_random_walk_aborts_because_there_is_no_structure`,
  `test_mean_reverting_series_aborts_on_wrong_sign`.

## G4 — Kalshi's documented fee != this repo's fee model in the tails — VERIFIED

- **file:line:** `src/btc_edge/gold/gold_quant.py` (`kalshi_fee_exact` vs `kalshi_fee_legacy`)
- **What was wrong:** every other lane uses `ceil(0.07*n*p*(1-p)*100)/100`
  (`backtest/fee_models.kalshi_taker_fee`). The documented model is
  `ceil_6dp(model_fee) + balance_rounding - rebate`. They agree at p~0.50 but the
  legacy model is **2x the real fee at p=0.055** (0.01 vs 0.005) -- the exact tail
  regime a Gold lane trades in.
- **Failure mode:** overstating cost on cheap contracts understates EV and can
  veto a real edge; understating it books phantom P&L.
- **Severity:** High
- **Fix:** `kalshi_fee_exact` implements the documented rounding (verified against
  the doc's worked example -> 0.005). Slippage is charged in the tick that
  actually applies (`gold_tick_for`), not a flat cent.
- **Tests:** `test_fee_exact_matches_the_documented_worked_example`,
  `test_fee_legacy_overstates_the_tail_and_agrees_in_the_body`,
  `test_gold_tick_regime_is_not_flat`.

## G5 — Hurst exponent was wrong on both counts — FIXED

- **file:line:** `src/btc_edge/gold/gold_quant.py` (`hurst_exponent`)
- **What was wrong:** (a) R/S was applied to **returns** instead of the **price
  path**, which returns ~0.5 for *any* input and can never detect a trend;
  (b) the R/S estimator is badly biased in the short-memory regime -- a *trending*
  AR(1) phi=+0.35 returned **0.380**, the wrong sign of signal.
- **Failure mode:** a broken Hurst silently reports "no edge" (or the inverse) and
  the guardrail never fires.
- **Severity:** High
- **Fix:** cumulate to the price path, then use the **variogram** estimator
  (`Var(x_{t+m} - x_t) ~ m^{2H}`). Verified: random walk 0.491, momentum 0.538,
  mean reversion 0.493. The docstring states the limitation explicitly: for any
  short-memory AR(1) process H -> 0.5 asymptotically, so **the variance ratio at
  the traded horizon is the load-bearing test and H is corroboration only**.
- **Test:** `test_hurst_is_unbiased_on_a_random_walk_and_directionally_correct`.

## G6 — SSRF: `urlopen` accepted a non-approved origin — FIXED

- **file:line:** `scripts/verify_gold_edge.py` (`_http_json`, formerly line 84)
- **What was wrong:** bandit B310 -- `urllib.request.urlopen` was called on a
  concatenated URL with no scheme/host validation, so a crafted path could steer
  the fetch at `file://` or an internal endpoint.
- **Failure mode:** local file read / SSRF from the audit tool.
- **Severity:** Medium
- **Fix:** the resolved URL must be `https` **and** pin the exact host
  (`api.elections.kalshi.com`) before `urlopen`. bandit is clean without a blanket
  suppression.
- **Test:** `test_http_json_refuses_non_approved_origins` (http downgrade,
  look-alike domain, `file://`).

## G7 — Shadow trainer surface — NEW (never trades)

- **file:line:** `src/btc_edge/gold/gold_shadow.py`
- Append-only JSONL ledger, last-write-wins, torn-tail tolerant; deterministic
  Platt recalibration (`fit_platt`, fixed iterations, no RNG); arm/disarm state;
  `gold:` Telegram callbacks with a pass-through for foreign payloads.
- **Hard invariant:** the module imports no executor, client or transport, so
  "train shadow every time" cannot place an order.
- **Typing fix:** `score()` now narrows `outcome: float | None` into a concrete
  `list[tuple[float, float]]` before arithmetic -- the previous inline
  comprehension left mypy unable to prove the operands were floats (the same
  shape that silently yields NaN scores). `mypy --strict` is now clean.
- **Tests:** 8 shadow tests incl.
  `test_shadow_ledger_is_last_write_wins_and_survives_a_corrupt_tail`,
  `test_shadow_button_payloads_fit_the_telegram_limit`.

## G8 — Statistical kill-criteria (the abort lines) — DOCUMENTED

Any single breach => do not deploy capital:

| # | Criterion | Threshold | Why |
|---|---|---|---|
| 1 | `n_obs` | < 200 | no statistic is meaningful below this |
| 2 | Variance ratio z | **< 1.96** | structure must exist; noise is not an edge |
| 3 | Variance ratio sign | **< 0** | mean reversion is the *opposite* trade |
| 4 | Runs test | z > 0 **and** p < 0.01 | anti-persistent (alternating) sequence |
| 5 | Hurst | > 0.65 or < 0.35 | outside the modelled regime |
| 6 | Net EV / contract | < 0.50 c | edge must survive fees + slippage |
| 7 | Fee + slippage drag | > 35 % of gross edge | cost dominates |
| 8 | Settlement delay | > 168 h | 7-day late-determination lockup |
| 9 | `hurst is None` | -- | fail closed, never assume |

## Verification — Section 1

- `pytest tests/test_verify_gold_edge.py` -> **45 passed** (all green)
- `pytest tests` (repo-wide) -> **exit 0**, no regressions
- `ruff check` (gold + script + tests) -> **All checks passed**
- `mypy --strict src/btc_edge/gold/` -> **Success: no issues found in 3 source files**
- `bandit -r` (gold + script) -> **0 issues** (B310 fixed, not suppressed)
- `pip-audit` -> only **`pip` 25.0.1** flagged (build tool, not a runtime dep);
  `btc-edge` itself is local-only and unauditable on PyPI

## Not verified (requires live/local data)

1. **Live settlement-price history** -- the CLI can pull it (`--source live`) but
   CI runs offline. Run locally: `python scripts/verify_gold_edge.py --source live`.
2. **`GC=F` / `XAUUSD` / `DXY` intraday history** -- no feed exists in this repo
   (no yfinance/stooq dependency). Supply a CSV: `--benchmark gc.csv`.
3. **Kalshi Gold fee *schedule* per series** -- assumed the standard 0.07 curve;
   the per-series fee field was not exposed by the public market payload.
4. **Real maker fill probability** -- `--maker` assumes a resting fill at the
   quoted price; no queue-position model is wired.

## G9 — LIVE empirical result on real KXGOLD15M settlements — ABORT

`python scripts/verify_gold_edge.py --source live --series KXGOLD15M` against the
public exchange API (199 real settled contracts, unauthenticated):

```
p_down_given_down : 0.5377      (the hypothesis, +3.77c raw edge vs a 0.50 market)
theta/hour        : 0.0         (proves G2: NO decay on the relative contract)
drift/hour        : -0.0000322
autocorr(1)       : 0.0458
hurst             : 0.5772
variance ratio q  : 1.2340  (z=+1.764, p=0.0777)
gross edge        : +0.0377 /contract
fee + slippage    :  0.0300 /contract  (79.5% of the gross edge)
NET EV            : +0.0077 /contract
VERDICT           : ABORT
  - insufficient_observations:199<200
  - no_serial_correlation:z=+1.76<1.96
  - fee_drag_too_high:79.5%>35.0%
```

**Interpretation for the operator:** the "continuous downs" pattern is **real but
not yet an edge**. The variance ratio is positive (momentum, the right direction)
but only significant at p=0.078, so it fails the 95% structure test. Even if it
held, **fees + one tick of slippage consume 79.5% of the gross 3.77c edge**, which
fails the drag ceiling. Conclusion: **do not deploy capital to `KXGOLD15M`** on
this evidence. The shadow lane is the correct way to accumulate the 200+ graded
observations needed to re-test, and it cannot place an order while doing so.

Note the sample is 199 -- one short of the floor. Re-running after the next
settlement is the cheapest way to clear criterion #1.

---

# Section 1 verification pass — Tasks A–G

Raw commands: `scripts/gold_audit_section1.py` (Tasks B/C/D/E) and
`scripts/gold_fee_math.py` (Task A). Both are re-runnable and offline-except-A/B.

## G10 — Task A: FEES — VERIFIED

Sources: `api.elections.kalshi.com` (unauthenticated) and the official Fee
Schedule PDF (`https://kalshi.com/docs/kalshi-fee-schedule.pdf`, "Last updated
and effective: July 7, 2026").

| claim | status | evidence |
| --- | --- | --- |
| fee_type is `quadratic`, fee_multiplier `1` | VERIFIED | `GET /series/KXGOLD15M` -> `fee_type='quadratic'`, `fee_multiplier=1` |
| no fee override for the series | VERIFIED | `GET /series/fee_changes?series_ticker=KXGOLD15M` -> `{"series_fee_change_arr":[]}` |
| market objects carry no fee fields | VERIFIED | `GET /markets?series_ticker=KXGOLD15M&limit=2` -> no `fee` key; 0/4386 settled markets have one |
| taker formula | VERIFIED | PDF: `fees = round up(M x 0.07 x C x P x (1-P))`, M default 1 |
| maker formula | VERIFIED | PDF: `fees = round up(M x 0.0175 x C x P x (1-P))`, M default **0** |
| KXGOLD15M has a maker fee | CONTRADICTED | absent from all 87 tickers in the non-standard table (none contain GOLD/XAU/DXY) -> maker M=0 -> **maker fee = $0** |

Exact taker fee (round-up to the cent), `scripts/gold_fee_math.py`:

| price | C=1 | C=10 | C=100 |
| --- | --- | --- | --- |
| 0.20 | $0.02 | $0.12 | $1.12 |
| 0.35 | $0.02 | $0.16 | $1.60 |
| 0.50 | $0.02 | $0.18 | $1.75 |

The C=100 column reproduces the published general table exactly
(0.20->1.12, 0.35->1.60, 0.50->1.75) and **1 contract at 50c = $0.02** confirms
the stated example. Breakeven (a $1 contract, so $1 of cost == 1 probability pt):

| price | taker breakeven | maker breakeven |
| --- | --- | --- |
| 0.20 | 0.2200 | 0.2000 |
| 0.35 | 0.3700 | 0.3500 |
| 0.50 | 0.5200 | 0.5000 |

## G11 — Task B: SETTLEMENT RECONCILIATION — VERIFIED

Kalshi's settlement URL names **`Metal.Index.1OZGOLD/USD`** (feed
`7fd2c87083dd...`), which is a *different* feed from `Metal.Index.GOLD/USD`
(`fa0f57505be6...`). Earlier probes used the wrong one.

No Pyth backfill was needed: Kalshi publishes `expiration_value` and
`floor_strike` on every settled market and the chain identity
`expiration_value(i) == floor_strike(i+1)` holds, so the outcome is reproducible
from Kalshi's own records:

```
rebuilt outcome == result : 4338/4338 = 100.0000%
up 2110 (48.6399%)  down 2212 (50.9912%)  tie 16 (0.3688%)
```

**CONTRADICTED:** the earlier "4341/4341" figure counted non-consecutive pairs.
The strict 900s-contiguous count is **4338**.

## G12 — Task C: DATA — VERIFIED

| session | n | ties | tie rate | P(up) excl. ties |
| --- | --- | --- | --- | --- |
| asia | 1365 | 4 | 0.29% | 0.4857 |
| london | 878 | 5 | 0.57% | 0.5029 |
| overlap | 768 | 3 | 0.39% | 0.4889 |
| ny | 934 | 1 | 0.11% | 0.4705 |
| late | 393 | 3 | 0.76% | 0.5051 |

Weekday counts: Sat 39, Sun 92, Mon 924, Tue 914, Wed 834, Thu 746, Fri 789.

**Kalshi does list weekend windows** (131 total). **All 16 ties resolved YES.**
Weekend tie rate **6.11%** (8/131) vs weekday **0.19%** (8/4207) — a **32x**
gap. A flat/stale weekend window therefore resolves YES mechanically, so a naive
"down" bet loses those with no signal.

## G13 — Task D: STATS — the 0.50 null replaced — NOT PROVEN

The N=199 sample's headline numbers do **not** survive at N=4338:

| gate | N=199 (earlier) | N=4338 (now) | status |
| --- | --- | --- | --- |
| P(down given down) | 0.5377 | **0.5122** | CONTRADICTED |
| variance ratio q=2 | 1.2340 (momentum) | **0.9556** (mean reversion) | CONTRADICTED |
| VR robust z* | +1.764 (p=0.078) | **-1.960** (p*=0.0500) | CONTRADICTED |

Full gate table at N=4338 (`scripts/gold_audit_section1.py`):

```
G1 Markov  P(D|D)=0.5122  P(D|U)=0.5116  diff=+0.0006
           table={DD:1133, DU:1079, UD:1079, UU:1030}  Fisher p=0.9757
G2 Runs    runs=2159 exp=2160.8 z=-0.055 p=0.9564
G3 VR(2)   VR=0.9556  z_hom=-2.068  z*=-1.960  p*=0.0500
G3 VR(4)   VR=0.9597  z_hom=-1.084  z*=-0.950  p*=0.3419
```

Holm over the four gates tried: `vr2_robust 0.0500 -> 0.2001`,
`vr4_robust 0.3419 -> 1.0000`, `runs 0.9564 -> 1.0000`,
`markov_DD_vs_DU 0.9757 -> 0.9757`. **Nothing survives correction.**

Power for the observed Markov effect 0.9498 — but the effect is 0.0006, so that
figure is vacuous. **Minimum detectable effect at this N is 0.0426 (4.26pp)**,
which is more than double the 2pp edge needed to clear a 52c breakeven.

Chronological 60/40 split:

```
FIT 60%  n=2602  P(D|D)=0.5119  P(D|U)=0.4957  fisher=0.4317  VR2=0.9707  z*=-0.957
OOS 40%  n=1736  P(D|D)=0.5121  P(D|U)=0.5364  fisher=0.3354  VR2=0.9365  z*=-1.890
```

The OOS **sign flips**: `P(D|U)=0.5364 > P(D|D)=0.5121`, so the held-out block
shows the opposite of the fit block. No continuation edge is confirmed OOS.

## G14 — Task E: PRICING — Bachelier digital (VERIFIED)

Realised sigma = 5.4315 USD per 15m bar. Driftless Bachelier fair value
`Phi(z)`, `z=(S-K)/(sigma*sqrt(tau))`:

```
      z=-1.0  z=-0.5  z=0.0   z=+0.5  z=+1.0
tau=15m  0.1587  0.3085  0.5000  0.6915  0.8413
tau=7.5m 0.0786  0.2398  0.5000  0.7602  0.9214
tau=1.5m 0.0008  0.0569  0.5000  0.9431  0.9992
```

ATM is **0.5000 at every tau** — this is a martingale, not a theta model. Only
the non-ATM rows converge as tau shrinks. Implemented as
`bachelier_z` / `bachelier_digital` / `bachelier_profile` / `realized_sigma`.

## G15 — Task F: EXECUTION — one VERIFIED, two UNVERIFIED

| claim | status | evidence |
| --- | --- | --- |
| the next window's market exists before its strike is set | VERIFIED | live `GET /markets?series_ticker=KXGOLD15M&limit=2` -> `status='initialized'`, `floor_strike=None`, `yes_bid=0.0`, `yes_ask=0.0` |
| ...therefore it is tradable *before* the strike is known | CONTRADICTED | with an empty `floor_strike` there is no strike to price against; the relative strike *is* the prior close, so tradability begins exactly when the window opens |
| adverse selection from shadow fills | UNVERIFIED | no shadow fill ledger populated yet |
| `GC=F` leads Pyth gold at 1s | UNVERIFIED | no 1s Pyth stream recorded in this repo; cannot measure cross-correlation |

## G16 — Task G: ENV — VERIFIED

`pip-audit --format json` against pip 25.0.1 reported **12 rows but only 6 unique
vulnerabilities** — each advisory appears twice with different `fix_versions`
(e.g. `25.3` and `26.2.0`), i.e. the OSV and PyPI feeds double-count.

| CVE | GHSA | PYSEC | fixed in |
| --- | --- | --- | --- |
| CVE-2025-8869 | GHSA-4xh5-x5gv-qwph | PYSEC-2026-1795 | 25.3 |
| CVE-2026-1703 | GHSA-6vgw-5pg2-w6jp | PYSEC-2026-1796 | 26.0 |
| CVE-2026-3219 | GHSA-58qw-9mgm-455v | PYSEC-2026-2875 | 26.1 |
| CVE-2026-6357 | GHSA-jp4c-xjxw-mgf9 | PYSEC-2026-2876 | 26.1 |
| CVE-2026-8643 | GHSA-wf93-45jw-7689 | PYSEC-2026-196 | 26.1.2 |
| CVE-2026-13346 | GHSA-qwm4-qh6w-59xr | PYSEC-2026-3721 | 26.2 |

All 130 packages scanned; **pip was the only affected package**. After
`pip install --upgrade pip` (25.0.1 -> **26.3**) a re-run reported
**"No known vulnerabilities found"** (0 rows).

## G17 — Code changes and one defect found

`gold_quant.py` now carries the **binary Markov kill criterion beside the
continuous VR gate** (the deliverable): `MarkovPersistence`, `binary_markov`,
`_fisher_exact_two_sided`, plus `bachelier_z` / `bachelier_digital` /
`bachelier_profile` / `realized_sigma`. `KillCriteria.markov_alpha` adds three
new breaches (`markov_uncomputable`, `markov_insignificant`,
`markov_no_continuation`, `markov_below_breakeven`), and the economic cutoff is
**derived per-call** from `breakeven = entry_price + fee_per_contract + slippage`
— never hard-coded. Exports grew to 39; 13 new tests bring the file to 58.

**Defect found and fixed while testing:** the first `binary_markov` draft claimed
to drop flat windows but `arr < threshold` silently scored a tie as "up",
inflating the U row. Now filtered with `arr[arr != down_threshold]` before the
state machine, and pinned by
`test_binary_markov_excludes_flat_windows_from_the_state_machine`.

## G18 — VERDICT on KXGOLD15M: NOT PROVEN (do not deploy)

| requirement | value | breakeven | outcome |
| --- | --- | --- | --- |
| taker edge at 50c, C=1 | observed 0.5122 | **0.5200** | −0.0078 → LOSS |
| taker edge at 50c, C=100 | observed 0.5122 | **0.5175** | −0.0053 → LOSS |
| maker edge at 50c | observed 0.5122 | **0.5000** | +0.0122 → not significant |
| OOS edge (40% held out) | 0.5121 vs 0.5364 | — | sign flips → no edge |
| achieved power | 0.9498 at a 0.0006 effect | — | vacuous |
| MDE at N=4338 | **4.26pp** | needs 2pp | underpowered |

**Verdict: "not proven"** — not "weak edge". The taker lane is *negative* at every
contract size; only the fee-free maker lane shows a positive point estimate, and
that +0.0122 is inside the noise band (Fisher p=0.976) and does not survive the
Holm correction. The OOS block reverses sign. With an MDE of 4.26pp against a 2pp
breakeven requirement, this sample cannot demonstrate the edge even if it exists.

**Stop here. Section 2 (config) not started.**
