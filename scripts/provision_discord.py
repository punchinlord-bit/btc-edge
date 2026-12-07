#!/usr/bin/env python
"""Idempotent provisioner for the Black Pearl Discord guild (15M BTC re-theme).

Reads ``discord_blueprint.json`` and provisions Guild ``DISCORD_GUILD_ID`` via the
Discord REST API v10 (``httpx``). Handles ``server_name`` updates, ``prune_channels``
removal, roles with hex colors, read-only channel overrides, and webhook creation
persisted to SQLite ``discord_webhooks`` AND ``.env``.

Usage: python scripts/provision_discord.py [--guild-id ID] [--dry-run]
"""

from __future__ import annotations

import argparse
import asyncio
import json
import os
import sqlite3
import sys
import time
from pathlib import Path
from typing import Any

import httpx

API_BASE = "https://discord.com/api/v10"

# Discord permission bitflags.
PERM_BITS: dict[str, int] = {
    "CREATE_INSTANT_INVITE": 1 << 0,
    "KICK_MEMBERS": 1 << 1,
    "BAN_MEMBERS": 1 << 2,
    "ADMINISTRATOR": 1 << 3,
    "MANAGE_CHANNELS": 1 << 4,
    "MANAGE_GUILD": 1 << 5,
    "VIEW_AUDIT_LOG": 1 << 7,
    "VIEW_CHANNEL": 1 << 10,
    "SEND_MESSAGES": 1 << 11,
    "MANAGE_MESSAGES": 1 << 13,
    "READ_MESSAGE_HISTORY": 1 << 16,
    "CONNECT": 1 << 20,
    "SPEAK": 1 << 21,
    "MUTE_MEMBERS": 1 << 22,
    "DEAFEN_MEMBERS": 1 << 23,
    "MOVE_MEMBERS": 1 << 24,
    "MANAGE_ROLES": 1 << 28,
    "MANAGE_WEBHOOKS": 1 << 29,
}

# Friendly role permission name -> bitmask.
ROLE_PERMISSIONS: dict[str, int] = {
    "administrator": PERM_BITS["ADMINISTRATOR"],
    "manage_messages": (
        PERM_BITS["MANAGE_CHANNELS"]
        | PERM_BITS["MANAGE_MESSAGES"]
        | PERM_BITS["KICK_MEMBERS"]
        | PERM_BITS["BAN_MEMBERS"]
        | PERM_BITS["MANAGE_ROLES"]
        | PERM_BITS["MANAGE_WEBHOOKS"]
        | PERM_BITS["VIEW_AUDIT_LOG"]
        | PERM_BITS["MUTE_MEMBERS"]
        | PERM_BITS["DEAFEN_MEMBERS"]
        | PERM_BITS["MOVE_MEMBERS"]
    ),
    "default": 0,
}

ROOT = Path(__file__).resolve().parent.parent
BLUEPRINT_PATH = ROOT / "discord_blueprint.json"
ENV_PATH = ROOT / ".env"
WEBHOOK_DB_PATH = "data/discord_webhooks.db"


def resolve_color(value: Any) -> int:
    """Coerce ``"0xD4AF37"`` / ``13900471`` / ``"#D4AF37"`` to an int color."""
    if isinstance(value, int):
        return value
    s = str(value or "0").strip()
    if s.startswith("#"):
        s = s[1:]
    try:
        return int(s, 16)
    except ValueError:
        return 0


def resolve_role_permissions(name: Any) -> int:
    key = str(name or "default").strip().lower()
    return ROLE_PERMISSIONS.get(key, 0)


def slugify(name: str) -> str:
    return "".join(c if c.isalnum() else "_" for c in name.upper()).strip("_")


def load_env() -> tuple[str, str]:
    token = os.getenv("DISCORD_BOT_TOKEN", "").strip()
    guild = os.getenv("DISCORD_GUILD_ID", "").strip()
    if token and guild:
        return token, guild
    if ENV_PATH.exists():
        for line in ENV_PATH.read_text(encoding="utf-8").splitlines():
            line = line.strip()
            if line.startswith("#") or "=" not in line:
                continue
            k, v = line.split("=", 1)
            k = k.strip()
            v = v.strip().strip('"').strip("'")
            if k == "DISCORD_BOT_TOKEN" and not token:
                token = v
            elif k == "DISCORD_GUILD_ID" and not guild:
                guild = v
    return token, guild


def upsert_env(key: str, value: str) -> None:
    """Upsert ``KEY=value`` into ``.env`` without clobbering unrelated keys."""
    lines = ENV_PATH.read_text(encoding="utf-8").splitlines() if ENV_PATH.exists() else []
    seen = False
    out: list[str] = []
    for line in lines:
        stripped = line.strip()
        if stripped.startswith("#") or "=" not in stripped:
            out.append(line)
            continue
        k, _v = stripped.split("=", 1)
        if k.strip() == key:
            out.append(f"{key}={value}")
            seen = True
        else:
            out.append(line)
    if not seen:
        out.append(f"{key}={value}")
    ENV_PATH.write_text("\n".join(out) + "\n", encoding="utf-8")


class WebhookStore:
    """SQLite persistence for generated webhook URLs (``discord_webhooks``)."""

    def __init__(self, path: str = WEBHOOK_DB_PATH) -> None:
        Path(path).parent.mkdir(parents=True, exist_ok=True)
        self._conn = sqlite3.connect(path)
        self._conn.row_factory = sqlite3.Row
        self._conn.execute(
            "CREATE TABLE IF NOT EXISTS discord_webhooks ("
            "key TEXT PRIMARY KEY, url TEXT NOT NULL, channel_id TEXT NOT NULL, "
            "channel_name TEXT NOT NULL, created_at REAL NOT NULL)"
        )
        self._conn.commit()

    def upsert(self, key: str, url: str, channel_id: str, channel_name: str) -> None:
        self._conn.execute(
            "INSERT INTO discord_webhooks (key, url, channel_id, channel_name, created_at) "
            "VALUES (?,?,?,?,?) "
            "ON CONFLICT(key) DO UPDATE SET url=excluded.url, "
            "channel_id=excluded.channel_id, channel_name=excluded.channel_name, "
            "created_at=excluded.created_at",
            (key, url, channel_id, channel_name, time.time()),
        )
        self._conn.commit()

    def all(self) -> dict[str, str]:
        rows = self._conn.execute("SELECT key, url FROM discord_webhooks").fetchall()
        return {r["key"]: r["url"] for r in rows}

    def close(self) -> None:
        self._conn.close()


class DiscordAPI:
    def __init__(self, token: str, guild_id: str, dry_run: bool = False) -> None:
        self._headers = {"Authorization": f"Bot {token}", "Content-Type": "application/json"}
        self.guild_id = guild_id
        self.dry_run = dry_run

    async def _req(
        self, method: str, path: str, *, json_body: dict[str, Any] | None = None
    ) -> dict[str, Any] | None:
        if self.dry_run and method != "GET":
            print(f"[dry-run] {method} {path}")
            return None
        async with httpx.AsyncClient(timeout=15.0) as cli:
            resp = await cli.request(method, f"{API_BASE}{path}", headers=self._headers, json=json_body)
        if resp.status_code == 429:
            retry = float(resp.headers.get("retry-after", "2"))
            await asyncio.sleep(retry)
            async with httpx.AsyncClient(timeout=15.0) as cli:
                resp = await cli.request(method, f"{API_BASE}{path}", headers=self._headers, json=json_body)
        if resp.status_code >= 400:
            print(f"[warn] {method} {path} -> {resp.status_code}: {resp.text[:200]}")
            return None
        return resp.json() if resp.content else {}

    async def update_guild(self, body: dict[str, Any]) -> dict[str, Any] | None:
        return await self._req("PATCH", f"/guilds/{self.guild_id}", json_body=body)

    async def list_roles(self) -> list[dict[str, Any]]:
        data = await self._req("GET", f"/guilds/{self.guild_id}/roles")
        return data if isinstance(data, list) else []

    async def create_role(self, body: dict[str, Any]) -> dict[str, Any] | None:
        return await self._req("POST", f"/guilds/{self.guild_id}/roles", json_body=body)

    async def update_role(self, role_id: str, body: dict[str, Any]) -> dict[str, Any] | None:
        return await self._req("PATCH", f"/guilds/{self.guild_id}/roles/{role_id}", json_body=body)

    async def list_channels(self) -> list[dict[str, Any]]:
        data = await self._req("GET", f"/guilds/{self.guild_id}/channels")
        return data if isinstance(data, list) else []

    async def create_channel(self, body: dict[str, Any]) -> dict[str, Any] | None:
        return await self._req("POST", f"/guilds/{self.guild_id}/channels", json_body=body)

    async def update_channel(self, channel_id: str, body: dict[str, Any]) -> dict[str, Any] | None:
        return await self._req("PATCH", f"/channels/{channel_id}", json_body=body)

    async def delete_channel(self, channel_id: str) -> None:
        await self._req("DELETE", f"/channels/{channel_id}")

    async def set_permission(self, channel_id: str, overwrite_id: str, allow: int, deny: int) -> None:
        await self._req(
            "PUT",
            f"/channels/{channel_id}/permissions/{overwrite_id}",
            json_body={"type": 0, "allow": str(allow), "deny": str(deny)},
        )

    async def list_webhooks(self, channel_id: str) -> list[dict[str, Any]]:
        data = await self._req("GET", f"/channels/{channel_id}/webhooks")
        return data if isinstance(data, list) else []

    async def create_webhook(self, channel_id: str, name: str) -> dict[str, Any] | None:
        return await self._req("POST", f"/channels/{channel_id}/webhooks", json_body={"name": name})



async def prune(api: DiscordAPI, blueprint: dict[str, Any]) -> int:
    """Delete channels matching ``prune_channels`` + legacy empty categories."""
    terms = [str(p).lower() for p in blueprint.get("prune_channels", [])]
    channels = await api.list_channels()
    removed = 0
    for ch in channels:
        name = (ch.get("name") or "").lower()
        if ch.get("type") == 0 and any(t and t in name for t in terms):
            print(f"pruned channel #{ch.get('name')} ({ch['id']})")
            await api.delete_channel(ch["id"])
            removed += 1

    channels = await api.list_channels()
    parent_ids = {c.get("parent_id") for c in channels if c.get("parent_id")}
    for cat in channels:
        if cat.get("type") == 4 and cat["id"] not in parent_ids:
            print(f"pruned empty category {cat.get('name')} ({cat['id']})")
            await api.delete_channel(cat["id"])
            removed += 1
    return removed


async def provision(
    api: DiscordAPI, blueprint: dict[str, Any], webhooks: WebhookStore
) -> dict[str, str]:
    env_updates: dict[str, str] = {}

    server_name = blueprint.get("server_name")
    if server_name:
        await api.update_guild({"name": server_name})
        print(f"server name -> {server_name}")

    existing_roles = {r.get("name"): r for r in await api.list_roles()}
    role_ids: dict[str, str] = {}
    for spec in blueprint.get("roles", []):
        name = spec["name"]
        body = {
            "name": name,
            "color": resolve_color(spec.get("color", "0")),
            "hoist": bool(spec.get("hoist", False)),
            "permissions": str(resolve_role_permissions(spec.get("permissions"))),
        }
        if name in existing_roles:
            rid = existing_roles[name]["id"]
            await api.update_role(rid, body)
            print(f"updated role {name} ({rid})")
        else:
            created = await api.create_role(body)
            rid = (created or {}).get("id", "")
            print(f"created role {name} ({rid})")
        role_ids[name] = rid

    existing_channels = await api.list_channels()
    by_name = {c.get("name"): c for c in existing_channels}
    everyone_id = api.guild_id

    for cat in blueprint.get("categories", []):
        cat_name = cat["name"]
        cat_channel = by_name.get(cat_name)
        if cat_channel and cat_channel.get("type") == 4:
            cat_id = cat_channel["id"]
            await api.update_channel(cat_id, {"name": cat_name})
            print(f"updated category {cat_name} ({cat_id})")
        else:
            created = await api.create_channel({"name": cat_name, "type": 4})
            cat_id = (created or {}).get("id", "")
            print(f"created category {cat_name} ({cat_id})")

        for ch in cat.get("channels", []):
            ch_name = ch["name"]
            ch_body = {"name": ch_name, "type": 0, "parent_id": cat_id}
            if ch.get("topic"):
                ch_body["topic"] = ch["topic"]
            ch_channel = by_name.get(ch_name)
            if ch_channel:
                ch_id = ch_channel["id"]
                await api.update_channel(
                    ch_id, {"name": ch_name, "topic": ch.get("topic", ""), "parent_id": cat_id}
                )
                print(f"updated channel #{ch_name} ({ch_id})")
            else:
                created = await api.create_channel(ch_body)
                ch_id = (created or {}).get("id", "")
                print(f"created channel #{ch_name} ({ch_id})")

            if ch_id:
                if ch.get("read_only"):
                    await api.set_permission(
                        ch_id, everyone_id,
                        PERM_BITS["VIEW_CHANNEL"] | PERM_BITS["READ_MESSAGE_HISTORY"],
                        PERM_BITS["SEND_MESSAGES"],
                    )
                else:
                    await api.set_permission(
                        ch_id, everyone_id,
                        PERM_BITS["VIEW_CHANNEL"] | PERM_BITS["READ_MESSAGE_HISTORY"]
                        | PERM_BITS["SEND_MESSAGES"],
                        0,
                    )
                for role_name in ("🏴‍☠️ Captain", "🧭 Quartermaster"):
                    rid = role_ids.get(role_name)
                    if rid:
                        await api.set_permission(ch_id, rid, PERM_BITS["SEND_MESSAGES"], 0)

            webhook_key = ch.get("webhook")
            if webhook_key and ch_id:
                webhook_name = f"Black Pearl {slugify(ch_name)}"
                hooks = await api.list_webhooks(ch_id)
                hook = next((h for h in hooks if h.get("name") == webhook_name), None)
                if hook is None:
                    hook = await api.create_webhook(ch_id, webhook_name)
                if hook and hook.get("token") and hook.get("id"):
                    url = f"https://discord.com/api/webhooks/{hook['id']}/{hook['token']}"
                    webhooks.upsert(webhook_key, url, ch_id, ch_name)
                    env_key = f"DISCORD_WEBHOOK_{slugify(webhook_key)}"
                    env_updates[env_key] = url
                    print(f"webhook {webhook_key} -> {hook['id']}/<redacted>")

            if ch_id:
                env_updates[f"DISCORD_CHANNEL_{slugify(ch_name)}"] = ch_id

    return env_updates



async def main() -> int:
    for stream in (sys.stdout, sys.stderr):
        if hasattr(stream, "reconfigure"):
            stream.reconfigure(encoding="utf-8", errors="replace")

    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--guild-id", default="", help="override DISCORD_GUILD_ID")
    parser.add_argument("--dry-run", action="store_true", help="preview without mutating")
    args = parser.parse_args()

    if not BLUEPRINT_PATH.exists():
        print(f"ERROR: blueprint not found: {BLUEPRINT_PATH}", file=sys.stderr)
        return 2
    blueprint = json.loads(BLUEPRINT_PATH.read_text(encoding="utf-8"))

    token, guild = load_env()
    if args.guild_id:
        guild = args.guild_id
    if not token:
        print("ERROR: DISCORD_BOT_TOKEN not set (check .env)", file=sys.stderr)
        return 3
    if not guild:
        print("ERROR: DISCORD_GUILD_ID not set (check .env)", file=sys.stderr)
        return 4

    api = DiscordAPI(token, guild, dry_run=args.dry_run)
    webhooks = WebhookStore()

    print("=== pruning legacy channels ===")
    removed = await prune(api, blueprint)
    print(f"pruned {removed} channel(s)/category(ies)")

    print("=== provisioning roles/categories/channels/webhooks ===")
    env_updates = await provision(api, blueprint, webhooks)
    webhooks.close()

    if not args.dry_run:
        for key, value in env_updates.items():
            upsert_env(key, value)
        print(f"\nWrote {len(env_updates)} keys back into {ENV_PATH}")
    else:
        print("\n[dry-run] would write:")
        for key in env_updates:
            print(f"  {key}=<redacted>")
    print("\nProvisioning complete.")
    return 0


if __name__ == "__main__":
    sys.exit(asyncio.run(main()))

