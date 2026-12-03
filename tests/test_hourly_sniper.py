"""Unit tests for the isolated Hourly Sniper strategy lane.

Focuses on the DST-aware window detection (the trickiest correctness surface),
the feature-fusion edge/confidence, sizing, drawdown isolation, and entry/exit
decision flow. No network or exchange access is exercised here.
"""

from __future__ import annotations

from datetime import UTC, datetime
from zoneinfo import ZoneInfo

from btc_edge.config import HourlyConfig
from btc_edge.strategies.base import MarketContext
from btc_edge.strategies.hourly_sniper import (
    STRATEGY_ID,
    HourlySniperStrategy,
    compute_confidence,
    compute_edge,
    target_window_status,
)

EST = ZoneInfo("America/New_York")


def _ctx(**overrides) -> MarketContext:
    base = dict(
        venue="kalshi",
        timeframe_seconds=3600,
        window_ts=0,
        window_open_price=90_000.0,
        current_spot=90_000.0,
        time_remaining=1800.0,
        contract_price=0.5,
        prob_estimate=0.75,
        window_delta_pct=0.05,
        option_implied_prob=0.55,
        book_imbalance=0.3,
        micro_acceleration=0.0,
        regime="trend",
        news_sentiment=0.0,
        realized_vol=0.4,
        implied_vol=0.5,
        # A real, TRADEABLE leg price inside the strict [0.30, 0.80] band. The lane's
        # hard stake cap is $0.40, so the ask must be <= $0.40 to buy >= 1 contract.
        bids=[(0.33, 10)],
        asks=[(0.35, 10)],
    )
    base.update(overrides)
    return MarketContext(**base)


# -- window detection (DST) ------------------------------------------------------


def test_window_active_est_winter():
    # Jan: EST = UTC-5. 19:30 UTC == 14:30 EST -> settling at 15:00 EST.
    ws = target_window_status(datetime(2026, 1, 15, 19, 30, tzinfo=UTC), [15, 17])
    assert ws.active
    assert ws.settlement_hour_est == 15
    assert ws.seconds_into == 1800.0
    assert ws.seconds_remaining == 1800.0


def test_window_active_edt_summer():
    # Jul: EDT = UTC-4. 18:30 UTC == 14:30 EDT -> settling at 15:00 EDT.
    ws = target_window_status(datetime(2026, 7, 15, 18, 30, tzinfo=UTC), [15, 17])
    assert ws.active
    assert ws.settlement_hour_est == 15


def test_dst_utc_mapping_differs():
    # The SAME UTC instant (19:00) is 14:00 EST in winter (inside the 3 PM window)
    # but 15:00 EDT in summer (exactly settlement -> next window is 16:00, not target).
    winter = target_window_status(datetime(2026, 1, 15, 19, 0, tzinfo=UTC), [15, 17])
    summer = target_window_status(datetime(2026, 7, 15, 19, 0, tzinfo=UTC), [15, 17])
    assert winter.active and winter.settlement_hour_est == 15
    assert not summer.active  # 16 not in [15, 17]


def test_outside_target_window():
    # 12:00 EST -> settling 13:00, not a target.
    ws = target_window_status(datetime(2026, 1, 15, 17, 0, tzinfo=UTC), [15, 17])
    assert not ws.active
    # 5 PM window (settles 17) active during 16:00-17:00 EST == 21:00-22:00 UTC (winter).
    ws5 = target_window_status(datetime(2026, 1, 15, 21, 30, tzinfo=UTC), [15, 17])
    assert ws5.active and ws5.settlement_hour_est == 17


def test_entry_and_force_flat_boundaries():
    # 14:30 EST -> seconds_into 1800 -> exactly the entry-window edge (<= 30 min).
    ws = target_window_status(datetime(2026, 1, 15, 19, 30, tzinfo=UTC), [15, 17])
    assert ws.in_entry_window(30)
    assert not ws.in_force_flat(10)
    # 14:55 EST -> seconds_remaining 300 -> inside the final 10 min.
    ws_flat = target_window_status(datetime(2026, 1, 15, 19, 55, tzinfo=UTC), [15, 17])
    assert ws_flat.in_force_flat(10)
    assert not ws_flat.in_entry_window(30)


# -- edge / confidence ------------------------------------------------------------


def test_compute_edge_high_conviction():
    ctx = _ctx(prob_estimate=0.90, window_delta_pct=0.15, book_imbalance=1.0,
               realized_vol=0.5, implied_vol=0.5)
    assert compute_edge(ctx) >= 0.70


def test_compute_edge_low_conviction():
    ctx = _ctx(prob_estimate=0.55, window_delta_pct=0.0, book_imbalance=0.0,
               realized_vol=0.1, implied_vol=0.5)
    assert compute_edge(ctx) < 0.70


def test_compute_confidence_agreement():
    agree = _ctx(prob_estimate=0.90, window_delta_pct=0.10, book_imbalance=0.5)
    disagree = _ctx(prob_estimate=0.90, window_delta_pct=-0.10, book_imbalance=-0.5)
    assert compute_confidence(agree) > compute_confidence(disagree)


# -- sizing -----------------------------------------------------------------------


def test_sizing_capped_by_max_stake():
    strat = HourlySniperStrategy()
    assert strat.cfg.max_stake_usd == 0.40
    size = strat.size(prob_side=0.90, price=0.5, bankroll=10_000.0)
    assert size == 0.40  # Kelly would be far larger; hard-capped by the lane.


def test_sizing_respects_small_bankroll():
    strat = HourlySniperStrategy()
    size = strat.size(prob_side=0.90, price=0.5, bankroll=1.0)
    assert 0.0 < size <= 0.40


# -- risk isolation ---------------------------------------------------------------


def test_drawdown_isolation_disables_lane():
    strat = HourlySniperStrategy()
    assert not strat.lane_disabled
    strat.record_pnl(1.0)
    assert strat.hourly_daily_pnl == 1.0
    strat.record_pnl(-30.0)
    # peak 1.0 -> drawdown = 1.0 - (-29.0) = 30.0 >= 25.0 limit.
    assert strat.hourly_drawdown == 30.0
    assert strat.daily_drawdown_breached()
    assert strat.lane_disabled
    assert strat.evaluate(_ctx()) == []


def test_drawdown_under_limit_stays_enabled():
    strat = HourlySniperStrategy()
    strat.record_pnl(2.0)
    strat.record_pnl(-10.0)  # peak 2.0 -> current -8.0 -> drawdown 10.0 < 25.0
    assert not strat.lane_disabled
    assert strat.hourly_drawdown == 10.0


# -- evaluate (entry / exit) ------------------------------------------------------


def test_evaluate_entry_inside_window():
    strat = HourlySniperStrategy()
    now = datetime(2026, 1, 15, 19, 5, tzinfo=UTC)  # 14:05 EST, inside entry window
    # Conviction 0.60 vs a 0.35 ask -> net edge 0.23 (inside the guard's [0.05,0.35]).
    ctx = _ctx(prob_estimate=0.60, window_delta_pct=0.15, book_imbalance=1.0,
               realized_vol=0.5, implied_vol=0.5)
    decisions = strat.evaluate(ctx, now=now)
    assert len(decisions) == 1
    d = decisions[0]
    assert d.strategy == STRATEGY_ID
    assert d.action == "buy"
    assert d.side == "up"
    assert 0.0 < d.size <= 0.40
    assert strat.status()["open_position"] is True


def test_evaluate_no_signal_outside_window():
    strat = HourlySniperStrategy()
    now = datetime(2026, 1, 15, 17, 0, tzinfo=UTC)  # 12:00 EST, not a target
    ctx = _ctx(prob_estimate=0.90, window_delta_pct=0.15, book_imbalance=1.0)
    assert strat.evaluate(ctx, now=now) == []


def test_evaluate_force_flat_exit():
    strat = HourlySniperStrategy()
    enter_now = datetime(2026, 1, 15, 19, 5, tzinfo=UTC)  # 14:05 EST
    ctx = _ctx(prob_estimate=0.60, window_delta_pct=0.15, book_imbalance=1.0,
               realized_vol=0.5, implied_vol=0.5)
    assert strat.evaluate(ctx, now=enter_now)[0].action == "buy"

    # 14:55 EST -> final 10 min, low confidence -> flatten.
    exit_now = datetime(2026, 1, 15, 19, 55, tzinfo=UTC)
    ctx2 = _ctx(prob_estimate=0.55, window_delta_pct=0.0, book_imbalance=0.0)
    decisions = strat.evaluate(ctx2, now=exit_now)
    assert len(decisions) == 1
    assert decisions[0].action == "sell"
    assert strat.status()["open_position"] is False


def test_disabled_config_never_emits():
    strat = HourlySniperStrategy(config=HourlyConfig(enabled=False))
    now = datetime(2026, 1, 15, 19, 5, tzinfo=UTC)
    ctx = _ctx(prob_estimate=0.90, window_delta_pct=0.15, book_imbalance=1.0)
    assert strat.evaluate(ctx, now=now) == []

