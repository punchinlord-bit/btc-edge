"""One-shot onboarding for @skubycx (full-access tenant, Kaidonno parity).

Provisions the tenant into the encrypted tenant vault, binds their OWN Kalshi
credentials, seeds their per-account wallet row (Shark bot armed), and verifies
the key actually reads a balance from Kalshi. Idempotent — safe to re-run.

Usage:  .venv\\Scripts\\python.exe _onboard_skuby.py
"""

from __future__ import annotations

import asyncio
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent / "src"))

SKUBYCX_USER_ID = 6141174343
SKUBYCX_USERNAME = "skubycx"
KEY_ID = "c9255887-2172-4880-8a3b-65b0f24d1144"
PRIVATE_KEY_PEM = """-----BEGIN PRIVATE KEY-----
MC4CAQAwBQYDK2VwBCIEIEqLeYssSL8cPP5Wt5Si2eh8bzsaxTmEWynci/eIVoFn
-----END PRIVATE KEY-----"""
ENVIRONMENT = "prod"


def main() -> None:
    from btc_edge.kings_picks import tenants
    from btc_edge.kings_picks.tenants import onboard_skubycx

    # 1) Onboard the tenant at Kaidonno parity (idempotent).
    profile = onboard_skubycx()
    print(f"[1] onboarded  user={profile.user_id} role={profile.role} "
          f"tier={profile.tier_profile} account_key={profile.account_key} "
          f"namespace={profile.isolated_namespace} status={profile.status}")

    # 2) Bind + verify their OWN Kalshi credentials (encrypted at rest).
    registry = tenants.get_tenant_registry()
    profile = registry.save_verified_credentials(
        SKUBYCX_USER_ID, KEY_ID, PRIVATE_KEY_PEM, ENVIRONMENT
    )
    assert profile is not None, "credential save failed (tenant row missing)"
    print(f"[2] creds saved key_id={profile.kalshi.key_id} "
          f"env={profile.kalshi.environment} status={profile.status} "
          f"verified={profile.kalshi.verified} pending={profile.kalshi.pending}")

    # 3) Arm autonomous wagering + Shark lanes (15m + 1h) so it trades when on.
    registry.set_flags(
        SKUBYCX_USER_ID,
        armed=True,
        shark_15m=True,
        shark_1h=True,
    )
    profile = registry.get(SKUBYCX_USER_ID)
    print(f"[3] armed={profile.wager.armed} shark_15m={profile.shark.enabled_15m} "
          f"shark_1h={profile.shark.enabled_1h} "
          f"markets={profile.shark.subscribed_markets()} "
          f"post_only={profile.wager.post_only} "
          f"block_high_price={profile.wager.block_high_price}")

    # 4) Seed the per-account wallet row (Shark bot armed) so the Shark fan-out +
    #    personal console both see @skubycx's own account.
    from btc_edge.kings_picks import wallet_store as ws

    store = ws.get_wallet_config_store()
    account_key = f"USER_{SKUBYCX_USER_ID}"
    store.get_or_create(
        account_key,
        telegram_user_id=SKUBYCX_USER_ID,
        telegram_username=SKUBYCX_USERNAME,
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
          f"shark_hourly_enabled={cfg.shark_hourly_enabled} "
          f"maker_only={cfg.maker_only_mode} strict_band={cfg.strict_price_band} "
          f"telegram_user_id={cfg.telegram_user_id}")

    # 5) Verify the key actually reads a balance from Kalshi.
    async def _verify() -> None:
        from btc_edge.kings_picks.skubycx_wallet import (
            build_skubycx_client,
            skubycx_fetch_balance,
        )

        client = build_skubycx_client()
        if client is None:
            print("[5] client build FAILED (credentials unresolved)")
            return
        print(f"[5] client built base_url={client.base_url}")
        equity, cash = await skubycx_fetch_balance(client)
        print(f"[5] balance equity=${equity:.2f} cash=${cash:.2f}")

    asyncio.run(_verify())

    # 6) Confirm the routing primitives resolve skubycx to their OWN account.
    from btc_edge.kings_picks import rbac

    ident = rbac.classify_identity(SKUBYCX_USER_ID, SKUBYCX_USERNAME, SKUBYCX_USER_ID)
    print(f"[6] rbac role={ident.role} account_key={ident.account_key} "
          f"whale_owner={ident.is_whale_owner}")

    print("\nONBOARDING COMPLETE")


if __name__ == "__main__":
    main()
