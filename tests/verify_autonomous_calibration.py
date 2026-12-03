"""Verification suite for the Online Calibration / Toxicity / Weight-Adaptation engine."""

from __future__ import annotations

import tempfile
from pathlib import Path

import numpy as np

from btc_edge.autonomous_calibration import (
    MAX_CALIBRATION_SHIFT,
    CalibrationEngine,
    CUSUMCircuitBreaker,
    HedgeWeightEngine,
    ProbabilityCalibrator,
    ToxicityEstimator,
)


def test_1_calibration_accuracy() -> None:
    """Overconfident 0.70 predictions with a true 0.52 win rate pull down to ~0.58."""
    cal = ProbabilityCalibrator()
    rng = np.random.RandomState(42)
    ys: list[int] = []
    for _ in range(300):
        y = 1 if rng.rand() < 0.52 else 0
        cal.update(0.70, y)
        ys.append(y)
    eff = cal.calibrate_probability(0.70)
    # Clamped to raw - MAX_CALIBRATION_SHIFT = 0.58 (the true 0.52 is beyond the clamp).
    assert abs(eff - (0.70 - MAX_CALIBRATION_SHIFT)) < 0.03, eff
    raw_brier = float(np.mean([(0.70 - y) ** 2 for y in ys]))
    cal_brier = float(np.mean([(eff - y) ** 2 for y in ys]))
    assert cal_brier < raw_brier


def test_2_adverse_selection_penalty() -> None:
    """42%-winning fills vs 58%-winning cancels raise a positive, clamped penalty."""
    rng = np.random.RandomState(3)
    tox = ToxicityEstimator()
    for _ in range(500):
        tox.update("maker_filled", 1 if rng.rand() < 0.42 else 0)
        tox.update("maker_ttl_canceled", 1 if rng.rand() < 0.58 else 0)
    penalty = tox.penalty()
    assert 0.0 < penalty <= 0.08, penalty

    # The engine discounts effective_prob by the penalty -> marginal entries blocked.
    with tempfile.TemporaryDirectory() as td:
        engine = CalibrationEngine(
            path=str(Path(td) / "cal.json"), history_dir=str(Path(td) / "hist")
        )
        engine.toxicity = tox
        raw = 0.55
        eff = engine.effective_probability(raw)
        assert eff < raw, f"expected discount, got {eff}"


def test_3_hedge_weight_adaptation() -> None:
    """A consistently-wrong agent decays to the floor; the inverse scales up."""
    hedge = HedgeWeightEngine(weights={"crowd_follow": 0.5, "crowd_fade": 0.5})
    for _ in range(200):
        # crowd_follow predicts up (0.7) but down wins (y=0): Brier 0.49.
        # crowd_fade predicts the inverse (0.3 on up): Brier 0.09.
        hedge.update({"crowd_follow": 0.7, "crowd_fade": 0.3}, 0)
    assert hedge.weights["crowd_follow"] < 0.10
    assert hedge.weights["crowd_fade"] > 0.80
    assert hedge.weights["crowd_follow"] >= 0.05  # uniform floor


def test_4_cusum_rollback_and_stale_freeze() -> None:
    """Stale telemetry freezes learning; a degradation trend trips the breaker."""
    # (a) stale freeze
    with tempfile.TemporaryDirectory() as td:
        engine = CalibrationEngine(
            path=str(Path(td) / "cal.json"), history_dir=str(Path(td) / "hist")
        )
        res = engine.on_settlement(raw_prob=0.6, y=1, stale=True)
        assert res["skip_update"] is True

        # (b) CUSUM trips on a consistent degradation trend and rolls back.
        engine.breaker = CUSUMCircuitBreaker(threshold_sigma=0.5, min_trades=15)
        baseline_weights = dict(engine.hedge.weights)
        engine.hedge.weights = {"momentum": 0.9, "orderflow": 0.05, "volatility": 0.05}
        tripped = False
        for i in range(20):
            residual = 0.2 if i % 2 == 0 else 0.1
            # live_brier = baseline + residual (calibration is degrading).
            tripped = engine.breaker.update(0.3 + residual, 0.3)
            if tripped:
                break
        assert tripped, "CUSUM should trip on a consistent degradation trend"
        # Rollback restores baseline weights.
        engine._rollback_to_baseline()
        assert engine.hedge.weights == baseline_weights


if __name__ == "__main__":
    import sys

    failures = 0
    tests = sorted((n, f) for n, f in globals().items() if n.startswith("test_") and callable(f))
    for name, fn in tests:
        try:
            fn()
            print(f"PASS {name}")
        except AssertionError as exc:  # noqa: PERF203
            failures += 1
            print(f"FAIL {name}: {exc}")
        except Exception as exc:  # noqa: BLE001
            failures += 1
            print(f"ERROR {name}: {exc!r}")
    print(f"\n{len(tests) - failures} passed, {failures} failed")
    sys.exit(1 if failures else 0)
