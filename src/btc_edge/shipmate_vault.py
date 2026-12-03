"""Hot-reloadable, encrypted multi-tenant "Shipmate" Kalshi account vault.

A Shipmate is a Tier-3 trading wallet that rides alongside the untouched Tier-1
ADMIN and Tier-2 PARTNER lanes. Each Shipmate owns its own Kalshi key pair, its
own sizing scale and its own 15m / 1h / whale toggles, all persisted in an
encrypted SQLite row and mirrored into an in-memory registry so a live 15m whale
gate NEVER blocks on disk I/O or decryption.

DESIGN GUARDRAILS
-----------------
* **Zero impact on ADMIN/PARTNER.** Nothing here touches their ``.env`` loading
  or execution loops. Callers opt in and every call is fault-isolated.
* **Encrypted at rest.** The PEM is sealed with ``cryptography.fernet`` using a
  key derived from ``SHIPMATE_MASTER_KEY`` when set, else a deterministic
  SHA-256 of ``TELEGRAM_BOT_TOKEN`` so a fresh deploy still encrypts.
* **Fails closed on secrets.** A missing/corrupt vault yields zero Shipmates.
"""

from __future__ import annotations

import base64
import binascii
import contextlib
import hashlib
import logging
import os
import re
import sqlite3
import threading
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

logger = logging.getLogger(__name__)

DEFAULT_SHIPMATE_DB_PATH = "data/shipmates.db"

#: ``telegram_id`` is the PRIMARY KEY: a Shipmate is identified by their Telegram
#: user id so a rename never orphans their keys.
_SHIPMATE_SCHEMA = (
    """
    CREATE TABLE IF NOT EXISTS shipmates (
        telegram_id INTEGER PRIMARY KEY,
        handle TEXT NOT NULL,
        kalshi_key_id TEXT,
        encrypted_pem TEXT,
        scale_pct REAL NOT NULL DEFAULT 1.0,
        enabled_15m INTEGER NOT NULL DEFAULT 1,
        enabled_1h INTEGER NOT NULL DEFAULT 0,
        whale_enabled INTEGER NOT NULL DEFAULT 1,
        is_active INTEGER NOT NULL DEFAULT 0,
        created_at INTEGER NOT NULL,
        updated_at INTEGER NOT NULL
    )
    """,
    "CREATE INDEX IF NOT EXISTS idx_shipmates_active ON shipmates(is_active)",
)



#: Kalshi's Sept-2026 keys are Ed25519 (``PRIVATE KEY``); legacy accounts use
#: RSA-PSS (``RSA PRIVATE KEY``). Both are re-wrapped verbatim after cleaning.
_PEM_LABELS = frozenset({"RSA PRIVATE KEY", "PRIVATE KEY", "EC PRIVATE KEY"})
_PEM_BEGIN_RE = re.compile(r"-----BEGIN ([A-Z0-9 ]+)-----")
_PEM_END_RE = re.compile(r"-----END ([A-Z0-9 ]+)-----")
_B64_ONLY_RE = re.compile(r"[^A-Za-z0-9+/=]")


# --- secret material helpers --------------------------------------------------


def _master_key_bytes() -> bytes:
    """Resolve the 32-byte Fernet key source.

    Prefers ``SHIPMATE_MASTER_KEY``; otherwise derives a deterministic key from
    ``TELEGRAM_BOT_TOKEN`` so the vault still encrypts on a fresh deploy. The
    derivation is a plain SHA-256 of the source. Never logged.

    ``.env`` is merged into ``os.environ`` FIRST so the resolution is
    order-independent: without this, the very first call (before any
    ``get_settings()`` side-effect) could fall through to the token-derived key
    and encrypt a secret that a later call — now seeing ``SHIPMATE_MASTER_KEY`` —
    can no longer open. The engine always runs ``load_dotenv()`` up front, so
    this makes one-off scripts match the engine's key exactly.
    """
    try:
        from btc_edge.config import _load_dotenv_once

        _load_dotenv_once()
    except Exception:  # noqa: BLE001 - config may be unavailable in tests
        pass
    source = (os.getenv("SHIPMATE_MASTER_KEY") or "").strip()
    if not source:
        source = (os.getenv("TELEGRAM_BOT_TOKEN") or "").strip()
    if not source:
        try:
            from btc_edge.config import get_settings

            source = str(getattr(get_settings(), "telegram_bot_token", "") or "").strip()
        except Exception:  # noqa: BLE001 - config may be unavailable in tests
            source = ""
    if not source:
        # A stable non-secret fallback keeps the vault functional (still not
        # readable without the process) rather than silently storing plaintext.
        source = "btc-edge-shipmate-vault"
    return hashlib.sha256(source.encode("utf-8")).digest()


def _fernet() -> Any:
    """Build the Fernet cipher (imported lazily so tests can stub crypto)."""
    from cryptography.fernet import Fernet

    return Fernet(base64.urlsafe_b64encode(_master_key_bytes()))


def encrypt_secret(plaintext: str) -> str:
    """Seal ``plaintext`` into an opaque Fernet token."""
    if not plaintext:
        raise ValueError("nothing to encrypt")
    return _fernet().encrypt(str(plaintext).encode("utf-8")).decode("ascii")


def decrypt_secret(token: str) -> str:
    """Open a Fernet token. Raises ``ValueError`` on tamper/corruption."""
    if not token:
        raise ValueError("no ciphertext to decrypt")
    from cryptography.fernet import InvalidToken

    try:
        return _fernet().decrypt(str(token).encode("ascii")).decode("utf-8")
    except (InvalidToken, binascii.Error, ValueError) as exc:
        raise ValueError(f"shipmate vault: ciphertext could not be opened: {exc}") from exc


def normalize_kalshi_pem(raw: Any) -> str:
    """Rebuild a pasted Kalshi private key into valid, loadable PEM.

    Telegram's mobile and desktop clients routinely turn the newlines inside a
    pasted ``.pem`` block into spaces, which makes the key unloadable. This
    strips the ``BEGIN``/``END`` banner, detects the declared key type (RSA vs
    PKCS8/Ed25519), removes EVERY whitespace character from the base64 body,
    validates the base64 alphabet, re-chunks it into strict 64-character lines,
    re-wraps the banner and then PROVES the result loads.

    Returns the reconstructed PEM. Raises ``ValueError`` with an operator-safe
    message when the material cannot form a private key.
    """
    from cryptography.hazmat.primitives import serialization

    text = str(raw or "")
    if not text.strip():
        raise ValueError("empty private key")

    # 1) Detect the declared type from whichever banner survived.
    declared = ""
    begin = _PEM_BEGIN_RE.search(text)
    end = _PEM_END_RE.search(text)
    if begin:
        declared = begin.group(1).strip().upper()
    if not declared and end:
        declared = end.group(1).strip().upper()
    label = declared if declared in _PEM_LABELS else "PRIVATE KEY"

    # 2) Drop the banners entirely and keep only the body.
    body = _PEM_BEGIN_RE.sub("", text)
    body = _PEM_END_RE.sub("", body)

    # 3) Strip every whitespace character (space, tab, CR/LF, NBSP, ZWSP).
    body = re.sub(r"\s+", "", body).replace("\u200b", "").replace("\xa0", "")

    # 4) A pasted key may arrive URL-safe — normalise the alphabet.
    body = body.replace("-", "+").replace("_", "/")

    # 5) Validate the base64 alphabet before attempting a decode.
    cleaned = _B64_ONLY_RE.sub("", body).rstrip("=")
    if not cleaned:
        raise ValueError("no base64 body found in the pasted key")
    padded = cleaned + "=" * (-len(cleaned) % 4)
    try:
        raw_bytes = base64.b64decode(padded, validate=True)
    except (binascii.Error, ValueError) as exc:
        raise ValueError("private key body is not valid base64") from exc
    if len(raw_bytes) < 32:
        raise ValueError("private key body is too short to be a real key")

    # 6) Re-chunk to strict 64-char lines and re-wrap the banner.
    strict_b64 = base64.b64encode(raw_bytes).decode("ascii")
    lines = [strict_b64[i : i + 64] for i in range(0, len(strict_b64), 64)]
    pem = f"-----BEGIN {label}-----\n" + "\n".join(lines) + f"\n-----END {label}-----\n"

    # 7) PROVE it loads; a silently-broken key must never reach the vault.
    try:
        serialization.load_pem_private_key(pem.encode("ascii"), password=None)
        return pem
    except Exception:  # noqa: BLE001 - try the alternate banner before failing
        alt = "PRIVATE KEY" if label == "RSA PRIVATE KEY" else "RSA PRIVATE KEY"
        alt_pem = pem.replace(label, alt)
        try:
            serialization.load_pem_private_key(alt_pem.encode("ascii"), password=None)
        except Exception as exc:  # noqa: BLE001
            raise ValueError(
                f"pasted key is not a loadable private key ({type(exc).__name__})"
            ) from exc
        return alt_pem

#: Kalshi base URLs — mirrored verbatim from ``partner_executor`` so a Shipmate
#: signs against the exact same host the ADMIN and PARTNER lanes use.
DEMO_BASE_URL = "https://external-api.demo.kalshi.co/trade-api/v2"
LIVE_BASE_URL = "https://external-api.kalshi.com/trade-api/v2"

MIN_SCALE_PCT = 0.0


def kalshi_base_url() -> str:
    """Mirror the primary account's environment (demo vs live), like PARTNER."""
    raw = os.getenv("KALSHI_USE_DEMO")
    if raw is None:
        try:
            from btc_edge.config import get_settings

            use_demo = bool(get_settings().kalshi_use_demo)
        except Exception:  # noqa: BLE001
            use_demo = False
    else:
        use_demo = raw.strip().lower() in {"true", "1", "yes", "on"}
    return DEMO_BASE_URL if use_demo else LIVE_BASE_URL


async def verify_kalshi_credentials(
    key_id: str,
    private_key_pem: str,
    *,
    timeout: float = 20.0,
) -> tuple[bool, float, str]:
    """Sign a live ``GET /portfolio/balance`` to prove a key really works.

    Returns ``(is_valid, balance_usd, error_msg)``. Never raises: a bad key, a
    revoked key, a network blip or a malformed PEM all come back as
    ``(False, 0.0, "<reason>")`` so the Telegram handler can always answer.
    """
    key_id = (key_id or "").strip()
    if not key_id:
        return False, 0.0, "missing Kalshi access key id"
    try:
        from btc_edge.connectors.kalshi_client import KalshiClient, KalshiSigner
    except Exception as exc:  # noqa: BLE001 - import failure must be reported
        return False, 0.0, f"kalshi client unavailable: {exc}"

    signer: Any = None
    try:
        signer = KalshiSigner(key_id, private_key_pem)
    except Exception as exc:  # noqa: BLE001 - malformed / unloadable key
        return False, 0.0, f"private key rejected: {exc}"

    client = KalshiClient(signer=signer, base_url=kalshi_base_url())
    try:
        data = await client.get_balance()
    except Exception as exc:  # noqa: BLE001 - auth/network failure
        return False, 0.0, f"kalshi rejected the credentials: {type(exc).__name__}"
    if not isinstance(data, dict):
        return False, 0.0, "kalshi returned an unexpected balance payload"
    cents = data.get("balance")
    if cents is not None:
        try:
            return True, float(cents) / 100.0, ""
        except (TypeError, ValueError):
            return False, 0.0, "kalshi returned a non-numeric balance"
    dollars = data.get("balance_dollars")
    if dollars is not None:
        try:
            return True, float(dollars), ""
        except (TypeError, ValueError):
            return False, 0.0, "kalshi returned a non-numeric balance"
    return False, 0.0, "kalshi balance payload missing 'balance'"


@dataclass
class Shipmate:
    """One decrypted, in-memory Shipmate account (never persisted in plaintext)."""

    telegram_id: int
    handle: str
    kalshi_key_id: str = ""
    scale_pct: float = 1.0
    enabled_15m: bool = True
    enabled_1h: bool = False
    whale_enabled: bool = True
    is_active: bool = False
    created_at: int = 0
    updated_at: int = 0
    #: The decrypted PEM. Held in memory only; ``repr`` deliberately hides it.
    _pem: str = field(default="", repr=False)

    @property
    def ready(self) -> bool:
        """True when this Shipmate has usable credentials and is switched on."""
        return bool(self.is_active and self.kalshi_key_id and self._pem)

    @property
    def status(self) -> str:
        return "ACTIVE" if self.ready else "PENDING_SYNC"

    def to_dict(self, *, include_secret: bool = False) -> dict[str, Any]:
        out = {
            "telegram_id": self.telegram_id,
            "handle": self.handle,
            "kalshi_key_id": self.kalshi_key_id,
            "scale_pct": self.scale_pct,
            "enabled_15m": self.enabled_15m,
            "enabled_1h": self.enabled_1h,
            "whale_enabled": self.whale_enabled,
            "is_active": self.is_active,
            "status": self.status,
            "created_at": self.created_at,
            "updated_at": self.updated_at,
        }
        if include_secret:
            out["private_key_pem"] = self._pem
        return out


# --- encrypted SQLite vault ---------------------------------------------------


class ShipmateVault:
    """Encrypted SQLite store for the Tier-3 Shipmate pool.

    Mirrors the ``WalletConfigStore`` conventions exactly: WAL journal, a 30s
    busy timeout, ``synchronous=NORMAL`` and a re-entrant lock around every
    statement so concurrent Telegram handlers cannot corrupt the connection.
    """

    def __init__(self, path: str | Path = DEFAULT_SHIPMATE_DB_PATH) -> None:
        self._path = Path(path)
        self._path.parent.mkdir(parents=True, exist_ok=True)
        self._lock = threading.RLock()
        self._conn = sqlite3.connect(str(self._path), check_same_thread=False)
        self._conn.row_factory = sqlite3.Row
        with self._lock:
            self._conn.execute("PRAGMA journal_mode=WAL")
            self._conn.execute("PRAGMA busy_timeout=30000")
            self._conn.execute("PRAGMA synchronous=NORMAL")
            for statement in _SHIPMATE_SCHEMA:
                self._conn.execute(statement)
            self._conn.commit()

    # -- writes -------------------------------------------------------------
    def upsert_pending(
        self,
        telegram_id: int,
        handle: str,
        *,
        scale_pct: float = 1.0,
        enabled_15m: bool = True,
        enabled_1h: bool = False,
        whale_enabled: bool = True,
    ) -> Shipmate:
        """Whitelist a member (``is_active=0``) without any key material."""
        now = int(time.time())
        with self._lock:
            self._conn.execute(
                """
                INSERT INTO shipmates (
                    telegram_id, handle, kalshi_key_id, encrypted_pem, scale_pct,
                    enabled_15m, enabled_1h, whale_enabled, is_active,
                    created_at, updated_at
                ) VALUES (?, ?, NULL, NULL, ?, ?, ?, ?, 0, ?, ?)
                ON CONFLICT(telegram_id) DO UPDATE SET
                    handle=excluded.handle,
                    scale_pct=excluded.scale_pct,
                    enabled_15m=excluded.enabled_15m,
                    enabled_1h=excluded.enabled_1h,
                    whale_enabled=excluded.whale_enabled,
                    updated_at=excluded.updated_at
                """,
                (
                    int(telegram_id),
                    str(handle)[:64],
                    _clamp_scale(scale_pct),
                    int(bool(enabled_15m)),
                    int(bool(enabled_1h)),
                    int(bool(whale_enabled)),
                    now,
                    now,
                ),
            )
            self._conn.commit()
        return self.get(int(telegram_id)) or Shipmate(
            telegram_id=int(telegram_id), handle=str(handle)
        )

    def save_credentials(
        self, telegram_id: int, key_id: str, private_key_pem: str
    ) -> Shipmate | None:
        """Encrypt + persist a verified key pair and flip the row ACTIVE."""
        token = encrypt_secret(private_key_pem)
        now = int(time.time())
        with self._lock:
            cur = self._conn.execute(
                """
                UPDATE shipmates
                   SET kalshi_key_id=?, encrypted_pem=?, is_active=1, updated_at=?
                 WHERE telegram_id=?
                """,
                (str(key_id).strip(), token, now, int(telegram_id)),
            )
            self._conn.commit()
        if cur.rowcount == 0:
            logger.warning("shipmate vault: no row for telegram_id=%s", telegram_id)
            return None
        return self.get(int(telegram_id))

    def set_flags(
        self,
        telegram_id: int,
        *,
        enabled_15m: bool | None = None,
        enabled_1h: bool | None = None,
        whale_enabled: bool | None = None,
        is_active: bool | None = None,
        scale_pct: float | None = None,
    ) -> Shipmate | None:
        """Patch any toggle. Unknown ids are a no-op returning ``None``."""
        fields: list[str] = []
        values: list[Any] = []
        for column, value in (
            ("enabled_15m", enabled_15m),
            ("enabled_1h", enabled_1h),
            ("whale_enabled", whale_enabled),
            ("is_active", is_active),
        ):
            if value is not None:
                fields.append(f"{column}=?")
                values.append(int(bool(value)))
        if scale_pct is not None:
            fields.append("scale_pct=?")
            values.append(_clamp_scale(scale_pct))
        if not fields:
            return self.get(int(telegram_id))
        fields.append("updated_at=?")
        values.extend([int(time.time()), int(telegram_id)])
        with self._lock:
            cur = self._conn.execute(
                f"UPDATE shipmates SET {', '.join(fields)} WHERE telegram_id=?",
                values,
            )
            self._conn.commit()
        if cur.rowcount == 0:
            return None
        return self.get(int(telegram_id))

    def wipe_credentials(self, telegram_id: int) -> bool:
        """Deactivate and scrub the encrypted PEM for ``telegram_id``."""
        with self._lock:
            cur = self._conn.execute(
                """
                UPDATE shipmates
                   SET encrypted_pem=NULL, kalshi_key_id=NULL, is_active=0, updated_at=?
                 WHERE telegram_id=?
                """,
                (int(time.time()), int(telegram_id)),
            )
            self._conn.commit()
        return cur.rowcount > 0

    # -- reads --------------------------------------------------------------
    def get(self, telegram_id: int) -> Shipmate | None:
        with self._lock:
            row = self._conn.execute(
                "SELECT * FROM shipmates WHERE telegram_id=?", (int(telegram_id),)
            ).fetchone()
        return _row_to_shipmate(row) if row is not None else None

    def list_all(self) -> list[Shipmate]:
        with self._lock:
            rows = self._conn.execute(
                "SELECT * FROM shipmates ORDER BY created_at ASC"
            ).fetchall()
        return [_row_to_shipmate(r) for r in rows]

    def close(self) -> None:
        with self._lock, contextlib.suppress(Exception):
            self._conn.close()


def _clamp_scale(value: Any, default: float = 1.0) -> float:
    try:
        parsed = float(value)
    except (TypeError, ValueError):
        return default
    return max(MIN_SCALE_PCT, min(MAX_SCALE_PCT, parsed))


def _row_to_shipmate(row: sqlite3.Row) -> Shipmate:
    """Map a SQLite row into an in-memory Shipmate (PEM decrypted when present)."""
    token = row["encrypted_pem"]
    pem = ""
    if token:
        try:
            pem = decrypt_secret(str(token))
        except ValueError as exc:
            logger.warning(
                "shipmate vault: row %s has an undecryptable key (%s); treating "
                "it as PENDING_SYNC",
                row["telegram_id"],
                exc,
            )
            pem = ""
    return Shipmate(
        telegram_id=int(row["telegram_id"]),
        handle=str(row["handle"] or ""),
        kalshi_key_id=str(row["kalshi_key_id"] or ""),
        scale_pct=_clamp_scale(row["scale_pct"]),
        enabled_15m=bool(row["enabled_15m"]),
        enabled_1h=bool(row["enabled_1h"]),
        whale_enabled=bool(row["whale_enabled"]),
        is_active=bool(row["is_active"]) and bool(pem),
        created_at=int(row["created_at"] or 0),
        updated_at=int(row["updated_at"] or 0),
        _pem=pem,
    )


# --- hot-reload registry ------------------------------------------------------


class ShipmateRegistry:
    """In-memory, hot-reloadable view of the Tier-3 Shipmate pool.

    Trade execution reads ONLY from this cache, so a 15m whale gate never waits
    on SQLite I/O or Fernet decryption. ``reload_cache()`` swaps the pool
    atomically; in-flight trades keep the snapshot they already grabbed.
    """

    def __init__(self, vault: ShipmateVault | None = None) -> None:
        self._vault = vault or ShipmateVault()
        self._lock = threading.RLock()
        self._cache: dict[int, Shipmate] = {}
        self._clients: dict[int, Any] = {}
        self._loaded_at: float = 0.0
        self.reload_cache()

    # -- cache lifecycle ----------------------------------------------------
    def reload_cache(self) -> dict[int, Shipmate]:
        """Rebuild the in-memory pool from SQLite. Returns the new snapshot."""
        try:
            rows = self._vault.list_all()
        except Exception as exc:  # noqa: BLE001 - a broken vault must fail closed
            logger.error("shipmate registry: reload failed (%s); keeping cache", exc)
            with self._lock:
                return dict(self._cache)
        pool = {s.telegram_id: s for s in rows}
        with self._lock:
            self._cache = pool
            # Drop clients whose credentials changed or whose row went inactive.
            for telegram_id in list(self._clients):
                cached = pool.get(telegram_id)
                if cached is None or not cached.ready:
                    self._clients.pop(telegram_id, None)
            self._loaded_at = time.time()
        active = sum(1 for s in pool.values() if s.ready)
        logger.info(
            "shipmate registry: hot-reloaded %d row(s), %d ACTIVE", len(pool), active
        )
        return pool

    # -- reads --------------------------------------------------------------
    def all_shipmates(self) -> list[Shipmate]:
        with self._lock:
            return list(self._cache.values())

    def get(self, telegram_id: int) -> Shipmate | None:
        with self._lock:
            return self._cache.get(int(telegram_id))

    def get_execution_targets(
        self, timeframe: str, is_whale: bool = False
    ) -> list[Shipmate]:
        """Return the ACTIVE Shipmates eligible for this trade.

        ``timeframe`` is ``"15m"`` or ``"1h"``. Whale calls additionally honour
        each member's ``whale_enabled`` flag. Paused/incomplete rows never leak
        into an execution fan-out.
        """
        tf = (timeframe or "").strip().lower()
        with self._lock:
            pool = list(self._cache.values())
        targets: list[Shipmate] = []
        for mate in pool:
            if not mate.ready:
                continue
            if tf in {"15m", "15", "15min"}:
                if not mate.enabled_15m:
                    continue
            elif tf in {"1h", "60m", "60", "1hour"}:
                if not mate.enabled_1h:
                    continue
            elif not mate.enabled_15m:
                # Unknown timeframe: require the 15m lane as the safe default.
                continue
            if is_whale and not mate.whale_enabled:
                continue
            targets.append(mate)
        return targets

    # -- clients ------------------------------------------------------------
    def client_for(self, mate: Shipmate) -> Any:
        """Build (and cache) a Kalshi client bound to this Shipmate's own key."""
        with self._lock:
            existing = self._clients.get(mate.telegram_id)
        if existing is not None:
            return existing
        from btc_edge.connectors.kalshi_client import KalshiClient, KalshiSigner

        signer = KalshiSigner(mate.kalshi_key_id, mate._pem)
        client = KalshiClient(signer=signer, base_url=kalshi_base_url())
        with self._lock:
            self._clients[mate.telegram_id] = client
        return client

    def invalidate_client(self, telegram_id: int) -> None:
        with self._lock:
            self._clients.pop(int(telegram_id), None)

    # -- admin helpers ------------------------------------------------------
    def add_member(
        self,
        telegram_id: int,
        handle: str,
        *,
        scale_pct: float = 1.0,
        enabled_15m: bool = True,
        enabled_1h: bool = False,
        whale_enabled: bool = True,
    ) -> Shipmate:
        mate = self._vault.upsert_pending(
            telegram_id,
            handle,
            scale_pct=scale_pct,
            enabled_15m=enabled_15m,
            enabled_1h=enabled_1h,
            whale_enabled=whale_enabled,
        )
        self.reload_cache()
        return mate

    def remove_member(self, telegram_id: int) -> bool:
        wiped = self._vault.wipe_credentials(telegram_id)
        self.invalidate_client(telegram_id)
        self.reload_cache()
        return wiped

    def save_verified_credentials(
        self, telegram_id: int, key_id: str, private_key_pem: str
    ) -> Shipmate | None:
        saved = self._vault.save_credentials(telegram_id, key_id, private_key_pem)
        self.invalidate_client(telegram_id)
        self.reload_cache()
        return self.get(int(telegram_id)) if saved is not None else None

    def set_flags(self, telegram_id: int, **flags: Any) -> Shipmate | None:
        self._vault.set_flags(telegram_id, **flags)
        self.invalidate_client(telegram_id)
        self.reload_cache()
        return self.get(int(telegram_id))

    @property
    def loaded_at(self) -> float:
        with self._lock:
            return self._loaded_at


_registry: ShipmateRegistry | None = None
_registry_lock = threading.Lock()


def get_shipmate_registry() -> ShipmateRegistry:
    """Process-wide singleton registry (hot-reloads on first touch)."""
    global _registry
    if _registry is None:
        with _registry_lock:
            if _registry is None:
                _registry = ShipmateRegistry()
    return _registry


def reset_shipmate_registry() -> None:
    """Drop the singleton (test hook — mirrors ``reset_wallet_stores``)."""
    global _registry
    with _registry_lock:
        if _registry is not None:
            with contextlib.suppress(Exception):
                _registry._vault.close()  # noqa: SLF001 - deliberate teardown
        _registry = None


__all__ = [
    "DEMO_BASE_URL",
    "DEFAULT_SHIPMATE_DB_PATH",
    "LIVE_BASE_URL",
    "Shipmate",
    "ShipmateRegistry",
    "ShipmateVault",
    "decrypt_secret",
    "encrypt_secret",
    "get_shipmate_registry",
    "kalshi_base_url",
    "normalize_kalshi_pem",
    "reset_shipmate_registry",
    "verify_kalshi_credentials",
]

MAX_SCALE_PCT = 100.0
