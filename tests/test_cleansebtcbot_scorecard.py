"""Regression: the ``cleansebtcbot`` scorecard must not stay stuck at ``0-0``.

Root cause: the Whale Shark paper lane recorded fills but never settled them —
``settle_fill`` had no caller, so every fill stayed ``OPEN`` and ``paper_stats()``
always summed 0 wins / 0 losses. The new ``settle_open_fills`` hook flips OPEN
fills to WON/LOST, feeding the scorecard + brain training dataset.
"""

from __future__ import annotations

from btc_edge.lanes.whale_shark.ledger import WhaleSharkLedger


def _record(ledger: WhaleSharkLedger, side: str, contracts: int, entry: int) -> int:
    return ledger.record_fill(
        ticker="KXBTC15M-TEST", asset="BTC", side=side, contracts=contracts,
        entry_price_cents=entry, fee_cents=0, is_paper=True,
    )


def test_scorecard_not_zero_after_settlement(tmp_path):
    ledger = WhaleSharkLedger(tmp_path / "ws.db")

    # Two YES fills + one NO fill, all still OPEN.
    _record(ledger, "yes", 2, 50)
    _record(ledger, "yes", 1, 60)
    _record(ledger, "no", 3, 40)

    # Before settlement the scorecard reads 0-0 (the bug).
    assert ledger.paper_stats()["wins"] == 0
    assert ledger.paper_stats()["losses"] == 0

    # Settle with "yes" winning -> the 2 YES fills win, the NO fill loses.
    settled = ledger.settle_open_fills("yes")
    assert settled == 3

    stats = ledger.paper_stats()
    assert stats["wins"] == 2
    assert stats["losses"] == 1
    assert stats["n"] == 3
    # PnL: YES win = (2+1)*100 - (2*50 + 1*60) = 300 - 160 = +140c; NO loss = -3*40 = -120c.
    assert stats["pnl_cents"] == 140 - 120


def test_settle_open_fills_ignores_invalid_side(tmp_path):
    ledger = WhaleSharkLedger(tmp_path / "ws.db")
    _record(ledger, "yes", 1, 50)
    assert ledger.settle_open_fills("up") == 0  # "up" is not yes/no
    assert ledger.paper_stats()["wins"] == 0
