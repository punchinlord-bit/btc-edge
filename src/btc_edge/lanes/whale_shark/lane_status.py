"""Whale Shark lane lifecycle status.

A dedicated 3-stage enum, isolated from every other lane. The default is
``UNDER_DEVELOPMENT`` and a live Kalshi order is only physically reachable when
the status is ``LIVE`` AND ``paper_mode`` is False (two independent conditions).
"""

from __future__ import annotations

from enum import Enum


class LaneStatus(str, Enum):
    """Whale Shark lifecycle: UNDER_DEVELOPMENT -> PAPER_TESTING -> LIVE."""

    UNDER_DEVELOPMENT = "UNDER_DEVELOPMENT"
    PAPER_TESTING = "PAPER_TESTING"
    LIVE = "LIVE"

    @classmethod
    def coerce(cls, value: object) -> "LaneStatus":
        """Parse any string/enum into a LaneStatus; fail CLOSED to UNDER_DEVELOPMENT."""
        if isinstance(value, cls):
            return value
        text = str(value or "").strip().upper()
        for member in cls:
            if member.value == text:
                return member
        return cls.UNDER_DEVELOPMENT

    @property
    def is_live(self) -> bool:
        return self is LaneStatus.LIVE


__all__ = ["LaneStatus"]
