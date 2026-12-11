"""Wave 3 P1-1: Shark gates on two-sided NET EV, never flips an underdog by prob >= 0.5."""

from __future__ import annotations

from btc_edge.execution.risk_gate import RiskController


def _gate() -> RiskController:
    return RiskController(max_contract_price=0.72, min_contract_price=0.03, min_net_edge=0.03)


def test_underdog_decision_is_not_flipped_to_favourite():
    # Strategy wants DOWN at 20c with a 35% win prob: +EV underdog (0.35 - 0.20 >> fees).
    d = _gate().evaluate_decision(
        venue="kalshi", side="down", win_prob=0.35, entry_price=0.20,
        live_balance=100.0, is_maker=True,
    )
    assert d.side == "down"
    assert d.entry_price == 0.20
    assert d.approved, d.reason


def test_two_sided_picks_positive_ev_no_side_below_half():
    # Model says YES 65% (NO 35%), but YES is priced at 70c (-EV) while NO is 25c (+EV).
    d = _gate().evaluate_signal(
        venue="kalshi", model_prob_yes=0.65,
        yes_ask=0.70, yes_bid=0.69, no_ask=0.25, no_bid=0.24,
        live_balance=100.0, is_maker=False,
    )
    assert d.side == "down"
    assert d.approved, d.reason


def test_two_sided_rejects_when_neither_side_has_edge():
    d = _gate().evaluate_signal(
        venue="kalshi", model_prob_yes=0.50,
        yes_ask=0.51, yes_bid=0.50, no_ask=0.51, no_bid=0.50,
        live_balance=100.0,
    )
    assert not d.approved


def test_forced_side_accepts_yes_no_aliases():
    d = _gate().evaluate_decision(
        venue="kalshi", side="no", win_prob=0.35, entry_price=0.20,
        live_balance=100.0, is_maker=True,
    )
    assert d.side == "down"


# --- P2-1 / P2-2: quadratic Kalshi fee, no double-counted half-spread -------

def test_kalshi_quadratic_fee_per_contract():
    from btc_edge.backtest.fee_models import kalshi_taker_fee, kalshi_taker_fee_per_contract

    assert kalshi_taker_fee_per_contract(0.50) == 0.02          # 1.75c -> 2c
    assert kalshi_taker_fee_per_contract(0.10) == 0.01          # 0.63c -> 1c
    assert kalshi_taker_fee(10, 0.50) == 0.18                   # 17.5c -> 18c
    assert abs(kalshi_taker_fee_per_contract(0.50, contracts=10) - 0.018) < 1e-12
    assert kalshi_taker_fee(100, 0.50) == 1.75                  # exact, no float bump


def test_kalshi_friction_has_no_half_spread_and_covers_alt_engines():
    g = _gate()
    # Wide 10c book: the old model added a 5c half-spread on top of the ask.
    for venue in ("kalshi", "kalshi_eth", "kalshi_sol"):
        assert g.estimate_friction(venue, 0.50, 0.40) == 0.02
        assert g.estimate_friction(venue, 0.50, 0.40, is_maker=True) == 0.0


def test_promotion_ev_uses_quadratic_fee_for_kalshi_rows():
    from btc_edge.ml.promotion_gate import WindowEvaluation, entry_fee

    k = WindowEvaluation(
        window_start_sec=0, strike_price=1.0, close_price=1.0, outcome=1,
        regime="trend", market_key="kalshi_eth", fee_rate=0.015,
    )
    pm = WindowEvaluation(
        window_start_sec=0, strike_price=1.0, close_price=1.0, outcome=1,
        regime="trend", market_key="polymarket", fee_rate=0.015,
    )
    assert entry_fee(k, 0.50) == 0.02
    assert entry_fee(k, 0.95) == 0.01
    assert entry_fee(pm, 0.50) == 0.015
