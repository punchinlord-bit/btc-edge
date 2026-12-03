"""Shared test-environment + synthetic-ticker guards.

These are the single source of truth that prevent test runs and synthetic fixtures
from leaking into production broadcasters (Telegram / Discord) or production SQLite
stores. Every broadcaster that posts to an external sink MUST call
:func:`is_test_env` and :func:`is_synthetic_ticker` before transmitting.
"""

from __future__ import annotations

import os

#: Obviously-synthetic test ticker suffixes. A real Kalshi 15m ticker never ends in
#: these (e.g. ``KXBTC15M-26NOV021500-00``), so a match is a test fixture leak.
SYNTHETIC_TICKER_SUFFIXES: tuple[str, ...] = (
    "-FRESH", "-TEST", "-MOCK", "-FAKE", "-DEMO", "-FIXTURE", "-STALE",
)


def is_test_env() -> bool:
    """True when running under pytest or an explicit ``TESTING`` flag."""
    if os.getenv("TESTING", "").strip().lower() in ("1", "true", "yes", "on"):
        return True
    return bool(os.getenv("PYTEST_CURRENT_TEST", "").strip())


def live_telegram_allowed() -> bool:
    """True only when ``ALLOW_LIVE_TELEGRAM=true`` is EXPLICITLY set.

    Outbound Telegram broadcast is FAIL-CLOSED by default: a standalone process
    (outside pytest) that never sets this flag still refuses to POST. This is the
    primary gate; :func:`is_test_env` and :func:`is_synthetic_ticker` remain as
    defense-in-depth.
    """
    return os.getenv("ALLOW_LIVE_TELEGRAM", "false").strip().lower() in (
        "1", "true", "yes", "on",
    )


def is_synthetic_ticker(ticker: object) -> bool:
    """True for obviously-synthetic test tickers (``-FRESH``/``-TEST``/``-MOCK``)."""
    text = str(ticker or "").strip().upper()
    return any(text.endswith(suffix) for suffix in SYNTHETIC_TICKER_SUFFIXES)


def broadcast_blocked(*, ticker: object | None = None) -> str | None:
    """Return a reason string when a broadcast must be blocked, else ``None``.

    A broadcaster that would post to an external sink must call this before sending.
    Order: (1) fail-closed unless ``ALLOW_LIVE_TELEGRAM=true``, (2) test env,
    (3) synthetic test ticker. Returns a human reason so the caller can log-and-skip.
    """
    if not live_telegram_allowed():
        return "live_telegram_disabled"
    if is_test_env():
        return "test_env"
    if ticker is not None and is_synthetic_ticker(ticker):
        return "synthetic_ticker"
    return None


__all__ = [
    "SYNTHETIC_TICKER_SUFFIXES",
    "broadcast_blocked",
    "is_synthetic_ticker",
    "is_test_env",
    "live_telegram_allowed",
]
