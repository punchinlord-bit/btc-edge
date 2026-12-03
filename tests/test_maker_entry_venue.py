"""Regression: the Kalshi maker entry must use the venue's own ticker + spot,
not the hardcoded BTC (KXBTC15M / btc_price) values.

Before the fix, ETH/SOL maker orders were sent to ``KXBTC15M`` with the altcoin
price, causing Kalshi ``post only cross`` / ``invalid_price`` rejections.
"""

from __future__ import annotations

import time

import pytest

from btc_edge.config import load_settings
from btc_edge.execution.trading_loop import TradingLoop
from btc_edge.web.app import EngineState
from btc_edge.web.live_feed import LiveMarketFeed


class _FakeKalshi:
    def __init__(self) -> None:
        self.place_calls: list[dict] = []

    async def place_order(self, **kwargs) -> dict:
        self.place_calls.append(kwargs)
        return {"order_id": "fake-123"}

    async def get_order(self, order_id: str) -> dict:
        return {"status": "canceled"}

    async def cancel_order(self, order_id: str) -> dict:
        return {}


class _Decision:
    side = "up"
    price = 0.40


async def test_maker_entry_uses_venue_ticker_and_spot():
    state = EngineState()
    settings = load_settings()
    loop = TradingLoop(state, settings, LiveMarketFeed(state))

    fake = _FakeKalshi()
    loop.router.kalshi_client = fake

    # SOL venue: its own market ticker + SOL spot.
    state.kalshi_sol_market = {"ticker": "KXSOL15M-26NOV051600"}
    state.sol_price = 150.0
    state.btc_price = 90_000.0  # must NOT be used for the SOL anti-snipe guard
    # Fresh spot-feed gate: the maker-entry stale-feed kill-switch must pass.
    state.spot_ts["kalshi"] = time.time()

    result = await loop._place_maker_entry("kalshi_sol", _Decision(), size=1.0)

    assert result["mode"] == "maker_ttl_canceled"
    assert fake.place_calls, "place_order was never called"
    call = fake.place_calls[0]
    # The fix: the SOL maker order goes to the SOL ticker, not KXBTC15M.
    assert call["ticker"] == "KXSOL15M-26NOV051600"
    assert call["side"] == "yes"
    assert call["price"] == pytest.approx(0.39)  # 0.40 - 0.01 post-only improvement


async def test_maker_entry_eth_ticker():
    state = EngineState()
    settings = load_settings()
    loop = TradingLoop(state, settings, LiveMarketFeed(state))

    fake = _FakeKalshi()
    loop.router.kalshi_client = fake

    state.kalshi_eth_market = {"ticker": "KXETH15M-26NOV051600"}
    state.eth_price = 2450.0
    # Fresh spot-feed gate: the maker-entry stale-feed kill-switch must pass.
    state.spot_ts["kalshi"] = time.time()

    result = await loop._place_maker_entry("kalshi_eth", _Decision(), size=1.0)

    assert result["mode"] == "maker_ttl_canceled"
    assert fake.place_calls[0]["ticker"] == "KXETH15M-26NOV051600"
