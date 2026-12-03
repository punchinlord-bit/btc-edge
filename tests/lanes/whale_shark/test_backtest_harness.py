"""Phase 2 verification: walk-forward isolation, permutation p-value, fee rounding."""
from __future__ import annotations

import math

from btc_edge.execution.execution_guards import exact_taker_fee_cents
from btc_edge.lanes.whale_shark.research.backtest_harness import (
    PERMUTATION_SIGNIFICANCE,
    evaluate_edge,
    maker_fee_cents,
    signal_pnl_cents,
    walk_forward_folds,
)
from btc_edge.lanes.whale_shark.research.edges.base import (
    EdgeAvailability,
    EdgeSignal,
)


# ---- walk-forward isolation ------------------------------------------------
def test_walk_forward_no_lookahead_and_contiguous():
    folds = walk_forward_folds(1000, n_folds=5, min_train=50)
    assert folds, "expected folds"
    prev_test_hi = None
    for (tr_lo, tr_hi, te_lo, te_hi) in folds:
        assert tr_lo == 0
        assert tr_hi == te_lo          # train strictly BEFORE test (no overlap)
        assert te_lo < te_hi
        if prev_test_hi is not None:
            assert te_lo == prev_test_hi  # contiguous, strictly forward in time
        prev_test_hi = te_hi
    assert folds[-1][3] == 1000


def test_walk_forward_too_few_rows_returns_empty():
    assert walk_forward_folds(40, n_folds=5, min_train=50) == []


# ---- fee-rounding accuracy -------------------------------------------------
def test_taker_fee_matches_execution_guards_and_rounds_up():
    assert exact_taker_fee_cents(1, 0.50) == 2  # 1.75c -> ceil 2c
    sig = EdgeSignal(1, "BTC", 0.0, "yes", 0.50, outcome=1, is_maker=False)
    assert signal_pnl_cents(sig, maker_rate=0.0) == 48.0  # 100 - 50 - 2


def test_maker_fee_zero_when_post_only():
    assert maker_fee_cents(10, 0.50, 0.0) == 0
    sig = EdgeSignal(1, "BTC", 0.0, "yes", 0.50, outcome=1, is_maker=True)
    assert signal_pnl_cents(sig, maker_rate=0.0) == 50.0


def test_maker_fee_parameterized_rounds_up():
    fee = maker_fee_cents(1, 0.50, 0.07)
    assert fee == math.ceil(0.07 * 1 * 0.5 * 0.5 * 100.0 - 1e-9)
    assert fee == 2


def test_loss_pnl_is_negative_entry_minus_fee():
    sig = EdgeSignal(1, "BTC", 0.0, "yes", 0.60, outcome=0, is_maker=False)
    fee = exact_taker_fee_cents(1, 0.60)
    assert signal_pnl_cents(sig, maker_rate=0.0) == -60.0 - fee



# ---- permutation p-value ---------------------------------------------------
class _PerfectEdge:
    """Always-right edge: every trade wins -> real Net-EV extreme -> tiny p."""

    name = "perfect"

    def availability(self):
        return EdgeAvailability(available=True, reason="test")

    def generate(self, rows):
        return [
            EdgeSignal(int(r["window_id"]), "BTC", float(r["ts"]),
                       "yes" if r["outcome"] == 1 else "no", 0.50,
                       outcome=int(r["outcome"]), is_maker=False)
            for r in rows
        ]


class _RandomTimingEdge:
    """Trades yes on every row regardless of outcome -> spurious -> high p."""

    name = "random"

    def availability(self):
        return EdgeAvailability(available=True, reason="test")

    def generate(self, rows):
        return [
            EdgeSignal(int(r["window_id"]), "BTC", float(r["ts"]), "yes", 0.50,
                       outcome=int(r["outcome"]), is_maker=False)
            for r in rows
        ]


def _synthetic_rows(n=400):
    return [
        {"window_id": i, "asset": "BTC", "ts": float(i), "outcome": i % 2}
        for i in range(n)
    ]


def test_perfect_edge_has_significant_p_value():
    rep = evaluate_edge(_PerfectEdge(), _synthetic_rows(), n_folds=5, n_perm=300, seed=1)
    assert rep.available
    assert rep.win_rate == 1.0
    assert rep.permutation_p_value < PERMUTATION_SIGNIFICANCE


def test_random_edge_is_not_significant():
    rep = evaluate_edge(_RandomTimingEdge(), _synthetic_rows(), n_folds=5, n_perm=300, seed=1)
    assert rep.available
    assert rep.permutation_p_value >= PERMUTATION_SIGNIFICANCE


def test_permutation_p_value_is_bounded_and_never_zero():
    rep = evaluate_edge(_PerfectEdge(), _synthetic_rows(), n_perm=50, seed=7)
    assert 0.0 < rep.permutation_p_value <= 1.0


def test_determinism_same_seed_same_result():
    rows = _synthetic_rows()
    a = evaluate_edge(_RandomTimingEdge(), rows, n_perm=100, seed=42)
    b = evaluate_edge(_RandomTimingEdge(), rows, n_perm=100, seed=42)
    assert a.permutation_p_value == b.permutation_p_value


# ---- skipped edges fabricate nothing ---------------------------------------
class _UnavailableEdge:
    name = "unavailable"

    def availability(self):
        return EdgeAvailability(
            available=False, reason="missing_historical_feed: test",
            missing_feeds=("x",),
        )

    def generate(self, rows):  # pragma: no cover - never called
        raise AssertionError("generate must not run for an unavailable edge")


def test_unavailable_edge_is_skipped_with_zero_metrics():
    rep = evaluate_edge(_UnavailableEdge(), _synthetic_rows())
    assert rep.available is False
    assert rep.trades == 0
    assert rep.net_ev_per_dollar == 0.0
    assert rep.permutation_p_value == 1.0
    assert "missing_historical_feed" in rep.reason


def test_only_out_of_sample_trades_counted():
    rows = _synthetic_rows(n=300)
    rep = evaluate_edge(_RandomTimingEdge(), rows, n_folds=5, n_perm=20, seed=1)
    assert rep.trades <= 250  # min_train=50 excluded from OOS
    assert rep.fill_rate <= 250 / 300 + 1e-9
