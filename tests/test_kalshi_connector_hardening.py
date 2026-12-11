"""Kalshi connector hardening: P2-4 (orderbook units) + P2-5 (stale balance fallback)."""

from __future__ import annotations

import asyncio
import time

import pytest

from btc_edge.connectors.kalshi_client import KalshiClient, parse_orderbook

# --- P2-4: units come from the payload shape, never a value heuristic ----------


def test_legacy_cents_ladder_all_le_one_is_cents_not_dollars():
    # A lone 1c YES bid and a 1c NO bid (legacy integer cents).
    book = parse_orderbook({"orderbook": {"yes": [[1, 10]], "no": [[1, 5]]}}, "T")
    assert book.best_bid == pytest.approx(0.01)
    assert book.best_ask == pytest.approx(0.99)


def test_legacy_cents_ladder_mixed_values():
    book = parse_orderbook({"orderbook": {"yes": [[1, 3], [45, 10]], "no": [[50, 2]]}}, "T")
    assert book.best_bid == pytest.approx(0.45)
    assert book.best_ask == pytest.approx(0.50)


def test_v2_dollars_never_rescaled():
    book = parse_orderbook(
        {"orderbook_fp": {"yes_dollars": [["0.0100", "10.00"]], "no_dollars": [["0.9800", "4.00"]]}},
        "T",
    )
    assert book.best_bid == pytest.approx(0.01)
    assert book.best_ask == pytest.approx(0.02)


def test_legacy_fractional_dollar_ladder_still_dollars():
    book = parse_orderbook({"orderbook": {"yes": [[0.45, 10]], "no": [[0.50, 5]]}}, "T")
    assert book.best_bid == pytest.approx(0.45)
    assert book.best_ask == pytest.approx(0.50)


# --- P2-5: entries fail closed after 60s of 429s; exits never blocked ----------


class _RateLimited(Exception):
    def __init__(self) -> None:
        super().__init__("HTTP 429 Too Many Requests")
        self.status_code = 429


def _client(tmp_path, cached_cents: int, age_s: float) -> KalshiClient:
    c = KalshiClient(None, "https://example.invalid/trade-api/v2")
    c._balance_cache_path = str(tmp_path / "bal.json")
    now = time.monotonic()
    c._balance_cache = {"balance": cached_cents}
    c._balance_cache_ts = now - age_s
    c._cached_balance_cents = cached_cents
    c._cached_balance_ts = now - age_s
    c._in_flight_order_cents = 0

    async def _always_429(*a, **k):
        raise _RateLimited()

    c._request = _always_429  # type: ignore[assignment]
    return c


def test_general_read_still_uses_600s_fallback(tmp_path):
    c = _client(tmp_path, 5000, age_s=300)
    out = asyncio.run(c.get_balance(force=True))
    assert out["cached_fallback"] is True and out["balance"] == 5000


def test_entry_firewall_fails_closed_after_60s(tmp_path):
    c = _client(tmp_path, 5000, age_s=90)
    with pytest.raises(_RateLimited):
        asyncio.run(c._account_exposure())


def test_entry_firewall_uses_fresh_fallback_within_60s(tmp_path):
    c = _client(tmp_path, 5000, age_s=30)

    async def _orders(*a, **k):
        return {"orders": []}

    async def _bal_or_orders(method, path, **k):
        if "balance" in path:
            raise _RateLimited()
        return {"orders": [], "market_positions": []}

    c._request = _bal_or_orders  # type: ignore[assignment]
    snap = asyncio.run(c._account_exposure())
    assert snap["cash_cents"] == 5000


def test_reduce_only_exit_never_blocked_by_balance_outage(tmp_path):
    c = _client(tmp_path, 5000, age_s=3600)  # far past every fallback window
    count, snap = asyncio.run(
        c._enforce_exposure_cap(
            ticker="KXBTC15M-X", side="yes", action="sell", count=7, price=0.6,
            lane="default", bypass_cap=False,
        )
    )
    assert count == 7
    assert snap["allowed_count"] == 7


def test_new_entry_blocked_by_stale_balance(tmp_path):
    c = _client(tmp_path, 5000, age_s=3600)
    with pytest.raises(_RateLimited):
        asyncio.run(
            c._enforce_exposure_cap(
                ticker="KXBTC15M-X", side="yes", action="buy", count=7, price=0.6,
                lane="default", bypass_cap=False,
            )
        )
