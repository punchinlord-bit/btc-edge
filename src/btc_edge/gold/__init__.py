"""Kalshi Gold event-contract lane: pure quant, shadow training, mechanics.

This package is deliberately split so the quant core carries **no I/O** and can be
verified deterministically in CI:

* :mod:`btc_edge.gold.gold_quant`   -- pure math (Hurst / variance ratio / lead-lag /
  theta-vs-serial decomposition / exact Kalshi fee / net EV / kill criteria).
* :mod:`btc_edge.gold.gold_shadow`  -- shadow-only trainer + Telegram arm button.
  It NEVER places an order.

Section 1 of the audit (`market_mechanics_and_quant_validation`) is implemented
here and exercised by ``scripts/verify_gold_edge.py`` and
``tests/test_verify_gold_edge.py``.
"""

from __future__ import annotations

from btc_edge.gold.gold_quant import (
    DIRECT_MEMBER_PRECISION,
    FCM_MEMBER_PRECISION,
    GOLD_15M_MECHANICS,
    GOLD_HOURLY_MECHANICS,
    GOLD_SERIES_15M,
    GOLD_SERIES_DXY,
    GOLD_SERIES_HOURLY,
    GOLD_SERIES_MONTHLY,
    GOLD_SERIES_YEAR_END,
    GOLD_SETTLEMENT_SOURCE,
    MARKOV_ALPHA,
    BachelierPoint,
    GoldEdgeVerdict,
    GoldMechanics,
    KillCriteria,
    LeadLag,
    MarkovPersistence,
    RunsTest,
    ThetaDecomposition,
    VarianceRatio,
    autocorrelation,
    bachelier_digital,
    bachelier_profile,
    bachelier_z,
    binary_markov,
    binary_theta,
    decompose_theta_vs_serial,
    evaluate_gold_edge,
    gold_tick_for,
    hurst_exponent,
    kalshi_fee_exact,
    kalshi_fee_legacy,
    lead_lag_corr,
    log_returns,
    net_ev,
    realized_sigma,
    runs_test,
    variance_ratio,
    variance_ratio_z,
)

__all__ = [
    "BachelierPoint",
    "DIRECT_MEMBER_PRECISION",
    "FCM_MEMBER_PRECISION",
    "GOLD_15M_MECHANICS",
    "GOLD_HOURLY_MECHANICS",
    "GOLD_SERIES_15M",
    "GOLD_SERIES_DXY",
    "GOLD_SERIES_HOURLY",
    "GOLD_SERIES_MONTHLY",
    "GOLD_SERIES_YEAR_END",
    "GOLD_SETTLEMENT_SOURCE",
    "GoldEdgeVerdict",
    "GoldMechanics",
    "KillCriteria",
    "LeadLag",
    "MARKOV_ALPHA",
    "MarkovPersistence",
    "RunsTest",
    "ThetaDecomposition",
    "VarianceRatio",
    "autocorrelation",
    "bachelier_digital",
    "bachelier_profile",
    "bachelier_z",
    "binary_markov",
    "binary_theta",
    "decompose_theta_vs_serial",
    "evaluate_gold_edge",
    "gold_tick_for",
    "hurst_exponent",
    "kalshi_fee_exact",
    "kalshi_fee_legacy",
    "lead_lag_corr",
    "log_returns",
    "net_ev",
    "realized_sigma",
    "runs_test",
    "variance_ratio",
    "variance_ratio_z",
]
