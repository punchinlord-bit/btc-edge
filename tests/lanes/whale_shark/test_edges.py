"""Phase 2 verification: edge availability honesty + N(d2) math correctness."""
from __future__ import annotations

from btc_edge.lanes.whale_shark.research.edges import (
    CrossVenueEdge,
    LateWindowConfluenceEdge,
    LeadLagEdge,
    MakerSpreadEdge,
    OptionIVEdge,
)
from btc_edge.lanes.whale_shark.research.edges.edge3_option_iv import (
    binary_call_fair_value,
)


def test_edges_requiring_missing_feeds_report_unavailable():
    # Edge 3 (Deribit IV) and Edge 4 (Polymarket) have no historical feed.
    for Edge in (OptionIVEdge, CrossVenueEdge):
        av = Edge().availability()
        assert av.available is False
        assert "missing_historical_feed" in av.reason
        assert av.missing_feeds  # names the missing feeds, no fabrication


def test_available_edges_declare_proxy_or_partial_honestly():
    assert LeadLagEdge().availability().available is True
    assert "proxy_only" in LeadLagEdge().availability().reason
    assert MakerSpreadEdge().availability().available is True
    assert "partial" in LateWindowConfluenceEdge().availability().reason


def test_nd2_fair_value_bounds_and_monotonicity():
    # At-the-money with time left -> near 0.5.
    atm = binary_call_fair_value(100.0, 100.0, 0.60, 15.0)
    assert 0.4 < atm < 0.6
    # Deep in the money -> approaches 1.0.
    itm = binary_call_fair_value(120.0, 100.0, 0.60, 15.0)
    assert itm > atm
    # Deep out of the money -> approaches 0.0.
    otm = binary_call_fair_value(80.0, 100.0, 0.60, 15.0)
    assert otm < atm
    # All results are valid probabilities.
    for v in (atm, itm, otm):
        assert 0.0 <= v <= 1.0


def test_late_window_edge_only_trades_on_whale_confluence():
    edge = LateWindowConfluenceEdge()
    rows = [
        {"window_id": 1, "asset": "BTC", "ts": 1.0, "market_mid": 0.5,
         "outcome": 1, "whale_side": "yes", "whale_n": 2},
        {"window_id": 2, "asset": "BTC", "ts": 2.0, "market_mid": 0.5,
         "outcome": 0, "whale_side": None, "whale_n": 0},
    ]
    sigs = edge.generate(rows)
    assert sigs[0].side == "yes"   # whale present -> trade whale side
    assert sigs[1].side is None    # no whale -> abstain
