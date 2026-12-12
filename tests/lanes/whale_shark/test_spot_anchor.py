"""The runner's freshness anchor uses real-time WS sources, not the REST stamp."""

from types import SimpleNamespace

from btc_edge.lanes.whale_shark.spot_anchor import QuorumSpotAnchor


def test_anchor_prefers_freshest_ws_venue_over_stale_rest_stamp():
    now = 10_000.0
    state = SimpleNamespace(feed_updated_at=now - 7.5, btc_price=100_000.0,
                            spot_ts={"kalshi": now - 2.0}, spot_prices={"kalshi": 100_010.0})
    feed = SimpleNamespace(_venues={"coinbase": SimpleNamespace(local_recv_ts=now - 0.12, mid_price=100_020.0)},
                           synthetic_brti=100_015.0)
    a = QuorumSpotAnchor(state, quorum_feed_fn=lambda: feed)
    assert abs(a.age_ms(now) - 120.0) < 1e-6  # was 7500ms on the REST stamp -> stale halt
    assert a.last_price() == 100_015.0 and a.last.price == 100_015.0


def test_anchor_never_invents_freshness():
    a = QuorumSpotAnchor(SimpleNamespace(feed_updated_at=0.0, btc_price=None), quorum_feed_fn=lambda: None)
    assert a.age_ms(1.0) is None and a.last is None
    s = SimpleNamespace(feed_updated_at=5.0, btc_price=1.0)
    assert QuorumSpotAnchor(s, quorum_feed_fn=lambda: None).age_ms(6.0) == 1000.0
