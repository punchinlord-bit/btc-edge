"""Verification suite for the per-user full-access "Shipmate" tenant layer.

Covers the six deliverables:
1. ``@skubycx`` (6141174343) provisions at Kaidonno parity (full options).
2. It does NOT inherit the ``@l1lmanss`` restricted caps.
3. Per-user state is fully isolated (one tenant never mutates another).
4. Cross-wallet credential fallback is rejected while keys are pending.
5. The 70-90c price block and the 35-60% cash-reserve policy are enforced.
6. ``guard_outbound_chat`` / personal alert routing targets the numeric id.
"""

from __future__ import annotations

import pytest

from btc_edge.kings_picks import rbac
from btc_edge.kings_picks import tenants as tenants_mod
from btc_edge.kings_picks.tenants import (
    DEFAULT_RESERVE_PCT,
    HIGH_PRICE_BLOCK_MAX_CENTS,
    HIGH_PRICE_BLOCK_MIN_CENTS,
    KAIDONNO_PARITY_DEFAULTS,
    L1LMANSS_RESTRICTED_DEFAULTS,
    MAX_RESERVE_PCT,
    MIN_RESERVE_PCT,
    ROLE_SHIPMATE_FULL,
    SHARK_MARKETS,
    SKUBCYCX_USER_ID,
    SKUBCYCX_USERNAME,
    STATUS_KEYS_PENDING,
    STATUS_LIVE,
    TIER_KAIDONNO_PARITY,
    TenantRegistry,
    TenantVault,
    authorize_live_order,
    clamp_reserve_pct,
    is_live_ready,
    kalshi_status,
    onboard_skubycx,
    price_guard_ok,
    register_shipmate_full,
    reserve_check_ok,
    resolve_kalshi_credentials,
    route_personal_alert,
)
from btc_edge.telegram_routing import DEFAULT_GROUP_CHAT_ID, guard_outbound_chat


def _ed25519_pem() -> str:
    from cryptography.hazmat.primitives import serialization
    from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

    key = Ed25519PrivateKey.generate()
    return key.private_bytes(
        encoding=serialization.Encoding.PEM,
        format=serialization.PrivateFormat.PKCS8,
        encryption_algorithm=serialization.NoEncryption(),
    ).decode()


@pytest.fixture
def registry(tmp_path, monkeypatch):
    """An isolated tenant registry over a throwaway DB (never touches production)."""
    monkeypatch.setenv("SHIPMATE_MASTER_KEY", "unit-test-master-key-0123456789")
    vault = TenantVault(tmp_path / "tenants.db")
    reg = TenantRegistry(vault)
    monkeypatch.setattr(tenants_mod, "get_tenant_registry", lambda: reg)
    yield reg
    reg.close()
    tenants_mod.reset_tenant_registry()


# --- 1) Kaidonno-parity provisioning -----------------------------------------


def test_skubycx_provisions_at_kaidonno_parity(registry):
    profile = onboard_skubycx()

    assert profile.user_id == SKUBCYCX_USER_ID == 6141174343
    assert profile.username == SKUBCYCX_USERNAME == "skubycx"
    assert profile.role == ROLE_SHIPMATE_FULL
    assert profile.tier_profile == TIER_KAIDONNO_PARITY
    assert profile.isolated_namespace == "user_6141174343"
    assert profile.account_key == "USER_6141174343"

    # Keys are pending -> DRY_RUN, never live.
    assert profile.status == STATUS_KEYS_PENDING
    assert profile.dry_run is True

    # Full Shark market access (BTC / ETH / SOL / XRP / Gold).
    assert set(profile.shark.subscribed_markets()) == set(SHARK_MARKETS)

    # Reserve floor within the 35-60% policy; post-only; 70-90c block armed.
    assert MIN_RESERVE_PCT <= profile.wager.reserve_floor_pct <= MAX_RESERVE_PCT
    assert profile.wager.post_only is True
    assert profile.wager.block_high_price is True


# --- 2) no @l1lmanss restriction inheritance ---------------------------------


def test_skubycx_does_not_inherit_l1lmanss_restrictions(registry):
    profile = onboard_skubycx()

    # Full position authority, not the legacy $250 cap.
    assert profile.wager.max_position_usd == KAIDONNO_PARITY_DEFAULTS["max_position_usd"]
    assert profile.wager.max_position_usd != L1LMANSS_RESTRICTED_DEFAULTS["max_position_usd"]

    # Full market set, not the restricted single-market (@l1lmanss = BTC only).
    assert set(profile.shark.subscribed_markets()) == set(SHARK_MARKETS)
    assert set(L1LMANSS_RESTRICTED_DEFAULTS["shark_markets"]) != set(SHARK_MARKETS)

    # post-only maker preference + 70-90c guard ON (both OFF in the restricted tier).
    assert profile.wager.post_only is True
    assert profile.wager.block_high_price is True
    assert L1LMANSS_RESTRICTED_DEFAULTS["post_only"] is False
    assert L1LMANSS_RESTRICTED_DEFAULTS["block_high_price"] is False


# --- 3) per-user isolation ----------------------------------------------------


def test_per_user_state_is_isolated(registry):
    a = register_shipmate_full(6141174343, "skubycx")
    b = register_shipmate_full(900000001, "next_user")

    assert a.account_key != b.account_key
    assert a.isolated_namespace != b.isolated_namespace

    # Mutating tenant A's flags must never touch tenant B.
    registry.set_flags(6141174343, armed=True, max_position_usd=1234.0, open_orders=7)
    a_after = registry.get(6141174343)
    b_after = registry.get(900000001)

    assert a_after.wager.armed is True
    assert a_after.wager.max_position_usd == 1234.0
    assert a_after.open_orders == 7
    # B untouched (still defaults).
    assert b_after.wager.armed is False
    assert b_after.wager.max_position_usd == KAIDONNO_PARITY_DEFAULTS["max_position_usd"]
    assert b_after.open_orders == 0


# --- 4) cross-wallet credential bleed rejection -------------------------------


def test_cross_wallet_fallback_rejected_while_keys_pending(registry):
    # @skubycx onboarded but NO keys bound yet.
    onboard_skubycx()

    # Strict per-user lookup returns None — never admin/partner/kaidonno keys.
    assert resolve_kalshi_credentials(6141174343) is None
    assert is_live_ready(6141174343) is False
    assert kalshi_status(6141174343) == STATUS_KEYS_PENDING

    # Another tenant binds keys; @skubycx must STILL resolve to None (no bleed).
    register_shipmate_full(900000002, "someone_else")
    registry.save_verified_credentials(900000002, "kid-other", _ed25519_pem(), "demo")
    assert resolve_kalshi_credentials(900000002) is not None
    assert resolve_kalshi_credentials(6141174343) is None

    # A live order for @skubycx is refused as DRY_RUN while his keys are pending.
    result = authorize_live_order(
        6141174343, price_cents=50, equity_usd=1000.0, cash_usd=1000.0
    )
    assert result["status"] == "dry_run"


# --- 5) 70-90c price block + reserve policy ----------------------------------


def test_price_guard_blocks_70_to_90_cents():
    # Blocked inside the fee-hostile band (both fraction and cent inputs).
    assert price_guard_ok(0.70) == (False, "high_price_fee_erosion")
    assert price_guard_ok(0.75) == (False, "high_price_fee_erosion")
    assert price_guard_ok(0.90) == (False, "high_price_fee_erosion")
    assert price_guard_ok(75)[0] is False
    # Allowed below 70c and above 90c.
    assert price_guard_ok(0.69)[0] is True
    assert price_guard_ok(0.91)[0] is True
    assert price_guard_ok(69)[0] is True
    # Guard can be disabled (a non-restricted tenant's explicit choice).
    assert price_guard_ok(0.75, block_high_price=False)[0] is True
    assert HIGH_PRICE_BLOCK_MIN_CENTS == 70 and HIGH_PRICE_BLOCK_MAX_CENTS == 90


def test_reserve_policy_35_to_60_pct():
    # 50% floor: $500 cash on $1000 equity holds; $400 breaches.
    assert reserve_check_ok(1000.0, 500.0, 0.50) == (True, "")
    assert reserve_check_ok(1000.0, 400.0, 0.50) == (False, "reserve_floor_breached")
    # Floor outside 35-60% is rejected.
    assert reserve_check_ok(1000.0, 1000.0, 0.30) == (False, "reserve_out_of_policy")
    assert reserve_check_ok(1000.0, 1000.0, 0.70) == (False, "reserve_out_of_policy")
    # Clamping pulls out-of-policy values back into [0.35, 0.60].
    assert clamp_reserve_pct(0.10) == MIN_RESERVE_PCT
    assert clamp_reserve_pct(0.90) == MAX_RESERVE_PCT
    assert clamp_reserve_pct(0.50) == DEFAULT_RESERVE_PCT


# --- 6) full authorization path ----------------------------------------------


def _bind_and_arm(registry, uid):
    registry.save_verified_credentials(uid, f"kid-{uid}", _ed25519_pem(), "demo")
    registry.set_flags(uid, armed=True)


def test_authorize_live_order_full_path(registry):
    onboard_skubycx()

    # Pending keys -> dry_run.
    r1 = authorize_live_order(6141174343, price_cents=50, equity_usd=1000.0, cash_usd=1000.0)
    assert r1["status"] == "dry_run"

    _bind_and_arm(registry, 6141174343)
    assert kalshi_status(6141174343) == STATUS_LIVE

    # Good price + reserve -> authorized, post-only.
    r2 = authorize_live_order(6141174343, price_cents=50, equity_usd=1000.0, cash_usd=800.0)
    assert r2["status"] == "authorized"
    assert r2["post_only"] is True
    assert r2["account_key"] == "USER_6141174343"

    # 75c contract -> blocked by the price guard.
    r3 = authorize_live_order(6141174343, price_cents=75, equity_usd=1000.0, cash_usd=800.0)
    assert r3["status"] == "blocked" and r3["reason"] == "high_price_fee_erosion"

    # Cash below the 50% floor -> blocked by the reserve guard.
    r4 = authorize_live_order(6141174343, price_cents=50, equity_usd=1000.0, cash_usd=400.0)
    assert r4["status"] == "blocked" and r4["reason"] == "reserve_floor_breached"


def test_encryption_at_rest_and_hot_reload(registry, tmp_path):
    onboard_skubycx()
    pem = _ed25519_pem()
    registry.save_verified_credentials(6141174343, "kid-skubycx", pem, "demo")

    # The on-disk PEM must be ciphertext, not the plaintext key.
    import sqlite3

    conn = sqlite3.connect(str(tmp_path / "tenants.db"))
    row = conn.execute(
        "SELECT encrypted_pem FROM tenants WHERE telegram_id=6141174343"
    ).fetchone()
    conn.close()
    assert row[0] and "PRIVATE KEY" not in row[0] and pem not in row[0]

    # A cold registry over the same DB decrypts byte-identical.
    cold = TenantRegistry(TenantVault(tmp_path / "tenants.db"))
    profile = cold.get(6141174343)
    assert profile.status == STATUS_LIVE
    assert profile.kalshi._pem == pem
    cold.close()


# --- 7) telegram_routing guard + personal alert routing -----------------------


def test_guard_outbound_chat_routes_personal_alerts_to_skubycx():
    group = DEFAULT_GROUP_CHAT_ID
    target = str(SKUBCYCX_USER_ID)

    # Non-whale personal text aimed at the group bounces to @skubycx's DM.
    assert guard_outbound_chat(group, "skubycx order confirmed 55c", admin_id=target) == target
    # ...never to the group and never to the admin's default DM.
    assert guard_outbound_chat(group, "engine diagnostic kill switch", admin_id=target) == target

    # Personal alert routing always targets the user's numeric DM.
    assert route_personal_alert(6141174343, "your order confirmed") == target
    assert route_personal_alert(6141174343, "reserve breach warning") == target


def test_rbac_numeric_id_auth_for_skubycx():
    # Numeric id authorizes regardless of the display username.
    identity = rbac.classify_identity(6141174343, "skubycx", 6141174343)
    assert identity.is_shipmate_full
    assert identity.account_key == "USER_6141174343"
    assert identity.is_whale_owner

    # A spoofed/squatted username with a DIFFERENT numeric id is NOT authorized.
    assert rbac.is_shipmate_full_user(6141174343, "skubycx") is True
    assert rbac.is_shipmate_full_user(999999, "skubycx") is False
    assert rbac.classify_identity(999999, "skubycx", 999999).is_stranger

    # The admin is never misclassified as a full-tier tenant.
    assert rbac.is_shipmate_full_user(rbac.ADMIN_USER_ID, "skubycx") is False


def test_syntax_and_imports():
    import importlib
    import subprocess
    import sys
    from pathlib import Path

    repo_root = Path(__file__).resolve().parents[1]
    for rel in ("src/btc_edge/kings_picks/tenants.py", "src/btc_edge/kings_picks/rbac.py"):
        path = repo_root / rel
        assert path.exists(), f"missing {rel}"
        proc = subprocess.run(
            [sys.executable, "-m", "py_compile", str(path)],
            capture_output=True,
            text=True,
        )
        assert proc.returncode == 0, f"{rel} failed to compile:\n{proc.stderr}"
    assert importlib.import_module("btc_edge.kings_picks.tenants") is not None
