"""Explicit, deterministic order/position lifecycle state machine for Whale Shark.

Models EXACTLY the lifecycle required of a production execution bot:

    IDLE -> SIGNAL_VALIDATED -> RISK_APPROVED -> ORDER_SUBMITTED
         -> PARTIAL_FILL | FILLED -> POSITION_OPEN -> EXIT_PENDING
         -> CLOSED | RECONCILED
    (any non-terminal state) -> REJECTED | HALTED

Illegal transitions RAISE (never silently coerce) so a bug in the caller is
caught immediately instead of corrupting a position's recorded history — the
single source of truth every reconciliation/audit pass reads.

:class:`PositionStateStore` persists every transition to the lane's own SQLite
ledger DB (crash-safe: a process restart reads the LAST persisted row for a
``client_order_id`` and resumes from there instead of re-deciding from IDLE,
which would re-trigger sizing/guards on an already-submitted order).
"""

from __future__ import annotations

import logging
import sqlite3
import threading
import time
from dataclasses import dataclass
from enum import StrEnum
from pathlib import Path
from typing import Any

logger = logging.getLogger(__name__)

#: Lane-private state ledger — a dedicated table, never shared with another bot.
STATE_DB_PATH = "data/whale_shark_state.db"


class OrderState(StrEnum):
    """The exact lifecycle states required by the production spec."""

    IDLE = "IDLE"
    SIGNAL_VALIDATED = "SIGNAL_VALIDATED"
    RISK_APPROVED = "RISK_APPROVED"
    ORDER_SUBMITTED = "ORDER_SUBMITTED"
    PARTIAL_FILL = "PARTIAL_FILL"
    FILLED = "FILLED"
    POSITION_OPEN = "POSITION_OPEN"
    EXIT_PENDING = "EXIT_PENDING"
    CLOSED = "CLOSED"
    RECONCILED = "RECONCILED"
    REJECTED = "REJECTED"
    HALTED = "HALTED"


#: States from which no further transition is possible without a NEW client_order_id.
TERMINAL_STATES: frozenset[OrderState] = frozenset(
    {OrderState.CLOSED, OrderState.RECONCILED, OrderState.REJECTED, OrderState.HALTED}
)

#: The legal transition graph. REJECTED/HALTED are reachable from every
#: non-terminal state (a risk gate or an unhandled exception can abort at any
#: point) but the graph is still EXPLICIT — no transition not listed here is legal.
_TRANSITIONS: dict[OrderState, frozenset[OrderState]] = {
    OrderState.IDLE: frozenset({
        OrderState.SIGNAL_VALIDATED, OrderState.REJECTED, OrderState.HALTED,
    }),
    OrderState.SIGNAL_VALIDATED: frozenset({
        OrderState.RISK_APPROVED, OrderState.REJECTED, OrderState.HALTED,
    }),
    OrderState.RISK_APPROVED: frozenset({
        OrderState.ORDER_SUBMITTED, OrderState.REJECTED, OrderState.HALTED,
    }),
    OrderState.ORDER_SUBMITTED: frozenset({
        OrderState.PARTIAL_FILL, OrderState.FILLED, OrderState.REJECTED, OrderState.HALTED,
    }),
    OrderState.PARTIAL_FILL: frozenset({
        OrderState.PARTIAL_FILL,  # another partial fill on the same resting order
        OrderState.FILLED, OrderState.REJECTED, OrderState.HALTED,
    }),
    OrderState.FILLED: frozenset({
        OrderState.POSITION_OPEN, OrderState.HALTED,
    }),
    OrderState.POSITION_OPEN: frozenset({
        OrderState.EXIT_PENDING, OrderState.CLOSED, OrderState.HALTED,
    }),
    OrderState.EXIT_PENDING: frozenset({
        OrderState.CLOSED, OrderState.REJECTED, OrderState.HALTED,
    }),
    OrderState.CLOSED: frozenset({OrderState.RECONCILED}),
    OrderState.RECONCILED: frozenset(),
    OrderState.REJECTED: frozenset(),
    OrderState.HALTED: frozenset(),
}


class IllegalTransitionError(RuntimeError):
    """Raised when a transition is not permitted by :data:`_TRANSITIONS`."""


def can_transition(src: OrderState, dst: OrderState) -> bool:
    return dst in _TRANSITIONS.get(src, frozenset())


@dataclass(slots=True)
class PositionRecord:
    """The full, persisted lifecycle record for ONE client_order_id."""

    client_order_id: str
    window_id: str
    asset: str
    side: str
    state: OrderState = OrderState.IDLE
    requested_qty: int = 0
    filled_qty: int = 0
    avg_entry_cents: int = 0
    exit_price_cents: int = 0
    order_id: str = ""
    reason: str = ""
    created_at: float = 0.0
    updated_at: float = 0.0
    fee_cents: int = 0
    pnl_cents: int = 0

    @property
    def is_terminal(self) -> bool:
        return self.state in TERMINAL_STATES

    @property
    def is_open_position(self) -> bool:
        return self.state in (OrderState.POSITION_OPEN, OrderState.EXIT_PENDING)


class OrderStateMachine:
    """Enforces the explicit transition graph for ONE position/order.

    Pure in-memory transition logic (no I/O); :class:`PositionStateStore` is the
    durable side that a caller wires around this for crash-safety.
    """

    def __init__(self, record: PositionRecord) -> None:
        self.record = record

    @property
    def state(self) -> OrderState:
        return self.record.state

    def transition(
        self, dst: OrderState, *, reason: str = "", now: float | None = None, **fields: Any
    ) -> PositionRecord:
        """Move to ``dst`` if legal; raise :class:`IllegalTransitionError` otherwise.

        ``**fields`` may update any :class:`PositionRecord` attribute atomically
        with the transition (e.g. ``filled_qty=``, ``avg_entry_cents=``,
        ``order_id=``) so the state and its supporting data can never desync.
        """
        src = self.record.state
        if not can_transition(src, dst):
            raise IllegalTransitionError(
                f"illegal transition {src.value} -> {dst.value} "
                f"for client_order_id={self.record.client_order_id!r}"
            )
        for key, value in fields.items():
            if not hasattr(self.record, key):
                raise AttributeError(f"PositionRecord has no field {key!r}")
            setattr(self.record, key, value)
        self.record.state = dst
        self.record.reason = str(reason)
        self.record.updated_at = float(now if now is not None else time.time())
        return self.record


_SCHEMA = (
    """
    CREATE TABLE IF NOT EXISTS whale_shark_positions (
        client_order_id TEXT PRIMARY KEY,
        window_id TEXT NOT NULL,
        asset TEXT NOT NULL,
        side TEXT NOT NULL,
        state TEXT NOT NULL,
        requested_qty INTEGER NOT NULL DEFAULT 0,
        filled_qty INTEGER NOT NULL DEFAULT 0,
        avg_entry_cents INTEGER NOT NULL DEFAULT 0,
        exit_price_cents INTEGER NOT NULL DEFAULT 0,
        order_id TEXT NOT NULL DEFAULT '',
        reason TEXT NOT NULL DEFAULT '',
        created_at REAL NOT NULL,
        updated_at REAL NOT NULL,
        fee_cents INTEGER NOT NULL DEFAULT 0,
        pnl_cents INTEGER NOT NULL DEFAULT 0
    )
    """,
    "CREATE INDEX IF NOT EXISTS idx_ws_pos_state ON whale_shark_positions(state)",
    "CREATE INDEX IF NOT EXISTS idx_ws_pos_window ON whale_shark_positions(window_id)",
    # One append-only row per transition — the full audit trail of every state
    # change, independent of the "current state" table above.
    """
    CREATE TABLE IF NOT EXISTS whale_shark_transitions (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        client_order_id TEXT NOT NULL,
        src_state TEXT NOT NULL,
        dst_state TEXT NOT NULL,
        reason TEXT NOT NULL DEFAULT '',
        ts REAL NOT NULL
    )
    """,
    "CREATE INDEX IF NOT EXISTS idx_ws_trans_coid ON whale_shark_transitions(client_order_id)",
)


class PositionStateStore:
    """Crash-safe persistence for :class:`PositionRecord` + its transition log.

    ``upsert`` is called after EVERY successful :meth:`OrderStateMachine.transition`
    so a process restart can call :meth:`resume` for a ``client_order_id`` and
    continue from its last confirmed state instead of re-deciding from IDLE
    (which would re-run sizing/guards against an order that may already be live).
    """

    def __init__(self, path: str | Path = STATE_DB_PATH) -> None:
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

    def _row_to_record(self, row: sqlite3.Row) -> PositionRecord:
        return PositionRecord(
            client_order_id=str(row["client_order_id"]),
            window_id=str(row["window_id"]),
            asset=str(row["asset"]),
            side=str(row["side"]),
            state=OrderState(str(row["state"])),
            requested_qty=int(row["requested_qty"]),
            filled_qty=int(row["filled_qty"]),
            avg_entry_cents=int(row["avg_entry_cents"]),
            exit_price_cents=int(row["exit_price_cents"]),
            order_id=str(row["order_id"] or ""),
            reason=str(row["reason"] or ""),
            created_at=float(row["created_at"]),
            updated_at=float(row["updated_at"]),
            fee_cents=int(row["fee_cents"] or 0),
            pnl_cents=int(row["pnl_cents"] or 0),
        )

    def resume(self, client_order_id: str) -> PositionRecord | None:
        """The LAST persisted record for ``client_order_id``, or ``None`` if new."""
        with self._lock:
            row = self._conn.execute(
                "SELECT * FROM whale_shark_positions WHERE client_order_id=?",
                (str(client_order_id),),
            ).fetchone()
        return self._row_to_record(row) if row is not None else None

    def upsert(self, record: PositionRecord, *, src_state: OrderState | None = None) -> None:
        """Persist the current record AND append a transition-log row.

        ``src_state`` is the prior state (for the audit trail); omit it for the
        very first IDLE row of a brand-new position.
        """
        with self._lock:
            self._conn.execute(
                """
                INSERT INTO whale_shark_positions
                    (client_order_id, window_id, asset, side, state, requested_qty,
                     filled_qty, avg_entry_cents, exit_price_cents, order_id, reason,
                     created_at, updated_at, fee_cents, pnl_cents)
                VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)
                ON CONFLICT(client_order_id) DO UPDATE SET
                    fee_cents=excluded.fee_cents,
                    pnl_cents=excluded.pnl_cents,
                    state=excluded.state,
                    filled_qty=excluded.filled_qty,
                    avg_entry_cents=excluded.avg_entry_cents,
                    exit_price_cents=excluded.exit_price_cents,
                    order_id=excluded.order_id,
                    reason=excluded.reason,
                    updated_at=excluded.updated_at
                """,
                (
                    record.client_order_id, record.window_id, record.asset, record.side,
                    record.state.value, record.requested_qty, record.filled_qty,
                    record.avg_entry_cents, record.exit_price_cents, record.order_id,
                    record.reason, record.created_at, record.updated_at,
                    record.fee_cents, record.pnl_cents,
                ),
            )
            self._conn.execute(
                "INSERT INTO whale_shark_transitions "
                "(client_order_id, src_state, dst_state, reason, ts) VALUES (?,?,?,?,?)",
                (
                    record.client_order_id,
                    src_state.value if src_state is not None else "",
                    record.state.value, record.reason, record.updated_at,
                ),
            )
            self._conn.commit()

    def transitions_for(self, client_order_id: str) -> list[dict[str, Any]]:
        """Full ordered transition history for one position (audit trail)."""
        with self._lock:
            rows = self._conn.execute(
                "SELECT src_state, dst_state, reason, ts FROM whale_shark_transitions "
                "WHERE client_order_id=? ORDER BY id ASC",
                (str(client_order_id),),
            ).fetchall()
        return [dict(r) for r in rows]

    def open_positions(self) -> list[PositionRecord]:
        """Every record whose state is POSITION_OPEN or EXIT_PENDING (resume scan)."""
        with self._lock:
            rows = self._conn.execute(
                "SELECT * FROM whale_shark_positions WHERE state IN (?, ?)",
                (OrderState.POSITION_OPEN.value, OrderState.EXIT_PENDING.value),
            ).fetchall()
        return [self._row_to_record(r) for r in rows]

    def stale_in_states(
        self, states: tuple[OrderState, ...], max_age_sec: float, *, now: float | None = None
    ) -> list[PositionRecord]:
        """Records stuck in ``states`` longer than ``max_age_sec`` (orphan scan)."""
        cutoff = float(now if now is not None else time.time()) - float(max_age_sec)
        placeholders = ",".join("?" for _ in states)
        with self._lock:
            rows = self._conn.execute(
                f"SELECT * FROM whale_shark_positions WHERE state IN ({placeholders}) "  # noqa: S608
                "AND updated_at < ?",
                (*[s.value for s in states], cutoff),
            ).fetchall()
        return [self._row_to_record(r) for r in rows]

    def non_terminal_in_window(self, window_id: Any) -> list[PositionRecord]:
        """Every non-terminal record for ``window_id`` (per-window cap enforcement)."""
        terminal = tuple(s.value for s in TERMINAL_STATES)
        placeholders = ",".join("?" for _ in terminal)
        with self._lock:
            rows = self._conn.execute(
                f"SELECT * FROM whale_shark_positions WHERE window_id=? "  # noqa: S608
                f"AND state NOT IN ({placeholders})",
                (str(window_id), *terminal),
            ).fetchall()
        return [self._row_to_record(r) for r in rows]

    def close(self) -> None:
        with self._lock:
            self._conn.close()


__all__ = [
    "STATE_DB_PATH",
    "TERMINAL_STATES",
    "IllegalTransitionError",
    "OrderState",
    "OrderStateMachine",
    "PositionRecord",
    "PositionStateStore",
    "can_transition",
]
