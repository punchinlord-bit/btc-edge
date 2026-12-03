"""Hourly settlement accumulator + the ONE unified hourly Telegram recap.

WHY THIS EXISTS
===============
The old feed broadcast a ``🏁 [BTC 15m] WINDOW SETTLED`` card for *every*
per-window settlement (three assets x four windows per hour = up to 12 cards an
hour) plus ``⏰ 1 min left`` pings and shadow-settlement noise. That buried the
actual Whale Calls.

Per-window settlement broadcasts are now SUPPRESSED. Instead every closed
window is accumulated into this SQLite rollup (keyed ``asset + hour_ts``), and a
single ``📊 [HOURLY RECAP]`` message is emitted once per clock hour at ``:00``
by :func:`btc_edge.execution.broadcast_policy.hourly_digest_due`, and it is
delivered to the operator's PERSONAL BOT (the admin DM) — never the public group.

The rollup is deliberately its own database file (``data/hourly_rollup.db``) so
a corrupt/locked grader DB can never stop the recap from being sent, and so the
numbers survive a bot restart mid-hour.
"""

from __future__ import annotations

import logging
import sqlite3
import threading
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

logger = logging.getLogger(__name__)

__all__ = [
    "ASSET_ORDER",
    "DEFAULT_HOURLY_ROLLUP_DB_PATH",
    "HOURLY_DIGEST_RULE",
    "HourlyRollup",
    "format_hourly_digest",
    "get_hourly_rollup",
]

#: The three engines the recap always reports (order is fixed for readability).
ASSET_ORDER: tuple[str, ...] = ("BTC", "ETH", "SOL")

DEFAULT_HOURLY_ROLLUP_DB_PATH = "data/hourly_rollup.db"

#: The divider used by the recap card (matches the approved template).
HOURLY_DIGEST_RULE = "-" * 32

ROLLUP_SCHEMA = (
    """
    CREATE TABLE IF NOT EXISTS hourly_rollup (
        asset TEXT NOT NULL,
        hour_ts INTEGER NOT NULL,
        windows INTEGER NOT NULL DEFAULT 0,
        real_pnl REAL NOT NULL DEFAULT 0.0,
        shadow_wins INTEGER NOT NULL DEFAULT 0,
        shadow_losses INTEGER NOT NULL DEFAULT 0,
        real_wins INTEGER NOT NULL DEFAULT 0,
        real_losses INTEGER NOT NULL DEFAULT 0,
        PRIMARY KEY (asset, hour_ts)
    )
    """,
    "CREATE INDEX IF NOT EXISTS idx_rollup_hour ON hourly_rollup(hour_ts)",
)

_BUCKET_KEYS = (
    "windows",
    "real_pnl",
    "shadow_wins",
    "shadow_losses",
    "real_wins",
    "real_losses",
)


def _empty_bucket() -> dict[str, float]:
    return {k: 0.0 for k in _BUCKET_KEYS}


def _hour_start(ts: Any) -> int:
    """Floor ``ts`` to the top of its clock hour (UTC epoch seconds)."""
    try:
        return (int(float(ts)) // 3600) * 3600
    except (TypeError, ValueError):
        return (int(datetime.now(UTC).timestamp()) // 3600) * 3600


class HourlyRollup:
    """Thread-safe SQLite accumulator for per-window settlement results.

    One row per ``(asset, hour_ts)``. Every closed 15m window upserts its PnL and
    W/L into the bucket for its asset and hour, so the hourly recap can be built
    with a single SELECT instead of replaying the trade log.

    The store is fail-soft: any SQLite error is logged and swallowed so a locked
    or read-only database can never crash the trading loop. When persistence is
    unavailable the in-memory buckets still work for the current process.
    """

    def __init__(self, path: str | Path = DEFAULT_HOURLY_ROLLUP_DB_PATH) -> None:
        self._path = Path(path)
        self._lock = threading.RLock()
        self._memory: dict[tuple[str, int], dict[str, float]] = {}
        self._conn: sqlite3.Connection | None = None
        try:
            self._path.parent.mkdir(parents=True, exist_ok=True)
            conn = sqlite3.connect(str(self._path), check_same_thread=False)
            conn.row_factory = sqlite3.Row
            conn.execute("PRAGMA journal_mode=WAL")
            conn.execute("PRAGMA busy_timeout=5000")
            conn.execute("PRAGMA synchronous=NORMAL")
            for statement in ROLLUP_SCHEMA:
                conn.execute(statement)
            conn.commit()
            self._conn = conn
        except Exception as exc:  # noqa: BLE001 - persistence must never block trading
            logger.warning("hourly rollup: sqlite unavailable (%s); memory only", exc)
            self._conn = None

    # -- writes ----------------------------------------------------------
    def record_window(
        self,
        *,
        asset: Any,
        pnl: Any = 0.0,
        shadow_won: bool | None = None,
        real_won: bool | None = None,
        window_ts: Any = None,
    ) -> None:
        """Accumulate ONE closed 15m window into its ``(asset, hour)`` bucket.

        ``pnl`` is the REAL money result for the window (0.00 when nothing was
        wagered). ``shadow_won`` grades the AI's own directional call; ``real_won``
        is the real-money W/L (``None`` when no money was at risk, so a flat
        shadow window can never pollute the real ledger).
        """
        key_asset = str(asset or "").strip().upper()
        if not key_asset:
            return
        hour_ts = _hour_start(window_ts)
        try:
            pnl_val = float(pnl or 0.0)
        except (TypeError, ValueError):
            pnl_val = 0.0
        with self._lock:
            bucket = self._memory.setdefault((key_asset, hour_ts), _empty_bucket())
            bucket["windows"] += 1
            bucket["real_pnl"] += pnl_val
            if shadow_won is True:
                bucket["shadow_wins"] += 1
            elif shadow_won is False:
                bucket["shadow_losses"] += 1
            if real_won is True:
                bucket["real_wins"] += 1
            elif real_won is False:
                bucket["real_losses"] += 1
            self._persist(key_asset, hour_ts, bucket)

    def _persist(self, asset: str, hour_ts: int, bucket: dict[str, float]) -> None:
        """Upsert the in-memory bucket into SQLite (best-effort, never raises)."""
        conn = self._conn
        if conn is None:
            return
        try:
            conn.execute(
                "INSERT INTO hourly_rollup("
                "asset, hour_ts, windows, real_pnl, shadow_wins, shadow_losses, "
                "real_wins, real_losses"
                ") VALUES (?,?,?,?,?,?,?,?) "
                "ON CONFLICT(asset, hour_ts) DO UPDATE SET "
                "windows=excluded.windows, real_pnl=excluded.real_pnl, "
                "shadow_wins=excluded.shadow_wins, "
                "shadow_losses=excluded.shadow_losses, "
                "real_wins=excluded.real_wins, real_losses=excluded.real_losses",
                (
                    asset,
                    int(hour_ts),
                    int(bucket["windows"]),
                    float(bucket["real_pnl"]),
                    int(bucket["shadow_wins"]),
                    int(bucket["shadow_losses"]),
                    int(bucket["real_wins"]),
                    int(bucket["real_losses"]),
                ),
            )
            conn.commit()
        except Exception as exc:  # noqa: BLE001 - never block the OMS
            logger.debug("hourly rollup: persist failed (%s)", exc)

    # -- reads -----------------------------------------------------------
    def totals(self, hour_ts: Any = None) -> dict[str, dict[str, float]]:
        """Per-asset buckets for ``hour_ts`` plus an ``ALL`` aggregate row."""
        hour = _hour_start(hour_ts)
        with self._lock:
            rows = self._load_hour(hour)
        out: dict[str, dict[str, float]] = {}
        agg = _empty_bucket()
        for asset in ASSET_ORDER:
            bucket = rows.get(asset, _empty_bucket())
            out[asset] = dict(bucket)
            for k in _BUCKET_KEYS:
                agg[k] += float(bucket.get(k, 0.0) or 0.0)
        out["ALL"] = agg
        return out

    def _load_hour(self, hour_ts: int) -> dict[str, dict[str, float]]:
        """Merge the persisted rows with any in-memory-only buckets."""
        rows: dict[str, dict[str, float]] = {}
        conn = self._conn
        if conn is not None:
            try:
                fetched = conn.execute(
                    "SELECT asset, windows, real_pnl, shadow_wins, shadow_losses, "
                    "real_wins, real_losses FROM hourly_rollup WHERE hour_ts=?",
                    (int(hour_ts),),
                ).fetchall()
                for row in fetched:
                    rows[str(row["asset"])] = {
                        "windows": float(row["windows"] or 0),
                        "real_pnl": float(row["real_pnl"] or 0.0),
                        "shadow_wins": float(row["shadow_wins"] or 0),
                        "shadow_losses": float(row["shadow_losses"] or 0),
                        "real_wins": float(row["real_wins"] or 0),
                        "real_losses": float(row["real_losses"] or 0),
                    }
            except Exception as exc:  # noqa: BLE001 - read failures are cosmetic
                logger.debug("hourly rollup: read failed (%s)", exc)
        for (asset, ts), bucket in self._memory.items():
            if ts != hour_ts:
                continue
            # In-memory mirrors the persisted row; prefer the larger count so a
            # mid-write read can never under-report a settlement.
            existing = rows.get(asset)
            if existing is None or bucket["windows"] >= existing.get("windows", 0.0):
                rows[asset] = dict(bucket)
        return rows

    def close(self) -> None:
        """Close the underlying SQLite handle (tests / hot reload)."""
        with self._lock:
            if self._conn is not None:
                try:
                    self._conn.close()
                except Exception as exc:  # noqa: BLE001 - closing must never raise
                    logger.debug("hourly rollup: close failed (%s)", exc)
                self._conn = None


# --- process-wide singleton --------------------------------------------------
_ROLLUP: HourlyRollup | None = None
_ROLLUP_LOCK = threading.Lock()


def get_hourly_rollup(path: str | Path = DEFAULT_HOURLY_ROLLUP_DB_PATH) -> HourlyRollup:
    """Process-wide :class:`HourlyRollup` (created lazily, thread-safe)."""
    global _ROLLUP
    with _ROLLUP_LOCK:
        if _ROLLUP is None:
            _ROLLUP = HourlyRollup(path)
        return _ROLLUP


def _hour_label(hour_ts: Any) -> str:
    """``HH:00`` label in UTC for the recap header."""
    try:
        dt = datetime.fromtimestamp(int(hour_ts), tz=UTC)
    except (TypeError, ValueError, OSError, OverflowError):
        dt = datetime.now(UTC)
    return f"{dt:%H:00}"


def _as_int(value: Any, default: int = 0) -> int:
    try:
        return int(float(value or 0))
    except (TypeError, ValueError):
        return default


def _as_float(value: Any, default: float = 0.0) -> float:
    try:
        return float(value or 0.0)
    except (TypeError, ValueError):
        return default


def format_hourly_digest(
    *,
    hour_ts: Any,
    hour_pnl: Any,
    session_pnl: Any,
    shadow: dict[str, dict[str, Any]] | None = None,
    whale_signals: Any = 0,
    whale_fills: Any = 0,
    extra_lines: list[str] | None = None,
    healthy: bool = True,
) -> str:
    """Build the ONE unified hourly recap card (approved template).

    Layout::

        📊 [HOURLY RECAP] — 19:00 UTC
        --------------------------------
        💰 Net PnL (Hour): $+0.00 | Session: $+0.00
        🎯 Shadow Record:
           • BTC: 0W / 0L
           • ETH: 0W / 0L
           • SOL: 0W / 0L
           • AI Shadow Overall: 0W / 0L (0.0%)
        🐋 Whale Watch: 0 signals processed (0 filled)
        --------------------------------
        Status: Bot healthy | Execution gates active
    """
    shadow = shadow or {}
    hour_val = _as_float(hour_pnl)
    session_val = _as_float(session_pnl)

    total_w = total_l = 0
    asset_lines: list[str] = []
    for asset in ASSET_ORDER:
        bucket = shadow.get(asset) or {}
        w = _as_int(bucket.get("shadow_wins"))
        l = _as_int(bucket.get("shadow_losses"))
        total_w += w
        total_l += l
        asset_lines.append(f"   • {asset}: {w}W / {l}L")
    graded = total_w + total_l
    win_rate = (total_w / graded * 100.0) if graded else 0.0

    lines = [
        f"📊 [HOURLY RECAP] — {_hour_label(hour_ts)} UTC",
        HOURLY_DIGEST_RULE,
        f"💰 Net PnL (Hour): ${hour_val:+.2f} | Session: ${session_val:+.2f}",
        "🎯 Shadow Record:",
        *asset_lines,
        f"   • AI Shadow Overall: {total_w}W / {total_l}L ({win_rate:.1f}%)",
        f"🐋 Whale Watch: {_as_int(whale_signals)} signals processed "
        f"({_as_int(whale_fills)} filled)",
    ]
    for extra in extra_lines or []:
        text = str(extra or "").strip()
        if text:
            lines.append(text)
    lines.append(HOURLY_DIGEST_RULE)
    lines.append(
        "Status: Bot healthy | Execution gates active"
        if healthy
        else "Status: Degraded — check engine logs"
    )
    return "\n".join(lines)
