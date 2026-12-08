"""Live card lifecycle, pin reconciliation, and DLQ admin for the Black Pearl cockpit.

Builds on :mod:`discord_events` (deterministic ids) and :mod:`discord_transport`
(resilient egress). Everything here is dependency-injected so the whole surface is
unit testable with fakes and never touches the network in tests.

* :class:`LiveCardLedger` — SQLite ``event_id -> message_id`` map that makes
  "post once, edit thereafter" idempotent across restarts.
* :class:`LiveCardController` — applies a :class:`DeskEvent`: **posts** a new card,
  **edits it in place** when an authoritative transition changes the content, and
  reconciles the **pin** (bounded by Discord's 50-pin/channel limit, zero spam).
* :class:`DLQAdmin` — safe inspection / replay / purge of the durable dead-letter
  queue with dry-run + confirmation + audit logging.
"""

from __future__ import annotations

import json
import logging
import sqlite3
import time
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from btc_edge.discord_events import DeskEvent, LifecycleState, can_transition
from btc_edge.discord_transport import API_BASE, USER_AGENT, mask_url

logger = logging.getLogger(__name__)

CARD_DB_PATH = "data/discord_live_cards.db"
PIN_CAP = int(__import__("os").getenv("DISCORD_PIN_CAP", "50"))

FOOTER = "\U0001f3f4\u200d\u2620\ufe0f The Black Pearl \u00b7 15M BTC Desk"

__all__ = [
    "CARD_DB_PATH",
    "DLQ_AUDIT_PATH",
    "FOOTER",
    "PIN_CAP",
    "DLQAdmin",
    "DLQRow",
    "LiveCardController",
    "LiveCardLedger",
    "LiveCardOutcome",
    "LiveCardRecord",
    "build_card_payload",
]


def build_card_payload(event: DeskEvent, *, footer: str = FOOTER) -> dict[str, Any]:
    """Render a pirate-themed embed payload for a live card."""
    return {
        "content": "",
        "embeds": [
            {
                "title": str(event.title or "")[:256],
                "description": str(event.description or "").strip()[:4096],
                "color": event.resolved_color(),
                "footer": {"text": footer[:2048]},
            }
        ],
    }


async def _http(
    method: str,
    url: str,
    *,
    json_body: dict[str, Any] | None = None,
    headers: dict[str, str] | None = None,
    timeout: float = 5.0,
) -> tuple[int, dict[str, str], str]:
    import httpx

    async with httpx.AsyncClient(timeout=timeout) as cli:
        resp = await cli.request(method, url, json=json_body, headers=headers or {})
        return resp.status_code, dict(resp.headers), resp.text


@dataclass(slots=True)
class LiveCardRecord:
    event_id: str
    subject: str = ""
    route: str = ""
    channel_id: str = ""
    message_id: str = ""
    state: str = ""
    digest: str = ""
    pinned: int = 0
    created_at: float = 0.0
    updated_at: float = 0.0


class LiveCardLedger:
    """SQLite ``live_cards`` map: the anti-duplicate / edit-in-place memory."""

    def __init__(self, path: str = CARD_DB_PATH) -> None:
        parent = Path(path).parent
        if str(parent):
            parent.mkdir(parents=True, exist_ok=True)
        self._conn = sqlite3.connect(path, check_same_thread=False)
        self._conn.row_factory = sqlite3.Row
        self._conn.execute("PRAGMA journal_mode=WAL")
        self._conn.execute(
            "CREATE TABLE IF NOT EXISTS live_cards ("
            " event_id TEXT PRIMARY KEY, subject TEXT, route TEXT, channel_id TEXT,"
            " message_id TEXT, state TEXT, digest TEXT, pinned INTEGER DEFAULT 0,"
            " created_at REAL, updated_at REAL)"
        )
        self._conn.execute("CREATE INDEX IF NOT EXISTS ix_live_cards_subject ON live_cards(subject)")
        self._conn.commit()

    def get(self, event_id: str) -> LiveCardRecord | None:
        row = self._conn.execute(
            "SELECT * FROM live_cards WHERE event_id=?", (str(event_id),)
        ).fetchone()
        return LiveCardRecord(**dict(row)) if row else None

    def latest_for_subject(self, subject: str) -> LiveCardRecord | None:
        row = self._conn.execute(
            "SELECT * FROM live_cards WHERE subject=? ORDER BY updated_at DESC LIMIT 1",
            (str(subject),),
        ).fetchone()
        return LiveCardRecord(**dict(row)) if row else None

    def upsert(
        self, event_id: str, *, subject: str = "", route: str = "", channel_id: str = "",
        message_id: str | None = None, state: str = "", digest: str = "", pinned: int | None = None,
    ) -> None:
        now = time.time()
        existing = self.get(event_id)
        if existing is None:
            self._conn.execute(
                "INSERT INTO live_cards(event_id, subject, route, channel_id, message_id,"
                " state, digest, pinned, created_at, updated_at) VALUES (?,?,?,?,?,?,?,?,?,?)",
                (str(event_id), subject, route, channel_id, message_id or "", state, digest,
                 int(pinned or 0), now, now),
            )
        else:
            self._conn.execute(
                "UPDATE live_cards SET subject=?, route=?, channel_id=?, message_id=?, state=?,"
                " digest=?, pinned=COALESCE(?, pinned), updated_at=? WHERE event_id=?",
                (subject or existing.subject, route or existing.route,
                 channel_id or existing.channel_id, message_id or existing.message_id, state,
                 digest, pinned, now, str(event_id)),
            )
        self._conn.commit()

    def counts(self) -> dict[str, int]:
        total = int(self._conn.execute("SELECT COUNT(*) FROM live_cards").fetchone()[0])
        pinned = int(self._conn.execute("SELECT COUNT(*) FROM live_cards WHERE pinned=1").fetchone()[0])
        return {"cards": total, "pinned": pinned}

    def close(self) -> None:
        self._conn.close()


@dataclass(slots=True)
class LiveCardOutcome:
    """Result of applying one event to a live card."""

    action: str                       # posted | edited | duplicate | skipped | failed
    event_id: str = ""
    route: str = ""
    message_id: str = ""
    state: str = ""
    pinned: bool = False
    reason: str = ""

    @property
    def ok(self) -> bool:
        return self.action in ("posted", "edited", "duplicate")

    def as_dict(self) -> dict[str, Any]:
        return {
            "action": self.action, "route": self.route, "message_id": self.message_id,
            "state": self.state, "pinned": self.pinned, "reason": self.reason,
        }


class LiveCardController:
    """Post-once / edit-in-place / reconcile-pin controller for live cards.

    Idempotency contract
    --------------------
    * An **identical retry** produces the *same* ``event_id`` -> ledger hit -> the
      call is a no-op (``duplicate``), so reconnects/backfills never double-post.
    * A **content change** on the same ``subject`` produces a *new* ``event_id`` and
      is routed to the existing card as an in-place **edit** (``edited``).
    * A **terminal** card (settled/closed/archived) refuses further edits
      (``skipped``) so an out-of-order update cannot resurrect a closed trade.
    """

    def __init__(
        self,
        *,
        send: Callable[..., Awaitable[Any]],
        ledger: LiveCardLedger | None = None,
        channels: dict[str, str] | None = None,
        pin_cap: int = PIN_CAP,
        edit_fn: Callable[..., Awaitable[tuple[int, dict[str, str], str]]] | None = None,
        pin_fn: Callable[..., Awaitable[bool]] | None = None,
        bot_token: str | None = None,
        footer: str = FOOTER,
    ) -> None:
        import os

        self._send = send
        self._ledger = ledger or LiveCardLedger()
        self._channels = channels or {}
        self._pin_cap = max(0, int(pin_cap))
        self._edit_fn = edit_fn or self._default_edit
        self._pin_fn = pin_fn or self._default_pin
        self._bot_token = (
            bot_token if bot_token is not None else os.getenv("DISCORD_BOT_TOKEN", "")
        ).strip()
        self._footer = footer
        self._pin_counts: dict[str, int] = {}

    @property
    def ledger(self) -> LiveCardLedger:
        return self._ledger

    def route_channel(self, route: str) -> str:
        return self._channels.get(route, "")

    async def apply(
        self,
        event: DeskEvent,
        *,
        webhook_url: str = "",
        allow_edit: bool = True,
        pin: bool = False,
    ) -> LiveCardOutcome:
        """Apply an event: post a new card, edit the existing one, or no-op."""
        route = event.route
        if not route:
            return LiveCardOutcome(action="skipped", event_id=event.event_id, reason="no_route")
        ch_id = self.route_channel(route)
        out = LiveCardOutcome(action="skipped", event_id=event.event_id, route=route)

        # (1) Exact idempotency: this precise content was already applied.
        if self._ledger.get(event.event_id) is not None:
            out.action = "duplicate"
            out.reason = "already_applied"
            rec = self._ledger.latest_for_subject(event.subject) if event.subject else None
            if rec:
                out.message_id, out.state, out.pinned = rec.message_id, rec.state, bool(rec.pinned)
            return out

        prev = self._ledger.latest_for_subject(event.subject) if event.subject else None
        target_state = event.state or (
            LifecycleState.UPDATED.value if prev else LifecycleState.OPEN.value
        )
        if prev and prev.message_id and not can_transition(prev.state or None, target_state):
            out.action = "skipped"
            out.reason = f"illegal_transition:{prev.state}->{target_state}"
            out.message_id = prev.message_id
            return out

        payload = build_card_payload(event, footer=self._footer)

        # (2) In-place edit of the subject's existing card.
        if allow_edit and prev and prev.message_id:
            status, _h, body = await self._edit_fn(
                prev.message_id, payload, channel_id=ch_id, webhook_url=webhook_url
            )
            if status in (200, 204):
                self._ledger.upsert(
                    event.event_id, subject=event.subject, route=route, channel_id=ch_id,
                    message_id=prev.message_id, state=target_state, digest=event.digest,
                )
                out.action, out.message_id, out.state = "edited", prev.message_id, target_state
                out.pinned = bool(prev.pinned)
                return out
            logger.warning("live card edit HTTP %s (%s) -> posting a fresh card",
                           status, str(body)[:120])

        # (3) Fresh post.
        result = await self._send(data=payload, url=webhook_url, channel_id=ch_id, key=route)
        if not getattr(result, "ok", False):
            out.action = "failed"
            out.reason = getattr(result, "reason", "send_failed")
            return out
        message_id = str(getattr(result, "message_id", "") or "")
        self._ledger.upsert(
            event.event_id, subject=event.subject, route=route, channel_id=ch_id,
            message_id=message_id, state=target_state, digest=event.digest,
        )
        out.action, out.message_id, out.state = "posted", message_id, target_state

        # (4) Pin reconciliation (bounded, idempotent).
        if pin and message_id and ch_id:
            used = self._pin_counts.get(ch_id)
            if used is None:
                used = self._pin_counts[ch_id] = int(self._ledger.counts().get("pinned", 0))
            if used < self._pin_cap and await self._pin_fn(ch_id, message_id):
                self._pin_counts[ch_id] = used + 1
                self._ledger.upsert(
                    event.event_id, message_id=message_id, state=target_state,
                    digest=event.digest, pinned=1,
                )
                out.pinned = True
        return out

    # ------------------------------------------------------------------ #
    # Default (real HTTP) edit + pin — injectable for tests
    # ------------------------------------------------------------------ #
    @staticmethod
    def _webhook_parts(url: str) -> tuple[str, str] | None:
        import re

        m = re.search(r"/webhooks/(\d+)/([\w-]+)", url or "")
        return (m.group(1), m.group(2)) if m else None

    async def _default_edit(
        self,
        message_id: str,
        payload: dict[str, Any],
        *,
        channel_id: str = "",
        webhook_url: str = "",
    ) -> tuple[int, dict[str, str], str]:
        """PATCH a message in place: bot channel route first, webhook route as fallback."""
        if channel_id and self._bot_token:
            status, headers, body = await _http(
                "PATCH",
                f"{API_BASE}/channels/{channel_id}/messages/{message_id}",
                json_body=payload,
                headers={"Authorization": f"Bot {self._bot_token}", "User-Agent": USER_AGENT},
            )
            if status in (200, 204):
                return status, headers, body
        parts = self._webhook_parts(webhook_url)
        if parts:
            return await _http(
                "PATCH",
                f"{API_BASE}/webhooks/{parts[0]}/{parts[1]}/messages/{message_id}",
                json_body=payload,
                headers={"User-Agent": USER_AGENT},
            )
        return 0, {}, "no_edit_destination"

    async def _default_pin(self, channel_id: str, message_id: str) -> bool:
        """PUT a real pin (needs Manage Messages); never raises."""
        if not (channel_id and message_id and self._bot_token):
            return False
        status, _h, body = await _http(
            "PUT",
            f"{API_BASE}/channels/{channel_id}/pins/{message_id}",
            headers={"Authorization": f"Bot {self._bot_token}", "User-Agent": USER_AGENT},
        )
        if status in (200, 204):
            return True
        logger.warning("live card pin HTTP %s (%s)", status, str(body)[:120])
        return False


DLQ_AUDIT_PATH = "data/discord_dlq_audit.log"


@dataclass(slots=True)
class DLQRow:
    """One dead-letter row, rendered for inspection (webhook tokens redacted)."""

    id: int
    tg_chat_id: str = ""
    tg_message_id: int = 0
    key: str = ""
    url: str = ""
    text: str = ""
    reason: str = ""
    attempts: int = 0

    def as_dict(self, *, redact: bool = True) -> dict[str, Any]:
        return {
            "id": self.id,
            "tg_chat_id": self.tg_chat_id,
            "tg_message_id": self.tg_message_id,
            "key": self.key,
            "url": mask_url(self.url) if redact else self.url,
            "reason": self.reason,
            "attempts": self.attempts,
            "text": self.text[:200],
        }


class DLQAdmin:
    """Safe inspection / replay / purge of the durable dead-letter queue.

    Destructive operations are **dry-run by default** and require ``confirm=True``
    to execute; every action is appended to an audit log so a live call can always
    be traced to its disposition.
    """

    def __init__(self, store: Any, *, audit_path: str = DLQ_AUDIT_PATH) -> None:
        self._store = store
        self._audit_path = audit_path

    # ---------------------------------------------------------------- audit
    def _audit(self, action: str, payload: dict[str, Any]) -> None:
        try:
            Path(self._audit_path).parent.mkdir(parents=True, exist_ok=True)
            line = json.dumps({"ts": time.time(), "action": action, **payload}, default=str)
            with open(self._audit_path, "a", encoding="utf-8") as fh:
                fh.write(line + "\n")
        except Exception as exc:  # noqa: BLE001 - auditing must never break the caller
            logger.debug("dlq admin: audit write failed: %s", exc)

    def audit_tail(self, limit: int = 20) -> list[str]:
        try:
            lines = Path(self._audit_path).read_text(encoding="utf-8").splitlines()
            return lines[-max(1, int(limit)):]
        except Exception:  # noqa: BLE001
            return []

    # ------------------------------------------------------------ inspection
    def inspect(self, limit: int = 50) -> dict[str, Any]:
        rows = [DLQRow(**r).as_dict() for r in self._store.rows(limit)]
        stats = self._store.stats() if hasattr(self._store, "stats") else {"total": len(rows)}
        return {"total": int(self._store.count()), "stats": stats, "pending": rows}

    # ---------------------------------------------------------------- replay
    async def replay(
        self,
        *,
        limit: int = 50,
        dry_run: bool = True,
        confirm: bool = False,
        sender: Callable[..., Awaitable[Any]] | None = None,
    ) -> dict[str, Any]:
        """Replay pending rows. ``dry_run`` (default) only reports the plan."""
        rows = self._store.rows(limit)
        plan = [DLQRow(**r).as_dict() for r in rows]
        if dry_run:
            self._audit("replay_dry_run", {"count": len(plan)})
            return {"dry_run": True, "would_replay": len(plan), "plan": plan}
        if not confirm:
            self._audit("replay_refused", {"reason": "confirm_required", "count": len(plan)})
            return {"dry_run": False, "ok": False, "reason": "confirm_required",
                    "would_replay": len(plan)}

        send = sender or _default_dlq_sender
        sent = failed = 0
        for row in rows:
            payload = {"content": row.get("text", "")[:2000], "embeds": []}
            try:
                status, _h, _b = await send(row.get("url", ""), payload)
            except Exception as exc:  # noqa: BLE001 - keep the row for the next sweep
                self._store.mark_attempt(row["id"], ok=False)
                failed += 1
                logger.warning("dlq replay error on row %s: %s", row["id"], exc)
                continue
            if status in (200, 201, 204):
                self._store.mark_attempt(row["id"], ok=True)
                sent += 1
            else:
                self._store.mark_attempt(row["id"], ok=False)
                failed += 1
        self._audit("replay", {"sent": sent, "failed": failed})
        return {"dry_run": False, "ok": failed == 0, "sent": sent, "failed": failed,
                "remaining": int(self._store.count())}

    # ----------------------------------------------------------------- purge
    def purge(
        self,
        *,
        dry_run: bool = True,
        confirm: bool = False,
        ids: list[int] | None = None,
        max_attempts: int | None = None,
    ) -> dict[str, Any]:
        """Delete rows (optionally filtered). Dry-run by default; ``confirm`` required."""
        rows = self._store.rows(1000)
        targets = [
            r for r in rows
            if (ids is None or r["id"] in ids)
            and (max_attempts is None or int(r.get("attempts") or 0) >= int(max_attempts))
        ]
        target_ids = [r["id"] for r in targets]
        if dry_run:
            self._audit("purge_dry_run", {"count": len(target_ids)})
            return {"dry_run": True, "would_purge": len(target_ids), "ids": target_ids}
        if not confirm:
            self._audit("purge_refused", {"reason": "confirm_required", "count": len(target_ids)})
            return {"dry_run": False, "ok": False, "reason": "confirm_required",
                    "would_purge": len(target_ids)}
        removed = self._store.purge(ids=target_ids)
        self._audit("purge", {"removed": removed, "ids": target_ids})
        return {"dry_run": False, "ok": True, "removed": removed,
                "remaining": int(self._store.count())}


async def _default_dlq_sender(url: str, payload: dict[str, Any]) -> tuple[int, dict[str, str], str]:
    return await _http("POST", url, json_body=payload, headers={"User-Agent": USER_AGENT})





