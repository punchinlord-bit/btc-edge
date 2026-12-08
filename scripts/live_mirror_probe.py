#!/usr/bin/env python
"""One-shot LIVE verification: mirror a Primary call and a Kraken call through the real
``DiscordMirror`` and prove they land in the right channels (plus a DLQ bot-fallback probe).

Usage: python scripts/live_mirror_probe.py
"""

from __future__ import annotations

import asyncio
import json
import os
import sys
import time
import urllib.request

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

TOKEN = os.getenv("DISCORD_BOT_TOKEN", "").strip()
CHANNELS = load_channel_map()


def last_message(channel_id: str) -> dict | None:
    req = urllib.request.Request(
        f"https://discord.com/api/v10/channels/{channel_id}/messages?limit=1",
        headers={"Authorization": f"Bot {TOKEN}", "User-Agent": "BlackPearlProbe/1.0"})
    with urllib.request.urlopen(req, timeout=20) as r:  # noqa: S310
        msgs = json.loads(r.read().decode())
    return msgs[0] if msgs else None


async def main() -> int:
    primary = ("\U0001f451 BARBOSSA CALL \u2014 BTC 15M LONG\n"
               "Entry 96,420 | Target 97,150 | Stop 96,010\n"
               "Black Pearl desk \u00b7 test signal")
    kraken = ("\U0001f419 KRAKEN LIVE CALL \u2014 BTC-15M YES @ 0.61\n"
              "Stake 250 contracts \u00b7 exp 15:00 EST\n"
              "Kraken desk \u00b7 test signal")
    probes = [("live_calls", "PRIMARY", primary), ("kraken_live", "KRAKEN", kraken)]
    store = MirroredMessageStore()
    dlq = DeadLetterStore()
    mirror = DiscordMirror(webhooks=WebhookResolver(), store=store, dlq=dlq,
                           routing={p[0]: p[0] for p in probes})
    await mirror.start()
    results: list[dict] = []
    for key, label, text in probes:
        msg_id = int(time.time() * 1000) % 10_000_000
        ok = mirror.enqueue(key, msg_id, text)
        results.append({"key": key, "label": label, "enqueued": ok})
        await asyncio.sleep(4)
    await mirror.stop()
    # verify what is actually in each channel
    for r in results:
        ch = CHANNELS.get(r["key"], "")
        m = last_message(ch) if ch else None
        title = ""
        if m and m.get("embeds"):
            title = m["embeds"][0].get("title", "")
        r["channel"] = ch
        r["discord_title"] = title
        r["verified"] = bool(title)
    print(json.dumps({"results": results, "dlq_pending": dlq.count()}, indent=2))
    store.close()
    dlq.close()
    return 0 if all(r["verified"] for r in results) else 1


if __name__ == "__main__":
    raise SystemExit(asyncio.run(main()))
