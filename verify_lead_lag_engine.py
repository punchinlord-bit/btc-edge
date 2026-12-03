"""Standalone verification for ``MicrostructureLeadLagEngine``.

Four checks:
  1. 800ms lag discovery (beta ~1.4).
  2. Unabsorbed-impulse trigger (+35bps BTC breakout -> STRONG_LONG_LAG).
  3. Reverse-causality safety (SOL leading -> TARGET_LEADING / NEUTRAL).
  4. Latency benchmark (on_tick < 25us, evaluate_edge < 500us avg).

Run:  python verify_lead_lag_engine.py
"""

from __future__ import annotations

import math
import time

import numpy as np

from btc_edge.lead_lag_edge_engine import (
    REGIME_TARGET_LEADING,
    SIGNAL_NEUTRAL,
    SIGNAL_STRONG_LONG,
    MicrostructureLeadLagEngine,
)

BUCKET_NS = 100_000_000  # 100ms


def _gen_lagged_pair(n, beta=1.4, lag=8, sigma_btc=0.0003, noise=0.0001, seed=0):
    """SOL tracks BTC with ``beta`` and ``lag`` buckets of delay + Gaussian noise."""
    rng = np.random.default_rng(seed)
    btc_ret = rng.normal(0.0, sigma_btc, n)
    btc_ret[0] = 0.0
    btc = np.exp(np.cumsum(btc_ret) + math.log(100.0))
    sol_ret = np.zeros(n)
    for i in range(n):
        lead = btc_ret[i - lag] if i >= lag else 0.0
        sol_ret[i] = beta * lead + rng.normal(0.0, noise)
    sol = np.exp(np.cumsum(sol_ret) + math.log(100.0))
    return btc, sol


def test_1_lag_discovery():
    eng = MicrostructureLeadLagEngine()
    btc, sol = _gen_lagged_pair(450)
    base = time.perf_counter_ns()
    for i in range(450):
        ts = base + i * BUCKET_NS
        eng.on_tick("BTC", btc[i], recv_ts_ns=ts)
        eng.on_tick("SOL", sol[i], recv_ts_ns=ts)
    out = eng.evaluate_edge("SOL", 5.0, 5.0)
    print(f"  [1] lag={out['optimal_lag_ms']}ms beta={out['dynamic_beta']} regime={out['regime']}")
    assert 700 <= out["optimal_lag_ms"] <= 900, out
    assert 1.15 <= out["dynamic_beta"] <= 1.65, out
    print("  PASS: 800ms lag + beta~1.4 discovered")


def test_2_unabsorbed_impulse():
    eng = MicrostructureLeadLagEngine()
    btc, sol = _gen_lagged_pair(450)
    base = time.perf_counter_ns()
    for i in range(450):
        ts = base + i * BUCKET_NS
        eng.on_tick("BTC", btc[i], recv_ts_ns=ts)
        eng.on_tick("SOL", sol[i], recv_ts_ns=ts)
    # +35bps BTC breakout over 300ms (3 buckets), SOL held flat.
    ret = (35.0 / 1e4) / 3.0
    last_btc, last_sol = btc[-1], sol[-1]
    for j in range(1, 4):
        ts = base + (450 + j) * BUCKET_NS
        last_btc *= math.exp(ret)
        eng.on_tick("BTC", last_btc, recv_ts_ns=ts)
        eng.on_tick("SOL", last_sol, recv_ts_ns=ts)
    out = eng.evaluate_edge("SOL", current_target_spread_bps=5.0, fee_bps=5.0)
    print(
        f"  [2] signal={out['signal']} z={out['btc_impulse_z']} "
        f"net={out['net_actionable_edge_bps']}bp conf={out['confidence_multiplier']}"
    )
    assert out["signal"] == SIGNAL_STRONG_LONG, out
    assert out["net_actionable_edge_bps"] > 0, out
    assert out["confidence_multiplier"] > 1.15, out
    print("  PASS: unabsorbed +35bps impulse -> STRONG_LONG_LAG")


def test_3_reverse_causality():
    eng = MicrostructureLeadLagEngine()
    n = 450
    rng = np.random.default_rng(1)
    sol_ret = rng.normal(0.0, 0.0003, n)
    sol_ret[0] = 0.0
    sol = np.exp(np.cumsum(sol_ret) + math.log(100.0))
    btc_ret = np.zeros(n)
    for i in range(n):
        lead = sol_ret[i - 6] if i >= 6 else 0.0
        btc_ret[i] = 1.2 * lead + rng.normal(0.0, 0.0001)
    btc = np.exp(np.cumsum(btc_ret) + math.log(100.0))
    base = time.perf_counter_ns()
    for i in range(n):
        ts = base + i * BUCKET_NS
        eng.on_tick("SOL", sol[i], recv_ts_ns=ts)
        eng.on_tick("BTC", btc[i], recv_ts_ns=ts)
    out = eng.evaluate_edge("SOL", 5.0, 5.0)
    print(f"  [3] regime={out['regime']} signal={out['signal']}")
    assert out["regime"] == REGIME_TARGET_LEADING, out
    assert out["signal"] == SIGNAL_NEUTRAL, out
    print("  PASS: SOL-leading -> TARGET_LEADING + NEUTRAL (no false backward trade)")


def test_4_latency():
    eng = MicrostructureLeadLagEngine()
    n = 10_000
    base = time.perf_counter_ns()
    start = time.perf_counter_ns()
    for i in range(n):
        ts = base + i * BUCKET_NS
        eng.on_tick("BTC", 100.0 + i * 0.01, recv_ts_ns=ts)
        eng.on_tick("SOL", 100.0 + i * 0.01, recv_ts_ns=ts)
    on_tick_us = (time.perf_counter_ns() - start) / 1000.0 / n
    start = time.perf_counter_ns()
    for _ in range(1000):
        eng.evaluate_edge("SOL", 5.0, 5.0)
    eval_us = (time.perf_counter_ns() - start) / 1000.0 / 1000
    print(f"  [4] on_tick avg {on_tick_us:.2f}us, evaluate_edge avg {eval_us:.2f}us")
    assert on_tick_us < 25.0, on_tick_us
    assert eval_us < 500.0, eval_us
    print("  PASS: latency within bounds")


if __name__ == "__main__":
    test_1_lag_discovery()
    test_2_unabsorbed_impulse()
    test_3_reverse_causality()
    test_4_latency()
    print("\nALL LEAD-LAG VERIFICATION CHECKS PASSED")
