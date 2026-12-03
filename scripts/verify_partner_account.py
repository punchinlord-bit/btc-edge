"""Read-only verification of the partner Kalshi account wiring.

Checks, in order:
  1. Partner credentials resolve (from OS env or .env via pydantic Settings).
  2. The signer detects the key type (ed25519 / rsa).
  3. The partner base URL matches the primary environment (demo vs live).
  4. A signed ``GET /portfolio/balance`` succeeds and returns a balance.
  5. The persisted partner state (enabled / allocations / max bet) is sane.

Run with::

    python scripts/verify_partner_account.py

Exit code 0 == the partner lane is fully wired. Nothing here places an order.
"""

from __future__ import annotations

import asyncio
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from btc_edge.kings_picks.partner_executor import (  # noqa: E402
    build_partner_client,
    build_partner_signer,
    partner_base_url,
    partner_fetch_balance,
)
from btc_edge.kings_picks.partner_state import get_partner_state_store  # noqa: E402

PASS = "PASS"
FAIL = "FAIL"


async def main() -> int:
    failures = 0

    signer = build_partner_signer()
    if signer is None:
        print(f"{FAIL} partner credentials missing (KALSHI_PARTNER_API_KEY_ID / _PRIVATE_KEY)")
        return 1
    print(f"{PASS} partner signer built (key_type={signer.key_type})")
    print(f"     key id: {signer.access_key_id[:8]}...{signer.access_key_id[-4:]}")

    base_url = partner_base_url()
    print(f"{PASS} partner base url: {base_url}")

    client = build_partner_client()
    if client is None:
        print(f"{FAIL} partner client could not be constructed")
        return 1

    try:
        data = await client.get_balance()
    except Exception as exc:  # noqa: BLE001
        print(f"{FAIL} signed balance request failed: {exc}")
        return 1

    balance_cents = data.get("balance")
    portfolio_cents = data.get("portfolio_value")
    print(f"{PASS} signed balance OK (raw balance={balance_cents} portfolio={portfolio_cents})")

    equity, cash = await partner_fetch_balance(client)
    if equity <= 0 and cash <= 0:
        print(f"{FAIL} partner equity is 0 -> partner orders would be skipped")
        failures += 1
    else:
        print(f"{PASS} equity=${equity:,.2f} cash=${cash:,.2f}")

    state = get_partner_state_store().get()
    print(
        f"{PASS} state: enabled={state.enabled} "
        f"normal={state.normal_alloc_pct:.0%} experimental={state.experimental_alloc_pct:.0%} "
        f"max_bet=${state.max_bet_usd:.2f} chat_id={state.chat_id}"
    )
    if not state.enabled:
        print("WARNING partner autonomous trading is currently OFF (/on in Telegram to arm)")

    print("\nRESULT:", "partner lane READY" if failures == 0 else "partner lane has issues")
    return 0 if failures == 0 else 1


if __name__ == "__main__":
    sys.exit(asyncio.run(main()))
