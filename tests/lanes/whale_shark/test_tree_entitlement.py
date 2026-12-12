"""Whale Shark entitlement rides the unified Partner-status tenant tree.

Opting in and any LIVE submit require a CURRENT Tier-3 lifetime entitlement
(or the admin). All state lives in ``tmp_path`` SQLite only.
"""

from __future__ import annotations

import asyncio

import pytest

from btc_edge.accounts import tenant_tree as tt


def test_whale_shark_entitlement_follows_the_tree(enroll_tenants):
    from btc_edge.lanes.whale_shark import tenant_settings as ws

    enroll_tenants("USER_8003", tier=tt.TIER_3_LIFETIME)
    enroll_tenants("USER_8002", tier=tt.TIER_2_AUTOMATION)
    assert ws.is_entitled(tt.ADMIN_TELEGRAM_ID) == (True, "")
    assert ws.is_entitled(8003) == (True, "")
    assert ws.is_entitled(8002) == (False, "tier_not_entitled")
    assert ws.is_entitled(8009) == (False, "tenant_not_in_tree")
    tt.get_tenant_tree().update("USER_8003", status=tt.STATUS_EXPIRED, event="test")
    assert ws.is_entitled(8003) == (False, "tenant_expired")


def test_whale_shark_opt_in_requires_tier3(tmp_path, enroll_tenants):
    from btc_edge.lanes.whale_shark import tenant_settings as ws
    from btc_edge.lanes.whale_shark.telegram import (
        WHALE_SHARK_UPGRADE_PROMPT,
        WhaleSharkTelegram,
    )

    enroll_tenants("USER_8102", tier=tt.TIER_2_AUTOMATION)
    enroll_tenants("USER_8103", tier=tt.TIER_3_LIFETIME)
    store = ws.WhaleSharkTenantStore(tmp_path / "ws_settings.db")
    sent: list[tuple] = []

    async def _send(chat_id, text, **_kw):
        sent.append((chat_id, text))
        return {"ok": True}

    bot = WhaleSharkTelegram(tenant_store=store, send=_send)
    asyncio.run(bot.handle_enable_command(8102, user_id=8102, enabled=True))
    assert store.get(8102) is None, "a Tier-2 member must not be able to opt in"
    assert sent[-1] == (8102, WHALE_SHARK_UPGRADE_PROMPT)

    asyncio.run(bot.handle_enable_command(8103, user_id=8103, enabled=True))
    assert store.get(8103).enabled is True
    assert [s.user_id for s in ws.eligible_opted_in(store)] == [8103]

    # Opting OUT is always allowed, even after the entitlement lapses.
    tt.get_tenant_tree().update("USER_8103", status=tt.STATUS_EXPIRED, event="test")
    assert ws.eligible_opted_in(store) == []
    asyncio.run(bot.handle_enable_command(8103, user_id=8103, enabled=False))
    assert store.get(8103).enabled is False
    store.close()


def test_whale_shark_live_submit_requires_entitled_wallet():
    from types import SimpleNamespace

    from btc_edge.lanes.whale_shark.execution_adapter import (
        LiveExecutionBlocked,
        WhaleSharkExecutionAdapter,
    )

    adapter = WhaleSharkExecutionAdapter.__new__(WhaleSharkExecutionAdapter)
    adapter.config = SimpleNamespace(
        paper_mode=False, lane_status=SimpleNamespace(is_live=True, value="LIVE"),
    )
    adapter.kalshi_client = object()
    adapter.wallet_id = "USER_9999"  # not in the tree
    adapter._lease_path = None
    order = SimpleNamespace(ticker="KXBTC15M-T", side="yes")
    with pytest.raises(LiveExecutionBlocked, match="tenant_not_in_tree"):
        asyncio.run(adapter._live_submit(order))
