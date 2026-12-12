"""Kalshi settlement P&L must add back netted YES+NO pair redemptions.

Shapes are copied from live ADMIN ``/portfolio/settlements`` rows (no tickers).
Before the fix the lane P&L read -$3,510 while the real realized P&L was
positive: every Quartermaster exit / flip was booked as a total loss.
"""
from __future__ import annotations

import asyncio

import pytest

from btc_edge.execution.portfolio_poller import poll_kalshi, settlement_realized_pnl
from btc_edge.execution.reconciler import build_scoreboard


def _row(yes_n, yes_cost, no_n, no_cost, revenue_cents, result="yes"):
    return {
        "yes_count_fp": f"{yes_n:.2f}", "yes_total_cost_dollars": f"{yes_cost:.6f}",
        "no_count_fp": f"{no_n:.2f}", "no_total_cost_dollars": f"{no_cost:.6f}",
        "revenue": revenue_cents, "revenue_dollars": f"{revenue_cents / 100:.4f}",
        "market_result": result, "fee_cost": "0.000000",
    }


# Held to settlement and won: 180.35 YES @ $134.39 -> paid $180.35.
HELD_WIN = _row(180.35, 134.3932, 0, 0, 18035)
# Stopped out: bought 474 YES for $61.62, sold them (= bought 474 NO for
# $468.79). Pairs redeemed $474 at the exit; settlement revenue is 0.
STOPPED = _row(474, 61.62, 474, 468.79, 0)
# Partial exit then loss: 252.09 YES ($37.82), 127.58 NO ($117.76), result NO.
PARTIAL = _row(252.09, 37.82, 127.58, 117.76, 0, result="no")
# Held to settlement and lost.
HELD_LOSS = _row(0, 0, 227.8, 179.0, 0)


@pytest.mark.parametrize("row,expected", [
    (HELD_WIN, 180.35 - 134.3932),
    (STOPPED, 474 - 61.62 - 468.79),          # -56.41, not -530.41
    (PARTIAL, 127.58 - 37.82 - 117.76),       # -28.00, not -155.58
    (HELD_LOSS, -179.0),
])
def test_settlement_realized_pnl(row, expected):
    assert settlement_realized_pnl(row) == pytest.approx(expected, abs=1e-6)


def test_legacy_integer_fields_still_parse():
    legacy = {"yes_count": 10, "no_count": 10, "yes_total_cost": 300, "no_total_cost": 650,
              "revenue": 0}
    assert settlement_realized_pnl(legacy) == pytest.approx(10 - 3.0 - 6.5)


def test_zero_cost_rows_are_skipped():
    assert settlement_realized_pnl(_row(0, 0, 0, 0, 0)) is None


class _FakeKalshi:
    def __init__(self, settlements):
        self._settlements = settlements

    async def get_balance(self, force=False):
        return {"balance": 15432, "portfolio_value": 0}

    async def get_fills(self, ticker=None, limit=100, cursor=None):
        return {"fills": [], "cursor": None}

    async def get_settlements(self, ticker=None, limit=100):
        return {"settlements": self._settlements}

    async def get_positions(self, limit=100):
        return {"market_positions": []}


def test_poller_lane_pnl_counts_exits_correctly():
    rows = [HELD_WIN, STOPPED, PARTIAL, HELD_LOSS]
    snap = asyncio.run(poll_kalshi(_FakeKalshi(rows)))
    expected = sum(settlement_realized_pnl(r) for r in rows)
    assert snap.venue_stats["pnl_usd"] == pytest.approx(expected)
    old_formula = sum(r["revenue"] / 100 - float(r["yes_total_cost_dollars"])
                      - float(r["no_total_cost_dollars"]) for r in rows)
    assert snap.venue_stats["pnl_usd"] - old_formula == pytest.approx(474 + 127.58)
    assert snap.venue_stats["wins"] == 1 and snap.venue_stats["losses"] == 3


def test_reconciler_uses_the_same_netting():
    sb = build_scoreboard([], [STOPPED, HELD_WIN])
    assert sb.human_manual.pnl == pytest.approx(
        settlement_realized_pnl(STOPPED) + settlement_realized_pnl(HELD_WIN))
