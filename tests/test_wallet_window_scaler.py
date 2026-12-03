"""Verification for the windowed wallet scaler: 35% reserve floor, loss-streak
dampener, multi-lane burst safety, and the 3-way control override."""

from __future__ import annotations

import pytest

from btc_edge.execution.wallet_window_scaler import WalletWindowScaler


def test_three_consecutive_losses_preserve_reserve():
    """3 consecutive 15m losses must leave >75% of the wallet and never touch the 35% floor."""
    scaler = WalletWindowScaler()
    wallet = 100.0
    for i in range(3):
        scaler.begin_window(i * 900, wallet)
        budget = scaler.max_window_budget()
        # The bet is always <= the 65% tradeable slice (never touches the 35% reserve).
        assert budget <= scaler.tradeable_usd
        assert scaler.commit(budget) is True
        scaler.record_outcome(False)  # a loss
        wallet -= budget  # full loss of the bet
    assert wallet > 75.0  # >75% intact after 3 losses
    assert wallet >= 35.0  # reserve floor never breached


def test_loss_streak_dampener_shrinks_budget():
    scaler = WalletWindowScaler()
    scaler.begin_window(0, 100.0)
    b0 = scaler.max_window_budget()
    scaler.record_outcome(False)
    scaler.begin_window(900, 100.0)
    b1 = scaler.max_window_budget()
    scaler.record_outcome(False)
    scaler.begin_window(1800, 100.0)
    b2 = scaler.max_window_budget()
    assert b1 < b0
    assert b2 < b1
    # A win resets the streak.
    scaler.record_outcome(True)
    scaler.begin_window(2700, 100.0)
    assert scaler.max_window_budget() == pytest.approx(b0)


def test_multi_lane_burst_respects_hard_floor():
    # Manual $100/window is still clamped by the 65% tradeable slice.
    scaler = WalletWindowScaler()
    scaler.set_mode("MANUAL_USD", 100.0)
    scaler.begin_window(0, 100.0)
    for _ in range(5):
        scaler.commit(20.0)  # 5 lanes x $20 = $100 attempted
    assert scaler.committed_usd <= 65.0  # 35% reserve floor holds
    assert scaler.committed_usd == 60.0


def test_multi_lane_burst_auto_budget():
    scaler = WalletWindowScaler()  # AUTO_SCALE
    scaler.begin_window(0, 100.0)
    for _ in range(5):
        scaler.commit(5.0)
    # Total committed stays under the per-window AUTO budget (20% of $65 = $13).
    assert scaler.committed_usd <= 13.0
    assert scaler.committed_usd == 10.0


def test_mode_overrides():
    scaler = WalletWindowScaler()
    scaler.begin_window(0, 100.0)
    assert scaler.mode == "AUTO_SCALE"
    assert scaler.set_mode("MANUAL_USD", 10.0) is True
    assert scaler.max_window_budget() == 10.0
    assert scaler.set_mode("MANUAL_PCT", 0.10) is True
    assert scaler.max_window_budget() == pytest.approx(65.0 * 0.10)
    assert scaler.set_mode("GARBAGE") is False
    assert scaler.set_floor(0.50) == 0.50
    assert scaler.set_floor(0.99) == 0.50  # clamped


def test_banner_line():
    scaler = WalletWindowScaler()
    scaler.begin_window(0, 100.0)
    line = scaler.banner_line()
    assert "15m Window Budget" in line
    assert "Locked 35%" in line
    assert "Mode AUTO_SCALE" in line


def test_commit_before_snapshot_is_zero_budget():
    scaler = WalletWindowScaler()
    assert scaler.max_window_budget() == 0.0  # fail-open before any snapshot
    assert scaler.commit(10.0) is False
