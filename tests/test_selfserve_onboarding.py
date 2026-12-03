"""Self-serve registration flow: confidential, guided, mistake-proof."""
from __future__ import annotations

import pytest

from btc_edge.kings_picks import selfserve_onboarding as sso
from btc_edge.kings_picks import tenants as tenants_mod
from btc_edge.kings_picks.tenants import TenantRegistry, TenantVault

UID = 8888888888


@pytest.fixture(autouse=True)
def _clean_state():
    sso.cancel_registration(UID)
    yield
    sso.cancel_registration(UID)


@pytest.fixture
def registry(tmp_path, monkeypatch):
    monkeypatch.setenv("SHIPMATE_MASTER_KEY", "unit-test-master-key-0123456789")
    vault = TenantVault(tmp_path / "tenants.db")
    reg = TenantRegistry(vault)
    monkeypatch.setattr(tenants_mod, "get_tenant_registry", lambda: reg)
    yield reg
    reg.close()
    tenants_mod.reset_tenant_registry()


def test_welcome_contains_confidentiality_oath():
    text = sso.start_registration(UID, "@Matey")
    assert "ENLISTMENT" in text
    assert "never shared" in text
    assert "never sold" in text
    assert "Key ID" in text
    assert sso.is_registered_flow(UID)


def test_full_flow_registers_member(registry):
    sso.start_registration(UID, "@Matey")
    # Step 1: bad key id -> retry.
    reply, done = sso.advance(UID, "bad id with spaces")
    assert done is None and "don't look like a Key ID" in reply
    # Step 1: valid key id.
    reply, done = sso.advance(UID, "key-abc123456789")
    assert done is None and "Private Key" in reply
    # Step 2: bad pem -> retry.
    reply, done = sso.advance(UID, "not a key")
    assert done is None and "PRIVATE KEY" in reply
    # Step 2: valid pem.
    reply, done = sso.advance(UID, "-----BEGIN PRIVATE KEY-----\nMIIE\n-----END PRIVATE KEY-----")
    assert done is None and "MONTHLY" in reply
    # Step 3: bad plan -> retry.
    reply, done = sso.advance(UID, "weekly")
    assert done is None and "MONTHLY or LIFETIME" in reply
    # Step 3: valid plan -> registered.
    reply, done = sso.advance(UID, "lifetime")
    assert done is not None and done["status"] == "registered"
    assert "WELCOME ABOARD" in reply
    assert not sso.is_registered_flow(UID)
    # The member is actually live.
    profile = registry.get(UID)
    assert profile.status == "LIVE"
    assert profile.wager.armed is True


def test_cancel_aborts_flow():
    sso.start_registration(UID, "@Matey")
    reply, done = sso.advance(UID, "/cancel")
    assert done is None and "cancelled" in reply
    assert not sso.is_registered_flow(UID)


def test_unregistered_message_prompts_register():
    assert not sso.is_registered_flow(UID)
    reply, done = sso.advance(UID, "hello")
    assert done is None and "/register" in reply
