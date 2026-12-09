"""Circuit breakers: stale feed, anchor, size cap, drawdown, rate-limit, fail-closed."""
from __future__ import annotations

import pytest

from btc_edge.lanes.whale_shark.circuit_breakers import (
    REASON_ANCHOR_MISMATCH,
    REASON_ANCHOR_UNVERIFIED,
    REASON_BREAKER_EXCEPTION,
    REASON_DAILY_DRAWDOWN,
    REASON_HALTED,
    REASON_MAX_CONCURRENT_EXPOSURE,
    REASON_MAX_POSITION_SIZE,
    REASON_RATE_LIMITED,
    REASON_STALE_FEED,
    REASON_WALLET_DESYNC,
    RateLimitTracker,
    WhaleSharkCircuitBreakers,
)
from btc_edge.lanes.whale_shark.config import WhaleSharkConfig
from btc_edge.lanes.whale_shark.guards import WhaleSharkGuards
from btc_edge.lanes.whale_shark.state_machine import PositionRecord, PositionStateStore

from ._engine_helpers import NOW, FakeFeeds, locked_anchor, pending_anchor


def _breakers(tmp_path=None, **kw) -> WhaleSharkCircuitBreakers:
    cfg = WhaleSharkConfig()
    store = PositionStateStore(tmp_path / "s.db") if tmp_path is not None else None
    return WhaleSharkCircuitBreakers(cfg, WhaleSharkGuards(cfg), state_store=store, **kw)


def _pre(b: WhaleSharkCircuitBreakers, **over):
    args = {"live_feeds": FakeFeeds(True), "anchor": locked_anchor(), "window_id": "W1",
            "additional_contracts": 10, "venue": "kalshi", "asset": "BTC",
            "wallet_balance": 1000.0, "order_cost_usd": 5.0, "now": NOW}
    args.update(over)
    return b.run_pretrade(**args)


def test_all_clear():
    assert _pre(_breakers()).ok


def test_stale_feed_and_missing_feeds_fail_closed():
    b = _breakers()
    assert _pre(b, live_feeds=FakeFeeds(False)).reason == REASON_STALE_FEED
    assert _pre(b, live_feeds=None).reason == REASON_STALE_FEED

    class Raising:
        def feeds_fresh(self, now=None):
            raise OSError("socket")

    assert _pre(b, live_feeds=Raising()).reason == REASON_BREAKER_EXCEPTION


def test_strike_anchor_unverified_and_mismatch():
    b = _breakers(anchor_mismatch_tolerance_usd=25.0)
    assert _pre(b, anchor=None).reason == REASON_ANCHOR_UNVERIFIED
    assert _pre(b, anchor=pending_anchor()).reason == REASON_ANCHOR_UNVERIFIED
    assert _pre(b, live_mid_usd=60010.0).ok
    assert _pre(b, live_mid_usd=60100.0).reason == REASON_ANCHOR_MISMATCH


def test_max_position_size_counts_existing_window_exposure(tmp_path):
    b = _breakers(tmp_path, max_contracts_per_window=50)
    b.state_store.upsert(PositionRecord(
        client_order_id="x", window_id="W1", asset="BTC", side="yes",
        requested_qty=45, created_at=1.0, updated_at=1.0))
    assert _pre(b, additional_contracts=5).ok
    assert _pre(b, additional_contracts=6).reason == REASON_MAX_POSITION_SIZE
    assert _pre(b, additional_contracts=6, window_id="OTHER").ok


def test_daily_drawdown_kill_switch_and_exposure_cap():
    b = _breakers()
    b.guards.record_equity(1000.0, int(NOW))
    assert _pre(b, order_cost_usd=100.01).reason == REASON_MAX_CONCURRENT_EXPOSURE
    b.guards.record_pnl(-200.0, int(NOW))  # 20% > 15% cap
    assert _pre(b).reason == REASON_DAILY_DRAWDOWN


def test_rate_limit_backoff_is_exponential_capped_and_honours_retry_after():
    t = RateLimitTracker(base_backoff_sec=1.0, max_backoff_sec=5.0, max_consecutive_failures=3)
    assert [t.record_failure(now=0.0) for _ in range(4)] == [1.0, 2.0, 4.0, 5.0]
    assert t.tripped_open()
    assert t.should_block(now=1.0) and not t.should_block(now=6.0)
    assert t.record_failure(now=10.0, retry_after=30.0) == 30.0
    t.record_success()
    assert not t.should_block(now=10.0) and not t.tripped_open()


def test_rate_limit_blocks_pretrade():
    b = _breakers()
    b.rate_limiter.record_failure(now=NOW)
    assert _pre(b).reason == REASON_RATE_LIMITED
    assert _pre(b, now=NOW + 5).ok


def test_wallet_sync_guard():
    b = _breakers()
    assert b.check_wallet_sync(expected_balance=100.0, observed_balance=100.005).ok
    assert b.check_wallet_sync(expected_balance=100.0, observed_balance=99.0).reason == REASON_WALLET_DESYNC
    assert b.check_wallet_sync(expected_balance=100.0, observed_balance=None).reason == REASON_WALLET_DESYNC


def test_unexpected_exception_halts_lane_fail_closed():
    class BadAnchor:
        @property
        def usable(self):
            raise RuntimeError("corrupt anchor")

    b = _breakers()
    res = _pre(b, anchor=BadAnchor())
    assert res.reason == REASON_BREAKER_EXCEPTION and b.is_halted
    assert _pre(b).reason == REASON_HALTED  # stays closed even with good inputs
    b.clear_halt()
    assert _pre(b).ok


@pytest.mark.parametrize("n", [0, -5])
def test_non_positive_additional_contracts_never_trip_size_cap(n):
    assert _breakers().check_max_position_size("W", n).ok
