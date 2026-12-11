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
