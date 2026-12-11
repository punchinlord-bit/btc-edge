"""Acceptance tests for the Shark-bot calibrated-edge engine + strategy telemetry.

Covers the acceptance criteria from the production-upgrade task:

1. Live ``edge-diag`` longshot regression (both sample rows reject as longshots).
2. Hard ``<5c`` anti-longshot invariant under fuzz.
3. Genuine mid-book mispricing still trades.
4. Wide/empty book rejection.
5. Two-tick confirmation (1 tick no-fire, 2 consecutive fire, failed resets).
6. Per-strategy attribution + auto-demotion kill switch.
7. (Full suite runs separately via ``pytest -q``.)
"""

from __future__ import annotations

from types import SimpleNamespace

import pytest

from btc_edge.ml.calibration import (
    ConfirmationTracker,
    estimate_taker_fee,
    evaluate_calibrated_edge,
)
from btc_edge.ml.shadow_ledger import Brain, ShadowLedger
from btc_edge.strategies.cross_venue import cross_venue_signal


# --- 1. Live edge-diag longshot regression -----------------------------------
def test_longshot_regression_rejects_both_sample_rows():
    d1 = evaluate_calibrated_edge(0.2565, 0.0100, 0.0135)
    d2 = evaluate_calibrated_edge(0.3300, 0.0100, 0.0115)
    assert d1.should_trade is False
    assert d1.reject_reason == "longshot_floor"
    assert d2.should_trade is False
    assert d2.reject_reason == "longshot_floor"


# --- 2. Hard <5c invariant ---------------------------------------------------
@pytest.mark.parametrize("ask", [round(0.005 + i * 0.001, 4) for i in range(0, 45)])
def test_hard_longshot_invariant_never_buys_below_5c(ask):
    # model_prob is a near-certain 0.99; the ONLY thing that matters is that the
    # book asks below the hard 5c floor, so this must ALWAYS reject.
    d = evaluate_calibrated_edge(0.99, max(0.001, ask - 0.005), ask,
                                 longshot_floor=0.0)  # even a zero config floor can't lower it
    assert d.should_trade is False
    assert ask < 0.05


def test_config_cannot_override_hard_floor():
    # longshot_floor=0.01 (below the hard 5c floor) must still reject a 3c ask.
    d = evaluate_calibrated_edge(0.99, 0.02, 0.03, longshot_floor=0.01)
    assert d.should_trade is False
    assert d.reject_reason == "longshot_floor"


# --- 3. Genuine mid-book mispricing ------------------------------------------
def test_genuine_mid_book_mispricing_trades():
    d = evaluate_calibrated_edge(0.68, 0.49, 0.50)
    assert d.should_trade is True
    assert d.reject_reason == ""
    assert 0.55 < d.calibrated_prob < 0.65
    assert d.fee_adjusted_ev > 0.04
    assert 0.0 < d.kelly_fraction <= 0.15


# --- 4. Wide / empty book rejection ------------------------------------------
@pytest.mark.parametrize("bid,ask", [(0.01, 0.99), (0.20, 0.60)])
def test_wide_or_empty_book_rejected(bid, ask):
    d = evaluate_calibrated_edge(0.5, bid, ask)
    assert d.should_trade is False
    assert d.reject_reason == "wide_or_empty_book"


def test_empty_book_zero_bid_rejected():
    d = evaluate_calibrated_edge(0.5, 0.0, 1.0)
    assert d.should_trade is False
    assert d.reject_reason == "stale_or_missing_orderbook"


# --- 5. Two-tick confirmation -------------------------------------------------
def test_confirmation_two_ticks():
    tracker = ConfirmationTracker(confirmation_ticks=2)
    # First qualifying tick: does NOT fire.
    assert tracker.register("k", True) is False
    # Second consecutive qualifying tick: DOES fire.
    assert tracker.register("k", True) is True
    # A third (still qualifying) also fires (already >= threshold).
    assert tracker.register("k", True) is True


def test_confirmation_failed_tick_resets_counter():
    tracker = ConfirmationTracker(confirmation_ticks=2)
    assert tracker.register("k", True) is False  # count 1
    assert tracker.register("k", False) is False  # resets to 0
    assert tracker.count("k") == 0
    assert tracker.register("k", True) is False  # back to count 1
    assert tracker.register("k", True) is True  # count 2 -> fires


def test_confirmation_keys_are_independent():
    tracker = ConfirmationTracker(confirmation_ticks=2)
    assert tracker.register("a", True) is False
    assert tracker.register("b", True) is False
    assert tracker.register("a", True) is True
    assert tracker.register("b", True) is True


# --- 6. Per-strategy attribution + kill switch --------------------------------
def _make_pair(tmp_path):
    ledger = ShadowLedger(str(tmp_path / "brain_state.json"))
    brain = Brain(ledger)
    return ledger, brain


def _record_settled(brain, strategy_id, market_id, prob, book_mid, won, cost=1.0):
    dec = SimpleNamespace(
        mode="SHADOW", approved=True, reason="t", side="up",
        entry_price=0.5, contracts=2, cost_dollars=cost, net_edge=0.1,
    )
    brain.record_decision(
        market_id, "kalshi", {}, dec, prob,
        strategy_id=strategy_id, calibrated_prob=prob, book_mid=book_mid,
    )
    brain.settle(market_id, 1 if won else 0)


def test_strategy_kill_switch_demotes_only_the_loser(tmp_path):
    ledger, brain = _make_pair(tmp_path)
    # 50 losing, poorly-calibrated crowd_follow trades (prob 0.9, book 0.1, lose).
    for i in range(50):
        _record_settled(brain, "crowd_follow", f"cf{i}", 0.9, 0.1, won=False)
    # 50 winning, well-calibrated shark_core trades (prob 0.9, book 0.9, win).
    for i in range(50):
        _record_settled(brain, "shark_core", f"sc{i}", 0.9, 0.9, won=True)

    healthy_cf, reason_cf = ledger.check_strategy_health("crowd_follow")
    healthy_sc, reason_sc = ledger.check_strategy_health("shark_core")

    assert healthy_cf is False
    assert reason_cf  # non-empty reason
    assert healthy_sc is True
    assert reason_sc == "healthy"


def test_strategy_health_insufficient_windows_is_healthy(tmp_path):
    ledger, brain = _make_pair(tmp_path)
    _record_settled(brain, "shark_core", "m1", 0.6, 0.5, won=True)
    healthy, reason = ledger.check_strategy_health("shark_core")
    assert healthy is True
    assert "insufficient" in reason


# --- Bonus: fee model + cross-venue signal ------------------------------------
def test_taker_fee_kalshi_parabolic_capped():
    # Shared Kalshi quadratic fee with the per-order cent round-up (one contract):
    # 0.07 * 0.5 * 0.5 = 1.75c -> 2c.
    assert estimate_taker_fee("kalshi", 0.5) == pytest.approx(0.02, abs=1e-9)
    # At the tails the parabolic fee is tiny (a single cent after round-up).
    assert estimate_taker_fee("kalshi", 0.01) == pytest.approx(0.01, abs=1e-9)
    assert estimate_taker_fee("kalshi", 0.01) < estimate_taker_fee("kalshi", 0.5)
    # Never above 2c on one contract; the alt engines share the same curve.
    assert estimate_taker_fee("kalshi", 0.5) <= 0.02
    assert estimate_taker_fee("kalshi_eth", 0.5) == estimate_taker_fee("kalshi", 0.5)


def test_taker_fee_polymarket_flat_buffer():
    assert estimate_taker_fee("polymarket", 0.3) == pytest.approx(0.01)


def test_cross_venue_signal_directions():
    # Polymarket richer -> Kalshi "yes" underpriced.
    assert cross_venue_signal(0.40, 0.50).side == "yes"
    # Polymarket poorer -> Kalshi "no" underpriced.
    assert cross_venue_signal(0.50, 0.40).side == "no"
    # Inside the buffer -> no trade.
    assert cross_venue_signal(0.48, 0.50).side is None
    # No Polymarket feed -> no trade.
    assert cross_venue_signal(0.50, None).side is None


# --- Audit 1: shadow settlement wiring ---------------------------------------
def test_shadow_fill_market_id_matches_settlement_key(tmp_path):
    """A shadow fill must settle under the EXACT key ``_settle_window`` uses.

    Regression: the loop recorded fills under ``{venue}-{window_ts}`` but settled
    under ``{venue}-{tf}-{window_ts}``, so shadow entries were never resolved and
    their rolling Brier/PnL never updated.
    """
    from btc_edge.config import load_settings
    from btc_edge.execution.trading_loop import TradingLoop
    from btc_edge.ml.shadow_ledger import Brain, ShadowLedger
    from btc_edge.strategies.base import MarketContext
    from btc_edge.web.app import EngineState
    from btc_edge.web.live_feed import LiveMarketFeed

    state = EngineState()
    loop = TradingLoop(state, load_settings(), LiveMarketFeed(state))
    loop._shadow_ledger = ShadowLedger(str(tmp_path / "brain_state.json"))
    loop._shadow_brain = Brain(loop._shadow_ledger)

    ctx = MarketContext(
        venue="kalshi", timeframe_seconds=900, window_ts=1_700_000_000,
        window_open_price=100_000.0, current_spot=100_500.0, time_remaining=600.0,
        contract_price=0.5, prob_estimate=0.68, window_delta_pct=0.5,
        option_implied_prob=0.6, book_imbalance=0.0, micro_acceleration=0.0,
        regime="CHOP", bids=[(0.49, 10.0)], asks=[(0.50, 10.0)],
    )
    decision = loop._calibrated_edge_for_side(ctx, "kalshi", "up")
    loop._shadow_record_fill(ctx, "kalshi", 900, "cross_venue", "up", 0.50, 0.68, decision)

    market_id = "kalshi-900-1700000000"
    assert len(loop._shadow_ledger.get_unsettled(market_id)) == 1

    loop._shadow_brain.settle(market_id, 1)  # "up" wins
    sm = loop._shadow_ledger.state["strategyMetrics"]["cross_venue"]
    assert sm["resolved"] == 1
    assert sm["brier_count"] == 1
    assert sm["book_brier_count"] == 1
    assert sm["net_pnl"] > 0  # winning fill -> positive paper PnL


# --- Audit 2: runtime kill-switch enforcement ---------------------------------
def test_enforce_strategy_health_guards_demotes_tripped_core(tmp_path):
    from btc_edge.config import load_settings
    from btc_edge.execution.trading_loop import TradingLoop
    from btc_edge.ml.shadow_ledger import Brain, ShadowLedger
    from btc_edge.web.app import EngineState
    from btc_edge.web.live_feed import LiveMarketFeed

    state = EngineState()
    loop = TradingLoop(state, load_settings(), LiveMarketFeed(state))
    loop._shadow_ledger = ShadowLedger(str(tmp_path / "brain_state.json"))
    loop._shadow_brain = Brain(loop._shadow_ledger)

    for i in range(50):
        dec = SimpleNamespace(
            mode="SHADOW", approved=True, reason="t", side="up",
            entry_price=0.5, contracts=2, cost_dollars=1.0, net_edge=0.1,
        )
        loop._shadow_brain.record_decision(
            f"sc{i}", "kalshi", {}, dec, 0.9,
            strategy_id="shark_core", calibrated_prob=0.9, book_mid=0.1,
        )
        loop._shadow_brain.settle(f"sc{i}", 0)  # lose

    assert "shark_core" not in loop._health_demoted
    loop._enforce_strategy_health_guards()
    assert "shark_core" in loop._health_demoted


def test_health_demotion_blocks_core_buys(tmp_path):
    from btc_edge.config import load_settings
    from btc_edge.execution.trading_loop import TradingLoop
    from btc_edge.strategies.base import MarketContext, StrategyDecision
    from btc_edge.web.app import EngineState
    from btc_edge.web.live_feed import LiveMarketFeed

    state = EngineState()
    loop = TradingLoop(state, load_settings(), LiveMarketFeed(state))
    loop._health_demoted.add("shark_core")

    ctx = MarketContext(
        venue="kalshi", timeframe_seconds=900, window_ts=1_700_000_000,
        window_open_price=100_000.0, current_spot=100_500.0, time_remaining=600.0,
        contract_price=0.5, prob_estimate=0.68, window_delta_pct=0.5,
        option_implied_prob=0.6, book_imbalance=0.0, micro_acceleration=0.0,
        regime="CHOP", bids=[(0.49, 10.0)], asks=[(0.50, 10.0)],
    )
    buy = StrategyDecision(
        strategy="late_scalp", side="up", action="buy", price=0.5, size=1.0,
        order_type="taker", reason="r", prob_estimate=0.68, ev_estimate=0.1,
    )
    sell = StrategyDecision(
        strategy="position_manager", side="up", action="sell", price=0.5, size=1.0,
        order_type="taker", reason="r", prob_estimate=0.5, ev_estimate=0.0,
    )
    kept = loop._apply_calibrated_edge_gate([buy, sell], ctx, "kalshi", 900)
    assert all(d.action != "buy" for d in kept)
    assert any(d.action == "sell" for d in kept)


# --- Audit 3: None / thin-book safety -----------------------------------------
def test_evaluate_calibrated_edge_none_inputs_clean_reject():
    d = evaluate_calibrated_edge(None, None, None)
    assert d.should_trade is False
    assert d.reject_reason == "stale_or_missing_orderbook"


def test_evaluate_calibrated_edge_none_model_prob():
    d = evaluate_calibrated_edge(None, 0.0, 0.0)
    assert d.should_trade is False
    assert d.reject_reason == "stale_or_missing_orderbook"


def test_cross_venue_signal_none_mid():
    assert cross_venue_signal(None, 0.5).side is None


