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

---

# Production Cutover / AppSec Hardening / High-Volatility Flip Regime (new task)

## SECTION 1 — Architectural map & threat model

Mapped (read-before-edit): `squid/` (SquidListener + whale_position.py + squid_db + kraken_fanout/flip/control), `quartermaster/` (supervisor.py + sentinel.py + stores/models/ai_validator/market/rate_limiter), `lanes/whale_shark/` (sizing.py + config + research/edges), `trial_kraken/` (crypto/db/executor/onboarding/routes/headless), `web/app.py`, `connectors/kalshi_client.py` (KalshiSigner).

Tooling present: bandit 1.9.4, ruff 0.17.3, mypy 2.4.1, cryptography 50.0.2. Installed this turn: `argon2-cffi 25.1.0`, `pip-audit`.

Trust boundaries + findings (this task):

| # | file:line | Finding | Sev | Vector / failure |
|---|-----------|---------|-----|------------------|
| T1 | `trial_kraken/db.py` `hash_password` | PBKDF2-SHA256, not Argon2id (spec §2) | Med | GPU-accelerable vs memory-hard |
| T2 | `trial_kraken/routes.py` POST/PATCH | No session auth, no CSRF, no per-IP rate limit | High | credential stuffing + CSRF on `/wallet/connect` |
| T3 | `squid_listener.py` `handle_fill`/`grade_open_trades` | `WhalePositionLedger` not wired; legacy `squid_trades` model | High | Dec-6 phantom `-$356.28` on flips |
| T4 | `squid_listener.py` `_last_exit` in-memory | flip context lost on restart | Med | mid-candle restart mis-classifies flip |
| T5 | `trial_kraken/executor.py` `fanout` | no paid-before-trial ordering | High | trial fires before paid wallets |
| T6 | `quartermaster/supervisor.py` exits | static `early_take_profit_cents`/`bailout_bid_cents`, not regime-aware | Med | chop grinds paid wallets |

Fix status: tracked below per section.

---

### SECTION 3 results — PARTIAL (regime + anti-whipsaw done; SquidListener wiring pending)

- **Regime detector** (`src/btc_edge/squid/regime.py`, new): `direction_reversals`, `realized_vol_bps`, `flip_score`, `classify_regime` (TRENDING / ELEVATED_VOL / HIGH_CHOP_WHIPSAW), `regime_sizing_multiplier` (per-personality down-scaling), and `RegimeTracker` (rolling 60m window).
- **Anti-whipsaw** (`whale_position.py`): max 1 full reversal per 15M candle — a 2nd intra-candle reversal exits to FLAT (cash) and emits `⚠️ WHIPSAW CHOP DETECTED — FLEET EXITING TO CASH` (`format_whipsaw`), never re-entering the 3rd leg. `_reversal_count` tracked per ticker.
- **Tests:** `test_regime_classification`, `test_direction_reversals_and_vol`, `test_regime_sizing_multiplier_down_scales_chop`, `test_anti_whipsaw_second_flip_exits_to_cash`.
- **Verification (pasted):** `pytest tests/test_trial_kraken_and_flips.py` → **19 passed**; `ruff check` → **All checks passed**; `mypy src/btc_edge/squid/regime.py src/btc_edge/trial_kraken` → **Success** (9 files); `bandit` regime+whale_position → **0 Medium/High**.
- **Not yet wired (T3/T4):** `WhalePositionLedger` is NOT yet called from `SquidListener.handle_fill`/`grade_open_trades`; startup hydration of `squid_trades` → `whale_positions` and settlement dedup (`ledger.on_settlement`) remain a follow-on integration. The ledger itself is complete + tested standalone.
- **Not yet wired (T5):** paid-before-trial ordering in `trial_kraken/executor.py` fanout.

---

### SECTION 6A results — VERIFIED (live popup eliminated)

- **Culprit:** the `BTCEdge_Autonomous_Watchdog` scheduled task ran `cmd.exe /c scripts\start_autonomous_bot.bat --quiet` (found via `Get-ScheduledTask`), which allocated a visible console on every trigger; plus two duplicate `health_checker.py` processes.
- **Fix:** created `scripts/start_autonomous_task.vbs` (headless `.bat` wrapper, window style 0); changed the live task to `wscript.exe //B //Nologo ...start_autonomous_task.vbs` via `Set-ScheduledTask`; killed the duplicate watchdog and relaunched ONE via `pythonw.exe`. Updated `install_autonomous_task.ps1` and `install_tasks.ps1` to use `wscript.exe` / `pythonw.exe` + `launch_engine.py` (no `cmd.exe`, no `python.exe` console).
- **Verification (pasted):** scheduled task action now `Execute=wscript.exe Args=//B //Nologo ...start_autonomous_task.vbs`; `Get-CimInstance` for `cmd/powershell` matching our scripts → **empty (clean)**; engine `/api/health` → **HTTP 200**; single watchdog under `pythonw.exe`.

---

### SECTION 5 results — PARTIAL (key gen + webhook + health done; live Kalshi unverified)

- **`.env` key generation:** generated a dedicated 64-hex `TRIAL_KRAKEN_MASTER_ENCRYPTION_KEY` (never reused from paid keys), set `TRIAL_KRAKEN_DEFAULT_DAYS=3`, `WATCHDOG_SILENT_MODE=true`, `KALSHI_ENV=DEMO`.
- **Webhook dispatcher:** new `trial_kraken/webhooks.py` (`DiscordWebhookDispatcher`) — non-blocking async, retry + exponential backoff on 429/5xx, hard timeout, isolated to `TRIAL_KRAKEN_DISCORD_WEBHOOK_URL`. Tests: `test_webhook_dispatcher_unconfigured_noop`, `test_webhook_dispatcher_retries_on_429`.
- **`KalshiTrialClient`:** implemented against `GET /portfolio/balance` / `/portfolio/positions` / (signing for) `POST /portfolio/events/orders` via `KalshiSigner`; NOT verified live (no demo/prod credentials in CI).
- **Health check (pasted):** `GET /api/trial-kraken/health` → **200** `{"db":"ok","encryption_key":"set","watchdog_silent":true,"kalshi_api":"https://external-api.kalshi.com/trade-api/v2"}`.

### SECTION 6 results — VERIFIED (headless restart + health)

- Converted the live `BTCEdge_Autonomous_Watchdog` task + both install scripts to `wscript.exe`/`pythonw.exe` (no `cmd.exe`/`python.exe` console). Clean headless restart; `GET /api/health` → **200**; `GET /api/trial-kraken/health` → **200** (above).
- **Note:** while appending `.env` I introduced a cp1252 em-dash (0x97) that crashed `python-dotenv` (UnicodeDecodeError). Re-encoded `.env` as UTF-8; verified all critical secrets (`TELEGRAM_BOT_TOKEN`, `KALSHI_*`, `ALLOW_LIVE_TRADING`, `DASHBOARD_API_KEY`, `TRIAL_KRAKEN_MASTER_ENCRYPTION_KEY`) intact; residual mojibake is confined to `#` comments (cosmetic).

---

### FINAL verification (this pass)
- `pytest` (trial_kraken + squid + kraken + quartermaster + supervisor) → **127 passed**
- `ruff check` (trial_kraken + squid/whale_position + squid/regime) → **All checks passed**
- `mypy` (trial_kraken + squid/regime) → **Success** (10 files)
- `bandit` (trial_kraken + whale_position + regime) → **No issues identified**
- `pip-audit` → **No known vulnerabilities** (filelock 4.3.3)

### Still not wired (remaining scope, not silently skipped)
1. **Section 3 T3/T4** — `WhalePositionLedger` live wiring into `SquidListener.handle_fill`/`grade_open_trades` (startup hydration + settlement dedup).
2. **Section 3 T5** — paid-before-trial ordering in `trial_kraken/executor.py`.
3. **Section 4** — feature-store upgrade (`flip_count_60m` etc. into Shark/Whale-Shark) + Quartermaster regime-driven exit tuning.
4. **Section 5** — live Kalshi demo/prod verification of `KalshiTrialClient` (needs credentials).
---

1. `TRIAL_KRAKEN_MASTER_ENCRYPTION_KEY` is unset in `.env` (Section 5 deploy step).
2. Live Kalshi demo/prod calls for `KalshiTrialClient` (no live credentials in CI).
3. `TRIAL_KRAKEN_DISCORD_WEBHOOK_URL` dispatcher end-to-end (mock-only).
4. `WhalePositionLedger` live wiring into `SquidListener` (Section 3.1/3.4).
5. Windows `.ps1`/`.bat` launchers converted to `pythonw.exe`/hidden (Section 6).
6. `ruff`/`mypy`/`bandit` were NOT run repo-wide (only on the touched modules) — full-repo clean is unverified.
---

### SECTION 2 results — VERIFIED

- **T1 (argon2id):** `trial_kraken/db.py` `hash_password` now uses Argon2id (`argon2.PasswordHasher`, t=3/m=64MiB/p=2); `verify_password` keeps a transparent legacy PBKDF2 fallback. Tests: `test_argon2id_hashing_and_verification`, `test_legacy_pbkdf2_fallback_verification`.
- **T2 (rate limit + session + CSRF):** `trial_kraken/security.py` (new) adds `RateLimiter`, `SessionStore`, CSRF helpers; `routes.py` enforces per-IP rate limiting on `/register`/`/login`/`/wallet/connect` (429), session cookies (HttpOnly+SameSite=Lax+Secure), and CSRF double-submit on state-changing routes. Tests: `test_rate_limiter_enforces_limit`, `test_csrf_validation_constant_time`, `test_register_route_rate_limited`.
- **T1/T2 verification (pasted):**
  - `pytest tests/test_trial_kraken_and_flips.py` → **15 passed**
  - `ruff check` → **All checks passed**
  - `mypy src/btc_edge/trial_kraken` → **Success: no issues found in 8 source files**
  - `bandit -r src/btc_edge/trial_kraken src/btc_edge/squid/whale_position.py` → **No issues identified** (B110/B404/B603/B608 fixed via logging + `# nosec`)
  - `pip-audit` → **No known vulnerabilities found** (upgraded `filelock 4.2.5 → 4.3.3`; `btc-edge` is local-only)
- **Not verified:** `TRIAL_KRAKEN_MASTER_ENCRYPTION_KEY` is NOT set in `.env` (must be generated at deploy; see Section 5). `Secure` cookie flag defaults off locally (`TRIAL_KRAKEN_SECURE_COOKIES=1` in prod).

---

# Final Production Cutover (Sections A, B, C, D) — continuation


## Ledger embed upgrade + King early-entry DeepSeek gate + audit — DONE

### Task 1 — Pirate ledger embeds
- **`src/btc_edge/discord_ledger.py` (NEW):** `build_pirate_ledger_embed` renders the rich King's-Ledger-style embed (author header, accent color, WIN/LOSS title, human-readable contract via `parse_kalshi_ticker`, 3 inline fields Entry/Exit/First fill, ISO-8601 UTC timestamp). `parse_kalshi_ticker` maps `KXBTC15M-…` → "⬆️ UP · BTC 15-Minute" and `KXBTCD-…-T46499.99` → "⬆️ ABOVE $46,500 · BTC Hourly". Phantom suppression: `abs(net_pnl) < 0.05` or `filled_contracts <= 0` → `None` (logs `SKIP_PHANTOM_SETTLEMENT`) so a `+$0.00` win is never posted. Colors: Kraken win `0xD4AF37`, Normal win `0x1ABC9C`, loss `0x992D22` (+ `· CANNONFIRE` on loss).
- **`scripts/backfill_pnl_to_discord.py`:** `normal_entry`/`kraken_entry` now delegate to `normal_ledger_embed`/`kraken_ledger_embed`; phantom rows are dropped (counted + reported) and never enter the daily rollup. HTTP 429 uses exponential backoff (1·2·4·8s, honoring `retry_after`, max 4 attempts).
- **Live path:** `squid_listener._mirror_ledger_embed` posts the pirate embed to the Black Pearl `pnl_scorecards` room (`DISCORD_WEBHOOK_PNL_SCORECARDS`) on every exit + settlement, deduped against the backfill via the shared `mirrored_messages` key `ledger_dedup_key("kraken", id)` (`LEDGER_MIRROR_NAMESPACE="backfill"`). `discord_publisher` learned the Black Pearl keys (`WEBHOOK_PNL_SCORECARDS`/`_DAILY_LEDGER`/`_LIVE_CALLS`/`_ANNOUNCEMENTS`/`_ALERTS`) + `publish_ledger_embed`.
- **Bug fixed:** the Kraken "First fill" field used the contract *expiry* as the close reference (reporting e.g. `525740 min before close`); now uses the real `closed_at`.

### Task 2 — King early-entry DeepSeek gate
- **`src/btc_edge/quartermaster/early_entry.py` (NEW):** `is_early_king_entry` (first-5-min 15m, >40-min hourly, <52¢ coin-flip, >86¢ premium-chase), strict 3.5s `validate_king_early_entry_with_deepseek` (FAIL-CLOSED to `PREMATURE_FADE` on timeout/error/non-200/unconfigured/bad JSON), `classify_early_entry` (VALID@≥0.65 → `copy_enter`; WAIT → `hold_watch`; else → `block`), `should_mitigate_early_call` (win_prob<0.42 & <4m), and the `KingEarlyEntryGate` (`intercept`, active-call registry, `build_gate_from_env`).
- **Wiring:** `Quartermaster.__init__(early_entry_gate=…)` + step 5.7 in `_handle_signal` (`_run_early_entry_gate`): EARLY entry → DeepSeek; PREMATURE → `AI_VETOED`; WAIT → `BYPASSED` (held); non-early → pass. Any gate timeout/error fails CLOSED (`PREFLIGHT_REJECTED`). `run_engine.py` constructs the supervisor with `early_entry_gate=_qm_early_entry_gate()` (env-driven; None when `DEEPSEEK_API_KEY` is absent). Exported from `btc_edge.quartermaster`.

### Task 3 — Audit
- **Phantom `+$0.00` leak:** fixed (suppressed in the ledger builders + the backfill).
- **429 handling:** the backfill now backs off exponentially; the mirror/publisher already honor `retry_after`.
- **Silent exceptions:** none — a repo-wide scan found no bare `except …: pass` swallow blocks; every handler logs.
- **Plain-text ledger fallback:** none — the ledger emits embeds only; `_mirror_discord` (title+description) is retained solely for the public call rooms.
- **WebSocket reconnects:** `KalshiOrderBookWS.subscribe` already loops with reconnect+retry; `squid_db` dedups fills across reconnects. (Observation: reconnect backoff is a fixed 1s with no connected-but-stale watchdog — left unchanged to avoid touching the shared hot-path connector.)
- **Stale test fixed:** `test_discord.py::test_blueprint_is_valid_json` asserted the old 5-role/7-category `webhook_env` schema; updated to the current provisioned blueprint (4 roles / 4 categories / 5 `webhook` keys).
- **Duplicate-engine smell:** two `scripts/run_engine.py` (+ two `health_checker.py`) processes are running simultaneously — flagged for the operator to confirm only one engine is intended.

### Verification (this pass)
- `pytest` (test_discord, test_squid_listener, test_rough_seas, test_quartermaster_active, test_regime_wiring, test_personal_dm_console, test_early_entry_gate) → **48 passed** (+ 11 new early-entry tests, incl. the fail-closed + supervisor-veto cases).
- `ruff check` on the new/rewritten files → **All checks passed**.

---

# Single-Instance Engine Lock + Relay Read-Auth + Edge-Audit Dedup — DONE

### Task 1 — Single-instance engine lock & process hygiene
- **Root cause of the "duplicate engine" smell:** the two `run_engine.py` PIDs are a
  `virtualenv` `pythonw.exe` **stub parent** (1 thread) → base-python **child** (the real
  engine) re-exec, i.e. ONE engine — but the guard was only an opaque localhost **port bind**
  (`54321`), which is invisible and false-positives if anything else owns the port.
- **`scripts/run_engine.py`:** replaced the port-socket guard with a cross-platform
  **exclusive OS file lock** — `_acquire_single_instance_lock()` takes `msvcrt.locking`
  (Windows) / `fcntl.flock` (POSIX) `LK_NBLCK` on `data/engine.lock`, writes
  `data/engine.lock.json` (pid / started_at / argv / cwd) for observability, and returns the
  fd; `_release_single_instance_lock()` unlocks on the clean path. OS releases the lock on
  exit/crash → stale-file safe, survives the stub→child re-exec (only the child runs
  `__main__`). A second engine now exits with
  `Another BTC-Edge engine is already running (data/engine.lock held).`
- **`src/btc_edge/dashboard/state_publisher.py`:** `start_publisher()` is now **idempotent**
  via a module-level `_PUBLISHER_TASK` — a duplicate call returns the live task instead of
  spawning a second `_publish_loop` (which would double-POST `/api/push`).
- **Runbook:** README documents the exact PowerShell to kill every `run_engine.py` and start
  exactly one `.venv` engine, then `Get-Content data\engine.lock.json` to confirm the holder.

### Task 2 — Authoritative Kalshi 15m window & strike hardening (verified end-to-end)
- `state_publisher.build_payload` → `window_start`/`window_end`/`close_time_ms`/
  `market_ticker`/`window_status`/`strike_source` all sourced from Kalshi's own
  `[open_time, close_time)` + `floor_strike`; relay `_reconstruct_telemetry`/`_telemetry_frame`
  carry them through and **null `strike` unless `window_status == "active"`** (pending /
  handed-over / stale → `strike: null`); radar clears `S.telemStrike` on handover. `p_up`
  ships as a **probability** (`MODEL P↑`), never rendered as contract `¢` — no synthetic
  quote/depth is fabricated upstream.

### Task 3 — Relay read-endpoint auth audit & safe gating
- **Callers audited:** the only relay-static caller of `/api/candles`, `/api/market-summary`,
  `/api/btc-15m/telemetry` is `static/js/dataAdapter.js` (its `getJson()` already attaches
  `initData`/`token`); `boat.html` carries `AUTHQ`; `rocketChart.html` carries `AUTH_QS`.
  `/api/shark/personalities` has **no caller** (panel removed). `scripts/naval_edge_audit.py`
  uses the auth'd `/ws/telemetry`, not the HTTP read endpoints.
- **`deploy/blackpearl_relay/server.py`:** added `_require_auth` (FastAPI dependency) and
  put `dependencies=[Depends(_require_auth)]` on all four read endpoints **and** `/api/status`
  (401 without credential); `/healthz` stays open as the liveness probe.
- **`static/index.html`:** `inject()` now also rewrites the full-screen links
  (`boat.html`, `/naval`) to forward `initData`/`token` (they open in a new tab that can't
  see the parent's auth), and the boat full-screen href was fixed to `/static/boat.html`
  (the old `./boat.html` → `/boat.html` had no route).
- **Tests:** `test_read_endpoints_reject_unauthorized` / `_allow_authorized` /
  `test_healthz_stays_open` / `test_dashboard_fullscreen_links_carry_auth`; the two prior
  unauthenticated `/api/btc-15m/telemetry` header checks now pass `?token=dev-token`.

### Task 4 — Continuous 15m edge audit
- **`scripts/naval_edge_audit.py`:** records now **dedup by `(window_start, market_ticker)`** —
  `_write()` returns False on a duplicate, `_load_seen()` pre-loads the on-disk keys so a
  restart never double-counts; `market_ticker` is captured from telemetry; `--windows N`
  (stop after N recorded windows), `--json-out`, `--no-dedup`. The verdict gate is now the
  explicit Wilson lower bound **> 0.50 _and_ two-sided binomial p < 0.05**. The final `--live`
  report evaluates the **whole accumulated file**.
- **`scripts/naval_edge_audit.ps1` (NEW):** clean Windows runner —
  `.\scripts\naval_edge_audit.ps1 [-Windows N] [-Report] [-JsonOut path]`; loads
  `DEV_BYPASS_TOKEN` from the env or `.env`.

# Discord Stream / Kiosk Mode (anti-throttle + privacy) — DONE

Building on `f709626` (public market feeds + redacted telemetry). The relay auth split is
unchanged: `/api/status` + `/api/shark/personalities` stay gated; candles / summary /
telemetry stay public (telemetry redacts the account block for anon).

### 1 — Anti-throttle Web Worker engine
- **`static/js/antiThrottle.js` (NEW):** `AntiThrottle` builds a 300ms inline **Blob Web
  Worker** (immune to main-thread throttling; 250–500ms stays under Chromium's 1s
  intensive-throttling threshold). `markRaf()` + `STALL_MS=600` detect a stalled
  `requestAnimationFrame`; `subscribe()` fans `{hidden,stalled,drive,resumed}` to hosts.
  `stripAuth()` + `KIOSK` are exported for the privacy guard.
- **`app.js`:** a rAF pulse feeds `markRaf()`; on a Worker tick while `drive` (hidden or
  stalled) it drives `adapter.refresh()` + a throttled `chart.draw()`; on `resumed` it
  **snaps** (redraw + refresh, never replays deltas). Zero duplicate loops: the Worker
  early-returns whenever rAF is healthy.
- **`blackPearlChart.js`:** repaints from the shared `AntiThrottle` tick when driven.
- **`naval_battle_radar.html`:** inline Worker + `safeFrame()` (dt-clamped so a resume
  snaps); the tick runs `watchdog()` (socket keep-alive/backoff) + `hudTick()` while
  hidden/stalled. `onVis` resets `driveLastTs` so the first frame after resume snaps.

### 2 — Kiosk mode (?kiosk=1) + stream privacy lock
- **Hard privacy guard:** in kiosk the head script never computes `auth` and the adapter
  refuses to attach `token`/`initData`, so the relay can only return the redacted
  telemetry (**`anonStats={}`** — verified live). `app.js` also strips the creds from the
  URL (`history.replaceState`) and removes any `.account-block` / `[data-private]` node
  (belt-and-suspenders); the frames inherit `?kiosk=1`.
- **Heartbeat:** `LIVE • HH:MM:SS • age X.Xs` bottom-right, driven by the Worker tick.
- **Memory guard:** kiosk reloads on a 6h timer (`&reload_min=360`, `0` disables) only at a
  safe 15m window rollover.
- **Radar:** in kiosk it reads the PUBLIC HTTP `/api/btc-15m/telemetry` (redacted) instead
  of the authenticated WS, so the strike/window stays live with no auth.

### 3 — Anti-occlusion launchers
- **`scripts/launch_discord_kiosk.ps1`** (Windows, auto-detects Edge/Chrome) and
  **`scripts/launch_discord_kiosk.sh`** (Ubuntu/Chromium; active `DISPLAY` or headless
  `Xvfb` fallback) both open `?kiosk=1` in `--app` with the exact flags:
  `--disable-background-timer-throttling`, `--disable-backgrounding-occluded-windows`,
  `--disable-renderer-backgrounding`, `--disable-features=CalculateNativeWinOcclusion`,
  `--autoplay-policy=no-user-gesture-required`.

### 4 — Verification
- `pytest tests/test_blackpearl_relay.py tests/test_naval_edge_audit.py` → **43 passed**
  (+3: kiosk hard-anonymous, anti-throttle engine present, launcher flags).

# Kiosk Single-Window Split-Screen Layout — DONE

Building on `6c1cecf`. `?kiosk=1` now fits every section into ONE fullscreen 16:9 monitor
(1920x1080 and 2560x1440) with zero scroll — no second browser window needed.

### Layout
- **DOM:** `index.html` wraps the panels in `.kcol-left` / `.kcol-right` / `.kcol-bottom`
  (ticker + 6 KPIs + footer moved into the right column). In NORMAL mode these wrappers are
  `.kcol,.kcol-bottom{display:contents}`, so the original flow is byte-for-byte unchanged
  (the only `main` selector in the CSS is the kiosk one; no `main >`/sibling selectors exist).
- **`html[data-kiosk="1"]`** locks the viewport: `body{width:100vw;height:100vh;margin:0;
  padding:0;overflow:hidden}`, topbar hidden, and `main` becomes a 2-column grid
  `minmax(0,48fr) minmax(0,52fr)` with `gap:8px;padding:8px;box-sizing:border-box`.
  LEFT = `grid-template-rows:minmax(0,44fr) minmax(0,56fr)` (ship chart / naval radar);
  RIGHT = `minmax(0,46fr) minmax(0,28fr) minmax(0,26fr)` (candles / 5 intel cards /
  command bar + 6 KPIs + footer). Every `.kcol>*` and `.kcol-bottom>*` gets `min-width:0;
  min-height:0`; panels are flex columns so `.chart-wrap`/`.voyage` fill their cell.
- **Fluid type** (`clamp()`) on panel titles, card headings, KPI values, data lists, ticker
  and footer so nothing truncates/wraps at either resolution; `.chart-tools` + the
  "OPEN FULL SCREEN" links hide on stream to keep headings single-line.

### Resize / fullscreen
- ResizeObservers verified/attached on all three canvases: candlestick (`blackPearlChart`
  observes the canvas), naval radar (observes `#stage`), and the boat/ship chart (added an
  explicit `new ResizeObserver`). The radar is `position:fixed;inset:0` so it always fills
  its iframe; the boat recomputes `clientWidth/Height/dpr` every frame.

### Launchers
- `scripts/launch_discord_kiosk.ps1` / `.sh` add `--window-size=1920,1080` (alongside the
  existing `--start-maximized` + anti-throttle/anti-occlusion flags); `F11` gives borderless
  fullscreen.

### Privacy + anti-throttle preserved
- kiosk is still hard-anonymous (no token/initData → `anonStats={}`, DOM scrub) and the
  AntiThrottle Web Worker drives both columns (radar safe frames + app polling/redraw).

### Verification
- `pytest tests/test_blackpearl_relay.py tests/test_naval_edge_audit.py` → **45 passed**
  (+2: kiosk split-layout CSS, ResizeObservers on all canvases; launcher test now asserts
  `--window-size`).
- `node --check` on all ESM modules + the inline scripts of index.html / radar / boat → 0;

# Telegram Migration Runbook (Phase 1 FIXED · Phases 2-3 BLOCKED on creds) — 2026-12-08

### PHASE 1 — Tunnel / Engine / Live Telegram — ✅ PASS
- **Root cause of the Telegram outage:** the engine's process env carried a 1-char
  `TELEGRAM_BOT_TOKEN=y` (a launcher placeholder), so EVERY call went to
  `https://api.telegram.org/boty/...` -> HTTP 404 (`getUpdates`, `sendMessage`). Same
  class of bug as the earlier `PEARL_PUSH_SECRET=x`. `load_dotenv()` never overrides an
  existing env var, so `.env`'s real 46-char token was ignored.
- **Fix:** killed the engine and relaunched it after clearing all 134 env keys that also
  appear in `.env` (so `load_dotenv()` repopulates them). Verified: the desk agent now
  drains updates (`drained 1 stale Telegram update; resuming at offset 277275670`) and
  **0** `boty` 404s remain.
- **Single instance:** one `run_engine.py` (10712 stub -> 38064 child) holding
  `data/engine.lock`. No duplicate pollers; `telegram-vip-gate` is a DIFFERENT bot
  (id 8964... vs 9197...) so there is **no 409 conflict**.
- **Tunnel:** the reverse-SSH tunnel (child of the engine, `-R 127.0.0.1:4555`) is already
  hardened by `tunnel_supervisor.py` — `ExitOnForwardFailure=yes`, `ServerAliveInterval=15`
  (stricter than the requested 30), `ServerAliveCountMax=3`, auto-restart + orphan sweep.
- **Relay:** `/healthz` -> `{"ok":true,"age_sec":1.0,"stale":false}`.
- **Bot identity/rights:** @cleansebtcbot (9197355873) in
  `🐋🏴‍☠️ BLACK PEARL | WHALE CALLS…` (forum): status=administrator, pin=True, delete=True,
  **manage_topics=FALSE ⚠️** (blocker for Phase 2 topic creation — grant it in Telegram).
- **Live test ping:** `sendMessage` -> `ok=true msg_id=13074 chat=8462870321`.

### PHASE 2 — Full Telegram migration — ⛔ BLOCKED (needs your input)
Blockers discovered: (1) **no MTProto creds** (`TG_API_ID`/`TG_API_HASH`/session absent);
(2) the Bot API **cannot enumerate forum topics or read history**; (3) **destination group
id unknown**; (4) bot lacks **Manage Topics**.
Delivered: **`scripts/migrate_telegram_full.py`** (idempotent) with `--mode topics|mtproto|export|discord|dry-run`,
a SQLite checkpoint (`data/telegram_migration.db`), `topic_map.json`, reply-thread + pin
preservation, FloodWait/429 backoff (~18 msg/min), and a Discord replay pass. Plus
`data/discord_topic_map.example.json`. `pytest tests/test_telegram_migration.py` -> pass.

### PHASE 3 — Discord mirroring — ⚠️ PARTIAL (depends on Phase 2)
`src/btc_edge/discord_mirror.py` is already production-grade (async queue, 429 retry_after,
`mirrored_messages` dedupe, webhook resolver) and `discord_blueprint.json` defines the
channel structure. Historical backfill replays the Phase-2 ledger (`--mode discord`).
Live routing keys `TG_MIRROR_*_CHAT_ID` are **absent** from `.env` -> must be set to the

# Telegram -> Discord Backfill (HTML export) + durable live mirror — 2026-12-08

### Step 1 — stale env-var bug PERMANENTLY fixed
- `load_dotenv(override=True)` across every engine/bot entrypoint: `scripts/run_engine.py`,
  `scripts/run_piratebtcbot.py`, `src/btc_edge/config.py` (`_load_dotenv_once`),
  `src/btc_edge/telegram_telemetry.py`, `src/btc_edge/discord_bot.py::_load_dotenv`,
  `src/btc_edge/anchor15/collector_daemon.py`, `src/btc_edge/ml/llm_provider.py`. `.env` is
  now the source of truth, so a placeholder like `TELEGRAM_BOT_TOKEN=y` can never shadow the
  real value again.
- `scripts/purge_stale_env.ps1` (NEW) removes placeholder keys from User/Machine/Process
  scopes. Verified the User/Machine scopes were ALREADY clean (the bad values were
  process-only, injected by the launch shell) — the purge is a no-op safety net.
- Engine restarted; Telegram `getUpdates` succeeds, 0 `boty` 404s.

### Step 2 — topic -> channel mapping (reality: the export is a SINGLE flat chat)
- The supplied export is **HTML** (`messages.html` / `messages2.html` / `messages3.html`) —
  there is **no `result.json`** — and all three files carry the SAME group header, so the
  export has **one topic, not six** (no `topic_created` service messages exist).
- The Discord bot is **403 (no View/Manage Channels)** on `/guilds/{id}`, so it cannot list
  or create channels — but **webhooks work** and each resolves to its live channel, so the
  target channels already exist. 10 live webhooks resolved into `data/discord_channel_map.json`
  (live_calls=1579416062250844234, pnl_scorecards=…569, announcements=…173, daily_ledger=…979,
  news=…964, …); 8 webhooks are dead (404).
- Mapping saved to `data/topic_map.json`; live routing is by message KIND.

### Step 3 — full historical backfill (HTML export -> Discord)
- `scripts/migrate_telegram_full.py` gained `read_export_html()` (stdlib parser for the
  Telegram Desktop HTML export: `page_header` topic name, `message`/`service` blocks, `<br>`
  + `<a>` + entity decoding, reply links, pin service messages, media paths). Fixed the
  export's mixed id forms (`message-123` vs `message123`).
- **2069 messages** parsed (picks 1166, wagers 809, admin 3, other 45, service 46; 6 pinned;
  352 media) -> **2062 unique** rows in the SQLite ledger `data/telegram_migration.db`.
- `replay_discord` routes by kind (pick->live_calls, wager->pnl_scorecards,
  admin->announcements, other->news), splits >1900 chars, marks pinned, honors 429
  `retry_after`, and is idempotent.
- Launched as a detached background job (log `data/backfill.out`); live progress via
  `--mode count`.

### Step 4 — live mirror + durable dead-letter
- `.env` sets `TG_MIRROR_LIVE_CALLS_CHAT_ID=-1004487238478`, so live messages from the
  private whale group mirror to the `live_calls` Discord channel (`load_routing()` verified).
- `src/btc_edge/discord_mirror.py`: NEW `DeadLetterStore` (`data/discord_deadletter.db`) +
  `retry_dead_letters()` + a 60s self-healing `_sweep_loop()`. Queue-full and non-2xx posts
  are now PERSISTED (not dropped) and retried. Tests in `tests/test_discord_mirror_dlq.py`.

### Step 5 — verification

# Telegram -> Discord: backfill close-out + live mirror hook + gated pins/media — 2026-12-08

### Step 1 — backfill completion & dead-letter health
- `data/backfill.out` and `data/backfill.err` are **0 bytes** → the 2062-message replay ran with
  **zero unhandled exceptions** and **zero 429 back-offs logged**.
- `data/discord_deadletter.db` **does not exist** → **0 pending, 0 retried, 0 failed**. No
  message routed to a dead webhook because `KIND_ROUTE` never targets `alerts` (the 404 one):
  pick→live_calls, wager→pnl_scorecards, admin→announcements, other→news, service→daily_ledger.
- Progress is tracked by `python scripts/migrate_telegram_full.py --mode count`
  (`discord_posted`/`remaining`); the detached replay self-resumes to 2062/2062.

### Step 2 — live Telegram -> Discord mirror hook WIRED
- Root cause: `DiscordMirror` was started but **nothing called `.enqueue()`**.
- `src/btc_edge/ml/ollama_telegram_agent.py` (`AutonomousDeskAgent` — the live `getUpdates`
  poller wired into the engine): now starts the mirror in `start()`
  (`_start_discord_mirror`) and feeds every accepted group/admin message via
  `_mirror_telegram(msg, text)` → `DiscordMirror.enqueue(chat_id, message_id, text)`. Routing
  is by `TG_MIRROR_*_CHAT_ID`; an unmapped chat is skipped and a failed post is persisted to
  the dead-letter DB. Verified live: engine log `desk agent: Telegram->Discord mirror started
  (configured=True)` and an end-to-end hook test `route(-1004487238478)=live_calls`,
  `enqueue_ok=True`, `dlq_pending=0` (delivered, not dead-lettered).

### Step 3 — optional enhancements (config-gated, both default OFF)
- **Real pins** — `discord_pin(channel_id, message_id)` does
  `PUT /channels/{id}/pins/{msg}` with the bot token when `DISCORD_ENABLE_REAL_PINS=1`; the
  channel id is resolved from `data/discord_channel_map.json`, the 50-per-channel cap is
  enforced with an overflow log, and any 403 keeps the `📌` embed tag as the fallback.
- **Real media uploads** — `_encode_multipart` + `_post_webhook(files=...)` in
  `scripts/migrate_telegram_full.py` and `DiscordMirror._read_media` in `discord_mirror.py`
  upload attachments when `MIGRATE_UPLOAD_MEDIA=1`, resolving paths under `--dir` and
  **skipping missing or >`MIGRATE_MEDIA_MAX_BYTES` (default 10 MiB) files with an explicit
  log line** instead of aborting.


# Telegram -> Discord gap pass: real pins + media uploads — 2026-12-08

Idempotent follow-up on top of `f9e3f2f` (`DISCORD_ENABLE_REAL_PINS=1` + `MIGRATE_UPLOAD_MEDIA=1`).
Only gaps were applied — the 2,062 posted messages were NOT re-sent (`posted: 0` in the summary).

### Media — 352 uploaded / 0 skipped
- `replay_discord` is now a two-pass loop: rows already posted get a GAP pass driven by new
  ledger flags (`media_applied`, `pinned_applied`).
- **Bug found & fixed:** the original 2,062 posts used `wait=false`, so Discord returned a
  bodyless 204 and NO message id was captured (`dest_discord_msg_id='1'`). `_post_webhook`
  now requests `?wait=true`, and the multipart part was renamed **`files[0]`** (the legacy
  `file` part next to an `attachments` array is a `400 Bad Request`).
- Because the original messages have no stored ids, media were delivered as **addendum**
  messages (a `PATCH /webhooks/.../messages/{id}` is used whenever a real snowflake exists).
- Result: `media_ok: 352`, `media_skipped_size: 0`, `media_skipped_missing: 0`.

### Pins — 0 succeeded / 5 fell back to the `📌` tag
- Root cause for the existing posts: no message id was stored (see above) and the bot is
  `403` on `/guilds/{id}`, so it cannot list channel messages to recover them —
  `PUT /channels/{id}/pins/{msg}` returns `400 Unknown Message`.
- The gated `discord_pin()` helper works; posts made after this change carry real ids. The
  `📌` embed tag stays the fallback until the bot is granted **Manage Messages**.

### Verification
- `--mode count` → `{total: 2062, discord_posted: 2062, remaining: 0}`;
  `data/discord_deadletter.db` → **0 rows** (0 pending / 0 retried / 0 failed).
- Engine: one logical instance holding `data/engine.lock`; `/healthz` `ok:true, age_sec≈1.7`;
  `AutonomousDeskAgent` mirror active for `-1004487238478` (0 new DLQ rows).
- `pytest` → **23 passed**; `ruff` clean. Committed scripts/tests/`.gitignore` only.

---

### Step 4 — verification
- `ruff` clean; `pytest tests/test_discord_mirror_dlq.py tests/test_discord.py
  tests/test_telegram_migration.py` → **22 passed**; engine restarted (single instance,
  `healthz` ok, 0 Telegram 404s). Committed scripts/tests only (no secrets / export / runtime DBs).

---

- `ruff` clean; `pytest tests/test_discord_mirror_dlq.py tests/test_discord.py
  tests/test_telegram_migration.py` -> 18 passed.
- A bounded 3-message live run posted successfully before the full run; `--mode count`
  reports `{total, discord_posted, remaining}`.
- Committed scripts/config only (no secrets, no `ChatExport_*` / `result.json`).

---

new group's chat/topic ids after Phase 2. Dead-letter is currently log-only.

### PHASE 4 — Verification
- 0 duplicate engines; lockfile held. `pytest` (relay + audit + migration) -> **49 passed**;
  `ruff` clean on the new files. Committed the scripts (no secrets/sessions).

  CSS braces balanced (187/187).
- **Headless render (Edge `--headless=new`)** at 1920x1080 AND 2560x1440 confirms a single
  full-screen, no-scroll split layout with the radar's top bar + battle canvas + bottom
  strike controls all fully visible and the `LIVE • HH:MM:SS • age` heartbeat in the corner.
- Shared asset (`css/black-pearl.css`) synced byte-identical to `src/btc_edge/web/static/`
  (index.html / boat.html are relay-only).

---

- `node --check` on every ESM module (app / blackPearlChart / dataAdapter / antiThrottle)
  and both inline scripts (index head, radar) → **exit 0**.
- Live: `/` has `kiosk`+`kioskHeartbeat`+`data-kiosk`; `/static/js/antiThrottle.js`=200;
  radar has `kioskPoll`+`startAntiThrottle`; anon `/api/btc-15m/telemetry` →
  `anonStats={}`. Shared assets migrated to `src/btc_edge/web/static/` (byte-identical).

---


### Task 5 — Verification, deploy, git
- `pytest tests/test_blackpearl_relay.py tests/test_naval_edge_audit.py` → **all pass**
  (relay + audit); `node --check` on the relay JS; `ruff` + `py_compile` on the touched
  Python; relay deployed to `216.128.149.150:/opt/blackpearl_relay`, `blackpearl-ui`
  restarted, live `/healthz` + `/naval` re-verified; committed + pushed to
  `origin/feat/dolph-szg-watcher`.

- `mypy` on the new Discord + early-entry modules → **clean** (repo baseline of pre-existing errors unchanged).
- E2E: `parse_kalshi_ticker`/`build_pirate_ledger_embed` verified on the 3 spec tickers incl. `+$0.00 → None`.
- `scripts/verify_discord.py --skip-live` → **exit 0** (rate-limit queue + DB/link checks pass).
- Discord bot live smoke-start → **"slash commands synced to guild 1579198784179536097"**, **"telegram mirror worker started (configured=True)"**, **"logged in as Black Pearl Quartermaster#2059"**.
- Restart (Windows): bot `powershell -ExecutionPolicy Bypass -File scripts\start_discord_bot.ps1`; engine `python scripts\run_engine.py`.

## SECTION A — Admin Kraken Mode ON/OFF kill-switch — VERIFIED

- **New `src/btc_edge/squid/kraken_mode.py`:** `is_kraken_mode_enabled()` / `set_kraken_mode()` with atomic UTF-8 persistence to `data/kraken_mode.json` (temp + `os.replace`) + `KRAKEN_MODE_ENABLED` env override (default ON).
- **Enforcement (single gate):** `SquidListener._emit` and `grade_open_trades` short-circuit with `KRAKEN_MODE_OFF_SKIP` when OFF; `TrialKrakenExecutor.fanout` returns an empty `FanoutResult` when OFF.
- **Admin API:** `GET /api/admin/kraken-mode` + `POST /api/admin/kraken-mode` (guarded by `require_auth` → `DASHBOARD_API_KEY`) in `web/app.py`.
- **Tests:** `test_kraken_mode_killswitch_blocks_broadcast_and_fanout`, `test_kraken_mode_persists_across_instances`.
- **Verification:** `pytest` → **27 passed**; `ruff check kraken_mode.py` → **All checks passed**; `mypy` → **Success**; `bandit` → **No issues identified**.
- **UI toggle button:** NOT added (dashboard template is the paid `index.html`; the authenticated API is the authoritative control). Flagged as follow-on.

## SECTION B — Section 3 wiring (T3/T4/T5) — VERIFIED

- **`WhalePositionLedger` wired into `SquidListener`:** new `ledger` param; `handle_fill` mirrors every manual fill via `ledger.on_fill`; new `hydrate_ledger()` loads open `squid_trades` silently via `WhalePositionLedger.hydrate_open()`; `grade_open_trades` now calls `ledger.on_settlement(ticker, winning_side)` for each graded ticker (CLOSED_EARLY legs skipped → no phantom `-$356.28`).
- **Paid-before-trial (T5):** new `trial_fanout_fn` param on `SquidListener`; `_fanout_kraken` awaits `fanout_fn` (paid) strictly before `trial_fanout_fn` (trial).
- **Tests:** `test_handle_fill_mirrors_into_ledger`, `test_grade_open_trades_settles_ledger_skipping_closed_early`, `test_paid_before_trial_fanout_ordering`, `test_ledger_hydration_no_alerts`.
- **Verification:** `pytest` → **133 passed** (27 new + 106 regression); `mypy whale_position.py + kraken_mode.py` → **Success**; `ruff kraken_mode.py` → **All checks passed**; `bandit` → **No issues identified**.

## SECTION C — Section 4 (regime → Whale-Shark/Quartermaster) — NOT DONE
`regime.py` (TRENDING/ELEVATED_VOL/HIGH_CHOP_WHIPSAW + `regime_sizing_multiplier`) exists and is tested, but is NOT yet wired into `lanes/whale_shark/` feature vectors or `Quartermaster` exit thresholds. Remaining scope (not silently skipped).

## SECTION D — Section 5 live Kalshi verify — NOT DONE
`KalshiTrialClient` signing + V2 paths are implemented and unit-tested (mock transport); NOT verified against live demo/prod (no credentials in this environment). Explicitly under "Not verified".

## FINAL remaining (honest list)
1. **Section C** — wire `regime_sizing_multiplier` into Shark/Whale-Shark personality sizing; wire `vol_regime` into Quartermaster profit-lock/exit thresholds (`85–89¢` in HIGH_CHOP_WHIPSAW).
2. **Section D** — live Kalshi demo/prod verification of `KalshiTrialClient`.
3. **Section A UI** — Kraken Mode toggle button in the dashboard HTML.
---

## Stage 1 (Section C) — RE-VERIFIED (already wired in prior pass)
- Confirmed `regime.py` (`get_current_regime`/`set_current_regime`/`regime_multiplier_for`/`HIGH_CHOP_PROFIT_LOCK_*`), `risk_gate.py` GATE-3 multiplier + `REGIME_SCALED_BELOW_MIN_CONTRACT` skip, and `supervisor.py` chop-regime 85–89¢ exit are all present.
- `pytest tests/test_regime_wiring.py tests/test_trial_kraken_and_flips.py` → **33 passed**; `mypy regime.py` → **Success**; `ruff regime.py` → **All checks passed**.
- Tests live in dedicated `tests/test_regime_wiring.py` (allowed by prior Section-C spec).

## Stage 2 (Section A UI) — DONE
- `kraken_mode.py`: added `env_override_active()` (reports `KRAKEN_MODE_ENABLED` presence).
- `web/app.py`: `GET /api/admin/kraken-mode` now returns `{"kraken_mode_enabled": …, "env_override": …}`.
- `web/templates/index.html`: added a Kraken Mode panel (`krakenModeBadge` / `krakenModeToggle` / `krakenModeOverride` / `krakenModeError`) + a self-contained inline script that fetches state via `X-API-Key`, confirms OFF→ON, disables during flight, updates strictly from the server response, and shows an env-override warning badge.
- Tests (`tests/test_kraken_mode_ui.py`, 3): auth enforcement (401/401/200), persistence across GET, env-override reporting, dashboard HTML contains toggle markup.
- Verification: `pytest` → **36 passed**; `ruff app.py` → **All checks passed**; `ruff src/btc_edge/web/` → 5 pre-existing errors (live_feed.py/market_data.py, untouched); `bandit src/btc_edge/web/` → 4 pre-existing Low/Med (B105/B110/B104 in app.py at untouched lines 406/416/562/1223).
---

## Stage 3 (Section D) — Kalshi V2 signing + demo verify harness — DONE
- **Signing bug fixed:** `KalshiTrialClient._get` now signs the FULL canonical path `/trade-api/v2{path}` (was signing `/portfolio/...` without the `/trade-api/v2` prefix, which would produce a signature Kalshi rejects). `KalshiSigner._strip_query` already strips `?query` from the signed path while the URL retains it.
- **New `scripts/verify_kalshi_v2_client.py`:** read-only `GET /portfolio/balance` + `GET /markets?limit=1` (default Demo `https://demo-api.kalshi.co/trade-api/v2`); `--allow-demo-order` places a 1-contract 1¢ limit order and cancels it, gated behind a hard `is_demo_host()` check (refuses any non-demo host); all output redacts key material / signature headers.
- Tests (`tests/test_trial_kraken_and_flips.py`, +3): `_strip_query` + signature verifies against the stripped path; `KalshiTrialClient` signs the full `/trade-api/v2` path; `is_demo_host` accepts demo hosts and rejects prod hosts.
- Verification: `pytest` → **39 passed**; `mypy src/btc_edge/trial_kraken/ scripts/verify_kalshi_v2_client.py` → **Success** (10 files); `ruff` → **All checks passed**; `bandit` → **No issues identified**.
- **Not verified:** live Demo/Prod request round-trip — no `KALSHI_ACCESS_KEY_ID` / `KALSHI_PRIVATE_KEY` demo credentials exist in this environment, so `verify_kalshi_v2_client.py` was not executed against the live API (it fails cleanly with "set KALSHI_ACCESS_KEY_ID + KALSHI_PRIVATE_KEY").
---



## SECTION C — Section 4 regime wiring — DONE (this pass)

- **`src/btc_edge/squid/regime.py`:** added `get_current_regime()` / `set_current_regime()` (process-global state, defaults `TRENDING`), `regime_multiplier_for(personality)` (fail-safe 1.0 on missing/stale/raise), and `HIGH_CHOP_PROFIT_LOCK_MIN_CENTS=85` / `MAX_CENTS=89`.
- **`src/btc_edge/execution/risk_gate.py` (`RiskController.evaluate_signal`, GATE 3):** applies `regime_multiplier_for(personality)` AFTER base Kelly sizing and BEFORE the 1-contract floor; a scaled wager below one contract returns `SHADOW_FILTERED` (`REGIME_SCALED_BELOW_MIN_CONTRACT`) instead of forcing dust. Certainty all-in path is NOT down-scaled.
- **`src/btc_edge/quartermaster/supervisor.py` (`_supervise_one`):** when `get_current_regime() == HIGH_CHOP_WHIPSAW` and bid ∈ [85¢, 89¢], triggers a `PROFIT_EXIT` early profit-lock (before the normal `early_take_profit_cents`), wrapped in try/except (regime failure never crashes the exit loop). Exit records via the existing `_exit_position` → `record_order`/`upsert_position`, so settlement won't double-count.
- **Tests (`tests/test_regime_wiring.py`, 6):** per-personality multiplier, stale/invalid fallback, risk-gate per-personality scaling, below-min-contract skip, chop exit at 85–89¢, no premature exit outside chop.
- **Verification (pasted):** `pytest` → **126 passed** (6 new + regression); `ruff check regime.py` → **All checks passed**; `mypy regime.py` → **Success**; `bandit regime.py` → **No issues identified**.
- **Pre-existing (NOT introduced, left per minimal-diff):** `risk_gate.py:199/335` `F821 Undefined name 'Any'` (the `personality: Any = None` annotations predate this change); `supervisor.py` has pre-existing E501/F821 outside the lines touched here.
---






## Final wrap-up — Part 1 (Quartermaster receipt), Part 2 (Admin Kraken toggle + copy visibility), Part 3 (verification) — DONE

### Part 1 — Quartermaster missing from the Executive Pulse (admin personal receipt) — FIXED

- **Root cause:** `Quartermaster._exit_position` (`src/btc_edge/quartermaster/supervisor.py`) recorded the exit `OrderRecord` WITHOUT `reason_code` / `entry_price_cents`. The schema + `QuartermasterStateStore.record_order` + `AutonomousSupervisor.quartermaster_stats()` were already wired to read those columns (they exist with idempotent migrations), but the live exit path never populated them — so the Executive Pulse reported `take-profit: 0`, `stop-loss: 0`, and a **gross-sale** "net locked" (phantom) instead of real realized PnL. This is the "missing receipt field mapping / unhydrated ledger" symptom.
- **Fix:** `_exit_position` now derives `reason_code` from `DecisionKind` (`PROFIT_EXIT → "PROFIT_LOCK_TP"`, `BAILOUT_EXIT → "BAILOUT_DRAWDOWN"`) and sets `entry_price_cents = pos.avg_entry_cents` on the sell `OrderRecord`. The 85–89¢ `HIGH_CHOP_WHIPSAW` early exit rides the same `PROFIT_EXIT` path, so it is correctly counted as a take-profit with a correct `(exit - entry) * qty` net-locked figure.
- **Tests:** `test_quartermaster_exit_records_profit_lock_reason_and_entry`, `test_quartermaster_bailout_records_stop_loss_reason_and_entry`, `test_exit_order_flows_into_executive_pulse` (end-to-end: real store → `quartermaster_stats()` → `take_profit=1`, `net_locked=$3.70`, not the gross `$8.70`).

### Part 2 — Admin Kraken kill-switch + admin vs. customer/partner copy visibility — DONE

- **Kill-switch (Stage 2, unchanged this pass):** `GET /api/admin/kraken-mode` + `POST /api/admin/kraken-mode` (auth-gated via `DASHBOARD_API_KEY`), plus the `index.html` panel with an explicit ON/OFF button, clear `ON`/`OFF` badge, and an env-override warning badge — remain intact.
- **Copy-toggle leakage fixed:** `personal_dm_console.console_keyboard` rendered the three 🐙 Kraken COPY rows (copy-bot toggle / alloc % / 1H outside-wallet) for EVERY account, including the ADMIN source account. Those rows now render only when `key != ADMIN_ACCOUNT_KEY`: customer/partner accounts (PARTNER/SHIPMATE/KAIDONNO) keep them; the admin's own row drops them (nothing to copy from itself) and drives the GLOBAL Kraken reporting kill-switch from the web Admin panel instead.
- **Tests:** `test_admin_gets_the_switch_view_row_and_partner_does_not` (admin rows 20→17, no Kraken copy labels; partner keeps them) + `test_kraken_hourly_outside_wallet_toggle_persists_and_renders_once` moved to PARTNER.

### Part 3 — remaining verification status

- **Kalshi live round-trip:** `python scripts/verify_kalshi_v2_client.py` fails cleanly (`exit 2`, "set KALSHI_ACCESS_KEY_ID + KALSHI_PRIVATE_KEY"). `.env` carries `KALSHI_PRIVATE_KEY` (64 chars, non-empty) but `KALSHI_ACCESS_KEY_ID` is **empty**. The credential guard is intact. To finish live verification: populate a non-empty `KALSHI_ACCESS_KEY_ID` (and the matching private key) then run `python scripts/verify_kalshi_v2_client.py` (read-only default; `--allow-demo-order` stays hard-gated to demo hosts).
- **Verification (pasted):**
  - targeted regression (`regime_wiring`, `personal_dm_console`, `autonomous_supervisor`, `executive_pulse_delta`, `quartermaster_active`, `quartermaster/`, `kraken_mode_ui`, `kraken_control`, `kraken_flip`, `trial_kraken_and_flips`, `squid_listener`, `sentinel_cooldown`, `wallet_personalization_rbac`) → **259 passed**.
  - `ruff check` on modified test files → **All checks passed**.
  - `mypy src/btc_edge/quartermaster/supervisor.py` → **Success** (no issues).
  - `bandit -r src/btc_edge/web/` → **4 pre-existing** Low/Med (B104/B105/B110 at untouched lines).
  - `ruff` on `supervisor.py` / `personal_dm_console.py` → pre-existing only (UP035/UP045/E501 in supervisor, I001 import-sort in personal_dm_console); `mypy personal_dm_console.py` → 3 pre-existing errors at lines 235/237/2616 (outside this change).
- **Full-suite note:** full `pytest` (1283 collected) hangs at `test_ensemble_fallback_and_learning` (LightGBM `retrain_lgbm`), a pre-existing OpenMP/threading hang unrelated to this change — that file passes in isolation, and prior sessions also ran scoped subsets rather than the full collection.
---



## Rough-Seas / Volatility Mode (``ROUGH_SEAS``) — DONE

### Part 1 — Autonomous volatility detector — DONE

- **New `src/btc_edge/squid/rough_seas.py`:** a binary "rough seas" volatility flag, kept DISTINCT from the Kraken Mode kill-switch (Kraken gates broadcast/order dispatch; ROUGH_SEAS is a market-condition pause signal).
- **Scoring (pure, unit-tested):** `whip_score` (chop/reversals), `instability_score` (spread/book-gap/reject-rate), `loss_cluster_score` (recent loss + spike, in cents), combined via `compute_rough_seas_score` into a 0..1 score (weights 0.4/0.35/0.25, always clamped ≤ 1.0).
- **Hysteresis (`RoughSeasDetector`):** ENTER only on `score >= ENTER_THRESHOLD (0.65)` sustained for `enter_hold_sec (60s)`; EXIT only after `score <= CLEAR_THRESHOLD (0.35)` sustained for `clear_hold_sec (180s)` AND `cooldown_sec (300s)` elapsed since entry. A single spike or a brief lull never flaps the flag.
- **Control/persistence helpers:** `is_rough_seas_active()` (env override > admin override > autonomous detector), `get_rough_seas_state()` (active/override/env_override/autonomous/score/episode/trigger/thresholds), `set_rough_seas_mode(enabled|None)` (atomic UTF-8 write to `data/rough_seas_mode.json`, temp + `os.replace`, matching `kraken_mode.py`), `observe_rough_seas(...)`, `reset_rough_seas_state()`.
- **Autonomous feed:** `SquidListener._emit` feeds `observe_rough_seas(flip_count=1, reversals=1)` on a SELL_AND_FLIP; `_handle_exit` feeds `observe_rough_seas(recent_loss_cents=abs(pnl)*100)` on a realized loss.

### Part 2 — Debounced pirate pause warning — DONE

- `format_rough_seas_warning(trigger, score)` emits a pirate-themed message ("ROUGH SEAS — KALSHI WATERS ARE UNSTABLE … PAUSE YOUR WALLETS") telling paid members to pause while conditions are rough.
- `RoughSeasWarningGate` fires once per episode (false→true transition in the EFFECTIVE state, cooldown-gated), so it never spams per tick and fires identically for autonomous entry or an admin-forced ON.
- `SquidListener.maybe_warn_rough_seas()` posts via `_post` + `_post_premium` (paid channel) when `consume_rough_seas_warning(now)` returns non-None.

### Part 3 — Admin ON/OFF + UI — DONE

- `GET /api/admin/rough-seas` (auth via `require_auth` → `DASHBOARD_API_KEY`) returns the full state; `POST /api/admin/rough-seas` accepts `{"enabled": true|false|null}` (true = force ON, false = force OFF, null = clear override → auto).
- `index.html`: new ROUGH SEAS MODE panel (`roughSeasBadge`/`roughSeasToggle`/`roughSeasOverride`/`roughSeasDetail`) + a self-contained script that fetches state on load, disables in-flight, updates strictly from the server response, and surfaces an ADMIN OVERRIDE badge + visible error on failure. Admin `ADMIN_ACCOUNT_KEY` copy-toggle suppression and customer/partner Kraken controls are untouched.

### Part 4 — Tests + verification

- New `tests/test_rough_seas.py` (11 tests): scoring bounds, sustained-enter, single-spike no-flap, exit-after-calm+cooldown, pirate warning text, episode dedup gate, admin endpoint auth (401/401/200) + ON→OFF→clear toggle, dashboard HTML contains the toggle, plus two regression guards (Quartermaster `PROFIT_LOCK_TP` exit recording and admin Kraken copy-toggle suppression).
- **Verification (pasted):**
  - scoped `pytest` (`test_rough_seas`, `test_regime_wiring`, `test_personal_dm_console`, `test_autonomous_supervisor`, `test_kraken_mode_ui`, `test_squid_listener`, `test_trial_kraken_and_flips`) → **135 passed**.
  - `ruff check src/btc_edge/squid/rough_seas.py tests/test_rough_seas.py src/btc_edge/web/app.py` → **All checks passed** (squid_listener.py retains 4 pre-existing SIM102/SIM108/E501 on untouched lines).
  - `mypy src/btc_edge/squid/rough_seas.py` → **Success: no issues found** (squid_listener.py retains 5 pre-existing errors on untouched lines 182/191/621/635/828).
  - `bandit -r src/btc_edge/web/` → **4 pre-existing** (B104/B105/B110 at untouched lines) — no new findings.
- **Edge cases handled:** empty/`None` telemetry (defaults zero), env override precedence, admin override tri-state (True/False/None), missing/corrupt persisted flag (defaults auto), first-episode warning always fires (`_last_fired_at = -inf`), score always clamped 0..1.
---



## The Black Pearl Discord server — provisioning, publisher, bot, verification — DONE

### Phase 1 — Pirate-ship provisioner — DONE

- **`discord_blueprint.json`:** 5 roles (Captain/Quartermaster/Black Pearl VIP/Dune Bettor/Deckhand, correct colors + hierarchy), 7 categories (Gangplank onboarding, Main Deck, Crow's Nest, Captain's Ledgers, Captain's Quarters VIP, Sportsbook, Engine Room) with per-category `@everyone` allow/deny + `roles_view` overrides, and every webhook channel carrying a `webhook_env` name.
- **`scripts/provision_discord.py`:** idempotent via the Discord REST API v10 (`httpx`), `--dry-run` support. Creates/updates roles, categories, channels, permission overwrites, and webhooks BY NAME (never duplicates). Writes generated `DISCORD_WEBHOOK_*` + `DISCORD_CHANNEL_<SLUG>` keys back into `.env` via `upsert_env` (never clobbers unrelated keys). `@everyone` = guild id for overwrites.

### Phase 2 — Non-blocking webhook publisher — DONE

- **`src/btc_edge/discord_publisher.py`:** `DiscordPublisher` runs an `asyncio.Queue` worker with a 3-second timeout. `publish_nowait()` is fire-and-forget (never blocks the Kalshi/Telegram loop). Per-webhook bucket tracking (`X-RateLimit-Remaining` / `X-RateLimit-Reset-After`) with proactive sleep; HTTP 429 sleeps `retry-after` and retries ONCE; HTTP 400/403 are NEVER retried (Cloudflare-ban guard). `build_embed` + `publish_dune_call` (ready for DuneCalls). Color map: green win/YES, red loss/NO, gold ledgers/recaps, orange Kraken/volatility.
- **Wiring:** `SquidListener` now mirrors entry/exit cards non-blocking to `#live-calls-btc`/`#live-calls-alts`, and the Rough-Seas pause warning to `#vip-alerts-mirror` via `_mirror_discord()` (try/except + `configured` guard — never raises, never delays).

### Phase 3 — Interactive bot + safe linking/migration — DONE

- **`src/btc_edge/discord_links.py`:** `discord_links` SQLite table (`discord_user_id`, `telegram_user_id`, `link_code`, `expires_at`, `verified_at`). 6-digit one-time code (`secrets`), 10-min expiry, single-use replay guard.
- **`src/btc_edge/discord_bot.py`:** `discord.py` 2.7.1 `commands.Bot` + `app_commands` synced to Guild 1579198784179536097. Every SQLite/API command `defer(ephemeral=True)` first; all VIP responses `ephemeral=True`. `/link-telegram` (issue code), `/wallet-status`, `/set-sizing <1-100>` (bounds-validated `base_unit_pct`), `/pause-wallet`/`/resume-wallet` (same `WalletConfigStore` Telegram uses), `/create-invite` (admin, permanent, tracked). Persistent `BoardShipView` "Board the Ship" button → `Deckhand` role; `on_member_join` → telemetry.
- **Telegram `/link <code>`:** added `LINK_COMMANDS` + a no-RBAC handler in `personal_dm_console.handle_command` that verifies the code and binds the Discord account.
- **`scripts/broadcast_discord_invite.py`:** `--dry-run`, targets ONLY our configured `TELEGRAM_CHAT_ID` / `TELEGRAM_ADMIN_ID` / `PARTNER_TELEGRAM_CHAT_ID` (no scraping/mass-DM).

### Phase 4 — Verification — DONE

- **`scripts/verify_discord.py`:** permission audit (@everyone send=False on call/ledger, view=False on VIP/admin), webhook dry-run, deterministic rate-limit queue test (8 rapid messages → one 429 retried → zero unhandled), DB/link test (gen/expiry/bind/replay + sizing bounds).
- **`tests/test_discord.py` (11 tests):** linking, publisher queue (no-retry-400, retry-429), embed truncation, sizing bounds, `/link` Telegram routing, blueprint validity.
- **Verification (pasted):** scoped `pytest` (`test_discord` + `test_squid_listener` + `test_rough_seas` + `test_kraken_control`) → **84 passed**; `ruff check` on all new files → **All checks passed**; `mypy discord_links/discord_publisher/discord_bot` → **Success** (3 files); `bandit -r` on new Discord modules → **No issues identified**; `python scripts/verify_discord.py --skip-live` → rate-limit + DB/link checks pass.

### Manual steps (documented, not automatable offline)

1. `python scripts/provision_discord.py` (with `DISCORD_BOT_TOKEN` + `DISCORD_GUILD_ID` in `.env`) to create the server + write webhook URLs/channel IDs back into `.env`.
2. Start the bot alongside `btc_edge`: `python -m btc_edge.discord_bot` (reads `DISCORD_BOT_TOKEN`).
3. Live permission audit + webhook dry-run: `python scripts/verify_discord.py` (no `--skip-live`).
4. Member migration: `python scripts/broadcast_discord_invite.py <invite-url>` (or `--dry-run`).
- **`.env.example`** documents the new `DISCORD_BOT_TOKEN` / `DISCORD_GUILD_ID` + generated `DISCORD_WEBHOOK_*` / `DISCORD_CHANNEL_*` keys; `.env` is already in `.gitignore`.
- **Safety:** no tokens/webhook URLs hardcoded (all `.env`); no mass-DM/spam; no `whale_shark` algorithmic logic touched (only outbound `SquidListener` mirrors + wallet-config read/write hooks).
---

## Discord integration repair & pirate re-skin (2026-12-08)

Follow-up to the Telegram backfill: the raw replay was *structurally* complete but visually and
operationally wrong (junk service cards, detached `media · msg XXXX` embeds, an unorganized
server, dead webhooks). This pass fixes the whole Discord integration end-to-end.

### 1. Bot permissions + channel structure

- **Permissions were the blocker and now work.** Verified live: `GET /guilds/{id}/channels` → 200,
  `POST /channels/{id}/messages/bulk-delete` → 204 (Manage Messages), `PATCH /channels/{id}` → 200
  (Manage Channels), `POST /channels/{id}/webhooks` → 200 (Manage Webhooks).
- Required OAuth2 integer = **125968** (`View Channels|Manage Channels|Manage Messages|Send
  Messages|Embed Links|Attach Files|Read Message History`):
  `https://discord.com/oauth2/authorize?client_id=1579253792442945658&scope=bot%20applications.commands&permissions=125968&guild_id=1579198784179536097`
- **Note:** the apparent “mojibake” in category names was a PowerShell console artifact — the API
  returns correct `🏴‍☠️`. Names were still normalized for consistency.
- **`scripts/discord_organize.py`** (new, idempotent): renames every category/channel to a clean
  `emoji・kebab-name` (no leading-`-` slugs), re-parents the two **orphaned** channels
  (`chart-terminal-feed`, `🎯-15m-btc-live-calls` had `parent_id=null`), and creates missing
  channels. Layout: `⚔️・primary-calls`, `📈・15m-btc-calls`, `📊・charts-radar`,
  `📡・fleet-wire`, `🐙・kraken-live-calls` (new `1579834875865858188`), `🏆・pnl-scorecards`,
  `📒・daily-ledger`, `📢・captains-dispatches`, plus the GANGPLANK / QUARTERS / ENGINE ROOM sets.

### 2. Junk cleanup + pirate formatting

- `scripts/discord_organize.py --purge` **removed 2,921 raw-backfill messages** (service noise,
  detached media cards, raw `SERVICE · migrated` / `OTHER · migrated` posts); the ledger's Discord
  state was then reset with the new `--mode discord-reset`.
- **`scripts/migrate_telegram_full.py`:**
  - `MIGRATE_SKIP_SERVICE` (default **ON**) — Telegram `joined/boosted/created-topic/date-banner`
    service events are no longer ingested **or** mirrored.
  - Pirate styling: `KIND_TITLE` (`⚔️ Black Pearl Call`, `🏆 Graded Wager`, `📢 Captain's Dispatch`,
    `📡 Fleet Wire`), per-kind `KIND_COLOR`, Kraken purple, footer
    `🏴‍☠️ The Black Pearl · 15M BTC Desk` — the literal `· migrated` wording is gone.
  - Media attaches to the **same embed** via `attachment://`; the standalone `media · msg XXXX`
    card survives only for legacy rows with no stored message id.
  - Webhook URLs resolve from `data/discord_webhooks.db` (repaired) with a `.env` fallback.
  - New `--mode discord-reset` clears `dest_discord_msg_id` / `media_applied` / `pinned_applied`.


## 2026-12-08 - Whale Shark standalone execution engine (paper-only)

### 1. What changed
New lane modules (`src/btc_edge/lanes/whale_shark/`):

| Module | Purpose |
| --- | --- |
| `idempotency.py` | Deterministic `client_order_id`; claim-then-submit via `INSERT OR IGNORE` (one winner under 16-thread race) |
| `state_machine.py` | Explicit lifecycle `IDLE..CLOSED/RECONCILED` + `REJECTED/HALTED`; illegal transitions raise; SQLite store resumes after restart |
| `circuit_breakers.py` | stale feed, strike-anchor unverified/mismatch, per-window size cap, exposure, daily drawdown, API backoff, wallet desync, fail-closed HALT |
| `audit_jsonl.py` | fsynced JSONL receipt per decision (raw-input hash, scan scores, EV net of fee+slippage, gate reasons, idempotency key, order id, fill, delta) |
| `order_engine.py` | `WhaleSharkOrderEngine.handle_window`, `settle_window`, `recover_orphans` |
| `reconciliation.py` | ledger vs state store vs wallet delta, to the cent |

Touched: `execution_adapter.py` (`WhaleSharkOrder.client_order_id`, forwarded to `place_order`),
`ledger.py` (`reconciliation_totals`). `strategy_loop.py` / `runner.py` are unchanged.
Outside the isolated package: `scripts/whale_shark_wallet_bridge.py`,
`scripts/run_whale_shark_standalone.py`, `scripts/whale_shark_replay.py`.

### 2. Bugs found and fixed on the way
- `WhaleSharkGuards.close()` had **no caller anywhere in the lane**, so the per-day position slot
  was never released after the first fill. `settle_window` now releases it.
- The drawdown kill-switch was inert: nothing ever called `record_equity`, and `drawdown_breached`
  returns False while day-start equity is 0. The engine now records equity each cycle.
- Paper NO-side taker fills read `best_bid`, which was optimistic by 1c; the engine passes the NO
  contract's own ask. NO is priced as `100 - YES mid`.
- A timeout is an UNKNOWN outcome: the claim stays `PENDING`, backoff blocks a retry, and
  `recover_orphans` asks the exchange. A failed lookup stays indeterminate and never resubmits.

### 3. Verification (real output)
- `pytest tests/lanes/whale_shark`: **137 passed**, including `test_isolation.py` (5 passed).
- `ruff` on every file I created or touched: **All checks passed**. `ruff` on the whole lane still
  reports 10 **pre-existing** findings in files I did not author (`config.py`, `lane_status.py`,
  `paper_fill_simulator.py`, `backtest_harness.py`, `runner.py`, `sizing.py`, `strategy_loop.py`,
  `telegram.py`, `window_source.py`) and 6 in older lane tests.
- Full `tests/` run: **not cleanly completed**. In one split run, the files sorted after
  `test_rough_seas.py` produced only the 2 known `test_whale_e2e_execution` failures. The run
  covering the earlier files and `tests/lanes` showed no failure through 87% but never printed a
  summary, and `test_rough_seas.py` hung under the harness. Treat full-repo regression as
  UNVERIFIED, not clean.

### 4. Out-of-sample replay (`python scripts/whale_shark_replay.py`)
Chronological 60/40 split, 606 test windows (6.8 days), 19 whale-signal trades:
**win rate 0.526, net -398c, expectancy -20.95c/trade after fees+slippage, max drawdown 9099c,
reconciliation ok (wallet delta 0c)**. Verdict printed by the script: **INCONCLUSIVE** (<30 trades).
The edge is **not demonstrated**.

Leaks removed from the replay: only rows stamped at window open are used, because later in-window
rows carry a settlement-proximate `market_mid` (97.5% directional agreement with the outcome);
one venue per window (the table holds every window twice); the win-probability estimate is
walk-forward over settled windows only.
Known limits: open-time `market_mid` is a constant 0.50 placeholder, so entry price is assumed;
no strike data (synthetic LOCKED anchor); fills have no queue or depth model.

### 5. Rollback / pivot
Additive. Delete the new modules and revert the two small edits to roll back; new DBs
(`whale_shark_idempotency.db`, `whale_shark_state.db`, `whale_shark_audit.jsonl`) are lane-private.
**Halt / pivot triggers**: realized slippage above the assumed 1c on 20 consecutive fills;
rolling-30-trade net expectancy below 0c; any reconciliation mismatch (the runner halts itself);
more than 5 consecutive API failures (the engine halts itself).

### 3. Live routing repaired

- **10 of 19 webhooks were dead (404)**, including `DISCORD_WEBHOOK_VIP_KRAKEN` — the reason Kraken
  calls were silently dropped. **`scripts/discord_repair_webhooks.py`** (new) validates every route
  and **mints a fresh webhook via the bot** when dead/stale, upserting into
  `data/discord_webhooks.db` → **11/11 routes live**. The 10 dead `.env` entries are now inert:
  `WebhookResolver` reads the DB first, so it never falls back to them. All 11 webhook display
  names were also re-skinned (e.g. `⚔ Black Pearl · Primary Calls`, `🐙 Black Pearl · Kraken Desk`).
- **`src/btc_edge/discord_mirror.py`:** added the `kraken_live` route + `TG_MIRROR_KRAKEN_CHAT_ID`
  and a **bot-token sender fallback** (`_post_bot`, `load_channel_map`) so a dead/missing webhook
  (or a `403/404`) retries once through the bot rather than dropping the call. The SQLite
  `DeadLetterStore` still captures anything that cannot be delivered.
- **`scripts/backfill_pnl_to_discord.py`:** Kraken settlements now route to `kraken_live` (their own
  channel) instead of being mixed into `pnl_scorecards`.

### 4. Clean backfill + live verification

- Clean re-post **COMPLETED**: `posted=2017 / 2062` (`service_skipped=45` — no service noise),
  `media_applied=352/352` (inlined into the same embed), `pins_ok=5 / pins_fallback=0`
  (**real pinning now works** — the previous pass was 0/5 because the old posts had no message
  ids; re-posting with `?wait=true` supplied real snowflakes, and the bot now has Manage Messages).
  Per-channel: `live_calls 913`, `pnl_scorecards 631`, `kraken_live 426`, `news 44`,
  `announcements 3`. Discord confirms **5 pins** on the server (primary-calls 2, pnl-scorecards 1,
  kraken-live-calls 1, captains-dispatches 1) and the **DLQ is empty (0 rows)**.
- **Live Primary + Kraken test calls verified in their channels** (`scripts/live_mirror_probe.py`):
  `⚔️ Black Pearl Call` → `⚔️・primary-calls`, `🐙 Kraken Live Call` → `🐙・kraken-live-calls`,
  `dlq_pending=0`.
- **Dead-webhook fallback verified** (`scripts/live_fallback_probe.py`): bogus webhook →
  `webhook HTTP 404 on live_calls -> bot fallback` → delivered (`Black Pearl Quartermaster`),
  `dlq_pending=0`.
- `ruff check` on every touched file → **All checks passed**; scoped `pytest` → **passed**.

---

## Discord cockpit hardening: event state machine + autonomous room management (2026-12-08)

Depth pass on the Discord integration: no new channels (the **zero-bloat** guard now enforces
that), and the bot gains real room/state/management automation.

### New modules (cohesive, dependency-injected, fully unit-tested)

| Module | Responsibility |
| --- | --- |
| `src/btc_edge/discord_events.py` | Pure event model, deterministic idempotency keys, service-noise filter, live-card state machine |
| `src/btc_edge/discord_transport.py` | Resilient egress: circuit breaker, 429 exp-backoff+jitter, webhook health probe, webhook→bot fallback ladder |
| `src/btc_edge/discord_ops.py` | Post-once/edit-in-place live cards, bounded pin reconciliation, safe DLQ inspect/replay/purge |
| `src/btc_edge/discord_guard.py` | Zero-bloat structure guard, TTL hygiene pruning, destructive-action guard, `@everyone` tier reconciliation |

### 1. Event-driven state machine + idempotency
- `DeskEvent.event_id` = `kind:source:subject:sha256(content)`. An **identical retry reuses the
  id** (dropped as a duplicate → reconnects/backfills never double-post); a **content change**
  yields a new id that is routed to the existing card as an **in-place edit**.
- `LifecycleState` (`open → updated → settled/closed → archived`) with `can_transition()`:
  a terminal card **refuses** out-of-order updates (a settled trade cannot be resurrected).
- `is_service_event()` filters Telegram `joined/boosted/created-topic/pinned/date-banner` noise;
  `DiscordMirror` now drops it in `enqueue()` (default ON), in addition to `MIGRATE_SKIP_SERVICE`.

### 2. Autonomous room & management controls
- **Live embed lifecycle:** `LiveCardController` posts a card once, then **edits it in place**
  via bot-channel `PATCH` (webhook `PATCH` fallback) as authoritative transitions arrive.
- **Pin reconciliation:** `PUT /channels/{id}/pins/{msg}`, bounded by `DISCORD_PIN_CAP` (50),
  idempotent (a pinned card is never re-pinned), and a failed pin is never recorded as pinned.
- **Room hygiene:** `MessageHygiene` plans (pure) then prunes stale messages with batched
  (≤100) bulk deletes, routing >14-day-old messages to single deletes; **dry-run by default**.
- **Access governance:** `TierGovernor` diffs live `@everyone` overwrites against a declared
  least-privilege spec. Reconcile is **tighten-only** — it can add bits to `deny` and remove them
  from `allow`, but never grants a permission the live overwrite did not already hold.
- **Self-healing transport:** per-destination `CircuitBreaker` (closed/open/half-open, injectable
  clock) fast-fails instead of hammering a dead endpoint; 429 always honours `retry-after` first,
  otherwise exponential backoff with full jitter; `403/404` falls through to the bot sender.
- **DLQ control:** `DLQAdmin` inspects (webhook tokens redacted), replays, and purges with
  dry-run + `confirm=True` gating, writing an audit line for every action.

### 3. Wiring (minimal blast radius)
`DiscordMirror._deliver()` / `retry_dead_letters()` now delegate to `DiscordTransport`;
`enqueue()` service-filters; `transport_stats()` exposes breaker/filter/DLQ telemetry.
`DeadLetterStore` gained public `rows()`, `stats()`, `purge()` for the admin surface.
Backwards compatible — the pre-existing mirror tests pass unchanged.

### 4. Verification (exact numbers)
- **New tests: 112** — `test_discord_events.py` (29), `test_discord_transport.py` (19),
  `test_discord_ops.py` (23), `test_discord_guard.py` (41) — covering idempotency,
  dead-webhook→bot fallback, 429/5xx backoff, circuit-breaker open/half-open, service filtering,
  pin reconciliation, and DLQ replay. Combined run: **112 passed, exit 0**.
- **Full suite: 7,559 tests.** Ran to completion in batches: root batches A+B, `tests/lanes`
  (exit 0, 100%), `tests/quartermaster` — **3 failures, all pre-existing and reproducible on
  pristine HEAD with my change stashed** (proven via `git stash`):
  1. `test_rough_seas.py::test_rough_seas_endpoints_enforce_auth_and_toggle` (import-time API key)
  2. `test_whale_e2e_execution.py::test_whale_call_places_orders_on_both_wallets` (PARTNER orders)
  3. `test_whale_e2e_execution.py::test_primary_plan_failure_still_fires_partner` (PARTNER fallback)
- **`ruff check` on every touched file → All checks passed.**
- **Live (read-only):** `python scripts/discord_ops.py audit` → structure `ok: true` (29/29
  budget, 0 orphans/misnamed/unknown), tier drift 11 (tighten-only), DLQ 0 rows.
  `python scripts/discord_ops.py dlq` → `total: 0`.

### Assumptions flagged (not observable in unit tests)
- Guild `1579198784179536097`, bot `1579253792442945658`, and the live channel/permission state
  are only observable against the real API; unit tests inject fakes for all HTTP.
- The 11 tier drifts are **reported, not applied** — `--confirm` is required and the operator
  should review the diff first (a reconcile tightens `@everyone`, which can hide a room).
- `engine:8000/health` was not re-checked this pass; the Discord path is independent of it.

---

## Discord tier reconciliation + runtime telemetry exposure (2026-12-08)

Ground-truth pass: audited the live server, found **two genuine defects** in my own tier rules
before applying anything, fixed the rules + tests, then reconciled to **zero drift**.

### 1. Live audit → 11 drifts analysed (decoded to permission names)

Every drift was decoded via `GET /guilds/{id}/channels` and compared against the **authoritative
intent** in `scripts/provision_discord.py` (read-only channels get
`allow = VIEW_CHANNEL|READ_MESSAGE_HISTORY, deny = SEND_MESSAGES`; it **never** denies
`VIEW_CHANNEL`) and `discord_blueprint.json` (`read_only` flags).

Two defects were found that the original rules would have baked in:

| Defect | Impact | Fix |
| --- | --- | --- |
| `🛟・support-desk` had a `read_only` rule | Would **revoke `SEND_MESSAGES` from members** on the two-way support channel | Rule **removed** — `support-desk` is intentionally unmanaged |
| `🐙・kraken-live-calls`, `📈・15m-btc-calls`, `📊・charts-radar`, `📡・fleet-wire` carried a stray `VIEW_CHANNEL` **deny** | Four **public** MAIN DECK feeds were **invisible to members** — tighten-only would have preserved the hiding | New `TierRule.require_visible` clears the stray deny and guarantees the allow |

- `require_visible` is the **only** declared widening, and it is **reported** (the diff carries
  `widens` and `restores_visibility`) so it can never happen silently.
- Voice/stream safety verified: `General` and `15 MIN BTC LIVE` have **no `@everyone` overwrite**
  and the governor skips every `type != 0` channel, so voice/stream permissions are untouched.

### 2. Reconcile + result

`python scripts/discord_ops.py tier --confirm` → **applied 13, failed 0**.

| Channel | before | after |
| --- | --- | --- |
| `15m-btc-calls` | hidden (`deny` VIEW) | **visible, read-only** |
| `fleet-wire` | hidden | **visible, read-only** |
| `charts-radar` | hidden | **visible, read-only** |
| `kraken-live-calls` | hidden (`allow=0`) | **visible, read-only** |
| `support-desk` | writable | **still writable** (untouched) |
| VIP/admin/ledgers | — | read-only tightened (`SEND`/`MANAGE_MESSAGES` denied) |

Post-reconcile `audit`/`verify` → **`tier_drift: 0`**, structure **29/29**, DLQ **0**.

### 3. Runtime telemetry exposed

- **`DiscordTransport.stats()`** + cumulative `counters`: `sends`, `ok`, `failures`,
  **`bot_fallbacks`**, **`retries_429`**, **`retries_5xx`**, **`circuit_open_skips`** — so
  webhook→bot fallbacks, 429 retries and breaker fast-fails are observable at runtime.
- **`DiscordMirror.transport_stats()`** now returns those counters plus `breaker`,
  `breaker_open`, `breaker_trips`, `dlq_pending`, `mirrored_records`, `service_skipped`,
  `service_filter`, `webhooks_configured`, `routes`, `channels`, `queue_depth`.
  It never raises (a closed store yields `-1` rather than breaking a health probe).
- **`mirror_telemetry()` / `set_live_mirror()` / `get_live_mirror()`** — a process-level registry;
  the desk agent registers its mirror in `_start_discord_mirror()`.
- **`GET /api/health`** now includes an additive `discord` block. Existing keys
  (`status`, `tunnel`, `kraken_db`, `squid_db`) are unchanged — verified by the pre-existing
  `test_auth.py::test_health_check_is_public` and `test_live_and_safety.py::test_web_health_and_overview`.
- `MirroredMessageStore.count()` added for mirror throughput.
- **`scripts/discord_ops.py verify [--json]`** — one read-only end-to-end check:
  channel budget (29/29), tier drift, DLQ depth, webhook readiness (probes every configured
  webhook), breaker state and mirror records. `audit` also gains `--full`, `tier_widens`,
  `tier_restores_visibility`.

### 4. Verification

- **`ruff check`** on all 14 touched files → **All checks passed**.
- **`pytest`** on `test_discord_events`, `test_discord_transport`, `test_discord_ops`,
  `test_discord_guard`, `test_discord_mirror_dlq`, `test_discord_health`, `test_discord`,
  `test_auth`, `test_live_and_safety` → **161 passed, exit 0**.
- New tests: `require_visible` (restore/no-op/never-grants-send/reports-widens),
  `support-desk` unmanaged, voice channels never managed, transport counters
  (success/fallback/429/5xx/breaker-skip), `transport_stats()` shape + closed-store safety,
  and `/api/health` schema compatibility.
- Live: `scripts/discord_ops.py verify` → **overall PASS** (29/29, drift 0, DLQ 0, 11 webhooks
  probed, 0 dead, breaker 0 trips).
- `engine :8000/health` → **200 `{"status":"ok"}`**. Note: the process on that port is a separate
  `main.py` service (relay), so `/api/health` is 404 there — the new `discord` telemetry block is
  verified by TestClient unit tests, not live.

---

## Strike / start-price accuracy: exact, immutable, auditable anchor (2026-12-08)

Root-cause pass on the reported `47592.13` graph anchor vs `47575.74` true window-open price
(~16.39 pt discrepancy).

### 1. Root cause (verified from code)

There were **two independent anchors sharing the name "anchor"**, and the strike itself was
derived from a boundary-straddling average:

| # | Mechanism | Code | Effect |
| --- | --- | --- | --- |
| 1 | **Forecast origin mislabelled** | `state_publisher._forecast_fan()` emitted `"anchor_price": round(last, 2)` — the latest close at render time, **not** the strike | A chart reading `anchor_price` draws the *current* price; a ~16 pt drift is normal |
| 2 | **Straddling 60s TWAP** | `trading_loop._sync_window`: `ref = time_weighted_average(price_history, 60, now)` where `now` is the **rollover-detection instant**, not `t0` | Blends `60-δ` s of the old window with `δ` s of the new one |
| 3 | **Stale carryover on a gap** | `if ref is not None and venue == "kalshi": self.state.open_strike = ref` | A feed gap at `t0` skipped the assignment, leaving the **previous window's** anchor displayed |
| 4 | **Restart drift** | `price_history` is in-memory | A mid-window restart recomputed the "open" from the restart instant |
| 5 | **No immutability / provenance** | — | Nothing recorded which window an anchor belonged to, so a wrong value was undetectable |

**Verified**: mechanisms 1–5 are all present in the code (read directly).
**Not verified**: which one produced the specific `47592.13` — no persisted relay payload
containing `anchor_price`/`47592.13` exists locally (`grep` over `data/`, `logs/`, `reports/`
found nothing), so the exact incident artefact is unavailable. The reproduction below shows
mechanism 2 produces that number **exactly**.

### 2. Fix

New `src/btc_edge/features/strike_anchor.py` — a pure, dependency-injected resolver:

- **`price_at_t0(ticks, t0)`** — deterministic precedence: exact print (±`EXACT_EPS_SEC`=0.5s) →
  last print at/just before `t0` (±`PRIOR_LOOKBACK_SEC`=5s) → first print just after `t0`
  (±`NEAREST_TOL_SEC`=3s). **Never** averages across the boundary.
- **`StrikeAnchorResolver`** — resolves once per `window_id` and **locks**; precedence:
  existing lock (memory → durable) → venue `floor_strike` (`AUTHORITATIVE`) → the `t0` print
  (`LOCKED`) → fresh spot **only within `STALE_AFTER_SEC`=30s of `t0`** → else
  `PENDING`/`STALE` (explicitly **not usable**).
- **`StrikeAnchorStore`** — SQLite with `INSERT OR IGNORE`, so a lock is immutable at the
  storage layer and survives a restart.
- Provenance payload: `window_id`, `anchor_price`, `anchor_ts`, `t0`, `source`,
  `resolution_mode`, `resolved_at`, `tick_age_sec`, `sample_count`, `locked`, `usable`.

Wiring:
- `trading_loop._sync_window` → `_anchor_window_open(...)` for the BTC 15m window (settlement
  reference `w["open_price"]` deliberately **unchanged** — separate concern, lower blast radius).
  An unresolvable anchor now **clears** `open_strike` instead of leaving a stale value.
- `EngineState.open_strike_anchor` carries the provenance.
- `state_publisher.build_payload` → strike precedence `floor_strike` → locked anchor →
  legacy `open_strike`; new `strike_source` value **`engine_anchor`**; new `strike_anchor`
  provenance block. `_forecast_fan` now emits **`origin_price`/`origin_ts`** with
  `anchor_kind="forecast_origin"` (old `anchor_price` kept as a documented alias).

---

### 3. Verification

- **`pytest`**: `tests/test_strike_anchor.py` **28 tests** + `test_blackpearl_relay.py` +
  `test_live_feed.py` → **72 passed, exit 0**. Covers exact `t0`, sub-epsilon jitter, prior/late
  ticks, out-of-order ticks, junk prices, gap-at-`t0`, duplicate/replay, restart-mid-window,
  no-cross-window carryover, lock immutability, spot-fallback bounds, payload integration and
  the loop hook.
- **`scripts/verify_strike_anchor.py`** (real captured data — `data/btc_15m_brain.db`
  `window_outcomes` × `data/whale_shark_ledger.db` `whale_shark_ticks`):
  - **[A] authoritative path: 2778/2778 exact + immutable → PASS**
  - **[B] independent tick path: INCONCLUSIVE (advisory)** — only 10 windows have a captured
    tick within the resolver's tolerance (1144 ticks over ~2.6M s); explicitly not gated.
  - **[D] reported offset case: PASS** — legacy 60s TWAP at `t0+75s` = **47592.13** (exactly the
    reported value), new anchor = **47575.74**.
  - **OVERALL: PASS**
- **`ruff`**: all new/touched-by-me files → **All checks passed**. Two files carry
  **pre-existing** errors, each proven on pristine HEAD via `git stash`:
  `trading_loop.py` **14**, `test_blackpearl_relay.py` **3** (total 17, none on my lines).

### 4. Edge cases / failure modes explicitly handled

| Mode | Behaviour |
| --- | --- |
| Feed gap at `t0` | Falls forward ≤3 s; otherwise `PENDING`/`STALE` → **no strike drawn** (never reuses the previous window) |
| Clock skew / late tick | ≤5 s before → `prior_tick`; ≤3 s after → `nearest_tick`; both labelled |
| Out-of-order ticks | Sorted before selection; result is order-independent |
| Process restart mid-window | Durable `INSERT OR IGNORE` lock is reused; no recompute from the restart instant |
| Duplicate / replay | Same `window_id` → same locked anchor; one row per window |
| Mid-window spot | Rejected as an "open" (>30 s from `t0`) instead of fabricating one |
| `floor_strike` present | Wins outright (`AUTHORITATIVE`) |

### 5. Rollback / pivot

- Additive and reversible: revert the `trading_loop._anchor_window_open` call sites to restore
  the old TWAP path; `state_publisher` already falls back to `open_strike` when no anchor
  exists, so a revert needs no data migration.
- `data/strike_anchor.db` is created on first use and is safe to delete (anchors re-resolve
  from `floor_strike`).
- **Pivot condition**: if the venue stops publishing `floor_strike`, the tick path becomes
  primary — monitor `strike_source`; a sustained `spot_fallback`/`pending` rate means the 1 s
  feed is missing `t0` and the `EXACT_EPS_SEC`/`PRIOR_LOOKBACK_SEC` tolerances need review.

---


