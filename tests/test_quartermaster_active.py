"""Tests for the active Quartermaster / Sentinel wager-management logic.

Proves the Sentinel detects an open position, applies take-profit / stop-loss /
endgame exit rules, and produces a clean sell decision (the core of Phase 4).
"""

from __future__ import annotations

from types import SimpleNamespace

from btc_edge.quartermaster.sentinel import (
    PositionState,
    evaluate_exit,
    normalize_position,
    spot_is_danger,
    spot_is_winning,
)


def _book(bid: float, ask: float, depth: float = 6.0) -> SimpleNamespace:
    lvl = SimpleNamespace(size=depth)
    return SimpleNamespace(best_bid=bid, best_ask=ask, bids=[lvl], asks=[lvl])


def test_normalize_position_parses_yes_position():
    row = {
        "ticker": "KXBTC15M-25DEC24-T12345",
        "position_fp": "5",
        "yes_total_cost_dollars": "3.00",
        "market_title": "BTC up",
    }
    pos = normalize_position(row)
    assert pos is not None
    assert pos.side == "yes"
    assert pos.count == 5
    assert pos.entry_cents == 60  # $3.00 / 5 = 60c


def test_normalize_position_rejects_empty():
    assert normalize_position({}) is None
    assert normalize_position({"ticker": "", "position": 0}) is None


def test_take_profit_hard_tp():
    # Profit exits need PROFIT_CONFIRM_TICKS (3) consecutive ticks: one thin or
    # stale tick can never dump a position.
    state = PositionState()
    for _ in range(2):
        d = evaluate_exit(side="yes", count=10, entry_cents=50,
                          book=_book(0.91, 0.92), ttc_sec=120.0, state=state)
        assert d.action == "hold" and d.reason_code == "PROFIT_CONFIRMING"
    d = evaluate_exit(side="yes", count=10, entry_cents=50,
                      book=_book(0.91, 0.92), ttc_sec=120.0, state=state)
    assert d.action == "sell"
    assert d.reason_code == "PROFIT_LOCK_TP"
    assert d.sell_price_cents >= 50 + 2  # never below entry + fee buffer


def test_bailout_drawdown_after_confirm_ticks():
    state = PositionState()
    # bid collapses to 30c from a 50c entry; drawdown triggers, needs 3 confirm ticks.
    decisions = []
    for _ in range(3):
        decisions.append(
            evaluate_exit(side="yes", count=10, entry_cents=50,
                          book=_book(0.30, 0.31), ttc_sec=120.0, state=state)
        )
    assert decisions[-1].action == "sell"
    assert decisions[-1].reason_code == "BAILOUT_DRAWDOWN"


def test_endgame_coinflip_sweep():
    d = evaluate_exit(side="yes", count=10, entry_cents=50,
                      book=_book(0.50, 0.51), ttc_sec=10.0,
                      spot_adverse=True)
    assert d.action == "sell"
    assert d.reason_code == "ENDGAME_COINFLIP_SWEEP"


def test_endgame_holds_winner():
    # Near-certain winner, not in danger buffer -> hold.
    d = evaluate_exit(side="yes", count=10, entry_cents=50,
                      book=_book(0.90, 0.91), ttc_sec=10.0,
                      spot_winning=True, spot_danger=False)
    assert d.action == "hold"


def test_no_bid_holds():
    d = evaluate_exit(side="yes", count=10, entry_cents=50,
                      book=_book(0.0, 0.0), ttc_sec=120.0)
    assert d.action == "hold"
    assert d.reason_code == "NO_BID"


def test_spot_helpers():
    assert spot_is_winning("yes", 101.0, 100.0) is True
    assert spot_is_winning("no", 101.0, 100.0) is False
    assert spot_is_danger(100.0004, 100.0) is True
    assert spot_is_danger(101.0, 100.0) is False
    assert spot_is_winning("yes", None, 100.0) is None


def test_brain_regime_scales_size():
    """The Brain regime context bounds the size multiplier (Phase 4 integration)."""
    from btc_edge.ml.brain_advisor import compute_regime_context

    choppy = compute_regime_context([1, 0, 1, 0, 1, 0], [0.24] * 6)
    trending = compute_regime_context([1, 1, 1, 1, 1, 1], [0.1] * 6)
    # Chopping regimes scale down; trending regimes scale up (both bounded).
    assert choppy.size_multiplier <= trending.size_multiplier
    assert 0.25 <= choppy.size_multiplier <= 1.0
    assert 0.25 <= trending.size_multiplier <= 1.0
