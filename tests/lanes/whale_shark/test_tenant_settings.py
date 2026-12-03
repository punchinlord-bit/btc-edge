"""Verification: per-tenant isolated Whale Shark settings.

Proves the per-user opt-in layer (``enabled``, ``paper_mode``, ``wallet_risk_pct``)
is FULLY isolated: its own SQLite file/table, never ``tenants.db`` or
``wallet_configs.db``, defaults conservative (False for non-admin, True for
ADMIN paper-testing), and ``effective_paper_mode`` can never be bypassed by a
per-user toggle while the lane isn't LIVE.
"""
from __future__ import annotations

import pytest

from btc_edge.lanes.whale_shark.config import WhaleSharkConfig
from btc_edge.lanes.whale_shark.lane_status import LaneStatus
from btc_edge.lanes.whale_shark.tenant_settings import (
    ADMIN_USER_ID,
    WhaleSharkTenantStore,
    can_set_live,
    is_admin,
)

NON_ADMIN_USER = 6141174343  # an example opted-in tenant id (never touches tenants.db)


def test_store_rejects_shared_vault_paths(tmp_path):
    with pytest.raises(ValueError):
        WhaleSharkTenantStore(path=tmp_path / "tenants.db")
    with pytest.raises(ValueError):
        WhaleSharkTenantStore(path=tmp_path / "wallet_configs.db")


def test_default_admin_enabled_non_admin_disabled(tmp_path):
    store = WhaleSharkTenantStore(path=tmp_path / "ws_tenants.db")
    admin_defaults = store.get_or_default(ADMIN_USER_ID)
    user_defaults = store.get_or_default(NON_ADMIN_USER)
    assert admin_defaults.enabled is True
    assert user_defaults.enabled is False
    assert admin_defaults.paper_mode is True
    assert user_defaults.paper_mode is True
    # Defaults are NOT persisted until an explicit upsert.
    assert store.get(NON_ADMIN_USER) is None


def test_per_user_toggle_isolated_from_other_users(tmp_path):
    store = WhaleSharkTenantStore(path=tmp_path / "ws_tenants.db")
    store.set_enabled(NON_ADMIN_USER, True)
    store.set_wallet_risk_pct(NON_ADMIN_USER, 3.5)
    other = store.get_or_default(999999)
    mine = store.get(NON_ADMIN_USER)
    assert mine.enabled is True
    assert mine.wallet_risk_pct == 3.5
    # A different user's row is untouched.
    assert other.enabled is False
    assert other.wallet_risk_pct == 2.0


def test_wallet_risk_pct_clamped_to_ceiling(tmp_path):
    store = WhaleSharkTenantStore(path=tmp_path / "ws_tenants.db")
    store.set_wallet_risk_pct(NON_ADMIN_USER, 9.0, max_wallet_risk_pct=5.0)
    row = store.get(NON_ADMIN_USER)
    assert row.wallet_risk_pct == 5.0


def test_effective_paper_mode_forced_true_while_lane_not_live(tmp_path):
    store = WhaleSharkTenantStore(path=tmp_path / "ws_tenants.db")
    store.set_paper_mode(NON_ADMIN_USER, False)  # user tries to go "live"
    row = store.get(NON_ADMIN_USER)
    under_dev = WhaleSharkConfig(lane_status=LaneStatus.UNDER_DEVELOPMENT)
    paper_testing = WhaleSharkConfig(lane_status=LaneStatus.PAPER_TESTING)
    # Forced True regardless of the stored False, because the lane isn't LIVE.
    assert row.effective_paper_mode(under_dev) is True
    assert row.effective_paper_mode(paper_testing) is True


def test_effective_paper_mode_respects_user_choice_only_when_lane_live(tmp_path):
    store = WhaleSharkTenantStore(path=tmp_path / "ws_tenants.db")
    store.set_paper_mode(NON_ADMIN_USER, False)
    row = store.get(NON_ADMIN_USER)
    live_cfg = WhaleSharkConfig(lane_status=LaneStatus.LIVE, paper_mode=False)
    assert row.effective_paper_mode(live_cfg) is False


def test_is_admin_and_can_set_live_scoped_to_one_id():
    assert is_admin(ADMIN_USER_ID) is True
    assert is_admin(NON_ADMIN_USER) is False
    assert can_set_live(ADMIN_USER_ID) is True
    assert can_set_live(NON_ADMIN_USER) is False


def test_to_dict_reports_clamped_values(tmp_path):
    store = WhaleSharkTenantStore(path=tmp_path / "ws_tenants.db")
    store.set_wallet_risk_pct(NON_ADMIN_USER, 4.0)
    row = store.get(NON_ADMIN_USER)
    cfg = WhaleSharkConfig(lane_status=LaneStatus.UNDER_DEVELOPMENT, paper_mode=True,
                           max_wallet_risk_pct=5.0)
    d = row.to_dict(cfg)
    assert d["clamped_wallet_risk_pct"] == 4.0
    assert d["effective_paper_mode"] is True
