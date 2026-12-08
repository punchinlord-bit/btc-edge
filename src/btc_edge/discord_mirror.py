"""Telegram-to-Discord mirror worker (non-blocking, deduplicated, pirate embeds).

Routes Telegram messages into the Black Pearl Discord channels via a decoupled
``asyncio.Queue`` worker (max 500). Never blocks the Telegram listener: all HTTP
sends run in the background with a 3-second timeout, and HTTP 429 sleeps the exact
``retry_after`` + 0.25s jitter. A SQLite ``mirrored_messages`` table guarantees a
message is never double-posted across restarts.

Embed styling is color-coded: cyan live calls, green wins, red losses, gold
ledgers, amber risk alerts. Images/scorecards under 8 MB are attached in-memory.
"""

from __future__ import annotations

import asyncio
import contextlib
import io
import logging
import os
import random
import sqlite3
import time
from pathlib import Path
from typing import Any

from btc_edge.discord_events import is_service_event
from btc_edge.discord_transport import DiscordTransport

logger = logging.getLogger(__name__)

# Embed accent colors (Discord int form).
COLOR_LIVE_CALL = 0x00E5FF
COLOR_WIN = 0x00FF7F
COLOR_LOSS = 0xDC2626
COLOR_DAILY = 0xD4AF37
COLOR_ALERT = 0xF59E0B
COLOR_KRAKEN = 0x9B59B6  # Kraken purple (neutral ledger tag)

FOOTER = "🏴‍☠️ The Black Pearl • 15M BTC Desk"

TIMEOUT_SEC = 3.0
QUEUE_MAXSIZE = 500
MAX_CONTENT = 2000
MAX_DESC = 4096
MAX_IMAGE_BYTES = 8 * 1024 * 1024
#: Opt-in media uploads (default OFF). Files are read from disk, size-capped, and a
#: missing/oversized file is skipped with an explicit log instead of aborting.
UPLOAD_MEDIA = os.getenv("MIGRATE_UPLOAD_MEDIA", "0").strip() == "1"
MEDIA_MAX_BYTES = int(os.getenv("MIGRATE_MEDIA_MAX_BYTES", str(10 * 1024 * 1024)))

WEBHOOK_KEYS = ("live_calls", "kraken_live", "pnl_scorecards", "daily_ledger", "announcements", "alerts")

# webhook key -> (human label, default color)
KEY_META: dict[str, tuple[str, int]] = {
    "live_calls": ("\u2694\ufe0f Black Pearl Call", COLOR_LIVE_CALL),
    "kraken_live": ("\U0001f419 Kraken Live Call", COLOR_KRAKEN),
    "pnl_scorecards": ("\U0001f3c6 PnL Scorecard", COLOR_WIN),
    "daily_ledger": ("\U0001f4d2 Daily Ledger", COLOR_DAILY),
    "announcements": ("\U0001f4e2 Captain's Dispatch", COLOR_DAILY),
    "alerts": ("\u26a0\ufe0f Storm Warning", COLOR_ALERT),
}

#: Direct-channel (bot) fallback so a dead/missing webhook can never drop a call.
BOT_TOKEN = os.getenv("DISCORD_BOT_TOKEN", "").strip()
CHANNEL_MAP_PATH = os.getenv("DISCORD_CHANNEL_MAP", "data/discord_channel_map.json")


def load_channel_map(path: str = CHANNEL_MAP_PATH) -> dict[str, str]:
    """Read ``key -> channel_id`` so the bot can post directly when a webhook is dead."""
    try:
        import json

        p = Path(path)
        if p.exists():
            data = json.loads(p.read_text(encoding="utf-8-sig"))
            return {str(k): str(v) for k, v in data.items()}
    except Exception as exc:  # noqa: BLE001 - a missing map must not crash startup
        logger.debug("discord_mirror: channel map read failed: %s", exc)
    return {}


MIRROR_DB_PATH = "data/discord_mirror.db"
WEBHOOK_DB_PATH = "data/discord_webhooks.db"
DLQ_DB_PATH = "data/discord_deadletter.db"

_WIN_WORDS = ("won", "win", "profit", "+$", "green", "✅", "🟢", "gain")
_LOSS_WORDS = ("lost", "loss", "stop", "cut", "-$", "red", "❌", "🔴", "drawdown")


def footer_text(ts: float | None = None) -> str:
    ts = time.time() if ts is None else float(ts)
    utc = time.strftime("%Y-%m-%d %H:%M UTC", time.gmtime(ts))
    est = time.strftime("%Y-%m-%d %H:%M EST", time.gmtime(ts - 5 * 3600))
    return f"{FOOTER} • {utc} • {est}"


def detect_outcome(text: str) -> str:
    """Classify a PnL message as ``"win"`` / ``"loss"`` / ``"neutral"``."""
    low = str(text or "").lower()
    win = sum(low.count(w) for w in _WIN_WORDS)
    loss = sum(low.count(w) for w in _LOSS_WORDS)
    if loss > win:
        return "loss"
    if win > loss:
        return "win"
    return "neutral"


def color_for(key: str, text: str = "") -> int:
    if key == "pnl_scorecards":
        outcome = detect_outcome(text)
        if outcome == "loss":
            return COLOR_LOSS
        if outcome == "win":
            return COLOR_WIN
    return KEY_META.get(key, ("", COLOR_DAILY))[1]


def ledger_prefix(source: str) -> str:
    """Distinct embed title prefix for the two ledgers."""
    if str(source).lower() == "kraken":
        return "🐙 [KRAKEN LEDGER]"
    return "📊 [NORMAL LEDGER]"


LEDGER_NORMAL = "normal"
LEDGER_KRAKEN = "kraken"

#: Shared ``mirrored_messages`` namespace for ledger dedup. The backfill and the
#: live settlement path both record ``ledger_dedup_key(...)`` under this namespace
#: so a trade settled live is never re-posted by a backfill re-run (and vice-versa).
LEDGER_MIRROR_NAMESPACE = "backfill"


def ledger_dedup_key(source: str, record_id: Any) -> str:
    """The single composite dedup key contract shared by backfill + mirror.

    ``normal:<call_id>`` for ``whale_grader_ledger`` (Normal Ledger) and
    ``kraken:<id>`` for ``squid_trades`` (Kraken Ledger). Both files MUST use this
    exact format so a record posted by one is never re-posted by the other.
    """
    prefix = LEDGER_KRAKEN if str(source).lower() == "kraken" else LEDGER_NORMAL
    return f"{prefix}:{record_id}"


def mask_url(url: str) -> str:
    """Mask a Discord webhook URL so the token is never printed."""
    if not url:
        return "<empty>"
    parts = str(url).split("/")
    if len(parts) >= 6:
        return "/".join(parts[:5]) + "/<redacted>"
    return "<configured>"


class MirroredMessageStore:
    """SQLite dedup table ``mirrored_messages`` (UNIQUE(tg_chat_id, tg_message_id))."""

    def __init__(self, path: str = MIRROR_DB_PATH) -> None:
        Path(path).parent.mkdir(parents=True, exist_ok=True)
        self._conn = sqlite3.connect(path, check_same_thread=False)
        self._conn.execute(
            "CREATE TABLE IF NOT EXISTS mirrored_messages ("
            "tg_chat_id TEXT, tg_message_id TEXT, discord_message_id TEXT, "
            "created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP, "
            "UNIQUE(tg_chat_id, tg_message_id))"
        )
        self._conn.commit()
        self._migrate_message_id_to_text()

    def _migrate_message_id_to_text(self) -> None:
        """Safely convert a legacy ``tg_message_id INTEGER`` column to TEXT."""
        cols = {
            row[1]: str(row[2] or "").upper()
            for row in self._conn.execute("PRAGMA table_info(mirrored_messages)").fetchall()
        }
        if "TEXT" in cols.get("tg_message_id", ""):
            return
        try:
            self._conn.execute("ALTER TABLE mirrored_messages RENAME TO mirrored_messages_old")
            self._conn.execute(
                "CREATE TABLE mirrored_messages ("
                "tg_chat_id TEXT, tg_message_id TEXT, discord_message_id TEXT, "
                "created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP, "
                "UNIQUE(tg_chat_id, tg_message_id))"
            )
            self._conn.execute(
                "INSERT INTO mirrored_messages (tg_chat_id, tg_message_id, discord_message_id, created_at) "
                "SELECT tg_chat_id, CAST(tg_message_id AS TEXT), discord_message_id, created_at "
                "FROM mirrored_messages_old"
            )
            self._conn.execute("DROP TABLE mirrored_messages_old")
            self._conn.commit()
            logger.info("discord_mirror: migrated mirrored_messages.tg_message_id to TEXT")
        except Exception as exc:  # noqa: BLE001 - a migration failure must not crash
            logger.warning("discord_mirror: message-id migration failed: %s", exc)
            self._conn.rollback()

    def already_mirrored(self, tg_chat_id: Any, tg_message_id: Any) -> bool:
        row = self._conn.execute(
            "SELECT 1 FROM mirrored_messages WHERE tg_chat_id=? AND tg_message_id=?",
            (str(tg_chat_id), str(tg_message_id)),
        ).fetchone()
        return row is not None

    def record(self, tg_chat_id: Any, tg_message_id: Any, discord_message_id: str = "") -> None:
        self._conn.execute(
            "INSERT OR IGNORE INTO mirrored_messages (tg_chat_id, tg_message_id, discord_message_id) "
            "VALUES (?,?,?)",
            (str(tg_chat_id), str(tg_message_id), discord_message_id),
        )
        self._conn.commit()

    def count(self) -> int:
        """Number of deduplicated messages recorded (mirror throughput telemetry)."""
        return int(self._conn.execute("SELECT COUNT(*) FROM mirrored_messages").fetchone()[0])

    def close(self) -> None:
        self._conn.close()


# --------------------------------------------------------------------------- #
# Durable DEAD-LETTER store — a temporary Discord outage must never drop a call.
# --------------------------------------------------------------------------- #
class DeadLetterStore:
    """SQLite dead-letter queue for mirror posts that could not be delivered."""

    def __init__(self, path: str = DLQ_DB_PATH) -> None:
        import sqlite3

        parent = os.path.dirname(path)
        if parent:
            os.makedirs(parent, exist_ok=True)
        self._conn = sqlite3.connect(path, check_same_thread=False)
        self._conn.execute("PRAGMA journal_mode=WAL")
        self._conn.execute(
            "CREATE TABLE IF NOT EXISTS dead_letter ("
            " id INTEGER PRIMARY KEY AUTOINCREMENT,"
            " ts REAL, tg_chat_id TEXT, tg_message_id INTEGER, key TEXT, url TEXT,"
            " text TEXT, reason TEXT, attempts INTEGER DEFAULT 0)"
        )
        self._conn.commit()

    def add(self, *, tg_chat_id: Any, tg_message_id: Any, key: str, url: str,
            text: str, reason: str) -> None:
        self._conn.execute(
            "INSERT INTO dead_letter(ts,tg_chat_id,tg_message_id,key,url,text,reason,attempts)"
            " VALUES (?,?,?,?,?,?,?,0)",
            (time.time(), str(tg_chat_id), int(tg_message_id or 0), key, url, text, reason),
        )
        self._conn.commit()

    def pending(self, limit: int = 50) -> list[tuple]:
        return list(self._conn.execute(
            "SELECT id, tg_chat_id, tg_message_id, key, url, text, attempts"
            " FROM dead_letter ORDER BY ts LIMIT ?", (limit,)))

    def mark_attempt(self, row_id: int, *, ok: bool) -> None:
        if ok:
            self._conn.execute("DELETE FROM dead_letter WHERE id=?", (row_id,))
        else:
            self._conn.execute("UPDATE dead_letter SET attempts=attempts+1 WHERE id=?", (row_id,))
        self._conn.commit()

    def count(self) -> int:
        return int(self._conn.execute("SELECT COUNT(*) FROM dead_letter").fetchone()[0])

    def rows(self, limit: int = 100) -> list[dict[str, Any]]:
        """Full rows (incl. ``reason``) for inspection / admin tooling."""
        cols = ("id", "tg_chat_id", "tg_message_id", "key", "url", "text", "reason", "attempts")
        cur = self._conn.execute(
            "SELECT id, tg_chat_id, tg_message_id, key, url, text, reason, attempts"
            " FROM dead_letter ORDER BY ts LIMIT ?",
            (int(limit),),
        )
        return [dict(zip(cols, row, strict=False)) for row in cur.fetchall()]

    def stats(self) -> dict[str, Any]:
        """Totals + per-reason breakdown (telemetry without dumping message bodies)."""
        by_reason = {
            str(r[0] or "unknown"): int(r[1])
            for r in self._conn.execute(
                "SELECT reason, COUNT(*) FROM dead_letter GROUP BY reason ORDER BY 2 DESC"
            )
        }
        max_att = self._conn.execute(
            "SELECT COALESCE(MAX(attempts), 0) FROM dead_letter"
        ).fetchone()[0]
        return {"total": self.count(), "by_reason": by_reason, "max_attempts": int(max_att)}

    def purge(self, *, ids: list[int] | None = None) -> int:
        """Delete rows by id (``ids=None`` clears the queue). Returns rows removed."""
        cur = self._conn.cursor()
        if ids is None:
            cur.execute("DELETE FROM dead_letter")
        elif not ids:
            return 0
        else:
            marks = ",".join("?" for _ in ids)
            cur.execute(f"DELETE FROM dead_letter WHERE id IN ({marks})", tuple(ids))
        self._conn.commit()
        return int(cur.rowcount or 0)

    def close(self) -> None:
        self._conn.close()


class WebhookResolver:
    """Read webhook URLs from SQLite ``discord_webhooks`` (fallback to ``.env``)."""

    def __init__(self, db_path: str = WEBHOOK_DB_PATH) -> None:
        self._urls: dict[str, str] = {}
        try:
            if Path(db_path).exists():
                con = sqlite3.connect(db_path)
                for row in con.execute("SELECT key, url FROM discord_webhooks"):
                    self._urls[str(row[0])] = str(row[1])
                con.close()
        except Exception as exc:  # noqa: BLE001 - fall back to env
            logger.debug("discord_mirror: webhook db read failed: %s", exc)
        # .env fallback: DISCORD_WEBHOOK_<UPPERCASE_KEY>
        for key in WEBHOOK_KEYS:
            if key not in self._urls:
                url = os.getenv(f"DISCORD_WEBHOOK_{key.upper()}", "").strip()
                if url:
                    self._urls[key] = url

    def url_for(self, key: str) -> str:
        return self._urls.get(key, "")

    def configured(self) -> bool:
        return bool(self._urls)


#: env var name -> webhook key (Telegram chat id routing).
_ROUTING_ENV: dict[str, str] = {
    "TG_MIRROR_LIVE_CALLS_CHAT_ID": "live_calls",
    "TG_MIRROR_KRAKEN_CHAT_ID": "kraken_live",
    "TG_MIRROR_PNL_SCORECARDS_CHAT_ID": "pnl_scorecards",
    "TG_MIRROR_DAILY_LEDGER_CHAT_ID": "daily_ledger",
    "TG_MIRROR_ANNOUNCEMENTS_CHAT_ID": "announcements",
    "TG_MIRROR_ALERTS_CHAT_ID": "alerts",
}


def load_routing(env: Any = None) -> dict[str, str]:
    """Map Telegram chat id -> webhook key (from ``.env`` ``TG_MIRROR_*_CHAT_ID``)."""
    source = os.environ if env is None else env
    routing: dict[str, str] = {}
    for env_key, webhook_key in _ROUTING_ENV.items():
        chat_id = str(source.get(env_key, "") or "").strip()
        if chat_id:
            routing[chat_id] = webhook_key
    return routing


async def _post_webhook(
    url: str, data: dict[str, Any], files: dict[str, Any] | None = None
) -> tuple[int, dict[str, str], str]:
    import httpx

    async with httpx.AsyncClient(timeout=TIMEOUT_SEC) as cli:
        if files:
            resp = await cli.post(url, data=data, files=files)
        else:
            resp = await cli.post(url, json=data)
        return resp.status_code, dict(resp.headers), resp.text


async def _post_bot(
    channel_id: str, data: dict[str, Any], files: dict[str, Any] | None = None
) -> tuple[int, dict[str, str], str]:
    """Post straight to a channel with the bot token (webhook-independent fallback)."""
    import httpx

    url = f"https://discord.com/api/v10/channels/{channel_id}/messages"
    headers = {"Authorization": f"Bot {BOT_TOKEN}"}
    async with httpx.AsyncClient(timeout=TIMEOUT_SEC) as cli:
        if files:
            resp = await cli.post(url, data=data, files=files, headers=headers)
        else:
            resp = await cli.post(url, json=data, headers=headers)
        return resp.status_code, dict(resp.headers), resp.text


class DiscordMirror:
    """Non-blocking Telegram->Discord mirror worker (dedup + rate-limit aware)."""

    def __init__(
        self,
        *,
        webhooks: WebhookResolver | None = None,
        store: MirroredMessageStore | None = None,
        routing: dict[str, str] | None = None,
        queue_size: int = QUEUE_MAXSIZE,
        send: Any = None,
        dlq: DeadLetterStore | None = None,
        bot_send: Any = None,
        channels: dict[str, str] | None = None,
        transport: DiscordTransport | None = None,
        filter_service: bool = True,
    ) -> None:
        self._webhooks = webhooks or WebhookResolver()
        self._store = store or MirroredMessageStore()
        self._routing = routing if routing is not None else load_routing()
        self._send = send or _post_webhook
        self._bot_send = bot_send or _post_bot
        self._channels = channels if channels is not None else load_channel_map()
        self._dlq = dlq or DeadLetterStore()
        #: Self-healing egress: circuit breaker + 429 backoff + webhook->bot fallback.
        self._transport = transport or DiscordTransport(send=self._send, bot_send=self._bot_send)
        #: Telegram service/banner noise is dropped before it can reach Discord.
        self._filter_service = bool(filter_service)
        self._service_skipped = 0
        self._queue: asyncio.Queue[dict[str, Any]] = asyncio.Queue(maxsize=queue_size)
        self._worker_task: asyncio.Task | None = None
        self._sweep_task: asyncio.Task | None = None
        self._bucket: dict[str, dict[str, float]] = {}

    @property
    def configured(self) -> bool:
        return self._webhooks.configured()

    def route(self, tg_chat_id: Any) -> str | None:
        return self._routing.get(str(tg_chat_id))

    def build_payload(
        self, text: str, *, key: str, image_bytes: bytes | None = None
    ) -> tuple[dict[str, Any], dict[str, Any] | None]:
        """Build a Discord webhook payload (data, files)."""
        label, _color = KEY_META.get(key, (key, COLOR_DAILY))
        color = color_for(key, text)
        content = str(text or "").strip()
        if len(content) > MAX_CONTENT:
            content = content[: MAX_CONTENT - 3] + "…"
        embed: dict[str, Any] = {
            "title": label,
            "description": content[:MAX_DESC],
            "color": color,
            "footer": {"text": footer_text()},
        }
        files = None
        if image_bytes and len(image_bytes) <= MAX_IMAGE_BYTES:
            embed["image"] = {"url": "attachment://scorecard.png"}
            files = {"file": ("scorecard.png", io.BytesIO(image_bytes), "image/png")}
        return {"content": "", "embeds": [embed]}, files

    @staticmethod
    def _read_media(path: str) -> bytes | None:
        """Read a media file for upload (opt-in). Skips missing/>cap with an explicit log."""
        from pathlib import Path

        try:
            p = Path(path)
            if not p.exists():
                logger.warning("discord_mirror: media missing, skipping: %s", path)
                return None
            size = p.stat().st_size
            if size > MEDIA_MAX_BYTES:
                logger.warning("discord_mirror: media >%dMiB, skipping: %s (%d bytes)",
                               MEDIA_MAX_BYTES // (1024 * 1024), path, size)
                return None
            return p.read_bytes()
        except Exception as exc:  # noqa: BLE001
            logger.warning("discord_mirror: media read failed, skipping: %s: %s", path, exc)
            return None

    def enqueue(
        self,
        tg_chat_id: Any,
        tg_message_id: Any,
        text: str,
        *,
        image_bytes: bytes | None = None,
        image_path: str | None = None,
    ) -> bool:
        """Non-blocking enqueue; returns False when skipped/undeliverable.

        Telegram service/banner events are dropped here (default ON) so they can
        never be ingested or mirrored, whatever the caller does.
        """
        if self._filter_service and is_service_event(text):
            self._service_skipped += 1
            return False
        key = self.route(tg_chat_id)
        if image_bytes is None and image_path and UPLOAD_MEDIA:
            image_bytes = self._read_media(image_path)
        if not key:
            return False
        url = self._webhooks.url_for(key)
        ch_id = self._channels.get(key, "")
        # A dead/missing webhook must never drop a live call: fall back to the bot sender.
        if not url and not (ch_id and BOT_TOKEN):
            return False
        if self._store.already_mirrored(tg_chat_id, tg_message_id):
            return False
        data, files = self.build_payload(text, key=key, image_bytes=image_bytes)
        try:
            self._queue.put_nowait(
                {"key": key, "url": url, "channel_id": ch_id, "data": data, "files": files,
                 "text": text, "tg_chat_id": str(tg_chat_id), "tg_message_id": int(tg_message_id)}
            )
        except asyncio.QueueFull:
            # Never drop: persist to the durable dead-letter queue for later retry.
            self._dlq.add(tg_chat_id=tg_chat_id, tg_message_id=tg_message_id, key=key,
                          url=url, text=text, reason="queue_full")
            logger.warning("discord_mirror: queue full -> dead-letter %s/%s", tg_chat_id, tg_message_id)
            return False
        return True

    async def start(self) -> None:
        if self._worker_task is None or self._worker_task.done():
            self._worker_task = asyncio.create_task(self._worker())
        if self._sweep_task is None or self._sweep_task.done():
            self._sweep_task = asyncio.create_task(self._sweep_loop())

    async def _sweep_loop(self, interval: float = 60.0) -> None:
        """Periodically drain the dead-letter queue so a short outage self-heals."""
        while True:
            await asyncio.sleep(interval)
            with contextlib.suppress(Exception):
                await self.retry_dead_letters()

    async def stop(self) -> None:
        for task in (self._worker_task, self._sweep_task):
            if task is not None:
                task.cancel()
                with contextlib.suppress(asyncio.CancelledError, Exception):
                    await task
        self._worker_task = None
        self._sweep_task = None



    async def _worker(self) -> None:
        while True:
            item = await self._queue.get()
            try:
                await self._deliver(item)
            except Exception as exc:  # noqa: BLE001 - never kill the worker
                logger.warning("discord_mirror: deliver failed: %s", exc)
            finally:
                self._queue.task_done()

    async def _deliver(self, item: dict[str, Any]) -> None:
        """Deliver one queue item via the hardened transport (breaker + backoff + fallback)."""
        url = str(item.get("url") or "")
        ch_id = str(item.get("channel_id") or "")
        result = await self._transport.send(
            data=item["data"], files=item["files"], url=url, channel_id=ch_id,
            key=item.get("key", ""),
        )
        if result.ok:
            self._store.record(
                item["tg_chat_id"], item["tg_message_id"],
                discord_message_id=result.message_id,
            )
            if result.used_bot_fallback:
                logger.info("discord_mirror: %s delivered via bot fallback", item.get("key"))
            return
        self._dlq.add(
            tg_chat_id=item.get("tg_chat_id"), tg_message_id=item.get("tg_message_id"),
            key=item.get("key", ""), url=url, text=item.get("text", ""),
            reason=result.reason or f"http_{result.status}",
        )
        logger.warning("discord_mirror: dead-lettered %s (%s)", item.get("key"), result.reason)

    async def retry_dead_letters(self, limit: int = 50) -> int:
        """Drain pending dead-letter rows through the transport (safe to call on a timer)."""
        sent = 0
        for row in self._dlq.pending(limit):
            row_id, chat_id, msg_id, key, url, text, _attempts = row
            data, files = self.build_payload(text, key=key)
            result = await self._transport.send(data=data, files=files, url=url, key=key)
            if result.ok:
                self._store.record(chat_id, msg_id, discord_message_id=result.message_id)
                self._dlq.mark_attempt(row_id, ok=True)
                sent += 1
            else:
                self._dlq.mark_attempt(row_id, ok=False)
        if sent:
            logger.info("discord_mirror: drained %d dead-letter message(s)", sent)
        return sent

    def transport_stats(self) -> dict[str, Any]:
        """Runtime telemetry for the cockpit health/status card.

        Exposes circuit-breaker state, 429/5xx retry counts, webhook-to-bot
        fallbacks, DLQ backlog and the service-filter counter. Never raises.
        """
        try:
            mirrored = self._store.count()
        except Exception:  # noqa: BLE001 - telemetry must never raise
            mirrored = -1
        try:
            dlq_pending = self._dlq.count()
        except Exception:  # noqa: BLE001
            dlq_pending = -1
        transport = self._transport.stats()
        breaker = transport.get("breaker", {})
        return {
            "transport": transport,
            "counters": transport.get("counters", {}),
            "breaker": breaker,
            "breaker_open": list(breaker.get("open", [])),
            "breaker_trips": int(breaker.get("trips", 0)),
            "service_skipped": self._service_skipped,
            "service_filter": self._filter_service,
            "dlq_pending": dlq_pending,
            "mirrored_records": mirrored,
            "webhooks_configured": self._webhooks.configured(),
            "routes": len(self._routing),
            "channels": len(self._channels),
            "queue_depth": self._queue.qsize(),
        }

    @staticmethod
    def _discord_id(body: str) -> str:
        try:
            import json

            return str((json.loads(body) or {}).get("id", "") or "")
        except Exception:  # noqa: BLE001
            return ""

    async def _wait_if_limited(self, url: str) -> None:
        bucket = self._bucket.get(url)
        if bucket and bucket.get("remaining", 1) <= 0:
            wait = float(bucket.get("reset_after", 0.0))
            if wait > 0:
                await asyncio.sleep(wait + random.uniform(0, 0.25))

    def _update_bucket(self, url: str, headers: dict[str, str]) -> None:
        remaining = headers.get("x-ratelimit-remaining")
        reset_after = headers.get("x-ratelimit-reset-after")
        if remaining is None and reset_after is None:
            return
        try:
            rem = float(remaining) if remaining is not None else 1.0
        except (TypeError, ValueError):
            rem = 1.0
        try:
            reset = float(reset_after) if reset_after is not None else 0.0
        except (TypeError, ValueError):
            reset = 0.0
        self._bucket[url] = {"remaining": rem, "reset_after": reset}


# --------------------------------------------------------------------------- #
# Process-level registry so health/status endpoints can read live telemetry
# --------------------------------------------------------------------------- #
_live_mirror: DiscordMirror | None = None


def set_live_mirror(mirror: DiscordMirror | None) -> None:
    """Register the running mirror so status endpoints can report its telemetry."""
    global _live_mirror
    _live_mirror = mirror


def get_live_mirror() -> DiscordMirror | None:
    """The registered mirror, or ``None`` when the desk agent has not started one."""
    return _live_mirror


def mirror_telemetry() -> dict[str, Any]:
    """Safe telemetry snapshot for health payloads.

    Returns ``{"running": False, ...}`` when no mirror is registered. Never raises:
    a broken or half-closed store must never take down a health probe.
    """
    mirror = _live_mirror
    if mirror is None:
        return {"running": False, "configured": False}
    try:
        stats = mirror.transport_stats()
    except Exception as exc:  # noqa: BLE001 - telemetry must never break health
        logger.debug("discord_mirror: telemetry snapshot failed: %s", exc)
        return {"running": True, "configured": False, "error": str(exc)[:120]}
    return {"running": True, "configured": bool(mirror.configured), **stats}


__all__ = [
    "COLOR_ALERT",
    "COLOR_DAILY",
    "COLOR_KRAKEN",
    "COLOR_LIVE_CALL",
    "COLOR_LOSS",
    "COLOR_WIN",
    "DeadLetterStore",
    "DiscordMirror",
    "FOOTER",
    "KEY_META",
    "LEDGER_KRAKEN",
    "LEDGER_MIRROR_NAMESPACE",
    "LEDGER_NORMAL",
    "MirroredMessageStore",
    "WEBHOOK_KEYS",
    "WebhookResolver",
    "color_for",
    "detect_outcome",
    "footer_text",
    "ledger_dedup_key",
    "ledger_prefix",
    "load_channel_map",
    "load_routing",
    "mask_url",
    "get_live_mirror",
    "mirror_telemetry",
    "set_live_mirror",
]

