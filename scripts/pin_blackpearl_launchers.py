"""CLI: send + pin the Black Pearl Mini App launcher in both main server topics.

Run:  python scripts/pin_blackpearl_launchers.py
"""

from __future__ import annotations

import asyncio
import json
import sys
from pathlib import Path

# Ensure the local .env is loaded and ``src`` is importable when run directly.
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))
from dotenv import load_dotenv  # noqa: E402

load_dotenv(Path(__file__).resolve().parents[1] / ".env")

from btc_edge.kings_picks.blackpearl_launcher import (  # noqa: E402
    GROUP_CHAT_ID,
    TOPIC_THREAD_IDS,
    pin_blackpearl_launchers,
)


async def _main() -> int:
    print(f"Posting + pinning launcher to {GROUP_CHAT_ID} topics {TOPIC_THREAD_IDS} …")
    results = await pin_blackpearl_launchers()
    print(json.dumps(results, indent=2, default=str))
    ok = all(r["sent"] and r["pinned"] for r in results)
    print("ALL OK" if ok else "SOME FAILED")
    return 0 if ok else 1


if __name__ == "__main__":
    raise SystemExit(asyncio.run(_main()))
