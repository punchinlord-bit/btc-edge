"""P1 regression: Whale-Shark paper realism + funnel telemetry (post-burn-in audit).

The old simulator booked impossible 99/100/101c fills (synthetic mid+1 "ask") and
filled every post-only maker instantly at its limit.
"""

from __future__ import annotations

import asyncio

from btc_edge.lanes.whale_shark.config import LaneStatus, WhaleSharkConfig
from btc_edge.lanes.whale_shark.execution_adapter import (
    PAPER_MAKER_TTL_S,
    WhaleSharkExecutionAdapter,
    WhaleSharkOrder,
)
from btc_edge.lanes.whale_shark.ledger import WhaleSharkLedger
from btc_edge.lanes.whale_shark.paper_fill_simulator import PaperFillSimulator
from btc_edge.lanes.whale_shark.strategy_loop import side_book

CFG = WhaleSharkConfig(lane_status=LaneStatus.PAPER_TESTING, paper_mode=True)


def test_taker_fill_capped_at_99_and_rejects_100c_asks():
    sim = PaperFillSimulator(CFG)
    f = sim.simulate(side="no", contracts=5, limit_price_cents=99,
                     book_snapshot={"best_bid": 97, "best_ask": 99}, post_only=False)
    assert f.status == "filled" and f.fill_price_cents == 99  # ask+1 capped at 99
    for ask in (100, 101):
        f = sim.simulate(side="yes", contracts=5, limit_price_cents=101,
                         book_snapshot={"best_bid": 98, "best_ask": ask}, post_only=False)
        assert f.status == "unfilled" and f.fill_price_cents == 0
    f = sim.simulate(side="yes", contracts=5, limit_price_cents=50,
                     book_snapshot={"best_bid": 49, "best_ask": 55}, post_only=False)
    assert f.status == "unfilled"  # ask above the limit
    f = sim.simulate(side="yes", contracts=5, limit_price_cents=60,
                     book_snapshot={"best_bid": 0, "best_ask": 0}, post_only=False)
    assert f.status == "unfilled"  # no book, no fill (never ref=limit)


def test_maker_rests_and_fills_only_on_touch():
    sim = PaperFillSimulator(CFG)
    rest = sim.simulate(side="yes", contracts=4, limit_price_cents=45,
                        book_snapshot={"best_bid": 44, "best_ask": 47}, post_only=True)
    assert rest.status == "resting" and rest.filled_contracts == 0
    cross = sim.simulate(side="yes", contracts=4, limit_price_cents=47,
                         book_snapshot={"best_bid": 44, "best_ask": 47}, post_only=True)
    assert cross.status == "unfilled"  # post-only would cross -> rejected
    assert sim.maker_touch_fill(contracts=4, limit_price_cents=45,
                                book_snapshot={"best_bid": 45, "best_ask": 47}).status == "resting"
    assert sim.maker_touch_fill(contracts=4, limit_price_cents=45,
                                book_snapshot={"best_bid": 44, "best_ask": 45}).status == "filled"
    assert sim.maker_touch_fill(contracts=4, limit_price_cents=45,
                                book_snapshot={"best_bid": 43, "best_ask": 46}).status == "filled"


def test_adapter_resting_maker_lifecycle_and_tier_persisted(tmp_path):
    ledger = WhaleSharkLedger(path=tmp_path / "ws.db")
    ad = WhaleSharkExecutionAdapter(CFG, ledger=ledger)
    order = WhaleSharkOrder(ticker="KXBTC15M-T", asset="BTC", side="yes", contracts=3,
                            limit_price_cents=45, post_only=True,
                            book_snapshot={"best_bid": 44, "best_ask": 47}, tier="GOLD")
    res = asyncio.run(ad.submit(order))
    assert res["status"] == "resting" and ledger.paper_stats()["n"] == 0
    assert ad.poll_resting({("KXBTC15M-T", "yes"): {"best_bid": 45, "best_ask": 47}}) == []
    got = ad.poll_resting({("KXBTC15M-T", "yes"): {"best_bid": 44, "best_ask": 45}})
    assert len(got) == 1 and ledger.paper_stats()["n"] == 1 and ad.resting_count == 0
    row = ledger._conn.execute("SELECT tier, asset, entry_price_cents FROM whale_shark_fills").fetchone()
    assert tuple(row) == ("GOLD", "BTC", 45)
    # untouched bids expire (TTL / window roll) without a fill
    asyncio.run(ad.submit(order))
    assert ad.poll_resting({}, now=10**10 + PAPER_MAKER_TTL_S) == []
    assert ad.resting_count == 0 and ledger.paper_stats()["n"] == 1


def test_side_book_is_real_and_complemented_for_no():
    row = {"yes_bid": 0.97, "yes_ask": 0.99}
    assert side_book(row, "yes") == {"best_bid": 97, "best_ask": 99}
    assert side_book(row, "no") == {"best_bid": 1, "best_ask": 3}
    assert side_book({"market_mid": 0.5}, "yes") is None  # never synthesised
    assert side_book({"yes_bid": 0.5, "yes_ask": 0.5}, "yes") is None


def test_reasons_and_tier_stats_persisted(tmp_path):
    ledger = WhaleSharkLedger(path=tmp_path / "ws.db")
    for r in ("abstain", "abstain", "conviction_skip:conviction_skip_bronze"):
        ledger.record_reason(r, asset="BTC", tier="BRONZE", ts=7200.0)
    assert ledger.reason_counts(since_ts=0) == {"abstain": 2, "conviction_skip:conviction_skip_bronze": 1}
    fid = ledger.record_fill(ticker="KXBTC15M-T", asset="BTC", side="yes", contracts=1,
                             entry_price_cents=40, fee_cents=1, is_paper=True, tier="BRONZE")
    ledger.settle_fill(fid, pnl_cents=59, won=True)
    assert ledger.tier_stats()["BRONZE"]["n"] == 1


def test_legacy_ledger_gets_tier_column(tmp_path):
    import sqlite3

    p = tmp_path / "old.db"
    con = sqlite3.connect(p)
    con.execute("CREATE TABLE whale_shark_fills (id INTEGER PRIMARY KEY AUTOINCREMENT, ts REAL NOT NULL,"
                " ticker TEXT NOT NULL, asset TEXT NOT NULL, venue TEXT NOT NULL DEFAULT 'kalshi',"
                " side TEXT NOT NULL, contracts INTEGER NOT NULL, entry_price_cents INTEGER NOT NULL,"
                " fee_cents INTEGER NOT NULL DEFAULT 0, is_paper INTEGER NOT NULL DEFAULT 1,"
                " edge_name TEXT NOT NULL DEFAULT '', order_id TEXT NOT NULL DEFAULT '',"
                " pnl_cents INTEGER, settlement_status TEXT NOT NULL DEFAULT 'OPEN')")
    con.execute("INSERT INTO whale_shark_fills (ts,ticker,asset,side,contracts,entry_price_cents)"
                " VALUES (1,'T','BTC','yes',1,50)")
    con.commit(); con.close()
    ledger = WhaleSharkLedger(path=p)
    cols = {r[1] for r in ledger._conn.execute("PRAGMA table_info(whale_shark_fills)")}
    assert "tier" in cols and ledger._conn.execute("SELECT tier FROM whale_shark_fills").fetchone()[0] == ""
