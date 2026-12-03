"""Tests: the button-based invite/pay flow (``paybot``) + trial/custom grants.

Covers the three membership tiers with the corrected prices ($50 / $100 / $250), the
ordering fix (payment methods are listed BEFORE the "I sent payment" button), the
``pay:`` callback routing, and the editable trial/custom-length grant functions.
"""

from __future__ import annotations

import time

import pytest

from btc_edge.kings_picks import paybot
from btc_edge.kings_picks import tenants as tenants_mod
from btc_edge.kings_picks.tenants import (
    PLAN_TIER_FULL,
    PLAN_TIER_LIFETIME,
    PLAN_TIER_PICKS,
    PLAN_TIER_PRICE_CENTS,
    TenantRegistry,
    TenantVault,
    grant_custom,
    grant_trial,
    membership_days_left,
    onboard_tenant,
)

NEW_ID = 111222333


@pytest.fixture
def registry(tmp_path, monkeypatch):
    monkeypatch.setenv("SHIPMATE_MASTER_KEY", "unit-test-master-key-0123456789")
    vault = TenantVault(tmp_path / "tenants.db")
    reg = TenantRegistry(vault)
    monkeypatch.setattr(tenants_mod, "get_tenant_registry", lambda: reg)
    yield reg
    reg.close()
    tenants_mod.reset_tenant_registry()


# --- pricing ----------------------------------------------------------------


def test_tier_prices_are_correct():
    assert PLAN_TIER_PRICE_CENTS[PLAN_TIER_PICKS] == 5000
    assert PLAN_TIER_PRICE_CENTS[PLAN_TIER_FULL] == 10000
    assert PLAN_TIER_PRICE_CENTS[PLAN_TIER_LIFETIME] == 25000  # was 0 -> now $250
    assert paybot._price_text(PLAN_TIER_LIFETIME) == "$250"


def test_tier_selection_has_three_buttons():
    kb = paybot.tier_selection_keyboard()
    rows = kb["inline_keyboard"]
    assert len(rows) == 3
    payloads = [b["callback_data"] for row in rows for b in row]
    assert payloads == ["pay:tier:picks", "pay:tier:full", "pay:tier:lifetime"]


def test_payment_card_lists_methods_before_the_sent_button():
    """Regression: the "ways to pay" must appear ABOVE the "I sent payment" button."""
    text = paybot.payment_card_text("full")
    kb = paybot.payment_card_keyboard("full")
    button = kb["inline_keyboard"][0][0]
    # The button is "I sent payment" and its payload rides the ``pay:sent:`` action.
    assert button["text"].startswith("✅ I Sent Payment")
    assert button["callback_data"] == "pay:sent:full"
    # The card text describes *how* to pay (methods) — the button is only rendered
    # as part of the same card, below the methods.
    assert "Send yer payment one of these ways" in text
    assert "I Sent Payment" not in text  # the button is in the keyboard, not the prose


def test_parse_paybot_callback():
    assert paybot.parse_paybot_callback("pay:tier:picks") == ("tier", "picks")
    assert paybot.parse_paybot_callback("pay:sent:lifetime") == ("sent", "lifetime")
    # Unknown tier falls back to "full".
    assert paybot.parse_paybot_callback("pay:sent:bogus") == ("sent", "full")


# --- trials + custom lengths -------------------------------------------------


def test_grant_trial_defaults_and_custom_lengths(registry):
    onboard_tenant(NEW_ID, "Prospect")
    # Default trial length.
    grant_trial(NEW_ID)
    assert membership_days_left(NEW_ID) == tenants_mod.TRIAL_DEFAULT_DAYS

    # Custom trial length (e.g. a 10-day VIP trial — outside the 2-7 standard window).
    grant_trial(NEW_ID, days=10)
    assert membership_days_left(NEW_ID) == 10

    # A trial grants FULL access.
    profile = tenants_mod.get_tenant_registry().get(NEW_ID)
    assert profile.plan_tier == PLAN_TIER_FULL


def test_grant_custom_sets_arbitrary_length(registry):
    onboard_tenant(NEW_ID, "Prospect")
    grant_custom(NEW_ID, tier="full", days=14)
    assert membership_days_left(NEW_ID) == 14

    grant_custom(NEW_ID, tier="picks", days=90)
    profile = tenants_mod.get_tenant_registry().get(NEW_ID)
    assert profile.plan_tier == PLAN_TIER_PICKS
    assert membership_days_left(NEW_ID) == 90

    # Lifetime ignores the day count and never expires.
    grant_custom(NEW_ID, tier="lifetime", days=5)
    profile = tenants_mod.get_tenant_registry().get(NEW_ID)
    assert profile.plan_tier == PLAN_TIER_LIFETIME
    assert profile.membership_expires_at == tenants_mod.LIFETIME_EXPIRY_EPOCH
