"""Standalone verification of the Phase 2/3/4 execution & exit overhaul.

Imports the production functions/classes directly (no mocks) and asserts the six
production invariants plus a crowd_fade sanity check. Runnable two ways:

    python tests/verify_exit_and_fills.py     # standalone (prints PASS/FAIL per test)
    pytest tests/verify_exit_and_fills.py     # pytest discovery
"""

from __future__ import annotations

from btc_edge.execution.trading_loop import evaluate_exit_gate, resolve_maker_fill_price
from btc_edge.strategies.base import MarketContext
from btc_edge.strategies.crowd_follow import CrowdFadeStrategy


def _gate(
    entry: float,
    bid: float,
    ask: float,
    *,
    spot_confirmed_against: bool = False,
    time_remaining: float = 300.0,
    now_ts: float = 0.0,
    peak_bid: float | None = None,
    breach_start_ts: float | None = None,
    exit_in_flight_ts: float | None = None,
):
    return evaluate_exit_gate(
        entry_price=entry,
        current_bid=bid,
        current_ask=ask,
        spot_confirmed_against=spot_confirmed_against,
        time_remaining=time_remaining,
        now_ts=now_ts,
        peak_bid=peak_bid,
        breach_start_ts=breach_start_ts,
        exit_in_flight_ts=exit_in_flight_ts,
    )


def test_1_maker_fill_price_bug() -> None:
    """A 'down' (NO) maker fill at maker_price=0.385 records 0.385, never 0.99, and
    does not trigger an immediate hard stop."""
    assert resolve_maker_fill_price(0.385) == 0.385
    assert resolve_maker_fill_price(0.385) != 0.99
    reason, peak, _ = _gate(0.385, 0.375, 0.385)
    assert reason is None, f"expected hold, got {reason}"
    assert peak == 0.385


def test_2_liquidity_vacuum_protection() -> None:
    """A single wide-book tick (spread 0.35) must NOT fire; persisting 1.6s must."""
    reason, peak, breach = _gate(0.42, 0.10, 0.45, now_ts=0.0)
    assert reason is None, f"wide-book tick fired {reason}"
    assert breach == 0.0, "persistence timer should have started"
    reason2, _, _ = _gate(
        0.42, 0.10, 0.45, now_ts=1.6, peak_bid=peak, breach_start_ts=breach
    )
    assert reason2 == "hard_stop_persisted", f"got {reason2}"


def test_3_fast_unconfirmed_crash() -> None:
    """bid=0.15 (<=0.16) on a tight book (spread 0.05), no spot confirm => immediate."""
    reason, _, _ = _gate(0.48, 0.15, 0.20, spot_confirmed_against=False)
    assert reason == "hard_stop_tight_book", f"got {reason}"


def test_4_max_loss_guard() -> None:
    """pnl = 0.30 - 0.55 = -0.25 (<= -0.24) on a tight book => immediate."""
    reason, _, _ = _gate(0.55, 0.30, 0.35, spot_confirmed_against=False)
    assert reason == "hard_stop_tight_book", f"got {reason}"


def test_5_expanded_tp_and_trailing_ratchet() -> None:
    """No premature +12c scalp; +26c target fires; trailing ratchet locks +9c."""
    # +12c -> hold (no premature scalp), peak tracks to 0.50.
    reason, peak, _ = _gate(0.38, 0.50, 0.53)
    assert reason is None, f"premature +12c scalp fired {reason}"
    assert peak == 0.50
    # +18c -> hold, peak tracks to 0.56.
    reason, peak, _ = _gate(0.38, 0.56, 0.59, peak_bid=peak)
    assert reason is None, f"expected hold at +18c, got {reason}"
    assert peak == 0.56
    # 9c pullback from the 0.56 peak -> trailing lock fires (+9c locked).
    reason, _, _ = _gate(0.38, 0.47, 0.50, peak_bid=peak)
    assert reason == "tp_trailing_lock", f"got {reason}"
    # Alternative rally to +26c -> expanded target fires.
    reason2, _, _ = _gate(0.38, 0.64, 0.67)
    assert reason2 == "tp_target_26c", f"got {reason2}"


def test_6_duplicate_exit_stampede_guard() -> None:
    """An in-flight exit suppresses a re-fire on a rapid next tick."""
    reason, _, _ = _gate(0.48, 0.15, 0.20, now_ts=100.0)
    assert reason == "hard_stop_tight_book", f"got {reason}"
    reason2, _, _ = _gate(0.48, 0.15, 0.20, now_ts=100.2, exit_in_flight_ts=100.0)
    assert reason2 is None, f"in-flight exit was not suppressed: {reason2}"


def test_7_crowd_fade_inverts_side_and_is_shadow_only() -> None:
    """crowd_fade flips crowd_follow's side and is marked shadow_only (never live)."""
    ctx = MarketContext(
        venue="kalshi",
        timeframe_seconds=900,
        window_ts=1000,
        window_open_price=100000.0,
        current_spot=100500.0,
        time_remaining=240.0,
        contract_price=0.65,
        prob_estimate=0.70,
        window_delta_pct=0.05,
        option_implied_prob=0.60,
        book_imbalance=0.40,
        micro_acceleration=0.01,
        regime="DAMPENING",
        bids=[(0.64, 100.0), (0.63, 50.0)],
        asks=[(0.66, 100.0), (0.67, 50.0)],
        realized_vol=0.2,
        implied_vol=0.45,
    )
    decisions = CrowdFadeStrategy().evaluate(ctx)
    assert decisions, "crowd_fade should fire when the confluence rule matches"
    d = decisions[0]
    assert d.side == "down", f"crowd_fade should fade 'up' (delta>0), got {d.side}"
    assert d.shadow_only is True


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
