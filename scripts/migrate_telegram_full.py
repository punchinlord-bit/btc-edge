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

    load_dotenv(override=True)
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
                pinned             INTEGER DEFAULT 0,
                pinned_applied     INTEGER DEFAULT 0,
                media_applied      INTEGER DEFAULT 0,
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
        if "pinned" not in have:
            self.conn.execute("ALTER TABLE messages ADD COLUMN pinned INTEGER DEFAULT 0")
        if "pinned_applied" not in have:
            self.conn.execute("ALTER TABLE messages ADD COLUMN pinned_applied INTEGER DEFAULT 0")
        if "media_applied" not in have:
            self.conn.execute("ALTER TABLE messages ADD COLUMN media_applied INTEGER DEFAULT 0")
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
            return json.loads(DISCORD_MAP_PATH.read_text(encoding="utf-8-sig"))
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
# Reader C — Telegram Desktop *HTML* export (messages*.html + photos/).
# This is the format actually present in ChatExport_*/result.json is absent.
# --------------------------------------------------------------------------- #
import html as _html  # noqa: E402
from datetime import datetime as _dt  # noqa: E402

# NB: Telegram's HTML export uses id="message-<id>" in some files and "message<id>"
# (no hyphen) in others, so the hyphen must be optional.
_MSG_SPLIT = _re.compile(r'<div class="message (service|default)[^"]*" id="message-?(\d+)">')
_HDR = _re.compile(r'<div class="page_header">.*?<div class="text bold">(.*?)</div>', _re.S)
_DATE = _re.compile(r'<div class="pull_right date details" title="([^"]+)"')
_FROM = _re.compile(r'<div class="from_name">\s*(.*?)\s*</div>', _re.S)
_BODY = _re.compile(r'<div class="text">\s*(.*?)\s*</div>', _re.S)
_SVC = _re.compile(r'<div class="body details">\s*(.*?)\s*</div>', _re.S)
_REPLY = _re.compile(r'href="#go_to_message-?(\d+)"')
_PIN = _re.compile(r'(?is)pinned\s+<a[^>]*go_to_message-?(\d+)')
_MEDIA = _re.compile(r'href="((?:photos|video_files|files)/[^"]+)"')


def _clean(fragment: str) -> str:
    """<br> -> newline, <a href=U>T</a> -> T, strip tags, unescape entities."""
    t = _re.sub(r"<br\s*/?>", "\n", fragment or "")
    t = _re.sub(r'(?is)<a[^>]*href="([^"]+)"[^>]*>(.*?)</a>', lambda m: m.group(2) or m.group(1), t)
    t = _re.sub(r"<[^>]+>", "", t)
    return _html.unescape(t).strip()


def _parse_ts(title: str) -> float:
    """'10.11.2026 09:20:16 GMT-05:00' -> epoch seconds (tz ignored; all same offset)."""
    try:
        core = title.strip()[:19]
        return _dt.strptime(core, "%d.%m.%Y %H:%M:%S").timestamp()
    except Exception:  # noqa: BLE001
        return 0.0


def _html_files(export_dir: Path) -> list[Path]:
    out: list[tuple[int, Path]] = []
    for p in export_dir.glob("messages*.html"):
        m = _re.search(r"messages(\d*)\.html$", p.name)
        out.append((int(m.group(1) or 1) if m else 0, p))
    return [p for _, p in sorted(out)]


def read_export_html(export_dir: Path) -> tuple[list[dict[str, Any]], list[Msg]]:
    seen: dict[str, int] = {}
    topics: list[dict[str, Any]] = []
    msgs: list[Msg] = []
    pinned_ids: set[int] = set()
    for p in _html_files(export_dir):
        raw = p.read_text(encoding="utf-8", errors="replace")
        hm = _HDR.search(raw)
        name = (_html.unescape(hm.group(1)).strip() if hm else p.stem) or p.stem
        if name not in seen:
            seen[name] = len(seen) + 1
            topics.append({"thread_id": seen[name], "name": name, "icon_emoji": "", "closed": False})
        tid = seen[name]
        marks = list(_MSG_SPLIT.finditer(raw))
        for i, mk in enumerate(marks):
            block = raw[mk.end(): marks[i + 1].start() if i + 1 < len(marks) else len(raw)]
            kind = mk.group(1)
            mid = int(mk.group(2))
            if kind == "service":
                pin = _PIN.search(block)
                if pin:
                    pinned_ids.add(int(pin.group(1)))
                sv = _SVC.search(block)
                text = _clean(sv.group(1)) if sv else ""
                if not text or "converted this group" in text or "History cleared" in text:
                    continue
                msgs.append(Msg(mid=mid, thread_id=tid, ts=0.0, text=text, service=True))
                continue
            dm = _DATE.search(block)
            bm = _BODY.search(block)
            text = _clean(bm.group(1)) if bm else ""
            med = _MEDIA.search(block)
            media = med.group(1) if med else None
            if not text and not media:
                continue
            rm = _REPLY.search(block)
            msgs.append(Msg(
                mid=mid, thread_id=tid, ts=_parse_ts(dm.group(1)) if dm else 0.0, text=text,
                reply_to=int(rm.group(1)) if rm else None, media=media,
                pinned=(mid in pinned_ids) or (mid in {int(x) for x in pinned_ids}),
            ))
    # second pass: service-message pins can appear AFTER the target message id in the file
    for m in msgs:
        if m.id in pinned_ids:
            m.pinned = True
    msgs.sort(key=lambda x: x.ts or 0)
    log(f"export-html: {len(topics)} topic(s), {len(msgs)} messages, {len(pinned_ids)} pinned, "
        f"media={sum(1 for m in msgs if m.media)} from {export_dir}")
    return topics, msgs



# --------------------------------------------------------------------------- #
# Bot-API writer (createForumTopic / sendMessage / pinChatMessage) + backoff.
# Uses stdlib urllib so it runs with zero extra deps.
# --------------------------------------------------------------------------- #
BOT_TOKEN = os.getenv("TELEGRAM_BOT_TOKEN", "").strip()
API = "https://api.telegram.org/bot{token}/{method}"
DISCORD_BOT_TOKEN = os.getenv("DISCORD_BOT_TOKEN", "").strip()
DISCORD_UA = "BlackPearlMigrator/1.0 (+https://blackpearl-live.duckdns.org)"
#: Opt-in real pinning / media uploads (both default OFF and degrade gracefully).
REAL_PINS = os.getenv("DISCORD_ENABLE_REAL_PINS", "0").strip() == "1"
UPLOAD_MEDIA = os.getenv("MIGRATE_UPLOAD_MEDIA", "0").strip() == "1"
MAX_MEDIA_BYTES = int(os.getenv("MIGRATE_MEDIA_MAX_BYTES", str(10 * 1024 * 1024)))
PIN_CAP = 50
#: Directory the HTML export's media paths are relative to (set from --dir).
_MEDIA_DIR: Path | None = None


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
#: kind -> webhook key used when a topic has no explicit Discord channel mapping.
KIND_ROUTE = {"pick": "live_calls", "wager": "pnl_scorecards", "admin": "announcements",
              "other": "news", "service": ""}
#: pirate-themed embed titles/colors per kind (never the raw "SERVICE · migrated" spam).
KIND_TITLE = {
    "pick": "\u2694\ufe0f Black Pearl Call",
    "wager": "\U0001f3c6 Graded Wager",
    "admin": "\U0001f4e2 Captain's Dispatch",
    "other": "\U0001f4e1 Fleet Wire",
}
KIND_COLOR = {"pick": 0x29D1B1, "wager": 0xE3B95F, "admin": 0xC8A568}
COLOR_OTHER = 0x8B93A0
COLOR_KRAKEN = 0x9B59B6
DISCORD_FOOTER = "\U0001f3f4\u200d\u2620\ufe0f The Black Pearl \u00b7 15M BTC Desk"
#: Telegram service events (joined/boosted/created topic/date banners) are pure noise.
SKIP_SERVICE = os.getenv("MIGRATE_SKIP_SERVICE", "1").strip() != "0"
DISCORD_SPLIT_MAX = 1900


def _is_kraken(body: str) -> bool:
    """Route Kraken chatter to its own live channel."""
    low = (body or "").lower()
    return "kraken" in low or "\U0001f419" in (body or "")



def _split_chunks(text: str, size: int = DISCORD_SPLIT_MAX) -> list[str]:
    """Split long bodies on line boundaries so nothing is truncated."""
    text = text or "\u2014"
    if len(text) <= size:
        return [text]
    out: list[str] = []
    cur = ""
    for line in text.split("\n"):
        while len(line) > size:
            out.append(line[:size])
            line = line[size:]
        if len(cur) + len(line) + 1 > size:
            out.append(cur)
            cur = line
        else:
            cur = (cur + "\n" + line) if cur else line
    if cur:
        out.append(cur)
    return out


def _encode_multipart(payload: dict[str, Any], file_bytes: bytes, filename: str) -> tuple[bytes, str]:
    import uuid

    boundary = "----blackpearl" + uuid.uuid4().hex
    head = (f'--{boundary}\r\nContent-Disposition: form-data; name="payload_json"\r\n\r\n'
            .encode() + json.dumps(payload, ensure_ascii=False).encode())
    mid = (f'\r\n--{boundary}\r\nContent-Disposition: form-data; name="files[0]"; filename="{filename}"\r\n'
           f"Content-Type: application/octet-stream\r\n\r\n").encode() + file_bytes
    tail = f"\r\n--{boundary}--\r\n".encode()
    return head + mid + tail, f"multipart/form-data; boundary={boundary}"


def _post_webhook(url: str, payload: dict[str, Any],
                  files: tuple[bytes, str] | None = None, *, wait: bool = True,
                  retries: int = 5) -> dict[str, Any] | None:
    import urllib.error
    import urllib.request

    # ``?wait=true`` makes Discord return the created message object (with its id) instead
    # of a bodyless 204 — required so pins/media can target the message later.
    if wait:
        url = url + ("&" if "?" in url else "?") + "wait=true"
    if files:
        body, ctype = _encode_multipart(payload, files[0], files[1])
    else:
        body, ctype = json.dumps(payload).encode("utf-8"), "application/json"
    headers = {"Content-Type": ctype, "User-Agent": DISCORD_UA}
    for i in range(retries):
        req = urllib.request.Request(url, data=body, headers=headers)
        try:
            with urllib.request.urlopen(req, timeout=45) as resp:  # noqa: S310
                return json.loads(resp.read().decode("utf-8", "replace") or "{}")
        except urllib.error.HTTPError as exc:
            if exc.code == 429:
                try:
                    ra = float(json.loads(exc.read().decode("utf-8", "replace")).get("retry_after") or 1.0)
                except Exception:  # noqa: BLE001
                    ra = 1.0
                log(f"discord 429, sleeping {ra:.1f}s")
                time.sleep(ra + 0.3)
                continue
            log(f"discord post HTTP {exc.code}")
            time.sleep(2.0 * (i + 1))
        except Exception as exc:  # noqa: BLE001
            log(f"discord post error: {exc}")
            time.sleep(2.0 * (i + 1))
    return None


def _patch_webhook(url: str, message_id: str, payload: dict[str, Any],
                   files: tuple[bytes, str] | None = None, *, retries: int = 3) -> dict[str, Any] | None:
    """Edit an existing webhook message (used to attach media to an already-posted call)."""
    import urllib.error
    import urllib.request

    if files:
        body, ctype = _encode_multipart(payload, files[0], files[1])
    else:
        body, ctype = json.dumps(payload).encode(), "application/json"
    req = urllib.request.Request(f"{url}/messages/{message_id}", data=body,
                                 headers={"Content-Type": ctype, "User-Agent": DISCORD_UA}, method="PATCH")
    for i in range(retries):
        try:
            with urllib.request.urlopen(req, timeout=45) as resp:  # noqa: S310
                return json.loads(resp.read().decode("utf-8", "replace") or "{}")
        except urllib.error.HTTPError as exc:
            if exc.code == 429:
                try:
                    ra = float(json.loads(exc.read().decode("utf-8", "replace")).get("retry_after") or 1.0)
                except Exception:  # noqa: BLE001
                    ra = 1.0
                time.sleep(ra + 0.3)
                continue
            log(f"discord patch HTTP {exc.code} (msg {message_id})")
            time.sleep(1.5 * (i + 1))
        except Exception as exc:  # noqa: BLE001
            log(f"discord patch error: {exc}")
            time.sleep(1.5 * (i + 1))
    return None


_MEDIA_RE = _re.compile(r"\[media:\s*(.+?)\]")


def _media_status(body: str) -> str:
    """Classify a media marker WITHOUT uploading: ok | missing | size | none | off."""
    if not UPLOAD_MEDIA or _MEDIA_DIR is None:
        return "off"
    m = _MEDIA_RE.search(body or "")
    if not m:
        return "none"
    path = _MEDIA_DIR / m.group(1).strip()
    try:
        if not path.exists():
            return "missing"
        if path.stat().st_size > MAX_MEDIA_BYTES:
            return "size"
        return "ok"
    except Exception:  # noqa: BLE001
        return "missing"


def _load_media(body: str) -> tuple[bytes, str] | None:
    """Resolve the export media for a message (opt-in; skip >cap or missing, with a log)."""
    if not UPLOAD_MEDIA or _MEDIA_DIR is None:
        return None
    m = _MEDIA_RE.search(body or "")
    if not m:
        return None
    rel = m.group(1).strip()
    path = _MEDIA_DIR / rel
    try:
        if not path.exists():
            log(f"media MISSING (skipped): {rel}")
            return None
        size = path.stat().st_size
        if size > MAX_MEDIA_BYTES:
            log(f"media >{MAX_MEDIA_BYTES // (1024 * 1024)}MiB (skipped): {rel} ({size} bytes)")
            return None
        return path.read_bytes(), path.name
    except Exception as exc:  # noqa: BLE001
        log(f"media read failed (skipped): {rel}: {exc}")
        return None


def discord_pin(channel_id: str, message_id: str, *, reason: str = "Telegram backfill re-pin") -> bool:
    """Pin a message via the bot (needs Manage Messages). Gated by DISCORD_ENABLE_REAL_PINS."""
    import urllib.error
    import urllib.request

    if not (REAL_PINS and DISCORD_BOT_TOKEN and channel_id and message_id):
        return False
    url = f"https://discord.com/api/v10/channels/{channel_id}/pins/{message_id}"
    req = urllib.request.Request(url, method="PUT", headers={
        "Authorization": f"Bot {DISCORD_BOT_TOKEN}",
        "User-Agent": DISCORD_UA,
        "X-Audit-Log-Reason": reason,
    })
    try:
        with urllib.request.urlopen(req, timeout=20) as resp:  # noqa: S310
            return resp.status in (200, 204)
    except urllib.error.HTTPError as exc:
        if exc.code == 403:
            log("discord pin 403 (bot lacks Manage Messages) -> keeping the \U0001f4cc tag")
        else:
            log(f"discord pin HTTP {exc.code} (channel {channel_id})")
        return False
    except Exception as exc:  # noqa: BLE001
        log(f"discord pin error: {exc}")
        return False


def _load_channel_map() -> dict[str, str]:
    """webhook key -> live channel id (from data/discord_channel_map.json)."""
    p = REPO / "data" / "discord_channel_map.json"
    if p.exists():
        try:
            return {str(k): str(v) for k, v in json.loads(p.read_text(encoding="utf-8-sig")).items()}
        except Exception as exc:  # noqa: BLE001
            log(f"channel map read failed: {exc}")
    return {}


WEBHOOK_DB_PATH = REPO / "data" / "discord_webhooks.db"


def _load_webhook_urls() -> dict[str, str]:
    """key -> webhook URL, from SQLite (repaired by discord_repair_webhooks) with a .env fallback."""
    urls: dict[str, str] = {}
    try:
        if WEBHOOK_DB_PATH.exists():
            con = sqlite3.connect(str(WEBHOOK_DB_PATH))
            for key, url in con.execute("SELECT key, url FROM discord_webhooks"):
                urls[str(key)] = str(url)
            con.close()
    except Exception as exc:  # noqa: BLE001
        log(f"webhook db read failed: {exc}")
    for key in set(KIND_ROUTE.values()) | {"live_calls", "kraken_live", "pnl_scorecards",
                                           "daily_ledger", "announcements", "alerts", "news"}:
        if key and key not in urls:
            env = os.getenv(f"DISCORD_WEBHOOK_{key.upper()}", "").strip()
            if env:
                urls[key] = env
    return urls


def replay_discord(store: MigrationStore, source_chat_id: int, *, dry: bool = False,
                   limit: int = 0) -> dict[str, Any]:
    """Replay the ledger into Discord by KIND — idempotent, 429-safe.

    One loop, two passes:
      * rows with no ``dest_discord_msg_id`` -> POST the message (media attached inline)
      * rows already posted                  -> GAP pass: apply a missing real pin
        (``pinned_applied``) and/or attach missing media (``media_applied``)
    """
    dmap = load_discord_map()
    channel_map = _load_channel_map()
    urls = _load_webhook_urls()
    pin_counts: dict[str, int] = {}
    rows = store.message_rows(source_chat_id)
    if limit:
        rows = rows[:limit]
    stats: dict[str, Any] = {
        "posted": 0, "skipped": 0, "pins_ok": 0, "pins_fallback": 0, "service_skipped": 0,
        "media_ok": 0, "media_skipped_size": 0, "media_skipped_missing": 0, "per_channel": {},
    }
    for r in rows:
        kind = r["kind"] or "other"
        if kind == "service":
            stats["service_skipped"] += 1
            continue  # service noise is never mirrored to Discord
        body = r["body"] or ""
        key = dmap.get(str(r["source_thread_id"]))
        if not key:
            key = "kraken_live" if _is_kraken(body) else (KIND_ROUTE.get(kind) or "live_calls")
        url = urls.get(key, "")
        if not url:
            continue
        ch_id = channel_map.get(key, "")

        # ---------- GAP PASS: already posted -> apply pins / media only ----------
        if r["dest_discord_msg_id"]:
            msg_id = str(r["dest_discord_msg_id"])
            real_id = msg_id.isdigit() and len(msg_id) >= 15   # a Discord snowflake
            if REAL_PINS and r["pinned"] and not r["pinned_applied"] and ch_id:
                if real_id and pin_counts.get(ch_id, 0) < PIN_CAP and discord_pin(ch_id, msg_id):
                    stats["pins_ok"] += 1
                    pin_counts[ch_id] = pin_counts.get(ch_id, 0) + 1
                else:
                    stats["pins_fallback"] += 1
                    log(f"pin fallback for {r['source_msg_id']} on {key} "
                        f"({'no message id' if not real_id else 'cap/403'}); keeping the tag")
                store.conn.execute(
                    "UPDATE messages SET pinned_applied=1 WHERE source_chat_id=? AND source_msg_id=?",
                    (source_chat_id, r["source_msg_id"]))
                store.conn.commit()
            if UPLOAD_MEDIA and not r["media_applied"] and _MEDIA_RE.search(r["body"] or ""):
                state = _media_status(r["body"])
                if state == "ok":
                    media = _load_media(r["body"])
                    res = None
                    if media:
                        if real_id:
                            res = _patch_webhook(
                                url, msg_id, {"attachments": [{"id": 0, "filename": media[1]}]}, media)
                        else:
                            # The original post has no stored id -> deliver the media as an
                            # ADDENDUM message (new content, not a duplicate of the 2,062).
                            res = _post_webhook(url, {"embeds": [{
                                "title": f"{KIND_TITLE.get(kind, chr(0x1F4E1) + ' Fleet Wire')} \u00b7 chart",
                                "color": KIND_COLOR.get(kind, COLOR_OTHER),
                                "image": {"url": "attachment://" + media[1]},
                                "footer": {"text": DISCORD_FOOTER},
                            }], "attachments": [{"id": 0, "filename": media[1]}]}, media)
                    if res is not None:
                        stats["media_ok"] += 1
                        store.conn.execute(
                            "UPDATE messages SET media_applied=1 WHERE source_chat_id=? AND source_msg_id=?",
                            (source_chat_id, r["source_msg_id"]))
                        store.conn.commit()
                    time.sleep(1.1)
                elif state in ("size", "missing"):
                    stats["media_skipped_size" if state == "size" else "media_skipped_missing"] += 1
                    store.conn.execute(
                        "UPDATE messages SET media_applied=1 WHERE source_chat_id=? AND source_msg_id=?",
                        (source_chat_id, r["source_msg_id"]))
                    store.conn.commit()
            else:
                stats["skipped"] += 1
            continue

        # ---------- POST PASS: brand-new message ----------
        color = KIND_COLOR.get(kind, COLOR_KRAKEN if key == "kraken_live" else COLOR_OTHER)
        chunks = _split_chunks(body)
        if dry:
            stats["posted"] += 1
            stats["per_channel"][key] = stats["per_channel"].get(key, 0) + 1
            continue
        ok = True
        first = True
        disc_id = ""
        media_applied = 0
        for ci, chunk in enumerate(chunks):
            pin_mark = "\U0001f4cc " if (first and r["pinned"]) else ""
            part = f" ({ci + 1}/{len(chunks)})" if len(chunks) > 1 else ""
            label = "\U0001f419 Kraken Live Call" if key == "kraken_live" \
                else KIND_TITLE.get(kind, "\U0001f4e1 Fleet Wire")
            title = f"{pin_mark}{label}{part}"
            payload = {"embeds": [{
                "title": title if first else "\u2026",
                "description": chunk,
                "color": color,
                "footer": {"text": DISCORD_FOOTER},
            }]}
            files = None
            if first:
                media = _load_media(r["body"])
                if media:
                    payload["attachments"] = [{"id": 0, "filename": media[1]}]
                    payload["embeds"][0]["image"] = {"url": "attachment://" + media[1]}
                    files = media
                    media_applied = 1
            body = _post_webhook(url, payload, files)
            if body is None:
                ok = False
                break
            if first:
                disc_id = str(body.get("id") or "")
            first = False
            time.sleep(1.1)
        if ok:
            store.conn.execute(
                "UPDATE messages SET dest_discord_msg_id=?, media_applied=? "
                "WHERE source_chat_id=? AND source_msg_id=?",
                (disc_id or "1", media_applied, source_chat_id, r["source_msg_id"]),
            )
            store.conn.commit()
            stats["posted"] += 1
            stats["per_channel"][key] = stats["per_channel"].get(key, 0) + 1
            if r["pinned"] and disc_id and REAL_PINS and ch_id:
                if pin_counts.get(ch_id, 0) < PIN_CAP and discord_pin(ch_id, disc_id):
                    stats["pins_ok"] += 1
                    pin_counts[ch_id] = pin_counts.get(ch_id, 0) + 1
                    store.conn.execute(
                        "UPDATE messages SET pinned_applied=1 WHERE source_chat_id=? AND source_msg_id=?",
                        (source_chat_id, r["source_msg_id"]))
                    store.conn.commit()
                else:
                    stats["pins_fallback"] += 1
    log(f"discord replay: {stats}")
    return stats


# --------------------------------------------------------------------------- #
# Backfill driver: HTML export -> ledger (idempotent) -> Discord
# --------------------------------------------------------------------------- #
def backfill_html(export_dir: Path, store: MigrationStore, source_chat_id: int, *,
                  dry: bool = False, limit: int = 0) -> dict[str, Any]:
    topics, msgs = read_export_html(export_dir)
    for t in topics:
        store.upsert_topic(int(t["thread_id"]), name=t["name"], icon_emoji=t.get("icon_emoji") or "")
    stored = skipped = service_skipped = 0
    for m in msgs:
        if m.service and SKIP_SERVICE:
            # Telegram "joined/boosted/created topic/date" banners are pure noise.
            service_skipped += 1
            continue
        if store.seen(source_chat_id, m.id):
            skipped += 1
            continue
        body = m.text or ""
        if m.media:
            body = (body + "\n" if body else "") + f"\U0001f5bc\ufe0f [media: {m.media}]"
        store.record_message(
            source_chat_id=source_chat_id, source_msg_id=m.id, dest_chat_id=None,
            dest_tg_msg_id=None, dest_discord_msg_id=None, source_thread_id=m.thread_id,
            dest_thread_id=None, kind=m.kind, ts=m.ts, body=body, pinned=int(m.pinned),
        )
        stored += 1
    write_topic_map(store)
    kinds: dict[str, int] = {}
    for m in msgs:
        kinds[m.kind] = kinds.get(m.kind, 0) + 1
    log(f"backfill-html: stored={stored} skipped(already)={skipped} "
        f"service_skipped={service_skipped} total={len(msgs)} kinds={kinds}")
    return {"stored": stored, "skipped": skipped, "service_skipped": service_skipped,
            "total": len(msgs), "topics": len(topics), "kinds": kinds}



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


def _resolve_media_dir(cli_dir: str) -> Path | None:
    """Media base dir from ``--dir`` or ``MIGRATE_EXPORT_DIR`` (avoids shell-quoting issues)."""
    raw = (cli_dir or os.getenv("MIGRATE_EXPORT_DIR", "")).strip().strip('"')
    return Path(raw) if raw else None


def main(argv: list[str] | None = None) -> int:
    global _MEDIA_DIR
    ap = argparse.ArgumentParser(description="Idempotent Telegram forum migration + Discord backfill")
    ap.add_argument("--mode", required=True,
                    choices=["export-html", "mtproto", "export", "discord", "discord-reset",
                             "count", "dry-run", "topics"])
    ap.add_argument("--source", type=int, default=_default_source(), help="source chat id (ledger key)")
    ap.add_argument("--dest", type=int, default=int(os.getenv("TELEGRAM_CHAT_ID_NEW", "0") or 0),
                    help="destination Telegram forum id (only for a Telegram->Telegram transfer)")
    ap.add_argument("--file", default="", help="Telegram Desktop result.json (export mode)")
    ap.add_argument("--dir", default="", help="Telegram Desktop HTML export dir (export-html mode)")
    ap.add_argument("--limit", type=int, default=0, help="process only the first N messages")
    ap.add_argument("--dry-run", action="store_true", help="parse + store only; never post")
    ap.add_argument("--create-topics", action="store_true", help="(topics mode) create them in --dest")
    args = ap.parse_args(argv)

    store = MigrationStore()

    if args.mode == "count":
        rows = store.message_rows(args.source)
        done = sum(1 for r in rows if r["dest_discord_msg_id"])
        print(json.dumps({"total": len(rows), "discord_posted": done,
                          "remaining": len(rows) - done}, indent=2))
        store.close()
        return 0

    if args.mode == "discord-reset":
        # Wipe the Discord delivery state so a purged server can be re-posted cleanly.
        n = store.conn.execute(
            "UPDATE messages SET dest_discord_msg_id=NULL, media_applied=0, pinned_applied=0"
        ).rowcount
        store.conn.commit()
        log(f"discord-reset: cleared Discord state on {n} ledger row(s)")
        store.close()
        return 0

    if args.mode == "discord":
        _MEDIA_DIR = _resolve_media_dir(args.dir)
        replay_discord(store, args.source, dry=False, limit=args.limit)
        store.close()
        return 0

    if args.mode == "export-html":
        if not args.dir:
            store.close()
            raise SystemExit("--mode export-html requires --dir <ChatExport_...>")
        _MEDIA_DIR = _resolve_media_dir(args.dir)
        st = backfill_html(Path(args.dir), store, args.source, dry=args.dry_run, limit=args.limit)
        if not args.dry_run:
            replay_discord(store, args.source, dry=False)
        store.close()
        log(f"done export-html {st}")
        return 0

    if args.mode == "export" and not args.file:
        store.close()
        raise SystemExit("--mode export requires --file /path/to/result.json")

    dry = args.dry_run or args.mode == "dry-run"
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
    if not args.dest:
        store.close()
        raise SystemExit("--dest <new forum id> is required for a Telegram->Telegram transfer")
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






