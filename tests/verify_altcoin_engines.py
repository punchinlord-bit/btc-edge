"""Verification of the BTC lead-lag gate + KXETH15M / KXSOL15M micro-engine init."""

from __future__ import annotations

from btc_edge.config import load_settings
from btc_edge.execution.router import Router
from btc_edge.execution.trading_loop import TRADING_WINDOWS
from btc_edge.strategies.altcoin_gate import (
    btc_lead_lag_gate,
    btc_velocity_1m,
    btc_velocity_5m,
)
from btc_edge.strategies.base import StrategyDecision


def test_1_velocity_helpers() -> None:
    flat = [100.0] * 100
    assert btc_velocity_1m(flat) == 0.0
    assert btc_velocity_5m(flat) == 0.0
    rising = [100.0 + i * 0.1 for i in range(60)]
    assert btc_velocity_1m(rising) > 0.0
    falling = [100.0 - i * 0.1 for i in range(60)]
    assert btc_velocity_1m(falling) < 0.0


def test_2_lead_lag_gate_alignment() -> None:
    rising = [100.0 + i * 0.2 for i in range(400)]
    falling = [100.0 - i * 0.2 for i in range(400)]
    flat = [100.0] * 400

    ok, _ = btc_lead_lag_gate("up", rising, spread_cents=2.0)
    assert ok is True

    ok, _ = btc_lead_lag_gate("down", falling, spread_cents=2.0)
    assert ok is True

    # Fading BTC (up signal while BTC is falling) -> vetoed.
    ok, reason = btc_lead_lag_gate("up", falling, spread_cents=2.0)
    assert ok is False and "lead-lag veto" in reason

    # BTC flat -> no alignment -> vetoed.
    ok, _ = btc_lead_lag_gate("up", flat, spread_cents=2.0)
    assert ok is False


def test_3_lead_lag_gate_spread_cap() -> None:
    rising = [100.0 + i * 0.2 for i in range(400)]
    ok, reason = btc_lead_lag_gate("up", rising, spread_cents=5.0)
    assert ok is False and "spread" in reason
    ok, _ = btc_lead_lag_gate("up", rising, spread_cents=3.0)
    assert ok is True


def test_4_altcoin_engine_init() -> None:
    assert (900, "kalshi_eth", "15m") in TRADING_WINDOWS
    assert (900, "kalshi_sol", "15m") in TRADING_WINDOWS


def test_5_altcoin_micro_cap_sizing() -> None:
    settings = load_settings()
    router = Router(settings)

    def _size(venue: str) -> float:
        d = StrategyDecision(
            strategy="momentum", side="up", action="buy", price=0.50, size=0.0,
            order_type="taker", reason="test", prob_estimate=0.70, ev_estimate=0.0,
        )
        return router.size_for(d, venue=venue)

    # ETH/SOL are locked to 1 contract regardless of a huge edge.
    assert _size("kalshi_eth") == 1.0
    assert _size("kalshi_sol") == 1.0
    # BTC still scales with conviction (0.70 vs 0.50 = 20¢ edge -> 4 contracts).
    assert _size("kalshi") == 4.0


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
