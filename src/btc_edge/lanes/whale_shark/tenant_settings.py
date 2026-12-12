"""Whale Shark per-user/tenant settings — fully isolated opt-in layer.

A SEPARATE settings store, keyed by ``user_id``, in its OWN SQLite DB
(``data/whale_shark_tenants.db``). This is intentionally decoupled from
``data/tenants.db`` (the Shark Bot / Whale Bot / full-tier tenant vault) and
``data/wallet_configs.db`` — Whale Shark never reads or writes either. A user's
Shark Bot / Whale Bot settings are completely unaffected by their Whale Shark
opt-in state, and vice versa.

Defaults are deliberately conservative: ``enabled=False`` for every user EXCEPT
``ADMIN`` (``enabled=True`` for paper-mode testing only — ``paper_mode`` stays
forced True regardless until ``lane_status`` is promoted past
``UNDER_DEVELOPMENT``/``PAPER_TESTING``). Only an explicit admin action may ever
move ``lane_status`` toward ``LIVE``; a per-user row can NEVER do this on its
own (see :func:`can_set_live`).
"""

from __future__ import annotations

import contextlib
import logging
import sqlite3
import threading
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from btc_edge.lanes.whale_shark.config import WhaleSharkConfig

logger = logging.getLogger(__name__)

TENANT_SETTINGS_DB_PATH = "data/whale_shark_tenants.db"

#: The ONLY user id allowed admin-level Whale Shark controls (status/LIVE gate).
#: Mirrors the platform's existing admin id without importing the tenant vault.
ADMIN_USER_ID = 8462870321

_SCHEMA = (
    """
    CREATE TABLE IF NOT EXISTS whale_shark_user_settings (
        user_id INTEGER PRIMARY KEY,
        enabled INTEGER NOT NULL DEFAULT 0,
        paper_mode INTEGER NOT NULL DEFAULT 1,
        wallet_risk_pct REAL NOT NULL DEFAULT 2.0,
        created_at INTEGER NOT NULL,
        updated_at INTEGER NOT NULL
    )
    """,
)


@dataclass(slots=True)
class WhaleSharkUserSettings:
    """One user's isolated Whale Shark opt-in state (never shared globally)."""

    user_id: int
    enabled: bool = False
    paper_mode: bool = True
    wallet_risk_pct: float = 2.0
    created_at: int = 0
    updated_at: int = 0

    def effective_paper_mode(self, lane_config: WhaleSharkConfig) -> bool:
        """Paper mode is FORCED True while the lane isn't LIVE, regardless of the
        per-user toggle — a user can never self-promote to real orders."""
        if not lane_config.lane_status.is_live:
            return True
        return self.paper_mode

    def clamped_wallet_risk_pct(self, lane_config: WhaleSharkConfig) -> float:
        """The user's risk %, clamped to the lane's hard ceiling."""
        return max(0.0, min(self.wallet_risk_pct, lane_config.max_wallet_risk_pct))

    def to_dict(self, lane_config: WhaleSharkConfig | None = None) -> dict[str, Any]:
        out = {
            "user_id": self.user_id,
            "enabled": self.enabled,
            "paper_mode": self.paper_mode,
            "wallet_risk_pct": self.wallet_risk_pct,
            "created_at": self.created_at,
            "updated_at": self.updated_at,
        }
        if lane_config is not None:
            out["effective_paper_mode"] = self.effective_paper_mode(lane_config)
            out["clamped_wallet_risk_pct"] = self.clamped_wallet_risk_pct(lane_config)
        return out


def is_admin(user_id: Any) -> bool:
    """True only for the Whale Shark admin id (no tenant-vault lookup)."""
    try:
        return int(user_id) == ADMIN_USER_ID
    except (TypeError, ValueError):
        return False


def can_set_live(user_id: Any) -> bool:
    """Only the admin may ever request a LIVE lane-status promotion."""
    return is_admin(user_id)


class WhaleSharkTenantStore:
    """Thread-safe, lane-private per-user settings store.

    Completely separate file/table from ``data/tenants.db`` and
    ``data/wallet_configs.db`` — guaranteed by construction (this class never
    accepts a path pointing at either).
    """

    def __init__(self, path: str | Path = TENANT_SETTINGS_DB_PATH) -> None:
        resolved = Path(path).name.lower()
        # Exact filename match only — "ws_tenants.db" must NOT trip this guard;
        # only the real shared vault filenames are forbidden.
        if resolved in ("tenants.db", "wallet_configs.db"):
            raise ValueError(
                "WhaleSharkTenantStore must never point at the shared tenant/"
                f"wallet vaults (got {path!r})"
            )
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

    def _row_to_settings(self, row: sqlite3.Row) -> WhaleSharkUserSettings:
        return WhaleSharkUserSettings(
            user_id=int(row["user_id"]),
            enabled=bool(row["enabled"]),
            paper_mode=bool(row["paper_mode"]),
            wallet_risk_pct=float(row["wallet_risk_pct"]),
            created_at=int(row["created_at"]),
            updated_at=int(row["updated_at"]),
        )

    def get(self, user_id: Any) -> WhaleSharkUserSettings | None:
        uid = int(user_id)
        with self._lock:
            row = self._conn.execute(
                "SELECT * FROM whale_shark_user_settings WHERE user_id=?", (uid,)
            ).fetchone()
        return self._row_to_settings(row) if row is not None else None

    def get_or_default(self, user_id: Any) -> WhaleSharkUserSettings:
        """Return the stored row, or a conservative default (NOT persisted).

        Default ``enabled``: True ONLY for the admin (paper testing); False for
        every paid/opted-in user until they explicitly opt in.
        """
        existing = self.get(user_id)
        if existing is not None:
            return existing
        uid = int(user_id)
        return WhaleSharkUserSettings(user_id=uid, enabled=is_admin(uid), paper_mode=True)

    def upsert(
        self,
        user_id: Any,
        *,
        enabled: bool | None = None,
        paper_mode: bool | None = None,
        wallet_risk_pct: float | None = None,
        max_wallet_risk_pct: float = 5.0,
    ) -> WhaleSharkUserSettings:
        """Create/update one user's settings. ``wallet_risk_pct`` is clamped here
        too (defense in depth — the lane config clamps again at read time)."""
        uid = int(user_id)
        now = int(time.time())
        current = self.get_or_default(uid)
        new_enabled = current.enabled if enabled is None else bool(enabled)
        new_paper = current.paper_mode if paper_mode is None else bool(paper_mode)
        if wallet_risk_pct is None:
            new_risk = current.wallet_risk_pct
        else:
            new_risk = max(0.0, min(float(wallet_risk_pct), float(max_wallet_risk_pct)))
        with self._lock:
            self._conn.execute(
                """
                INSERT INTO whale_shark_user_settings
                    (user_id, enabled, paper_mode, wallet_risk_pct, created_at, updated_at)
                VALUES (?, ?, ?, ?, ?, ?)
                ON CONFLICT(user_id) DO UPDATE SET
                    enabled=excluded.enabled,
                    paper_mode=excluded.paper_mode,
                    wallet_risk_pct=excluded.wallet_risk_pct,
                    updated_at=excluded.updated_at
                """,
                (uid, int(new_enabled), int(new_paper), new_risk, now, now),
            )
            self._conn.commit()
        return self.get(uid) or WhaleSharkUserSettings(user_id=uid)

    def set_enabled(self, user_id: Any, enabled: bool) -> WhaleSharkUserSettings:
        return self.upsert(user_id, enabled=enabled)

    def set_paper_mode(self, user_id: Any, paper_mode: bool) -> WhaleSharkUserSettings:
        return self.upsert(user_id, paper_mode=paper_mode)

    def set_wallet_risk_pct(
        self, user_id: Any, wallet_risk_pct: float, *, max_wallet_risk_pct: float = 5.0
    ) -> WhaleSharkUserSettings:
        return self.upsert(
            user_id, wallet_risk_pct=wallet_risk_pct, max_wallet_risk_pct=max_wallet_risk_pct
        )

    def all_enabled(self) -> list[WhaleSharkUserSettings]:
        with self._lock:
            rows = self._conn.execute(
                "SELECT * FROM whale_shark_user_settings WHERE enabled=1"
            ).fetchall()
        return [self._row_to_settings(r) for r in rows]

    def close(self) -> None:
        with self._lock, contextlib.suppress(Exception):
            self._conn.close()


def is_entitled(user_id: Any) -> tuple[bool, str]:
    """``(entitled, reason)``: may ``user_id`` opt into the Whale Shark lane?

    Entitlement comes from the unified tenant tree, never from this store: the
    admin always is; a member must be ACTIVE on a tier whose capabilities carry
    ``has_whale_shark`` (Tier-3 lifetime). Fails CLOSED on any lookup error.
    """
    if is_admin(user_id):
        return True, ""
    try:
        from btc_edge.accounts.tenant_tree import STATUS_ACTIVE, get_tenant_tree

        node = get_tenant_tree().get_by_telegram(int(user_id))
    except Exception as exc:  # noqa: BLE001 - fail closed
        logger.error("whale_shark: tenant tree unavailable for entitlement: %s", exc)
        return False, "tenant_tree_unavailable"
    if node is None:
        return False, "tenant_not_in_tree"
    if not node.capabilities.has_whale_shark:
        return False, "tier_not_entitled"
    status = node.effective_status()
    if status != STATUS_ACTIVE:
        return False, f"tenant_{status}"
    return True, ""


def eligible_opted_in(store: WhaleSharkTenantStore | None = None) -> list[WhaleSharkUserSettings]:
    """Opted-in users whose tree entitlement is CURRENT (re-checked on every call)."""
    rows = (store or get_tenant_store()).all_enabled()
    return [row for row in rows if is_entitled(row.user_id)[0]]


_STORE: WhaleSharkTenantStore | None = None
_STORE_LOCK = threading.Lock()


def get_tenant_store() -> WhaleSharkTenantStore:
    """Process-wide singleton for the isolated Whale Shark tenant settings DB."""
    global _STORE
    if _STORE is None:
        with _STORE_LOCK:
            if _STORE is None:
                _STORE = WhaleSharkTenantStore()
    return _STORE


def reset_tenant_store() -> None:
    global _STORE
    with _STORE_LOCK:
        if _STORE is not None:
            with contextlib.suppress(Exception):
                _STORE.close()
        _STORE = None


__all__ = [
    "ADMIN_USER_ID",
    "TENANT_SETTINGS_DB_PATH",
    "WhaleSharkTenantStore",
    "WhaleSharkUserSettings",
    "can_set_live",
    "eligible_opted_in",
    "get_tenant_store",
    "is_entitled",
    "is_admin",
    "reset_tenant_store",
]

