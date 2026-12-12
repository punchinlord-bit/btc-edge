"""Unified Partner-status tenant tree: migration, eligibility and fan-out gating.

Every test runs on ``tmp_path`` SQLite only (the conftest redirect plus explicit
temp paths); nothing here can touch ``data/*.db``.
"""

from __future__ import annotations

import asyncio
import sqlite3
import time
from pathlib import Path

import pytest

from btc_edge.accounts import tenant_tree as tt
from btc_edge.accounts.migration import migrate_existing_members, vault_tier_for

NOW = 1_800_000_000.0


# --- helpers ----------------------------------------------------------------


def _tree(tmp_path: Path) -> tt.TenantTreeStore:
    return tt.TenantTreeStore(tmp_path / "tenant_tree.db")


def _make_sources(tmp_path: Path) -> tuple[Path, Path]:
    """Minimal ``tenants.db`` + ``wallet_configs.db`` shaped like production."""
    tenants_db = tmp_path / "tenants.db"
    wallet_db = tmp_path / "wallet_configs.db"
    if tenants_db.exists() and wallet_db.exists():
        return tenants_db, wallet_db
    with sqlite3.connect(tenants_db) as conn:
        conn.execute(
            "CREATE TABLE tenants (telegram_id INTEGER, username TEXT, account_key TEXT, "
            "keys_verified INTEGER, membership_expires_at INTEGER, plan_tier TEXT, "
            "created_at INTEGER)"
        )
        conn.executemany(
            "INSERT INTO tenants VALUES (?,?,?,?,?,?,?)",
            [
                # grandfathered full member, no expiry, verified keys
                (1001, "full_a", "USER_1001", 1, 0, "", 1),
                # signals-only (picks) member: active, never trades
                (1002, "picks_b", "USER_1002", 0, int(NOW) + 86400, "picks", 2),
                # paid automation member whose keys are still pending
                (1003, "pending_c", "USER_1003", 0, int(NOW) + 86400, "full", 3),
                # lapsed member
                (1004, "lapsed_d", "USER_1004", 1, int(NOW) - 10, "full", 4),
                # lifetime member
                (1005, "life_e", "USER_1005", 1, 0, "lifetime", 5),
                # a retired key must never be imported, even from the vault
                (1006, "ghost", "PARTNER", 1, 0, "", 6),
            ],
        )
    with sqlite3.connect(wallet_db) as conn:
        conn.execute(
            "CREATE TABLE wallet_configs (account_key TEXT, telegram_user_id INTEGER, "
            "telegram_username TEXT)"
        )
        conn.executemany(
            "INSERT INTO wallet_configs VALUES (?,?,?)",
            [
                ("ADMIN", None, None),
                ("SHIPMATE", 6277884935, "l1lmanss"),
                ("KAIDONNO", None, None),
                ("PARTNER", 8267716397, "knowthyself777"),
                ("NOBODY", None, None),
            ],
        )
    return tenants_db, wallet_db


def _migrate(store: tt.TenantTreeStore, tmp_path: Path):
    tenants_db, wallet_db = _make_sources(tmp_path)
    return migrate_existing_members(
        store,
        tenants_db=tenants_db,
        wallet_db=wallet_db,
        static_wallet_auth={"SHIPMATE": True, "KAIDONNO": False},
        now=NOW,
    )


def _active_member(store: tt.TenantTreeStore, key: str, tier: str, tid: int) -> None:
    store.insert_if_absent(
        tenant_id=key, role=tt.ROLE_PARTNER, tier=tier, status=tt.STATUS_ACTIVE,
        telegram_user_id=tid, trading_enabled=True, wallet_auth_ok=True,
        credential_source=tt.CRED_TENANT_VAULT,
    )


# --- migration ----------------------------------------------------------------


def test_migration_imports_members_and_is_idempotent(tmp_path):
    store = _tree(tmp_path)
    first = _migrate(store, tmp_path)
    assert set(first.created) == {
        "ADMIN", "SHIPMATE", "KAIDONNO",
        "USER_1001", "USER_1002", "USER_1003", "USER_1004", "USER_1005",
    }
    assert "PARTNER" in first.skipped and "NOBODY" in first.skipped
    assert store.get("PARTNER") is None and store.get("NOBODY") is None

    snapshot = {n.tenant_id: n.public_dict() for n in store.list_all()}
    second = _migrate(store, tmp_path)
    assert second.created == []
    assert set(second.already_present) == set(first.created)
    # A re-run never overwrites a node (operators may have changed it since).
    assert {n.tenant_id: n.public_dict() for n in store.list_all()} == snapshot


def test_migration_maps_tiers_status_and_expiry(tmp_path):
    store = _tree(tmp_path)
    _migrate(store, tmp_path)

    admin = store.get("ADMIN")
    assert admin.role == tt.ROLE_ADMIN and admin.parent_account_id is None
    assert admin.telegram_user_id == tt.ADMIN_TELEGRAM_ID

    full = store.get("USER_1001")
    assert full.tier == tt.TIER_2_AUTOMATION and full.expires_at is None
    assert full.status == tt.STATUS_ACTIVE and full.trading_enabled
    assert full.parent_account_id == tt.ADMIN_TENANT_ID

    picks = store.get("USER_1002")
    assert picks.tier == tt.TIER_1_SIGNALS and picks.status == tt.STATUS_ACTIVE
    assert picks.trading_enabled is False

    pending = store.get("USER_1003")
    assert pending.status == tt.STATUS_PENDING_SETUP and pending.trading_enabled is False

    assert store.get("USER_1004").status == tt.STATUS_EXPIRED

    life = store.get("USER_1005")
    assert life.tier == tt.TIER_3_LIFETIME and life.expires_at is None
    assert life.capabilities.has_whale_shark

    # Static wallets: SHIPMATE's static creds authenticated; KAIDONNO has none.
    assert store.get("SHIPMATE").status == tt.STATUS_ACTIVE
    kaidonno = store.get("KAIDONNO")
    assert kaidonno.status == tt.STATUS_PENDING_SETUP and kaidonno.trading_enabled is False
    assert kaidonno.telegram_user_id == 8276577597


def test_migration_opens_sources_read_only(tmp_path):
    store = _tree(tmp_path)
    tenants_db, wallet_db = _make_sources(tmp_path)
    before = (tenants_db.read_bytes(), wallet_db.read_bytes())
    migrate_existing_members(store, tenants_db=tenants_db, wallet_db=wallet_db, now=NOW)
    assert (tenants_db.read_bytes(), wallet_db.read_bytes()) == before


@pytest.mark.parametrize(
    ("plan", "tier"),
    [("picks", tt.TIER_1_SIGNALS), ("", tt.TIER_2_AUTOMATION),
     ("full", tt.TIER_2_AUTOMATION), ("lifetime", tt.TIER_3_LIFETIME)],
)
def test_vault_plan_to_tier_mapping(plan, tier):
    assert vault_tier_for(plan) == tier


def test_tree_db_uses_wal_and_busy_timeout(tmp_path):
    store = _tree(tmp_path)
    with store._connect() as conn:
        assert str(conn.execute("PRAGMA journal_mode").fetchone()[0]).lower() == "wal"
        assert int(conn.execute("PRAGMA busy_timeout").fetchone()[0]) >= 30000


# --- capability matrix + eligibility ------------------------------------------


def test_capability_matrix():
    t1 = tt.capabilities_for(tt.TIER_1_SIGNALS)
    assert t1.can_receive_signals and not t1.can_auto_trade and not t1.allowed_lanes
    t2 = tt.capabilities_for(tt.TIER_2_AUTOMATION)
    assert t2.can_auto_trade and t2.has_quartermaster and not t2.has_whale_shark
    assert tt.LANE_WHALE_SHARK not in t2.allowed_lanes
    t3 = tt.capabilities_for(tt.TIER_3_LIFETIME)
    assert t3.has_whale_shark and tt.LANE_WHALE_SHARK in t3.allowed_lanes
    assert t3.max_allocation_pct > t2.max_allocation_pct
    assert tt.capabilities_for("bogus") is tt.NO_CAPABILITIES


def test_eligibility_is_dynamic_without_restart(tmp_path):
    store = _tree(tmp_path)
    _migrate(store, tmp_path)

    def eligible(lane: str) -> list[str]:
        return [n.tenant_id for n in tt.get_eligible_tenants(lane, store=store, now=NOW)]

    kings = eligible(tt.LANE_KINGS)
    assert set(kings) == {"SHIPMATE", "USER_1001", "USER_1005"}
    assert eligible(tt.LANE_WHALE_SHARK) == ["USER_1005"]

    # A member onboarded AFTER start appears on the very next query.
    _active_member(store, "USER_2001", tt.TIER_2_AUTOMATION, 2001)
    assert "USER_2001" in eligible(tt.LANE_KINGS)

    # Pausing / revoking removes them immediately; nothing is cached.
    store.update("USER_2001", status=tt.STATUS_PAUSED, event="test_pause")
    assert "USER_2001" not in eligible(tt.LANE_KINGS)
    store.update("USER_1001", status=tt.STATUS_REVOKED, event="test_revoke")
    assert "USER_1001" not in eligible(tt.LANE_KINGS)


def test_lapsed_expiry_blocks_entries_without_a_sweep(tmp_path):
    store = _tree(tmp_path)
    store.insert_if_absent(
        tenant_id="USER_3001", role=tt.ROLE_PARTNER, tier=tt.TIER_2_AUTOMATION,
        status=tt.STATUS_ACTIVE, telegram_user_id=3001, trading_enabled=True,
        wallet_auth_ok=True, expires_at=NOW + 60,
    )
    assert tt.may_open_new_entry("USER_3001", tt.LANE_KINGS, store=store, now=NOW) == (True, "")
    assert tt.may_open_new_entry("USER_3001", tt.LANE_KINGS, store=store, now=NOW + 61) == (
        False, "tenant_expired",
    )
    # Exits are NEVER gated, whatever the lifecycle state.
    assert tt.may_exit("USER_3001") is True


def test_entry_gate_reasons_fail_closed(tmp_path):
    store = _tree(tmp_path)
    _migrate(store, tmp_path)

    def gate(key: str, lane: str = tt.LANE_KINGS):
        return tt.may_open_new_entry(key, lane, store=store, now=NOW)

    assert gate("ADMIN") == (True, "")
    assert gate("USER_1002") == (False, "tier_no_auto_trade")
    assert gate("USER_1003") == (False, "tenant_pending_setup")
    assert gate("USER_1004") == (False, "tenant_expired")
    assert gate("USER_1001", tt.LANE_WHALE_SHARK) == (False, "lane_not_entitled")
    assert gate("PARTNER") == (False, "tenant_not_in_tree")
    assert gate("USER_999999") == (False, "tenant_not_in_tree")


def test_unreadable_tree_fails_closed(monkeypatch):
    def _boom(*_a, **_k):
        raise sqlite3.OperationalError("disk I/O error")

    monkeypatch.setattr(tt, "get_tenant_tree", _boom)
    assert tt.may_open_new_entry("USER_1", tt.LANE_KINGS) == (False, "tenant_tree_unavailable")
    assert tt.get_eligible_tenants(tt.LANE_KINGS) == []
    # ADMIN never depends on the tree being readable.
    assert tt.may_open_new_entry("ADMIN", tt.LANE_KINGS) == (True, "")


def test_wallet_auth_gates_trading_enabled(tmp_path):
    store = _tree(tmp_path)
    store.insert_if_absent(
        tenant_id="USER_4001", role=tt.ROLE_PARTNER, tier=tt.TIER_2_AUTOMATION,
        status=tt.STATUS_PENDING_SETUP, telegram_user_id=4001,
    )
    node = store.get("USER_4001")
    assert node.trading_enabled is False  # fail-closed until wallet auth passes
    node = store.record_wallet_auth("USER_4001", True, detail="test")
    assert node.status == tt.STATUS_ACTIVE and node.trading_enabled and node.wallet_auth_ok
    node = store.record_wallet_auth("USER_4001", False, detail="key revoked")
    assert node.trading_enabled is False and node.wallet_auth_ok is False


def test_admin_role_is_reserved(tmp_path):
    store = _tree(tmp_path)
    with pytest.raises(ValueError):
        store.insert_if_absent(
            tenant_id="USER_5", role=tt.ROLE_ADMIN, tier=tt.TIER_ADMIN_ROOT,
            status=tt.STATUS_ACTIVE, telegram_user_id=5,
        )


# --- vault -> tree sync -------------------------------------------------------


def test_vault_registry_drives_the_tree(monkeypatch, tmp_path):
    from btc_edge.kings_picks import tenants

    monkeypatch.chdir(tmp_path)
    tenants.reset_tenant_registry()
    registry = tenants.get_tenant_registry()
    uid = 6001
    registry.register_shipmate_full(uid, "member_f")
    node = tt.get_tenant_tree().get(f"USER_{uid}")
    assert node is not None and node.status == tt.STATUS_PENDING_SETUP
    assert node.trading_enabled is False

    pem = "-----BEGIN PRIVATE KEY-----\nTESTONLY\n-----END PRIVATE KEY-----\n"
    registry.save_verified_credentials(uid, "kid", pem, "prod")
    node = tt.get_tenant_tree().get(f"USER_{uid}")
    assert node.status == tt.STATUS_ACTIVE and node.trading_enabled and node.wallet_auth_ok

    # Downgrade to signals-only: trading switches off, the node stays.
    registry.set_plan(uid, "picks", 5000, int(time.time()) + 86400)
    node = tt.get_tenant_tree().get(f"USER_{uid}")
    assert node.tier == tt.TIER_1_SIGNALS and node.trading_enabled is False

    # Upgrade back with keys already verified: trading switches on again.
    registry.set_plan(uid, "full", 15000, int(time.time()) + 86400)
    node = tt.get_tenant_tree().get(f"USER_{uid}")
    assert node.tier == tt.TIER_2_AUTOMATION and node.trading_enabled is True

    # Offboarding revokes the node but keeps it for history.
    registry.remove(uid)
    node = tt.get_tenant_tree().get(f"USER_{uid}")
    assert node is not None and node.status == tt.STATUS_REVOKED
    assert node.trading_enabled is False
    tenants.reset_tenant_registry()


# --- fan-out gating -----------------------------------------------------------


def test_shark_fanout_skips_members_the_tree_blocks(tmp_path, monkeypatch, enroll_tenants):
    from btc_edge.execution import shark_fanout

    enroll_tenants("USER_111", tier=tt.TIER_2_AUTOMATION)
    tt.get_tenant_tree().update("USER_111", status=tt.STATUS_PAUSED, event="test")
    verdict = {"status": "allowed", "post_only": True}
    kept, rejected = shark_fanout._filter_allowed_by_tenant_tree(
        {"ADMIN": verdict, "USER_111": verdict, "USER_222": verdict}
    )
    assert list(kept) == ["ADMIN"]
    assert rejected == {"USER_111": "tenant_paused", "USER_222": "tenant_not_in_tree"}


def test_tenant_submit_blocks_before_building_a_client(monkeypatch, enroll_tenants):
    from btc_edge.execution import tenant_fanout

    built: list = []
    monkeypatch.setattr(tenant_fanout, "tenant_client", lambda uid: built.append(uid) or (None, "x"))
    enroll_tenants("USER_7001", tier=tt.TIER_1_SIGNALS)
    out = asyncio.run(tenant_fanout.tenant_submit("USER_7001", "KXBTC15M-T", "yes", 1, 0.5))
    assert out["status"] == "skipped" and out["reason"] == "tier_no_auto_trade"
    out = asyncio.run(tenant_fanout.tenant_submit("USER_7002", "KXBTC15M-T", "yes", 1, 0.5))
    assert out["reason"] == "tenant_not_in_tree"
    assert built == [], "a blocked tenant must never reach credential resolution"


def test_tier3_pool_member_must_be_in_the_tree(enroll_tenants):
    from btc_edge.kings_picks import shipmate_executor as se

    class _Mate:
        def __init__(self, tid: int) -> None:
            self.telegram_id, self.handle = tid, f"m{tid}"

    enroll_tenants("POOL_1", telegram_ids={"POOL_1": 1})
    result = se.FanoutResult()
    kept = se._filter_by_tenant_tree([_Mate(1), _Mate(2)], is_whale=True, result=result)
    assert [m.telegram_id for m in kept] == [1]
    assert [(o.telegram_id, o.status, o.error) for o in result.outcomes] == [
        (2, "skipped", "tenant_not_in_tree"),
    ]


def test_kraken_targets_exclude_the_retired_slot_and_unentitled(enroll_tenants):
    from btc_edge.squid.kraken_fanout import enabled_tenant_accounts

    class _Cfg:
        def __init__(self, key: str) -> None:
            self.account_key, self.kraken_enabled = key, True

    class _Store:
        def list_all(self):
            return [_Cfg(k) for k in ("ADMIN", "PARTNER", "SHIPMATE", "USER_1", "USER_2")]

    enroll_tenants("USER_1", tier=tt.TIER_2_AUTOMATION)
    enroll_tenants("USER_2", tier=tt.TIER_1_SIGNALS)
    assert [c.account_key for c in enabled_tenant_accounts(_Store())] == ["SHIPMATE", "USER_1"]
