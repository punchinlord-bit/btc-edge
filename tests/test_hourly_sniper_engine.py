"""Regression tests for the 1H sniper decision engine.

These pin the four defects that produced 100% FLAT days (zero trades while the
engine was live):

1. ``_fetch_markets`` never sent ``status=open`` (Kalshi's default filter returns
   only *unopened* markets) and never paginated, so the ladder came back empty.
2. Entry gating used wall-clock ":02-:52 of the hour" against a ~25h daily
   contract instead of the contract's own time to settlement.
3. ``regime_5w`` / ``momentum_15m_agree`` were never populated, which capped
   ``confidence`` at 0.60 - below ``MIN_1H_CONFIDENCE`` (0.66) - making BUY
   mathematically impossible.
4. ``conviction_tier`` matched disjoint confidence slices, discarding strong
   setups that fell in the gap between two bands.

No network or exchange access is exercised here.
"""

from __future__ import annotations

import asyncio
import time

from btc_edge.execution.hourly_sniper_engine import (
    MAX_SECONDS_TO_EXPIRY,
    MIN_1H_CONFIDENCE,
    MIN_SECONDS_TO_EXPIRY,
    STRIKE_BAND_PCT,
    HourlyDecision,
    HourlyModelState,
    HourlySniperEngine,
    _confidence,
    conviction_tier,
    select_optimal_hourly_strike,
    strike_band_pct,
)


class _StubClient:
    """Records the params the engine asks for and serves a fixed ladder."""

    def __init__(self, markets: list[dict]) -> None:
        self.markets = markets
        self.calls: list[tuple] = []

    async def get_series_markets_paged(self, series, *, status=None, limit=200, max_pages=6):
        self.calls.append((series, status, limit))
        return list(self.markets)


def _market(
    ticker: str,
    strike: float,
    ask_c: float,
    bid_c: float,
    *,
    open_ts: float,
    close_ts: float,
) -> dict:
    return {
        "ticker": ticker,
        "strike_type": "greater",
        "floor_strike": strike,
        "yes_ask_dollars": ask_c / 100.0,
        "yes_bid_dollars": bid_c / 100.0,
        "open_time": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(open_ts)),
        "close_time": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(close_ts)),
    }


def test_fetch_markets_requests_open_status_and_keeps_single_expiry():
    """The ladder fetch must ask for OPEN markets and never mix expirations."""
    now = time.time()
    near_close = now + 3600
    far_close = now + 26 * 3600
    stub = _StubClient(
        [
            _market("NEAR-A", 75_500, 55, 54, open_ts=now - 60, close_ts=near_close),
            _market("NEAR-B", 75_750, 44, 43, open_ts=now - 60, close_ts=near_close),
            _market("FAR-A", 80_000, 30, 29, open_ts=now - 60, close_ts=far_close),
        ]
    )
    engine = HourlySniperEngine(kalshi_client=stub)

    window = asyncio.run(engine._fetch_markets())

    assert stub.calls and stub.calls[0][1] == "open", "must request status=open"
    assert {m["ticker"] for m in window} == {"NEAR-A", "NEAR-B"}
    assert engine._active_expiry_ts is not None
    assert abs(engine._active_expiry_ts - near_close) < 2


def test_model_state_horizon_comes_from_contract_expiry_not_wall_clock():
    """t_rem must be the contract's time to settlement, not the top of the hour."""
    now = time.time()
    engine = HourlySniperEngine(kalshi_client=None)
    engine._active_expiry_ts = now + 20 * 3600

    state = engine._build_model_state(75_000.0, [(now - 60, 75_000.0), (now, 75_000.0)], now)

    assert 19.9 * 3600 < state.t_rem_1h <= 20.0 * 3600 + 1


def test_model_state_populates_regime_and_momentum_so_confidence_can_clear_gate():
    """Regression: confidence used to cap at 0.60 < MIN_1H_CONFIDENCE (0.66)."""
    now = time.time()
    engine = HourlySniperEngine(kalshi_client=None)
    engine._active_expiry_ts = now + 12 * 3600

    # Strong, low-noise uptrend across the 5h lookback -> trending_up.
    history = []
    price = 70_000.0
    for i in range(0, 5 * 3600, 30):
        price *= 1.00002
        history.append((now - 5 * 3600 + i, price))

    state = engine._build_model_state(price, history, now, p_15m=0.60, edge_15m=0.06)

    assert state.regime_5w == "trending_up"
    assert state.momentum_15m_agree > 0
    conf = _confidence(state, edge=0.16)
    assert conf >= MIN_1H_CONFIDENCE, f"confidence {conf:.3f} unreachable"
    assert conviction_tier(0.16, conf, unanimous=True)[0] >= 1


def test_conviction_tier_has_no_gaps_between_bands():
    """Every (edge, confidence) combination above the floor must map to a tier."""
    for edge in (0.086, 0.10, 0.12, 0.15, 0.20, 0.30, 0.50):
        for conf in (0.30, 0.50, 0.66, 0.70, 0.75, 0.79, 0.85, 0.95):
            tier, mult = conviction_tier(edge, conf, unanimous=True)
            assert tier >= 1, f"gap at edge={edge} conf={conf}"
            assert mult > 0


def test_conviction_tier_degrades_tier3_without_unanimity():
    assert conviction_tier(0.30, 0.95, unanimous=False) == (2, 1.75)


def test_entry_gate_is_expiry_based():
    """Too-far and too-close horizons must FLAT for the right reason."""
    engine = HourlySniperEngine(kalshi_client=None)

    too_far = HourlyModelState(
        spot_price=75_000.0,
        hour_open_price=75_000.0,
        sigma_1h=3e-5,
        regime_5w="trending_up",
        t_rem_1h=MAX_SECONDS_TO_EXPIRY + 3600,
    )
    decision = engine.evaluate(model_state=too_far, markets=[], p_15m=0.6, edge_15m=0.05)
    assert decision.action == "FLAT"
    assert "final entry window" in decision.reason

    too_close = HourlyModelState(
        spot_price=75_000.0,
        hour_open_price=75_000.0,
        sigma_1h=3e-5,
        regime_5w="trending_up",
        t_rem_1h=MIN_SECONDS_TO_EXPIRY - 1,
    )
    decision = engine.evaluate(model_state=too_close, markets=[], p_15m=0.6, edge_15m=0.05)
    assert decision.action == "FLAT"
    assert "too close to expiry" in decision.reason


def test_strike_band_scales_with_horizon_vol_and_respects_bounds():
    cold = HourlyModelState(spot_price=75_000.0, hour_open_price=75_000.0, sigma_1h=0.0)
    assert strike_band_pct(cold) == STRIKE_BAND_PCT

    quiet = HourlyModelState(
        spot_price=75_000.0, hour_open_price=75_000.0, sigma_1h=2e-5, t_rem_1h=3600.0
    )
    wild = HourlyModelState(
        spot_price=75_000.0, hour_open_price=75_000.0, sigma_1h=5e-4, t_rem_1h=86_400.0
    )
    assert strike_band_pct(wild) > strike_band_pct(quiet) >= STRIKE_BAND_PCT
    assert strike_band_pct(wild) <= 0.06


def test_trending_regime_can_produce_a_buy_decision(monkeypatch):
    """End-to-end: a real trend tilt on a liquid ladder must be tradable."""
    now = time.time()
    # A genuine 1-HOUR contract: expires at the upcoming top of the hour, inside
    # the strict 90s < t_rem <= 3600s window the selector now enforces.
    close_ts = now + 3600
    spot = 75_594.0
    markets = [
        _market(
            f"KXBTCD-26NOV0817-T{strike}",
            strike,
            ask_c,
            ask_c - 1,
            open_ts=now - 3600,
            close_ts=close_ts,
        )
        for strike, ask_c in (
            (75_000, 74),
            (75_250, 65),
            (75_500, 55),
            (75_750, 44),
            (76_000, 34),
        )
    ]
    # This test pins the trend -> BUY decision logic, NOT the training micro-stake
    # lock. The lock clamps every 1H order to $0.50 by default, which cannot buy a
    # 55c contract (floor(0.50/0.55) == 0 -> FLAT). Raise the cap for this case so
    # the trend assertion still exercises a real fill; the lock itself is pinned
    # by ``test_hourly_training_micro_stake_lock_binds`` below.
    monkeypatch.setenv("HOURLY_TRAINING_MAX_USD", "100.00")
    # Pin the 🦈 SHARK 1H TRIAL DIAL to 100% (1.0) so the sizing math runs
    # against the FULL-SCALE baseline instead of the 10% trial sub-scale.
    monkeypatch.setattr(
        "btc_edge.execution.hourly_sniper_engine._shark_hourly_scale_fraction",
        lambda: 1.0,
    )
    engine = HourlySniperEngine(kalshi_client=None)
    # The 1H lane is fail-closed behind the 🦈 Shark 1H ARM GATE (default OFF).
    # This test pins trend -> BUY, so arm the lane explicitly.
    engine._shark_hourly_active = lambda: True  # noqa: ARG005
    # Sizing now clamps to MAX_HOURLY_EXPOSURE_PCT of REAL equity and fails
    # closed when equity is unknown, so publish a live figure before evaluating.
    engine.set_equity_dollars(1_000.0)
    engine._active_expiry_ts = close_ts
    state = HourlyModelState(
        spot_price=spot,
        hour_open_price=spot * 0.995,
        # A realistic 1h sigma (~1% 1-sigma move over the hour). The 3.56e-5
        # annualized floor would make a 1-hour strike near-certain and trip the
        # >25c "data problem" edge cap.
        sigma_1h=1.6e-4,
        regime_5w="trending_up",
        momentum_15m_agree=0.8,
        cvd_15m=0.8,
        t_rem_1h=close_ts - now,
    )

    cand = select_optimal_hourly_strike(markets, spot, state)
    assert cand is not None, "liquid ladder + uptrend must yield a candidate"

    decision = engine.evaluate(model_state=state, markets=markets, p_15m=0.6, edge_15m=0.06)
    assert decision.action == "BUY"
    assert decision.tier >= 1
    assert decision.contracts >= 1
    assert decision.notional_dollars > 0


# ---------------------------------------------------------------------------
# 1H MICRO-STAKE TRAINING LOCK + PRIMARY-ACCOUNT WHALE RESERVATION
# ---------------------------------------------------------------------------

def _sized_decision(engine, *, entry_price: float, multiplier: float = 2.25):
    """Run ``_apply_sizing`` on a hand-built BUY decision and return it."""
    decision = HourlyDecision(
        action="BUY",
        ticker="KXBTCD-26NOV0817-T75500",
        side="up",
        strike=75_500.0,
        contract_side="yes",
        entry_price=entry_price,
        p_1h=0.62,
        market_implied=entry_price,
        edge=0.09,
        confidence=0.72,
        tier=3,
        multiplier=multiplier,
    )
    engine._apply_sizing(decision)
    return decision


def test_hourly_training_micro_stake_lock_binds(monkeypatch):
    """The 1H lane may never size past its $0.50 per-order ceiling.

    A $1,000 equity account with full bankroll scaling would size this order in
    dollars, not cents. The micro-stake guard must clamp it to 50 cents — and
    when even $0.50 cannot buy one contract, the lane must SKIP rather than size
    up past the cap. The 🦈 1H trial dial is pinned to 100% so this exercises the
    full-scale baseline; ``max_dollar_risk`` is pinned to the same $0.50 so the
    bound stays binding once the dial scales the trial ceiling 10x.
    """
    monkeypatch.delenv("HOURLY_TRAINING_MAX_USD", raising=False)
    # Pin the 🦈 SHARK 1H TRIAL DIAL to 100% (1.0) so the sizing math runs
    # against the FULL-SCALE baseline instead of the 10% trial sub-scale.
    monkeypatch.setattr(
        "btc_edge.execution.hourly_sniper_engine._shark_hourly_scale_fraction",
        lambda: 1.0,
    )
    # At the 100% dial the trial ceiling scales 10x ($0.50 -> $5.00), so the
    # static per-position ceiling is pinned to $0.50 to keep the "never size
    # past 50 cents" bound genuinely binding (it is the smallest of the five
    # ceilings below). Without it the 40%-of-equity / 10x-dial ceilings win.
    engine = HourlySniperEngine(kalshi_client=None, max_dollar_risk=0.50)
    # Arm the Shark 1H lane so the ARM GATE does not flatten the decision before
    # the micro-stake lock under test ever runs.
    engine._shark_hourly_active = lambda: True  # noqa: ARG005
    engine.set_equity_dollars(1_000.0)
    # 30c contract: $0.50 buys exactly 1 contract, never the 40%-of-equity figure.
    decision = _sized_decision(engine, entry_price=0.30)
    assert decision.contracts == 1.0, decision.contracts
    assert decision.notional_dollars <= 0.50, decision.notional_dollars
    # 55c contract: floor(0.50 / 0.55) == 0 -> skip, never round up.
    skip = _sized_decision(engine, entry_price=0.55)
    assert skip.contracts == 0.0
    assert skip.notional_dollars == 0.0
    assert "training micro-stake cap" in skip.reason


def test_whale_reserve_keeps_primary_equity_for_whale_calls(monkeypatch):
    """The 1H lane may only size against equity ABOVE the whale reserve.

    With 80% of a $2.00 balance reserved for incoming Whale Calls, only $0.40 of
    headroom remains, so the 1H order is clamped to that headroom (1 x 30c = 30c)
    instead of the $0.80 that 40%-of-equity would allow.
    """
    # Pin the 🦈 SHARK 1H TRIAL DIAL to 100% (1.0) so the sizing math runs
    # against the FULL-SCALE baseline instead of the 10% trial sub-scale.
    monkeypatch.setattr(
        "btc_edge.execution.hourly_sniper_engine._shark_hourly_scale_fraction",
        lambda: 1.0,
    )
    engine = HourlySniperEngine(
        kalshi_client=None, min_equity_dollars=0.0, whale_reserve_pct=0.80
    )
    # Arm the Shark 1H lane so the ARM GATE does not flatten the decision.
    engine._shark_hourly_active = lambda: True  # noqa: ARG005
    engine.set_equity_dollars(2.00)
    decision = _sized_decision(engine, entry_price=0.30)
    assert decision.contracts == 1.0, decision.contracts
    assert decision.notional_dollars <= 0.40, decision.notional_dollars
    # The reserve itself is what binds: 80% of equity stays untouched.
    assert engine.equity_dollars - decision.notional_dollars >= 1.60


def test_whale_reserve_env_override_and_defaults():
    """``HOURLY_WHALE_RESERVE_PCT`` is env-tunable and clamped to 0..0.99."""
    engine = HourlySniperEngine(kalshi_client=None)
    assert engine.whale_reserve_pct == 0.80
    import os

    old = os.environ.get("HOURLY_WHALE_RESERVE_PCT")
    try:
        os.environ["HOURLY_WHALE_RESERVE_PCT"] = "0"
        assert HourlySniperEngine(kalshi_client=None).whale_reserve_pct == 0.0
        os.environ["HOURLY_WHALE_RESERVE_PCT"] = "5"
        # Out-of-range values clamp to 0.99 rather than reserving >100% of equity.
        assert HourlySniperEngine(kalshi_client=None).whale_reserve_pct == 0.99
    finally:
        if old is None:
            os.environ.pop("HOURLY_WHALE_RESERVE_PCT", None)
        else:
            os.environ["HOURLY_WHALE_RESERVE_PCT"] = old
