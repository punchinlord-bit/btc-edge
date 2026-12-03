"""One-shot onboarding for @Quack97 (full-access tenant, Kaidonno parity).

Provisions the tenant, binds their OWN Kalshi credentials, seeds their wallet row
(Shark bot armed), grants a 30-day subscription, and verifies the key reads a
balance. Idempotent — safe to re-run.

Usage:  .venv\Scripts\python.exe _onboard_quack97.py
"""

from __future__ import annotations

import asyncio
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent / "src"))

# TODO: fill in @Quack97's numeric Telegram user id (like skubycx=6141174343).
USER_ID = 9192720975  # @Quack97
USERNAME = "Quack97"
KEY_ID = "a12ecf96-abee-4aad-9617-665c920170c2"
PRIVATE_KEY_PEM = """-----BEGIN PRIVATE KEY-----
MC4CAQAwBQYDK2VwBCIEIJemIt3VOgF4tRbq31fc8T9SynqidCXe+JvXlvKePeTi
-----END PRIVATE KEY-----"""
ENVIRONMENT = "prod"


def main() -> None:
    assert USER_ID > 0, "set USER_ID first"

    from btc_edge.kings_picks import tenants
    from btc_edge.kings_picks.tenants import onboard_tenant

    profile = onboard_tenant(USER_ID, USERNAME)
    print(f"[1] onboarded  user={profile.user_id} role={profile.role} "
          f"account_key={profile.account_key} status={profile.status}")

    registry = tenants.get_tenant_registry()
    profile = registry.save_verified_credentials(
        USER_ID, KEY_ID, PRIVATE_KEY_PEM, ENVIRONMENT
    )
    assert profile is not None, "credential save failed"
    print(f"[2] creds saved key_id={profile.kalshi.key_id} "
          f"status={profile.status} verified={profile.kalshi.verified}")

    registry.set_flags(USER_ID, armed=True, shark_15m=True, shark_1h=True)
    profile = registry.get(USER_ID)
    print(f"[3] armed={profile.wager.armed} shark_15m={profile.shark.enabled_15m} "
          f"shark_1h={profile.shark.enabled_1h} markets={profile.shark.subscribed_markets()}")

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
    print(f"[4] wallet row {account_key} shark_bot_enabled={cfg.shark_bot_enabled} "
          f"shark_hourly_enabled={cfg.shark_hourly_enabled} telegram_user_id={cfg.telegram_user_id}")

    from btc_edge.kings_picks.tenants import grant_subscription, membership_days_left

    grant_subscription(USER_ID, days=30)
    print(f"[5] subscription granted — days_left={membership_days_left(USER_ID)}")

    async def _verify() -> None:
        from btc_edge.kings_picks.skubycx_wallet import build_tenant_client

        client = build_tenant_client(USER_ID)
        if client is None:
            print("[6] client build FAILED")
            return
        data = await client.get_balance()
        cash = float(data.get("balance") or 0) / 100.0
        equity = cash + (float(data.get("portfolio_value") or 0) / 100.0)
        print(f"[6] balance equity=${equity:.2f} cash=${cash:.2f}")

    asyncio.run(_verify())

    from btc_edge.kings_picks import rbac

    ident = rbac.classify_identity(USER_ID, USERNAME, USER_ID)
    print(f"[7] rbac role={ident.role} account_key={ident.account_key} "
          f"whale_owner={ident.is_whale_owner}")

    print("\nONBOARDING COMPLETE")


if __name__ == "__main__":
    main()
