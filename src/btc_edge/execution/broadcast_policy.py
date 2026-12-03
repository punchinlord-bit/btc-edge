"""Central Telegram broadcast policy — the ONE switch for feed volume.

TELEGRAM SPAM PURGE
===================
The production group (``-1004487238478``) is reserved for exactly two things:

1. REAL money executions / fills (Admin & Partner).
2. Real-time Whale Calls (KingsPicks / Whale Watch).

The ONE unified hourly recap / grader still fires at the top of every hour, but it
is delivered to the operator's PERSONAL BOT (the admin DM) — never the group.

Everything else is local-log-only chatter:

* ``MID-WINDOW MULTI-ASSET FLOW`` (3-minute 3-panel chart / sampler)
* ``SCANNER UPDATE``
* ``WINDOW START``
* ``ENTRY PAUSE`` / ``ROUND SKIPPED``
* ``WINDOW SETTLED`` (per-15m asset settlement cards)
* ``OLLAMA DESK NARRATOR`` skip narrations (``[SKIP]`` quips)
* ``⏰ 1 min left`` closing-bell pings
* mutation / auto-kill cards

``TELEGRAM_VERBOSE_BROADCAST`` is the single master switch. It defaults to
``False`` (purged feed) and can be flipped for diagnostics WITHOUT a code edit
by exporting ``TELEGRAM_VERBOSE_BROADCAST=1`` before the engine starts.

This module is intentionally dependency-free (stdlib only) so it can be
imported from the execution loop, the strategies, the Ollama desk agent and the
startup script without risking a circular import.
"""

from __future__ import annotations

import logging
import os

logger = logging.getLogger(__name__)

__all__ = [
    "HOURLY_DIGEST_INTERVAL_SECONDS",
    "HOURLY_DIGEST_MINUTE",
    "SUPPRESSED_BROADCAST_MARKERS",
    "TELEGRAM_VERBOSE_BROADCAST",
    "hourly_digest_due",
    "is_suppressed_broadcast",
    "verbose_broadcast_enabled",
]


def _env_flag(name: str, default: bool = False) -> bool:
    """Read a boolean env var (``1/true/yes/on/y`` -> True)."""
    raw = os.getenv(name)
    if raw is None or not str(raw).strip():
        return default
    return str(raw).strip().lower() in {"1", "true", "yes", "on", "y"}


#: THE master switch for routine Telegram chatter.
#:
#: ``False`` (default) => the feed carries ONLY fills and live whale calls.
#: (The hourly recap is not feed traffic — it goes to the personal bot/DM.)
#: Set ``TELEGRAM_VERBOSE_BROADCAST=1`` in the environment to restore the old
#: verbose broadcast behaviour for diagnostics.
TELEGRAM_VERBOSE_BROADCAST: bool = _env_flag("TELEGRAM_VERBOSE_BROADCAST", False)

#: One consolidated recap per 60 minutes, fired on the top of the hour (:00).
HOURLY_DIGEST_INTERVAL_SECONDS: float = 3600.0

#: The clock minute the hourly recap must fire on.
HOURLY_DIGEST_MINUTE: int = 0

#: Exact phrases that mark a routine/verbose broadcast (never feed-worthy when
#: verbose mode is OFF). Kept as plain substrings so log-scrapers and the
#: verification probes can assert on the same constants.
SUPPRESSED_BROADCAST_MARKERS: tuple[str, ...] = (
    "MID-WINDOW MULTI-ASSET FLOW",
    "SCANNER UPDATE",
    "WINDOW START",
    "ENTRY PAUSE",
    "ROUND SKIPPED",
    "DEEPSEEK DESK NARRATOR",
    "WINDOW SETTLED",
    "1 min left",
)


def verbose_broadcast_enabled() -> bool:
    """True when routine chatter is allowed to reach Telegram.

    Re-reads the environment on every call so an operator can toggle the flag
    without restarting the engine (the module-level constant is only the
    startup default).
    """
    return _env_flag("TELEGRAM_VERBOSE_BROADCAST", TELEGRAM_VERBOSE_BROADCAST)


def is_suppressed_broadcast(text: str) -> bool:
    """True when ``text`` is routine chatter that must not hit Telegram.

    Only meaningful when :func:`verbose_broadcast_enabled` is ``False`` — in
    verbose mode everything is allowed through.
    """
    if verbose_broadcast_enabled():
        return False
    blob = str(text or "")
    if not blob:
        return False
    lowered = blob.casefold()
    return any(marker.casefold() in lowered for marker in SUPPRESSED_BROADCAST_MARKERS)


def hourly_digest_due(now: float, last_hour: int | None) -> bool:
    """True exactly once per clock hour, on the first tick at/after ``:00``.

    ``last_hour`` is the hour bucket (``int(now // 3600)``) of the previous
    dispatch. The bucket comparison makes the cadence restart-safe: a process
    that starts at 10:59 still fires at 11:00, and a loop that stalls for two
    hours fires once on catch-up instead of twice.
    """
    try:
        hour = int(float(now) // HOURLY_DIGEST_INTERVAL_SECONDS)
    except (TypeError, ValueError):
        return False
    if last_hour is None:
        return True
    return hour > int(last_hour)
