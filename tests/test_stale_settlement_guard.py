"""Regression: stale/historical Kalshi tickets (e.g. an expired
``KXBTCD-26NOV3008-T59699.99``) must NEVER bleed into the ledger and re-trigger a
``BLACK PEARL LOG`` / settlement alert on restart, update, or polling loop.

Covers three fixes:

1. ``WhaleScoreLedgerStore`` now stamps an ``opened_at`` epoch-UTC timestamp and
   quarantines stale ``OPEN`` rows out of active grading.
2. ``WagerGrader.reconcile_pending`` enforces a bounded lookback (UTC) and skips /
   quarantines rows older than the window instead of re-grading them.
3. ``GraderScorecardDedup`` persists its ``(ticker, side)`` claim in SQLite, and
   ``KalshiReconciler.fetch_settlements`` enforces a persisted ``min_ts`` cursor,
   so a settled play posts AT MOST once across loops and restarts.
"""

from __future__ import annotations

import asyncio
import time
from typing import Any

from btc_edge.grader_scorecard import GraderScorecardDedup
from btc_edge.kings_picks import wager_grader as wg
from btc_edge.kings_picks.wallet_store import (
    STATUS_QUARANTINED,
    WhaleScoreLedgerStore,
)
from btc_edge.execution.reconciler import (
    KalshiReconciler,
    SettlementCursorStore,
    settlement_ts,
)

STALE_TICKER = "KXBTCD-26NOV3008-T59699.99"


class _FakeGraderStore:
    def pending_tickers(self):
        return []

    def settle_early(self, **kwargs):
        return True


class _SettledClient:
    """Returns a STAMPED settled market (no ``close_time``, like a legacy payload)."""

    def __init__(self, result: str = "yes") -> None:
        self.result = result

    async def get_market(self, ticker: str):
        return {
            "ticker": ticker,
            "status": "settled",
            "result": self.result,
            "settlement_value": "100" if self.result == "yes" else "0",
        }


def _backdate_opened_at(store: WhaleScoreLedgerStore, ticker: str, age_s: float) -> None:
    with store._lock:
        store._conn.execute(
            "UPDATE whale_score_ledger SET opened_at=? WHERE ticker=?",
            (time.time() - age_s, ticker),
        )
        store._conn.commit()


# --- (1) ledger quarantine + opened_at timestamp -----------------------------
def test_record_open_stamps_utc_opened_at(tmp_path):
    store = WhaleScoreLedgerStore(tmp_path / "w.db")
    store.record_open(
        call_id="c1", account_key="ADMIN", ticker="KXBTC15M-FRESH",
        tier="standard", contracts=1, entry_price_cents=50,
    )
    rows = store.open_entries()
    assert rows and rows[0]["opened_at"] is not None
    assert 0 <= time.time() - float(rows[0]["opened_at"]) < 60  # just opened


def test_quarantine_stale_open_flips_out_of_active(tmp_path):
    store = WhaleScoreLedgerStore(tmp_path / "w.db")
    store.record_open(
        call_id="c1", account_key="ADMIN", ticker=STALE_TICKER,
        tier="standard", contracts=1, entry_price_cents=50,
    )
    _backdate_opened_at(store, STALE_TICKER, 3 * 86400)  # 3 days old
    assert len(store.open_entries()) == 1

    quarantined = store.quarantine_stale_open(7200)  # 2h window
    assert quarantined == 1
    assert store.open_entries() == []  # no longer in the active OPEN set


def test_open_entries_min_opened_at_filters_stale(tmp_path):
    store = WhaleScoreLedgerStore(tmp_path / "w.db")
    store.record_open(call_id="c1", account_key="ADMIN", ticker=STALE_TICKER, tier="standard", contracts=1, entry_price_cents=50)
    store.record_open(call_id="c2", account_key="ADMIN", ticker="KXBTC15M-FRESH", tier="standard", contracts=1, entry_price_cents=50)
    _backdate_opened_at(store, STALE_TICKER, 3 * 86400)

    fresh = store.open_entries(min_opened_at=time.time() - 7200)
    tickers = [r["ticker"] for r in fresh]
    assert "KXBTC15M-FRESH" in tickers
    assert STALE_TICKER not in tickers


# --- (2) reconcile_pending rejects + quarantines stale ledger rows -----------
def test_reconcile_pending_rejects_stale_ledger_row(tmp_path):
    store = WhaleScoreLedgerStore(tmp_path / "w.db")
    store.record_open(
        call_id=wg.entry_batch_id_for(STALE_TICKER, "yes"),
        account_key="ADMIN", ticker=STALE_TICKER, tier="standard",
        contracts=1, entry_price_cents=50,
    )
    _backdate_opened_at(store, STALE_TICKER, 3 * 86400)

    sent: list[dict] = []

    async def _send(card, reply_markup=None, channel_type=None):
        sent.append({"card": card, "channel": channel_type})
        return True

    grader = wg.WagerGrader(
        ledger=store,
        grader_store=_FakeGraderStore(),
        store=wg.WagerGradeStore(":memory:"),
        send=_send,
    )
    results = asyncio.run(grader.reconcile_pending(client=_SettledClient(result="yes")))

    # The stale contract is quarantined + skipped: no "graded", no alert posted.
    assert all(r.get("status") != "graded" for r in results), results
    assert sent == []
    # And it is now marked QUARANTINED (never re-triggers on the next restart).
    assert store.open_entries() == []


def test_reconcile_pending_still_grades_fresh_row(tmp_path):
    """A freshly-opened row within the window is still graded (no over-blocking)."""
    store = WhaleScoreLedgerStore(tmp_path / "w.db")
    ticker = "KXBTC15M-FRESH"
    store.record_open(
        call_id=wg.entry_batch_id_for(ticker, "yes"),
        account_key="ADMIN", ticker=ticker, tier="standard",
        contracts=1, entry_price_cents=50,
    )
    sent: list[dict] = []

    async def _send(card, reply_markup=None, channel_type=None):
        sent.append({"card": card, "channel": channel_type})
        return True

    grader = wg.WagerGrader(
        ledger=store, grader_store=_FakeGraderStore(),
        store=wg.WagerGradeStore(":memory:"), send=_send,
    )
    results = asyncio.run(grader.reconcile_pending(client=_SettledClient(result="yes")))
    assert any(r.get("status") == "graded" for r in results), results



# --- (3) persistent scorecard dedup (restart idempotency) --------------------
def test_grader_scorecard_dedup_persists_across_restart(tmp_path):
    path = tmp_path / "dedup.db"
    d1 = GraderScorecardDedup(path=path)
    assert d1.record("KXBTC15M-X", "yes") is True
    assert d1.record("KXBTC15M-X", "yes") is False
    d1.close()

    # Simulate an engine restart: a NEW instance reads the same SQLite file.
    d2 = GraderScorecardDedup(path=path)
    assert d2.record("KXBTC15M-X", "yes") is False  # suppressed across restart
    assert d2.record("KXBTC15M-X", "no") is True    # different side still posts
    assert d2.record("KXBTC15M-Y", "yes") is True   # different ticker still posts


# --- (4) persisted settlement cursor + bounded lookback ----------------------
def test_fetch_settlements_lookback_filters_stale(tmp_path):
    cursor = SettlementCursorStore(tmp_path / "cursor.db")

    class _Client:
        async def get_settlements(self, ticker=None, limit=100):
            return {"settlements": [
                {"market_ticker": STALE_TICKER, "settled_at": time.time() - 3 * 86400,
                 "yes_value": 100, "no_value": 0},
                {"market_ticker": "KXBTC15M-FRESH", "settled_at": time.time(),
                 "yes_value": 100, "no_value": 0},
            ]}

    reconciler = KalshiReconciler(_Client(), cursor_store=cursor)
    out = asyncio.run(reconciler.fetch_settlements())
    tickers = [s["market_ticker"] for s in out]
    assert "KXBTC15M-FRESH" in tickers
    assert STALE_TICKER not in tickers  # stale settlement filtered by min_ts


def test_settlement_ts_parses_epoch_and_iso():
    assert settlement_ts({"settled_at": 1733100000}) == 1733100000.0
    assert settlement_ts({"settled_at": 1733100000000}) == 1733100000.0  # ms -> s
    iso = settlement_ts({"settled_at": "2026-12-02T12:00:00Z"})
    assert iso is not None and iso > 0
    assert settlement_ts({}) is None

