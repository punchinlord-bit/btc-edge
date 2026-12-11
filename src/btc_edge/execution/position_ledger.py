"""Persistent local position ledger + live-first resolver for cashout/exit flows.

An exit signal must close the account's REAL open position, but ``GET
/portfolio/positions`` can time out, return ``401`` (stale/removed wallet), or race a
fill that just settled. Relying on it alone means an exit either skips a live position
or — worse — places an unintended BUY when it cannot see the open contracts. This
module provides a persistent SQLite ledger (updated on every entry/exit fill) that the
exit path falls back to when the live read is unavailable.

Contract (matching ``dual_executor._position_side_and_qty``):
  * long YES -> ``side="yes"`` with a positive integer ``qty``;
  * long NO  -> ``side="no"`` with a positive integer ``qty``;
  * net open == 0 -> nothing to close (caller must SKIP, never BUY).

Pure/durable; the async resolver takes an injected ``client`` so tests drive a fake.
"""

from __future__ import annotations

import asyncio
import sqlite3
import threading
import time
from pathlib import Path
from typing import Any

DEFAULT_LEDGER_PATH = "data/cashout_position_ledger.db"
POSITIONS_TIMEOUT_S = 1.5

_SCHEMA = (
    """
    CREATE TABLE IF NOT EXISTS open_positions (
        account TEXT NOT NULL,
        ticker TEXT NOT NULL,
        side TEXT NOT NULL,
        qty INTEGER NOT NULL,
        updated_at REAL NOT NULL,
        PRIMARY KEY (account, ticker, side)
    )
    """,
    "CREATE INDEX IF NOT EXISTS idx_open_positions_account ON open_positions(account)",
)


def sell_instruction(held_side: str, qty: int) -> tuple[str, str, int]:
    """The ONLY legal exit order for a held position: ``(held_side, "sell", qty)``.

    ``action`` is ALWAYS ``"sell"`` and ``side`` is ALWAYS the held side (long YES
    closes by selling YES, long NO closes by selling NO). No caller can invert the
    side or substitute a BUY on a cashout/exit signal.
    """
    side = str(held_side or "").strip().lower()
    if side not in ("yes", "no"):
        raise ValueError(f"invalid held side: {held_side!r}")
    if qty < 0:
        raise ValueError(f"negative qty on exit: {qty}")
    return side, "sell", int(qty)


def position_side_and_qty(row: dict[str, Any]) -> tuple[str | None, int]:
    """Read Kalshi's signed ``position_fp`` (positive=YES, negative=NO) + legacy fields."""
    if not isinstance(row, dict):
        return None, 0
    fp = row.get("position_fp")
    if fp is not None:
        try:
            pos = float(str(fp))
        except (TypeError, ValueError):
            pos = 0.0
        if pos > 0:
            return ("yes", int(pos)) if int(pos) > 0 else (None, 0)
        if pos < 0:
            return ("no", int(-pos)) if int(-pos) > 0 else (None, 0)
        return None, 0
    raw = row.get("position")
    if raw is not None:
        try:
            pos = int(float(raw))
        except (TypeError, ValueError):
            pos = 0
        if pos > 0:
            return "yes", pos
        if pos < 0:
            return "no", abs(pos)
    try:
        yes = int(float(row.get("yes") or 0))
        no = int(float(row.get("no") or 0))
    except (TypeError, ValueError):
        yes = no = 0
    if yes > 0:
        return "yes", yes
    if no > 0:
        return "no", no
    return None, 0


def _row_matches(row: dict[str, Any], ticker: str, *, exact: bool = True) -> bool:
    """True when ``row`` belongs to ``ticker``.

    ``exact=True`` (the default) requires an EXACT contract match: an explicit exit
    ticker must never close a different window's contract in the same series. The
    series-prefix match is only for callers whose signal carried no contract id.
    """
    row_ticker = str(row.get("ticker") or "").strip().upper()
    want = str(ticker or "").strip().upper()
    if not row_ticker or not want:
        return False
    if row_ticker == want:
        return True
    if exact:
        return False
    series = want.split("-", 1)[0]
    return bool(series) and row_ticker.startswith(series + "-")


def extract_positions(payload: Any) -> list[dict[str, Any]]:
    """Open-position rows from a ``GET /portfolio/positions`` envelope."""
    if isinstance(payload, dict):
        rows = payload.get("market_positions") or payload.get("positions") or []
        return [r for r in rows if isinstance(r, dict)]
    return []


class PositionLedger:
    """Thread-safe, crash-safe local position ledger (SQLite WAL)."""

    def __init__(self, path: str | Path | None = None) -> None:
        # CALL-time default so tests can redirect ``DEFAULT_LEDGER_PATH``: a
        # def-time default let pytest write fake ADMIN positions into production.
        self._path = Path(path if path is not None else DEFAULT_LEDGER_PATH)
        self._path.parent.mkdir(parents=True, exist_ok=True)
        self._lock = threading.RLock()
        self._conn = sqlite3.connect(str(self._path), check_same_thread=False)
        self._conn.row_factory = sqlite3.Row
        with self._lock:
            self._conn.execute("PRAGMA journal_mode=WAL")
            self._conn.execute("PRAGMA busy_timeout=30000")
            for stmt in _SCHEMA:
                self._conn.execute(stmt)
            self._conn.commit()

    def record_entry(self, account: str, ticker: str, side: str, qty: int) -> None:
        side = str(side).strip().lower()
        if side not in ("yes", "no") or int(qty) <= 0:
            return
        with self._lock:
            self._conn.execute(
                "INSERT INTO open_positions (account, ticker, side, qty, updated_at) "
                "VALUES (?,?,?,?,?) "
                "ON CONFLICT(account, ticker, side) DO UPDATE SET "
                "qty=open_positions.qty + excluded.qty, updated_at=excluded.updated_at",
                (str(account), str(ticker).upper(), side, int(qty), time.time()),
            )
            self._conn.commit()

    def record_exit(self, account: str, ticker: str, side: str, qty: int) -> None:
        side = str(side).strip().lower()
        if side not in ("yes", "no") or int(qty) <= 0:
            return
        with self._lock:
            self._conn.execute(
                "UPDATE open_positions SET qty=qty-?, updated_at=? "
                "WHERE account=? AND ticker=? AND side=?",
                (int(qty), time.time(), str(account), str(ticker).upper(), side),
            )
            self._conn.execute("DELETE FROM open_positions WHERE qty <= 0")
            self._conn.commit()

    def sync_from_live(self, account: str, ticker: str, held: list[tuple[str, int]]) -> None:
        """Replace the ledger's view of ``(account, ticker)`` with the live truth."""
        with self._lock:
            self._conn.execute(
                "DELETE FROM open_positions WHERE account=? AND ticker=?",
                (str(account), str(ticker).upper()),
            )
            now = time.time()
            for side, qty in held:
                if qty > 0 and side in ("yes", "no"):
                    self._conn.execute(
                        "INSERT INTO open_positions (account, ticker, side, qty, updated_at) "
                        "VALUES (?,?,?,?,?)",
                        (str(account), str(ticker).upper(), side, int(qty), now),
                    )
            self._conn.commit()

    def open_for_ticker(self, account: str, ticker: str) -> list[tuple[str, int]]:
        with self._lock:
            rows = self._conn.execute(
                "SELECT side, qty FROM open_positions WHERE account=? AND ticker=? AND qty>0",
                (str(account), str(ticker).upper()),
            ).fetchall()
        return [(str(r["side"]), int(r["qty"])) for r in rows]

    def open_positions(self, account: str) -> list[dict[str, Any]]:
        with self._lock:
            rows = self._conn.execute(
                "SELECT ticker, side, qty, updated_at FROM open_positions "
                "WHERE account=? AND qty>0 ORDER BY ticker, side",
                (str(account),),
            ).fetchall()
        return [dict(r) for r in rows]

    def close(self) -> None:
        with self._lock:
            self._conn.close()


async def resolve_held_rows(
    client: Any,
    account: str,
    ticker: str,
    *,
    ledger: PositionLedger,
    wanted_side: str | None = None,
    exact_ticker: bool = True,
    timeout_s: float = POSITIONS_TIMEOUT_S,
) -> list[tuple[str, int, str]]:
    """Resolve held ``(side, qty, row_ticker)`` triples for ``account``.

    Live-first with a persistent-ledger fallback. Each triple carries the position
    row's OWN ticker, so a series-fallback match can never be relabelled (and sold)
    as a different contract. An empty result means ``no_open_position`` — the
    caller MUST skip, never submit a new BUY.
    """
    want = str(ticker or "").strip().upper()
    live: list[tuple[str, int, str]] = []
    try:
        payload = await asyncio.wait_for(
            client.get_positions(limit=200), timeout=timeout_s
        )
        for row in extract_positions(payload):
            if not _row_matches(row, want, exact=exact_ticker):
                continue
            side, qty = position_side_and_qty(row)
            if side is None or qty <= 0:
                continue
            if wanted_side and side != wanted_side:
                continue
            live.append((side, qty, str(row.get("ticker") or "").strip().upper()))
        # Live succeeded: reconcile the ledger to the live truth, per real ticker.
        by_ticker: dict[str, list[tuple[str, int]]] = {want: []}
        for side, qty, row_ticker in live:
            by_ticker.setdefault(row_ticker, []).append((side, qty))
        for row_ticker, pairs in by_ticker.items():
            ledger.sync_from_live(account, row_ticker, pairs)
        return live
    except TimeoutError:
        _log_positions_lookup_failure(account, want, "timeout")
    except Exception as exc:  # noqa: BLE001 - 401 / transport / parse all fall back
        _log_positions_lookup_failure(account, want, f"{type(exc).__name__}: {exc}")

    # Ledger fallback is ALWAYS exact-ticker (conservative: never guess a contract).
    held = ledger.open_for_ticker(account, want)
    if wanted_side:
        held = [(s, q) for s, q in held if s == wanted_side]
    return [(s, q, want) for s, q in held]


async def resolve_held_positions(
    client: Any,
    account: str,
    ticker: str,
    *,
    ledger: PositionLedger,
    wanted_side: str | None = None,
    exact_ticker: bool = True,
    timeout_s: float = POSITIONS_TIMEOUT_S,
) -> list[tuple[str, int]]:
    """``(side, qty)`` view of :func:`resolve_held_rows` (exact ticker by default)."""
    rows = await resolve_held_rows(
        client, account, ticker, ledger=ledger, wanted_side=wanted_side,
        exact_ticker=exact_ticker, timeout_s=timeout_s,
    )
    return [(s, q) for s, q, _t in rows]


def _log_positions_lookup_failure(account: str, ticker: str, detail: str) -> None:
    import logging

    logging.getLogger(__name__).warning(
        "cashout positions lookup failed for %s %s (%s); falling back to local ledger",
        account, ticker, detail,
    )


__all__ = [
    "DEFAULT_LEDGER_PATH",
    "POSITIONS_TIMEOUT_S",
    "PositionLedger",
    "extract_positions",
    "position_side_and_qty",
    "resolve_held_positions",
    "resolve_held_rows",
    "sell_instruction",
]

