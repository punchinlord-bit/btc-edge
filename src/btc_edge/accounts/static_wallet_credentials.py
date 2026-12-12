"""Encrypted credential slot for the STATIC (``env_static``) wallet lanes.

``KAIDONNO`` (and any other named static lane) historically read its Kalshi key
only from ``.env``. A member who owns such a lane must still be able to connect
their own key through Barbossa without anybody editing ``.env`` or restarting
the engine, so this module keeps ONE encrypted credential per static tenant id
in the tenant vault file (``data/tenants.db``), sealed with the same Fernet
cipher the vault uses for every ``USER_<id>`` member.

Rules:

* ``.env`` always wins. This slot is only a fallback for a lane whose ``.env``
  credentials are empty, so an operator-managed wallet is never overridden.
* Only credentials that passed a live Kalshi auth check are stored here
  (callers write after :func:`btc_edge.kings_picks.barbossa_sync.verify_credentials`).
* Nothing here logs, returns or formats the plaintext key except
  :func:`resolve`, which hands it straight to ``KalshiSigner``.
"""

from __future__ import annotations

import logging
import sqlite3
import threading
import time
from typing import Any

logger = logging.getLogger(__name__)

_lock = threading.RLock()

_SCHEMA = """
CREATE TABLE IF NOT EXISTS static_wallet_credentials (
    tenant_id TEXT PRIMARY KEY,
    kalshi_key_id TEXT NOT NULL,
    encrypted_pem TEXT NOT NULL,
    verified INTEGER NOT NULL DEFAULT 0,
    updated_at REAL NOT NULL
)
"""


def _db_path() -> str:
    # Resolved at CALL time so a test redirect of the vault path is honoured.
    from btc_edge.kings_picks import tenants

    return str(getattr(tenants, "TENANT_DB_PATH", "data/tenants.db"))


def _connect() -> sqlite3.Connection:
    conn = sqlite3.connect(_db_path(), timeout=30.0)
    conn.execute("PRAGMA busy_timeout=30000")
    conn.execute(_SCHEMA)
    return conn


def _key(tenant_id: Any) -> str:
    return str(tenant_id or "").strip().upper()


def save_verified(tenant_id: Any, key_id: str, private_key_pem: str) -> None:
    """Seal and store a LIVE-VERIFIED credential for a static tenant."""
    from btc_edge.shipmate_vault import encrypt_secret

    key = _key(tenant_id)
    if not key or key.startswith("USER_"):
        raise ValueError("static slot is only for named static wallets")
    kid = str(key_id or "").strip()
    if not kid or not private_key_pem:
        raise ValueError("key id and private key are required")
    token = encrypt_secret(private_key_pem)
    with _lock:
        conn = _connect()
        try:
            conn.execute(
                "INSERT INTO static_wallet_credentials "
                "(tenant_id, kalshi_key_id, encrypted_pem, verified, updated_at) "
                "VALUES (?, ?, ?, 1, ?) ON CONFLICT(tenant_id) DO UPDATE SET "
                "kalshi_key_id=excluded.kalshi_key_id, encrypted_pem=excluded.encrypted_pem, "
                "verified=1, updated_at=excluded.updated_at",
                (key, kid, token, time.time()),
            )
            conn.commit()
        finally:
            conn.close()


def resolve(tenant_id: Any) -> tuple[str, str] | None:
    """``(key_id, pem)`` for a static tenant's verified slot, else ``None``."""
    key = _key(tenant_id)
    if not key:
        return None
    try:
        with _lock:
            conn = _connect()
            try:
                row = conn.execute(
                    "SELECT kalshi_key_id, encrypted_pem, verified FROM "
                    "static_wallet_credentials WHERE tenant_id = ?",
                    (key,),
                ).fetchone()
            finally:
                conn.close()
    except Exception as exc:  # noqa: BLE001 - a broken slot fails closed
        logger.warning("static wallet slot unreadable for %s: %s", key, type(exc).__name__)
        return None
    if row is None or not row[2]:
        return None
    try:
        from btc_edge.shipmate_vault import decrypt_secret

        return str(row[0]), decrypt_secret(str(row[1]))
    except Exception as exc:  # noqa: BLE001 - tampered ciphertext fails closed
        logger.error("static wallet slot for %s could not be opened: %s", key, type(exc).__name__)
        return None


def has_verified(tenant_id: Any) -> bool:
    return resolve(tenant_id) is not None


__all__ = ["has_verified", "resolve", "save_verified"]
