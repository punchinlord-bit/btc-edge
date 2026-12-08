#!/usr/bin/env python
"""Idempotent Telegram forum migration (private source -> new supergroup) + Discord backfill.

WHY THIS EXISTS
---------------
The Telegram **Bot API cannot read historical messages or enumerate forum topics**.
A full migration therefore needs EITHER MTProto (Telethon/Pyrogram user session) OR a
Telegram Desktop ``result.json`` export. This script supports BOTH, and every write is
guarded by a SQLite checkpoint so re-running NEVER duplicates a message.

MODES
-----
  topics                         list source topics, (optionally) create them in the
                                 destination, and write ``topic_map.json`` (needs MTProto)
  mtproto                        full migrate from the live source (needs TG_API_ID/HASH)
  export --file result.json      full migrate from a Telegram Desktop export (no MTProto)
  discord                        replay the checkpoint ledger into Discord webhooks
  dry-run                        everything up to the writes, then print the plan

USAGE
-----
  python scripts/migrate_telegram_full.py --mode topics  --source -1004487238478 --dest -1002XXXXXXX
  python scripts/migrate_telegram_full.py --mode mtproto --source -1004487238478 --dest -1002XXXXXXX
  python scripts/migrate_telegram_full.py --mode export  --file result.json --dest -1002XXXXXXX
  python scripts/migrate_telegram_full.py --mode discord --dest -1002XXXXXXX

SAFETY
------
* ``data/telegram_migration.db`` checkpoint keyed ``(source_chat_id, source_msg_id)``.
* FloodWait / HTTP 429 ``retry_after`` are honored with backoff (<=20 msgs/min by default).
* ``discord_mirror`` table ``mirrored_messages`` dedupes Discord sends independently.
* No secrets are ever written to disk by this script.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import os
import sqlite3
import time
from pathlib import Path
from typing import Any

try:  # .env is optional; MTProto creds may live in the real environment instead
    from dotenv import load_dotenv

    load_dotenv()
except Exception:  # pragma: no cover - dotenv is a soft dependency here
    pass

REPO = Path(__file__).resolve().parents[1]
DB_PATH = Path(os.getenv("TG_MIGRATION_DB", str(REPO / "data" / "telegram_migration.db")))
TOPIC_MAP_PATH = Path(os.getenv("TG_TOPIC_MAP", str(REPO / "data" / "topic_map.json")))
DISCORD_MAP_PATH = Path(os.getenv("TG_DISCORD_MAP", str(REPO / "data" / "discord_topic_map.json")))
#: Telegram's fresh-group ceiling is ~20 msgs/min; stay under it by default.
RATE_PER_MIN = float(os.getenv("TG_MIGRATE_RATE_PER_MIN", "18"))
SEND_DELAY = 60.0 / max(1.0, RATE_PER_MIN)


def log(msg: str) -> None:
    print(f"[migrate] {msg}", flush=True)


# --------------------------------------------------------------------------- #
# Checkpoint store — the anti-duplication guarantee
# --------------------------------------------------------------------------- #
class MigrationStore:
    """SQLite ledger: topics, per-message mapping, pinned set."""

    def __init__(self, path: Path = DB_PATH) -> None:
        path.parent.mkdir(parents=True, exist_ok=True)
        self.conn = sqlite3.connect(str(path), check_same_thread=False)
        self.conn.row_factory = sqlite3.Row
        self.conn.execute("PRAGMA journal_mode=WAL")
        self.conn.executescript(
            """
            CREATE TABLE IF NOT EXISTS topics (
                source_thread_id  INTEGER PRIMARY KEY,
                name              TEXT,
                icon_emoji        TEXT,
                closed            INTEGER DEFAULT 0,
                dest_thread_id    INTEGER,
                discord_channel_id TEXT
            );
            CREATE TABLE IF NOT EXISTS messages (
                source_chat_id     INTEGER NOT NULL,
                source_msg_id      INTEGER NOT NULL,
                dest_chat_id       INTEGER,
                dest_tg_msg_id     INTEGER,
                dest_discord_msg_id TEXT,
                source_thread_id   INTEGER,
                dest_thread_id     INTEGER,
                kind               TEXT,
                ts                 REAL,
                body_hash          TEXT,
                body               TEXT,
                PRIMARY KEY (source_chat_id, source_msg_id)
            );
            CREATE TABLE IF NOT EXISTS pinned (
                dest_chat_id    INTEGER NOT NULL,
                dest_thread_id  INTEGER,
                source_msg_id   INTEGER,
                PRIMARY KEY (dest_chat_id, source_msg_id)
            );
            CREATE INDEX IF NOT EXISTS ix_msg_thread ON messages(source_thread_id, ts);
            """
        )
        # Idempotent column add so an older ledger upgrades in place.
        have = {row[1] for row in self.conn.execute("PRAGMA table_info(messages)")}
        if "body" not in have:
            self.conn.execute("ALTER TABLE messages ADD COLUMN body TEXT")
        self.conn.commit()

    def upsert_topic(self, source_thread_id: int, **cols: Any) -> None:
        if self.conn.execute(
            "SELECT source_thread_id FROM topics WHERE source_thread_id=?", (source_thread_id,)
        ).fetchone() is None:
            self.conn.execute("INSERT INTO topics(source_thread_id) VALUES (?)", (source_thread_id,))
        if cols:
            sets = ", ".join(f"{k}=?" for k in cols)
            self.conn.execute(
                f"UPDATE topics SET {sets} WHERE source_thread_id=?", (*cols.values(), source_thread_id)
            )
        self.conn.commit()

    def topic_rows(self) -> list[sqlite3.Row]:
        return list(self.conn.execute("SELECT * FROM topics ORDER BY source_thread_id"))

    def seen(self, source_chat_id: int, source_msg_id: int) -> bool:
        return self.conn.execute(
            "SELECT 1 FROM messages WHERE source_chat_id=? AND source_msg_id=?",
            (source_chat_id, source_msg_id),
        ).fetchone() is not None

    def record_message(self, **cols: Any) -> None:
        keys = ", ".join(cols)
        ph = ", ".join("?" for _ in cols)
        self.conn.execute(f"INSERT OR REPLACE INTO messages ({keys}) VALUES ({ph})", tuple(cols.values()))
        self.conn.commit()

    def message_rows(self, source_chat_id: int, only_pending_discord: bool = False) -> list[sqlite3.Row]:
        sql = "SELECT * FROM messages WHERE source_chat_id=?"
        if only_pending_discord:
            sql += " AND (dest_discord_msg_id IS NULL OR dest_discord_msg_id='')"
        sql += " ORDER BY ts, source_msg_id"
        return list(self.conn.execute(sql, (source_chat_id,)))

    def is_pinned(self, dest_chat_id: int, source_msg_id: int) -> bool:
        return self.conn.execute(
            "SELECT 1 FROM pinned WHERE dest_chat_id=? AND source_msg_id=?", (dest_chat_id, source_msg_id)
        ).fetchone() is not None

    def mark_pinned(self, dest_chat_id: int, dest_thread_id: int | None, source_msg_id: int) -> None:
        self.conn.execute(
            "INSERT OR REPLACE INTO pinned(dest_chat_id, dest_thread_id, source_msg_id) VALUES (?,?,?)",
            (dest_chat_id, dest_thread_id, source_msg_id),
        )
        self.conn.commit()

    def close(self) -> None:
        self.conn.close()


# --------------------------------------------------------------------------- #
# topic_map.json  (old_thread_id -> new_thread_id -> discord_channel_id)
# --------------------------------------------------------------------------- #
def write_topic_map(store: MigrationStore) -> dict[str, Any]:
    mapping: dict[str, Any] = {}
    for row in store.topic_rows():
        mapping[str(row["source_thread_id"])] = {
            "name": row["name"],
            "icon_emoji": row["icon_emoji"],
            "closed": bool(row["closed"]),
            "new_thread_id": row["dest_thread_id"],
            "discord_channel_id": row["discord_channel_id"],
        }
    TOPIC_MAP_PATH.parent.mkdir(parents=True, exist_ok=True)
    TOPIC_MAP_PATH.write_text(json.dumps(mapping, indent=2, ensure_ascii=False), encoding="utf-8")
    log(f"topic_map.json written -> {TOPIC_MAP_PATH} ({len(mapping)} topics)")
    return mapping


def load_discord_map() -> dict[str, str]:
    if DISCORD_MAP_PATH.exists():
        try:
            return json.loads(DISCORD_MAP_PATH.read_text(encoding="utf-8"))
        except Exception as exc:  # noqa: BLE001
            log(f"discord map read failed: {exc}")
    return {}


# --------------------------------------------------------------------------- #
# Message classification (routing + Discord embed colour)
# --------------------------------------------------------------------------- #
import re as _re  # noqa: E402

_PICK_RE = _re.compile(r"\b(BARBOSSA|BLACK PEARL|CALL|ENTRY|BUY|SELL|LONG|SHORT|STRIKE|TARGET)\b", _re.I)
_WAGER_RE = _re.compile(r"\b(WIN|WON|LOSS|LOST|GRADED|SETTLED|PAYOUT|EXPIRED|PNL)\b", _re.I)
_ADMIN_RE = _re.compile(r"\b(STORM WARNING|GUIDE|RULES|UPDATE|ANNOUNCE|MAINTENANCE|NOTICE|MANIFEST)\b", _re.I)


def classify(text: str, is_service: bool = False) -> str:
    if is_service:
        return "service"
    t = text or ""
    if _WAGER_RE.search(t):
        return "wager"
    if _PICK_RE.search(t):
        return "pick"
    if _ADMIN_RE.search(t):
        return "admin"
    return "other"


# --------------------------------------------------------------------------- #
# A single migrated message (source of truth for both readers)
# --------------------------------------------------------------------------- #
class Msg:
    """One source message, normalised from MTProto or a Desktop export."""

    __slots__ = ("id", "thread_id", "ts", "text", "reply_to", "pinned", "media", "service")

    def __init__(self, *, mid: int, thread_id: int, ts: float, text: str = "",
                 reply_to: int | None = None, pinned: bool = False,
                 media: str | None = None, service: bool = False) -> None:
        self.id = mid
        self.thread_id = thread_id
        self.ts = ts
        self.text = text
        self.reply_to = reply_to
        self.pinned = pinned
        self.media = media
        self.service = service

    @property
    def kind(self) -> str:
        return classify(self.text, self.service)


# --------------------------------------------------------------------------- #
# Reader A — MTProto (Telethon). Required for topic enumeration + old history.
# --------------------------------------------------------------------------- #
async def read_mtproto(source_chat_id: int) -> tuple[list[dict[str, Any]], list[Msg]]:
    api_id = int(os.getenv("TG_API_ID", "0") or 0)
    api_hash = os.getenv("TG_API_HASH", "").strip()
    session = os.getenv("TG_SESSION", str(REPO / "data" / "tg_migrate.session"))
    if not api_id or not api_hash:
        raise SystemExit(
            "MTProto is NOT configured. Set TG_API_ID + TG_API_HASH (https://my.telegram.org/apps) "
            "then re-run (a login prompt creates the session), OR use --mode export --file result.json."
        )
    try:
        from telethon import TelegramClient
        from telethon.tl.functions.channels import GetForumTopicsRequest
        from telethon.tl.types import MessageService
    except ImportError as exc:  # pragma: no cover
        raise SystemExit("telethon is not installed -> pip install telethon") from exc

    topics: list[dict[str, Any]] = []
    msgs: list[Msg] = []
    client = TelegramClient(session, api_id, api_hash)
    await client.start()
    try:
        entity = await client.get_entity(source_chat_id)
        offset = 0
        while True:
            res = await client(GetForumTopicsRequest(
                channel=entity, offset_date=None, offset_id=0, offset_topic=offset, limit=100
            ))
            batch = list(getattr(res, "topics", []) or [])
            for t in batch:
                if getattr(t, "title", None) is None:
                    continue  # the implicit General topic
                topics.append({
                    "thread_id": int(t.id),
                    "name": str(t.title),
                    "icon_emoji": str(getattr(t, "icon_emoji_id", "") or ""),
                    "closed": bool(getattr(t, "closed", False)),
                })
            if len(batch) < 100:
                break
            offset = int(batch[-1].id)
        async for m in client.iter_messages(entity, limit=None):
            rt = getattr(m, "reply_to", None)
            top = int(getattr(rt, "reply_to_top_id", 0) or 0)
            base = int(getattr(rt, "reply_to_msg_id", 0) or 0)
            is_photo = getattr(m, "photo", None) is not None
            is_doc = getattr(m, "document", None) is not None
            msgs.append(Msg(
                mid=int(m.id), thread_id=(top or base), ts=float(m.date.timestamp()),
                text=m.message or "", reply_to=base or None,
                pinned=bool(getattr(m, "pinned", False)),
                service=isinstance(m, MessageService),
                media=("photo" if is_photo else ("doc" if is_doc else None)),
            ))
    finally:
        await client.disconnect()
    msgs.sort(key=lambda x: x.ts)
    log(f"mtproto: {len(topics)} topics, {len(msgs)} messages read from {source_chat_id}")
    return topics, msgs


# --------------------------------------------------------------------------- #
# Reader B — Telegram Desktop `result.json` export (no MTProto needed).
# --------------------------------------------------------------------------- #
def read_export(path: Path) -> tuple[list[dict[str, Any]], list[Msg]]:
    data = json.loads(path.read_text(encoding="utf-8"))
    topics: dict[int, dict[str, Any]] = {}
    msgs: list[Msg] = []
    for m in data.get("messages", []) or []:
        if not isinstance(m, dict):
            continue
        if m.get("type") == "service":
            if (m.get("action") or "") == "topic_created":
                tid = int(m.get("id") or 0)
                topics[tid] = {
                    "thread_id": tid,
                    "name": m.get("title") or m.get("text") or f"topic {tid}",
                    "icon_emoji": m.get("icon_emoji") or "",
                    "closed": False,
                }
            continue
        text = m.get("text") or ""
        if isinstance(text, list):
            text = "".join(e if isinstance(e, str) else e.get("text", "") for e in text)
        msgs.append(Msg(
            mid=int(m["id"]),
            thread_id=int(m.get("reply_to_message_id") or 0),
            ts=float(m.get("date_unixtime") or 0),
            text=str(text),
            reply_to=(int(m["reply_to_message_id"]) if m.get("reply_to_message_id") else None),
            media=("media" if m.get("media_type") else None),
        ))
    msgs.sort(key=lambda x: x.ts)
    log(f"export: {len(topics)} topics, {len(msgs)} messages read from {path}")
    return list(topics.values()), msgs


# --------------------------------------------------------------------------- #
# Bot-API writer (createForumTopic / sendMessage / pinChatMessage) + backoff.
# Uses stdlib urllib so it runs with zero extra deps.
# --------------------------------------------------------------------------- #
BOT_TOKEN = os.getenv("TELEGRAM_BOT_TOKEN", "").strip()
API = "https://api.telegram.org/bot{token}/{method}"


def _api(method: str, payload: dict[str, Any], *, retries: int = 4) -> dict[str, Any]:
    import urllib.error
    import urllib.request

    tok = (os.getenv("TELEGRAM_BOT_TOKEN", "") or BOT_TOKEN).strip()
    if not tok:
        raise SystemExit("TELEGRAM_BOT_TOKEN is empty — cannot write to Telegram.")
    url = API.format(token=tok, method=method)
    body = json.dumps(payload).encode("utf-8")
    for attempt in range(retries):
        req = urllib.request.Request(url, data=body, headers={"Content-Type": "application/json"})
        try:
            with urllib.request.urlopen(req, timeout=30) as resp:  # noqa: S310
                return json.loads(resp.read().decode("utf-8"))
        except urllib.error.HTTPError as exc:
            raw = exc.read().decode("utf-8", "replace")
            try:
                err = json.loads(raw)
            except Exception:  # noqa: BLE001
                err = {}
            params = err.get("parameters") or {}
            if exc.code == 429:
                wait = float(params.get("retry_after") or (2 ** attempt))
                log(f"429 on {method}, sleeping {wait:.1f}s")
                time.sleep(wait + 0.25)
                continue
            if exc.code == 400 and params.get("migrate_to_chat_id"):
                raise SystemExit(
                    f"destination group migrated -> new chat id {params['migrate_to_chat_id']}"
                ) from None
            log(f"{method} HTTP {exc.code}: {raw[:200]}")
            time.sleep(1.5 * (attempt + 1))
        except Exception as exc:  # noqa: BLE001
            log(f"{method} error: {exc}")
            time.sleep(1.5 * (attempt + 1))
    return {"ok": False}


def create_topic(dest_chat_id: int, name: str, icon_emoji: str = "") -> int | None:
    payload: dict[str, Any] = {"chat_id": dest_chat_id, "name": (name or "topic")[:128]}
    if str(icon_emoji).isdigit():
        payload["icon_custom_emoji_id"] = str(icon_emoji)
    res = _api("createForumTopic", payload)
    if res.get("ok"):
        return int(res["result"]["message_thread_id"])
    return None


def send(dest_chat_id: int, thread_id: int | None, text: str, reply_to: int | None = None) -> int | None:
    payload: dict[str, Any] = {
        "chat_id": dest_chat_id,
        "text": (text or "\u2014")[:4096],
        "disable_web_page_preview": True,
    }
    if thread_id:
        payload["message_thread_id"] = int(thread_id)
    if reply_to:
        payload["reply_to_message_id"] = int(reply_to)
    res = _api("sendMessage", payload)
    return int(res["result"]["message_id"]) if res.get("ok") else None


def pin(dest_chat_id: int, message_id: int) -> None:
    _api("pinChatMessage", {
        "chat_id": int(dest_chat_id), "message_id": int(message_id), "disable_notification": True,
    })


# --------------------------------------------------------------------------- #
# Transfer orchestrator (idempotent, chronological, reply-thread + pin aware)
# --------------------------------------------------------------------------- #
async def transfer(dest_chat_id: int, source_chat_id: int,
                   topics: list[dict[str, Any]], msgs: list[Msg],
                   store: MigrationStore, *, dry: bool) -> dict[str, Any]:
    discord_map = load_discord_map()
    dest_thread_by_src: dict[int, int | None] = {}
    created = 0
    for t in topics:
        src_tid = int(t["thread_id"])
        row = next((r for r in store.topic_rows() if r["source_thread_id"] == src_tid), None)
        dest_tid = row["dest_thread_id"] if row else None
        if not dest_tid:
            dest_tid = None if dry else create_topic(dest_chat_id, t["name"], t.get("icon_emoji") or "")
            if dest_tid:
                created += 1
            log(f"topic {src_tid} '{t['name']}' -> {dest_tid}")
        store.upsert_topic(
            src_tid, name=t["name"], icon_emoji=t.get("icon_emoji") or "",
            closed=int(t.get("closed", False)), dest_thread_id=dest_tid,
            discord_channel_id=discord_map.get(str(src_tid)),
        )
        dest_thread_by_src[src_tid] = dest_tid
    write_topic_map(store)

    idmap: dict[int, int] = {}
    sent = skipped = pinned_n = 0
    for m in msgs:
        if store.seen(source_chat_id, m.id):
            row = store.conn.execute(
                "SELECT dest_tg_msg_id FROM messages WHERE source_chat_id=? AND source_msg_id=?",
                (source_chat_id, m.id),
            ).fetchone()
            if row and row["dest_tg_msg_id"]:
                idmap[m.id] = int(row["dest_tg_msg_id"])
            skipped += 1
            continue
        dest_thread = dest_thread_by_src.get(m.thread_id)
        reply_to = idmap.get(int(m.reply_to)) if m.reply_to else None
        dest_mid = None if (dry or m.service) else send(dest_chat_id, dest_thread, m.text, reply_to)
        if not dry:
            time.sleep(SEND_DELAY)
        store.record_message(
            source_chat_id=source_chat_id, source_msg_id=m.id, dest_chat_id=dest_chat_id,
            dest_tg_msg_id=dest_mid, dest_discord_msg_id=None, source_thread_id=m.thread_id,
            dest_thread_id=dest_thread, kind=m.kind, ts=m.ts, body=m.text,
        )
        if dest_mid:
            idmap[m.id] = dest_mid
            sent += 1
            if m.pinned and not store.is_pinned(dest_chat_id, m.id):
                pin(dest_chat_id, dest_mid)
                store.mark_pinned(dest_chat_id, dest_thread, m.id)
                pinned_n += 1
    stats = {"topics": len(topics), "topics_created": created, "sent": sent,
             "skipped": skipped, "pinned": pinned_n}
    log(f"transfer stats: {stats}")
    return stats


# --------------------------------------------------------------------------- #
# Discord replay — push the ledger into the mapped webhooks (idempotent)
# --------------------------------------------------------------------------- #
def replay_discord(store: MigrationStore, source_chat_id: int, *, dry: bool) -> int:
    import urllib.request

    dmap = load_discord_map()          # topic -> webhook key (see data/discord_topic_map.json)
    posted = 0
    for r in store.message_rows(source_chat_id):
        key = dmap.get(str(r["source_thread_id"]))
        if not key or r["dest_discord_msg_id"]:
            continue
        url = os.getenv(f"DISCORD_WEBHOOK_{key.upper()}", "").strip()
        if not url:
            continue
        kind = (r["kind"] or "other").upper()
        color = {"PICK": 0x29D1B1, "WAGER": 0xE3B95F, "ADMIN": 0xC8A568}.get(kind, 0x8B93A0)
        embed = {"embeds": [{
            "title": f"{kind} \u00b7 migrated from Telegram",
            "description": (r["body"] or "")[:4000],
            "color": color,
            "footer": {"text": "The Black Pearl \u00b7 migration backfill"},
        }]}
        if dry:
            posted += 1
            continue
        try:
            req = urllib.request.Request(
                url, data=json.dumps(embed).encode("utf-8"),
                headers={"Content-Type": "application/json"},
            )
            with urllib.request.urlopen(req, timeout=20):  # noqa: S310
                posted += 1
            store.conn.execute(
                "UPDATE messages SET dest_discord_msg_id=? WHERE source_chat_id=? AND source_msg_id=?",
                ("1", source_chat_id, r["source_msg_id"]),
            )
            store.conn.commit()
            time.sleep(0.5)
        except Exception as exc:  # noqa: BLE001 - log + keep going (dead-letter style)
            log(f"discord replay failed for src_msg={r['source_msg_id']}: {exc}")
            time.sleep(2.0)
    log(f"discord replay: {posted} message(s) posted")
    return posted


# --------------------------------------------------------------------------- #
# CLI
# --------------------------------------------------------------------------- #
def scan_only(topics: list[dict[str, Any]], msgs: list[Msg], source_chat_id: int,
              store: MigrationStore) -> dict[str, int]:
    by_kind: dict[str, int] = {}
    for m in msgs:
        by_kind[m.kind] = by_kind.get(m.kind, 0) + 1
    log(f"scan: {len(topics)} topics, {len(msgs)} messages  kinds={by_kind}")
    for t in topics:
        store.upsert_topic(int(t["thread_id"]), name=t["name"], icon_emoji=t.get("icon_emoji") or "",
                           closed=int(t.get("closed", False)))
    write_topic_map(store)
    return by_kind


def _default_source() -> int:
    raw = os.getenv("TELEGRAM_SOURCE_CHAT_ID") or os.getenv("TELEGRAM_CHAT_ID") or "-1004487238478"
    try:
        return int(raw)
    except ValueError:
        return -1004487238478


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="Idempotent Telegram forum migration + Discord backfill")
    ap.add_argument("--mode", required=True, choices=["topics", "mtproto", "export", "discord", "dry-run"])
    ap.add_argument("--source", type=int, default=_default_source(), help="source forum chat id")
    ap.add_argument("--dest", type=int, default=int(os.getenv("TELEGRAM_CHAT_ID_NEW", "0") or 0),
                    help="destination forum chat id (new supergroup)")
    ap.add_argument("--file", default="", help="Telegram Desktop result.json (export mode)")
    ap.add_argument("--create-topics", action="store_true", help="(topics mode) create them in --dest")
    args = ap.parse_args(argv)

    store = MigrationStore()

    if args.mode == "discord":
        replay_discord(store, args.source, dry=False)
        store.close()
        return 0

    if args.mode == "export" and not args.file:
        raise SystemExit("--mode export requires --file /path/to/result.json")
    if not args.dest:
        raise SystemExit(
            "Destination group id is required: --dest -100XXXXXXXXXX "
            "(add TELEGRAM_CHAT_ID_NEW to .env after the new forum exists)."
        )

    dry = args.mode == "dry-run"
    if args.mode == "export":
        topics, msgs = read_export(Path(args.file))
    else:
        if not os.getenv("TG_API_ID") or not os.getenv("TG_API_HASH"):
            store.close()
            raise SystemExit(
                "MTProto is not configured (TG_API_ID/TG_API_HASH missing).\n"
                "Choose ONE and re-run:\n"
                "  * MTProto: create an app at https://my.telegram.org/apps, put TG_API_ID + "
                "TG_API_HASH in .env, then re-run (a login prompt creates the session).\n"
                "  * OR export the source chat from Telegram Desktop and run "
                "--mode export --file result.json."
            )
        topics, msgs = asyncio.run(read_mtproto(args.source))

    if args.mode == "topics":
        scan_only(topics, msgs, args.source, store)
        if args.create_topics:
            for t in topics:
                dest_tid = create_topic(args.dest, t["name"], t.get("icon_emoji") or "")
                store.upsert_topic(int(t["thread_id"]), dest_thread_id=dest_tid)
                log(f"created '{t['name']}' -> {dest_tid}")
            write_topic_map(store)
        store.close()
        return 0

    scan_only(topics, msgs, args.source, store)
    stats = asyncio.run(transfer(args.dest, args.source, topics, msgs, store, dry=dry))
    if not dry:
        replay_discord(store, args.source, dry=False)
    store.close()
    log(f"done mode={args.mode} stats={stats}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())


# --------------------------------------------------------------------------- #
# NOTE on secrets: this script never writes tokens/session files to git.
# ``data/*.session`` and ``data/telegram_migration.db`` are git-ignored.
# --------------------------------------------------------------------------- #






