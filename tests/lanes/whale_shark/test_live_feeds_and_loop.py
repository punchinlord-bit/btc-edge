"""Phase 3 verification: Kraken parser, stale-feed kill-switch, live paper loop."""
from __future__ import annotations

import asyncio

from btc_edge.connectors.kraken_ws import KrakenTickBuffer, parse_ticker_message
from btc_edge.lanes.whale_shark.config import WhaleSharkConfig
from btc_edge.lanes.whale_shark.execution_adapter import WhaleSharkExecutionAdapter
from btc_edge.lanes.whale_shark.guards import WhaleSharkGuards
from btc_edge.lanes.whale_shark.lane_status import LaneStatus
from btc_edge.lanes.whale_shark.ledger import WhaleSharkLedger
from btc_edge.lanes.whale_shark.live_feeds import WhaleSharkLiveFeeds
from btc_edge.lanes.whale_shark.research.edges.base import (
    EdgeAvailability,
    EdgeSignal,
)
from btc_edge.lanes.whale_shark.strategy_loop import WhaleSharkStrategyLoop


# ---- Kraken ticker parsing -------------------------------------------------
def test_parse_kraken_ticker_extracts_last_price():
    frame = '[42, {"c": ["61234.5", "0.01"], "b": ["61230.0", "1", "1.0"]}, "ticker", "XBT/USD"]'
    assert parse_ticker_message(frame) == 61234.5


def test_parse_kraken_heartbeat_returns_none():
    assert parse_ticker_message('{"event":"heartbeat"}') is None
    assert parse_ticker_message("not json") is None
    assert parse_ticker_message("[1,2]") is None


# ---- stale-feed kill-switch ------------------------------------------------
def test_kraken_buffer_staleness():
    buf = KrakenTickBuffer()
    assert buf.is_stale(500, now=1000.0)  # no tick -> stale (fails closed)
    buf.add(1000.0, 61000.0)
    assert not buf.is_stale(500, now=1000.3)  # 300ms < 500ms
    assert buf.is_stale(500, now=1001.0)      # 1000ms > 500ms


def test_feeds_fresh_requires_all_feeds_within_cap():
    cfg = WhaleSharkConfig(max_spot_staleness_ms=500)
    kr = KrakenTickBuffer()
    cb = KrakenTickBuffer()  # duck-typed coinbase buffer (has age_ms)
    feeds = WhaleSharkLiveFeeds(cfg, coinbase_buffer=cb, kraken_buffer=kr)
    # Neither ticked -> stale.
    assert feeds.feeds_fresh(now=1000.0) is False
    cb.add(1000.0, 61000.0)
    kr.add(1000.0, 61005.0)
    assert feeds.feeds_fresh(now=1000.2) is True
    # Kraken goes stale -> whole gate fails.
    assert feeds.feeds_fresh(now=1000.8) is False


# ---- full paper-mode telemetry loop ----------------------------------------
class _AlwaysYesEdge:
    name = "always_yes"

    def availability(self):
        return EdgeAvailability(available=True, reason="test")

    def generate(self, rows):
        r = rows[0]
        return [EdgeSignal(int(r["window_id"]), "BTC", float(r["ts"]), "yes",
                           float(r["market_mid"]), outcome=int(r.get("outcome", 0)),
                           is_maker=False)]


class _AbstainEdge:
    name = "abstain"

    def availability(self):
        return EdgeAvailability(available=True, reason="test")

    def generate(self, rows):
        r = rows[0]
        return [EdgeSignal(int(r["window_id"]), "BTC", float(r["ts"]), None,
                           float(r["market_mid"]), outcome=0)]


def _loop(tmp_path, edge, *, live_feeds=None, wallet_risk_pct=2.0):
    cfg = WhaleSharkConfig(lane_status=LaneStatus.UNDER_DEVELOPMENT, paper_mode=True,
                           wallet_risk_pct=wallet_risk_pct)
    ledger = WhaleSharkLedger(path=tmp_path / "ws.db")

    class _Explode:
        async def place_order(self, **k):  # noqa: ANN003
            raise AssertionError("live order reached in paper mode!")

    adapter = WhaleSharkExecutionAdapter(cfg, ledger=ledger, kalshi_client=_Explode())
    guards = WhaleSharkGuards(cfg)
    return WhaleSharkStrategyLoop(cfg, adapter=adapter, guards=guards,
                                  edge=edge, live_feeds=live_feeds)


def _window():
    # Real two-sided YES book: paper fills price off it (no synthetic mid+/-1c).
    return {"window_id": 1, "asset": "BTC", "ts": 1.0, "market_mid": 0.45,
            "yes_bid": 0.44, "yes_ask": 0.46, "outcome": 1, "ticker": "KXBTC15M-T"}


def test_loop_stale_feed_halts_before_any_order(tmp_path):
    cfg = WhaleSharkConfig(max_spot_staleness_ms=500)
    feeds = WhaleSharkLiveFeeds(cfg, kraken_buffer=KrakenTickBuffer())  # never ticked -> stale
    loop = _loop(tmp_path, _AlwaysYesEdge(), live_feeds=feeds)
    res = asyncio.run(loop.process_window(_window(), wallet_balance=500.0, gross_edge_cents=8.0, now=1000.0))
    assert res["action"] == "stale_feed_halt"
    assert res["submitted"] is False
    assert loop.telemetry.stale_feed_blocks == 1


def test_loop_abstain_when_edge_has_no_side(tmp_path):
    loop = _loop(tmp_path, _AbstainEdge())
    res = asyncio.run(loop.process_window(_window(), wallet_balance=500.0, gross_edge_cents=8.0))
    assert res["action"] == "abstain"
    assert loop.telemetry.abstains == 1


def test_loop_size_skip_on_small_wallet(tmp_path):
    loop = _loop(tmp_path, _AlwaysYesEdge())
    # $29 * 2% = $0.58 -> at 45c, C=1; but tiny edge vs fee -> depends. Use $10 wallet
    # so $0.20 risk / 0.45 = C=0 -> size_skip.
    res = asyncio.run(loop.process_window(_window(), wallet_balance=10.0, gross_edge_cents=1.0))
    assert res["action"] == "size_skip"
    assert loop.telemetry.size_skips == 1


def test_loop_paper_submit_records_fill_and_never_calls_live(tmp_path):
    loop = _loop(tmp_path, _AlwaysYesEdge())
    res = asyncio.run(loop.process_window(_window(), wallet_balance=500.0, gross_edge_cents=8.0))
    assert res["action"] == "submitted"
    assert res["result"]["is_paper"] is True
    assert loop.telemetry.paper_fills == 1
    assert loop.adapter.ledger.paper_stats()["n"] == 1
    assert loop.adapter.ledger.live_stats()["n"] == 0


def test_loop_second_position_blocked_by_per_window_cap(tmp_path):
    loop = _loop(tmp_path, _AlwaysYesEdge())
    asyncio.run(loop.process_window(_window(), wallet_balance=500.0, gross_edge_cents=8.0))
    res2 = asyncio.run(loop.process_window(_window(), wallet_balance=500.0, gross_edge_cents=8.0))
    assert res2["action"] == "guard_block"
    assert res2["reason"] == "max_positions_per_window"
    assert loop.telemetry.guard_blocks == 1
