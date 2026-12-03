"""Regression: hourly/daily wagers must ALWAYS grade, even after the one-shot
``watch_settlement`` watcher gives up (it was capped at 90s, which stranded
slower-settling "above/below" markets as ``pending`` forever).

``WagerGrader.reconcile_pending`` is the backstop driven by the listener's 60s
grading loop. These tests prove it re-grades a stranded wager against Kalshi's
STAMPED result and settles the wallet ledger exactly once.
"""
from __future__ import annotations

import asyncio
from typing import Any

import pytest

from btc_edge.kings_picks import wager_grader as wg


class _FakeLedger:
    """Minimal whale-score ledger with one OPEN entry per ticker."""

    def __init__(self, ticker: str, side: str = "yes", entry_cents: int = 76) -> None:
        self.ticker = ticker.upper()
        self.call_id = wg.entry_batch_id_for(ticker, side)
        self.entry_cents = entry_cents
        self.rows = [
            {
                "call_id": self.call_id,
                "account_key": "ADMIN",
                "ticker": self.ticker,
                "contracts": 7,
                "entry_price_cents": entry_cents,
            }
        ]
        self.settled: list[tuple] = []

    def open_entries(self, account_key=None):
        return [dict(r) for r in self.rows]

    def settle(self, *, call_id, account_key, won, net_pnl_cents, contracts, entry_price_cents):
        self.settled.append((call_id, account_key, won, net_pnl_cents))
        # flip the row out of OPEN so a second sweep won't re-grade
        self.rows = [r for r in self.rows if r["call_id"] != call_id]
        return True


class _FakeClient:
    """Returns a settled market payload (STAMPED result)."""

    def __init__(self, result: str = "no") -> None:
        self.result = result
        self.calls: list[str] = []

    async def get_market(self, ticker: str):
        self.calls.append(ticker)
        return {
            "ticker": ticker,
            "status": "settled",
            "result": self.result,
            "settlement_value": "0" if self.result == "no" else "100",
        }


class _FakeGraderStore:
    def pending_tickers(self):
        return []

    def settle_early(self, **kwargs):
        return True


@pytest.mark.asyncio
async def test_reconcile_pending_grades_stranded_wager(monkeypatch):
    ticker = "KXBTCD-26NOV3008-T59699.99"
    ledger = _FakeLedger(ticker, side="yes", entry_cents=76)
    client = _FakeClient(result="no")  # market settled NO -> our YES wager LOST
    sent: list[dict] = []

    async def _send(card, reply_markup=None, channel_type=None):
        sent.append({"card": card, "channel": channel_type})
        return True

    grader = wg.WagerGrader(
        ledger=ledger,
        grader_store=_FakeGraderStore(),
        store=wg.WagerGradeStore(":memory:"),
        send=_send,
    )

    results = await grader.reconcile_pending(client=client)

    assert results, "reconcile_pending produced no result"
    res = results[0]
    assert res["status"] == "graded", res
    assert res["verdict"] == wg.VERDICT_LOSS, res
    # ledger was settled (flipped out of OPEN)
    assert ledger.settled, "ledger was not settled"
    assert ledger.settled[0][2] is False, "should settle as a LOSS (won=False)"
    # the card posted to the group + admin DM
    assert any(s["channel"] == "knights_group" for s in sent)
    assert "WAGER GRADED" in sent[0]["card"]


@pytest.mark.asyncio
async def test_reconcile_pending_skips_unsettled_market():
    ticker = "KXBTCD-26NOV3008-T59699.99"
    ledger = _FakeLedger(ticker)

    class _OpenClient:
        async def get_market(self, ticker):
            return {"ticker": ticker, "status": "active"}  # no stamped result

    grader = wg.WagerGrader(
        ledger=ledger,
        grader_store=_FakeGraderStore(),
        store=wg.WagerGradeStore(":memory:"),
    )
    results = await grader.reconcile_pending(client=_OpenClient())
    assert results == []
    assert ledger.settled == [], "an unsettled market must never be graded"


@pytest.mark.asyncio
async def test_reconcile_pending_dedupes_second_sweep():
    ticker = "KXBTCD-26NOV3008-T59699.99"
    ledger = _FakeLedger(ticker, side="yes", entry_cents=76)
    client = _FakeClient(result="no")

    async def _send(card, reply_markup=None, channel_type=None):
        return True

    store = wg.WagerGradeStore(":memory:")
    grader = wg.WagerGrader(
        ledger=ledger, grader_store=_FakeGraderStore(), store=store, send=_send
    )

    first = await grader.reconcile_pending(client=client)
    # Simulate a second sweep (ledger already flipped by settle()).
    second = await grader.reconcile_pending(client=client)

    assert first and first[0]["status"] == "graded"
    assert all(r.get("status") != "graded" for r in second) or not second
