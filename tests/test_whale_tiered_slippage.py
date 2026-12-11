"""15m whale chase: price-tiered slippage + hard 0.85 effective ceiling + audit."""

from __future__ import annotations

import asyncio

from btc_edge.kings_picks.dual_executor import _ceiling_cents_for
from btc_edge.kings_picks.executor import (
    WHALE_15M_MAX_EFFECTIVE_PRICE,
    KalshiExecutor,
    whale_accepted_ceiling,
    whale_slippage_cents,
)
from btc_edge.kings_picks.signal_parser import KingsSignal

M15 = "KXBTC15M-26DEC111800-00"
HOURLY = "KXBTCD-26NOV3011-T58899.99"


def _sig(cap, ticker=M15, side="yes"):
    return KingsSignal(ticker=ticker, side=side, max_entry_price=cap)


class _Client:
    def __init__(self, ask, bid, cash=10000):
        self.ask, self.bid, self.cash = ask, bid, cash

    async def get_markets(self, ticker):
        return {"markets": [{"yes_ask_dollars": self.ask, "yes_bid_dollars": self.bid}]}

    async def get_balance(self):
        return {"balance": self.cash, "portfolio_value": 0}


def test_tiers_15m():
    assert whale_slippage_cents(_sig(0.30)) == 15
    assert whale_slippage_cents(_sig(0.50)) == 15
    assert whale_slippage_cents(_sig(0.64)) == 15
    assert whale_slippage_cents(_sig(0.65)) == 8
    assert whale_slippage_cents(_sig(0.69)) == 8
    assert whale_slippage_cents(_sig(0.70)) == 5
    assert whale_slippage_cents(_sig(0.90)) == 5
    assert whale_slippage_cents(_sig(None)) == 15


def test_hourly_unchanged_flat_15c_no_15m_ceiling():
    assert whale_slippage_cents(_sig(0.80, HOURLY)) == 15
    assert whale_accepted_ceiling(_sig(0.80, HOURLY), HOURLY) == 0.95


def test_15m_favorite_can_never_chase_into_ruin():
    # 75c favorite: 75 + 5 = 80c, never 85-90c.
    assert whale_accepted_ceiling(_sig(0.75), M15) == 0.80
    # 85c+ stated price: hard-clamped to the 0.85 effective ceiling.
    assert whale_accepted_ceiling(_sig(0.85), M15) == WHALE_15M_MAX_EFFECTIVE_PRICE
    assert whale_accepted_ceiling(_sig(0.95), M15) == WHALE_15M_MAX_EFFECTIVE_PRICE
    assert whale_accepted_ceiling(_sig(0.40), M15, risk_max=0.50) == 0.50
    assert whale_accepted_ceiling(_sig(None), M15) is None


def test_plan_skips_favorite_chase_with_reason_code():
    plan = asyncio.run(KalshiExecutor(client=_Client(0.88, 0.87))._plan_order(_sig(0.75)))
    assert plan["status"] == "skipped"
    assert plan["error"].startswith("slippage_cap_exceeded")
    assert "15m max 0.85" in plan["error"]


def test_plan_carries_signal_price_and_tiered_ceiling():
    plan = asyncio.run(KalshiExecutor(client=_Client(0.78, 0.77))._plan_order(_sig(0.75)))
    assert plan["status"] == "planned", plan
    assert plan["hard_max_price_cents"] == 80
    assert plan["signal_price"] == 0.75


def test_partner_ceiling_matches_admin_tiers():
    assert _ceiling_cents_for(_sig(0.75), None) == 80
    assert _ceiling_cents_for(_sig(0.95), None) == 85
    assert _ceiling_cents_for(_sig(0.40), None) == 55


def test_audit_persists_execution_quality_columns(tmp_path):
    from btc_edge.kings_picks.audit import WhaleAlphaLogger

    log = WhaleAlphaLogger(tmp_path / "a.db")
    rid = log.log_signal(_sig(0.70), "executed", order_id="o1", filled=1,
                         signal_price=0.70, fill_price=0.72, slippage_paid_cents=2)
    row = log._conn.execute(
        "select signal_price, fill_price, slippage_paid_cents from kings_signals where id=?", (rid,)
    ).fetchone()
    assert row == (0.70, 0.72, 2)
