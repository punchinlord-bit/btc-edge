"""Regression: Kalshi's new ``position_fp`` position shape (signed fixed-point).

Kalshi changed ``/portfolio/positions`` from ``yes``/``no``/``position`` (integer
counts) to ``position_fp`` (a signed fixed-point STRING: positive = YES, negative
= NO). Every consumer that still read the old fields returned "no_open_position",
so the whale exit/flip silently failed on ALL wallets. This test proves the new
shape resolves to the correct (side, qty) and the exit actually sells.
"""

from __future__ import annotations

import asyncio

from btc_edge.kings_picks.dual_executor import (
    DualKalshiExecutor,
    _position_side_and_qty,
)
from btc_edge.kings_picks.signal_parser import parse_kings_signal
from btc_edge.quartermaster.sentinel import normalize_position


def test_position_fp_positive_is_yes():
    assert _position_side_and_qty({"ticker": "X", "position_fp": "9.01"}) == ("yes", 9)


def test_position_fp_negative_is_no():
    assert _position_side_and_qty({"ticker": "X", "position_fp": "-7.00"}) == ("no", 7)


def test_position_fp_zero_is_none():
    assert _position_side_and_qty({"ticker": "X", "position_fp": "0.00"}) == (None, 0)


def test_legacy_position_field_still_works():
    assert _position_side_and_qty({"ticker": "X", "position": -5}) == ("no", 5)


def test_sentinel_normalize_position_fp():
    pos = normalize_position({"ticker": "KXBTC15M-X", "position_fp": "-7.00",
                              "total_traded_dollars": "4.90"})
    assert pos is not None
    assert pos.side == "no" and pos.count == 7
    assert pos.entry_cents == 70  # 4.90 / 7 * 100


class _FakeClient:
    def __init__(self, positions):
        self.positions = positions
        self.orders = []

    async def get_positions(self, limit=200):
        return {"market_positions": self.positions}

    async def get_orderbook(self, ticker):
        return {}

    async def create_order(self, ticker, side, action, count, price, **kwargs):
        self.orders.append((ticker, side, action, count, price, kwargs))
        return {"order": {"order_id": "o", "status": "executed", "filled_count": count}}


def test_exit_sells_position_fp_shape():
    # "Closed" with no direction + a -5.00 NO position -> the exit sells 5 NO.
    client = _FakeClient([{"ticker": "KXBTC15M-26DEC031445-45", "position_fp": "-5.00"}])
    ex = DualKalshiExecutor.__new__(DualKalshiExecutor)
    ex._exit_clients_override = {"ADMIN": client}
    ex._exit_active_ticker_override = "KXBTC15M-26DEC031445-45"
    sig = parse_kings_signal(
        "@Knight\nClosed\nMarket `KXBTC15M-26DEC031445-45`\nExit 80\u00a2"
    )
    assert sig is not None
    result = asyncio.run(ex.execute_exit_signal(sig))
    assert result["admin"]["status"] == "filled", result["admin"]
    assert result["admin"]["contracts"] == 5
    assert client.orders[0][2] == "sell"
    assert client.orders[0][1] == "no"
