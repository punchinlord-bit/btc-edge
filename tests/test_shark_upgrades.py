"""Phase-3 verification tests for the 🦈 Shark Bot quant/profit upgrades.

Covers: (1) book_imbalance warmup gate, (2) non-blocking LGBM retrain,
(3) per-asset Brier auto-throttle, (4) stale-quote adverse-selection guard,
(5) GLD shadow-only kill switch.
"""

from __future__ import annotations

import time

import pytest

from btc_edge.ml.model import FEATURE_ORDER, MIN_IMBALANCE_SAMPLES, ProbabilityEnsemble


def _features(**over) -> dict[str, float]:
    feats = {k: 0.0 for k in FEATURE_ORDER}
    feats.update(over)
    return feats


def test_book_imbalance_warmup_gate():
    ens = ProbabilityEnsemble()
    feats = _features(book_imbalance=0.5, option_implied_prob=0.5)

    # Cold start: feature is masked to 0.0 (no calendar-time leakage).
    assert ens._mask_features(feats)["book_imbalance"] == 0.0

    # Still masked below the threshold.
    ens._imb_nonzero = MIN_IMBALANCE_SAMPLES - 1
    assert ens._mask_features(feats)["book_imbalance"] == 0.0

    # Activates cleanly at exactly the threshold.
    ens._imb_nonzero = MIN_IMBALANCE_SAMPLES
    assert ens._mask_features(feats)["book_imbalance"] == 0.5


def test_schedule_retrain_non_blocking():
    ens = ProbabilityEnsemble()
    for i in range(20):
        ens.update(
            _features(option_implied_prob=0.5, contract_price=0.5),
            outcome=float(i % 2),
            timeframe_seconds=900,
        )

    # Simulated heartbeat: schedule_retrain must never stall the loop.
    lags = []
    for _ in range(5):
        t0 = time.perf_counter()
        ens.schedule_retrain()
        ens.predict(_features(option_implied_prob=0.5), 900)
        lags.append(time.perf_counter() - t0)
    assert max(lags) < 0.050, f"max loop lag {max(lags) * 1000:.1f}ms >= 50ms"


def test_per_asset_brier_auto_throttle():
    from btc_edge.ml.asset_calibration import PerAssetBrierCalibration

    cal = PerAssetBrierCalibration(window=100)
    # ETH loses: model overconfident (0.99) but outcome 0 -> negative skill.
    for _ in range(20):
        cal.record("ETH", model_prob=0.99, market_mid=0.5, outcome=0.0)
    # BTC wins: model tracks the outcome -> positive skill.
    for _ in range(20):
        cal.record("BTC", model_prob=0.90, market_mid=0.5, outcome=1.0)

    assert cal.should_throttle("ETH") is True
    assert cal.should_throttle("BTC") is False
    assert cal.live_contract_scale("ETH") == 0  # shadow-only
    assert cal.live_contract_scale("BTC") == 1  # live


def test_stale_quote_guard():
    from btc_edge.strategies.altcoin_gate import stale_quote_guard

    # Adverse: BTC dumps -20bps against a resting UP quote -> cancel.
    assert stale_quote_guard("up", -20.0)[0] is True
    # Adverse: BTC pumps +20bps against a resting DOWN quote -> cancel.
    assert stale_quote_guard("down", +20.0)[0] is True
    # Aligned: BTC pumps with an UP quote -> untouched.
    assert stale_quote_guard("up", +20.0)[0] is False
    # Small move below threshold -> untouched.
    assert stale_quote_guard("up", -5.0)[0] is False
    # Boundary: exactly the 18bps threshold triggers.
    assert stale_quote_guard("up", -18.0)[0] is True


def test_gld_live_guard_hard_off(monkeypatch):
    from btc_edge.gold.gold_gate import gld_live_enabled, gld_live_guard

    monkeypatch.setenv("GLD_LIVE_ENABLED", "false")
    assert gld_live_enabled() is False

    allowed, reason = gld_live_guard("kalshi_gld")
    assert allowed is False
    assert "shadow-only" in reason

    # Existing lanes are never restricted by the GLD guard.
    assert gld_live_guard("kalshi")[0] is True
    assert gld_live_guard("kalshi_eth")[0] is True
    assert gld_live_guard("kalshi_sol")[0] is True

    # Explicit opt-in flips the gold lane live.
    monkeypatch.setenv("GLD_LIVE_ENABLED", "true")
    assert gld_live_guard("kalshi_gld")[0] is True
