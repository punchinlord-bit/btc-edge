"""Verification suite for the Dual-Quorum Constituent Feed + Settlement Lock engine."""

from __future__ import annotations

from btc_edge.fast_quorum_feed import ConstituentQuorumFeed, SettlementLockEngine


def test_1_single_venue_bad_tick_rejection() -> None:
    feed = ConstituentQuorumFeed()
    feed._on_coinbase({"type": "ticker", "best_bid": "85119", "best_ask": "85121"})  # +$120
    feed._on_kraken({"data": [{"bid": "84999", "ask": "85001"}]})
    feed._on_bitstamp({"event": "trade", "data": {"price": "85000"}})
    v = feed.get_verified_brti_now()
    assert v["venue_outlier_detected"] is True
    assert abs(v["synthetic_brti"] - 85000.0) < 10.0
    assert v["quorum_impulse_ok"] is False


def test_2_dual_venue_confirmed_impulse() -> None:
    feed = ConstituentQuorumFeed()
    feed._on_coinbase({"type": "ticker", "best_bid": "84999", "best_ask": "85001"})
    feed._on_kraken({"data": [{"bid": "84999", "ask": "85001"}]})
    feed._on_bitstamp({"event": "trade", "data": {"price": "85000"}})
    # Coinbase + Kraken +$25 within the impulse window.
    feed._on_coinbase({"type": "ticker", "best_bid": "85024", "best_ask": "85026"})
    feed._on_kraken({"data": [{"bid": "85024", "ask": "85026"}]})
    v = feed.get_verified_brti_now()
    assert v["quorum_impulse_ok"] is True
    assert abs(v["synthetic_brti"] - 85025.0) < 10.0


def test_3_basis_offset_neutralization() -> None:
    feed = ConstituentQuorumFeed(reference_feed=lambda: 85000.0)
    for _ in range(200):
        feed._on_coinbase({"type": "ticker", "best_bid": "85011", "best_ask": "85013"})  # +$12
    assert abs(feed._venues["coinbase"].ema_basis_offset - 12.0) < 1.0
    adj = feed._venues["coinbase"].mid_price - feed._venues["coinbase"].ema_basis_offset
    assert abs(adj - 85000.0) < 1.0


def test_4_final_60s_settlement_lock() -> None:
    engine = SettlementLockEngine(85000.0)
    for _ in range(45):
        engine.record_print(85040.0)
    c = engine.compute(85040.0, sigma_1s=10.0)
    assert abs(c["required_remaining_avg"] - 84880.0) < 0.01
    assert c["prob_settlement_yes"] >= 0.98


def test_5_anti_snipe_maker_reflex() -> None:
    feed = ConstituentQuorumFeed()
    cancels: list[str] = []
    feed.maker_side = "yes"
    feed.maker_cancel_callback = lambda reason: cancels.append(reason)
    feed._on_coinbase({"type": "ticker", "best_bid": "84999", "best_ask": "85001"})
    feed._on_kraken({"data": [{"bid": "84999", "ask": "85001"}]})
    feed._on_bitstamp({"event": "trade", "data": {"price": "85000"}})
    # Coinbase + Kraken drop -$22 in 120ms -> adverse impulse against a YES bid.
    feed._on_coinbase({"type": "ticker", "best_bid": "84977", "best_ask": "84979"})
    feed._on_kraken({"data": [{"bid": "84977", "ask": "84979"}]})
    assert "maker_adverse_abort" in cancels


if __name__ == "__main__":
    import sys

    failures = 0
    tests = sorted((n, f) for n, f in globals().items() if n.startswith("test_") and callable(f))
    for name, fn in tests:
        try:
            fn()
            print(f"PASS {name}")
        except AssertionError as exc:  # noqa: PERF203
            failures += 1
            print(f"FAIL {name}: {exc}")
        except Exception as exc:  # noqa: BLE001
            failures += 1
            print(f"ERROR {name}: {exc!r}")
    print(f"\n{len(tests) - failures} passed, {failures} failed")
    sys.exit(1 if failures else 0)
