#!/usr/bin/env python
"""Prove the mirror's dead-webhook -> bot-token fallback (no live call is ever dropped).

Points ``live_calls`` at a deliberately bogus webhook and asserts the message still
arrives in the real channel via ``POST /channels/{id}/messages``.

Usage: python scripts/live_fallback_probe.py
"""

from __future__ import annotations

import asyncio
import json
import os
import sys
import time

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from dotenv import load_dotenv  # noqa: E402

load_dotenv(override=True)

from src.btc_edge.discord_mirror import (  # noqa: E402
    DeadLetterStore,
    DiscordMirror,
    MirroredMessageStore,
    WebhookResolver,
    load_channel_map,
)

CHANNELS = load_channel_map()


async def main() -> int:
    resolver = WebhookResolver()
    resolver._urls = {"live_calls": "https://discord.com/api/webhooks/1/deadbeef"}  # dead on purpose
    store = MirroredMessageStore()
    dlq = DeadLetterStore()
    mirror = DiscordMirror(webhooks=resolver, store=store, dlq=dlq,
                           routing={"fallback_test": "live_calls"},
                           channels={"live_calls": CHANNELS["live_calls"]})
    await mirror.start()
    ok = mirror.enqueue("fallback_test", int(time.time()) % 10_000_000,
                        "\U0001f451 FALLBACK PROBE \u2014 dead webhook, bot sender should deliver this.")
    await asyncio.sleep(6)
    await mirror.stop()
    pending = dlq.count()
    out = {"enqueued": ok, "dlq_pending": pending, "channel": CHANNELS["live_calls"]}
    print(json.dumps(out, indent=2))
    store.close()
    dlq.close()
    return 0 if ok and pending == 0 else 1


if __name__ == "__main__":
    raise SystemExit(asyncio.run(main()))
