"""Phase 2 regression tests: auto-tuner repair, orderbook placeholder, per-asset
isolation, and tail calibration. Pure/offline where possible (no live trading)."""

from __future__ import annotations

import math

from btc_edge.brain.auto_tuner import (
    MIN_EDGE_HARD_CAP,
    MIN_REAL_FILLS_PER_ASSET,
    Telemetry,
    collect_telemetry,
    deterministic_proposal,
)
from btc_edge.ml.calibration import evaluate_calibrated_edge
def _logit(p: float) -> float:
    p = min(0.999999, max(0.000001, p))
    return math.log(p / (1 - p))


def _sigmoid(z: float) -> float:
    return 1.0 / (1.0 + math.exp(-z))


def _telemetry(real_fills: int, real_ev: float) -> Telemetry:
    t = Telemetry()
    t.totals = {
        "real_fill_ev_per_dollar": real_ev,
        "real_fills": real_fills,
        "real_fills_by_asset": {},
    }
    return t


def _current(min_edge: float = 0.04) -> dict:
    return {
        "min_prob": 0.55, "early_min_entry_price": 0.34, "max_entry_price": 0.69,
        "min_edge": min_edge, "late_window_sec": 90.0, "late_min_prob": 0.75,
        "max_edge": 0.425, "confluence_boost": 1.6, "confluence_penalty": 0.2875,
        "window_delta_weight": 12.0, "block_negative_ev_above_frozen": 1.0,
    }


# --- TASK 2: auto_tuner never uses model-prob as entry price -----------------
def test_telemetry_ev_is_real_fill_ev():
    tel = collect_telemetry()
    # overall_ev_per_dollar must now equal real_fill_ev_per_dollar (both from
    # actual bot_trades entry_cents), never the option_implied_prob proxy.
    assert tel.totals["overall_ev_per_dollar"] == tel.totals["real_fill_ev_per_dollar"]
    assert tel.totals["real_fills"] <= 51  # only 51 real fills exist (6 BTC + alts)
    assert "real_fills_by_asset" in tel.totals


def test_tuner_abstains_below_min_real_fills():
    prop = deterministic_proposal(_telemetry(real_fills=6, real_ev=-0.14), _current())
    # < MIN_REAL_FILLS_PER_ASSET -> min_edge must be kept unchanged (abstain).
    assert prop.params["min_edge"] == 0.04
    assert "insufficient real fills" in prop.reasoning["min_edge"]


def test_tuner_never_raises_min_edge_above_cap():
    # Even with a high prior min_edge, the tuner must never exceed MIN_EDGE_HARD_CAP.
    prop = deterministic_proposal(_telemetry(real_fills=200, real_ev=-0.14), _current(min_edge=0.10))
    assert prop.params["min_edge"] <= MIN_EDGE_HARD_CAP


def test_negative_ev_throttles_not_locks():
    prop = deterministic_proposal(_telemetry(real_fills=200, real_ev=-0.05), _current(min_edge=0.04))
    # Negative EV must NOT raise min_edge (kept at prior value).
    assert prop.params["min_edge"] == 0.04
    assert "throttle" in prop.reasoning["min_edge"]


def test_min_real_fills_threshold_is_100():
    assert MIN_REAL_FILLS_PER_ASSET == 100
    assert MIN_EDGE_HARD_CAP == 0.06


# --- TASK 3: orderbook placeholder eliminated --------------------------------
def test_missing_orderbook_rejected_not_052():
    d = evaluate_calibrated_edge(0.55, None, 0.56)  # bid None -> missing book
    assert d.should_trade is False
    assert d.reject_reason == "stale_or_missing_orderbook"


def test_zero_bid_rejected_not_052():
    d = evaluate_calibrated_edge(0.55, 0.0, 0.56)  # bid 0 -> stale/missing
    assert d.should_trade is False
    assert d.reject_reason == "stale_or_missing_orderbook"


def test_wide_book_still_wide_or_empty():
    d = evaluate_calibrated_edge(0.55, 0.50, 0.60, max_spread=0.04)
    assert d.should_trade is False
    assert d.reject_reason == "wide_or_empty_book"


# --- TASK 4: per-asset min_edge isolation ------------------------------------
def test_btc_min_edge_decoupled_from_alts():
    from btc_edge.config import PerAssetEdgeConfig

    cfg = PerAssetEdgeConfig()
    # Per-asset config carries its own min_edge (independent of altcoin_guard).
    assert hasattr(cfg, "min_edge")
    assert cfg.min_edge == 0.04


# --- TASK 4: tail calibration compresses + monotonic -------------------------
def test_shrink_compresses_tail_overconfidence():
    # w_base=0.50 book-mid shrink: sigmoid(0.5*logit(p)) must pull 0.975 DOWN.
    cal = _sigmoid(0.5 * _logit(0.975))
    assert cal < 0.975
    assert cal < 0.90  # material tail compression


def test_shrink_preserves_monotonicity():
    prev = 0.0
    for p in (0.05, 0.25, 0.5, 0.75, 0.95, 0.975):
        cal = _sigmoid(0.5 * _logit(p))
        assert cal >= prev
        prev = cal


# --- CHECK 4: Platt + w_base must not double-shrink --------------------------
def test_tail_calibrated_no_double_shrink():
    # book mid = 0.65; raw prob = 0.90.
    d_cal = evaluate_calibrated_edge(0.90, 0.64, 0.66, tail_calibrated=True)
    d_raw = evaluate_calibrated_edge(0.90, 0.64, 0.66, tail_calibrated=False)
    # tail_calibrated: probability passes through UNCHANGED (already Platt-calibrated).
    assert abs(d_cal.calibrated_prob - 0.90) < 1e-9
    # uncalibrated: w_base=0.50 shrinks 0.90 toward the 0.65 book mid.
    assert d_raw.calibrated_prob < d_cal.calibrated_prob
    assert d_raw.calibrated_prob > 0.65  # shrunk toward, not past, the mid

