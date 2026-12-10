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
    def __init__(self, fills=0, rejects=None, pnl=0.0, gate_rejects=None, candidates=0):
        self._live_fills = fills
        self._reject_reasons = rejects or {}
        self._gate_rejects = gate_rejects or {}
        self._candidates_evaluated = candidates
        self._total_pnl = pnl


def test_zero_fill_alert_fires_when_no_fills():
    sup = AutonomousSupervisor(loop=_FakeLoop(
        0, {"negative_fee_adjusted_ev": 700},
        gate_rejects={"calibrated_edge:negative_fee_adjusted_ev": 700},
        candidates=700,
    ))
    alert = sup.zero_fill_alert()
    assert alert is not None
    assert "ZERO-FILL" in alert
    assert "calibrated_edge:negative_fee_adjusted_ev" in alert


def test_zero_fill_alert_none_when_fills_present():
    sup = AutonomousSupervisor(loop=_FakeLoop(5, {"x": 1}))
    assert sup.zero_fill_alert() is None


def test_zero_fill_alert_upstream_stall_without_candidates():
    # No candidates reached the gates -> report upstream stall, not a false reject.
    sup = AutonomousSupervisor(loop=_FakeLoop(0, {}, candidates=0))
    alert = sup.zero_fill_alert()
    assert alert is not None
    assert "UPSTREAM STALL" in alert


def test_zero_fill_alert_cooldown_gated():
    sup = AutonomousSupervisor(loop=_FakeLoop(
        0, {"negative_fee_adjusted_ev": 700},
        gate_rejects={"calibrated_edge:negative_fee_adjusted_ev": 700},
        candidates=700,
    ))
    first = sup.zero_fill_alert()
    assert first is not None
    assert "calibrated_edge:negative_fee_adjusted_ev" in first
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
    con.execute("""CREATE TABLE whale_shark_fills (
        id INTEGER PRIMARY KEY, ts REAL, ticker TEXT, asset TEXT, venue TEXT,
        side TEXT, contracts INTEGER, entry_price_cents INTEGER, fee_cents INTEGER,
        is_paper INTEGER, edge_name TEXT, order_id TEXT, pnl_cents INTEGER,
        settlement_status TEXT)""")
    for i in range(3):
        con.execute(
            "INSERT INTO whale_shark_fills (ts,ticker,asset,venue,side,contracts,"
            "entry_price_cents,fee_cents,is_paper,edge_name,order_id,pnl_cents,settlement_status) "
            "VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)",
            (float(i), "T", "BTC", "kalshi", "yes", 1, 50, 1, 1, "e", "o", 0, "OPEN"),
        )
    con.commit()
    con.close()
    sup = AutonomousSupervisor(whale_db=db)
    assert sup.whale_shark_stats()["fills"] == 3


def test_quartermaster_stats_computes_real_numbers(tmp_path):
    from btc_edge.quartermaster.models import OrderRecord, PositionRecord, QuartermasterState
    from btc_edge.quartermaster.stores import QuartermasterStateStore

    db = str(tmp_path / "qm.db")
    store = QuartermasterStateStore(db)
    # Profit-lock: entry 50c -> exit 90c x10 = +$4.00.
    store.record_order(OrderRecord(
        client_order_id="o1", signal_id="s1", wallet_id="ADMIN", ticker="T1",
        side="yes", action="sell", requested_qty=10, filled_qty=10,
        price_cents=90, status="executed", reason_code="PROFIT_LOCK_TP",
        entry_price_cents=50, created_at_ms=1,
    ))
    # Bailout (stop-loss): entry 50c -> exit 20c x5 = -$1.50.
    store.record_order(OrderRecord(
        client_order_id="o2", signal_id="s2", wallet_id="ADMIN", ticker="T2",
        side="no", action="sell", requested_qty=5, filled_qty=5,
        price_cents=20, status="executed", reason_code="BAILOUT_DRAWDOWN",
        entry_price_cents=50, created_at_ms=2,
    ))
    # Endgame sweep also counts as a stop-loss (loss-cut, not a win).
    store.record_order(OrderRecord(
        client_order_id="o3", signal_id="s3", wallet_id="ADMIN", ticker="T3",
        side="yes", action="sell", requested_qty=1, filled_qty=1,
        price_cents=30, status="executed", reason_code="ENDGAME_COINFLIP_SWEEP",
        entry_price_cents=60, created_at_ms=3,
    ))
    for sid, ticker, s in (("s1", "T1", "yes"), ("s2", "T2", "no"), ("s3", "T3", "yes")):
        store.upsert_position(PositionRecord(
            signal_id=sid, wallet_id="ADMIN", ticker=ticker, side=s,
            state=QuartermasterState.SETTLED, filled_qty=0,
        ))
    store.close()

    sup = AutonomousSupervisor(qm_db=db)
    stats = sup.quartermaster_stats()
    assert stats["positions"] == 3
    assert stats["take_profit"] == 1
    assert stats["stop_loss"] == 2
    # net locked = +400 - 150 - 30 = +220 cents = $2.20
    assert stats["net_locked"] == 2.2

    text = build_pulse(quartermaster=stats)
    assert "take-profit: 1" in text
    assert "stop-loss: 2" in text
    assert "$+2.20" in text
