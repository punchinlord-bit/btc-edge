"""Automated member onboarding: register → keys → plan → armed, in one call."""
from __future__ import annotations

import asyncio

import pytest

from btc_edge.kings_picks import onboarding
from btc_edge.kings_picks import tenants as tenants_mod
from btc_edge.kings_picks.tenants import TenantRegistry, TenantVault

NEW_USER_ID = 7777777777
NEW_USERNAME = "NewMatey"
ADMIN_ID = 8462870321


@pytest.fixture
def registry(tmp_path, monkeypatch):
    monkeypatch.setenv("SHIPMATE_MASTER_KEY", "unit-test-master-key-0123456789")
    vault = TenantVault(tmp_path / "tenants.db")
    reg = TenantRegistry(vault)
    monkeypatch.setattr(tenants_mod, "get_tenant_registry", lambda: reg)
    yield reg
    reg.close()
    tenants_mod.reset_tenant_registry()


def test_register_new_member_monthly(registry):
    result = onboarding.register_new_member(
        NEW_USER_ID, NEW_USERNAME,
        kalshi_key_id="key-123", kalshi_private_key="-----BEGIN PRIVATE KEY-----fake-----END PRIVATE KEY-----",
        tier="full",
    )
    assert result["status"] == "registered"
    assert result["user_id"] == NEW_USER_ID
    assert result["tier"] == "full"
    assert result["live_ready"] is True  # keys verified
    assert result["armed"] is True
    assert result["account_key"] == f"USER_{NEW_USER_ID}"
    # The tenant is actually persisted + active.
    profile = registry.get(NEW_USER_ID)
    assert profile is not None
    assert profile.status == "LIVE"
    assert profile.wager.armed is True
    assert profile.plan_tier == "full"
    assert profile.plan_price_cents == 10000
    assert 0 < profile.membership_days_left <= 30


def test_register_new_member_lifetime(registry):
    result = onboarding.register_new_member(
        NEW_USER_ID, NEW_USERNAME,
        kalshi_key_id="key-123", kalshi_private_key="-----BEGIN PRIVATE KEY-----fake-----END PRIVATE KEY-----",
        tier="lifetime",
    )
    assert result["tier"] == "lifetime"
    profile = registry.get(NEW_USER_ID)
    assert profile.membership_expired is False
    # Lifetime = far-future epoch, so days-left is enormous (never expiring).
    assert profile.membership_days_left > 10000
    assert profile.plan_tier == "lifetime"


def test_register_requires_kalshi_keys(registry):
    with pytest.raises(ValueError):
        onboarding.register_new_member(NEW_USER_ID, NEW_USERNAME, kalshi_key_id="", kalshi_private_key="")


def test_register_is_idempotent(registry):
    onboarding.register_new_member(
        NEW_USER_ID, NEW_USERNAME,
        kalshi_key_id="key-123", kalshi_private_key="-----BEGIN PRIVATE KEY-----fake-----END PRIVATE KEY-----",
        tier="full",
    )
    # Re-run refreshes without creating a duplicate tenant row.
    result2 = onboarding.register_new_member(
        NEW_USER_ID, NEW_USERNAME,
        kalshi_key_id="key-456", kalshi_private_key="-----BEGIN PRIVATE KEY-----fake2-----END PRIVATE KEY-----",
        tier="full",
    )
    assert result2["status"] == "registered"
    assert registry.get(NEW_USER_ID).kalshi.key_id == "key-456"


def test_welcome_message_includes_plan_and_armed():
    result = {
        "status": "registered", "user_id": NEW_USER_ID, "username": "@NewMatey",
        "tier": "lifetime", "live_ready": True, "armed": True,
        "account_key": f"USER_{NEW_USER_ID}",
    }
    text = onboarding.format_welcome_message(result)
    assert "WELCOME ABOARD" in text
    assert "Lifetime" in text
    assert "ARMED" in text
    assert "LIVE" in text


def test_onboard_command_denies_non_admin(registry):
    sent = []

    async def _send(chat_id, text, **kwargs):
        sent.append((chat_id, text))
        return {"ok": True}

    consumed = asyncio.run(
        onboarding.handle_onboard_command(
            "/onboard 7777777777 NewMatey key-123 monthly",
            user_id=999999,  # not the admin
            chat_id="999999",
            send=_send,
        )
    )
    assert consumed is True
    assert any("Only the operator" in t for _, t in sent)


def test_onboard_command_registers_and_pings_member(registry):
    sent = []

    async def _send(chat_id, text, **kwargs):
        sent.append((chat_id, text))
        return {"ok": True}

    raw = (
        "/onboard 7777777777 NewMatey key-123 monthly\n"
        "-----BEGIN PRIVATE KEY-----\nMIIEvQIBADANBgkqhkiG9w0BAQEFAASCBKcwggSjAgEAAoIBAQ\n-----END PRIVATE KEY-----"
    )
    consumed = asyncio.run(
        onboarding.handle_onboard_command(raw, user_id=ADMIN_ID, chat_id=str(ADMIN_ID), send=_send)
    )
    assert consumed is True
    # The member's own DM got the welcome card; the admin got the confirmation.
    assert any(cid == str(NEW_USER_ID) and "WELCOME ABOARD" in t for cid, t in sent)
    assert any(cid == str(ADMIN_ID) and "Onboarded" in t for cid, t in sent)
    # The tenant is actually registered + live-ready.
    profile = registry.get(NEW_USER_ID)
    assert profile is not None
    assert profile.status == "LIVE"

