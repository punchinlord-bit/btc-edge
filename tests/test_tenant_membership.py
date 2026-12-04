"""Membership / subscription + generic multi-tenant onboarding tests.

Covers the NEW paid-user flow (``@Calledtoclose``, 7769875447): generic tenant
onboarding, 30-day subscription grant, expiry countdown, the admin/tenant alert
text, and dynamic recognition across rbac + the settlement roster + the receipt
label — with ZERO per-user code.
"""

from __future__ import annotations

import time

import pytest

from btc_edge.kings_picks import rbac
from btc_edge.kings_picks import tenants as tenants_mod
from btc_edge.kings_picks.tenants import (
    SUBSCRIPTION_ALERT_DAYS,
    TenantProfile,
    TenantRegistry,
    TenantVault,
    grant_subscription,
    list_expiring_tenants,
    membership_days_left,
    onboard_tenant,
    subscription_alert_text,
)

CALLEDTOCLOSE_ID = 7769875447
CALLEDTOCLOSE_NAME = "Calledtoclose"


def test_tenant_executors_get_distinct_ticker_lease_namespaces():
    """Each tenant must get a UNIQUE ACCOUNT_ID so two tenants firing the same
    whale call never collide on the ticker lease (the "ticker lease held by
    another engine" bug that silently blocked Calledtoclose while skubycx filled)."""
    from btc_edge.kings_picks.skubycx_wallet import build_skubycx_executor

    skubycx = build_skubycx_executor(user_id=6141174343)
    calledtoclose = build_skubycx_executor(user_id=7769875447)
    assert skubycx.ACCOUNT_ID == "kalshi-tenant-6141174343"
    assert calledtoclose.ACCOUNT_ID == "kalshi-tenant-7769875447"
    assert skubycx.ACCOUNT_ID != calledtoclose.ACCOUNT_ID
    assert skubycx.ACCOUNT_KEY == "USER_6141174343"
    assert calledtoclose.ACCOUNT_KEY == "USER_7769875447"


@pytest.fixture
def registry(tmp_path, monkeypatch):
    monkeypatch.setenv("SHIPMATE_MASTER_KEY", "unit-test-master-key-0123456789")
    vault = TenantVault(tmp_path / "tenants.db")
    reg = TenantRegistry(vault)
    monkeypatch.setattr(tenants_mod, "get_tenant_registry", lambda: reg)
    yield reg
    reg.close()
    tenants_mod.reset_tenant_registry()


def test_onboard_tenant_generic(registry):
    profile = onboard_tenant(CALLEDTOCLOSE_ID, CALLEDTOCLOSE_NAME)
    assert profile.user_id == CALLEDTOCLOSE_ID
    assert profile.username == CALLEDTOCLOSE_NAME
    assert profile.role == tenants_mod.ROLE_SHIPMATE_FULL
    assert profile.account_key == "USER_7769875447"


def test_subscription_grant_and_countdown(registry):
    onboard_tenant(CALLEDTOCLOSE_ID, CALLEDTOCLOSE_NAME)
    grant_subscription(CALLEDTOCLOSE_ID, days=30)
    assert membership_days_left(CALLEDTOCLOSE_ID) == 30

    # Expiring within the 3-day threshold is flagged.
    registry.set_membership_expiry(CALLEDTOCLOSE_ID, int(time.time()) + 2 * 86400)
    expiring = list_expiring_tenants()
    assert any(p.user_id == CALLEDTOCLOSE_ID for p in expiring)

    # Not expiring (still 30 days out) is NOT flagged.
    registry.set_membership_expiry(CALLEDTOCLOSE_ID, int(time.time()) + 30 * 86400)
    assert not any(p.user_id == CALLEDTOCLOSE_ID for p in list_expiring_tenants())


def test_subscription_alert_text(registry):
    profile = onboard_tenant(CALLEDTOCLOSE_ID, CALLEDTOCLOSE_NAME)
    profile.membership_expires_at = int(time.time()) + 2 * 86400
    admin_text, user_text = subscription_alert_text(profile)
    assert "Calledtoclose" in admin_text
    assert "2 day" in admin_text
    assert "2 day" in user_text

    # Expired -> both lines say EXPIRED.
    profile.membership_expires_at = int(time.time()) - 1
    admin_text, user_text = subscription_alert_text(profile)
    assert "EXPIRED" in admin_text
    assert "EXPIRED" in user_text


def test_subscription_alert_text_has_signup_cta(registry):
    """Both the expired + expiring reminders must carry a /join sign-up CTA."""
    profile = onboard_tenant(CALLEDTOCLOSE_ID, CALLEDTOCLOSE_NAME)

    profile.membership_expires_at = int(time.time()) - 1  # expired
    _admin, user_text = subscription_alert_text(profile)
    assert "/join" in user_text

    profile.membership_expires_at = int(time.time()) + 2 * 86400  # expiring
    _admin, user_text = subscription_alert_text(profile)
    assert "/join" in user_text


def test_check_subscription_alerts_attaches_membership_keyboard(tmp_path, monkeypatch):
    """The tenant DM must carry the membership-tier inline keyboard (tap-to-join)."""
    import asyncio

    from btc_edge.kings_picks import personal_dm_console as pdc

    sent: list[dict] = []

    async def fake_send(chat_id, text, **kwargs):
        sent.append({"chat_id": str(chat_id), "text": text, **kwargs})
        return {"ok": True}

    monkeypatch.setattr(pdc, "send_message", fake_send)
    monkeypatch.setattr(pdc, "_SUBSCRIPTION_ALERT_STATE_PATH", tmp_path / "state.json")

    class _ExpiredProfile:
        user_id = CALLEDTOCLOSE_ID
        username = CALLEDTOCLOSE_NAME

        @property
        def membership_expired(self):
            return True

        @property
        def membership_days_left(self):
            return 0

    import btc_edge.kings_picks.tenants as tenants_mod

    monkeypatch.setattr(tenants_mod, "list_expiring_tenants", lambda: [_ExpiredProfile()])
    monkeypatch.setattr(tenants_mod, "subscription_alert_text", lambda p: ("ADMIN", "USER"))

    report = asyncio.run(pdc.check_subscription_alerts())

    user_sends = [s for s in sent if s["chat_id"] == str(CALLEDTOCLOSE_ID)]
    assert user_sends, f"no user DM sent; report={report}"
    markup = user_sends[0].get("reply_markup")
    assert markup is not None, "membership keyboard was not attached"
    assert "inline_keyboard" in markup
    # Three membership tiers (picks / full / lifetime).
    assert len(markup["inline_keyboard"]) == 3


def test_check_subscription_alerts_fallback_when_user_dm_fails(tmp_path, monkeypatch):
    """When a tenant can't be DM'd (never started the bot), re-post their handle
    to the admin DM instead of silently dropping them."""
    import asyncio

    from btc_edge.kings_picks import personal_dm_console as pdc

    sent: list[dict] = []

    async def fake_send(chat_id, text, **kwargs):
        sent.append({"chat_id": str(chat_id), "text": text, **kwargs})
        if str(chat_id) == str(CALLEDTOCLOSE_ID):
            return None  # simulate "never started the bot" -> user DM fails
        return {"ok": True}

    monkeypatch.setattr(pdc, "send_message", fake_send)
    monkeypatch.setattr(pdc, "_SUBSCRIPTION_ALERT_STATE_PATH", tmp_path / "state.json")

    class _ExpiredProfile:
        user_id = CALLEDTOCLOSE_ID
        username = CALLEDTOCLOSE_NAME

        @property
        def membership_expired(self):
            return True

        @property
        def membership_days_left(self):
            return 0

    import btc_edge.kings_picks.tenants as tenants_mod

    monkeypatch.setattr(tenants_mod, "list_expiring_tenants", lambda: [_ExpiredProfile()])
    monkeypatch.setattr(tenants_mod, "subscription_alert_text", lambda p: ("ADMIN", "USER"))

    report = asyncio.run(pdc.check_subscription_alerts())

    fallback = [
        s for s in sent
        if "Couldn't DM" in s["text"] and CALLEDTOCLOSE_NAME in s["text"]
    ]
    assert fallback, f"no admin fallback sent; sent={[s['text'][:50] for s in sent]}"
    assert report.get("fallback_admin_sent") is True


def test_rbac_recognizes_new_tenant_dynamically(registry):
    """A newly-onboarded tenant is recognised WITHOUT editing rbac."""
    onboard_tenant(CALLEDTOCLOSE_ID, CALLEDTOCLOSE_NAME)
    identity = rbac.classify_identity(CALLEDTOCLOSE_ID, CALLEDTOCLOSE_NAME, CALLEDTOCLOSE_ID)
    assert identity.is_shipmate_full
    assert identity.account_key == "USER_7769875447"

    # A stranger is still rejected.
    assert rbac.is_shipmate_full_user(999999, "rando") is False


def test_tenant_label_and_roster_include_new_user(registry):
    onboard_tenant(CALLEDTOCLOSE_ID, CALLEDTOCLOSE_NAME)

    from btc_edge.kings_picks.links import _tenant_label

    assert "CALLEDTOCLOSE" in _tenant_label("USER_7769875447")

    from btc_edge.kings_picks.wager_grader import all_account_labels

    keys = [k for k, _ in all_account_labels()]
    assert "USER_7769875447" in keys
