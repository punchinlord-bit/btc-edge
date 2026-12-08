#!/usr/bin/env python
"""Operator CLI for the Black Pearl Discord cockpit — audit, hygiene, tier, DLQ.

Read-only by default. Every destructive action requires ``--confirm`` and is
additionally rate-limited by the shared :class:`DestructiveGuard` cooldown.

  python scripts/discord_ops.py audit                    # structure + tier + DLQ snapshot
  python scripts/discord_ops.py dlq                      # inspect the dead-letter queue
  python scripts/discord_ops.py dlq --replay --confirm    # ★ replay (writes)
  python scripts/discord_ops.py dlq --purge --confirm     # ★ purge (writes)
  python scripts/discord_ops.py prune --ttl-sec 604800 --confirm   # ★ stale-message prune
  python scripts/discord_ops.py tier --confirm            # ★ reconcile @everyone overwrites

Nothing here creates channels — the structure guard only reports drift.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import os
import sys
import urllib.error
import urllib.request
from pathlib import Path

from dotenv import load_dotenv

try:  # Windows consoles default to cp1252; emoji in output must not crash us
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")  # type: ignore[union-attr]
    sys.stderr.reconfigure(encoding="utf-8", errors="replace")  # type: ignore[union-attr]
except Exception:  # noqa: BLE001
    pass

REPO = Path(__file__).resolve().parents[1]
load_dotenv(REPO / ".env", override=True)
sys.path.insert(0, str(REPO / "src"))

from btc_edge.discord_guard import (  # noqa: E402
    ChannelStructureGuard,
    DestructiveGuard,
    MessageHygiene,
    TierGovernor,
)
from btc_edge.discord_mirror import (  # noqa: E402
    WEBHOOK_KEYS,
    DeadLetterStore,
    MirroredMessageStore,
    WebhookResolver,
)
from btc_edge.discord_ops import DLQAdmin  # noqa: E402
from btc_edge.discord_transport import USER_AGENT, DiscordTransport  # noqa: E402

API = "https://discord.com/api/v10"
TOKEN = os.getenv("DISCORD_BOT_TOKEN", "").strip()
GUILD = os.getenv("DISCORD_GUILD_ID", "").strip() or "1579198784179536097"
PRUNE_TTL_DEFAULT = 7 * 24 * 3600


def _req(method: str, path: str, body: dict | None = None) -> tuple[int, str]:
    data = json.dumps(body).encode() if body is not None else None
    req = urllib.request.Request(
        API + path, data=data, method=method,
        headers={"Authorization": f"Bot {TOKEN}", "User-Agent": USER_AGENT,
                 "Content-Type": "application/json"},
    )
    try:
        with urllib.request.urlopen(req, timeout=25) as r:  # noqa: S310
            return r.status, r.read().decode()
    except urllib.error.HTTPError as e:
        return e.code, e.read().decode()
    except Exception as exc:  # noqa: BLE001
        return -1, str(exc)


def fetch_channels() -> list[dict]:
    status, body = _req("GET", f"/guilds/{GUILD}/channels")
    if status != 200:
        print(f"[warn] channel fetch HTTP {status}")
        return []
    return json.loads(body)


def fetch_messages(channel_id: str, pages: int = 3) -> list[dict]:
    """Page back through a channel's recent history (bot needs Read Message History)."""
    out: list[dict] = []
    before = ""
    for _ in range(max(1, pages)):
        q = "?limit=100" + (f"&before={before}" if before else "")
        status, body = _req("GET", f"/channels/{channel_id}/messages{q}")
        if status != 200:
            break
        batch = json.loads(body)
        if not batch:
            break
        out.extend(batch)
        before = batch[-1]["id"]
        if len(batch) < 100:
            break
    return out


def emit(payload: dict) -> None:
    print(json.dumps(payload, indent=2, default=str))


# --------------------------------------------------------------------------- #
# Commands
# --------------------------------------------------------------------------- #
def cmd_audit(args: argparse.Namespace) -> int:
    channels = fetch_channels()
    structure = ChannelStructureGuard().audit(channels).as_dict()
    resolver = WebhookResolver()
    dlq = DeadLetterStore()
    tier_diff = TierGovernor(everyone_id=GUILD).diff(channels) if channels else []
    payload: dict = {
        "structure": structure,
        "tier_drift": len(tier_diff),
        "tier_widens": sum(1 for d in tier_diff if d.get("widens")),
        "tier_restores_visibility": sum(1 for d in tier_diff if d.get("restores_visibility")),
        "tier_preview": tier_diff if getattr(args, "full", False) else tier_diff[:5],
        "webhooks_configured": resolver.configured(),
        "webhook_keys": sorted(resolver._urls),
        "dlq": dlq.stats(),
    }
    emit(payload)
    dlq.close()
    return 0 if structure["ok"] else 1


async def cmd_verify(args: argparse.Namespace) -> int:
    """Single read-only end-to-end health check.

    Covers the channel-structure budget, tier drift, DLQ depth, webhook readiness
    (probing each configured webhook) and circuit-breaker state. Never writes.
    """
    channels = fetch_channels()
    structure = ChannelStructureGuard().audit(channels)
    tier_diff = TierGovernor(everyone_id=GUILD).diff(channels) if channels else []

    resolver = WebhookResolver()
    configured = dict(getattr(resolver, "_urls", {}))
    missing_keys = sorted(set(WEBHOOK_KEYS) - set(configured))

    transport = DiscordTransport()
    probes: dict[str, dict] = {}
    for key, url in sorted(configured.items()):
        alive, ch_id = await transport.probe_webhook(url)
        probes[key] = {"alive": alive, "channel_id": ch_id}
    dead = sorted(k for k, v in probes.items() if not v["alive"])

    dlq = DeadLetterStore()
    dlq_stats = dlq.stats()
    mirror = MirroredMessageStore()
    mirrored = mirror.count()

    checks: dict[str, dict] = {
        "channel_budget": {
            "ok": structure.ok,
            "total": structure.total,
            "budget": structure.budget,
            "orphans": len(structure.orphans),
            "misnamed": len(structure.misnamed),
            "unknown": len(structure.unknown),
            "missing": len(structure.missing),
        },
        "tier_drift": {
            "ok": not tier_diff,
            "count": len(tier_diff),
            "widens": sum(1 for d in tier_diff if d.get("widens")),
            "restores_visibility": sum(1 for d in tier_diff if d.get("restores_visibility")),
            "slugs": sorted({d.get("slug", "") for d in tier_diff}),
        },
        "dlq": {"ok": int(dlq_stats.get("total", 0)) == 0, **dlq_stats},
        "webhooks": {
            "ok": bool(configured) and not missing_keys,
            "configured": len(configured),
            "core_keys_expected": len(WEBHOOK_KEYS),
            "missing_keys": missing_keys,
        },
        "webhook_probes": {"ok": not dead, "dead": dead, "probed": len(probes)},
        "breaker": {
            "ok": not transport.breaker.snapshot()["open"],
            **transport.breaker.snapshot(),
        },
        "mirror": {"ok": True, "mirrored_records": mirrored},
    }
    ok = all(bool(c.get("ok")) for c in checks.values())
    result = {"ok": ok, "guild": GUILD, "checks": checks}

    if getattr(args, "json", False):
        print(json.dumps(result, indent=2, default=str))
    else:
        print(f"Discord verify — guild {GUILD}")
        print(f"  overall: {'PASS' if ok else 'FAIL'}")
        for name, c in checks.items():
            mark = "PASS" if c.get("ok") else "FAIL"
            detail = {k: v for k, v in c.items() if k != "ok"}
            print(f"  [{mark}] {name}: {json.dumps(detail, default=str)}")
    dlq.close()
    mirror.close()
    return 0 if ok else 1


async def cmd_dlq(args: argparse.Namespace) -> int:
    store = DeadLetterStore()
    admin = DLQAdmin(store)
    if args.replay:
        emit(await admin.replay(limit=args.limit, dry_run=not args.confirm,
                                confirm=args.confirm))
    elif args.purge:
        emit(admin.purge(dry_run=not args.confirm, confirm=args.confirm,
                         max_attempts=args.max_attempts))
    else:
        emit(admin.inspect(limit=args.limit))
    store.close()
    return 0


async def cmd_prune(args: argparse.Namespace) -> int:
    channels = fetch_channels()
    targets = [c["id"] for c in channels if int(c.get("type", -1)) == 0]
    hygiene = MessageHygiene(
        guard=DestructiveGuard(cooldown_sec=args.cooldown),
        bulk_delete=lambda cid, ids: _bulk(cid, ids),
        single_delete=lambda cid, mid: _single(cid, mid),
        sleep=asyncio.sleep,
    )
    plan = []
    for cid in targets:
        plan.extend(hygiene.plan(fetch_messages(cid, pages=args.pages), ttl_sec=args.ttl_sec,
                                 channel_id=cid))
    emit(await hygiene.execute(plan, dry_run=not args.confirm, confirm=args.confirm))
    return 0


async def cmd_tier(args: argparse.Namespace) -> int:
    channels = fetch_channels()
    gov = TierGovernor(everyone_id=GUILD, set_overwrites=lambda cid, rid, pay: _overwrite(cid, rid, pay))
    diff = gov.diff(channels)
    emit(await gov.apply(diff, dry_run=not args.confirm, confirm=args.confirm,
                         guard=DestructiveGuard(cooldown_sec=args.cooldown)))
    return 0


async def _bulk(channel_id: str, ids: list[str]) -> tuple[int, dict, str]:
    status, body = _req("POST", f"/channels/{channel_id}/messages/bulk-delete", {"messages": ids})
    if status not in (200, 204):
        raise RuntimeError(f"bulk-delete HTTP {status}: {body[:120]}")
    return status, {}, body


async def _single(channel_id: str, message_id: str) -> tuple[int, dict, str]:
    status, body = _req("DELETE", f"/channels/{channel_id}/messages/{message_id}")
    if status not in (200, 204):
        raise RuntimeError(f"delete HTTP {status}: {body[:120]}")
    return status, {}, body


async def _overwrite(channel_id: str, role_id: str, payload: dict) -> tuple[int, dict, str]:
    status, body = _req("PUT", f"/channels/{channel_id}/permissions/{role_id}", payload)
    if status not in (200, 204):
        raise RuntimeError(f"overwrite HTTP {status}: {body[:120]}")
    return status, {}, body


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__,
                                 formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = ap.add_subparsers(dest="cmd", required=True)

    a = sub.add_parser("audit", help="read-only structure/tier/webhook/DLQ snapshot")
    a.add_argument("--full", action="store_true", help="list every tier diff, not just 5")

    v = sub.add_parser("verify", help="single read-only end-to-end health check")
    v.add_argument("--json", action="store_true", help="machine-readable output")

    d = sub.add_parser("dlq", help="inspect / replay / purge the dead-letter queue")
    d.add_argument("--limit", type=int, default=50)
    d.add_argument("--replay", action="store_true")
    d.add_argument("--purge", action="store_true")
    d.add_argument("--max-attempts", type=int, default=None)
    d.add_argument("--confirm", action="store_true", help="★ actually write")

    p = sub.add_parser("prune", help="TTL-based stale-message pruning")
    p.add_argument("--ttl-sec", type=float, default=PRUNE_TTL_DEFAULT)
    p.add_argument("--pages", type=int, default=2)
    p.add_argument("--cooldown", type=float, default=300.0)
    p.add_argument("--confirm", action="store_true", help="★ actually delete")

    t = sub.add_parser("tier", help="reconcile @everyone permission overwrites")
    t.add_argument("--cooldown", type=float, default=300.0)
    t.add_argument("--confirm", action="store_true", help="★ actually write")

    args = ap.parse_args(argv)
    if not TOKEN and args.cmd in ("audit", "verify", "prune", "tier"):
        print("[warn] DISCORD_BOT_TOKEN is not set — live commands will fail closed")
    handlers = {"audit": cmd_audit, "verify": cmd_verify, "dlq": cmd_dlq,
                "prune": cmd_prune, "tier": cmd_tier}
    result = handlers[args.cmd](args)
    if asyncio.iscoroutine(result):
        result = asyncio.run(result)
    return int(result or 0)


if __name__ == "__main__":
    raise SystemExit(main())

