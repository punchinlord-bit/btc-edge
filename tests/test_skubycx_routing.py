"""Routing + credential tests for the @skubycx (6141174343) full-tier tenant.

Covers the wiring that makes @skubycx's personal ``@cleansebtcbot`` console respond
to ``/start`` and resolve to their OWN isolated account + Kalshi credentials
(never the admin / partner / shipmate / kaidonno keys).
"""

from __future__ import annotations

import pytest

from btc_edge.kings_picks import rbac
from btc_edge.kings_picks import personal_dm_console as console
from btc_edge.kings_picks import tenants as tenants_mod

SKUBYCX_USER_ID = 6141174343


def test_authorized_identity_passes_shipmate_full():
    """_authorized_identity must NOT downgrade @skubycx to STRANGER."""
    from btc_edge.ml.ollama_telegram_agent import AutonomousDeskAgent

    agent = AutonomousDeskAgent.__new__(AutonomousDeskAgent)
    agent.admin_user_id = "8462870321"

    identity = agent._authorized_identity(SKUBYCX_USER_ID, "skubycx", SKUBYCX_USER_ID)
    assert identity.role == rbac.ROLE_SHIPMATE_FULL
    assert identity.is_shipmate_full
    assert identity.account_key == f"USER_{SKUBYCX_USER_ID}"

    # A stranger still resolves to STRANGER.
    stranger = agent._authorized_identity(123456, "rando", 123456)
    assert stranger.role == rbac.ROLE_STRANGER


def test_target_account_resolves_skubycx_own_account():
    identity = rbac.classify_identity(SKUBYCX_USER_ID, "skubycx", SKUBYCX_USER_ID)
    account = console._target_account(identity)
    assert account == f"USER_{SKUBYCX_USER_ID}"


def test_chat_id_for_user_account():
    # A full-tier tenant's DM IS its numeric id (never the admin's DM).
    assert console.chat_id_for(f"USER_{SKUBYCX_USER_ID}") == str(SKUBYCX_USER_ID)


def test_capture_shipmate_full_binds_own_wallet(tmp_path, monkeypatch):
    from btc_edge.kings_picks import wallet_store as ws

    path = str(tmp_path / "wallet_configs.db")
    ws.reset_wallet_stores()
    ws._WALLET_STORE = ws.WalletConfigStore(path)

    assert console.capture_shipmate_full_user_id(SKUBYCX_USER_ID, "skubycx") is True
    row = ws._WALLET_STORE.get(f"USER_{SKUBYCX_USER_ID}")
    assert row is not None
    assert row.telegram_user_id == SKUBYCX_USER_ID

    # A stranger is never bound.
    assert console.capture_shipmate_full_user_id(999999, "rando") is False

    ws.reset_wallet_stores()


def test_tenant_credentials_resolve_isolated(tmp_path, monkeypatch):
    """resolve_kalshi_credentials returns skubycx's OWN creds only."""
    from btc_edge.kings_picks.tenants import (
        TenantRegistry,
        TenantVault,
        onboard_skubycx,
        resolve_kalshi_credentials,
    )

    monkeypatch.setenv("SHIPMATE_MASTER_KEY", "unit-test-master-key-0123456789")
    vault = TenantVault(tmp_path / "tenants.db")
    reg = TenantRegistry(vault)
    monkeypatch.setattr(tenants_mod, "get_tenant_registry", lambda: reg)

    profile = onboard_skubycx()
    assert profile.user_id == SKUBYCX_USER_ID

    pem = (
        "-----BEGIN PRIVATE KEY-----\n"
        "MC4CAQAwBQYDK2VwBCIEIAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAA\n"
        "-----END PRIVATE KEY-----\n"
    )
    reg.save_verified_credentials(SKUBYCX_USER_ID, "kid-skubycx", pem, "prod")
    assert profile is not None

    key_id, resolved_pem = resolve_kalshi_credentials(SKUBYCX_USER_ID)
    assert key_id == "kid-skubycx"
    assert resolved_pem == pem

    # Another (unknown) tenant never bleeds into skubycx.
    assert resolve_kalshi_credentials(900000001) is None

    reg.close()
    tenants_mod.reset_tenant_registry()


def test_skubycx_wallet_module_imports():
    from btc_edge.kings_picks import skubycx_wallet as sw

    assert sw.SKUBYCX_USER_ID == 6141174343
    assert sw.build_tenant_client is not None
    assert sw.build_skubycx_client is not None


def test_build_skubycx_executor_uses_tenant_lane(tmp_path, monkeypatch):
    """The tenant executor subclasses KaidonnoWalletExecutor with USER_* account."""
    from btc_edge.kings_picks import tenants as tenants_mod
    from btc_edge.kings_picks.skubycx_wallet import build_skubycx_executor
    from btc_edge.kings_picks.tenants import (
        TenantRegistry,
        TenantVault,
        onboard_skubycx,
    )

    monkeypatch.setenv("SHIPMATE_MASTER_KEY", "unit-test-master-key-0123456789")
    vault = TenantVault(tmp_path / "tenants.db")
    reg = TenantRegistry(vault)
    monkeypatch.setattr(tenants_mod, "get_tenant_registry", lambda: reg)
    onboard_skubycx()
    reg.set_flags(6141174343, armed=True)

    executor = build_skubycx_executor(
        client=None, wallet_config_store=None, score_store=None, user_id=6141174343
    )

    assert executor.ACCOUNT_KEY == "USER_6141174343"
    # Per-tenant UNIQUE lease namespace (the old hardcoded "kalshi-skubycx" for
    # EVERY tenant collided on the ticker lease — two tenants firing the same
    # whale call would silently block each other).
    assert executor.ACCOUNT_ID == "kalshi-tenant-6141174343"
    # Tenant armed=True -> the inherited is_enabled() reads the tenant shim.
    assert executor.is_enabled() is True

    # A disarmed tenant fails closed.
    reg.set_flags(6141174343, armed=False)
    assert executor.is_enabled() is False

    # Its OWN client resolves from the tenant vault (None until keys bound).
    assert executor._build_client() is None

    reg.close()
    tenants_mod.reset_tenant_registry()


def test_get_skubycx_executor_gates_on_live_ready(monkeypatch):
    """DualKalshiExecutor only builds the tenant lane when the tenant is live-ready."""
    from btc_edge.kings_picks import dual_executor as de
    from btc_edge.kings_picks import tenants as tenants_mod

    executor = de.DualKalshiExecutor.__new__(de.DualKalshiExecutor)
    executor._skubycx_executor = None
    executor._skubycx_client = None
    executor.wallet_config_store = None
    executor.score_store = None

    # Not live-ready -> no lane.
    monkeypatch.setattr(tenants_mod, "is_live_ready", lambda uid: False)
    assert executor._get_skubycx_executor() is None

    # Live-ready -> builds the tenant executor (client resolves from vault, so the
    # executor exists even though its client is None until a real key is bound).
    monkeypatch.setattr(tenants_mod, "is_live_ready", lambda uid: True)
    lane = executor._get_skubycx_executor()
    assert lane is not None
    assert lane.ACCOUNT_KEY == "USER_6141174343"


def test_execution_receipt_reports_skubycx():
    """The admin's lane-outcomes receipt must include @skubycx's fill/skip line."""
    from btc_edge.kings_picks.links import (
        dual_execution_receipt,
        execution_failures,
        format_exit_receipt,
        format_group_roster,
    )

    primary = {"status": "filled", "contracts": 10, "side": "yes", "price": 0.60}
    skubycx = {"status": "filled", "contracts": 1, "side": "yes", "price": 0.60}

    receipt = dual_execution_receipt(
        primary, partner=None, shipmate=None, kaidonno=None, skubycx=skubycx
    )
    assert "SKUBYCX" in receipt
    assert "@skubycx" in receipt
    assert "1x YES" in receipt

    # Exit receipt also reports the tenant lane (keyed ``user_<id>`` in the result).
    exit_receipt = format_exit_receipt(
        {"status": "ok", "exit_mode": "full", "side": "yes", "user_6141174343": skubycx}
    )
    assert "SKUBYCX" in exit_receipt

    # Group roster lists the tenant handle.
    roster = format_group_roster(primary, skubycx=skubycx)
    assert "@Skubycx" in roster

    # Failure reporting surfaces a skubycx skip (never silent).
    skip = {"status": "skipped", "reason": "insufficient_cash", "error": "SKIPPED: no cash"}
    failures = execution_failures(primary, skubycx=skip)
    assert any("SKUBYCX" in f for f in failures)


def test_settlement_scorecard_includes_skubycx(tmp_path, monkeypatch):
    """The settlement scorecard (SHIP CREW P&L breakdown) includes every tenant."""
    from btc_edge.kings_picks import tenants as tenants_mod
    from btc_edge.kings_picks.tenants import TenantRegistry, TenantVault, onboard_skubycx
    from btc_edge.kings_picks.wager_grader import (
        all_account_labels,
    )

    monkeypatch.setenv("SHIPMATE_MASTER_KEY", "unit-test-master-key-0123456789")
    vault = TenantVault(tmp_path / "tenants.db")
    reg = TenantRegistry(vault)
    monkeypatch.setattr(tenants_mod, "get_tenant_registry", lambda: reg)
    onboard_skubycx()

    # The dynamic roster includes the tenant account key.
    keys = [k for k, _ in all_account_labels()]
    assert "USER_6141174343" in keys

    # The tenant label carries the @skubycx handle (rendered on every card).
    labels = dict(all_account_labels())
    assert "SKUBYCX" in labels["USER_6141174343"]

    reg.close()
    tenants_mod.reset_tenant_registry()


def test_showcase_card_reports_skubycx():
    """The 3-family showcase card renders the tenant payout block."""
    from btc_edge.kings_picks.whale_grader import format_showcase_only

    card = format_showcase_only(
        family_stats={}, overall=None, skubycx_payout={"pnl_cents": 40, "wins": 1, "losses": 0}
    )
    assert "SKUBYCX" in card



