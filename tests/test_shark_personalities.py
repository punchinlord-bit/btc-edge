"""Tests for the four Shark personalities + per-account personality wiring.

Covers: personality resolution, RiskController threshold override, per-account
isolation, persistence, and personality cycling. Paper/simulation only — no
live order paths are touched.
"""

from __future__ import annotations

import os
import tempfile

import pytest

from btc_edge.execution.risk_gate import RiskController
from btc_edge.kings_picks.shark_personalities import (
    DEFAULT_PERSONALITY,
    PERSONALITIES,
    PERSONALITY_ORDER,
    apply_personality,
    get,
    next_personality,
    normalize_key,
    personality_card,
)
from btc_edge.kings_picks.wallet_store import WalletConfigStore


# ---------------------------------------------------------------------------
# Personality resolution
# ---------------------------------------------------------------------------
def test_four_personalities_present():
    assert list(PERSONALITIES) == ["turtle", "deckhand", "hunter", "blood"]


@pytest.mark.parametrize(
    "raw,expected",
    [
        ("turtle", "turtle"),
        ("deckhand", "deckhand"),
        ("hunter", "hunter"),
        ("blood", "blood"),
        ("TURTLE", "turtle"),
        ("Turtle Waters", "turtle"),
        ("conservative", "turtle"),
        ("balanced", "deckhand"),
        ("aggressive", "hunter"),
        ("Blood in the Water", "blood"),
        ("maximum", "blood"),
        ("garbage", DEFAULT_PERSONALITY),
        ("", DEFAULT_PERSONALITY),
    ],
)
def test_normalize_key(raw, expected):
    assert normalize_key(raw) == expected


def test_aggressiveness_ordering():
    idx = {k: i for i, k in enumerate(PERSONALITY_ORDER)}
    assert idx["turtle"] < idx["deckhand"] < idx["hunter"] < idx["blood"]


def test_next_personality_cycles():
    assert next_personality("turtle") == "deckhand"
    assert next_personality("deckhand") == "hunter"
    assert next_personality("hunter") == "blood"
    assert next_personality("blood") == "turtle"  # wraps


# ---------------------------------------------------------------------------
# RiskController threshold override (personality changes real behaviour)
# ---------------------------------------------------------------------------
def _gate() -> RiskController:
    return RiskController(
        max_contract_price=0.72, min_contract_price=0.20, min_net_edge=0.045,
        kelly_fraction=0.15, max_bankroll_pct=0.03,
    )


def test_blood_approves_what_turtle_rejects():
    # A modest ~3.25% net-edge signal: above Blood's 1% floor, below Turtle's 5%.
    gate = _gate()
    blood = gate.evaluate_decision(
        venue="kalshi", side="up", win_prob=0.56, entry_price=0.50,
        live_balance=100.0, personality="blood",
    )
    turtle = gate.evaluate_decision(
        venue="kalshi", side="up", win_prob=0.56, entry_price=0.50,
        live_balance=100.0, personality="turtle",
    )
    assert blood.approved is True
    assert turtle.approved is False
    assert "INSUFFICIENT_NET_EDGE" in turtle.reason


def test_personality_does_not_mutate_shared_gate():
    gate = _gate()
    before = (gate.min_net_edge, gate.min_contract_price, gate.kelly_fraction, gate.max_bankroll_pct)
    gate.evaluate_decision(venue="kalshi", side="up", win_prob=0.6, entry_price=0.5,
                           live_balance=100.0, personality="blood")
    after = (gate.min_net_edge, gate.min_contract_price, gate.kelly_fraction, gate.max_bankroll_pct)
    assert before == after


def test_hard_price_cap_is_not_weakened_by_personality():
    # A 90c entry stays blocked by the 0.72 price cap for every personality.
    gate = _gate()
    for p in PERSONALITY_ORDER:
        d = gate.evaluate_decision(venue="kalshi", side="up", win_prob=0.95,
                                   entry_price=0.90, live_balance=100.0, personality=p)
        assert "PRICE_CAP_EXCEEDED" in d.reason, p


def test_all_personalities_keep_positive_ev_floor():
    assert all(get(p).min_net_edge > 0 for p in PERSONALITY_ORDER)


def test_apply_personality_sets_controller():
    gate = _gate()
    p = apply_personality(gate, "hunter")
    assert p.key == "hunter"
    assert gate.min_net_edge == 0.015
    assert gate.min_contract_price == 0.03


# ---------------------------------------------------------------------------
# Per-account personality (multi-user isolation + persistence)
# ---------------------------------------------------------------------------


# ---------------------------------------------------------------------------
# Fanout wiring: per-account personality drives each account's decision
# ---------------------------------------------------------------------------
def _armed_store(tmp_path) -> WalletConfigStore:
    store = WalletConfigStore(str(tmp_path / "t.db"))
    for key, personality in (("TURTLE_USER", "turtle"), ("BLOOD_USER", "blood")):
        store.get_or_create(key)
        store.set_shark_bot_enabled(key, True)
        store.set_trade_asset(key, "BTC", True)
        store.set_shark_personality(key, personality)
    return store


def test_personality_risk_for_accounts_isolation(tmp_path):
    from btc_edge.execution.shark_fanout import personality_risk_for_accounts

    store = _armed_store(tmp_path)
    gate = RiskController(max_contract_price=0.72, min_contract_price=0.20,
                          min_net_edge=0.045, kelly_fraction=0.15, max_bankroll_pct=0.03)
    decisions = personality_risk_for_accounts(
        gate, store, asset="BTC", venue="kalshi", side="up",
        win_prob=0.56, entry_price=0.50, live_balance=100.0,
    )
    # Same opportunity -> different decisions per personality.
    assert decisions["TURTLE_USER"].approved is False   # 3.25% < Turtle's 5%
    assert decisions["BLOOD_USER"].approved is True     # 3.25% > Blood's 1%
    assert "INSUFFICIENT_NET_EDGE" in decisions["TURTLE_USER"].reason


def test_personality_change_without_restart(tmp_path):
    from btc_edge.execution.shark_fanout import personality_risk_for_accounts

    store = _armed_store(tmp_path)
    gate = RiskController(max_contract_price=0.72, min_contract_price=0.20,
                          min_net_edge=0.045, kelly_fraction=0.15, max_bankroll_pct=0.03)
    # Start Turtle (rejects), then switch to Blood (approves) — no engine restart.
    assert store.get_shark_personality("TURTLE_USER") == "turtle"
    d1 = personality_risk_for_accounts(
        gate, store, asset="BTC", venue="kalshi", side="up",
        win_prob=0.56, entry_price=0.50, live_balance=100.0,
    )["TURTLE_USER"]
    assert d1.approved is False

    store.set_shark_personality("TURTLE_USER", "blood")
    d2 = personality_risk_for_accounts(
        gate, store, asset="BTC", venue="kalshi", side="up",
        win_prob=0.56, entry_price=0.50, live_balance=100.0,
    )["TURTLE_USER"]
    assert d2.approved is True


def test_submit_shark_fanout_personality_gate(tmp_path, enroll_tenants):
    enroll_tenants("TURTLE_USER", "BLOOD_USER", tier="tier_2_automation")
    import asyncio
    from btc_edge.execution.shark_fanout import submit_shark_fanout

    store = _armed_store(tmp_path)
    gate = RiskController(max_contract_price=0.72, min_contract_price=0.20,
                          min_net_edge=0.045, kelly_fraction=0.15, max_bankroll_pct=0.03)

    submitted: list[str] = []

    async def fake_submit(account_key, ticker, side, count, price, **kw):
        submitted.append(account_key)
        return {"order": {"order_id": f"o-{account_key}", "status": "resting"}}

    result = asyncio.run(submit_shark_fanout(
        store=store, submit=fake_submit, asset="BTC", ticker="KXBTC15M-00",
        side="up", price=0.50, count=1,
        equity_by_account={"TURTLE_USER": 100.0, "BLOOD_USER": 100.0},
        cash_by_account={"TURTLE_USER": 100.0, "BLOOD_USER": 100.0},
        spot_last_update_ts=__import__("time").time(),
        risk_controller=gate, venue="kalshi", win_prob=0.54, is_maker=True,
    ))
    # Only the Blood account's personality approves the 4%-edge maker signal
    # (below Turtle's 5% floor; no double-counted half-spread since P2-2).
    assert "BLOOD_USER" in submitted
    assert "TURTLE_USER" not in submitted
    assert "TURTLE_USER" in result.get("rejected_by_personality", {})

def test_personality_per_account_and_persistence():
    d = tempfile.mkdtemp()
    path = os.path.join(d, "t.db")
    store = WalletConfigStore(path)
    store.get_or_create("ALICE")
    store.get_or_create("BOB")

    assert store.get_shark_personality("ALICE") == "deckhand"
    store.set_shark_personality("ALICE", "hunter")
    store.set_shark_personality("BOB", "turtle")
    assert store.get_shark_personality("ALICE") == "hunter"
    assert store.get_shark_personality("BOB") == "turtle"

    # Reload from a fresh store instance: settings persisted.
    store2 = WalletConfigStore(path)
    assert store2.get_shark_personality("ALICE") == "hunter"
    assert store2.get_shark_personality("BOB") == "turtle"


def test_cycle_personality():
    d = tempfile.mkdtemp()
    store = WalletConfigStore(os.path.join(d, "t.db"))
    store.get_or_create("ALICE")
    store.set_shark_personality("ALICE", "hunter")
    store.cycle_shark_personality("ALICE")
    assert store.get_shark_personality("ALICE") == "blood"


def test_personality_card_fields():
    card = personality_card("blood")
    assert card["name"] == "Blood in the Water"
    assert card["min_net_edge"] == 0.01
    assert card["max_positions_per_window"] == 3
