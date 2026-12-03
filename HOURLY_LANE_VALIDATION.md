# Hourly Lane Validation

Status: **paper-first** — the lane is fully built, wired, and unit-tested, but every
decision is emitted `shadow_only=True`, so the router logs it for learning and never
signs a live order. Live promotion is a separate step (below).

## Lane scope

- **Activation**: only the 3 PM and 5 PM Eastern settlement windows
  (`target_hours_est: [15, 17]`) for Kalshi hourly BTC contracts (`KXBTCD`).
- **Window semantics**: the hourly market that *settles* at hour H is tradable during
  the hour that precedes it. The DST-aware mapping uses `America/New_York`, so 3 PM
  is 20:00 UTC in EST and 19:00 UTC in EDT (verified by unit test).
- **Entry**: only in the first `entry_window_minutes` (30) of the window, and only
  when the fused edge `>= min_edge` (0.70).
- **Exit**: flatten on signal flip, on confidence `< 0.92` by T-20, and force-flat in
  the final `force_flat_minutes_before_close` (10) unless confidence `> 0.92` AND the
  book is already one-sided.

## Edge model

`compute_edge()` fuses the existing feature stack into a [0, 1] directional conviction:

| term | weight | source |
|------|--------|--------|
| directional (`2·|p − 0.5|`→`p` of predicted side) | 0.55 | `ctx.prob_estimate` |
| trend (`|window_delta_pct| / 0.15`) | 0.15 | `ctx.window_delta_pct` |
| flow (`|book_imbalance|`) | 0.15 | `ctx.book_imbalance` |
| vol regime (`realized/implied`) | 0.10 | `ctx.realized_vol / implied_vol` |
| news magnitude | 0.05 | `ctx.news_sentiment` |
| wider horizon (`vol_30_45m`, `session_volume_proxy`) | 0.10 | optional `extra` |

`compute_confidence()` is a separate stability/agreement score (directional + trend
agreement + flow agreement + wider-horizon agreement) used only for the hold/exit
checks, not entry.

## Risk isolation

- `hourly_daily_pnl`, `hourly_peak_pnl`, `hourly_drawdown` are tracked **only** on the
  lane instance — they never touch the 15m engine's `SafetyWatchdog` state.
- `max_daily_drawdown_usd` (25.0) is a lane-only circuit breaker: when drawdown
  breaches it, `_lane_disabled` is set for the rest of the Eastern day (re-arms on the
  next day via `_rollover_day`). The 15m engine keeps trading.
- Sizing is `min(max_stake_usd, quarter_kelly_size(...))` — reuses the shared Kelly
  allocator, hard-capped at `$0.40`.

## Quarantine

The lane is registered in the shared `StrategyManager` via `_build_strategies`, so the
existing auto-kill (`STRATEGY_KILL_FLOOR` trailing win-rate) quarantines it
independently. It is intentionally **not** in `STRATEGY_SPECS`, so a quarantined hourly
lane stays quarantined (no Ollama hot-swap) — a risk-bounded lane is never silently
re-synthesized.

## Test results

`tests/test_hourly_sniper.py` — 16 tests, all passing:

- window detection across EST (winter) and EDT (summer), plus the explicit DST
  boundary where the *same UTC instant* maps to different windows;
- entry/force-flat boundary math;
- edge/confidence fusion (high vs low conviction, agreement vs disagreement);
- sizing cap at `$0.40`;
- drawdown isolation (breach → disabled) and under-limit stays enabled;
- entry, no-signal-outside-window, force-flat exit, and disabled-config flows.

Full suite: **268 passed**, `ruff` clean, `mypy` clean (strategy + config).

## Paper-run plan (before any live consideration)

1. Run the engine (paper-first is automatic via `shadow_only=True`).
2. Observe ≥ 5–7 full sessions spanning 3 PM / 5 PM EST windows.
3. Confirm zero live orders routed for `strategy_id == "hourly_sniper"`, and that
   the shadow ledger records the lane's hypothetical fills/settlements.
4. Review `hourly_daily_pnl`, `hourly_drawdown`, and edge distribution via
   `/api/status` → `hourly`.
5. Only after a clean paper record: flip `PAPER_FIRST = False`, wire the hourly
   ticker into `Router.place_order_async` (a `kalshi_ticker` override), and re-verify
   `trading.mode == "live"` AND `ALLOW_LIVE_TRADING == "TRUE"` before any live order.
