"""Trial Kraken isolated SQLite schema + store (WAL).

Every table is prefixed ``trial_kraken_`` so the public-trial lane is STRICTLY
isolated from the paid ``squid_*`` / ``whale_*`` / ``kings_*`` / ``quartermaster``
tables. No paid-wallet routing or permissions are touched.
"""

from __future__ import annotations

import hashlib
import hmac
import time
import uuid
from typing import Any

import aiosqlite
from argon2 import PasswordHasher
from argon2.exceptions import InvalidHashError, VerifyMismatchError

SCHEMA = """
CREATE TABLE IF NOT EXISTS trial_kraken_users (
    id TEXT PRIMARY KEY,
    email TEXT NOT NULL UNIQUE,
    username TEXT NOT NULL UNIQUE,
    password_hash TEXT NOT NULL,
    discord_user_id TEXT,
    trial_status TEXT NOT NULL DEFAULT 'ACTIVE',
    trial_expires_at REAL NOT NULL,
    created_at REAL NOT NULL
);
CREATE TABLE IF NOT EXISTS trial_kraken_wallets (
    id TEXT PRIMARY KEY,
    user_id TEXT NOT NULL,
    kalshi_key_id TEXT NOT NULL,
    encrypted_private_key TEXT NOT NULL,
    encryption_iv TEXT NOT NULL,
    encryption_tag TEXT NOT NULL,
    key_algorithm TEXT NOT NULL DEFAULT 'ED25519',
    environment TEXT NOT NULL DEFAULT 'DEMO',
    is_verified INTEGER NOT NULL DEFAULT 0,
    last_synced_at REAL,
    cached_balance_cents INTEGER NOT NULL DEFAULT 0,
    cached_portfolio_value_cents INTEGER NOT NULL DEFAULT 0,
    sync_error_message TEXT
);
CREATE TABLE IF NOT EXISTS trial_kraken_risk_configs (
    user_id TEXT PRIMARY KEY,
    copy_enabled INTEGER NOT NULL DEFAULT 1,
    allocation_mode TEXT NOT NULL DEFAULT 'FIXED_DOLLAR',
    fixed_wager_cents INTEGER NOT NULL DEFAULT 1000,
    balance_percent REAL NOT NULL DEFAULT 5.0,
    max_daily_loss_cents INTEGER NOT NULL DEFAULT 5000,
    max_slippage_cents INTEGER NOT NULL DEFAULT 4,
    auto_exit_on_whale_sell INTEGER NOT NULL DEFAULT 1,
    auto_flip_on_whale_reversal INTEGER NOT NULL DEFAULT 1
);
CREATE TABLE IF NOT EXISTS trial_kraken_executions (
    id TEXT PRIMARY KEY,
    user_id TEXT NOT NULL,
    whale_signal_id TEXT NOT NULL,
    ticker TEXT NOT NULL,
    action TEXT NOT NULL DEFAULT 'BUY',
    side TEXT NOT NULL DEFAULT 'YES',
    requested_contracts INTEGER NOT NULL DEFAULT 0,
    filled_contracts INTEGER NOT NULL DEFAULT 0,
    limit_price_cents INTEGER NOT NULL DEFAULT 0,
    avg_fill_price_cents INTEGER NOT NULL DEFAULT 0,
    kalshi_order_id TEXT,
    status TEXT NOT NULL DEFAULT 'SUBMITTED',
    error_detail TEXT,
    created_at REAL NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_tk_wallets_user ON trial_kraken_wallets(user_id);
CREATE INDEX IF NOT EXISTS idx_tk_exec_user ON trial_kraken_executions(user_id);
CREATE INDEX IF NOT EXISTS idx_tk_exec_signal ON trial_kraken_executions(whale_signal_id);
"""

PBKDF2_ITERATIONS = 600_000

#: Argon2id hasher (memory-hard, the spec's preferred KDF). OWASP-recommended
#: parameters: t=3, m=64MiB, p=2.
_argon2 = PasswordHasher(time_cost=3, memory_cost=65536, parallelism=2)


def hash_password(password: str) -> str:
    """Argon2id password hash (memory-hard)."""
    return _argon2.hash(password)


def verify_password(password: str, stored: str) -> bool:
    """Verify a password against an Argon2id hash, with legacy PBKDF2 fallback."""
    if stored.startswith("$argon2"):
        try:
            return _argon2.verify(stored, password)
        except (VerifyMismatchError, InvalidHashError):
            return False
    # Transparent legacy fallback: pre-Argon2id PBKDF2-SHA256 hashes still verify.
    return _verify_pbkdf2(password, stored)


def _verify_pbkdf2(password: str, stored: str) -> bool:
    try:
        algo, iters, salt, expected = stored.split("$")
        if algo != "pbkdf2_sha256":
            return False
        dk = hashlib.pbkdf2_hmac(
            "sha256", password.encode("utf-8"), bytes.fromhex(salt), int(iters)
        )
        return hmac.compare_digest(dk.hex(), expected)
    except (ValueError, AttributeError):
        return False


class TrialKrakenStore:
    """Async isolated store for the public-trial copy-trading lane."""

    def __init__(self, db_path: str) -> None:
        self.db_path = db_path
        self._conn: aiosqlite.Connection | None = None

    async def init(self) -> None:
        import os

        os.makedirs(os.path.dirname(self.db_path) or ".", exist_ok=True)
        self._conn = await aiosqlite.connect(self.db_path)
        self._conn.row_factory = aiosqlite.Row
        await self._conn.execute("PRAGMA journal_mode=WAL")
        await self._conn.execute("PRAGMA synchronous=NORMAL")
        await self._conn.executescript(SCHEMA)
        await self._conn.commit()

    async def close(self) -> None:
        if self._conn is not None:
            await self._conn.close()
            self._conn = None

    def _c(self) -> aiosqlite.Connection:
        if self._conn is None:
            raise RuntimeError("TrialKrakenStore is not initialized")
        return self._conn

    async def create_user(self, email: str, username: str, password: str,
                          trial_days: int = 7) -> str:
        uid = str(uuid.uuid4())
        now = time.time()
        await self._c().execute(
            "INSERT INTO trial_kraken_users (id, email, username, password_hash, "
            "trial_status, trial_expires_at, created_at) VALUES (?,?,?,?,?,?,?)",
            (uid, email.strip().lower(), username.strip(), hash_password(password),
             "ACTIVE", now + trial_days * 86400.0, now),
        )
        await self._c().execute(
            "INSERT INTO trial_kraken_risk_configs (user_id) VALUES (?)", (uid,),
        )
        await self._c().commit()
        return uid

    async def get_user_by_email(self, email: str) -> dict[str, Any] | None:
        cur = await self._c().execute(
            "SELECT * FROM trial_kraken_users WHERE email=?", (email.strip().lower(),)
        )
        r = await cur.fetchone()
        return dict(r) if r else None

    async def get_user_by_id(self, user_id: str) -> dict[str, Any] | None:
        cur = await self._c().execute("SELECT * FROM trial_kraken_users WHERE id=?", (user_id,))
        r = await cur.fetchone()
        return dict(r) if r else None

    async def connect_wallet(self, user_id: str, key_id: str, enc_key_b64: tuple[str, str, str],
                             algorithm: str, environment: str, is_verified: bool,
                             balance_cents: int) -> str:
        wid = str(uuid.uuid4())
        ct, iv, tag = enc_key_b64
        await self._c().execute(
            "INSERT INTO trial_kraken_wallets (id, user_id, kalshi_key_id, encrypted_private_key, "
            "encryption_iv, encryption_tag, key_algorithm, environment, is_verified, "
            "cached_balance_cents, last_synced_at) VALUES (?,?,?,?,?,?,?,?,?,?,?)",
            (wid, user_id, key_id, ct, iv, tag, algorithm, environment,
             1 if is_verified else 0, balance_cents, time.time()),
        )
        await self._c().commit()
        return wid

    async def get_verified_wallet(self, user_id: str) -> dict[str, Any] | None:
        cur = await self._c().execute(
            "SELECT * FROM trial_kraken_wallets WHERE user_id=? AND is_verified=1 "
            "ORDER BY last_synced_at DESC LIMIT 1", (user_id,)
        )
        r = await cur.fetchone()
        return dict(r) if r else None

    async def get_risk_config(self, user_id: str) -> dict[str, Any]:
        cur = await self._c().execute(
            "SELECT * FROM trial_kraken_risk_configs WHERE user_id=?", (user_id,)
        )
        r = await cur.fetchone()
        if r is None:
            await self._c().execute(
                "INSERT INTO trial_kraken_risk_configs (user_id) VALUES (?)", (user_id,)
            )
            await self._c().commit()
            cur = await self._c().execute(
                "SELECT * FROM trial_kraken_risk_configs WHERE user_id=?", (user_id,)
            )
            r = await cur.fetchone()
        if r is None:  # defensive: a race could still leave the row absent
            return {
                "user_id": user_id, "copy_enabled": 1, "allocation_mode": "FIXED_DOLLAR",
                "fixed_wager_cents": 1000, "balance_percent": 5.0,
                "max_daily_loss_cents": 5000, "max_slippage_cents": 4,
                "auto_exit_on_whale_sell": 1, "auto_flip_on_whale_reversal": 1,
            }
        return dict(r)

    async def update_risk_config(self, user_id: str, **fields: Any) -> None:
        allowed = {"copy_enabled", "allocation_mode", "fixed_wager_cents",
                   "balance_percent", "max_daily_loss_cents", "max_slippage_cents",
                   "auto_exit_on_whale_sell", "auto_flip_on_whale_reversal"}
        sets, vals = [], []
        for k, v in fields.items():
            if k in allowed:
                sets.append(f"{k}=?")
                vals.append(1 if v is True else (0 if v is False else v))
        if not sets:
            return
        vals.append(user_id)
        await self._c().execute(
            f"UPDATE trial_kraken_risk_configs SET {', '.join(sets)} WHERE user_id=?", vals  # nosec B608 - cols from fixed allowlist, values parameterized
        )
        await self._c().commit()

    async def list_active_copy_users(self) -> list[dict[str, Any]]:
        """All ACTIVE users with copy_enabled + a verified wallet (for fan-out)."""
        cur = await self._c().execute(
            "SELECT u.id, u.trial_status, u.trial_expires_at, r.copy_enabled, "
            "r.allocation_mode, r.fixed_wager_cents, r.balance_percent, r.max_slippage_cents, "
            "r.auto_exit_on_whale_sell, r.auto_flip_on_whale_reversal "
            "FROM trial_kraken_users u JOIN trial_kraken_risk_configs r ON r.user_id = u.id "
            "WHERE u.trial_status='ACTIVE' AND u.trial_expires_at > ? AND r.copy_enabled=1",
            (time.time(),),
        )
        out = []
        for r in await cur.fetchall():
            d = dict(r)
            wallet = await self.get_verified_wallet(d["id"])
            if wallet is not None:
                d["wallet"] = wallet
                out.append(d)
        return out

    async def record_execution(self, user_id: str, whale_signal_id: str, ticker: str,
                               action: str, side: str, requested: int, limit_cents: int,
                               status: str = "SUBMITTED", **kw: Any) -> str:
        eid = str(uuid.uuid4())
        await self._c().execute(
            "INSERT INTO trial_kraken_executions (id, user_id, whale_signal_id, ticker, "
            "action, side, requested_contracts, filled_contracts, limit_price_cents, "
            "avg_fill_price_cents, kalshi_order_id, status, error_detail, created_at) "
            "VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
            (eid, user_id, whale_signal_id, ticker, action, side, requested,
             kw.get("filled", 0), limit_cents, kw.get("avg_fill", 0),
             kw.get("order_id"), status, kw.get("error"), time.time()),
        )
        await self._c().commit()
        return eid

    async def has_execution(self, user_id: str, whale_signal_id: str) -> bool:
        cur = await self._c().execute(
            "SELECT 1 FROM trial_kraken_executions WHERE user_id=? AND whale_signal_id=? "
            "AND action='BUY' LIMIT 1", (user_id, whale_signal_id)
        )
        return (await cur.fetchone()) is not None
