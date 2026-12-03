"""Mandatory ``[UNDER DEVELOPMENT]`` / ``[PAPER MODE]`` badges for Whale Shark.

EVERY outbound Whale Shark string — UI badge, API status, log prefix, Telegram/
Discord digest, promo/ad, trade alert — MUST pass through :func:`wrap` so the
experimental disclaimer can never be forgotten. Paper-mode wins from Whale Shark
must never be presented as live performance for the other bots.
"""

from __future__ import annotations

from typing import Any

UNDER_DEVELOPMENT_BADGE = "[UNDER DEVELOPMENT — EXPERIMENTAL MODEL]"
PAPER_MODE_BADGE = "[PAPER MODE]"
LIVE_BADGE = "[LIVE]"


def badge(lane_status: Any, paper_mode: bool) -> str:
    """Return the badge string for the current lane state.

    * ``UNDER_DEVELOPMENT`` / ``PAPER_TESTING`` -> always the experimental badge.
    * ``paper_mode=True`` -> also append ``[PAPER MODE]``.
    * Only a ``LIVE`` lane with ``paper_mode=False`` renders ``[LIVE]`` alone.
    """
    from btc_edge.lanes.whale_shark.lane_status import LaneStatus

    status = LaneStatus.coerce(lane_status)
    parts: list[str] = []
    if status is not LaneStatus.LIVE:
        parts.append(UNDER_DEVELOPMENT_BADGE)
    if paper_mode:
        parts.append(PAPER_MODE_BADGE)
    if not parts:
        parts.append(LIVE_BADGE)
    return " ".join(parts)


def log_prefix(lane_status: Any, paper_mode: bool) -> str:
    """Compact prefix for log lines, e.g. ``whale_shark[UNDER DEVELOPMENT…]``."""
    return f"whale_shark {badge(lane_status, paper_mode)}"


def wrap(text: str, lane_status: Any, paper_mode: bool) -> str:
    """Prepend the mandatory badge to ANY outbound Whale Shark message."""
    return f"{badge(lane_status, paper_mode)}\n{text}"


__all__ = [
    "LIVE_BADGE",
    "PAPER_MODE_BADGE",
    "UNDER_DEVELOPMENT_BADGE",
    "badge",
    "log_prefix",
    "wrap",
]
