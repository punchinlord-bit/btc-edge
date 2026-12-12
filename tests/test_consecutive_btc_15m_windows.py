"""End-to-end: consecutive BTC 15-minute windows with per-account personalities.

Simulates multiple back-to-back windows under ``ALLOW_LIVE_TRADING=false`` (paper)
with several member accounts holding different personalities, and asserts:
  * per-account decisions + ``rejected_by_personality`` are accurate every window,
  * no risk/state leakage or duplicate orders across windows,
  * the activity scorecard increments correctly,
  * the dashboard personality-card serialization is valid for all 4 personas.
"""

from __future__ import annotations

import asyncio
import os
import time

import pytest

from btc_edge.execution.risk_gate import RiskController
from btc_edge.execution.shark_fanout import (
    personality_risk_for_accounts,
    submit_shark_fanout,
)
from btc_edge.kings_picks.shark_personalities import PERSONALITIES, personality_card
from btc_edge.kings_picks.wallet_store import WalletConfigStore, get_shark_personality
from btc_edge.scorecard import SharkScorecard


def _gate() -> RiskController:
    return RiskController(
        max_contract_price=0.72, min_contract_price=0.20,
        min_net_edge=0.045, kelly_fraction=0.15, max_bankroll_pct=0.03,
    )


def _armed_store(tmp_path) -> WalletConfigStore:
    store = WalletConfigStore(str(tmp_path / "t.db"))
    for key, personality in (
        ("TURTLE_USER", "turtle"),
        ("HUNTER_USER", "hunter"),
        ("BLOOD_USER", "blood"),
    ):
        store.get_or_create(key)
        store.set_shark_bot_enabled(key, True)
        store.set_trade_asset(key, "BTC", True)
        store.set_shark_personality(key, personality)
    return store


# A signal whose ~2-4% net edge is above Blood (1%) and Hunter (1.5%) but below
# Turtle (5%) — so it cleanly splits the three personalities every window,
# regardless of maker/taker friction. (0.54 @ 50c = 4% maker / 2% taker edge now
# that the half-spread is no longer double-counted on top of the ask — P2-2.)
_SIGNAL = {"side": "up", "win_prob": 0.54, "entry_price": 0.50}


def test_consecutive_windows_personality_decisions(tmp_path):
    store = _armed_store(tmp_path)
    gate = _gate()
    scorecard = SharkScorecard()

    for _ in range(3):  # three consecutive 15m windows
        scorecard.record_window()
        scorecard.record_identified()
        decisions = personality_risk_for_accounts(
            gate, store, asset="BTC", venue="kalshi",
            side=_SIGNAL["side"], win_prob=_SIGNAL["win_prob"],
            entry_price=_SIGNAL["entry_price"], live_balance=100.0,
        )
        # Same opportunity, same personalities -> same split every window.
        assert decisions["TURTLE_USER"].approved is False
        assert decisions["HUNTER_USER"].approved is True
        assert decisions["BLOOD_USER"].approved is True

        for key, d in decisions.items():
            if d.approved:
                scorecard.record_qualified()
                scorecard.record_wager()
            else:
                scorecard.record_rejected(reason=d.reason, personality=key)

    assert scorecard.windows_evaluated == 3
    assert scorecard.identified == 3
    assert scorecard.qualified == 6   # Hunter + Blood, 3 windows each
    assert scorecard.wagers == 6
    assert scorecard.rejected_total == 3  # Turtle, 3 windows
    assert scorecard.rejected_by_personality["TURTLE_USER"] == 3


def test_fanout_no_duplicate_orders_across_windows(tmp_path, enroll_tenants):
    enroll_tenants("TURTLE_USER", "HUNTER_USER", "BLOOD_USER", tier="tier_2_automation")
    store = _armed_store(tmp_path)
    gate = _gate()
    submitted: list[str] = []

    async def fake_submit(account_key, ticker, side, count, price, **kw):
        submitted.append(account_key)
        return {"order": {"order_id": f"o-{account_key}-{ticker}", "status": "resting"}}

    now = time.time()
    for window in range(3):
        result = asyncio.run(submit_shark_fanout(
            store=store, submit=fake_submit, asset="BTC",
            ticker=f"KXBTC15M-W{window}", side="up", price=0.50, count=1,
            equity_by_account={"TURTLE_USER": 100.0, "HUNTER_USER": 100.0, "BLOOD_USER": 100.0},
            cash_by_account={"TURTLE_USER": 100.0, "HUNTER_USER": 100.0, "BLOOD_USER": 100.0},
            spot_last_update_ts=now, window_epoch=window,
            risk_controller=gate, venue="kalshi", win_prob=_SIGNAL["win_prob"],
            is_maker=True,
        ))
        # Turtle rejected by personality every window; Hunter + Blood submit once.
        assert "TURTLE_USER" in result.get("rejected_by_personality", {})

    # Hunter + Blood submit exactly once per window (3 windows), no duplicates.
    assert submitted.count("HUNTER_USER") == 3
    assert submitted.count("BLOOD_USER") == 3
    assert "TURTLE_USER" not in submitted




def test_scorecard_absorb_rejections():
    sc = SharkScorecard()
    sc.absorb_rejections({"TURTLE_USER": "INSUFFICIENT_NET_EDGE", "BLOOD_USER": "PRICE_CAP_EXCEEDED"})
    assert sc.rejected_total == 2
    assert sc.rejected_by_personality["TURTLE_USER"] == 1
    assert sc.rejected_by_personality["BLOOD_USER"] == 1
    assert sc.rejected_by_reason["INSUFFICIENT_NET_EDGE"] == 1
    assert sc.rejected_by_reason["PRICE_CAP_EXCEEDED"] == 1


def test_api_shark_personalities_endpoint(monkeypatch):
    from fastapi.testclient import TestClient

    from btc_edge.web.app import app

    monkeypatch.setenv("DASHBOARD_API_KEY", "secret123")
    client = TestClient(app)
    r = client.get("/api/shark/personalities", headers={"X-API-Key": "secret123"})
    assert r.status_code == 200
    j = r.json()
    cards = j.get("personalities", [])
    assert len(cards) == 4
    keys = {c["key"] for c in cards}
    assert keys == {"turtle", "deckhand", "hunter", "blood"}
    for card in cards:
        for field in ("key", "emoji", "name", "min_net_edge", "min_contract_price",
                      "kelly_fraction", "max_bankroll_pct", "max_positions_per_window",
                      "cooldown_seconds", "active_members"):
            assert field in card, (card.get("key"), field)
    assert "scorecard" in j

def test_scorecard_serialization_and_cards(tmp_path):
    store = _armed_store(tmp_path)
    scorecard = SharkScorecard()
    scorecard.record_window()
    scorecard.record_identified()
    scorecard.record_rejected(reason="INSUFFICIENT_NET_EDGE", personality="TURTLE_USER")
    scorecard.record_wager()

    d = scorecard.to_dict()
    for field in ("windows_evaluated", "identified", "qualified", "rejected",
                  "wagers", "failures", "rejected_by_reason", "rejected_by_personality"):
        assert field in d
    assert d["windows_evaluated"] == 1
    assert d["rejected"] == 1
    assert d["wagers"] == 1

    # All four personality cards serialize with the expected parameter keys.
    for key in PERSONALITIES:
        card = personality_card(key)
        for field in ("key", "emoji", "name", "min_net_edge", "min_contract_price",
                      "kelly_fraction", "max_bankroll_pct", "max_positions_per_window"):
            assert field in card, (key, field)


def test_module_get_shark_personality_fail_soft(tmp_path):
    # A fresh store + missing account returns the safe default (deckhand).
    assert get_shark_personality("NOBODY", tmp_path / "empty.db") == "deckhand"
