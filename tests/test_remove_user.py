"""Tests for offboarding users (remove_account / remove_tenant / /removeuser)."""

from __future__ import annotations

import pytest

from btc_edge.kings_picks.tenants import TenantRegistry, TenantVault
from btc_edge.kings_picks.wallet_store import WalletConfigStore, WhaleScoreLedgerStore


def test_remove_account_deletes_wallet_and_ledger(tmp_path):
    path = tmp_path / "wallet.db"
    store = WalletConfigStore(path=path)
    ledger = WhaleScoreLedgerStore(path=path)

    store.get_or_create("USER_123", telegram_user_id=123, telegram_username="ghost")
    assert store.get("USER_123") is not None

    ledger.record_open(
        call_id="KXBTC15M|up",
        account_key="USER_123",
        ticker="KXBTC15M",
        tier="STANDARD",
        contracts=3,
        entry_price_cents=63,
    )
    assert ledger.open_entries("USER_123") != []

    assert store.remove_account("USER_123") is True
    assert store.get("USER_123") is None
    assert ledger.open_entries("USER_123") == []
    # second removal is an idempotent no-op
    assert store.remove_account("USER_123") is False


def test_remove_account_is_case_insensitive(tmp_path):
    store = WalletConfigStore(path=tmp_path / "wallet.db")
    store.get_or_create("USER_456", telegram_user_id=456, telegram_username="ghost2")
    assert store.remove_account("user_456") is True
    assert store.get("USER_456") is None


def test_tenant_vault_delete_and_registry_remove(tmp_path):
    vault = TenantVault(path=tmp_path / "tenants.db")
    registry = TenantRegistry(vault=vault)

    registry.register_shipmate_full(999, "ghost")
    assert registry.get(999) is not None
    assert vault.get(999) is not None

    assert registry.remove(999) is True
    assert registry.get(999) is None
    # idempotent: deleting an already-gone row returns False
    assert vault.delete(999) is False


def test_remove_tenant_module_function(monkeypatch, tmp_path):
    from btc_edge.kings_picks import tenants as tenants_mod

    registry = TenantRegistry(vault=TenantVault(path=tmp_path / "tenants.db"))
    registry.register_shipmate_full(777, "ghost3")
    monkeypatch.setattr(tenants_mod, "get_tenant_registry", lambda: registry)

    assert tenants_mod.remove_tenant(777) is True
    assert registry.get(777) is None
