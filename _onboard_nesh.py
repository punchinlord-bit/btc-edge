"""One-shot onboarding for @Nesh (full-access tenant, Kaidonno parity).

Provisions the tenant, seeds their OWN wallet row (Shark bot armed), grants a paid
FULL subscription, and pings their personal DM with the /register flow so they can
add their OWN Kalshi key. Idempotent — safe to re-run.

The tenant is KEYS_PENDING (paper / dry-run) until Nesh adds + verifies their own
key via ``/register`` on @cleansebtcbot. Once live-ready, the dual executor's
``_get_tenant_executors()`` picks up their lane automatically (zero per-user code).

Usage:  .venv\\Scripts\\python.exe _onboard_nesh.py
"""

from __future__ import annotations

import asyncio
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent / "src"))

USER_ID = 8177777067  # @Nesh
USERNAME = "Nesh"


def main() -> None:
    assert USER_ID > 0, "set USER_ID first"

    from dotenv import load_dotenv

    load_dotenv()

    from btc_edge.kings_picks import tenants
    from btc_edge.kings_picks.tenants import (
        grant_plan,
        membership_days_left,
        onboard_tenant,
    )

    # [1] Provision the isolated full-tier tenant (Kaidonno parity, KEYS_PENDING).
    profile = onboard_tenant(USER_ID, USERNAME)
    print(
        f"[1] onboarded user={profile.user_id} role={profile.role} "
        f"account_key={profile.account_key} status={profile.status}"
    )

    # [2] Arm auto-wager + the individual Shark bot (full tier = full access).
    registry = tenants.get_tenant_registry()
    registry.set_flags(USER_ID, armed=True, shark_15m=True, shark_1h=True)
    profile = registry.get(USER_ID)
    print(
        f"[2] armed={profile.wager.armed} shark_15m={profile.shark.enabled_15m} "
        f"shark_1h={profile.shark.enabled_1h} "
        f"markets={profile.shark.subscribed_markets()}"
    )

    # [3] Seed the per-account wallet row so @cleansebtcbot's personal console,
    #     locked-bankroll sizing and scorecard all serve Nesh's own wallet.
    from btc_edge.kings_picks import wallet_store as ws

    store = ws.get_wallet_config_store()
    account_key = f"USER_{USER_ID}"
    store.get_or_create(
        account_key,
        telegram_user_id=USER_ID,
        telegram_username=USERNAME,
        defaults={
            "bot_enabled": 1,
            "locked_reserve_pct": 0.40,
            "standard_alloc_pct": 0.50,
            "experimental_alloc_pct": 0.25,
            "longshot_alloc_pct": 0.15,
            "base_unit_pct": 0.10,
            "whale_hourly_enabled": 0,
            "shark_bot_enabled": 1,
            "shark_hourly_enabled": 1,
            "shark_scale_pct": 25,
            "shark_hourly_scale_pct": 10,
            "trade_btc": 1,
            "trade_eth": 1,
            "trade_sol": 1,
            "trade_xrp": 1,
            "trade_gold": 1,
            "maker_only_mode": 1,
            "strict_price_band": 1,
            "late_window_guard": 0,
        },
    )
    cfg = store.get(account_key)
    print(
        f"[3] wallet row {account_key} shark_bot_enabled={cfg.shark_bot_enabled} "
        f"telegram_user_id={cfg.telegram_user_id}"
    )

    # [4] Grant the paid FULL subscription (30 days, $100/mo tier).
    granted = grant_plan(USER_ID, tier="full")
    print(
        f"[4] plan tier={granted.plan_tier} "
        f"price_cents={granted.plan_price_cents} "
        f"days_left={membership_days_left(USER_ID)}"
    )

    # [5] Verify the tenant is recognized as a full-tier owner by RBAC.
    from btc_edge.kings_picks import rbac

    ident = rbac.classify_identity(USER_ID, USERNAME, USER_ID)
    print(
        f"[5] rbac role={ident.role} account_key={ident.account_key} "
        f"whale_owner={ident.is_whale_owner}"
    )

    # [6] Ping their personal DM with the /register flow so they add their key.
    async def _ping() -> None:
        from btc_edge.kings_picks.personal_dm_console import ACTIVATION_LINK, send_message

        text = (
            "🏴‍☠️ <b>THE BLACK PEARL — WELCOME ABOARD</b> 🏴‍☠️\n"
            "━━━━━━━━━━━━━━━━━━━━━━\n"
            "⚓ Ahoy Nesh! Your own wallet + lane are provisioned "
            f"(<b>{account_key}</b>).\n\n"
            "🔑 <b>One last step:</b> add your Kalshi key so your lane goes LIVE.\n\n"
            "👉 Send <b>/register</b> to this bot and paste:\n"
            "1️⃣ Your <b>Kalshi Key ID</b>\n"
            "2️⃣ Your <b>Private Key</b> (the -----BEGIN PRIVATE KEY----- block)\n"
            "3️⃣ Pick <b>MONTHLY</b> or <b>LIFETIME</b>\n\n"
            f"🔗 Or tap: {ACTIVATION_LINK}\n\n"
            "Until your key verifies, your wagers stay paper (safe dry-run).\n"
            "━━━━━━━━━━━━━━━━━━━━━━\n"
            "🛡️ Your coin is guarded. Not investment advice."
        )
        result = await send_message(str(USER_ID), text, parse_mode="HTML")
        print(f"[6] setup message sent={bool(result)} to chat {USER_ID}")

    asyncio.run(_ping())

    print("\nONBOARDING COMPLETE")


if __name__ == "__main__":
    main()
