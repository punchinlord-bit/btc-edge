"""Durable, non-blocking Discord delivery for the three Black Pearl member streams.

Streams (stream key -> Discord channel):

* ``live_calls``     -> ⚔️ primary-calls   (Black Pearl / whale calls + exits)
* ``kraken_live``    -> 🐙 kraken-live-calls (Kraken picks, scale-ins, flips)
* ``pnl_scorecards`` -> 🏆 pnl-scorecards  (every settled Whale + Kraken scorecard)

Design
------
* :meth:`StreamPublisher.publish` is **synchronous and non-blocking**: it
  sanitizes the embed, claims a row in ``discord_delivery_log`` (one small SQLite
  write) and ``put_nowait``s onto an ``asyncio.Queue``. No network I/O ever runs
  on the caller's (trading) path.
* ``discord_delivery_log`` is SEPARATE from the Telegram dedup table
  (``mirrored_messages``): one row per ``(stream, event_key)``, status
  ``pending -> sent | failed -> dead``, with the Discord message id, webhook id,
  attempts and last error. A row is marked ``sent`` only after Discord returns
  2xx — never at enqueue time.
* Delivery goes through :class:`btc_edge.discord_transport.DiscordTransport`
  (429 ``retry_after``, 5xx exponential backoff + jitter, circuit breaker,
  webhook -> bot fallback). On top of that the worker honours the per-webhook
  ``X-RateLimit-Remaining`` / ``X-RateLimit-Reset-After`` bucket proactively.
* Failures are re-driven durably with exponential delay (survives restarts);
  after :data:`MAX_DELIVERY_ATTEMPTS` the row goes ``dead`` and ONE alert is
  posted to ``DISCORD_WEBHOOK_ADMIN_TELEMETRY`` (never a member channel).
* A watchdog restarts a crashed or wedged worker.
* Re-publishing an event whose content changed EDITS the original message in
  place (``PATCH``) instead of posting a duplicate.
"""

from __future__ import annotations

import asyncio
import contextlib
import hashlib
import json
import logging
import os
import re
import sqlite3
import threading
import time
from collections.abc import Awaitable, Callable
from pathlib import Path
from typing import Any

from btc_edge.discord_transport import API_BASE, DiscordTransport, mask_url

logger = logging.getLogger(__name__)

STREAM_LIVE_CALLS = "live_calls"
STREAM_KRAKEN = "kraken_live"
STREAM_SCORECARDS = "pnl_scorecards"
STREAMS = (STREAM_LIVE_CALLS, STREAM_KRAKEN, STREAM_SCORECARDS)

#: Expected channel per stream (startup binding check compares the webhook's
#: real ``channel_id`` against these).
EXPECTED_CHANNELS: dict[str, str] = {
    STREAM_LIVE_CALLS: os.getenv("DISCORD_CHANNEL_LIVE_CALLS", "1579416062250844234"),
    STREAM_KRAKEN: os.getenv("DISCORD_CHANNEL_KRAKEN_LIVE", "1579834875865858188"),
    STREAM_SCORECARDS: os.getenv("DISCORD_CHANNEL_PNL_SCORECARDS", "1579416099714367569"),
}
ENV_WEBHOOK = {
    STREAM_LIVE_CALLS: "DISCORD_WEBHOOK_LIVE_CALLS",
    STREAM_KRAKEN: "DISCORD_WEBHOOK_KRAKEN_LIVE",
    STREAM_SCORECARDS: "DISCORD_WEBHOOK_PNL_SCORECARDS",
}
ADMIN_WEBHOOK_ENV = "DISCORD_WEBHOOK_ADMIN_TELEMETRY"

DB_PATH = os.getenv("DISCORD_DELIVERY_DB", "data/discord_mirror.db")
WEBHOOK_DB_PATH = "data/discord_webhooks.db"
QUEUE_MAXSIZE = 1000
MAX_DELIVERY_ATTEMPTS = int(os.getenv("DISCORD_MAX_DELIVERY_ATTEMPTS", "8"))
REDRIVE_BASE_SEC = 15.0
REDRIVE_CAP_SEC = 900.0
WATCHDOG_SEC = 15.0
WEDGED_SEC = 120.0

# Discord hard limits.
LIM_CONTENT = 2000
LIM_TITLE = 256
LIM_DESC = 4096
LIM_FIELDS = 25
LIM_FIELD_NAME = 256
LIM_FIELD_VALUE = 1024
LIM_FOOTER = 2048
LIM_AUTHOR = 256
LIM_EMBEDS = 10
LIM_EMBED_TOTAL = 6000

_MASS_MENTION = re.compile(r"@(everyone|here)", re.I)
_WEBHOOK_RE = re.compile(r"/webhooks/(\d+)/([\w-]+)")

__all__ = [
    "DeliveryLog",
    "EXPECTED_CHANNELS",
    "STREAMS",
    "STREAM_KRAKEN",
    "STREAM_LIVE_CALLS",
    "STREAM_SCORECARDS",
    "StreamPublisher",
    "get_stream_publisher",
    "publish",
    "resolve_bindings",
    "sanitize_payload",
]


# --------------------------------------------------------------------------- #
# Sanitization
# --------------------------------------------------------------------------- #
def _clip(text: Any, limit: int) -> str:
    s = _MASS_MENTION.sub("@​\\1", str(text if text is not None else ""))
    return s if len(s) <= limit else s[: limit - 1] + "…"


def _sanitize_embed(embed: dict[str, Any]) -> dict[str, Any]:
    e: dict[str, Any] = {}
    budget = LIM_EMBED_TOTAL

    def take(text: Any, limit: int) -> str:
        nonlocal budget
        out = _clip(text, max(1, min(limit, budget)))
        budget -= len(out)
        return out

    if embed.get("title"):
        e["title"] = take(embed["title"], LIM_TITLE)
    if embed.get("author", {}).get("name"):
        e["author"] = {"name": take(embed["author"]["name"], LIM_AUTHOR)}
    if embed.get("footer", {}).get("text"):
        e["footer"] = {"text": take(embed["footer"]["text"], LIM_FOOTER)}
    fields = []
    for f in list(embed.get("fields") or [])[:LIM_FIELDS]:
        if budget < 4:
            break
        name = take(f.get("name") or "​", LIM_FIELD_NAME) or "​"
        value = take(f.get("value") or "—", LIM_FIELD_VALUE) or "—"
        fields.append({"name": name, "value": value, "inline": bool(f.get("inline"))})
    if fields:
        e["fields"] = fields
    if embed.get("description") and budget > 1:
        e["description"] = take(embed["description"], LIM_DESC)
    for k in ("color", "timestamp", "url", "image", "thumbnail"):
        if embed.get(k) is not None:
            e[k] = embed[k]
    if "url" in e and not str(e["url"]).startswith(("http://", "https://")):
        e.pop("url")
    return e


def sanitize_payload(payload: dict[str, Any]) -> dict[str, Any]:
    """Clamp a webhook payload to Discord's limits and disable every mention."""
    out: dict[str, Any] = {}
    if payload.get("content"):
        out["content"] = _clip(payload["content"], LIM_CONTENT)
    embeds = [_sanitize_embed(e) for e in list(payload.get("embeds") or [])[:LIM_EMBEDS] if e]
    if embeds:
        out["embeds"] = embeds
    for k in ("username", "avatar_url"):
        if payload.get(k):
            out[k] = str(payload[k])[:80]
    out["allowed_mentions"] = {"parse": []}
    return out


def payload_digest(payload: dict[str, Any]) -> str:
    """Stable digest that ignores the timestamp (so a re-send of the same card is a no-op)."""
    clean = json.loads(json.dumps(payload, sort_keys=True, default=str))
    for e in clean.get("embeds", []) or []:
        e.pop("timestamp", None)
    return hashlib.sha256(json.dumps(clean, sort_keys=True).encode()).hexdigest()[:24]


# --------------------------------------------------------------------------- #
# Delivery log
# --------------------------------------------------------------------------- #
class DeliveryLog:
    """SQLite ``discord_delivery_log`` — the Discord-side source of truth."""

    def __init__(self, path: str = DB_PATH) -> None:
        Path(path).parent.mkdir(parents=True, exist_ok=True)
        self._lock = threading.Lock()
        self._conn = sqlite3.connect(path, check_same_thread=False, timeout=10)
        self._conn.execute("PRAGMA journal_mode=WAL")
        self._conn.execute("PRAGMA busy_timeout=10000")
        self._conn.execute(
            "CREATE TABLE IF NOT EXISTS discord_delivery_log ("
            " id INTEGER PRIMARY KEY AUTOINCREMENT,"
            " stream TEXT NOT NULL, event_key TEXT NOT NULL,"
            " channel_id TEXT, webhook_id TEXT, discord_message_id TEXT, via TEXT,"
            " status TEXT NOT NULL DEFAULT 'pending',"
            " attempts INTEGER NOT NULL DEFAULT 0, last_error TEXT,"
            " payload_json TEXT, digest TEXT, origin TEXT DEFAULT 'live',"
            " source_ts REAL, created_at REAL, sent_at REAL, next_attempt_at REAL,"
            " UNIQUE(stream, event_key))"
        )
        self._conn.execute(
            "CREATE INDEX IF NOT EXISTS ix_ddl_status ON discord_delivery_log(status, next_attempt_at)"
        )
        self._conn.commit()

    def _q(self, sql: str, args: tuple = ()) -> list[tuple]:
        with self._lock:
            cur = self._conn.execute(sql, args)
            rows = cur.fetchall()
            self._conn.commit()
            return rows

    def get(self, stream: str, key: str) -> dict[str, Any] | None:
        rows = self._q(
            "SELECT status, digest, discord_message_id, via, webhook_id, channel_id, attempts"
            " FROM discord_delivery_log WHERE stream=? AND event_key=?", (stream, key))
        if not rows:
            return None
        st, dg, mid, via, wid, ch, att = rows[0]
        return {"status": st, "digest": dg, "discord_message_id": mid, "via": via,
                "webhook_id": wid, "channel_id": ch, "attempts": att}

    def claim(self, *, stream: str, key: str, payload: dict[str, Any], digest: str,
              channel_id: str, origin: str = "live", source_ts: float | None = None,
              status: str = "pending") -> bool:
        """Insert a ``pending`` row; False when the event is already known.

        The backfill claims with ``status='backfill_pending'`` so the live
        engine's re-drive loop (a different process) never delivers it too.
        """
        now = time.time()
        with self._lock:
            cur = self._conn.execute(
                "INSERT OR IGNORE INTO discord_delivery_log"
                " (stream, event_key, channel_id, status, payload_json, digest, origin,"
                "  source_ts, created_at, next_attempt_at)"
                " VALUES (?,?,?,?,?,?,?,?,?,?)",
                (stream, key, channel_id, status, json.dumps(payload, default=str), digest,
                 origin, source_ts, now, now),
            )
            self._conn.commit()
            return cur.rowcount == 1

    def set_update(self, stream: str, key: str, payload: dict[str, Any], digest: str) -> None:
        """Record a newer payload for an already-sent event (edit pending)."""
        self._q("UPDATE discord_delivery_log SET payload_json=?, digest=?, status='edit_pending',"
                " next_attempt_at=? WHERE stream=? AND event_key=?",
                (json.dumps(payload, default=str), digest, time.time(), stream, key))

    def mark_sent(self, stream: str, key: str, *, message_id: str, via: str,
                  webhook_id: str, channel_id: str) -> None:
        self._q("UPDATE discord_delivery_log SET status='sent', discord_message_id=COALESCE(NULLIF(?,''),"
                " discord_message_id), via=?, webhook_id=?, channel_id=?, sent_at=?, last_error=NULL,"
                " attempts=attempts+1 WHERE stream=? AND event_key=?",
                (message_id, via, webhook_id, channel_id, time.time(), stream, key))

    def mark_failed(self, stream: str, key: str, error: str) -> tuple[int, bool]:
        """Bump attempts; returns ``(attempts, now_dead)``."""
        rows = self._q("SELECT attempts, status FROM discord_delivery_log WHERE stream=? AND event_key=?",
                       (stream, key))
        attempts = (rows[0][0] if rows else 0) + 1
        was_edit = bool(rows and rows[0][1] == "edit_pending")
        dead = attempts >= MAX_DELIVERY_ATTEMPTS
        delay = min(REDRIVE_CAP_SEC, REDRIVE_BASE_SEC * (2 ** (attempts - 1)))
        status = ("sent" if was_edit else "dead") if dead else ("edit_pending" if was_edit else "failed")
        self._q("UPDATE discord_delivery_log SET status=?, attempts=?, last_error=?, next_attempt_at=?"
                " WHERE stream=? AND event_key=?",
                (status, attempts, str(error)[:300], time.time() + delay, stream, key))
        return attempts, dead and not was_edit

    def due(self, limit: int = 50) -> list[tuple[str, str, dict[str, Any]]]:
        rows = self._q(
            "SELECT stream, event_key, payload_json FROM discord_delivery_log"
            " WHERE status IN ('pending','failed','edit_pending') AND COALESCE(next_attempt_at,0)<=?"
            " ORDER BY COALESCE(source_ts, created_at) LIMIT ?", (time.time(), limit))
        return [(s, k, json.loads(p or "{}")) for s, k, p in rows]

    def stats(self) -> dict[str, dict[str, int]]:
        out: dict[str, dict[str, int]] = {}
        for stream, status, n in self._q(
                "SELECT stream, status, COUNT(*) FROM discord_delivery_log GROUP BY 1,2"):
            out.setdefault(stream, {})[status] = n
        return out


# --------------------------------------------------------------------------- #
# Webhook bindings
# --------------------------------------------------------------------------- #
def resolve_bindings(env: Any = None) -> dict[str, dict[str, str]]:
    """``stream -> {url, channel_id, webhook_id}``. ``.env`` wins, then ``discord_webhooks.db``."""
    source = os.environ if env is None else env
    db: dict[str, tuple[str, str]] = {}
    with contextlib.suppress(Exception):
        if Path(WEBHOOK_DB_PATH).exists():
            con = sqlite3.connect(f"file:{WEBHOOK_DB_PATH}?mode=ro", uri=True)
            for key, url, ch in con.execute("SELECT key, url, channel_id FROM discord_webhooks"):
                db[str(key)] = (str(url or ""), str(ch or ""))
            con.close()
    out: dict[str, dict[str, str]] = {}
    for stream in STREAMS:
        url = str(source.get(ENV_WEBHOOK[stream], "") or "").strip() or db.get(stream, ("", ""))[0]
        m = _WEBHOOK_RE.search(url)
        out[stream] = {
            "url": url,
            "channel_id": EXPECTED_CHANNELS[stream] or db.get(stream, ("", ""))[1],
            "webhook_id": m.group(1) if m else "",
        }
    admin = str(source.get(ADMIN_WEBHOOK_ENV, "") or "").strip()
    m = _WEBHOOK_RE.search(admin)
    out["admin_telemetry"] = {"url": admin, "channel_id": "", "webhook_id": m.group(1) if m else ""}
    return out


async def _webhook_request(method: str, url: str, payload: dict[str, Any] | None
                           ) -> tuple[int, dict[str, str], str]:
    import httpx

    async with httpx.AsyncClient(timeout=5.0) as cli:
        resp = await cli.request(method, url, json=payload)
        return resp.status_code, dict(resp.headers), resp.text


# --------------------------------------------------------------------------- #
# Publisher
# --------------------------------------------------------------------------- #
class StreamPublisher:
    """Queue-backed publisher for the member streams (see module docstring)."""

    def __init__(
        self,
        *,
        log: DeliveryLog | None = None,
        bindings: dict[str, dict[str, str]] | None = None,
        transport: DiscordTransport | None = None,
        request: Callable[..., Awaitable[tuple[int, dict[str, str], str]]] | None = None,
        sleep: Callable[[float], Awaitable[None]] | None = None,
        pace_sec: float = 0.0,
    ) -> None:
        self.log = log or DeliveryLog()
        self.bindings = bindings if bindings is not None else resolve_bindings()
        self._request = request or _webhook_request
        self.transport = transport or DiscordTransport(
            send=lambda u, d, f=None: self._request("POST", u, d))
        self._sleep = sleep or asyncio.sleep
        self.pace_sec = float(pace_sec)
        self._queue: asyncio.Queue[tuple[str, str]] | None = None
        self._inflight: set[tuple[str, str]] = set()
        self._buckets: dict[str, tuple[float, float]] = {}  # url -> (remaining, reset_at)
        self._worker: asyncio.Task | None = None
        self._watchdog: asyncio.Task | None = None
        self._redrive: asyncio.Task | None = None
        self._last_progress = time.monotonic()
        self.counters = {"published": 0, "sent": 0, "edited": 0, "failed": 0, "dead": 0,
                         "skipped_dup": 0, "worker_restarts": 0}

    # -- enqueue (sync, non-blocking) ---------------------------------------
    def publish(self, stream: str, event_key: str, embed: dict[str, Any] | None, *,
                content: str = "", edit: bool = True, origin: str = "live",
                source_ts: float | None = None) -> bool:
        """Claim + enqueue one card. Never raises, never awaits the network."""
        try:
            if stream not in STREAMS or not event_key or not embed:
                return False
            payload = sanitize_payload({"content": content, "embeds": [embed]})
            digest = payload_digest(payload)
            ch = self.bindings.get(stream, {}).get("channel_id", "")
            if not self.log.claim(stream=stream, key=event_key, payload=payload, digest=digest,
                                  channel_id=ch, origin=origin, source_ts=source_ts):
                row = self.log.get(stream, event_key) or {}
                if row.get("digest") == digest or not edit or row.get("status") == "dead":
                    self.counters["skipped_dup"] += 1
                    return False
                if row.get("status") in ("sent", "edit_pending"):
                    self.log.set_update(stream, event_key, payload, digest)
                # pending/failed rows already carry an older payload: replace it.
                elif row.get("status") in ("pending", "failed"):
                    self.log._q("UPDATE discord_delivery_log SET payload_json=?, digest=?"
                                " WHERE stream=? AND event_key=?",
                                (json.dumps(payload, default=str), digest, stream, event_key))
            self.counters["published"] += 1
            self._kick(stream, event_key)
            return True
        except Exception as exc:  # noqa: BLE001 - a Discord hiccup must never touch trading
            logger.warning("discord streams: publish failed (%s/%s): %s", stream, event_key, exc)
            return False

    def _kick(self, stream: str, key: str) -> None:
        try:
            asyncio.get_running_loop()
        except RuntimeError:
            return  # no loop here: the durable re-drive loop will deliver it
        self._ensure_started()
        if (stream, key) in self._inflight or self._queue is None:
            return
        try:
            self._queue.put_nowait((stream, key))
            self._inflight.add((stream, key))
        except asyncio.QueueFull:
            logger.warning("discord streams: queue full; %s/%s left for re-drive", stream, key)

    # -- lifecycle ------------------------------------------------------------
    def _ensure_started(self) -> None:
        if self._queue is None:
            self._queue = asyncio.Queue(maxsize=QUEUE_MAXSIZE)
        if self._worker is None or self._worker.done():
            self._worker = asyncio.create_task(self._work(), name="discord-streams-worker")
        if self._watchdog is None or self._watchdog.done():
            self._watchdog = asyncio.create_task(self._watch(), name="discord-streams-watchdog")
        if self._redrive is None or self._redrive.done():
            self._redrive = asyncio.create_task(self._redrive_loop(), name="discord-streams-redrive")

    async def start(self, *, verify: bool = True) -> dict[str, Any]:
        self._ensure_started()
        report = await self.verify_bindings() if verify else {}
        return report

    async def stop(self) -> None:
        for t in (self._watchdog, self._redrive, self._worker):
            if t is not None:
                t.cancel()
                with contextlib.suppress(asyncio.CancelledError, Exception):
                    await t
        self._worker = self._watchdog = self._redrive = None

    async def drain(self, timeout: float = 60.0) -> None:
        """Wait until the in-memory queue is empty (tests / backfill)."""
        end = time.monotonic() + timeout
        while self._queue is not None and (self._queue.qsize() or self._inflight):
            if time.monotonic() > end:
                break
            await asyncio.sleep(0.05)

    async def _watch(self) -> None:
        while True:
            await asyncio.sleep(WATCHDOG_SEC)
            try:
                wedged = (self._queue is not None and self._queue.qsize() > 0
                          and time.monotonic() - self._last_progress > WEDGED_SEC)
                if self._worker is None or self._worker.done() or wedged:
                    if self._worker is not None and not self._worker.done():
                        self._worker.cancel()
                    self.counters["worker_restarts"] += 1
                    logger.warning("discord streams: worker %s — restarting",
                                   "wedged" if wedged else "stopped")
                    self._inflight.clear()
                    self._last_progress = time.monotonic()
                    self._worker = asyncio.create_task(self._work(), name="discord-streams-worker")
                    await self._requeue_due()
            except Exception as exc:  # noqa: BLE001
                logger.warning("discord streams: watchdog error: %s", exc)

    async def _redrive_loop(self) -> None:
        await self._requeue_due()
        while True:
            await asyncio.sleep(REDRIVE_BASE_SEC)
            with contextlib.suppress(Exception):
                await self._requeue_due()

    async def _requeue_due(self) -> None:
        for stream, key, _payload in self.log.due(limit=100):
            self._kick(stream, key)

    async def _work(self) -> None:
        assert self._queue is not None
        while True:
            stream, key = await self._queue.get()
            try:
                await self._deliver(stream, key)
            except Exception as exc:  # noqa: BLE001 - never kill the worker
                logger.warning("discord streams: deliver crashed (%s/%s): %s", stream, key, exc)
            finally:
                self._inflight.discard((stream, key))
                self._last_progress = time.monotonic()
                self._queue.task_done()
            if self.pace_sec:
                await self._sleep(self.pace_sec)

    # -- delivery -------------------------------------------------------------
    async def _bucket_wait(self, url: str) -> None:
        rem, reset_at = self._buckets.get(url, (1.0, 0.0))
        wait = reset_at - time.monotonic()
        if rem <= 0 and wait > 0:
            await self._sleep(min(wait, 30.0) + 0.05)

    def _bucket_update(self, url: str, headers: dict[str, str]) -> None:
        h = {k.lower(): v for k, v in (headers or {}).items()}
        try:
            rem = float(h.get("x-ratelimit-remaining", "1"))
            reset_after = float(h.get("x-ratelimit-reset-after", "0"))
        except (TypeError, ValueError):
            return
        self._buckets[url] = (rem, time.monotonic() + reset_after)

    async def _deliver(self, stream: str, key: str) -> None:
        row = self.log.get(stream, key)
        if row is None or row["status"] in ("sent", "dead", "backfill_pending"):
            return
        rows = self.log._q("SELECT payload_json FROM discord_delivery_log WHERE stream=? AND event_key=?",
                           (stream, key))
        payload = json.loads(rows[0][0] or "{}") if rows else {}
        b = self.bindings.get(stream, {})
        url, ch, wid = b.get("url", ""), b.get("channel_id", ""), b.get("webhook_id", "")
        if row["status"] == "edit_pending" and row.get("discord_message_id"):
            await self._edit(stream, key, row, payload, url)
            return
        await self._bucket_wait(url)
        result = await self.transport.send(data=payload, url=_with_wait(url), channel_id=ch, key=stream)
        if url:
            self._bucket_update(url, result.headers)
        if result.ok:
            via = "bot" if result.used_bot_fallback or not url else "webhook"
            self.log.mark_sent(stream, key, message_id=result.message_id, via=via,
                               webhook_id="" if via == "bot" else wid, channel_id=ch)
            self.counters["sent"] += 1
            return
        self.counters["failed"] += 1
        attempts, dead = self.log.mark_failed(stream, key, result.reason or f"http_{result.status}")
        logger.warning("discord streams: %s/%s failed (%s, attempt %d)", stream, key,
                       result.reason, attempts)
        if dead:
            self.counters["dead"] += 1
            await self._dead_letter_alert(stream, key, result.reason or f"http_{result.status}", attempts)

    async def _edit(self, stream: str, key: str, row: dict[str, Any], payload: dict[str, Any],
                    url: str) -> None:
        mid = row["discord_message_id"]
        try:
            if row.get("via") == "webhook" and url:
                await self._bucket_wait(url)
                status, headers, body = await self._request(
                    "PATCH", f"{url.split('?')[0]}/messages/{mid}", payload)
                self._bucket_update(url, headers)
            else:
                import httpx

                token = os.getenv("DISCORD_BOT_TOKEN", "").strip()
                async with httpx.AsyncClient(timeout=5.0) as cli:
                    r = await cli.patch(f"{API_BASE}/channels/{row['channel_id']}/messages/{mid}",
                                        json=payload, headers={"Authorization": f"Bot {token}"})
                status, body = r.status_code, r.text
        except Exception as exc:  # noqa: BLE001
            status, body = 0, str(exc)
        if status in (200, 204):
            self.log._q("UPDATE discord_delivery_log SET status='sent', last_error=NULL"
                        " WHERE stream=? AND event_key=?", (stream, key))
            self.counters["edited"] += 1
        else:
            self.log.mark_failed(stream, key, f"edit_http_{status}: {str(body)[:120]}")

    async def _dead_letter_alert(self, stream: str, key: str, reason: str, attempts: int) -> None:
        admin = self.bindings.get("admin_telemetry", {}).get("url", "")
        if not admin:
            logger.error("discord streams: DEAD %s/%s (%s) and no admin webhook", stream, key, reason)
            return
        payload = sanitize_payload({"embeds": [{
            "title": "🛑 Discord delivery dead-lettered",
            "description": f"Stream **{stream}** · key `{key}`\nReason: `{reason}` after {attempts} attempts.",
            "color": 0xEF4444,
            "footer": {"text": "Black Pearl · discord_delivery_log"},
        }]})
        with contextlib.suppress(Exception):
            await self._request("POST", admin, payload)

    # -- startup binding check ------------------------------------------------
    async def verify_bindings(self) -> dict[str, Any]:
        """GET every stream webhook and log ``stream -> channel -> webhook`` (masked)."""
        report: dict[str, Any] = {}
        for stream in (*STREAMS, "admin_telemetry"):
            b = self.bindings.get(stream, {})
            url = b.get("url", "")
            if not url:
                report[stream] = {"status": "MISSING", "channel_id": b.get("channel_id", "")}
                logger.error("discord binding: %s -> %s -> <no webhook> (bot fallback only)",
                             stream, b.get("channel_id"))
                continue
            try:
                status, _h, body = await self._request("GET", url, None)
                real_ch = str((json.loads(body or "{}") or {}).get("channel_id") or "") if status == 200 else ""
            except Exception as exc:  # noqa: BLE001
                status, real_ch = 0, ""
                logger.debug("discord binding probe failed: %s", exc)
            expected = b.get("channel_id", "")
            ok = status == 200 and (not expected or real_ch == expected)
            report[stream] = {"status": status, "channel_id": real_ch or expected,
                              "webhook_id": b.get("webhook_id", ""), "bound_ok": ok}
            (logger.info if ok else logger.error)(
                "discord binding: %s -> %s -> webhook %s [HTTP %s%s]",
                stream, real_ch or expected, b.get("webhook_id") or mask_url(url), status,
                "" if ok else f", expected channel {expected}")
        return report

    def telemetry(self) -> dict[str, Any]:
        return {"counters": dict(self.counters), "log": self.log.stats(),
                "queue_depth": self._queue.qsize() if self._queue else 0,
                "worker_alive": bool(self._worker and not self._worker.done())}


def _with_wait(url: str) -> str:
    """``?wait=true`` so Discord returns the created message (its id) on POST."""
    if not url:
        return url
    return url if "wait=" in url else url + ("&" if "?" in url else "?") + "wait=true"


_publisher: StreamPublisher | None = None


def get_stream_publisher() -> StreamPublisher:
    global _publisher
    if _publisher is None:
        _publisher = StreamPublisher()
    return _publisher


def publish(stream: str, event_key: str, embed: dict[str, Any] | None, **kw: Any) -> bool:
    """Module-level fire-and-forget entry point for the live hooks."""
    from btc_edge.test_env import is_test_env

    if is_test_env() and _publisher is None:
        return False  # never touch production Discord from a pytest run
    return get_stream_publisher().publish(stream, event_key, embed, **kw)
