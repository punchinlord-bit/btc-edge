"""Cross-process SQLite coordination primitives.

Ticker leases prevent concurrent submissions, not persistent position exposure.
A lease expiry is not proof that an exchange order has been canceled or filled;
callers must reconcile orders and positions before initiating another trade.
"""
from __future__ import annotations

import contextlib
import json
import logging
import math
import os
import sqlite3
import sys
import time
import uuid
from collections.abc import Iterator
from pathlib import Path
from typing import Any

logger = logging.getLogger(__name__)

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

# --- Shared per-(wallet, ticker) DIRECTIONAL lease (cross-lane, P1-8) --------
#
# The ticker leases above are per-ENGINE submission mutexes (Shark uses
# ``kalshi-primary``, Kings uses ``kalshi-whale-primary``), so two lanes on the
# SAME physical wallet never see each other: Shark could hold YES while a Kings
# call bought NO on the same contract — a self-hedge that pays fees twice and can
# only lose. The directional lease is keyed by the PHYSICAL wallet (``ADMIN``,
# ``PARTNER``, ``USER_<id>``…) and ticker, records ``side`` + ``owner_lane``, and
# is shared by every lane (Shark, Kraken, Kings), so preemption works in both
# directions.
#
# Unlike a ticker lease it represents a (possible) POSITION, not a submission:
# it lives until the market window closes, is NOT reclaimed when its owner
# process dies (the exchange position outlives the process), and is released
# early ONLY on a confirmed zero fill.
LANE_SHARK = "shark"
LANE_KRAKEN = "kraken"
LANE_KINGS = "kings"
LANE_WHALE_SHARK = "whale_shark"

SKIP_OPPOSITE_SIDE_LOCK = "SKIP:opposite_side_lock"
SKIP_SAME_SIDE_OTHER_LANE = "SKIP:same_side_lock_other_lane"
SKIP_DIRECTIONAL_LOCK_UNAVAILABLE = "SKIP:directional_lock_unavailable"
SKIP_DIRECTIONAL_BAD_SIDE = "SKIP:directional_lock_bad_side"

#: Lanes allowed to ADD to a same-side position ANOTHER lane already holds. The
#: whale call is the higher-conviction signal (KINGS_PREEMPTION already stands
#: Shark down); its own exposure caps still bound the stack. Shark and Kraken are
#: refused with ``SKIP:same_side_lock_other_lane``.
SAME_SIDE_STACK_LANES: frozenset[str] = frozenset({LANE_KINGS})

#: Token handed to PAPER callers. Paper never touches the store, so a paper
#: Whale-Shark trade can never block a live wallet.
PAPER_LEASE_TOKEN = "paper:no-lock"

#: Lease lifetime: one 15m window for 15-minute series, else one hour.
DIRECTIONAL_TTL_15M_SEC = 900.0
DIRECTIONAL_TTL_DEFAULT_SEC = 3600.0

#: Terminal order statuses that prove NOTHING filled and nothing rests.
_TERMINAL_UNFILLED_STATUSES: frozenset[str] = frozenset(
    {"unfilled", "canceled", "cancelled", "expired", "rejected"}
)
#: 4xx codes that do NOT prove the order was refused before placement: a
#: timeout (408), a duplicate/conflict (409 — an order with this id may exist),
#: too-early (425) and rate limiting (429) stay ambiguous.
_AMBIGUOUS_4XX: frozenset[int] = frozenset({408, 409, 425, 429})


def normalize_lease_side(side: Any) -> str | None:
    """``yes``/``up``/``long`` -> ``yes``; ``no``/``down``/``short`` -> ``no``."""
    s = str(side or "").strip().lower()
    if s in ("yes", "up", "long", "above"):
        return "yes"
    if s in ("no", "down", "short", "below"):
        return "no"
    return None


def directional_ttl_for(ticker: str) -> float:
    """Lease lifetime covering the market window of ``ticker``."""
    series = str(ticker or "").strip().upper().split("-", 1)[0]
    return DIRECTIONAL_TTL_15M_SEC if series.endswith("15M") else DIRECTIONAL_TTL_DEFAULT_SEC


def order_fill_count(resp: Any) -> int:
    """Largest fill count any Kalshi envelope field reports (0 when unknown)."""
    if not isinstance(resp, dict):
        return 0
    order = resp.get("order") if isinstance(resp.get("order"), dict) else resp
    best = 0
    for src in (order, resp):
        for key in ("filled_count", "filled_contracts", "yes_fill_count", "no_fill_count"):
            try:
                best = max(best, int(src.get(key) or 0))
            except (TypeError, ValueError):
                continue
    return best


def order_confirmed_unfilled(resp: Any) -> bool:
    """True ONLY when ``resp`` proves a zero fill with nothing left resting.

    Requires a dict envelope, every fill-count field at 0, and a terminal
    no-fill status (``unfilled``/``canceled``/``expired``/``rejected``). A
    resting/open/unknown status is NOT proof — the order may still fill.
    """
    if not isinstance(resp, dict) or order_fill_count(resp) > 0:
        return False
    order = resp.get("order") if isinstance(resp.get("order"), dict) else resp
    status = str(order.get("status") or resp.get("status") or "").strip().lower()
    return status in _TERMINAL_UNFILLED_STATUSES


def is_confirmed_rejection(exc: BaseException | None) -> bool:
    """True when ``exc`` is an explicit non-retryable 4xx rejection.

    A network error, timeout or 5xx is AMBIGUOUS (Kalshi may have filled the
    order), so it returns False and the directional lease is kept.
    """
    if exc is None:
        return False
    code = getattr(getattr(exc, "response", None), "status_code", None)
    if code is None:
        code = getattr(exc, "status_code", None)
    try:
        code = int(code)
    except (TypeError, ValueError):
        return False
    return 400 <= code < 500 and code not in _AMBIGUOUS_4XX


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
    def __init__(self, path: str | Path | None = None) -> None:
        # Resolve the default at CALL time (not def time) so the test-suite's
        # isolation fixture can redirect ``DEFAULT_LOCK_DB`` away from production.
        self.path = Path(path if path is not None else DEFAULT_LOCK_DB).resolve()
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
            # Shared cross-lane DIRECTIONAL leases (P1-8). One row per
            # acquisition, keyed by its unguessable owner token, so a same-lane
            # scale-in holds its own row and a release never frees a sibling.
            conn.execute(
                "CREATE TABLE IF NOT EXISTS directional_leases ("
                "wallet_id TEXT NOT NULL, ticker TEXT NOT NULL, side TEXT NOT NULL, "
                "owner_lane TEXT NOT NULL, owner TEXT NOT NULL, expires REAL NOT NULL, "
                "created_at REAL NOT NULL, PRIMARY KEY(wallet_id, ticker, owner))"
            )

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

    # -- shared directional leases (cross-lane, per wallet + ticker) ---------

    def try_acquire_directional_lease(
        self,
        wallet_id: str,
        ticker: str,
        side: str,
        owner_lane: str,
        ttl_sec: float | None = None,
        *,
        flip: bool = False,
    ) -> tuple[str | None, str]:
        """Acquire the shared directional lease; returns ``(token, "")`` or ``(None, reason)``.

        Policy for an existing live lease on the same ``(wallet_id, ticker)``:

        * opposite side, ANY lane -> ``SKIP:opposite_side_lock`` (never self-hedge).
          The only exception is ``flip=True`` against the caller's OWN lane: a
          verified sell-and-flip replaces that lane's own rows (another lane's
          opposite-side row still blocks it).
        * same side, same lane -> allowed (scale-ins / retries).
        * same side, other lane -> allowed only for :data:`SAME_SIDE_STACK_LANES`
          (Kings), else ``SKIP:same_side_lock_other_lane``.

        Different wallets never interact. Dead owners are NOT reclaimed early.
        """
        wallet = str(wallet_id or "").strip().upper()
        tick = str(ticker or "").strip().upper()
        lane = str(owner_lane or "").strip().lower()
        if not wallet or not tick or not lane:
            raise ValueError("wallet, ticker and owner lane required")
        want = normalize_lease_side(side)
        if want is None:
            return None, SKIP_DIRECTIONAL_BAD_SIDE
        ttl = float(ttl_sec) if ttl_sec is not None else directional_ttl_for(tick)
        if not math.isfinite(ttl) or ttl <= 0:
            raise ValueError("positive finite lease duration required")
        now, owner = time.time(), f"{os.getpid()}:{uuid.uuid4().hex}"
        with self.transaction() as conn:
            conn.execute(
                "DELETE FROM directional_leases WHERE wallet_id=? AND ticker=? AND expires<=?",
                (wallet, tick, now),
            )
            rows = conn.execute(
                "SELECT side, owner_lane FROM directional_leases WHERE wallet_id=? AND ticker=?",
                (wallet, tick),
            ).fetchall()
            for row in rows:
                held_side = str(row["side"])
                held_lane = str(row["owner_lane"])
                if held_side != want:
                    if flip and held_lane == lane:
                        continue  # our own pre-flip leg; replaced below
                    return None, SKIP_OPPOSITE_SIDE_LOCK
                if held_lane != lane and lane not in SAME_SIDE_STACK_LANES:
                    return None, SKIP_SAME_SIDE_OTHER_LANE
            if flip:
                conn.execute(
                    "DELETE FROM directional_leases WHERE wallet_id=? AND ticker=? "
                    "AND owner_lane=? AND side<>?",
                    (wallet, tick, lane, want),
                )
            conn.execute(
                "INSERT INTO directional_leases(wallet_id,ticker,side,owner_lane,owner,"
                "expires,created_at) VALUES (?,?,?,?,?,?,?)",
                (wallet, tick, want, lane, owner, now + ttl, now),
            )
            return owner, ""

    def release_directional_lease(self, wallet_id: str, ticker: str, owner: str) -> bool:
        """Release only the row held by ``owner`` (never a sibling's)."""
        with self.transaction() as conn:
            cursor = conn.execute(
                "DELETE FROM directional_leases WHERE wallet_id=? AND ticker=? AND owner=?",
                (str(wallet_id or "").strip().upper(), str(ticker or "").strip().upper(),
                 str(owner or "")),
            )
            return cursor.rowcount == 1

    def directional_leases(self, wallet_id: str, ticker: str) -> list[dict[str, Any]]:
        """Live (unexpired) directional leases on ``(wallet_id, ticker)``."""
        with self.transaction() as conn:
            rows = conn.execute(
                "SELECT side, owner_lane, owner, expires FROM directional_leases "
                "WHERE wallet_id=? AND ticker=? AND expires>?",
                (str(wallet_id or "").strip().upper(), str(ticker or "").strip().upper(),
                 time.time()),
            ).fetchall()
        return [dict(r) for r in rows]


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


# --- directional lease module helpers (fail-closed) --------------------------


def acquire_directional_lease(
    wallet_id: str,
    ticker: str,
    side: str,
    owner_lane: str,
    *,
    ttl_sec: float | None = None,
    flip: bool = False,
    paper: bool = False,
    path: str | Path | None = None,
) -> tuple[str | None, str]:
    """Shared cross-lane directional lease. FAIL-CLOSED: any store error refuses.

    ``paper=True`` returns :data:`PAPER_LEASE_TOKEN` without reading or writing
    the store, so paper trades can never block (or be blocked by) live wallets.
    """
    if paper:
        return PAPER_LEASE_TOKEN, ""
    try:
        coord = StateCoordinator(path) if path is not None else StateCoordinator()
        return coord.try_acquire_directional_lease(
            wallet_id, ticker, side, owner_lane, ttl_sec, flip=flip
        )
    except Exception as exc:  # noqa: BLE001 - fail closed, never fail open
        logger.warning(
            "directional lease unavailable for %s %s (%s): %s",
            wallet_id, ticker, owner_lane, exc,
        )
        return None, SKIP_DIRECTIONAL_LOCK_UNAVAILABLE


def release_directional_lease(
    wallet_id: str, ticker: str, owner: str | None, *, path: str | Path | None = None
) -> bool:
    if not owner or owner == PAPER_LEASE_TOKEN:
        return False
    try:
        coord = StateCoordinator(path) if path is not None else StateCoordinator()
        return coord.release_directional_lease(wallet_id, ticker, owner)
    except Exception as exc:  # noqa: BLE001 - a stuck lease only over-blocks (safe)
        logger.warning("directional lease release failed for %s %s: %s", wallet_id, ticker, exc)
        return False


def release_directional_lease_if_unfilled(
    wallet_id: str,
    ticker: str,
    owner: str | None,
    *,
    resp: Any = None,
    exc: BaseException | None = None,
    never_sent: bool = False,
    path: str | Path | None = None,
) -> bool:
    """Release the lease ONLY on a CONFIRMED zero fill; keep it otherwise.

    * ``never_sent=True`` — nothing was transmitted (e.g. 0-contract guard).
    * ``exc`` — released only for an explicit non-retryable 4xx rejection; a
      timeout / network error / 5xx is ambiguous (Kalshi may have filled).
    * ``resp`` — released only when :func:`order_confirmed_unfilled` proves it.

    Returns True when the lease was released.
    """
    if never_sent:
        confirmed = True
    elif exc is not None:
        confirmed = is_confirmed_rejection(exc)
    else:
        confirmed = order_confirmed_unfilled(resp)
    if not confirmed:
        return False
    return release_directional_lease(wallet_id, ticker, owner, path=path)


def directional_leases(
    wallet_id: str, ticker: str, *, path: str | Path | None = None
) -> list[dict[str, Any]]:
    coord = StateCoordinator(path) if path is not None else StateCoordinator()
    return coord.directional_leases(wallet_id, ticker)
