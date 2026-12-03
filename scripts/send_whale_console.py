"""Send the Personal Whale Control Center to Telegram right now.

Runs the same startup onboarding the live engine runs on boot, but as a one-shot
command so an operator can (re)deliver the console without restarting the engine:

    python scripts/send_whale_console.py             # Admin DM + Partner DM + claim card
    python scripts/send_whale_console.py --no-card   # DMs only (skip the group card)
    python scripts/send_whale_console.py --admin-only

What it does, in order:

1. Seeds ``data/wallet_configs.db`` (WAL) with the ADMIN + PARTNER rows so the
   locked-bankroll math is armed before anything renders.
2. Calls Telegram ``setMyCommands`` so the ``[ / ]`` menu lists every command.
3. Pushes the full HTML dashboard + instruction guide to the Admin DM
   (``TELEGRAM_ADMIN_ID``, default ``8462870321``).
4. Pushes the same to the Partner DM when their numeric id is already stored in
   ``wallet_configs`` or ``PARTNER_TELEGRAM_ID`` / ``PARTNER_CHAT_ID``.
5. Posts the ``?start=whale_setup`` deep-link claim card to ``-1004487238478`` so an
   uncaptured Partner can claim their console in one tap.

Exit code is 0 when at least the Admin DM succeeded (the onboarding is not a
failure just because the Partner has not messaged the bot yet).
"""

from __future__ import annotations

import argparse
import asyncio
import sys
from pathlib import Path

PROJECT_ROOT = Path(__file__).resolve().parent.parent
if str(PROJECT_ROOT / "src") not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT / "src"))

from dotenv import load_dotenv

load_dotenv(PROJECT_ROOT / ".env")


async def _run(args: argparse.Namespace) -> int:
    from btc_edge.kings_picks import personal_dm_console as console
    from btc_edge.kings_picks.wallet_store import ensure_wallet_configs

    seeded = ensure_wallet_configs()
    for cfg in seeded:
        print(f"wallet row: {cfg.summary()}")

    print(f"registering bot commands: {await console.set_my_commands()}")

    if args.admin_only:
        ok = await console.onboard_account("ADMIN", username="admin")
        print(f"ADMIN DM delivered: {ok}")
        return 0 if ok else 1

    report = await console.startup_onboard(post_card=not args.no_card)
    print("--- onboarding report ---")
    for key in ("commands", "admin", "partner", "card", "partner_id", "deep_link"):
        print(f"  {key}: {report.get(key)}")
    if report.get("partner_id") is None:
        print(
            "  note: Partner numeric id not captured yet — the claim card in the group "
            "carries the deep link so they can claim their console in one tap."
        )
    return 0 if report.get("admin") else 1


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--no-card",
        action="store_true",
        help="Skip posting the deep-link claim card to the whale group.",
    )
    parser.add_argument(
        "--admin-only",
        action="store_true",
        help="Only deliver the Admin DM console (no Partner DM, no group card).",
    )
    args = parser.parse_args()
    return asyncio.run(_run(args))


if __name__ == "__main__":
    sys.exit(main())
