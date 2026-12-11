"""The Shark taker path fails CLOSED on a stale spot feed."""

from __future__ import annotations

import time

from btc_edge.config import load_settings
from btc_edge.execution.trading_loop import TradingLoop
from btc_edge.strategies.base import StrategyDecision
from btc_edge.web.app import EngineState
from btc_edge.web.live_feed import LiveMarketFeed


def _d(action="buy"):
    return StrategyDecision(strategy="shark_core", side="up", action=action, price=0.40,
                            size=1.0, order_type="taker", reason="t", prob_estimate=0.6,
                            ev_estimate=0.1)


def _loop():
    state = EngineState()
    return TradingLoop(state, load_settings(), LiveMarketFeed(state)), state


def test_stale_spot_blocks_kalshi_taker_buy_with_reason_code():
    loop, state = _loop()
    state.spot_ts["kalshi"] = time.time() - 60.0
    assert loop._taker_blocked_by_stale_spot("kalshi", _d()) is True
    assert state.bot_status["kalshi"] == "SKIP: stale_spot_feed"


def test_fresh_spot_and_non_buys_pass():
    loop, state = _loop()
    state.spot_ts["kalshi"] = time.time()
    assert loop._taker_blocked_by_stale_spot("kalshi", _d()) is False
    state.spot_ts["kalshi"] = time.time() - 60.0
    assert loop._taker_blocked_by_stale_spot("kalshi", _d("sell")) is False  # exits never blocked
    assert loop._taker_blocked_by_stale_spot("polymarket", _d()) is False


def test_missing_spot_timestamp_is_stale():
    loop, state = _loop()
    state.spot_ts.pop("kalshi", None)
    assert loop._taker_blocked_by_stale_spot("kalshi", _d()) is True
