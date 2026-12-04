"""Tests for the active Brain intelligence feed (BrainAdvisor)."""

from __future__ import annotations

import sqlite3

from btc_edge.ml.brain_advisor import (
    BrainAdvisor,
    RegimeContext,
    compute_regime_context,
    brier,
)


def test_compute_regime_context_empty_is_neutral():
    ctx = compute_regime_context([], [])
    assert ctx.regime == "choppy"
    assert ctx.asset_health_score == 0.5
    assert ctx.size_multiplier == 0.5
    assert ctx.n_samples == 0


def test_compute_regime_context_trending_healthy():
    # Strong win rate + low Brier -> trending, high health, high size multiplier.
    outcomes = [1, 1, 1, 0, 1, 1, 1, 1, 0, 1]  # 80% win
    briers = [0.1] * len(outcomes)
    ctx = compute_regime_context(outcomes, briers)
    assert ctx.regime in ("trending", "low_vol")
    assert ctx.asset_health_score > 0.5
    assert 0.25 <= ctx.size_multiplier <= 1.0


def test_compute_regime_context_choppy_scales_down():
    # Coin-flip + high Brier -> choppy, neutral health, reduced size.
    outcomes = [1, 0, 1, 0, 1, 0, 1, 0, 1, 0]
    briers = [0.24] * len(outcomes)
    ctx = compute_regime_context(outcomes, briers)
    assert ctx.regime == "choppy"
    assert ctx.size_multiplier <= 0.5  # scaled down in chop


def test_size_multiplier_always_bounded():
    # Extreme inputs must never push the multiplier outside [0.25, 1.0].
    for outcomes in ([1] * 100, [0] * 100, [1, 0] * 50):
        ctx = compute_regime_context(outcomes, [0.0] * len(outcomes))
        assert 0.25 <= ctx.size_multiplier <= 1.0
        assert 0.0 <= ctx.asset_health_score <= 1.0


def test_brier_definition():
    assert brier(1.0, 1) == 0.0
    assert brier(0.0, 1) == 1.0
    assert abs(brier(0.5, 1) - 0.25) < 1e-9


def test_brain_advisor_reads_tmp_db(tmp_path):
    db = str(tmp_path / "brain.db")
    con = sqlite3.connect(db)
    con.execute(
        "CREATE TABLE window_outcomes (window_id INTEGER, asset TEXT, outcome INTEGER, brier_score REAL)"
    )
    for i in range(120):
        con.execute(
            "INSERT INTO window_outcomes VALUES (?,?,?,?)",
            (i, "BTC", 1 if i % 2 == 0 else 0, 0.1),
        )
    con.commit()
    con.close()

    advisor = BrainAdvisor(db_path=db, cache_ttl_sec=0.0)
    ctx = advisor.get_regime_context("BTC")
    assert isinstance(ctx, RegimeContext)
    assert ctx.n_samples > 0
    # Cache hit: same object identity on second call within TTL.
    advisor.cache_ttl_sec = 60.0
    ctx2 = advisor.get_regime_context("BTC")
    assert ctx2 is ctx


def test_brain_advisor_missing_db_returns_neutral():
    advisor = BrainAdvisor(db_path="/nonexistent/path.db")
    ctx = advisor.get_regime_context("BTC")
    assert ctx.n_samples == 0
    assert ctx.regime == "choppy"
