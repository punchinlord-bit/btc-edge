"""Cross-process SQLite coordination primitives.

Ticker leases prevent concurrent submissions, not persistent position exposure.
A lease expiry is not proof that an exchange order has been canceled or filled;
callers must reconcile orders and positions before initiating another trade.
"""
from __future__ import annotations

import contextlib
import json
import math
import os
import sqlite3
import sys
import time
import uuid
from collections.abc import Iterator
from pathlib import Path
from typing import Any

_EVENT_PREFIX_SEP = "-T"

DEFAULT_LOCK_DB = Path("data/state_locks.db")

# Stable account identifiers for the process-wide ticker leases. The primary
# BTC-Edge account and the partner account hold their OWN lease on a ticker, so
# both wallets can still fire the same whale signal in parallel while no single
# account ever double-submits on the same contract.
PRIMARY_ACCOUNT_ID = "kalshi-primary"
PARTNER_ACCOUNT_ID = "kalshi-partner"
#: Tier-3 SHIPMATE wallet (@l1lmanss). A SEPARATE lease namespace so the third
#: wallet can hold its own ticker lease without colliding with ADMIN/PARTNER.
SHIPMATE_ACCOUNT_ID = "kalshi-shipmate"
#: Tier-4 KAIDONNO wallet (@kaidonno). A SEPARATE lease namespace so the fourth
#: wallet holds its own ticker lease without colliding with ADMIN/PARTNER/SHIPMATE.
KAIDONNO_ACCOUNT_ID = "kalshi-kaidonno"
#: Full-access tenant @skubycx (6141174343). A SEPARATE lease namespace so the
#: tenant's own wallet holds its ticker lease without colliding with the static
#: ADMIN/PARTNER/SHIPMATE/KAIDONNO lanes.
SKUBYCX_ACCOUNT_ID = "kalshi-skubycx"
# The whale-follow engine submits on the SAME physical ADMIN wallet as the
# baseline 15m TradingLoop, but it must never be blocked by a lease the baseline
# loop is holding on that ticker — the whale call is the higher-conviction signal
# and preempts the baseline engine (see KINGS_PREEMPTION). A distinct lease id
# keeps the double-submit guard per-engine without cross-engine starvation.
WHALE_PRIMARY_ACCOUNT_ID = "kalshi-whale-primary"
DEFAULT_TICKER_LOCK_TTL_SEC = 120.0
# Event-level leases. A ticker lease only stops a duplicate submit on the SAME
# strike; it does NOT stop the hourly sniper buying T94750, T95000 and T95250
# inside the same hour (observed live: KXBTCD-26NOV0723 fired BOTH T75699.99 and
# T75799.99). An event lease keys on the whole event window (KXBTCD-26NOV0810) so
# ONE position per hourly window is the hard ceiling.
DEFAULT_EVENT_LOCK_TTL_SEC = 3600.0

# --- Regime lease policies ---------------------------------------------------
# The event lease is first-writer-wins by default (Regime A/B/C). Two historical
# regimes need different semantics or the lease blocks a trade the provider
# actually took:
#
# * Regime D — ``FLIP_OVERRIDE``. A same-window directional reversal is a real
#   call in the tape (e.g. 10/30 21:16a UP sold 33.7c -> 21:16b DOWN settled 100c).
#   A first-writer-wins lease would refuse the second leg because the first leg
#   still owns the window. The flip must be allowed to preempt its own window.
# * Regime E — ``SWEEP``. A correlated hourly sweep deliberately buys several
#   strikes in ONE window (11/05 11:01 bought T94000 + T93000 + T92000). The
#   lease must permit stacked legs, but the aggregate is firewall-capped so the
#   sweep can never become a 100%-of-bankroll correlated bomb.
REGIME_LEASE_STANDARD = "STANDARD"
REGIME_LEASE_FLIP = "FLIP_OVERRIDE"
REGIME_LEASE_SWEEP = "SWEEP"
LEASE_REGIMES: frozenset[str] = frozenset(
    {REGIME_LEASE_STANDARD, REGIME_LEASE_FLIP, REGIME_LEASE_SWEEP}
)
# Regime E ceilings: at most four strikes inside one hourly window, and the
# summed leg allocation may never exceed 40% of bankroll.
MAX_SWEEP_LEGS = 4
SWEEP_FIREWALL_PCT = 0.40


def event_prefix_of(ticker: str) -> str:
    """Reduce a strike ticker to its event window prefix.

    ``KXBTCD-26NOV0810-T95000`` -> ``KXBTCD-26NOV0810``.

    A 15m ticker (``KXBTC15M-26NOV080600-00``) carries no ``-T`` strike suffix,
    so the whole ticker is its own event window.
    """
    t = str(ticker or "").strip().upper()
    if not t:
        return ""
    return t.split(_EVENT_PREFIX_SEP)[0]


def _owner_alive(owner: str) -> bool:
    """True when the process that wrote a lease is still running.

    A lease token is ``<pid>:<uuid>``. A crashed process leaves its lease behind
    until TTL expiry, and the 3600s event TTL would then block the whole hour
    (observed: a dead pytest process's ``KXBTCD`` lease blocked every later run).
    Checking the pid lets a dead owner's lease be reclaimed immediately instead.

    ``os.kill(pid, 0)`` is NOT usable as a probe on Windows: CPython's ``os.kill``
    routes anything that is not CTRL_C_EVENT/CTRL_BREAK_EVENT to
    ``TerminateProcess``, so signalling 0 would KILL the process. ``OpenProcess``
    + ``GetExitCodeProcess`` is used there instead. Any uncertainty returns True,
    so a live lease is never stolen.
    """
    pid_part = str(owner or "").split(":", 1)[0].strip()
    if not pid_part.isdigit():
        return True  # unknown owner format -> never steal a live lease
    pid = int(pid_part)
    if pid == os.getpid():
        return True
    if sys.platform == "win32":
        try:
            import ctypes

            kernel32 = ctypes.windll.kernel32  # type: ignore[attr-defined]
            # PROCESS_QUERY_LIMITED_INFORMATION — enough to read the exit code.
            handle = kernel32.OpenProcess(0x1000, False, pid)
            if not handle:
                return False
            try:
                code = ctypes.c_ulong(0)
                if kernel32.GetExitCodeProcess(handle, ctypes.byref(code)):
                    return code.value == 259  # STILL_ACTIVE
                return True
            finally:
                kernel32.CloseHandle(handle)
        except Exception:  # noqa: BLE001 - a liveness probe must never break a lease
            return True
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True  # exists, just not ours
    except OSError:
        return False
    return True


class StateCoordinator:
    def __init__(self, path: str | Path = DEFAULT_LOCK_DB) -> None:
        self.path = Path(path).resolve()
        self.path.parent.mkdir(parents=True, exist_ok=True)
        with self.transaction() as conn:
            conn.execute(
                "CREATE TABLE IF NOT EXISTS ticker_leases ("
                "account_id TEXT NOT NULL, ticker TEXT NOT NULL, owner TEXT NOT NULL, "
                "expires REAL NOT NULL, PRIMARY KEY(account_id, ticker))"
            )
            # Event-level leases: ONE position per hourly event window. This is
            # what stops multi-strike stacking (T94750 + T95000 + T95250 in the
            # same hour) that a per-ticker lease can never catch.
            #
            # ``regime`` / ``legs`` / ``alloc_pct`` / ``leg_owners`` carry the
            # Regime D (FLIP_OVERRIDE) and Regime E (SWEEP) policy state, so one
            # row describes either a single-leg window or a bounded multi-strike
            # sweep. Existing databases are upgraded in place by
            # :meth:`_migrate_event_leases`.
            conn.execute(
                "CREATE TABLE IF NOT EXISTS event_leases ("
                "account_id TEXT NOT NULL, event_prefix TEXT NOT NULL, owner TEXT NOT NULL, "
                "expires REAL NOT NULL, regime TEXT NOT NULL DEFAULT 'STANDARD', "
                "legs INTEGER NOT NULL DEFAULT 1, alloc_pct REAL NOT NULL DEFAULT 0.0, "
                "started_at REAL NOT NULL DEFAULT 0.0, leg_owners TEXT NOT NULL DEFAULT '', "
                "leg_allocs TEXT NOT NULL DEFAULT '[]', "
                "PRIMARY KEY(account_id, event_prefix))"
            )
            self._migrate_event_leases(conn)

    @contextlib.contextmanager
    def transaction(self) -> Iterator[sqlite3.Connection]:
        conn = sqlite3.connect(str(self.path), timeout=30, isolation_level=None)
        # ``sqlite3.Row`` lets the regime-aware lease queries address columns by
        # name. Integer indexing and tuple unpacking still work, so the existing
        # ``for (owner,) in rows`` call sites are unaffected.
        conn.row_factory = sqlite3.Row
        try:
            conn.execute("PRAGMA busy_timeout=30000")
            conn.execute("PRAGMA journal_mode=WAL")
            conn.execute("BEGIN IMMEDIATE")
            yield conn
            conn.commit()
        except BaseException:
            conn.rollback()
            raise
        finally:
            conn.close()

    @staticmethod
    def _migrate_event_leases(conn: sqlite3.Connection) -> None:
        """Add the Regime D/E columns to a pre-existing ``event_leases`` table.

        ``CREATE TABLE IF NOT EXISTS`` is a no-op once the table exists, so a
        database written by an older engine keeps the original four-column
        schema and every regime-aware query would fail with ``no such column``.
        ``ALTER TABLE ... ADD COLUMN`` is additive and safe to re-run on every
        start-up, so this is the migration hook rather than a version table.
        """
        existing = {
            str(row[1])
            for row in conn.execute("PRAGMA table_info(event_leases)").fetchall()
        }
        for name, ddl in (
            ("regime", "TEXT NOT NULL DEFAULT 'STANDARD'"),
            ("legs", "INTEGER NOT NULL DEFAULT 1"),
            ("alloc_pct", "REAL NOT NULL DEFAULT 0.0"),
            ("started_at", "REAL NOT NULL DEFAULT 0.0"),
            ("leg_owners", "TEXT NOT NULL DEFAULT ''"),
            # ``leg_allocs`` is a JSON list parallel to ``leg_owners`` so a leg
            # release can give its OWN allocation back to the firewall instead of
            # leaving the window permanently inflated.
            ("leg_allocs", "TEXT NOT NULL DEFAULT '[]'"),
        ):
            if name not in existing:
                conn.execute(
                    f"ALTER TABLE event_leases ADD COLUMN {name} {ddl}"  # noqa: S608
                )

    _LEASE_TABLES = {
        "ticker_leases": "ticker",
        "event_leases": "event_prefix",
    }

    def _prune_dead_owner(
        self,
        conn: sqlite3.Connection,
        *,
        table: str,
        account_id: str,
        key: str,
    ) -> None:
        """Reclaim a lease whose owner process has died (before its TTL elapsed).

        ``table`` is whitelisted to the two known lease tables so a caller can
        never smuggle an identifier into the SQL.
        """
        key_col = self._LEASE_TABLES.get(table)
        if key_col is None:
            raise ValueError(f"unknown lease table {table!r}")
        rows = conn.execute(
            f"SELECT owner FROM {table} WHERE account_id=? AND {key_col}=?",  # noqa: S608
            (account_id, key),
        ).fetchall()
        for (owner,) in rows:
            if not _owner_alive(owner):
                conn.execute(
                    f"DELETE FROM {table} WHERE account_id=? AND {key_col}=? AND owner=?",  # noqa: S608
                    (account_id, key, owner),
                )

    def try_acquire_ticker_lock(self, account_id: str, ticker: str, ttl_sec: float = 120) -> str | None:
        """Acquire an account/ticker lease, returning its unguessable ownership token."""
        account_id, ticker = str(account_id).strip(), str(ticker).strip().upper()
        if not account_id or not ticker or not math.isfinite(ttl_sec) or ttl_sec <= 0:
            raise ValueError("account, ticker and positive finite lease duration required")
        now, owner = time.time(), f"{os.getpid()}:{uuid.uuid4().hex}"
        with self.transaction() as conn:
            conn.execute("DELETE FROM ticker_leases WHERE account_id=? AND ticker=? AND expires<=?",
                         (account_id, ticker, now))
            self._prune_dead_owner(
                conn, table="ticker_leases", account_id=account_id, key=ticker
            )
            cursor = conn.execute(
                "INSERT OR IGNORE INTO ticker_leases(account_id,ticker,owner,expires) VALUES (?,?,?,?)",
                (account_id, ticker, owner, now + ttl_sec),
            )
            return owner if cursor.rowcount == 1 else None

    def release_ticker_lock(self, account_id: str, ticker: str, owner: str) -> bool:
        """Release only the lease held by owner, never a successor's lease."""
        with self.transaction() as conn:
            cursor = conn.execute(
                "DELETE FROM ticker_leases WHERE account_id=? AND ticker=? AND owner=?",
                (str(account_id).strip(), str(ticker).strip().upper(), owner),
            )
            return cursor.rowcount == 1

    # -- event-level leases (ONE position per hourly event window) -----------

    def try_acquire_event_lock(
        self,
        account_id: str,
        event_prefix: str,
        ttl_sec: float = DEFAULT_EVENT_LOCK_TTL_SEC,
        *,
        regime: str = REGIME_LEASE_STANDARD,
        leg_alloc_pct: float = 0.0,
        max_legs: int = MAX_SWEEP_LEGS,
        firewall_pct: float = SWEEP_FIREWALL_PCT,
    ) -> str | None:
        """Acquire an account/event-window lease, returning its ownership token.

        ``event_prefix`` is the hourly window (``KXBTCD-26NOV0810``), so every
        strike inside that window shares ONE lease. The first strike to win the
        lease owns the hour; any other strike in the same window is blocked.

        ``regime`` selects one of three lease policies:

        ``STANDARD`` (Regimes A/B/C)
            First writer wins. A sibling strike is refused until the lease
            expires or its owner releases it.

        ``FLIP_OVERRIDE`` (Regime D)
            A same-window directional reversal deliberately preempts the leg it
            reverses. The existing row is discarded and re-issued to the new
            owner so the flip can never be blocked by the position it exists to
            offset. ``legs`` resets to 1 and the allocation counter restarts from
            this leg's ``leg_alloc_pct``.

        ``SWEEP`` (Regime E)
            A correlated multi-strike hourly sweep may stack legs inside ONE
            window. Two ceilings still apply: ``max_legs`` legs, and the summed
            ``leg_alloc_pct`` may never exceed ``firewall_pct`` (40% of bankroll).
            Returns ``None`` as soon as either ceiling is hit, so the sweep is
            bounded by construction rather than by luck.
        """
        account_id = str(account_id).strip()
        event_prefix = str(event_prefix).strip().upper()
        regime = str(regime or REGIME_LEASE_STANDARD).strip().upper()
        if not account_id or not event_prefix or not math.isfinite(ttl_sec) or ttl_sec <= 0:
            raise ValueError("account, event prefix and positive finite lease duration required")
        if regime not in LEASE_REGIMES:
            raise ValueError(f"unknown lease regime {regime!r}")
        alloc = max(0.0, float(leg_alloc_pct))
        now, owner = time.time(), f"{os.getpid()}:{uuid.uuid4().hex}"
        with self.transaction() as conn:
            conn.execute(
                "DELETE FROM event_leases WHERE account_id=? AND event_prefix=? AND expires<=?",
                (account_id, event_prefix, now),
            )
            # A crashed engine's lease would otherwise block the whole hour.
            self._prune_dead_owner(
                conn, table="event_leases", account_id=account_id, key=event_prefix
            )
            row = conn.execute(
                "SELECT regime, legs, alloc_pct, leg_owners, leg_allocs FROM event_leases "
                "WHERE account_id=? AND event_prefix=?",
                (account_id, event_prefix),
            ).fetchone()

            # -- Regime D: the reversal always wins its own window ------------
            if regime == REGIME_LEASE_FLIP:
                conn.execute(
                    "DELETE FROM event_leases WHERE account_id=? AND event_prefix=?",
                    (account_id, event_prefix),
                )
                conn.execute(
                    "INSERT INTO event_leases(account_id,event_prefix,owner,expires,"
                    "regime,legs,alloc_pct,started_at,leg_owners,leg_allocs) "
                    "VALUES (?,?,?,?,?,?,?,?,?,?)",
                    (
                        account_id, event_prefix, owner, now + ttl_sec,
                        regime, 1, alloc, now, json.dumps([owner]), json.dumps([alloc]),
                    ),
                )
                return owner

            # -- empty window: first writer wins in every regime --------------
            if row is None:
                cursor = conn.execute(
                    "INSERT OR IGNORE INTO event_leases(account_id,event_prefix,owner,"
                    "expires,regime,legs,alloc_pct,started_at,leg_owners,leg_allocs) "
                    "VALUES (?,?,?,?,?,?,?,?,?,?)",
                    (
                        account_id, event_prefix, owner, now + ttl_sec,
                        regime, 1, alloc, now, json.dumps([owner]), json.dumps([alloc]),
                    ),
                )
                return owner if cursor.rowcount == 1 else None

            # -- Regime E: bounded stacking inside one window -----------------
            if regime == REGIME_LEASE_SWEEP:
                held_regime = str(row["regime"] or REGIME_LEASE_STANDARD).upper()
                if held_regime != REGIME_LEASE_SWEEP:
                    # A single-leg window is already owned. A sweep may not
                    # silently hijack it — that is what FLIP_OVERRIDE is for.
                    return None
                legs = int(row["legs"] or 1)
                used = float(row["alloc_pct"] or 0.0)
                if legs >= max_legs:
                    return None
                if used + alloc > firewall_pct + 1e-9:
                    return None
                try:
                    owners = json.loads(row["leg_owners"] or "[]")
                except (TypeError, ValueError):
                    owners = []
                if not isinstance(owners, list):
                    owners = []
                try:
                    allocs = json.loads(row["leg_allocs"] or "[]")
                except (TypeError, ValueError):
                    allocs = []
                if not isinstance(allocs, list):
                    allocs = []
                owners.append(owner)
                allocs.append(alloc)
                conn.execute(
                    "UPDATE event_leases SET owner=?, expires=?, legs=?, alloc_pct=?, "
                    "leg_owners=?, leg_allocs=? WHERE account_id=? AND event_prefix=?",
                    (
                        owner, now + ttl_sec, legs + 1, used + alloc,
                        json.dumps(owners), json.dumps(allocs),
                        account_id, event_prefix,
                    ),
                )
                return owner

            # -- Regimes A/B/C: sibling strike refused ------------------------
            return None

    def release_event_lock(self, account_id: str, event_prefix: str, owner: str) -> bool:
        """Release one leg of the event lease held by ``owner``.

        A Regime E sweep window owns several legs, so releasing one leg must NOT
        free the whole window for a competing strike. The row is only deleted
        when its final leg leaves, which is what keeps the 40% sweep firewall
        durable across the entire hour. A successor's lease is never deleted.
        """
        account_id = str(account_id).strip()
        event_prefix = str(event_prefix).strip().upper()
        owner = str(owner or "")
        if not account_id or not event_prefix or not owner:
            return False
        with self.transaction() as conn:
            row = conn.execute(
                "SELECT owner, legs, leg_owners, leg_allocs FROM event_leases "
                "WHERE account_id=? AND event_prefix=?",
                (account_id, event_prefix),
            ).fetchone()
            if row is None:
                return False
            try:
                owners = json.loads(row["leg_owners"] or "[]")
            except (TypeError, ValueError):
                owners = []
            if not isinstance(owners, list):
                owners = []
            try:
                allocs = json.loads(row["leg_allocs"] or "[]")
            except (TypeError, ValueError):
                allocs = []
            if not isinstance(allocs, list):
                allocs = []
            if owner not in owners and str(row["owner"] or "") != owner:
                return False  # a successor's lease — never delete it
            # Drop this leg's OWN allocation so the Regime E firewall genuinely
            # frees up when a leg closes; otherwise the window stays inflated for
            # the rest of the hour and later legs are refused for no reason.
            if owner in owners:
                index = owners.index(owner)
                owners.pop(index)
                if index < len(allocs):
                    allocs.pop(index)
            legs = len(owners)
            if legs <= 0:
                cursor = conn.execute(
                    "DELETE FROM event_leases WHERE account_id=? AND event_prefix=?",
                    (account_id, event_prefix),
                )
                return cursor.rowcount == 1
            remaining = float(sum(float(a or 0.0) for a in allocs))
            conn.execute(
                "UPDATE event_leases SET owner=?, legs=?, alloc_pct=?, "
                "leg_owners=?, leg_allocs=? WHERE account_id=? AND event_prefix=?",
                (
                    owners[-1], legs, remaining,
                    json.dumps(owners), json.dumps(allocs),
                    account_id, event_prefix,
                ),
            )
            return True

    def event_lease_state(self, account_id: str, event_prefix: str) -> dict[str, Any]:
        """Inspect the live lease row for one event window.

        ``held`` is False when the window is free or the row has expired, so the
        engine and the verification suite can assert on Regime D/E state without
        reading the database directly.
        """
        account_id = str(account_id).strip()
        event_prefix = str(event_prefix).strip().upper()
        with self.transaction() as conn:
            row = conn.execute(
                "SELECT owner, expires, regime, legs, alloc_pct, started_at, "
                "leg_owners, leg_allocs FROM event_leases "
                "WHERE account_id=? AND event_prefix=?",
                (account_id, event_prefix),
            ).fetchone()
        if row is None or float(row["expires"] or 0.0) <= time.time():
            return {
                "held": False,
                "owner": None,
                "regime": None,
                "legs": 0,
                "alloc_pct": 0.0,
                "started_at": 0.0,
                "leg_owners": [],
                "leg_allocs": [],
            }
        try:
            owners = json.loads(row["leg_owners"] or "[]")
        except (TypeError, ValueError):
            owners = []
        if not isinstance(owners, list):
            owners = []
        try:
            allocs = json.loads(row["leg_allocs"] or "[]")
        except (TypeError, ValueError):
            allocs = []
        if not isinstance(allocs, list):
            allocs = []
        return {
            "held": True,
            "owner": str(row["owner"] or ""),
            "regime": str(row["regime"] or REGIME_LEASE_STANDARD),
            "legs": int(row["legs"] or 1),
            "alloc_pct": float(row["alloc_pct"] or 0.0),
            "started_at": float(row["started_at"] or 0.0),
            "leg_owners": owners,
            "leg_allocs": allocs,
        }


def try_acquire_ticker_lock(account_id: str, ticker: str, ttl_sec: float = 120) -> str | None:
    return StateCoordinator().try_acquire_ticker_lock(account_id, ticker, ttl_sec)


def release_ticker_lock(account_id: str, ticker: str, owner: str) -> bool:
    return StateCoordinator().release_ticker_lock(account_id, ticker, owner)


def try_acquire_event_lock(
    account_id: str,
    event_prefix: str,
    ttl_sec: float = DEFAULT_EVENT_LOCK_TTL_SEC,
    *,
    regime: str = REGIME_LEASE_STANDARD,
    leg_alloc_pct: float = 0.0,
    max_legs: int = MAX_SWEEP_LEGS,
    firewall_pct: float = SWEEP_FIREWALL_PCT,
) -> str | None:
    """Acquire the hourly EVENT-window lease (blocks multi-strike stacking).

    ``regime`` picks the lease policy — see
    :meth:`StateCoordinator.try_acquire_event_lock` for the Regime D
    ``FLIP_OVERRIDE`` and Regime E ``SWEEP`` semantics.
    """
    return StateCoordinator().try_acquire_event_lock(
        account_id,
        event_prefix,
        ttl_sec,
        regime=regime,
        leg_alloc_pct=leg_alloc_pct,
        max_legs=max_legs,
        firewall_pct=firewall_pct,
    )


def release_event_lock(account_id: str, event_prefix: str, owner: str) -> bool:
    return StateCoordinator().release_event_lock(account_id, event_prefix, owner)


def event_lease_state(account_id: str, event_prefix: str) -> dict[str, Any]:
    """Inspect the live event-window lease (regime, legs, allocation)."""
    return StateCoordinator().event_lease_state(account_id, event_prefix)
