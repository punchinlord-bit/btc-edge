"""Tests for the Autonomous Supervisor (Executive Pulse + watchdogs)."""

from __future__ import annotations

import sqlite3
import time

from btc_edge.monitoring.autonomous_supervisor import (
    AutonomousSupervisor,
    build_pulse,
    top_reject_reasons,
)


def test_top_reject_reasons_sorted_and_capped():
    hist = {"a": 3, "b": 10, "c": 1, "d": 7}
    top = top_reject_reasons(hist, 3)
    assert top == [("b", 10), ("d", 7), ("a", 3)]


def test_top_reject_reasons_empty():
    assert top_reject_reasons(None) == []
    assert top_reject_reasons({}) == []


def test_build_pulse_contains_all_sections():
    text = build_pulse(
        shark={"live_fills": 2, "pnl": 3.5,
               "reject_reasons": {"negative_fee_adjusted_ev": 5},
               "shark_core_health": "healthy"},
        quartermaster={"positions": 1, "take_profit": 1, "stop_loss": 0, "net_locked": 4.2},
        whale={"fills": 3, "win_rate": "66%", "pnl": -1.0},
        brain={"windows": 13725, "last_settlement": "now", "regimes": "BTC:choppy"},
    )
    for section in ("EXECUTIVE PULSE", "SHARK", "QUARTERMASTER", "WHALE-SHARK", "BRAIN"):
        assert section in text
    assert "negative_fee_adjusted_ev=5" in text
    assert "$+3.50" in text


def test_build_pulse_none_stats_are_n_a():
    text = build_pulse()
    assert "EXECUTIVE PULSE" in text
    assert "n/a" in text


class _FakeLoop:
    def __init__(self, fills=0, rejects=None, pnl=0.0):
        self._live_fills = fills
        self._reject_reasons = rejects or {}
        self._total_pnl = pnl


def test_zero_fill_alert_fires_when_no_fills():
    sup = AutonomousSupervisor(loop=_FakeLoop(0, {"negative_fee_adjusted_ev": 700}))
    alert = sup.zero_fill_alert()
    assert alert is not None
    assert "ZERO-FILL" in alert
    assert "negative_fee_adjusted_ev" in alert


def test_zero_fill_alert_none_when_fills_present():
    sup = AutonomousSupervisor(loop=_FakeLoop(5, {"x": 1}))
    assert sup.zero_fill_alert() is None


def test_zero_fill_alert_none_without_reject_data():
    # No reject reasons recorded yet -> never send a blank "n/a" alert.
    sup = AutonomousSupervisor(loop=_FakeLoop(0, {}))
    assert sup.zero_fill_alert() is None


def test_zero_fill_alert_cooldown_gated():
    sup = AutonomousSupervisor(loop=_FakeLoop(0, {"negative_fee_adjusted_ev": 700}))
    first = sup.zero_fill_alert()
    assert first is not None
    assert "negative_fee_adjusted_ev" in first
    assert "n/a" not in first  # never a blank config key
    # Second call within the cooldown is suppressed.
    assert sup.zero_fill_alert() is None


def test_zero_fill_alert_none_without_loop():
    assert AutonomousSupervisor().zero_fill_alert() is None


def test_check_settlement_advancing_detects_stall(tmp_path):
    db = str(tmp_path / "brain.db")
    con = sqlite3.connect(db)
    con.execute("CREATE TABLE window_snapshots (ts REAL)")
    con.execute("INSERT INTO window_snapshots VALUES (?)", (time.time() - 4000.0,))
    con.commit()
    con.close()
    sup = AutonomousSupervisor(brain_db=db)
    alert = sup.check_settlement_advancing(max_stall_sec=3600.0)
    assert alert is not None
    assert "STALLED" in alert


def test_check_settlement_advancing_fresh_is_none(tmp_path):
    db = str(tmp_path / "brain.db")
    con = sqlite3.connect(db)
    con.execute("CREATE TABLE window_snapshots (ts REAL)")
    con.execute("INSERT INTO window_snapshots VALUES (?)", (time.time(),))
    con.commit()
    con.close()
    sup = AutonomousSupervisor(brain_db=db)
    assert sup.check_settlement_advancing() is None


def test_whale_shark_stats_is_read_only(tmp_path):
    db = str(tmp_path / "ws.db")
    con = sqlite3.connect(db)
    con.execute("CREATE TABLE whale_shark_fills (id INTEGER PRIMARY KEY)")
    for i in range(3):
        con.execute("INSERT INTO whale_shark_fills (id) VALUES (?)", (i,))
    con.commit()
    con.close()
    sup = AutonomousSupervisor(whale_db=db)
    assert sup.whale_shark_stats()["fills"] == 3
