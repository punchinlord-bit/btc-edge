"""Per-wallet personal wager notices: layman's terms + pirate-ship branding."""
from __future__ import annotations

import asyncio

import pytest

from btc_edge.kings_picks import personal_wager_notices as pwn


def test_format_filled_notice():
    out = pwn.format_personal_notice(
        "PARTNER", {"status": "filled", "filled_contracts": 2, "price": 0.64, "order_id": "abc123"},
        side="no", ticker="KXBTC15M-T", price=0.64,
    )
    assert "WAGER LOCKED IN" in out
    assert "2 contract" in out
    assert "64" in out
    assert "abc123" in out
    assert "THE BLACK PEARL" in out


def test_format_skipped_notice_insufficient_cash():
    out = pwn.format_personal_notice(
        "SHIPMATE", {"status": "skipped", "reason": "Insufficient balance for minimum bet"},
        side="no", ticker="KXBTC15M-T", price=0.64,
    )
    assert "WAGER HELD BACK" in out
    assert "unlocked cash" in out


def test_format_rejected_notice_slippage():
    out = pwn.format_personal_notice(
        "ADMIN", {"status": "unfilled", "error": "no liquidity within 6 cents slippage cap"},
        side="no", ticker="KXBTC15M-T", price=0.64,
    )
    assert "WAGER NOT PLACED" in out
    assert "moved faster" in out


def test_format_bot_off_notice():
    out = pwn.format_personal_notice(
        "PARTNER", {"status": "skipped", "reason": "wallet_paused"},
        side="no", ticker="KXBTC15M-T", price=0.64,
    )
    assert "auto-wager switch is OFF" in out


def test_admin_report_lists_all_wallets():
    outcome = {
        "status": "filled", "filled_contracts": 1, "price": 0.64,
        "partner": {"status": "filled", "filled_contracts": 2, "price": 0.64},
        "shipmate": {"status": "skipped", "reason": "Insufficient balance for minimum bet"},
        "kaidonno": {"status": "filled", "filled_contracts": 1, "price": 0.64},
        "tenants": {"USER_7769875447": {"status": "filled", "filled_contracts": 1, "price": 0.64}},
    }
    report = pwn.format_admin_report(outcome, side="no", ticker="KXBTC15M-T", price=0.64)
    for label in ("ADMIN", "PARTNER", "SHIPMATE", "KAIDONNO"):
        assert label in report
    assert "HELD BACK" in report  # shipmate skip


def test_dispatch_sends_one_dm_per_wallet_plus_report(monkeypatch):
    sent: list[tuple] = []

    async def _send(chat_id, text, **kwargs):
        sent.append((chat_id, text))
        return {"message_id": len(sent)}

    # Pin every wallet's DM id so the test never touches the tenant vault.
    monkeypatch.setattr(pwn, "_wallet_chat_id", lambda key: f"chat-{key.upper()}")

    outcome = {
        "status": "filled", "filled_contracts": 1, "price": 0.64,
        "partner": {"status": "filled", "filled_contracts": 2, "price": 0.64},
        "shipmate": {"status": "skipped", "reason": "Insufficient balance for minimum bet"},
        "kaidonno": None,
        "tenants": {"USER_7769875447": {"status": "filled", "filled_contracts": 1, "price": 0.64}},
    }
    result = asyncio.run(
        pwn.dispatch_personal_notices(outcome, side="no", ticker="KXBTC15M-T", price=0.64, send=_send)
    )
    # PARTNER, SHIPMATE, tenant (KAIDONNO=None skipped) = 3 personal notices,
    # plus ONE consolidated admin report = 4 sends total. ADMIN gets exactly
    # one message (the report), never a duplicate personal notice.
    assert len(sent) == 4, sent
    # The admin report is delivered to the admin chat.
    assert any(cid == "chat-ADMIN" and "Full crew report" in txt for cid, txt in sent)
    # Only ONE message goes to the admin (the report), not two.
    assert sum(1 for cid, _ in sent if cid == "chat-ADMIN") == 1
    # Each wallet's own notice contains the brand header.
    assert all("THE BLACK PEARL" in txt for _, txt in sent)
