"""Unit tests for the leak-corrected Shark Bot guards (Objectives 2, 4, 5) + calibration."""

from __future__ import annotations

import math

from btc_edge.execution.execution_guards import (
    DAILY_MAX_LOSS_PCT,
    DailyDrawdownGuard,
    confluence_multiplier,
    exact_taker_fee_cents,
    net_edge_after_taker_fee,
)
from btc_edge.ml.calibration import IsotonicCalibrator, fit_isotonic


def test_exact_taker_fee_rounding():
    # 0.07 * C * P * (1-P), rounded UP to the cent.
    # 1 @ 0.50  -> 0.0175  -> ceil(1.75c) = 2c
    assert exact_taker_fee_cents(1, 0.50) == 2
    # 10 @ 0.50 -> 0.175   -> ceil(17.5c) = 18c
    assert exact_taker_fee_cents(10, 0.50) == 18
    # 100 @ 0.50 -> 1.75   -> 175c
    assert exact_taker_fee_cents(100, 0.50) == 175
    # zero/absent -> 0
    assert exact_taker_fee_cents(0, 0.50) == 0


def test_net_edge_after_taker_fee_never_optimistic():
    # gross 2c edge at 1 @ 0.50 -> net 0c (2c fee rounds UP, never down).
    assert net_edge_after_taker_fee(1, 0.50, 2.0) == 0.0


def test_daily_drawdown_kill_switch():
    g = DailyDrawdownGuard(max_loss_pct=0.15)
    day = 1000 * 86400
    g.record_equity(100.0, now=day)
    assert g.can_open("kalshi", "BTC", now=day) == (True, "")

    # Lose $16 (> 15% of $100) -> killed.
    g.record_pnl(-16.0, now=day)
    assert g.drawdown_breached(now=day) is True
    assert g.can_open("kalshi", "BTC", now=day)[0] is False

    # A new day resets the guard.
    g.record_equity(100.0, now=day + 86400)
    assert g.drawdown_breached(now=day + 86400) is False


def test_drawdown_max_positions_per_window():
    g = DailyDrawdownGuard()
    day = 1000 * 86400
    g.record_equity(100.0, now=day)
    assert g.can_open("kalshi", "BTC", now=day) == (True, "")
    g.open("kalshi", "BTC", now=day)
    assert g.can_open("kalshi", "BTC", now=day)[0] is False  # cap = 1/window
    g.close("kalshi", "BTC")
    assert g.can_open("kalshi", "BTC", now=day)[0] is True


def test_confluence_multiplier():
    assert confluence_multiplier(0.60, "up") == 1.25   # agree
    assert confluence_multiplier(0.40, "up") == 0.5    # conflict
    assert confluence_multiplier(0.60, None) == 1.0    # no whale
    assert confluence_multiplier(0.60, "sideways") == 1.0  # unknown


def test_isotonic_calibrator_maps_to_empirical_hit_rate():
    # Raw probs ~0.9 but only 70% actually hit -> isotonic pulls DOWN.
    probs = [0.85, 0.9, 0.95] * 40
    outcomes = [1] * 28 + [0] * 12  # ~70% hit rate
    outcomes = (outcomes * 10)[: len(probs)]
    cal = IsotonicCalibrator().fit(probs, outcomes)
    # A raw 0.9 should calibrate near the ~70% empirical hit-rate.
    assert abs(cal(0.9) - 0.7) < 0.2


def test_fit_isotonic_reports_brier_and_logloss():
    probs = [0.5 + (i % 10) * 0.02 for i in range(200)]
    outcomes = [1 if p > 0.55 else 0 for p in probs]
    cal, summary = fit_isotonic(probs, outcomes)
    assert summary["n"] == 200
    assert summary["brier"] >= 0.0
    assert math.isfinite(summary["log_loss"])
