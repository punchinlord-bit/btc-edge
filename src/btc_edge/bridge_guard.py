"""Fail-closed ingress guard for the whale (``#knights-calls``) bridge.

Every message must pass ``BridgeGuard.check`` before the whale listener parses it.
Anything the guard cannot positively identify as a whale card from the allow-listed
guild/channel is dropped, logged to ``logs/bridge_guard.log``, and (for probes)
reported to the admin telemetry channel.

Rejected (fail-closed):

* DM / group DM — ``guild_id`` missing — or a guild other than the whale server;
* a ``channel_id`` outside the allow-list;
* bot / app / webhook authors that are not allow-listed;
* any individual user mention: a ``mentions`` list, ``<@id>`` / ``<@!id>``, a
  protected handle (``kyod1209``, ``@kai``) or an ``@name`` that is not an allowed
  role ping (``@Knight``);
* any text that is not a whale card: a call (``Up/Down/Yes/No … market · closes``,
  with or without the ``@Knight`` ping), an exit (``Closed ·`` / ``Partly closed ·``)
  or a result card (``WIN/LOSS ±$``). Flips arrive as ordinary opposite-side calls.

Human chatter in the whale channel used to reach the signal parser; some of it was
handled as exits ("Cash out??"). The card check is what stops that.

The author *name* scraped by the Firefox DOM bridge is unreliable (grouped messages
can report a neighbour's name or ``unknown``), so the author-name allow-list is
log-only unless ``BRIDGE_GUARD_ENFORCE_AUTHORS=1``.

This module never places, sizes or gates orders; it only decides whether a message
may reach the existing parser.
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
import os
import re
import time
from dataclasses import dataclass, field
from logging.handlers import RotatingFileHandler
from pathlib import Path
from typing import Any

logger = logging.getLogger("btc_edge.bridge_guard")

WHALE_GUILD_ID = "1561726909103079455"
WHALE_CHANNEL_IDS = frozenset({"1561735559616012338", "1561735555895656494"})
PROTECTED_HANDLES = ("kyod1209", "kai")
ALLOWED_ROLE_PINGS = frozenset({"knight"})
ALERT_MIN_INTERVAL_SEC = 60.0

_FLAGS = re.I | re.M
_CALL_RE = re.compile(
    r"^(?:up|down|yes|no)\b[\s\S]{0,80}?\b(?:15-minute|hourly)\s+market\s*[·:]?\s*closes\b", _FLAGS)
# Structured call: a real Kalshi ticker on the first line plus an entry band.
_STRUCT_CALL_RE = re.compile(r"^market\s*`?KX[A-Z0-9]+-[A-Z0-9.\-]+`?[\s\S]{0,200}?^entry\s*\d", _FLAGS)
_EXIT_RE = re.compile(r"^(?:partly\s+)?closed\s*·\s*(?:up|down|yes|no)\b", _FLAGS)
_RESULT_RE = re.compile(r"^(?:win|loss)\s*[+\-−]?\s*\$\s*\d", _FLAGS)
_ROLE_PING_RE = re.compile(r"<@&\d+>|@Knight\b", re.I)
_RAW_MENTION_RE = re.compile(r"<@!?\d+>")
_AT_NAME_RE = re.compile(r"(?<![\w@])@([A-Za-z0-9_.\-]+)")


def _norm_text(text: str) -> str:
    return re.sub(r"[ \t ]+", " ", text or "").strip()


def message_text(msg: dict[str, Any]) -> str:
    """Content plus embed title/description/fields, as one string."""
    parts = [str(msg.get("content") or "")]
    for e in msg.get("embeds") or []:
        if not isinstance(e, dict):
            continue
        parts += [str(e.get("title") or ""), str(e.get("description") or "")]
        for f in e.get("fields") or []:
            if isinstance(f, dict):
                parts += [str(f.get("name") or ""), str(f.get("value") or "")]
    return "\n".join(p for p in parts if p)


def _card_head(text: str) -> str:
    """First lines of a message with role pings, markdown and emoji stripped."""
    t = _ROLE_PING_RE.sub(" ", text or "")
    t = re.sub(r"[^\w\s$¢·:,.+\-−/%()`]", " ", t)
    lines = [re.sub(r"[ \t\u00a0]+", " ", ln).strip() for ln in t.splitlines()]
    return "\n".join([ln for ln in lines if ln][:4])


def card_kind(text: str) -> str | None:
    """``call`` / ``exit`` / ``result`` for a whale card, else None."""
    head = _card_head(text)
    for kind, rx in (("call", _CALL_RE), ("call", _STRUCT_CALL_RE), ("exit", _EXIT_RE), ("result", _RESULT_RE)):
        if rx.search(head):
            return kind
    return None


def user_mentions(text: str, msg: dict[str, Any]) -> list[str]:
    """Individual-user mentions found in a message (role pings like @Knight excluded)."""
    found: list[str] = []
    for m in msg.get("mentions") or []:
        uid = m.get("id") if isinstance(m, dict) else m
        found.append(f"mentions:{uid}")
    found += _RAW_MENTION_RE.findall(text)
    low = text.lower()
    for h in PROTECTED_HANDLES:
        if (h == "kai" and re.search(r"@kai\b", low)) or (h != "kai" and h in low):
            found.append(f"protected:{h}")
    for name in _AT_NAME_RE.findall(text):
        n = name.lower()
        if n in ALLOWED_ROLE_PINGS or n in {"everyone", "here"}:
            continue
        found.append(f"@{name}")
    return found


@dataclass
class Verdict:
    admit: bool
    reason: str
    kind: str | None = None
    alert: bool = False
    notes: list[str] = field(default_factory=list)


@dataclass
class GuardConfig:
    guild_id: str = WHALE_GUILD_ID
    channel_ids: frozenset[str] = WHALE_CHANNEL_IDS
    allowed_authors: frozenset[str] = frozenset()
    enforce_authors: bool = False
    allowed_app_ids: frozenset[str] = frozenset()

    @classmethod
    def from_env(cls, guild_id: Any = None, channel_ids: Any = None) -> GuardConfig:
        authors = frozenset(a.strip().lower() for a in os.getenv("BRIDGE_GUARD_AUTHORS", "").split(",") if a.strip())
        apps = frozenset(a.strip() for a in os.getenv("BRIDGE_GUARD_APP_IDS", "").split(",") if a.strip())
        return cls(
            guild_id=str(guild_id or WHALE_GUILD_ID),
            channel_ids=frozenset(str(c) for c in (channel_ids or WHALE_CHANNEL_IDS)),
            allowed_authors=authors,
            enforce_authors=os.getenv("BRIDGE_GUARD_ENFORCE_AUTHORS", "").strip() in ("1", "true", "yes"),
            allowed_app_ids=apps,
        )


class BridgeGuard:
    """Decides whether a bridge/Discord message may reach the whale parser."""

    def __init__(self, config: GuardConfig | None = None, *, alert_url: str | None = None,
                 log_path: str | Path | None = "logs/bridge_guard.log") -> None:
        self.config = config or GuardConfig.from_env()
        self.alert_url = alert_url if alert_url is not None else os.getenv("DISCORD_WEBHOOK_ADMIN_TELEMETRY", "")
        self.counts: dict[str, int] = {}
        self._last_alert: dict[str, float] = {}
        self._tasks: set[asyncio.Task] = set()
        if log_path:
            _attach_file_log(Path(log_path))

    # -- decision ---------------------------------------------------------------
    def check(self, msg: dict[str, Any], *, assumed_guild_id: str | None = None) -> Verdict:
        """Fail-closed verdict. Any internal error rejects the message."""
        try:
            v = self._check(msg, assumed_guild_id)
        except Exception as exc:  # noqa: BLE001 - fail closed
            v = Verdict(False, f"guard_error:{type(exc).__name__}")
        self.counts[v.reason] = self.counts.get(v.reason, 0) + 1
        mid = str(msg.get("message_id") or msg.get("id") or "")
        if v.admit:
            if v.notes:
                logger.info("ADMIT %s kind=%s notes=%s", mid, v.kind, ",".join(v.notes))
        else:
            preview = _norm_text(message_text(msg))[:80].replace("\n", " ")
            logger.warning("DROP %s reason=%s kind=%s author=%r text=%r", mid, v.reason, v.kind,
                           _author_name(msg), preview)
            if v.alert:
                self._alert(v, msg)
        return v

    def _check(self, msg: dict[str, Any], assumed_guild_id: str | None) -> Verdict:
        cfg = self.config
        guild = str(msg.get("guild_id") or assumed_guild_id or "").strip()
        if not guild:
            return Verdict(False, "dm_or_group_dm", alert=True)
        if guild != cfg.guild_id:
            return Verdict(False, f"wrong_guild:{guild}", alert=True)
        channel = str(msg.get("channel_id") or "").strip()
        if channel not in cfg.channel_ids:
            return Verdict(False, f"wrong_channel:{channel or 'missing'}")

        notes: list[str] = []
        author = msg.get("author")
        if isinstance(author, dict):
            app = str(msg.get("application_id") or msg.get("webhook_id") or "")
            if (author.get("bot") or app) and (app or str(author.get("id") or "")) not in cfg.allowed_app_ids:
                return Verdict(False, "app_not_allowlisted", alert=True)
        name = _author_name(msg).lower()
        if cfg.allowed_authors and name not in cfg.allowed_authors:
            if cfg.enforce_authors:
                return Verdict(False, "author_not_allowlisted")
            notes.append(f"author_unverified:{name or 'unknown'}")

        text = message_text(msg)
        kind = card_kind(text)
        mentions = user_mentions(text, msg)
        if mentions:
            probe = kind is not None or any(m.startswith(("protected:", "<@", "mentions:")) for m in mentions)
            return Verdict(False, "user_mention", kind=kind, alert=probe, notes=mentions)
        if kind is None:
            return Verdict(False, "not_a_whale_card")
        return Verdict(True, "ok", kind=kind, notes=notes)

    # -- alerting (non-blocking, rate-limited) ------------------------------------
    def _alert(self, v: Verdict, msg: dict[str, Any]) -> None:
        if not self.alert_url:
            return
        key = v.reason.split(":")[0]
        now = time.monotonic()
        if now - self._last_alert.get(key, -1e9) < ALERT_MIN_INTERVAL_SEC:
            return
        self._last_alert[key] = now
        text = (f"🛡️ **Bridge guard blocked a probe** · `{v.reason}`"
                f"{' · ' + ', '.join(v.notes[:4]) if v.notes else ''}\n"
                f"message `{msg.get('message_id') or msg.get('id') or '?'}` · channel "
                f"`{msg.get('channel_id') or 'none'}` · guild `{msg.get('guild_id') or 'none'}`\n"
                f"> {_norm_text(message_text(msg))[:180]}")
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            return  # no loop (sync caller / tests): logged only
        task = loop.create_task(self._post(text))
        self._tasks.add(task)
        task.add_done_callback(self._tasks.discard)

    async def _post(self, text: str) -> None:
        with contextlib.suppress(Exception):
            import aiohttp

            async with aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=8)) as s:
                await s.post(self.alert_url, json={"content": text[:1900], "allowed_mentions": {"parse": []}})


def _author_name(msg: dict[str, Any]) -> str:
    a = msg.get("author")
    if isinstance(a, dict):
        return str(a.get("username") or a.get("global_name") or "")
    return str(a or "")


def _attach_file_log(path: Path) -> None:
    for h in logger.handlers:
        if isinstance(h, RotatingFileHandler) and Path(h.baseFilename) == path.resolve():
            return
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        h = RotatingFileHandler(path, maxBytes=2_000_000, backupCount=3, encoding="utf-8")
        h.setFormatter(logging.Formatter("%(asctime)s %(levelname)s %(message)s"))
        logger.addHandler(h)
        logger.setLevel(logging.INFO)
    except OSError:
        pass


__all__ = ["BridgeGuard", "GuardConfig", "Verdict", "card_kind", "user_mentions", "message_text"]
