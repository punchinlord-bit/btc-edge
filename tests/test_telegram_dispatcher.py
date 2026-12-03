"""Tests for the lane-aware Telegram dispatcher: inline keyboards, lane tagging,
and order-action routing across hourly (KXBTCD/KXETHD) and DEX (SOL/XRP) lanes.
"""

from __future__ import annotations

from btc_edge.lanes.lane_registry import (
    build_order_callback,
    parse_order_callback,
)
from btc_edge.ml.ollama_telegram_agent import AutonomousDeskAgent, _lane_tag


def _agent() -> AutonomousDeskAgent:
    # No bot token/chat id -> Telegram disabled, so no real HTTP is attempted.
    return AutonomousDeskAgent(telegram_bot_token="", telegram_chat_id="")


def test_lane_tag_hourly_and_dex():
    assert _lane_tag({"asset": "BTC", "timeframe": "1h"}) == "[BTC-1H]"
    assert _lane_tag({"asset": "ETH", "timeframe": "1h"}) == "[ETH-1H]"
    assert _lane_tag({"asset": "SOL", "timeframe": "dex"}) == "[SOL-DEX]"
    assert _lane_tag({"asset": "XRP", "timeframe": "dex"}) == "[XRP-DEX]"
    assert _lane_tag({"asset": "BTC"}) == "[BTC-15M]"
    assert _lane_tag({"asset": "BTC", "lane": "[BTC-1H]"}) == "[BTC-1H]"


def test_inline_keyboard_for_hourly_kxbtcd():
    agent = _agent()
    event = {
        "event_type": "TRADE_ENTRY",
        "asset": "BTC",
        "timeframe": "1h",
        "ticker": "KXBTCD-26NOV051500",
    }
    markup = agent._build_reply_markup(event)
    assert markup is not None
    rows = markup["inline_keyboard"]
    assert [r[0]["text"] for r in rows] == ["BUY YES", "BUY NO"]
    for row in rows:
        cb = parse_order_callback(row[0]["callback_data"])
        assert cb["lane"] == "[BTC-1H]"
        assert cb["ticker"] == "KXBTCD-26NOV051500"
        assert cb["side"] in ("YES", "NO")


def test_inline_keyboard_for_sol_dex():
    agent = _agent()
    event = {
        "event_type": "TRADE_ENTRY",
        "asset": "SOL",
        "timeframe": "dex",
        "ticker": "SOL-USDC",
    }
    markup = agent._build_reply_markup(event)
    assert markup is not None
    cb = parse_order_callback(markup["inline_keyboard"][0][0]["callback_data"])
    assert cb["lane"] == "[SOL-DEX]"
    assert cb["ticker"] == "SOL-USDC"


def test_no_keyboard_for_non_entry():
    agent = _agent()
    assert agent._build_reply_markup({"event_type": "ROUND_PASS", "asset": "BTC"}) is None


def test_route_order_action_sizing():
    agent = _agent()
    # DEX lane -> hard $0.10-$0.40 learning sandbox.
    r = agent.route_order_action("[SOL-DEX]", "SOL-USDC", "YES")
    assert r["venue"] == "dex"
    assert r["sizing"] == "$0.10-$0.40"
    assert r["status"] == "queued-paper"
    # Hourly kalshi lane -> standard (shared allocator) sizing.
    r2 = agent.route_order_action("[BTC-1H]", "KXBTCD-XX", "YES")
    assert r2["venue"] == "kalshi"
    assert r2["sizing"] == "standard"


def test_callback_roundtrip():
    payload = build_order_callback("[ETH-1H]", "KXETHD-XX", "NO")
    assert parse_order_callback(payload) == {"lane": "[ETH-1H]", "ticker": "KXETHD-XX", "side": "NO"}


def test_callback_parse_malformed():
    assert parse_order_callback("not-json") == {}
    assert parse_order_callback("") == {}
