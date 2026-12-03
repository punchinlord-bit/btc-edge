"""Post-settlement Whale/Shark Grader Scorecard for the Telegram group.

``format_grader_scorecard`` builds an HTML-safe win/loss verdict card; the
``GraderScorecardDedup`` deduplicates by ``(ticker, side)`` so each settled play
posts AT MOST one scorecard to the supergroup. Outbound routing always goes
through :func:`btc_edge.telegram_routing.guard_outbound_chat` so a scorecard can
never leak into a personal DM or the wrong channel.
"""

from __future__ import annotations

import html
import logging
import os
import sqlite3
import threading
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Awaitable, Callable

from btc_edge.telegram_routing import (
    DEFAULT_ADMIN_USER_ID,
    DEFAULT_GROUP_CHAT_ID,
    guard_outbound_chat,
)

logger = logging.getLogger(__name__)

#: The active whale supergroup.
GROUP_CHAT_ID = DEFAULT_GROUP_CHAT_ID

#: SQLite file backing the persistent scorecard dedup (survives restarts so a
#: settled play never re-posts). Override with ``GRADER_SCORECARD_DEDUP_DB``.
DEFAULT_DEDUP_DB = "data/grader_scorecard_dedup.db"


def _roi(entry_cents: int, settle_cents: int) -> int:
    """ROI percentage (rounded to int). 78c -> 100c = +28%; 78c -> 0c = -100%."""
    if entry_cents <= 0:
        return 0
    return round((settle_cents - entry_cents) / entry_cents * 100.0)


def format_grader_scorecard(
    *,
    verdict: str,
    market_label: str,
    family_tag: str = "REGULAR CALL",
    entry_cents: int,
    settle_cents: int,
) -> str:
    """Build an HTML-safe win/loss verdict card for Telegram ``parse_mode=HTML``.

    ``verdict`` is ``"WIN"`` or ``"LOSS"``. ``entry_cents``/``settle_cents`` are
    integer cents (78 / 100 for a win, 78 / 0 for a loss). Dynamic strings are
    ``html.escape``-ed so ``&``, ``<``, ``>`` never break the HTML parser.
    """
    won = str(verdict).strip().upper() == "WIN"
    entry = int(entry_cents)
    settle = int(settle_cents)
    payout = 1.00 if won else 0.00
    roi = _roi(entry, settle)
    sign = "+" if roi > 0 else ""
    banner = "🟢 WIN" if won else "🔴 LOSS"

    lines = [
        "📊 WHALE SCORECARD",  # whale-scope marker so guard_outbound_chat keeps it in the group
        f"<b>{banner}</b>",
        f"🎯 {html.escape(str(market_label))}",
        f"🏷️ {html.escape(str(family_tag))}",
        f"💵 Settlement: ${payout:.2f}",
        f"Entry: {entry}¢ → Exit: {settle}¢",
        f"{sign}{roi}% ROI",
    ]
    return "\n".join(lines)


def route_grader_scorecard(
    chat_id: Any, text: str, *, admin_id: Any = DEFAULT_ADMIN_USER_ID
) -> str:
    """Resolve the outbound chat id for a scorecard via ``guard_outbound_chat``.

    Returns the group id when the card is in whale scope, else the admin DM — so a
    malformed card is rerouted rather than dropped.
    """
    return guard_outbound_chat(chat_id, text, admin_id=admin_id)


class GraderScorecardDedup:
    """Deduplicate settled plays by ``(ticker, side)`` (thread-safe).

    In-memory by default (backward compatible). Pass a ``path`` to persist the
    claim in SQLite so a settled play never re-posts after an engine restart or a
    fresh reconciler loop — the ``INSERT OR IGNORE`` on the composite primary key
    IS the atomic exactly-once claim.
    """

    def __init__(self, path: str | Path | None = None) -> None:
        self._seen: set[tuple[str, str]] = set()
        self._lock = threading.Lock()
        self._conn: sqlite3.Connection | None = None
        if path is not None:
            p = Path(path)
            p.parent.mkdir(parents=True, exist_ok=True)
            self._conn = sqlite3.connect(str(p), check_same_thread=False)
            with self._lock:
                self._conn.execute(
                    "CREATE TABLE IF NOT EXISTS grader_scorecard_dedup ("
                    "ticker TEXT NOT NULL, side TEXT NOT NULL, "
                    "first_seen_at REAL NOT NULL, PRIMARY KEY (ticker, side))"
                )
                self._conn.commit()

    @staticmethod
    def _key(ticker: Any, side: Any) -> tuple[str, str]:
        return (str(ticker).strip().upper(), str(side or "yes").strip().lower())

    def record(self, ticker: str, side: str) -> bool:
        """Record a play; return True only the FIRST time (i.e. should post)."""
        key = self._key(ticker, side)
        with self._lock:
            if key in self._seen:
                return False
            if self._conn is not None:
                cur = self._conn.execute(
                    "INSERT OR IGNORE INTO grader_scorecard_dedup "
                    "(ticker, side, first_seen_at) VALUES (?,?,?)",
                    (key[0], key[1], time.time()),
                )
                self._conn.commit()
                if not cur.rowcount:
                    # Already persisted (a prior loop / a prior process claimed it).
                    self._seen.add(key)
                    return False
            self._seen.add(key)
            return True

    def seen(self, ticker: str, side: str) -> bool:
        key = self._key(ticker, side)
        with self._lock:
            if key in self._seen:
                return True
            if self._conn is not None:
                row = self._conn.execute(
                    "SELECT 1 FROM grader_scorecard_dedup WHERE ticker=? AND side=?",
                    key,
                ).fetchone()
                return row is not None
            return False

    def close(self) -> None:
        with self._lock:
            if self._conn is not None:
                self._conn.close()
                self._conn = None


_grader_dedup: GraderScorecardDedup | None = None
_grader_dedup_lock = threading.Lock()


def get_grader_scorecard_dedup() -> GraderScorecardDedup:
    """Process-wide singleton so the emitter + reconciler loop share dedup state.

    Persistence is opt-in via ``GRADER_SCORECARD_DEDUP_DB``; when unset the
    singleton is in-memory (safe for tests and short-lived processes). Production
    callers pass an explicit persistent instance (see the reconciler loop).
    """
    global _grader_dedup
    if _grader_dedup is None:
        with _grader_dedup_lock:
            if _grader_dedup is None:
                path = os.getenv("GRADER_SCORECARD_DEDUP_DB", "").strip() or None
                _grader_dedup = GraderScorecardDedup(path=path)
    return _grader_dedup


def reset_grader_scorecard_dedup() -> None:
    global _grader_dedup
    _grader_dedup = None


@dataclass
class EmittedCall:
    """A call emitted to the group that is awaiting a settlement verdict."""

    ticker: str
    side: str
    entry_cents: int
    timeframe: str  # "15m" | "1H"
    family: str = "REGULAR CALL"
    market_label: str = ""


class EmittedCallTracker:
    """Thread-safe registry of calls emitted to the group."""

    def __init__(self) -> None:
        self._calls: dict[tuple[str, str], EmittedCall] = {}
        self._lock = threading.Lock()

    def _key(self, ticker: Any, side: Any) -> tuple[str, str]:
        return (str(ticker).strip().upper(), str(side or "yes").strip().lower())

    def record(
        self,
        *,
        ticker: Any,
        side: Any,
        entry_cents: Any,
        timeframe: str,
        family: str = "REGULAR CALL",
        market_label: str = "",
    ) -> EmittedCall:
        key = self._key(ticker, side)
        call = EmittedCall(
            ticker=str(ticker).strip().upper(),
            side=str(side or "yes").strip().lower(),
            entry_cents=int(entry_cents),
            timeframe=str(timeframe),
            family=str(family),
            market_label=str(market_label),
        )
        with self._lock:
            self._calls[key] = call
        return call

    def get(self, ticker: Any, side: Any) -> EmittedCall | None:
        with self._lock:
            return self._calls.get(self._key(ticker, side))

    def all(self) -> list[EmittedCall]:
        with self._lock:
            return list(self._calls.values())


_emitted_tracker: EmittedCallTracker | None = None
_emitted_lock = threading.Lock()


def get_emitted_call_tracker() -> EmittedCallTracker:
    """Process-wide singleton so the emitter and the reconciler loop share state."""
    global _emitted_tracker
    if _emitted_tracker is None:
        with _emitted_lock:
            if _emitted_tracker is None:
                _emitted_tracker = EmittedCallTracker()
    return _emitted_tracker


def reset_emitted_call_tracker() -> None:
    global _emitted_tracker
    _emitted_tracker = None


async def dispatch_settlement_scorecards(
    *,
    tracker: EmittedCallTracker | None = None,
    settlements: list[dict[str, Any]],
    send: Callable[[str, str], Awaitable[Any]],
    dedup: GraderScorecardDedup | None = None,
    group_chat_id: Any = None,
) -> list[str]:
    """Match finalized settlements to emitted calls and post one scorecard each.

    ``settlements`` are normalized dicts: ``{"ticker": ..., "side": "yes|no",
    "settle_cents": 100|0}`` (or ``{"won": True|False}``). Returns the tickers
    whose scorecard was posted. A per-send error is logged, never raised.
    """
    tracker = tracker or get_emitted_call_tracker()
    dedup = dedup or get_grader_scorecard_dedup()
    chat_id = group_chat_id if group_chat_id is not None else GROUP_CHAT_ID
    posted: list[str] = []
    for s in settlements:
        if not isinstance(s, dict):
            continue
        ticker = str(s.get("ticker") or s.get("market_ticker") or "").strip()
        side = str(s.get("side") or "yes").strip().lower()
        if not ticker:
            continue
        call = tracker.get(ticker, side)
        if call is None:
            continue
        if not dedup.record(ticker, side):
            continue  # already posted for this (ticker, side)
        if "settle_cents" in s:
            settle_cents = int(s["settle_cents"])
        else:
            settle_cents = 100 if bool(s.get("won")) else 0
        verdict = "WIN" if settle_cents >= 100 else "LOSS"
        text = format_grader_scorecard(
            verdict=verdict,
            market_label=call.market_label or ticker,
            family_tag=call.family,
            entry_cents=call.entry_cents,
            settle_cents=settle_cents,
        )
        target = route_grader_scorecard(chat_id, text)
        try:
            await send(target, text)
            posted.append(ticker)
        except Exception as exc:  # noqa: BLE001 - never crash the reconciler loop
            logger.warning("scorecard send failed for %s: %s", ticker, exc)
    return posted


def normalize_settlements(raw: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Map raw Kalshi ``/portfolio/settlements`` rows to scorecard matches.

    Each settlement's YES and NO legs become separate matches (``{ticker, side,
    settle_cents}``) so a ``yes`` call and a ``no`` call on the same ticker grade
    independently.
    """
    out: list[dict[str, Any]] = []
    for s in raw or []:
        if not isinstance(s, dict):
            continue
        ticker = s.get("ticker") or s.get("market_ticker") or s.get("market") or ""
        if not ticker:
            continue
        yes_val = s.get("yes_value")
        no_val = s.get("no_value")
        if yes_val is not None:
            try:
                out.append(
                    {"ticker": ticker, "side": "yes",
                     "settle_cents": int(round(float(yes_val)))}
                )
            except (TypeError, ValueError):
                pass
        if no_val is not None:
            try:
                out.append(
                    {"ticker": ticker, "side": "no",
                     "settle_cents": int(round(float(no_val)))}
                )
            except (TypeError, ValueError):
                pass
    return out
