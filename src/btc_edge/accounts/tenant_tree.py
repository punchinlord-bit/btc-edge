"""Authoritative multi-tenant account tree: Admin root -> Partner-status members.

Every paying member is a first-class ``partner`` node under the single ``ADMIN``
root. A node's *tier* fixes its capabilities (one declarative matrix below); its
*status* and ``trading_enabled`` flag decide whether fan-out may open NEW
positions for it right now.

Design rules
------------
* ``tenant_id`` IS the wallet account key every other store already uses
  (``ADMIN``, ``SHIPMATE``, ``KAIDONNO``, ``USER_<telegram id>``), so the position
  ledger, directional leases, wallet configs and quartermaster keep their keys.
* Credentials are NEVER stored here. ``credential_source`` only says where the
  wallet's keys live (``env_static`` / ``tenant_vault`` / ``none``).
* ``trading_enabled`` is fail-closed: it is ``False`` until a live Kalshi wallet
  auth healthcheck passes (:meth:`TenantTreeStore.record_wallet_auth`).
* Every read goes to SQLite (WAL + ``busy_timeout``), so adding, upgrading,
  pausing or revoking a member takes effect on the very next signal with zero
  engine restart.
* Expiry / pause / revoke block NEW entries only. Exits, Quartermaster stops and
  self-cashout are never gated here (:func:`may_exit` is unconditional).
"""

from __future__ import annotations

import logging
import sqlite3
import threading
import time
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import Any

logger = logging.getLogger(__name__)

#: Default store path. Resolved at CALL time so tests can redirect it.
DEFAULT_TREE_DB = "data/tenant_tree.db"

ADMIN_TELEGRAM_ID = 8462870321
ADMIN_TENANT_ID = "ADMIN"

ROLE_ADMIN = "admin"
ROLE_PARTNER = "partner"

TIER_ADMIN_ROOT = "admin_root"
TIER_1_SIGNALS = "tier_1_signals"
TIER_2_AUTOMATION = "tier_2_automation"
TIER_3_LIFETIME = "tier_3_lifetime"
MEMBER_TIERS: tuple[str, ...] = (TIER_1_SIGNALS, TIER_2_AUTOMATION, TIER_3_LIFETIME)
#: Upgrade order; a tier change may only move up through ``provision`` unless an
#: explicit admin downgrade is requested.
TIER_RANK: dict[str, int] = {TIER_1_SIGNALS: 1, TIER_2_AUTOMATION: 2, TIER_3_LIFETIME: 3}

STATUS_PENDING_SETUP = "pending_setup"
STATUS_ACTIVE = "active"
STATUS_PAUSED = "paused"
STATUS_EXPIRED = "expired"
STATUS_REVOKED = "revoked"
STATUSES: tuple[str, ...] = (
    STATUS_PENDING_SETUP,
    STATUS_ACTIVE,
    STATUS_PAUSED,
    STATUS_EXPIRED,
    STATUS_REVOKED,
)

CRED_ENV_STATIC = "env_static"
CRED_TENANT_VAULT = "tenant_vault"
CRED_NONE = "none"

LANE_KINGS = "kings"
LANE_SHARK = "shark"
LANE_KRAKEN = "kraken"
LANE_WHALE_SHARK = "whale_shark"
ALL_LANES: frozenset[str] = frozenset({LANE_KINGS, LANE_SHARK, LANE_KRAKEN, LANE_WHALE_SHARK})

DEFAULT_PERSONALITY = "turtle"
DEFAULT_ALLOCATION_PCT = 0.10


@dataclass(frozen=True, slots=True)
class TierCapabilities:
    """Declarative entitlements for one tier."""

    can_receive_signals: bool
    can_auto_trade: bool
    allowed_lanes: frozenset[str]
    max_allocation_pct: float
    has_quartermaster: bool
    has_whale_shark: bool


TIER_CAPABILITIES: dict[str, TierCapabilities] = {
    TIER_ADMIN_ROOT: TierCapabilities(
        can_receive_signals=True,
        can_auto_trade=True,
        allowed_lanes=ALL_LANES,
        max_allocation_pct=1.0,
        has_quartermaster=True,
        has_whale_shark=True,
    ),
    TIER_1_SIGNALS: TierCapabilities(
        can_receive_signals=True,
        can_auto_trade=False,
        allowed_lanes=frozenset(),
        max_allocation_pct=0.0,
        has_quartermaster=False,
        has_whale_shark=False,
    ),
    TIER_2_AUTOMATION: TierCapabilities(
        can_receive_signals=True,
        can_auto_trade=True,
        allowed_lanes=frozenset({LANE_KINGS, LANE_SHARK, LANE_KRAKEN}),
        max_allocation_pct=0.50,
        has_quartermaster=True,
        has_whale_shark=False,
    ),
    TIER_3_LIFETIME: TierCapabilities(
        can_receive_signals=True,
        can_auto_trade=True,
        allowed_lanes=ALL_LANES,
        max_allocation_pct=0.75,
        has_quartermaster=True,
        has_whale_shark=True,
    ),
}

#: Capabilities of an unknown / unparseable tier: nothing at all (fail closed).
NO_CAPABILITIES = TierCapabilities(
    can_receive_signals=False,
    can_auto_trade=False,
    allowed_lanes=frozenset(),
    max_allocation_pct=0.0,
    has_quartermaster=False,
    has_whale_shark=False,
)


def capabilities_for(tier: Any) -> TierCapabilities:
    return TIER_CAPABILITIES.get(str(tier or "").strip().lower(), NO_CAPABILITIES)


@dataclass(frozen=True, slots=True)
class TenantNode:
    tenant_id: str
    parent_account_id: str | None
    telegram_user_id: int | None
    handle: str
    role: str
    tier: str
    status: str
    trading_enabled: bool
    wallet_auth_ok: bool
    wallet_auth_checked_at: float | None
    credential_source: str
    expires_at: float | None
    default_personality: str
    default_allocation_pct: float
    payment_ref: str
    status_reason: str
    created_at: float
    updated_at: float

    @property
    def capabilities(self) -> TierCapabilities:
        return capabilities_for(self.tier)

    @property
    def is_admin(self) -> bool:
        return self.role == ROLE_ADMIN

    def is_expired(self, now: float | None = None) -> bool:
        if self.status == STATUS_EXPIRED:
            return True
        if self.expires_at is None:
            return False
        return float(self.expires_at) <= (time.time() if now is None else now)

    def effective_status(self, now: float | None = None) -> str:
        """Status with a lapsed ``expires_at`` read as ``expired`` (no sweep needed)."""
        if self.status in (STATUS_REVOKED, STATUS_EXPIRED):
            return self.status
        if self.expires_at is not None and self.is_expired(now):
            return STATUS_EXPIRED
        return self.status

    def may_open_new_entry(self, lane: str, now: float | None = None) -> tuple[bool, str]:
        """``(allowed, reason)`` for a NEW entry on ``lane``. Exits never ask."""
        if self.is_admin:
            return True, ""
        status = self.effective_status(now)
        if status != STATUS_ACTIVE:
            return False, f"tenant_{status}"
        caps = self.capabilities
        if not caps.can_auto_trade:
            return False, "tier_no_auto_trade"
        if lane not in caps.allowed_lanes:
            return False, "lane_not_entitled"
        if not self.wallet_auth_ok:
            return False, "wallet_auth_unverified"
        if not self.trading_enabled:
            return False, "trading_disabled"
        return True, ""

    def masked_id(self) -> str:
        tid = self.telegram_user_id
        return f"…{str(tid)[-3:]}" if tid else "unbound"

    def public_dict(self) -> dict[str, Any]:
        """Zero-secret summary (safe for admin alerts and the tree view)."""
        return {
            "tenant_id": self.tenant_id,
            "telegram": self.masked_id(),
            "role": self.role,
            "tier": self.tier,
            "status": self.effective_status(),
            "trading_enabled": self.trading_enabled,
            "wallet_auth_ok": self.wallet_auth_ok,
            "credential_source": self.credential_source,
            "expires_at": self.expires_at,
        }


_SCHEMA = (
    """
    CREATE TABLE IF NOT EXISTS tenant_nodes (
        tenant_id TEXT PRIMARY KEY,
        parent_account_id TEXT,
        telegram_user_id INTEGER UNIQUE,
        handle TEXT NOT NULL DEFAULT '',
        role TEXT NOT NULL CHECK (role IN ('admin', 'partner')),
        tier TEXT NOT NULL,
        status TEXT NOT NULL,
        trading_enabled INTEGER NOT NULL DEFAULT 0,
        wallet_auth_ok INTEGER NOT NULL DEFAULT 0,
        wallet_auth_checked_at REAL,
        credential_source TEXT NOT NULL DEFAULT 'none',
        expires_at REAL,
        default_personality TEXT NOT NULL DEFAULT 'turtle',
        default_allocation_pct REAL NOT NULL DEFAULT 0.10,
        payment_ref TEXT NOT NULL DEFAULT '',
        status_reason TEXT NOT NULL DEFAULT '',
        created_at REAL NOT NULL,
        updated_at REAL NOT NULL
    )
    """,
    "CREATE INDEX IF NOT EXISTS ix_tenant_nodes_status ON tenant_nodes(status)",
    """
    CREATE TABLE IF NOT EXISTS tenant_events (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        tenant_id TEXT NOT NULL,
        event TEXT NOT NULL,
        detail TEXT NOT NULL DEFAULT '',
        at REAL NOT NULL
    )
    """,
)

_COLUMNS = (
    "tenant_id", "parent_account_id", "telegram_user_id", "handle", "role", "tier",
    "status", "trading_enabled", "wallet_auth_ok", "wallet_auth_checked_at",
    "credential_source", "expires_at", "default_personality",
    "default_allocation_pct", "payment_ref", "status_reason", "created_at",
    "updated_at",
)


def _row_to_node(row: sqlite3.Row) -> TenantNode:
    return TenantNode(
        tenant_id=str(row["tenant_id"]),
        parent_account_id=row["parent_account_id"],
        telegram_user_id=int(row["telegram_user_id"]) if row["telegram_user_id"] is not None else None,
        handle=str(row["handle"] or ""),
        role=str(row["role"]),
        tier=str(row["tier"]),
        status=str(row["status"]),
        trading_enabled=bool(row["trading_enabled"]),
        wallet_auth_ok=bool(row["wallet_auth_ok"]),
        wallet_auth_checked_at=row["wallet_auth_checked_at"],
        credential_source=str(row["credential_source"]),
        expires_at=float(row["expires_at"]) if row["expires_at"] is not None else None,
        default_personality=str(row["default_personality"]),
        default_allocation_pct=float(row["default_allocation_pct"]),
        payment_ref=str(row["payment_ref"] or ""),
        status_reason=str(row["status_reason"] or ""),
        created_at=float(row["created_at"]),
        updated_at=float(row["updated_at"]),
    )


def normalize_tenant_id(value: Any) -> str:
    return str(value or "").strip().upper()


class TenantTreeStore:
    """SQLite-backed tenant tree. One short-lived connection per operation."""

    def __init__(self, path: str | Path | None = None) -> None:
        self.path = Path(path if path is not None else DEFAULT_TREE_DB)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self._lock = threading.RLock()
        with self._connect() as conn:
            for stmt in _SCHEMA:
                conn.execute(stmt)

    @contextmanager
    def _connect(self) -> Iterator[sqlite3.Connection]:
        conn = sqlite3.connect(str(self.path), timeout=30.0)
        conn.row_factory = sqlite3.Row
        try:
            conn.execute("PRAGMA journal_mode=WAL")
            conn.execute("PRAGMA busy_timeout=30000")
            yield conn
            conn.commit()
        except BaseException:
            conn.rollback()
            raise
        finally:
            conn.close()

    # -- reads --------------------------------------------------------------

    def get(self, tenant_id: Any) -> TenantNode | None:
        key = normalize_tenant_id(tenant_id)
        if not key:
            return None
        with self._connect() as conn:
            row = conn.execute("SELECT * FROM tenant_nodes WHERE tenant_id = ?", (key,)).fetchone()
        return _row_to_node(row) if row else None

    def get_by_telegram(self, telegram_user_id: Any) -> TenantNode | None:
        try:
            uid = int(telegram_user_id)
        except (TypeError, ValueError):
            return None
        with self._connect() as conn:
            row = conn.execute(
                "SELECT * FROM tenant_nodes WHERE telegram_user_id = ?", (uid,)
            ).fetchone()
        return _row_to_node(row) if row else None

    def list_all(self) -> list[TenantNode]:
        with self._connect() as conn:
            rows = conn.execute("SELECT * FROM tenant_nodes ORDER BY created_at, tenant_id").fetchall()
        return [_row_to_node(r) for r in rows]

    def events(self, tenant_id: Any) -> list[dict[str, Any]]:
        with self._connect() as conn:
            rows = conn.execute(
                "SELECT event, detail, at FROM tenant_events WHERE tenant_id = ? ORDER BY id",
                (normalize_tenant_id(tenant_id),),
            ).fetchall()
        return [dict(r) for r in rows]

    # -- writes -------------------------------------------------------------

    def _log(self, conn: sqlite3.Connection, tenant_id: str, event: str, detail: str = "") -> None:
        conn.execute(
            "INSERT INTO tenant_events (tenant_id, event, detail, at) VALUES (?, ?, ?, ?)",
            (tenant_id, event, detail[:500], time.time()),
        )

    def insert_if_absent(
        self,
        *,
        tenant_id: str,
        role: str,
        tier: str,
        status: str,
        telegram_user_id: int | None = None,
        handle: str = "",
        parent_account_id: str | None = ADMIN_TENANT_ID,
        trading_enabled: bool = False,
        wallet_auth_ok: bool = False,
        credential_source: str = CRED_NONE,
        expires_at: float | None = None,
        default_personality: str = DEFAULT_PERSONALITY,
        default_allocation_pct: float = DEFAULT_ALLOCATION_PCT,
        payment_ref: str = "",
        status_reason: str = "",
        event: str = "created",
    ) -> tuple[TenantNode, bool]:
        """Create a node unless one already exists. Returns ``(node, created)``.

        Never overwrites an existing node, so re-running a migration or replaying
        a webhook can never clobber a later admin/lifecycle change.
        """
        key = normalize_tenant_id(tenant_id)
        if not key:
            raise ValueError("tenant_id required")
        if role not in (ROLE_ADMIN, ROLE_PARTNER):
            raise ValueError(f"invalid role {role!r}")
        if role == ROLE_ADMIN and (key != ADMIN_TENANT_ID or telegram_user_id != ADMIN_TELEGRAM_ID):
            raise ValueError("the admin role is reserved for the ADMIN root")
        if role == ROLE_PARTNER and tier not in MEMBER_TIERS:
            raise ValueError(f"invalid member tier {tier!r}")
        if status not in STATUSES:
            raise ValueError(f"invalid status {status!r}")
        now = time.time()
        with self._lock, self._connect() as conn:
            row = conn.execute("SELECT * FROM tenant_nodes WHERE tenant_id = ?", (key,)).fetchone()
            if row is not None:
                return _row_to_node(row), False
            if telegram_user_id is not None:
                clash = conn.execute(
                    "SELECT tenant_id FROM tenant_nodes WHERE telegram_user_id = ?",
                    (int(telegram_user_id),),
                ).fetchone()
                if clash is not None:
                    raise ValueError(
                        f"telegram id already bound to tenant {clash['tenant_id']}"
                    )
            conn.execute(
                f"INSERT INTO tenant_nodes ({', '.join(_COLUMNS)}) "
                f"VALUES ({', '.join('?' for _ in _COLUMNS)})",
                (
                    key, parent_account_id, telegram_user_id, handle, role, tier, status,
                    int(bool(trading_enabled)), int(bool(wallet_auth_ok)),
                    now if wallet_auth_ok else None, credential_source, expires_at,
                    default_personality, float(default_allocation_pct), payment_ref,
                    status_reason, now, now,
                ),
            )
            self._log(conn, key, event, f"tier={tier} status={status}")
            row = conn.execute("SELECT * FROM tenant_nodes WHERE tenant_id = ?", (key,)).fetchone()
        return _row_to_node(row), True

    _MUTABLE = frozenset({
        "tier", "status", "trading_enabled", "expires_at", "handle", "payment_ref",
        "status_reason", "credential_source", "default_personality",
        "default_allocation_pct", "telegram_user_id",
    })

    def update(self, tenant_id: Any, *, event: str, **fields: Any) -> TenantNode | None:
        key = normalize_tenant_id(tenant_id)
        unknown = set(fields) - self._MUTABLE
        if unknown:
            raise ValueError(f"immutable/unknown fields: {sorted(unknown)}")
        if "status" in fields and fields["status"] not in STATUSES:
            raise ValueError(f"invalid status {fields['status']!r}")
        if not fields:
            return self.get(key)
        with self._lock, self._connect() as conn:
            row = conn.execute("SELECT * FROM tenant_nodes WHERE tenant_id = ?", (key,)).fetchone()
            if row is None:
                return None
            lifecycle = {"tier", "status", "trading_enabled", "expires_at"}
            if row["role"] == ROLE_ADMIN and set(fields) & lifecycle:
                raise ValueError("the ADMIN root's lifecycle is not managed by the tree")
            if "tier" in fields and fields["tier"] not in MEMBER_TIERS:
                raise ValueError(f"invalid member tier {fields['tier']!r}")
            values = {k: (int(bool(v)) if k == "trading_enabled" else v) for k, v in fields.items()}
            assignments = ", ".join(f"{k} = ?" for k in values)
            conn.execute(
                f"UPDATE tenant_nodes SET {assignments}, updated_at = ? WHERE tenant_id = ?",
                (*values.values(), time.time(), key),
            )
            self._log(conn, key, event, " ".join(f"{k}={v}" for k, v in fields.items()))
            row = conn.execute("SELECT * FROM tenant_nodes WHERE tenant_id = ?", (key,)).fetchone()
        return _row_to_node(row)

    def rekey(self, old_tenant_id: Any, new_tenant_id: Any, *, telegram_user_id: int) -> TenantNode:
        """Rename a still-unbound (``PENDING_*``) node to its ``USER_<id>`` key.

        Only legal before any wallet is bound, so no ledger/lease row can carry
        the old key.
        """
        old_key = normalize_tenant_id(old_tenant_id)
        new_key = normalize_tenant_id(new_tenant_id)
        with self._lock, self._connect() as conn:
            row = conn.execute("SELECT * FROM tenant_nodes WHERE tenant_id = ?", (old_key,)).fetchone()
            if row is None:
                raise KeyError(old_key)
            if not old_key.startswith("PENDING_") or row["wallet_auth_ok"]:
                raise ValueError("only an unbound PENDING_ node may be re-keyed")
            if conn.execute("SELECT 1 FROM tenant_nodes WHERE tenant_id = ?", (new_key,)).fetchone():
                raise ValueError(f"tenant {new_key} already exists")
            conn.execute(
                "UPDATE tenant_nodes SET tenant_id = ?, telegram_user_id = ?, updated_at = ? "
                "WHERE tenant_id = ?",
                (new_key, int(telegram_user_id), time.time(), old_key),
            )
            conn.execute(
                "UPDATE tenant_events SET tenant_id = ? WHERE tenant_id = ?", (new_key, old_key)
            )
            self._log(conn, new_key, "telegram_bound", f"from={old_key}")
            row = conn.execute("SELECT * FROM tenant_nodes WHERE tenant_id = ?", (new_key,)).fetchone()
        return _row_to_node(row)

    def record_wallet_auth(self, tenant_id: Any, ok: bool, *, detail: str = "") -> TenantNode | None:
        """Persist a Kalshi wallet-auth healthcheck result.

        A pass flips ``trading_enabled`` on for an auto-trade tier and moves a
        ``pending_setup`` node to ``active``; a failure ALWAYS turns
        ``trading_enabled`` off (fail closed). Admin root is never touched.
        """
        key = normalize_tenant_id(tenant_id)
        with self._lock, self._connect() as conn:
            row = conn.execute("SELECT * FROM tenant_nodes WHERE tenant_id = ?", (key,)).fetchone()
            if row is None or row["role"] == ROLE_ADMIN:
                return _row_to_node(row) if row else None
            node = _row_to_node(row)
            now = time.time()
            if ok:
                status = node.status
                if status == STATUS_PENDING_SETUP:
                    status = STATUS_ACTIVE
                # A verified key never re-enables trading for a revoked, paused
                # or expired member: only a node that is ACTIVE afterwards trades.
                can_trade = node.capabilities.can_auto_trade and status == STATUS_ACTIVE \
                    and not node.is_expired(now)
                conn.execute(
                    "UPDATE tenant_nodes SET wallet_auth_ok = 1, wallet_auth_checked_at = ?, "
                    "trading_enabled = ?, status = ?, updated_at = ? WHERE tenant_id = ?",
                    (now, int(can_trade), status, now, key),
                )
            else:
                conn.execute(
                    "UPDATE tenant_nodes SET wallet_auth_ok = 0, wallet_auth_checked_at = ?, "
                    "trading_enabled = 0, updated_at = ? WHERE tenant_id = ?",
                    (now, now, key),
                )
            self._log(conn, key, "wallet_auth_ok" if ok else "wallet_auth_failed", detail)
            row = conn.execute("SELECT * FROM tenant_nodes WHERE tenant_id = ?", (key,)).fetchone()
        return _row_to_node(row)

    def sweep_expired(self, now: float | None = None) -> list[str]:
        """Persist ``expired`` for every member whose ``expires_at`` has lapsed."""
        now = time.time() if now is None else now
        swept: list[str] = []
        with self._lock, self._connect() as conn:
            rows = conn.execute(
                "SELECT tenant_id FROM tenant_nodes WHERE role = 'partner' AND expires_at IS NOT NULL "
                "AND expires_at <= ? AND status NOT IN ('expired', 'revoked')",
                (now,),
            ).fetchall()
            for row in rows:
                conn.execute(
                    "UPDATE tenant_nodes SET status = 'expired', updated_at = ? WHERE tenant_id = ?",
                    (now, row["tenant_id"]),
                )
                self._log(conn, row["tenant_id"], "expired", "expires_at lapsed")
                swept.append(row["tenant_id"])
        return swept


# ---------------------------------------------------------------------------
# Process-wide accessor + the canonical fan-out query
# ---------------------------------------------------------------------------

_store_lock = threading.Lock()
_store: TenantTreeStore | None = None
_store_path: str | None = None


def get_tenant_tree(path: str | Path | None = None) -> TenantTreeStore:
    """Cached store for the CURRENT default path (re-resolved on every call)."""
    global _store, _store_path
    target = str(path if path is not None else DEFAULT_TREE_DB)
    with _store_lock:
        if _store is None or _store_path != target:
            _store = TenantTreeStore(target)
            _store_path = target
        return _store


def reset_tenant_tree() -> None:
    global _store, _store_path
    with _store_lock:
        _store = None
        _store_path = None


def get_eligible_tenants(
    lane: str,
    *,
    store: TenantTreeStore | None = None,
    now: float | None = None,
    include_admin: bool = False,
) -> list[TenantNode]:
    """Members that may open a NEW entry on ``lane`` right now.

    Active, ``trading_enabled``, wallet-auth verified, unexpired and entitled to
    ``lane`` by tier. Read straight from SQLite on every call (no cache), so a
    member added, upgraded, paused or revoked is reflected on the next signal.
    Any store error returns ``[]`` (fail closed: nobody new trades).
    """
    try:
        nodes = (store or get_tenant_tree()).list_all()
    except Exception as exc:  # noqa: BLE001 - fail closed
        logger.error("tenant tree unreadable; no tenant eligible for %s: %s", lane, exc)
        return []
    eligible: list[TenantNode] = []
    for node in nodes:
        if node.is_admin and not include_admin:
            continue
        allowed, _ = node.may_open_new_entry(lane, now)
        if allowed:
            eligible.append(node)
    return eligible


def may_open_new_entry(
    account_key: Any,
    lane: str,
    *,
    store: TenantTreeStore | None = None,
    now: float | None = None,
) -> tuple[bool, str]:
    """Gate for ONE wallet's NEW entry. ``ADMIN`` always passes; unknown fails."""
    key = normalize_tenant_id(account_key)
    if key == ADMIN_TENANT_ID:
        return True, ""
    try:
        node = (store or get_tenant_tree()).get(key)
    except Exception as exc:  # noqa: BLE001 - fail closed
        logger.error("tenant tree unreadable; blocking new entry for %s: %s", key, exc)
        return False, "tenant_tree_unavailable"
    if node is None:
        return False, "tenant_not_in_tree"
    return node.may_open_new_entry(lane, now)


def may_exit(account_key: Any) -> bool:
    """Reduce-only exits, Quartermaster stops and self-cashout are NEVER gated.

    Kept as an explicit function so every exit path documents the guarantee:
    no lifecycle state (paused / expired / revoked) can trap a member in an
    open position.
    """
    del account_key
    return True


__all__ = [
    "ADMIN_TELEGRAM_ID", "ADMIN_TENANT_ID", "ALL_LANES", "CRED_ENV_STATIC", "CRED_NONE",
    "CRED_TENANT_VAULT", "DEFAULT_TREE_DB", "LANE_KINGS", "LANE_KRAKEN", "LANE_SHARK",
    "LANE_WHALE_SHARK", "MEMBER_TIERS", "ROLE_ADMIN", "ROLE_PARTNER", "STATUSES",
    "STATUS_ACTIVE", "STATUS_EXPIRED", "STATUS_PAUSED", "STATUS_PENDING_SETUP",
    "STATUS_REVOKED", "TIER_1_SIGNALS", "TIER_2_AUTOMATION", "TIER_3_LIFETIME",
    "TIER_ADMIN_ROOT", "TIER_CAPABILITIES", "TIER_RANK", "TenantNode", "TenantTreeStore",
    "TierCapabilities", "capabilities_for", "get_eligible_tenants", "get_tenant_tree",
    "may_exit", "may_open_new_entry", "reset_tenant_tree",
]
