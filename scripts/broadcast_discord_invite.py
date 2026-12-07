#!/usr/bin/env python
"""Broadcast the permanent Discord invite to our OWN configured Telegram chats.

Safe member migration: targets ONLY the Telegram chat IDs already in ``.env``
(``TELEGRAM_CHAT_ID`` = public group, ``TELEGRAM_ADMIN_ID`` = private admin DM,
plus ``PARTNER_TELEGRAM_CHAT_ID`` if set). No scraping, no mass-DM, no invite
spam — just a formatted announcement to the rooms we already own.

Usage:
    python scripts/broadcast_discord_invite.py <invite_url> [--dry-run]
"""

from __future__ import annotations

import argparse
import asyncio
import os
import sys
from pathlib import Path

import httpx

ENV_PATH = Path(__file__).resolve().parent.parent / ".env"


def _env(name: str) -> str:
    val = os.getenv(name, "").strip()
    if val:
        return val
    if ENV_PATH.exists():
        for line in ENV_PATH.read_text(encoding="utf-8").splitlines():
            line = line.strip()
            if line.startswith("#") or "=" not in line:
                continue
            k, v = line.split("=", 1)
            if k.strip() == name:
                return v.strip().strip('"').strip("'")
    return ""


def announcement(invite_url: str) -> str:
    return (
        "🏴‍☠️ <b>The Black Pearl has sailed to Discord!</b>\n\n"
        "Same calls, ledgers, and live trading room — now with a proper pirate-ship "
        "server. Board the ship and verify as a <b>Deckhand</b>, then climb to the "
        "Crow's Nest and the Captain's Quarters.\n\n"
        f"🔗 <a href=\"{invite_url}\">Board the ship here</a>"
    )


async def send_telegram(token: str, chat_id: str, text: str) -> tuple[int, str]:
    url = f"https://api.telegram.org/bot{token}/sendMessage"
    async with httpx.AsyncClient(timeout=15.0) as cli:
        resp = await cli.post(
            url, json={"chat_id": chat_id, "text": text, "parse_mode": "HTML"}
        )
        return resp.status_code, resp.text


async def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("invite_url", help="the permanent Discord invite URL")
    parser.add_argument("--dry-run", action="store_true", help="print without sending")
    args = parser.parse_args()

    token = _env("TELEGRAM_BOT_TOKEN")
    if not token:
        print("ERROR: TELEGRAM_BOT_TOKEN not set", file=sys.stderr)
        return 2

    targets: list[tuple[str, str]] = []
    for key, label in (
        ("TELEGRAM_CHAT_ID", "public group"),
        ("TELEGRAM_ADMIN_ID", "admin DM"),
        ("PARTNER_TELEGRAM_CHAT_ID", "partner DM"),
    ):
        cid = _env(key)
        if cid:
            targets.append((cid, label))

    if not targets:
        print(
            "ERROR: no configured Telegram chat IDs (TELEGRAM_CHAT_ID / TELEGRAM_ADMIN_ID)",
            file=sys.stderr,
        )
        return 3

    text = announcement(args.invite_url)
    for chat_id, label in targets:
        if args.dry_run:
            print(f"[dry-run] would send to {label} ({chat_id}):\n{text}\n")
            continue
        status, body = await send_telegram(token, chat_id, text)
        ok = status < 400
        print(f"sent to {label} ({chat_id}): HTTP {status} {'OK' if ok else body[:160]}")
    print("\nBroadcast complete.")
    return 0


if __name__ == "__main__":
    sys.exit(asyncio.run(main()))
