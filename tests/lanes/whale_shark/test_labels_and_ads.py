"""Verification (d): every ad/alert/status renders [UNDER DEVELOPMENT] (+ [PAPER MODE])."""
from __future__ import annotations

from btc_edge.lanes.whale_shark import alerts
from btc_edge.lanes.whale_shark.config import WhaleSharkConfig
from btc_edge.lanes.whale_shark.labels import (
    PAPER_MODE_BADGE,
    UNDER_DEVELOPMENT_BADGE,
    badge,
)
from btc_edge.lanes.whale_shark.lane_status import LaneStatus
from btc_edge.lanes.whale_shark.ledger import WhaleSharkLedger


def test_badge_under_development_and_paper():
    cfg = WhaleSharkConfig(lane_status=LaneStatus.UNDER_DEVELOPMENT, paper_mode=True)
    b = badge(cfg.lane_status, cfg.paper_mode)
    assert UNDER_DEVELOPMENT_BADGE in b
    assert PAPER_MODE_BADGE in b


def test_badge_paper_testing_still_experimental():
    cfg = WhaleSharkConfig(lane_status=LaneStatus.PAPER_TESTING, paper_mode=True)
    b = badge(cfg.lane_status, cfg.paper_mode)
    assert UNDER_DEVELOPMENT_BADGE in b


def test_live_no_paper_drops_experimental_badge():
    cfg = WhaleSharkConfig(lane_status=LaneStatus.LIVE, paper_mode=False)
    b = badge(cfg.lane_status, cfg.paper_mode)
    assert UNDER_DEVELOPMENT_BADGE not in b
    assert PAPER_MODE_BADGE not in b


def test_every_public_formatter_is_badge_wrapped():
    """Parametrized over EVERY public formatter: each output carries the badge."""
    cfg = WhaleSharkConfig(lane_status=LaneStatus.UNDER_DEVELOPMENT, paper_mode=True)
    outputs = [
        alerts.trade_alert(cfg, ticker="KXBTC15M-T", side="yes",
                           result={"is_paper": True, "filled_contracts": 2,
                                   "fill_price_cents": 55, "fee_cents": 1, "status": "filled"}),
        alerts.promo_ad(cfg, headline="Whale Shark is coming"),
        alerts.digest(cfg, paper_stats={"n": 3, "wins": 2, "losses": 1, "pnl_cents": 42}),
    ]
    for out in outputs:
        assert UNDER_DEVELOPMENT_BADGE in out, f"missing badge in: {out[:60]}"
        assert PAPER_MODE_BADGE in out


def test_api_status_block_carries_badge_and_state():
    cfg = WhaleSharkConfig(lane_status=LaneStatus.UNDER_DEVELOPMENT, paper_mode=True)
    block = alerts.api_status_block(cfg)
    assert block["lane"] == "whale_shark"
    assert block["lane_status"] == "UNDER_DEVELOPMENT"
    assert block["paper_mode"] is True
    assert block["live_execution_allowed"] is False
    assert UNDER_DEVELOPMENT_BADGE in block["badge"]


def test_paper_pnl_excluded_from_live_stats(tmp_path):
    """Paper wins must NEVER appear in the lane's own live stats."""
    ledger = WhaleSharkLedger(path=tmp_path / "ws_ledger.db")
    fid = ledger.record_fill(
        ticker="KXBTC15M-T", asset="BTC", side="yes", contracts=2,
        entry_price_cents=55, fee_cents=1, is_paper=True, edge_name="late_window",
    )
    ledger.settle_fill(fid, pnl_cents=90, won=True)
    assert ledger.paper_stats()["wins"] == 1
    assert ledger.paper_stats()["pnl_cents"] == 90
    # Live stats stay empty — paper performance cannot leak into live ads.
    assert ledger.live_stats()["n"] == 0
    assert ledger.live_stats()["wins"] == 0
    assert ledger.live_stats()["pnl_cents"] == 0
