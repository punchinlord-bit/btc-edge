"""Standalone verification for the Active 1-Hour High-Conviction Sniper engine.

Run with:  python verify_hourly_sniper.py

Feeds three synthetic market states into ``HourlySniperEngine`` against a mocked
Kalshi ``KXBTCD`` 5-strike ladder around BTC $80,400 and asserts:

  1. State A (low-conviction chop)       -> engine stays 100% FLAT.
  2. State B (Tier-3 breakout + 15m OK)  -> selects the ATM strike, applies 2.25x,
                                             and respects the portfolio heat cap.
  3. State C (mid-hour reversal)         -> +20c profit-lock exit triggers when the
                                             15m sub-model flips against the 1H side.

Exits non-zero on any failure so it can be gated in CI / runbook automation.
"""

from __future__ import annotations

import math

from btc_edge.execution.hourly_sniper_engine import (
    HourlyModelState,
    HourlySniperEngine,
    OpenPosition,
    compute_1h_prediction,
    conviction_tier,
    select_optimal_hourly_strike,
)
from btc_edge.execution.risk_gate import PortfolioHeatGate

SIGMA_1H = 0.005 / math.sqrt(3600.0)  # ~0.5% hourly realized vol, per-second


def _mock_kxbtcd_ladder() -> list[dict]:
    """5-strike KXBTCD ladder around BTC $80,400 with realistic bid/ask spreads.

    The ATM $80,400 strike carries a 2c spread; deep-ITM ($80,000) is quoted above
    the 78c ceiling and deep-OTM ($80,750) near the 22c floor so only the ATM
    strike can clear the anti-nickel-and-dime edge gate under a bullish signal.
    """
    return [
        {"ticker": "KXBTCD-80000", "strike_type": "greater", "floor_strike": 80000.0,
         "yes_bid": 86, "yes_ask": 88},
        {"ticker": "KXBTCD-80250", "strike_type": "greater", "floor_strike": 80250.0,
         "yes_bid": 73, "yes_ask": 75},
        {"ticker": "KXBTCD-80400", "strike_type": "greater", "floor_strike": 80400.0,
         "yes_bid": 49, "yes_ask": 51},
        {"ticker": "KXBTCD-80500", "strike_type": "greater", "floor_strike": 80500.0,
         "yes_bid": 46, "yes_ask": 48},
        {"ticker": "KXBTCD-80750", "strike_type": "greater", "floor_strike": 80750.0,
         "yes_bid": 22, "yes_ask": 24},
    ]


def _state_a() -> HourlyModelState:
    """Low-conviction chop: mean-reverting, weak flow, no directional edge."""
    return HourlyModelState(
        spot_price=80400.0, hour_open_price=80400.0, sigma_1h=SIGMA_1H,
        regime_5w="mean_reverting", cvd_60m=0.2, cvd_15m=0.2,
        momentum_15m_agree=0.3, t_rem_1h=1800.0,
    )


def _state_b() -> HourlyModelState:
    """Tier-3 high-conviction breakout: trending up, strong CVD + momentum."""
    return HourlyModelState(
        spot_price=80400.0, hour_open_price=80400.0, sigma_1h=SIGMA_1H,
        regime_5w="trending_up", cvd_60m=1.0, cvd_15m=1.0,
        momentum_15m_agree=0.9, t_rem_1h=1800.0,
    )


def test_1_state_a_stays_flat() -> None:
    engine = HourlySniperEngine()
    d = engine.evaluate(
        model_state=_state_a(), markets=_mock_kxbtcd_ladder(), p_15m=0.5, edge_15m=0.0
    )
    assert d.action == "FLAT", f"expected FLAT, got {d.action} ({d.reason})"
    assert engine.open_position is None


def test_2_state_b_tier3_atm_and_sizing() -> None:
    engine = HourlySniperEngine()
    # Sizing clamps to MAX_HOURLY_EXPOSURE_PCT of REAL equity and fails closed
    # when equity is unknown, so publish a live figure before evaluating.
    engine.set_equity_dollars(1_000.0)
    d = engine.evaluate(
        model_state=_state_b(), markets=_mock_kxbtcd_ladder(), p_15m=0.70, edge_15m=0.15
    )
    assert d.action == "BUY", f"expected BUY, got {d.action} ({d.reason})"
    assert d.strike == 80400.0, f"expected ATM strike 80400, got {d.strike}"
    assert d.side == "up", f"expected 'up', got {d.side}"
    assert d.tier == 3, f"expected tier 3, got {d.tier}"
    assert d.multiplier == 2.25, f"expected 2.25x, got {d.multiplier}"
    assert d.notional_dollars > 0.0
    assert d.notional_dollars <= engine.max_dollar_risk, (
        f"notional {d.notional_dollars} exceeded MAX_1H_DOLLAR_RISK {engine.max_dollar_risk}"
    )
    assert d.notional_dollars <= engine.heat_gate.available(d.side), (
        f"notional {d.notional_dollars} exceeded heat headroom {engine.heat_gate.available(d.side)}"
    )
    # THE 40% RULE: the static dollar caps above are only ceilings. On a small
    # account the equity fraction is what actually binds, and it must always.
    assert d.notional_dollars <= engine.equity_dollars * engine.max_hourly_exposure_pct, (
        f"notional {d.notional_dollars} exceeded the 40% equity cap "
        f"({engine.equity_dollars * engine.max_hourly_exposure_pct:.2f})"
    )


def test_3_state_b_respects_heat_cap() -> None:
    gate = PortfolioHeatGate(max_directional_exposure=4.0)
    gate.register("up", 3.0)  # only $1.00 headroom remains on the up side
    engine = HourlySniperEngine(heat_gate=gate)
    engine.set_equity_dollars(1_000.0)
    d = engine.evaluate(
        model_state=_state_b(), markets=_mock_kxbtcd_ladder(), p_15m=0.70, edge_15m=0.15
    )
    assert d.action == "BUY"
    assert d.notional_dollars <= gate.available("up"), (
        f"notional {d.notional_dollars} breached heat cap (headroom {gate.available('up')})"
    )
    assert d.notional_dollars <= engine.max_dollar_risk


def test_4_state_c_midhour_profit_lock() -> None:
    engine = HourlySniperEngine()
    engine.open_position = OpenPosition(
        ticker="KXBTCD-80400", side="up", strike=80400.0, strike_type="greater",
        entry_price=0.50, entry_cents=50.0, contracts=4.0, notional_dollars=2.04,
        tier=3, multiplier=2.25, opened_at=0.0,
    )
    # Up +20c but the 15m sub-model flips bearish (p_15m = 0.30 opposes up by >0.12).
    assert engine.check_profit_lock(p_15m=0.30, edge_15m=-0.20, current_mark_price=0.70) is True
    # Same +20c but the 15m still agrees -> no premature exit.
    assert engine.check_profit_lock(p_15m=0.60, edge_15m=0.10, current_mark_price=0.70) is False
    # Below the +18c profit threshold -> no exit even with a bearish flip.
    assert engine.check_profit_lock(p_15m=0.30, edge_15m=-0.20, current_mark_price=0.60) is False


def test_5_prediction_and_tiers() -> None:
    pred = compute_1h_prediction(_state_b(), strike_price=80400.0)
    assert 0.0 < pred.p_1h < 1.0
    assert pred.dist_from_1h_open == 0.0  # spot == open at a flat open
    assert conviction_tier(0.09, 0.70, False) == (1, 1.25)
    assert conviction_tier(0.12, 0.75, False) == (2, 1.75)
    assert conviction_tier(0.16, 0.80, True) == (3, 2.25)
    assert conviction_tier(0.16, 0.80, False) == (2, 1.75)  # no unanimity -> fall back
    assert conviction_tier(0.05, 0.90, True) == (0, 0.0)   # below any edge band
    cand = select_optimal_hourly_strike(_mock_kxbtcd_ladder(), 80400.0, _state_b())
    assert cand is not None and cand.strike == 80400.0


if __name__ == "__main__":
    import sys

    tests = sorted(
        (n, f) for n, f in globals().items() if n.startswith("test_") and callable(f)
    )
    failures = 0
    for name, fn in tests:
        try:
            fn()
            print(f"PASS {name}")
        except AssertionError as exc:
            failures += 1
            print(f"FAIL {name}: {exc}")
        except Exception as exc:  # noqa: BLE001
            failures += 1
            print(f"ERROR {name}: {exc!r}")
    print(f"\n{len(tests) - failures} passed, {failures} failed")
    sys.exit(1 if failures else 0)
