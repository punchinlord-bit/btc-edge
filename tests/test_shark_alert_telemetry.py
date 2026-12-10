"""Tests for the Shark zero-fill alert gate telemetry (TASK 2 / P1).

Verifies the alert surfaces the TRUE top blocking gate (not only Gate #5
calibrated-edge), and distinguishes upstream stall from gate-filtered abstention.
Pure/offline — no DB, no loop, no Telegram.
"""

from __future__ import annotations

from btc_edge.monitoring.autonomous_supervisor import (
    AutonomousSupervisor,
    _reject_config_key,
    top_reject_reasons,
)


class _Loop:
    def __init__(self, fills=0, gate_rejects=None, candidates=0):
        self._live_fills = fills
        self._gate_rejects = gate_rejects or {}
        self._candidates_evaluated = candidates
        self._reject_reasons = {}
        self._total_pnl = 0.0


def test_gate2_unified_entry_guard_reported_as_top():
    # Gate #2 (altcoin_entry_guard min_edge) blocks every tick -> the alert must
    # name Gate #2, NOT calibrated_edge_below_min.
    sup = AutonomousSupervisor(loop=_Loop(
        0,
        gate_rejects={"unified_entry_guard:min_edge": 800, "calibrated_edge_below_min": 3},
        candidates=800,
    ))
    alert = sup.zero_fill_alert()
    assert alert is not None
    assert "unified_entry_guard:min_edge" in alert
    assert "calibrated_edge_below_min" not in alert  # not the top, must not be shown
    assert "altcoin_guard.min_edge" in alert          # resolved tune key


def test_upstream_stall_reported_not_false_reject():
    # 0 candidates evaluated -> upstream stall, never a false edge reject.
    sup = AutonomousSupervisor(loop=_Loop(0, gate_rejects={}, candidates=0))
    alert = sup.zero_fill_alert()
    assert alert is not None
    assert "UPSTREAM STALL" in alert
    assert "calibrated_edge" not in alert


def test_gate5_calibrated_edge_reported_as_top():
    # Gate #5 blocks every tick -> alert reports calibrated_edge_below_min.
    sup = AutonomousSupervisor(loop=_Loop(
        0,
        gate_rejects={"calibrated_edge:calibrated_edge_below_min": 500},
        candidates=500,
    ))
    alert = sup.zero_fill_alert()
    assert alert is not None
    assert "calibrated_edge:calibrated_edge_below_min" in alert
    assert "min_calibrated_edge" in alert  # resolved tune key


def test_candidates_evaluated_surfaced():
    sup = AutonomousSupervisor(loop=_Loop(
        0,
        gate_rejects={"unified_entry_guard:min_edge": 10},
        candidates=1234,
    ))
    alert = sup.zero_fill_alert()
    assert "candidates evaluated: 1234" in alert


def test_no_alert_when_fills_present():
    sup = AutonomousSupervisor(loop=_Loop(fills=3, gate_rejects={"x": 1}, candidates=1))
    assert sup.zero_fill_alert() is None


def test_reject_config_key_prefix_resolution():
    assert _reject_config_key("calibrated_edge:calibrated_edge_below_min") == \
        "per_asset_edge.<ASSET>.min_calibrated_edge"
    assert _reject_config_key("unified_entry_guard:min_edge") == "altcoin_guard.min_edge"
    assert _reject_config_key("calibrated_edge_below_min") == \
        "per_asset_edge.<ASSET>.min_calibrated_edge"


def test_top_reject_reasons_orders_by_count():
    hist = {"unified_entry_guard:min_edge": 800, "calibrated_edge_below_min": 3, "x": 1}
    top = top_reject_reasons(hist, 1)
    assert top == [("unified_entry_guard:min_edge", 800)]
