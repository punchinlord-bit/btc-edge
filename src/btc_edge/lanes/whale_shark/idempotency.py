"""Deterministic client-order-id generation + idempotent submission tracking.

WHY THIS EXISTS
---------------
``WhaleSharkOrder`` (execution_adapter.py) previously carried no identity at all:
every call to ``adapter.submit()`` produced a fresh paper/live fill with no way to
tell "this is the SAME decision retried after a crash" from "this is a genuinely
new order". A process restart mid-window, a retried HTTP timeout, or a duplicated
window-source tick would therefore risk firing the exact same economic decision
twice.

:func:`client_order_id_for` derives a STABLE id purely from the decision's own
inputs — window, asset, side, edge name and a short hash of the signal's economic
content (price + contracts + mode). The SAME decision always yields the SAME id;
a genuinely different decision (different price, different contracts, a retried
tick with a moved book) yields a DIFFERENT id, so it is never silently dropped.

:class:`IdempotencyStore` is the durable (SQLite, same WAL conventions as
``WhaleSharkLedger``) side: it records the OUTCOME of a client_order_id the first
time it is actually submitted, and :meth:`IdempotencyStore.claim` returns the
previously-recorded outcome on every subsequent attempt for the SAME id instead of
re-submitting. This is a ``CLAIM-THEN-SUBMIT`` pattern (mirrors
``kings_picks.audit.WhaleAlphaLogger.record_discord_message_id``): the row is
inserted atomically via ``INSERT OR IGNORE`` BEFORE the network call, so a crash
between claim and network response leaves a ``PENDING`` row that the caller's own
orphan-recovery pass (``circuit_breakers.detect_orphaned_claims``) can resolve —
never a silent double-fire.
"""

from __future__ import annotations

import hashlib
import sqlite3
import threading
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any

#: Lane-private idempotency ledger — never shared with any other bot's DB.
IDEMPOTENCY_DB_PATH = "data/whale_shark_idempotency.db"

#: Claim lifecycle. PENDING means "claimed, network call in flight or crashed
#: before recording an outcome" — the orphan scan promotes a PENDING row older
#: than its TTL to FAILED so it can be safely retried under a NEW client_order_id
#: (the stale PENDING itself is never resubmitted).
STATUS_PENDING = "PENDING"
STATUS_SUBMITTED = "SUBMITTED"
STATUS_FAILED = "FAILED"

_SCHEMA = (
    """
    CREATE TABLE IF NOT EXISTS whale_shark_idempotency (
        client_order_id TEXT PRIMARY KEY,
        window_id TEXT NOT NULL,
        asset TEXT NOT NULL,
        side TEXT NOT NULL,
        edge_name TEXT NOT NULL DEFAULT '',
        signal_hash TEXT NOT NULL,
        status TEXT NOT NULL DEFAULT 'PENDING',
        order_id TEXT NOT NULL DEFAULT '',
        filled_contracts INTEGER NOT NULL DEFAULT 0,
        fill_price_cents INTEGER NOT NULL DEFAULT 0,
        is_paper INTEGER NOT NULL DEFAULT 1,
        reason TEXT NOT NULL DEFAULT '',
        claimed_at REAL NOT NULL,
        resolved_at REAL
    )
    """,
    "CREATE INDEX IF NOT EXISTS idx_ws_idem_window ON whale_shark_idempotency(window_id)",
    "CREATE INDEX IF NOT EXISTS idx_ws_idem_status ON whale_shark_idempotency(status)",
)


def signal_hash(
    *, price_cents: int, contracts: int, is_maker: bool, resolution_mode: str = ""
) -> str:
    """Short, stable hash of the economically-meaningful order parameters.

    Deliberately EXCLUDES timestamps/book snapshots (those legitimately change
    tick to tick without changing the decision) and includes only what would
    make re-submitting a genuinely different order: price, size, maker/taker,
    and the strike-anchor resolution mode (so a decision made against a
    ``pending`` anchor is distinct from the same price decided against a
    ``locked`` one).
    """
    raw = f"{int(price_cents)}|{int(contracts)}|{bool(is_maker)}|{str(resolution_mode)}"
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()[:16]


def client_order_id_for(
    *,
    window_id: Any,
    asset: str,
    side: str,
    edge_name: str,
    price_cents: int,
    contracts: int,
    is_maker: bool = False,
    resolution_mode: str = "",
) -> str:
    """Deterministic client order id: identical inputs -> identical id, always.

    Format: ``ws-<window_id>-<asset>-<side>-<edge_short>-<signal_hash>``. Kalshi
    accepts an arbitrary client-supplied id on ``place_order(client_order_id=...)``,
    so submitting with this id twice (retry, restart, duplicate tick) is safe at
    the EXCHANGE layer too — not just inside this lane's own idempotency store.
    """
    h = signal_hash(
        price_cents=price_cents, contracts=contracts, is_maker=is_maker,
        resolution_mode=resolution_mode,
    )
    edge_short = "".join(ch for ch in str(edge_name or "edge") if ch.isalnum())[:12] or "edge"
    side_norm = "yes" if str(side).strip().lower() == "yes" else "no"
    # Kalshi V2 caps client_order_id at 64 chars from [A-Za-z0-9_-:+=/]; the old
    # ``ws-<window>-<asset>-<side>-<edge>-<hash16>`` form ran 63-64 chars (zero
    # headroom). Hash every variable part into a <=40-char deterministic id.
    from btc_edge.connectors.kalshi_client import compact_client_order_id

    asset_tag = "".join(ch for ch in str(asset).upper() if ch.isalnum())[:5] or "X"
    return compact_client_order_id(
        f"ws-{asset_tag}-{side_norm}", window_id, str(asset).upper(), side_norm, edge_short, h
    )


@dataclass(slots=True)
class ClaimResult:
    """Outcome of :meth:`IdempotencyStore.claim`."""

    client_order_id: str
    is_new: bool
    status: str
    order_id: str = ""
    filled_contracts: int = 0
    fill_price_cents: int = 0
    is_paper: bool = True
    reason: str = ""

    @property
    def already_resolved(self) -> bool:
        """True when a PRIOR attempt already reached a terminal outcome."""
        return not self.is_new and self.status in (STATUS_SUBMITTED, STATUS_FAILED)


class IdempotencyStore:
    """Thread-safe, lane-private, crash-safe idempotency ledger (SQLite WAL)."""

    def __init__(self, path: str | Path = IDEMPOTENCY_DB_PATH) -> None:
        self._path = Path(path)
        self._path.parent.mkdir(parents=True, exist_ok=True)
        self._lock = threading.RLock()
        self._conn = sqlite3.connect(str(self._path), check_same_thread=False)
        self._conn.row_factory = sqlite3.Row
        with self._lock:
            self._conn.execute("PRAGMA journal_mode=WAL")
            self._conn.execute("PRAGMA busy_timeout=30000")
            for statement in _SCHEMA:
                self._conn.execute(statement)
            self._conn.commit()

    def claim(
        self, client_order_id: str, *, window_id: Any, asset: str, side: str,
        edge_name: str = "", sig_hash: str = "", now: float | None = None,
    ) -> ClaimResult:
        """Atomically claim ``client_order_id`` BEFORE any network call.

        ``INSERT OR IGNORE`` makes the claim race-safe across threads/processes
        sharing this DB file: exactly one caller observes ``is_new=True`` for a
        given id; every other caller (a retry, a duplicate tick, a restarted
        process) observes the EXISTING row and must not submit again.
        """
        ts = float(now if now is not None else time.time())
        with self._lock:
            cur = self._conn.execute(
                "INSERT OR IGNORE INTO whale_shark_idempotency "
                "(client_order_id, window_id, asset, side, edge_name, signal_hash, "
                " status, claimed_at) VALUES (?,?,?,?,?,?,?,?)",
                (
                    str(client_order_id), str(window_id), str(asset).upper(),
                    str(side).lower(), str(edge_name), str(sig_hash),
                    STATUS_PENDING, ts,
                ),
            )
            self._conn.commit()
            is_new = cur.rowcount > 0
            row = self._conn.execute(
                "SELECT * FROM whale_shark_idempotency WHERE client_order_id=?",
                (str(client_order_id),),
            ).fetchone()
        assert row is not None  # noqa: S101 - guaranteed by the INSERT/SELECT above
        return ClaimResult(
            client_order_id=str(row["client_order_id"]),
            is_new=is_new,
            status=str(row["status"]),
            order_id=str(row["order_id"] or ""),
            filled_contracts=int(row["filled_contracts"] or 0),
            fill_price_cents=int(row["fill_price_cents"] or 0),
            is_paper=bool(row["is_paper"]),
            reason=str(row["reason"] or ""),
        )

    def resolve(
        self,
        client_order_id: str,
        *,
        status: str,
        order_id: str = "",
        filled_contracts: int = 0,
        fill_price_cents: int = 0,
        is_paper: bool = True,
        reason: str = "",
        now: float | None = None,
    ) -> bool:
        """Record the FINAL outcome for a claimed id. Returns False if unknown."""
        ts = float(now if now is not None else time.time())
        with self._lock:
            cur = self._conn.execute(
                "UPDATE whale_shark_idempotency SET status=?, order_id=?, "
                "filled_contracts=?, fill_price_cents=?, is_paper=?, reason=?, "
                "resolved_at=? WHERE client_order_id=?",
                (
                    str(status), str(order_id), int(filled_contracts),
                    int(fill_price_cents), 1 if is_paper else 0, str(reason), ts,
                    str(client_order_id),
                ),
            )
            self._conn.commit()
            return cur.rowcount > 0

    def pending_older_than(self, max_age_sec: float, *, now: float | None = None) -> list[dict[str, Any]]:
        """PENDING rows whose claim is older than ``max_age_sec`` (crash orphans).

        A row stuck in PENDING past this TTL means the process died between the
        claim and recording an outcome — it is neither confirmed submitted nor
        confirmed failed. The caller must reconcile against the exchange/ledger
        before deciding whether to mark it FAILED (safe to retry under a new id)
        or SUBMITTED (the order actually went through and must not be repeated).
        """
        ts = float(now if now is not None else time.time())
        cutoff = ts - float(max_age_sec)
        with self._lock:
            rows = self._conn.execute(
                "SELECT * FROM whale_shark_idempotency WHERE status=? AND claimed_at < ?",
                (STATUS_PENDING, cutoff),
            ).fetchall()
        return [dict(r) for r in rows]

    def get(self, client_order_id: str) -> dict[str, Any] | None:
        with self._lock:
            row = self._conn.execute(
                "SELECT * FROM whale_shark_idempotency WHERE client_order_id=?",
                (str(client_order_id),),
            ).fetchone()
        return dict(row) if row is not None else None

    def close(self) -> None:
        with self._lock:
            self._conn.close()


__all__ = [
    "IDEMPOTENCY_DB_PATH",
    "STATUS_FAILED",
    "STATUS_PENDING",
    "STATUS_SUBMITTED",
    "ClaimResult",
    "IdempotencyStore",
    "client_order_id_for",
    "signal_hash",
]

