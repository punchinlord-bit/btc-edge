"""Integration tests for the 3-way lead-lag operational mode (OFF / SHADOW / ACTIVE).

Verifies the env-driven mode switch, the fail-open default to SHADOW, and that the
feed stores a neutral snapshot instead of raising when the engine has no data.
"""

from __future__ import annotations

from btc_edge.config import Settings
from btc_edge.connectors.spot_feeds import _lead_lag_conf_scaling, _lead_lag_min_edge_bps, _lead_lag_mode
from btc_edge.web.app import EngineState


def test_settings_lead_lag_defaults():
    # Fresh Settings with no env file -> SHADOW default + thresholds.
    s = Settings(_env_file=None)
    assert s.lead_lag_mode == "SHADOW"
    assert s.lead_lag_min_net_edge_bps == 5.0
    assert s.lead_lag_confidence_scaling is False


def test_mode_helper_fail_open(monkeypatch):
    monkeypatch.setenv("LEAD_LAG_MODE", "ACTIVE")
    assert _lead_lag_mode() == "ACTIVE"
    monkeypatch.setenv("LEAD_LAG_MODE", "off")
    assert _lead_lag_mode() == "OFF"
    monkeypatch.setenv("LEAD_LAG_MODE", "garbage")
    assert _lead_lag_mode() == "SHADOW"  # fail-open
    monkeypatch.delenv("LEAD_LAG_MODE", raising=False)
    assert _lead_lag_mode() == "SHADOW"  # default


def test_min_edge_and_scaling_helpers(monkeypatch):
    monkeypatch.setenv("LEAD_LAG_MIN_NET_EDGE_BPS", "12.5")
    assert _lead_lag_min_edge_bps() == 12.5
    monkeypatch.setenv("LEAD_LAG_MIN_NET_EDGE_BPS", "not-a-number")
    assert _lead_lag_min_edge_bps() == 5.0  # fail-open
    monkeypatch.setenv("LEAD_LAG_CONFIDENCE_SCALING", "true")
    assert _lead_lag_conf_scaling() is True


def test_feed_creates_engine_in_shadow(monkeypatch):
    monkeypatch.setenv("LEAD_LAG_MODE", "SHADOW")
    from btc_edge.connectors.spot_feeds import DualSpotFeed

    feed = DualSpotFeed(EngineState())
    assert feed.lead_lag_engine is not None


def test_feed_no_engine_in_off(monkeypatch):
    monkeypatch.setenv("LEAD_LAG_MODE", "OFF")
    from btc_edge.connectors.spot_feeds import DualSpotFeed

    feed = DualSpotFeed(EngineState())
    assert feed.lead_lag_engine is None


def test_update_lead_lag_fail_open_neutral(monkeypatch):
    monkeypatch.setenv("LEAD_LAG_MODE", "SHADOW")
    from btc_edge.connectors.spot_feeds import DualSpotFeed

    state = EngineState()
    feed = DualSpotFeed(state)
    # No ticks yet -> engine has no data -> evaluate_edge returns WARMUP, not an error.
    feed._update_lead_lag()
    edge = state.lead_lag_edge
    assert edge["mode"] == "SHADOW"
    assert edge["triggered"] is False
    assert edge["signal"] == "NEUTRAL"
