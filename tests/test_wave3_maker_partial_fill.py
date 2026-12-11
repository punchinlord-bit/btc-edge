"""Wave 3: Shark maker partial fills are never dropped as "unfilled".

A partially-filled post-only order that is then cancelled (partial in the poll
loop, spot-abort, or TTL) must come back as ``maker_filled`` with the ACTUAL
``filled_count`` so the caller records the real position and does NOT fall back
to a full-size taker order (which would double the position).
"""

from __future__ import annotations

import time

from btc_edge.config import load_settings
from btc_edge.execution.trading_loop import TradingLoop
from btc_edge.web.app import EngineState
from btc_edge.web.live_feed import LiveMarketFeed


class _Decision:
    side = "up"
    price = 0.40


class _FakeKalshi:
    """Scripted Kalshi: ``before_cancel`` / ``after_cancel`` order payloads (V2 shape)."""

    def __init__(self, before_cancel: dict, after_cancel: dict, on_place=None) -> None:
        self.before_cancel = before_cancel
        self.after_cancel = after_cancel
        self.on_place = on_place
        self.cancelled = False
        self.place_calls: list[dict] = []

    async def place_order(self, **kwargs) -> dict:
        self.place_calls.append(kwargs)
        if self.on_place is not None:
            self.on_place()
        return {"order": {"order_id": "mk-1", "status": "resting"}}

    async def get_order(self, order_id: str) -> dict:
        return {"order": dict(self.after_cancel if self.cancelled else self.before_cancel)}

    async def cancel_order(self, order_id: str) -> dict:
        self.cancelled = True
        return {"order": {"order_id": order_id, "status": "canceled"}}


def _loop(fake: _FakeKalshi) -> tuple[TradingLoop, EngineState]:
    state = EngineState()
    loop = TradingLoop(state, load_settings(), LiveMarketFeed(state))
    loop.router.kalshi_client = fake
    state.kalshi_market = {"ticker": "KXBTC15M-26DEC111200-00"}
    state.btc_price = 90_000.0
    state.spot_ts["kalshi"] = time.time()
    return loop, state


async def test_partial_fill_in_poll_cancels_remainder_and_reports_actual_count():
    fake = _FakeKalshi(
        before_cancel={"order_id": "mk-1", "status": "resting", "fill_count_fp": "2.00",
                       "remaining_count_fp": "3.00"},
        after_cancel={"order_id": "mk-1", "status": "canceled", "fill_count_fp": "2.00",
                      "remaining_count_fp": "0.00"},
    )
    loop, _ = _loop(fake)
    res = await loop._place_maker_entry_unlocked("kalshi", _Decision(), size=5.0)
    assert fake.cancelled, "the unfilled remainder must be cancelled"
    assert res["mode"] == "maker_filled"
    assert res["filled_count"] == 2
    assert not res.get("confirmed_unfilled")
    assert len(fake.place_calls) == 1  # no chase order


async def test_spot_abort_after_partial_fill_is_recorded_not_dropped():
    holder: dict = {}

    def _move_spot_against() -> None:
        holder["state"].btc_price = 90_000.0 * 0.99  # -1% vs an "up" maker bid

    fake = _FakeKalshi(
        before_cancel={"order_id": "mk-1", "status": "resting", "fill_count_fp": "0.00"},
        after_cancel={"order_id": "mk-1", "status": "canceled", "fill_count_fp": "3.00",
                      "remaining_count_fp": "0.00"},
        on_place=_move_spot_against,
    )
    loop, state = _loop(fake)
    holder["state"] = state
    res = await loop._place_maker_entry_unlocked("kalshi", _Decision(), size=5.0)
    assert fake.cancelled
    assert res["mode"] == "maker_filled"
    assert res["filled_count"] == 3


async def test_cancel_with_confirmed_zero_fill_stays_unfilled():
    fake = _FakeKalshi(
        before_cancel={"order_id": "mk-1", "status": "resting", "fill_count_fp": "0.00"},
        after_cancel={"order_id": "mk-1", "status": "canceled", "fill_count_fp": "0.00",
                      "remaining_count_fp": "0.00"},
    )
    loop, _ = _loop(fake)
    res = await loop._maker_after_cancel(fake, "mk-1", 0.39, "maker_ttl_canceled")
    assert res["mode"] == "maker_ttl_canceled"
    assert "filled_count" not in res


async def test_stale_spot_is_a_skip_not_a_taker_fallback():
    """A stale feed must stand the Shark aside: the maker result carries a
    skip_reason (the router's no-fallback branch) and nothing is transmitted."""
    fake = _FakeKalshi(before_cancel={}, after_cancel={})
    loop, state = _loop(fake)
    state.spot_ts["kalshi"] = time.time() - 60.0  # 60s-old tick
    res = await loop._place_maker_entry_unlocked("kalshi", _Decision(), size=5.0)
    assert res["skip_reason"] == "stale_spot_feed"
    assert res["confirmed_unfilled"] is True
    assert fake.place_calls == []
