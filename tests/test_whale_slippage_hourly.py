"""Hourly whale-call slippage regression: 15c hourly vs 6c 15m + full chase ladder."""
from __future__ import annotations

import asyncio

from btc_edge.kings_picks.executor import (
    WHALE_HOURLY_SLIPPAGE_CENTS,
    WHALE_SLIPPAGE_CENTS,
    KalshiExecutor,
    whale_slippage_cents,
)
from btc_edge.kings_picks.signal_parser import KingsSignal


class _Client:
    def __init__(self, ask, bid, cash):
        self.ask, self.bid, self.cash = ask, bid, cash
        self.submitted = []

    async def get_markets(self, ticker):
        return {"markets": [{"yes_ask_dollars": self.ask, "yes_bid_dollars": self.bid}]}

    async def get_balance(self):
        return {"balance": self.cash, "portfolio_value": 0}

    async def submit_guaranteed_order(self, **kwargs):
        self.submitted.append(dict(kwargs))
        count = int(kwargs.get("count") or 0)
        return {"order": {"order_id": "oid", "filled_count": count}}


def test_whale_slippage_cents_hourly_vs_15m():
    hourly = KingsSignal(ticker="KXBTCD-26NOV3011-T58899.99", side="yes", max_entry_price=0.50)
    m15 = KingsSignal(ticker="KXBTC15M-TEST", side="yes", max_entry_price=0.50)
    assert whale_slippage_cents(hourly) == WHALE_HOURLY_SLIPPAGE_CENTS == 15
    assert whale_slippage_cents(m15) == WHALE_SLIPPAGE_CENTS == 15


def test_hourly_whale_plan_uses_wider_ceiling():
    # Hourly: cap 0.50 + 15c = 0.65 ceiling. A 0.60 ask is now INSIDE the ceiling
    # (previously 0.50+0.06=0.56 rejected it), so the plan proceeds to 65c.
    hourly = KingsSignal(ticker="KXBTCD-26NOV3011-T58899.99", side="yes", max_entry_price=0.50)
    plan = asyncio.run(KalshiExecutor(client=_Client(0.60, 0.59, 10000))._plan_order(hourly))
    assert plan["status"] == "planned", plan
    assert plan["hard_max_price_cents"] == 65, plan


def test_15m_whale_uses_15c_ceiling():
    # 15m: cap 0.50 + 15c = 0.65 ceiling (bumped from 6c so 15m calls fill like
    # the hourly lane instead of going "no liquidity within 6 cents" unfilled).
    # A 0.60 ask is now inside the ceiling -> planned.
    m15 = KingsSignal(ticker="KXBTC15M-TEST", side="yes", max_entry_price=0.50)
    plan = asyncio.run(KalshiExecutor(client=_Client(0.60, 0.59, 10000))._plan_order(m15))
    assert plan["status"] == "planned", plan
    assert plan["hard_max_price_cents"] == 65, plan


def test_admin_submit_passes_full_chase_not_default_6():
    # The submit path must pass max_slippage_cents = ceiling - price, so the
    # taker ladder can actually reach the accepted ceiling (not the old default 6).
    client = _Client(0.60, 0.59, 10000)
    hourly = KingsSignal(ticker="KXBTCD-26NOV3011-T58899.99", side="yes", max_entry_price=0.50)
    executor = KalshiExecutor(client=client)
    plan = asyncio.run(executor._plan_order(hourly))
    assert plan["status"] == "planned"
    # Fire the submit path via `_execute` (the 25s maker lifecycle).
    result = asyncio.run(executor._execute(hourly))
    assert client.submitted, "expected a submit_guaranteed_order call"
    order = client.submitted[0]
    price_cents = int(round(float(order["price"]) * 100))
    assert order["max_slippage_cents"] == order["hard_max_price_cents"] - price_cents
    assert order["max_slippage_cents"] >= 1


def test_admin_fires_taker_first_not_maker_rest():
    """ADMIN must go taker-first (maker_first=False) so it fills at the moment
    like PARTNER, instead of resting a 25s post-only maker and then chasing a
    6c ladder into "no liquidity within 6 cents slippage cap"."""
    client = _Client(0.64, 0.63, 10000)
    sig = KingsSignal(ticker="KXBTC15M-26NOV301400-00", side="no", max_entry_price=0.65)
    executor = KalshiExecutor(client=client)
    asyncio.run(executor._execute(sig))
    assert client.submitted, "expected a submit_guaranteed_order call"
    assert client.submitted[0]["maker_first"] is False


def test_whale_slippage_cents_fails_closed_on_none_and_unknown():
    # None signal / unknown ticker must fall back to the 15c allowance, never raise.
    assert whale_slippage_cents(None, None) == WHALE_SLIPPAGE_CENTS == 15
    unknown = KingsSignal(ticker="GARBAGE-TICKER", side="yes", max_entry_price=0.50)
    assert whale_slippage_cents(unknown, "GARBAGE-TICKER") == 15
    # An empty/None ticker on an otherwise-normal signal also fails closed to 15c.
    no_ticker = KingsSignal(ticker="", side="yes", max_entry_price=0.50)
    assert whale_slippage_cents(no_ticker, None) == 15


def test_whale_slippage_cents_recognizes_hourly_variants():
    for ticker in ("KXBTCD-26NOV3011-T58899.99", "KXBTC1H-26NOV3011-T58899.99", "KXETHD-26NOV3011"):
        sig = KingsSignal(ticker=ticker, side="yes", max_entry_price=0.50)
        assert whale_slippage_cents(sig, ticker) == WHALE_HOURLY_SLIPPAGE_CENTS == 15


def test_admin_chase_clamps_to_positive_minimum_when_ceiling_equals_price():
    # Degenerate: hourly cap 0.50, ask == ceiling 0.65 -> chase would be 0, but must
    # clamp to >= 1 so the taker ladder is never a zero-cent no-op.
    client = _Client(0.65, 0.64, 10000)
    hourly = KingsSignal(ticker="KXBTCD-26NOV3011-T58899.99", side="yes", max_entry_price=0.50)
    executor = KalshiExecutor(client=client)
    plan = asyncio.run(executor._plan_order(hourly))
    assert plan["status"] == "planned", plan
    asyncio.run(executor._execute(hourly))
    order = client.submitted[0]
    assert order["max_slippage_cents"] >= 1, order["max_slippage_cents"]


def test_multi_wallet_ceiling_consistency():
    """ADMIN's hard_max and the mirror-wallet ceiling must agree on the same signal."""
    from btc_edge.kings_picks.dual_executor import _ceiling_cents_for

    hourly = KingsSignal(ticker="KXBTCD-26NOV3011-T58899.99", side="yes", max_entry_price=0.50)
    plan = asyncio.run(KalshiExecutor(client=_Client(0.60, 0.59, 10000))._plan_order(hourly))
    admin_ceiling = int(plan["hard_max_price_cents"])
    mirror_ceiling = _ceiling_cents_for(hourly, plan)
    assert admin_ceiling == mirror_ceiling == 65

