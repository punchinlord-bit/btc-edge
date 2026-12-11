"""Kalshi V2 fixed-point payloads must never read as a zero fill on ANY lane."""

from __future__ import annotations

from btc_edge.connectors.kalshi_client import (
    _order_count,
    _order_fill_cost_dollars,
    _order_initial,
    _order_remaining,
    order_fill_snapshot,
)

V2_FILLED = {"order": {"order_id": "o-1", "status": "executed", "fill_count_fp": "3.00",
                       "remaining_count_fp": "0.00", "initial_count_fp": "3.00",
                       "taker_fill_cost_dollars": "1.6500", "maker_fill_cost_dollars": "0.0000"}}
V2_PARTIAL = {"order": {"order_id": "o-2", "status": "canceled", "fill_count_fp": "2.00",
                        "remaining_count_fp": "3.00", "initial_count_fp": "5.00"}}


def test_snapshot_reads_v2_fixed_point():
    snap = order_fill_snapshot(V2_FILLED)
    assert (snap["filled"], snap["remaining"], snap["initial"]) == (3, 0, 3)
    assert snap["avg_price"] == 0.55
    assert snap["fill_cost_dollars"] == 1.65


def test_snapshot_partial_cancel_is_never_unfilled():
    snap = order_fill_snapshot(V2_PARTIAL)
    assert snap["filled"] == 2 and snap["remaining"] == 3 and snap["status"] == "canceled"


def test_legacy_cents_fill_cost_and_ints():
    order = {"filled_count": 4, "remaining_count": 1, "count": 5,
             "taker_fill_cost": 120, "maker_fill_cost": 80}
    assert _order_fill_cost_dollars(order) == 2.0
    assert _order_initial(order) == 5 and _order_remaining(order) == 1
    assert order_fill_snapshot(order)["avg_price"] == 0.5


def test_per_leg_counts_sum_without_double_counting():
    assert _order_count({"taker_fill_count": 1, "maker_fill_count": 2}) == 3
    assert _order_count({"taker_fill_count": 1, "taker_fill_count_fp": "1.00",
                         "maker_fill_count_fp": "2.00"}) == 3
    assert _order_count({}) == 0


def test_normalized_avg_price_wins_over_cost_derivation():
    resp = {"order": {"filled_count": 2, "taker_fill_cost_dollars": "1.00"}, "avg_price": 0.48}
    assert order_fill_snapshot(resp)["avg_price"] == 0.48


def test_kings_executor_helpers_v2():
    from btc_edge.kings_picks import executor as ex

    assert ex._filled(V2_FILLED) == 3
    assert ex._remaining(V2_PARTIAL) == 3
    assert ex._avg_fill_price(V2_FILLED) == 0.55


def test_trading_loop_verified_fill_v2():
    from btc_edge.execution.trading_loop import TradingLoop

    assert TradingLoop._extract_verified_fill(V2_FILLED) == "o-1"
    assert TradingLoop._extract_verified_fill(
        {"order": {"order_id": "z", "fill_count_fp": "0.00"}}) is None


def test_whale_shark_orphan_v2_fill():
    from btc_edge.lanes.whale_shark.order_engine import _v2_filled

    assert _v2_filled({"order_id": "x", "fill_count_fp": "4.00"}) == 4


def test_hourly_sniper_remaining_v2():
    from btc_edge.execution import hourly_sniper_engine as hs

    fn = next(getattr(hs, n) for n in dir(hs)
              if n in ("_ack_meta",) and callable(getattr(hs, n)))
    meta = fn({"order": {"order_id": "a", "fill_count_fp": "1.00", "remaining_count_fp": "2.00"}})
    assert meta["filled_count"] == 1 and meta["remaining_count"] == 2
