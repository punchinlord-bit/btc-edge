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

    assert kalshi_taker_fee_per_contract(0.50) == 0.0175        # 1.75c, centicent-billed
    assert kalshi_taker_fee_per_contract(0.10) == 0.0063        # 0.63c
    assert kalshi_taker_fee(10, 0.50) == 0.175                  # 17.5c
    assert abs(kalshi_taker_fee_per_contract(0.50, contracts=10) - 0.0175) < 1e-12
    assert kalshi_taker_fee(100, 0.50) == 1.75                  # exact, no float bump


def test_kalshi_friction_has_no_half_spread_and_covers_alt_engines():
    g = _gate()
    # Wide 10c book: the old model added a 5c half-spread on top of the ask.
    for venue in ("kalshi", "kalshi_eth", "kalshi_sol"):
        assert g.estimate_friction(venue, 0.50, 0.40) == 0.0175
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
    assert entry_fee(k, 0.50) == 0.0175
    assert entry_fee(k, 0.95) == 0.0034
    assert entry_fee(pm, 0.50) == 0.015


# --- Two-sided EV end-to-end: flips, promotion sim, nightly ----------------------

def _ctx(prob_up: float, yes_bid: float, yes_ask: float):
    from types import SimpleNamespace

    return SimpleNamespace(
        prob_estimate=prob_up, contract_price=(yes_bid + yes_ask) / 2,
        bids=[(yes_bid, 10.0)], asks=[(yes_ask, 10.0)], best_bid=yes_bid, best_ask=yes_ask,
    )


def _flip_loop():
    from types import SimpleNamespace

    return SimpleNamespace(_last_signal_dir={})


def test_flip_reversal_uses_two_sided_ev_not_half():
    from btc_edge.execution.trading_loop import TradingLoop

    loop, decisions = _flip_loop(), []
    # P(up)=0.60 but YES costs 80c (-EV); NO costs 21c with 40% win (+EV underdog).
    TradingLoop._flip_reversals(loop, _ctx(0.60, 0.79, 0.80), "kalshi", decisions)
    assert loop._last_signal_dir["kalshi"] == "down" and decisions == []
    # Now YES becomes cheap +EV -> a flip to "up" priced at the YES ask.
    TradingLoop._flip_reversals(loop, _ctx(0.60, 0.44, 0.45), "kalshi", decisions)
    assert len(decisions) == 1
    d = decisions[0]
    assert d.side == "up" and d.price == 0.45
    assert d.prob_estimate == 0.60 and d.ev_estimate > 0


def test_flip_down_is_priced_at_no_ask_with_down_win_prob():
    from btc_edge.execution.trading_loop import TradingLoop

    loop, decisions = _flip_loop(), []
    loop._last_signal_dir["kalshi"] = "up"
    TradingLoop._flip_reversals(loop, _ctx(0.30, 0.50, 0.51), "kalshi", decisions)
    d = decisions[0]
    assert d.side == "down"
    assert abs(d.price - 0.50) < 1e-9           # NO ask = 1 - YES bid
    assert abs(d.prob_estimate - 0.70) < 1e-9   # win prob of the DOWN side


def test_flip_no_positive_ev_side_emits_nothing():
    from btc_edge.execution.trading_loop import TradingLoop

    loop, decisions = _flip_loop(), []
    loop._last_signal_dir["kalshi"] = "up"
    TradingLoop._flip_reversals(loop, _ctx(0.50, 0.50, 0.51), "kalshi", decisions)
    assert decisions == [] and loop._last_signal_dir["kalshi"] == "up"


def test_promotion_simulation_bets_plus_ev_underdog():
    from btc_edge.ml.promotion_gate import WindowEvaluation, _simulate

    # p_up ~= 0.62 (favourite UP) but UP costs 90c; DOWN at 12c is +EV. DOWN wins.
    w = WindowEvaluation(
        window_start_sec=0, strike_price=1.0, close_price=1.0, outcome=0, regime="trend",
        market_key="kalshi", features={"x1": 0.5},
        market_ask_up=0.90, market_ask_down=0.12, yes_bid=0.88, no_bid=0.10,
    )
    _brier, ev, _wr, _n = _simulate({"bias": 0.0, "x1": 1.0}, [w])
    assert ev > 0.8  # bought DOWN at 12c and won (old rule bought UP at 90c and lost)


def test_fee_sites_use_quadratic_kalshi_fee():
    from btc_edge.brain.winner_whitelist import net_pnl_for
    from btc_edge.execution.ops_monitor import grade_round
    from btc_edge.ml.shadow_brain_store import fee_per_contract, net_pnl_per_contract

    assert fee_per_contract(0.50) == 0.0175
    assert abs(net_pnl_per_contract(True, 0.50) - (1.0 - 0.50 - 0.0175)) < 1e-12
    assert abs(net_pnl_for({"status": "SETTLED", "entry_price": 0.5, "won": True}) - 0.4825) < 1e-12
    out = grade_round([{"id": 1, "side": "UP", "qty": 10, "cents": 50}], up=True)
    assert abs(out[0]["pnl"] - (10 * 0.5 - 0.175)) < 1e-12  # 17.5c, centicent-billed
