"""Regression: the ``cleansebtcbot`` scorecard must not stay stuck at ``0-0``.

Root cause: the Whale Shark paper lane recorded fills but never settled them —
``settle_fill`` had no caller, so every fill stayed ``OPEN`` and ``paper_stats()``
always summed 0 wins / 0 losses. The ``settle_open_fills(ticker, side)`` hook
flips a SINGLE window's OPEN fills to WON/LOST, feeding the scorecard + brain
training dataset — scoped so a Window A fill is never settled by Window B's close.
"""

from __future__ import annotations

from btc_edge.lanes.whale_shark.ledger import WhaleSharkLedger


def _record(
    ledger: WhaleSharkLedger, ticker: str, side: str, contracts: int, entry: int
) -> int:
    return ledger.record_fill(
        ticker=ticker, asset="BTC", side=side, contracts=contracts,
        entry_price_cents=entry, fee_cents=0, is_paper=True,
    )


TICKER_A = "KXBTC15M-26NOV021500-00"
TICKER_B = "KXBTC15M-26NOV021515-00"


def test_scorecard_not_zero_after_settlement(tmp_path):
    ledger = WhaleSharkLedger(tmp_path / "ws.db")

    # Two YES fills + one NO fill, all still OPEN.
    _record(ledger, TICKER_A, "yes", 2, 50)
    _record(ledger, TICKER_A, "yes", 1, 60)
    _record(ledger, TICKER_A, "no", 3, 40)

    # Before settlement the scorecard reads 0-0 (the bug).
    assert ledger.paper_stats()["wins"] == 0
    assert ledger.paper_stats()["losses"] == 0

    # Settle Window A with "yes" winning -> the 2 YES fills win, the NO fill loses.
    settled = ledger.settle_open_fills(TICKER_A, "yes")
    assert settled == 3

    stats = ledger.paper_stats()
    assert stats["wins"] == 2
    assert stats["losses"] == 1
    assert stats["n"] == 3
    # PnL: YES win = (2+1)*100 - (2*50 + 1*60) = 300 - 160 = +140c; NO loss = -3*40 = -120c.
    assert stats["pnl_cents"] == 140 - 120


def test_settle_open_fills_ignores_invalid_side(tmp_path):
    ledger = WhaleSharkLedger(tmp_path / "ws.db")
    _record(ledger, TICKER_A, "yes", 1, 50)
    assert ledger.settle_open_fills(TICKER_A, "up") == 0  # "up" is not yes/no
    assert ledger.paper_stats()["wins"] == 0


def test_settle_open_fills_scoped_to_ticker(tmp_path):
    """A Window A fill is NOT settled when Window B closes (ticker scoping)."""
    ledger = WhaleSharkLedger(tmp_path / "ws.db")
    _record(ledger, TICKER_A, "yes", 1, 50)
    _record(ledger, TICKER_B, "no", 1, 50)

    # Settle ONLY Window B with "no" winning.
    settled = ledger.settle_open_fills(TICKER_B, "no")
    assert settled == 1  # only the B fill settled

    stats = ledger.paper_stats()
    assert stats["wins"] == 1  # B's "no" fill won (side == winning "no")
    assert stats["losses"] == 0
    assert ledger.open_tickers() == [TICKER_A]  # A still OPEN, not leaked


def test_settle_open_fills_scoped_side_correctness(tmp_path):
    """Verify WON/LOST is computed against the winning side, scoped per ticker."""
    ledger = WhaleSharkLedger(tmp_path / "ws.db")
    _record(ledger, TICKER_A, "yes", 1, 50)  # should WIN if "yes" wins
    _record(ledger, TICKER_B, "yes", 1, 50)  # should LOSE if "no" wins

    assert ledger.settle_open_fills(TICKER_A, "yes") == 1
    assert ledger.settle_open_fills(TICKER_B, "no") == 1

    stats = ledger.paper_stats()
    assert stats["wins"] == 1  # A's yes won
    assert stats["losses"] == 1  # B's yes lost (winning side was "no")


def test_expire_open_fills_marks_unresolved(tmp_path):
    """Orphaned OPEN fills are marked EXPIRED, not settled, not leaked."""
    ledger = WhaleSharkLedger(tmp_path / "ws.db")
    _record(ledger, TICKER_A, "yes", 1, 50)
    _record(ledger, TICKER_B, "no", 1, 50)

    assert ledger.expire_open_fills(TICKER_A) == 1
    # A is now EXPIRED (not WON/LOST) -> no scorecard impact.
    assert ledger.paper_stats()["wins"] == 0
    assert ledger.paper_stats()["losses"] == 0
    assert ledger.open_tickers() == [TICKER_B]  # only B remains OPEN


# --- runner wiring: settle_window + reconcile + outcome resolution -----------
def test_runner_settle_window_and_reconcile(tmp_path):
    from btc_edge.lanes.whale_shark.runner import WhaleSharkRunner

    ledger = WhaleSharkLedger(tmp_path / "ws.db")
    runner = object.__new__(WhaleSharkRunner)
    runner.ledger = ledger

    _record(ledger, TICKER_A, "yes", 1, 50)
    _record(ledger, TICKER_B, "no", 1, 50)

    # settle_window scopes to ONE ticker.
    assert runner.settle_window(TICKER_A, "yes") == 1
    assert ledger.open_tickers() == [TICKER_B]  # B untouched

    # reconcile_orphaned_open keeps the CURRENT ticker, expires everything else.
    assert runner.reconcile_orphaned_open(current_ticker=TICKER_B) == 0  # B is active
    assert runner.reconcile_orphaned_open(current_ticker=None) == 1  # B now expired
    assert ledger.open_tickers() == []


def test_resolve_window_outcome():
    from btc_edge.lanes.whale_shark.runner import WhaleSharkRunner

    assert WhaleSharkRunner._resolve_window_outcome(100.0, 110.0) == "yes"  # up
    assert WhaleSharkRunner._resolve_window_outcome(100.0, 90.0) == "no"   # down
    assert WhaleSharkRunner._resolve_window_outcome(100.0, 100.0) == "yes"  # flat -> yes
    assert WhaleSharkRunner._resolve_window_outcome(None, 110.0) is None

