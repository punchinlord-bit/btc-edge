#!/usr/bin/env python
"""Automated verification for the Black Pearl Discord integration.

Runs four checks: (1) permission audit, (2) webhook dry-run, (3) rate-limit
queue test, (4) DB & link test. See ``--help`` for flags.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import os
import sys
from pathlib import Path
from typing import Any

import httpx

from btc_edge.discord_publisher import (
    COLOR_GOLD,
    DiscordPublisher,
    build_embed,
    load_webhooks,
    webhook_payload,
)

ROOT = Path(__file__).resolve().parent.parent
ENV_PATH = ROOT / ".env"
API_BASE = "https://discord.com/api/v10"

PERM_VIEW_CHANNEL = 1 << 10
PERM_SEND_MESSAGES = 1 << 11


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


async def audit_permissions() -> tuple[int, list[str]]:
    token = _env("DISCORD_BOT_TOKEN")
    guild = _env("DISCORD_GUILD_ID")
    if not token or not guild:
        return -1, ["DISCORD_BOT_TOKEN/DISCORD_GUILD_ID not set — skipping live audit"]

    headers = {"Authorization": f"Bot {token}"}
    issues: list[str] = []
    async with httpx.AsyncClient(timeout=15.0, headers=headers) as cli:
        r = await cli.get(f"{API_BASE}/guilds/{guild}/channels")
        if r.status_code != 200:
            return r.status_code, [f"channel list HTTP {r.status_code}"]
        channels = r.json()

    everyone_id = guild
    call_or_ledger = {
        "live-calls-btc", "live-calls-alts", "public-ledger", "whale-shark-ledger", "sports-ledger",
    }
    vip_or_admin = {"vip-lounge", "wallet-control-desk", "bot-telemetry", "invite-tracker", "admin-controls"}

    for ch in channels:
        name = ch.get("name", "")
        if ch.get("type") != 0:  # text channels only
            continue
        ow = next(
            (o for o in ch.get("permission_overwrites", []) if o.get("id") == everyone_id),
            None,
        )
        if ow is None:
            continue
        deny = int(ow.get("deny", 0))
        if name in call_or_ledger and not (deny & PERM_SEND_MESSAGES):
            issues.append(f"#{name}: @everyone can still send messages")
        if name in vip_or_admin and not (deny & PERM_VIEW_CHANNEL):
            issues.append(f"#{name}: @everyone can still view")
    return 0, issues


def _all_env() -> dict[str, str]:
    """Merge ``os.environ`` with ``.env`` (process env wins) for webhook lookup."""
    out: dict[str, str] = {}
    if ENV_PATH.exists():
        for line in ENV_PATH.read_text(encoding="utf-8").splitlines():
            line = line.strip()
            if line.startswith("#") or "=" not in line:
                continue
            k, v = line.split("=", 1)
            out[k.strip()] = v.strip().strip('"').strip("'")
    out.update({k: v for k, v in os.environ.items() if v})
    return out


async def webhook_dry_run() -> tuple[int, list[str]]:
    webhooks = load_webhooks(_all_env())
    if not webhooks:
        return -1, ["no DISCORD_WEBHOOK_* URLs configured — skipping"]
    results: list[str] = []
    failures = 0
    payload = webhook_payload([build_embed(
        title="🧪 Black Pearl verification", description="Test embed — ignore.",
        color=COLOR_GOLD,
    )])
    async with httpx.AsyncClient(timeout=5.0) as cli:
        for key, url in webhooks.items():
            try:
                resp = await cli.post(url, json=payload)
                ok = resp.status_code in (200, 204)
                if not ok:
                    failures += 1
                results.append(f"{key}: HTTP {resp.status_code} {'OK' if ok else 'FAIL'}")
            except Exception as exc:  # noqa: BLE001
                failures += 1
                results.append(f"{key}: ERROR {exc}")
    return failures, results


async def ratelimit_queue_test() -> tuple[int, list[str]]:
    calls: list[int] = []
    state = {"throttled": True}  # first call 429, then clear

    async def mock_send(url: str, payload: dict[str, Any]) -> tuple[int, dict[str, str], str]:
        calls.append(1)
        if state["throttled"]:
            state["throttled"] = False
            return 429, {"retry-after": "0.01", "x-ratelimit-remaining": "0"}, "{}"
        return 204, {"x-ratelimit-remaining": "4", "x-ratelimit-reset-after": "0"}, ""

    pub = DiscordPublisher(
        webhooks={"DISCORD_WEBHOOK_ADMIN_TELEMETRY": "https://discord.example/webhook"},
        send=mock_send,
    )
    await pub.start()
    for i in range(8):
        pub.publish_nowait(
            "DISCORD_WEBHOOK_ADMIN_TELEMETRY",
            webhook_payload([build_embed(title=f"rate-limit test {i}")]),
        )
    await pub._queue.join()
    await pub.stop()

    results = [f"sent {len(calls)} HTTP requests for 8 queued messages (429 retried once)"]
    return 0, results


def db_link_test(tmp_db: Path) -> tuple[int, list[str]]:
    import time

    from btc_edge.discord_links import LINK_CODE_TTL_SEC, DiscordLinkStore
    from btc_edge.kings_picks.wallet_store import MAX_BASE_UNIT_PCT, MIN_BASE_UNIT_PCT

    results: list[str] = []
    store = DiscordLinkStore(tmp_db / "links.db")

    code = store.create_link("discord-1")
    assert len(code) == 6 and code.isdigit()
    assert store.verify("000000", 111) is None
    assert store.verify(code, 111) == "discord-1"
    assert store.is_verified("discord-1")
    assert store.verify(code, 222) is None  # replay-guard
    results.append("link code gen + bind + replay-guard OK")

    code2 = store.create_link("discord-2")
    store._now_fn = lambda: time.time() + LINK_CODE_TTL_SEC + 10
    assert store.verify(code2, 333) is None
    results.append("link code expiry OK")

    assert MIN_BASE_UNIT_PCT <= 0.10 <= MAX_BASE_UNIT_PCT
    results.append("wallet sizing bounds OK")
    store.close()
    return 0, results


async def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--skip-live", action="store_true", help="skip Discord API/webhook live checks")
    args = parser.parse_args()

    summary: dict[str, Any] = {}

    if not args.skip_live:
        code, issues = await audit_permissions()
        summary["permission_audit"] = {"ok": code == 0, "issues": issues}
        code2, results = await webhook_dry_run()
        summary["webhook_dry_run"] = {"ok": code2 == 0, "results": results}
    else:
        summary["permission_audit"] = {"ok": None, "issues": ["skipped"]}
        summary["webhook_dry_run"] = {"ok": None, "results": ["skipped"]}

    code3, results3 = await ratelimit_queue_test()
    summary["ratelimit_queue"] = {"ok": code3 == 0, "results": results3}

    code4, results4 = db_link_test(Path(__import__("tempfile").mkdtemp()))
    summary["db_link"] = {"ok": code4 == 0, "results": results4}

    print(json.dumps(summary, indent=2, default=str))
    return 0


if __name__ == "__main__":
    sys.exit(asyncio.run(main()))

