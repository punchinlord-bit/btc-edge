"""Per-user isolated tenant profiles for full-access "Shipmate" operators.

This module is the scalable multi-tenant layer that sits ON TOP of the existing
STATIC execution wallets (ADMIN / PARTNER / SHIPMATE ``@l1lmanss`` / KAIDONNO
``@kaidonno``). Every tenant is keyed by its **immutable numeric Telegram user
id** (``telegram_id`` is the primary key), so a rename (``@skubycx`` -> anything
else) can never orphan or spoof a tenant's wallet, keys, or execution state.

Why this exists
---------------
The static lanes are one-per-operator and hard-coded in ``rbac`` / ``wallet_store``.
Onboarding a new full-access user should NOT require forking another
``*_state.py`` + ``*_wallet.py`` + ``*_control_panel.py`` triplet every time.
This module provides:

* a per-user **tenant profile** (role ``shipmate_full``, tier ``kaidonno_parity``),
* an isolated **state namespace** (``user_6141174343``) and account key,
* a dedicated **Shark ensemble bot** config (per-market toggles/weights),
* an independent **autonomous wagering** config (armed, max position, reserve
  floor, 70-90c price block, post-only maker preference),
* strict **per-user Kalshi credential** binding with ``KEYS_PENDING`` /
  ``DRY_RUN`` until the tenant's OWN keys are present and verified.

Fault isolation + no-cross-user-bleed are hard requirements: a tenant's
credentials are resolved ONLY from its own row, never from the admin, partner,
shipmate, kaidonno, or any other tenant.
"""

from __future__ import annotations

import contextlib
import json
import logging
import sqlite3
import threading
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from btc_edge.shipmate_vault import (
    decrypt_secret,
    encrypt_secret,
)
from btc_edge.telegram_routing import (
    DEFAULT_ADMIN_USER_ID,
    DEFAULT_GROUP_CHAT_ID,
    guard_outbound_chat,
)

logger = logging.getLogger(__name__)

# ---------------------------------------------------------------------------
# Canonical identities + policy constants
# ---------------------------------------------------------------------------

ADMIN_USER_ID: int = int(DEFAULT_ADMIN_USER_ID)  # 8462870321 — master operator

#: New full-access user. Auth and state are keyed on this immutable numeric id;
#: ``@skubycx`` is recorded for display/audit only and may change.
SKUBCYCX_USER_ID: int = 6141174343
SKUBCYCX_USERNAME: str = "skubycx"

ROLE_SHIPMATE_FULL = "shipmate_full"
TIER_KAIDONNO_PARITY = "kaidonno_parity"
#: The tier we must NEVER inherit from. ``@l1lmanss`` is the STATIC Wallet-3 lane
#: that carries tighter limits (``max_bet_usd=250``, half-size bands). Full-tier
#: tenants seed from ``KAIDONNO_PARITY_DEFAULTS`` instead.
TIER_L1LMANSS_RESTRICTED = "l1lmanss_restricted"

# ---------------------------------------------------------------------------
# Paybot subscription tiers (what a paid user gets, and its price).
# ---------------------------------------------------------------------------

#: $50/month — signals in the shared channel ONLY (no auto-wager, no bots).
PLAN_TIER_PICKS = "picks"
#: $100/month — the FULL system: auto-wager + an individually-controlled Shark bot
#: + the personal console.
PLAN_TIER_FULL = "full"
#: One-time payment — everything, forever.
PLAN_TIER_LIFETIME = "lifetime"

PLAN_TIERS: tuple[str, ...] = (PLAN_TIER_PICKS, PLAN_TIER_FULL, PLAN_TIER_LIFETIME)

#: Price per tier in whole cents. ``lifetime`` is one-time (not recurring) but still
#: carries its full price so the paybot card can show "$250" instead of "$0".
PLAN_TIER_PRICE_CENTS: dict[str, int] = {
    PLAN_TIER_PICKS: 5000,
    PLAN_TIER_FULL: 10000,
    PLAN_TIER_LIFETIME: 25000,
}

#: Human label + price per tier (for the paybot card / onboarding confirm).
PLAN_TIER_LABELS: dict[str, str] = {
    PLAN_TIER_PICKS: "$50/mo — 30-Day Whale Calls Access",
    PLAN_TIER_FULL: "$100/mo — 30-Day Full Access (2 Bots + Wallet Control + Auto-Wager)",
    PLAN_TIER_LIFETIME: "$250 — Lifetime Access (everything, forever)",
}

#: Active market subscriptions for the Shark ensemble bot.
SHARK_MARKETS: tuple[str, ...] = ("BTC", "ETH", "SOL", "XRP", "GLD")

#: Block high-priced contracts in the 70c-90c band where taker fees erode EV.
HIGH_PRICE_BLOCK_MIN_CENTS: int = 70
HIGH_PRICE_BLOCK_MAX_CENTS: int = 90

#: Cash-reserve policy: retain between 35% and 60% cash between wagers.
MIN_RESERVE_PCT: float = 0.35
MAX_RESERVE_PCT: float = 0.60
DEFAULT_RESERVE_PCT: float = 0.50

TENANT_DB_PATH = "data/tenants.db"

STATUS_KEYS_PENDING = "KEYS_PENDING"        # no credentials bound -> DRY_RUN
STATUS_KEYS_UNVERIFIED = "KEYS_UNVERIFIED"  # bound but not proven against Kalshi
STATUS_LIVE = "LIVE"                        # own keys present + verified


def _to_int(value: Any) -> int | None:
    if value is None or value == "":
        return None
    try:
        return int(float(value))
    except (TypeError, ValueError):
        return None


def _namespace_for(user_id: int) -> str:
    return f"user_{int(user_id)}"


def _account_key_for(user_id: int) -> str:
    return f"USER_{int(user_id)}"


# ---------------------------------------------------------------------------
# Explicit seed defaults (the non-inheritance contract)
# ---------------------------------------------------------------------------

#: The RESTRICTED baseline (``@l1lmanss``). Full-tier tenants must never seed from
#: this. Kept as an explicit constant so a test can assert non-inheritance.
L1LMANSS_RESTRICTED_DEFAULTS: dict[str, Any] = {
    "role": "shipmate",
    "tier_profile": TIER_L1LMANSS_RESTRICTED,
    "max_position_usd": 250.0,          # hard per-trade cap
    "reserve_floor_pct": 0.40,
    "post_only": False,                 # taker-first
    "block_high_price": False,          # no 70-90c guard
    "shark_markets": ("BTC",),          # restricted to a single market
}

#: FULL parity defaults (``@kaidonno``). Every full-tier tenant seeds from THIS,
#: decoupled from ``L1LMANSS_RESTRICTED_DEFAULTS`` so adding a user can never
#: accidentally inherit the legacy caps.
KAIDONNO_PARITY_DEFAULTS: dict[str, Any] = {
    "role": ROLE_SHIPMATE_FULL,
    "tier_profile": TIER_KAIDONNO_PARITY,
    "max_position_usd": 5000.0,         # full position authority
    "reserve_floor_pct": DEFAULT_RESERVE_PCT,  # within 35-60% policy
    "post_only": True,                  # prefer $0-fee maker orders
    "block_high_price": True,           # enforce the 70-90c block
    "auto_exec_armed": False,           # OFF until the operator arms it
    "shark_15m_enabled": False,         # OFF on seed (fail-closed)
    "shark_1h_enabled": False,
    "shark_scale_pct": 25,
    "shark_hourly_scale_pct": 10,
    "shark_markets": SHARK_MARKETS,     # full market access
}


def _market_defaults(market: str) -> dict[str, Any]:
    return {"subscribed": True, "weight": 1.0, "min_edge": 0.03, "min_prob": 0.55}


# ---------------------------------------------------------------------------
# Config dataclasses
# ---------------------------------------------------------------------------


@dataclass(slots=True)
class SharkMarket:
    """One subscribed market inside a tenant's Shark ensemble."""

    market: str
    subscribed: bool = True
    weight: float = 1.0
    min_edge: float = 0.03
    min_prob: float = 0.55

    def to_dict(self) -> dict[str, Any]:
        return {
            "subscribed": self.subscribed,
            "weight": self.weight,
            "min_edge": self.min_edge,
            "min_prob": self.min_prob,
        }

    @classmethod
    def from_dict(cls, market: str, data: Any) -> "SharkMarket":
        d = data if isinstance(data, dict) else {}
        return cls(
            market=market,
            subscribed=bool(d.get("subscribed", True)),
            weight=float(d.get("weight", 1.0)),
            min_edge=float(d.get("min_edge", 0.03)),
            min_prob=float(d.get("min_prob", 0.55)),
        )


@dataclass(slots=True)
class SharkEnsembleConfig:
    """Dedicated Shark ensemble bot toggles, weights and market subscriptions."""

    markets: dict[str, SharkMarket] = field(default_factory=dict)
    enabled_15m: bool = False
    enabled_1h: bool = False
    scale_pct: int = 25
    hourly_scale_pct: int = 10
    # 🦈 Aggressive meter — the per-tenant Shark personality (turtle/deckhand/hunter/
    # blood). Mirrors ``wallet_store.shark_personality`` so the tenant's own profile
    # carries the same knob as the static wallets.
    personality: str = "deckhand"

    @classmethod
    def kaidonno_parity(cls) -> "SharkEnsembleConfig":
        markets = {m: SharkMarket(market=m) for m in SHARK_MARKETS}
        return cls(
            markets=markets,
            enabled_15m=bool(KAIDONNO_PARITY_DEFAULTS["shark_15m_enabled"]),
            enabled_1h=bool(KAIDONNO_PARITY_DEFAULTS["shark_1h_enabled"]),
            scale_pct=int(KAIDONNO_PARITY_DEFAULTS["shark_scale_pct"]),
            hourly_scale_pct=int(KAIDONNO_PARITY_DEFAULTS["shark_hourly_scale_pct"]),
        )

    def subscribed_markets(self) -> list[str]:
        return sorted(m.market for m in self.markets.values() if m.subscribed)

    def to_dict(self) -> dict[str, Any]:
        return {
            "enabled_15m": self.enabled_15m,
            "enabled_1h": self.enabled_1h,
            "scale_pct": self.scale_pct,
            "hourly_scale_pct": self.hourly_scale_pct,
            "personality": self.personality,
            "markets": {m.market: m.to_dict() for m in self.markets.values()},
        }

    @classmethod
    def from_dict(cls, data: Any) -> "SharkEnsembleConfig":
        d = data if isinstance(data, dict) else {}
        markets_raw = d.get("markets") or {}
        markets = {
            str(m): SharkMarket.from_dict(str(m), markets_raw.get(m))
            for m in (markets_raw if isinstance(markets_raw, dict) else {})
        }
        return cls(
            markets=markets,
            enabled_15m=bool(d.get("enabled_15m", False)),
            enabled_1h=bool(d.get("enabled_1h", False)),
            scale_pct=int(d.get("scale_pct", 25)),
            hourly_scale_pct=int(d.get("hourly_scale_pct", 10)),
            personality=str(d.get("personality", "deckhand") or "deckhand"),
        )


@dataclass(slots=True)
class AutonomousWagerConfig:
    """Independent autonomous wagering / auto-execution state for one tenant."""

    armed: bool = False
    max_position_usd: float = 5000.0
    reserve_floor_pct: float = DEFAULT_RESERVE_PCT
    block_high_price: bool = True
    post_only: bool = True

    @classmethod
    def kaidonno_parity(cls) -> "AutonomousWagerConfig":
        return cls(
            armed=bool(KAIDONNO_PARITY_DEFAULTS["auto_exec_armed"]),
            max_position_usd=float(KAIDONNO_PARITY_DEFAULTS["max_position_usd"]),
            reserve_floor_pct=float(KAIDONNO_PARITY_DEFAULTS["reserve_floor_pct"]),
            block_high_price=bool(KAIDONNO_PARITY_DEFAULTS["block_high_price"]),
            post_only=bool(KAIDONNO_PARITY_DEFAULTS["post_only"]),
        )

    def to_dict(self) -> dict[str, Any]:
        return {
            "armed": self.armed,
            "max_position_usd": self.max_position_usd,
            "reserve_floor_pct": self.reserve_floor_pct,
            "block_high_price": self.block_high_price,
            "post_only": self.post_only,
        }

    @classmethod
    def from_dict(cls, data: Any) -> "AutonomousWagerConfig":
        d = data if isinstance(data, dict) else {}
        return cls(
            armed=bool(d.get("armed", False)),
            max_position_usd=float(d.get("max_position_usd", 5000.0)),
            reserve_floor_pct=float(d.get("reserve_floor_pct", DEFAULT_RESERVE_PCT)),
            block_high_price=bool(d.get("block_high_price", True)),
            post_only=bool(d.get("post_only", True)),
        )


@dataclass(slots=True)
class KalshiCredentialState:
    """A tenant's OWN Kalshi credentials (pending -> verified). Never shared."""

    key_id: str = ""
    environment: str = "demo"
    pending: bool = True
    verified: bool = False
    _pem: str = field(default="", repr=False)

    def to_dict(self) -> dict[str, Any]:
        return {
            "key_id": self.key_id,
            "environment": self.environment,
            "pending": self.pending,
            "verified": self.verified,
        }


@dataclass(slots=True)
class TenantProfile:
    """One isolated tenant: identity + Shark config + wager state + Kalshi keys."""

    user_id: int
    username: str
    role: str = ROLE_SHIPMATE_FULL
    tier_profile: str = TIER_KAIDONNO_PARITY
    isolated_namespace: str = ""
    account_key: str = ""
    kalshi: KalshiCredentialState = field(default_factory=KalshiCredentialState)
    shark: SharkEnsembleConfig = field(default_factory=SharkEnsembleConfig.kaidonno_parity)
    wager: AutonomousWagerConfig = field(default_factory=AutonomousWagerConfig.kaidonno_parity)
    created_at: int = 0
    updated_at: int = 0
    # --- isolated order state (never shared across tenants) ---
    open_orders: int = 0
    last_error: str = ""
    # --- paid membership / subscription ---
    #: Epoch seconds when this tenant's paid subscription expires (0 = none set).
    membership_expires_at: int = 0
    #: Which paybot tier the tenant is on (``picks`` / ``full`` / ``lifetime``).
    plan_tier: str = ""
    #: What the tenant paid for the current tier, in whole cents (0 = lifetime/none).
    plan_price_cents: int = 0

    @property
    def status(self) -> str:
        """Current credential/liveness status (KEYS_PENDING / UNVERIFIED / LIVE)."""
        if self.kalshi.verified and self.kalshi.key_id and not self.kalshi.pending:
            return STATUS_LIVE
        if self.kalshi.key_id and not self.kalshi.pending:
            return STATUS_KEYS_UNVERIFIED
        return STATUS_KEYS_PENDING

    @property
    def dry_run(self) -> bool:
        """True while this tenant is NOT live-executing (keys absent/unverified)."""
        return self.status != STATUS_LIVE

    @property
    def membership_days_left(self) -> int:
        """Whole days remaining on this tenant's paid subscription (0 if none/expired)."""
        if not self.membership_expires_at:
            return 0
        remaining = int(self.membership_expires_at) - int(time.time())
        if remaining <= 0:
            return 0
        return (remaining + 86399) // 86400

    @property
    def membership_expired(self) -> bool:
        """True when the tenant has a set expiry AND it has already passed."""
        return bool(self.membership_expires_at) and int(self.membership_expires_at) <= int(time.time())

    def to_dict(self) -> dict[str, Any]:
        return {
            "user_id": self.user_id,
            "username": self.username,
            "role": self.role,
            "tier_profile": self.tier_profile,
            "isolated_namespace": self.isolated_namespace,
            "account_key": self.account_key,
            "kalshi": self.kalshi.to_dict(),
            "shark": self.shark.to_dict(),
            "wager": self.wager.to_dict(),
            "status": self.status,
            "dry_run": self.dry_run,
            "open_orders": self.open_orders,
            "last_error": self.last_error,
            "created_at": self.created_at,
            "updated_at": self.updated_at,
            "membership_expires_at": self.membership_expires_at,
            "membership_days_left": self.membership_days_left,
            "plan_tier": self.plan_tier,
            "plan_price_cents": self.plan_price_cents,
        }


# ---------------------------------------------------------------------------
# Encrypted SQLite vault
# ---------------------------------------------------------------------------

_SCHEMA = (
    """
    CREATE TABLE IF NOT EXISTS tenants (
        telegram_id INTEGER PRIMARY KEY,
        username TEXT NOT NULL,
        role TEXT NOT NULL,
        tier_profile TEXT NOT NULL,
        isolated_namespace TEXT NOT NULL,
        account_key TEXT NOT NULL,
        kalshi_key_id TEXT,
        encrypted_pem TEXT,
        kalshi_env TEXT NOT NULL DEFAULT 'demo',
        keys_pending INTEGER NOT NULL DEFAULT 1,
        keys_verified INTEGER NOT NULL DEFAULT 0,
        auto_exec_armed INTEGER NOT NULL DEFAULT 0,
        max_position_usd REAL NOT NULL DEFAULT 5000.0,
        reserve_floor_pct REAL NOT NULL DEFAULT 0.50,
        block_high_price INTEGER NOT NULL DEFAULT 1,
        post_only INTEGER NOT NULL DEFAULT 1,
        shark_15m INTEGER NOT NULL DEFAULT 0,
        shark_1h INTEGER NOT NULL DEFAULT 0,
        shark_scale_pct INTEGER NOT NULL DEFAULT 25,
        shark_hourly_scale_pct INTEGER NOT NULL DEFAULT 10,
        shark_personality TEXT NOT NULL DEFAULT 'deckhand',
        market_subscriptions TEXT NOT NULL DEFAULT '{}',
        open_orders INTEGER NOT NULL DEFAULT 0,
        last_error TEXT NOT NULL DEFAULT '',
        membership_expires_at INTEGER NOT NULL DEFAULT 0,
        plan_tier TEXT NOT NULL DEFAULT '',
        plan_price_cents INTEGER NOT NULL DEFAULT 0,
        created_at INTEGER NOT NULL,
        updated_at INTEGER NOT NULL
    )
    """,
    "CREATE INDEX IF NOT EXISTS idx_tenants_verified ON tenants(keys_verified)",
)


class TenantVault:
    """Encrypted SQLite store for per-user tenant profiles (``data/tenants.db``).

    Mirrors ``shipmate_vault.ShipmateVault`` conventions: WAL journal, 30s busy
    timeout, a re-entrant lock, and Fernet-encrypted PEM at rest.
    """

    def __init__(self, path: str | Path = TENANT_DB_PATH) -> None:
        self._path = Path(path)
        self._path.parent.mkdir(parents=True, exist_ok=True)
        self._lock = threading.RLock()
        self._conn = sqlite3.connect(str(self._path), check_same_thread=False)
        self._conn.row_factory = sqlite3.Row
        with self._lock:
            self._conn.execute("PRAGMA journal_mode=WAL")
            self._conn.execute("PRAGMA busy_timeout=30000")
            self._conn.execute("PRAGMA synchronous=NORMAL")
            for statement in _SCHEMA:
                self._conn.execute(statement)
            self._migrate()
            self._conn.commit()

    def _migrate(self) -> None:
        """Add additive columns to a pre-existing tenant DB (idempotent)."""
        existing = {
            r[1] for r in self._conn.execute("PRAGMA table_info(tenants)").fetchall()
        }
        additive = {
            "membership_expires_at": "INTEGER NOT NULL DEFAULT 0",
            "plan_tier": "TEXT NOT NULL DEFAULT ''",
            "plan_price_cents": "INTEGER NOT NULL DEFAULT 0",
            "shark_personality": "TEXT NOT NULL DEFAULT 'deckhand'",
        }
        for name, ddl in additive.items():
            if name in existing:
                continue
            try:
                self._conn.execute(f"ALTER TABLE tenants ADD COLUMN {name} {ddl}")
                logger.info("tenant vault: added column %s", name)
            except sqlite3.OperationalError as exc:
                logger.warning("tenant vault: column %s not added: %s", name, exc)

    def _mk_profile(self, row: sqlite3.Row) -> TenantProfile:
        markets_raw = row["market_subscriptions"] or "{}"
        try:
            markets_data = json.loads(markets_raw)
        except (TypeError, ValueError):
            markets_data = {}
        token = row["encrypted_pem"]
        pem = ""
        if token:
            try:
                pem = decrypt_secret(str(token))
            except ValueError as exc:
                logger.warning(
                    "tenant vault: row %s has an undecryptable key (%s); KEYS_PENDING",
                    row["telegram_id"],
                    exc,
                )
                pem = ""
        if markets_data:
            markets = {
                m: SharkMarket.from_dict(m, markets_data.get(m)) for m in SHARK_MARKETS
            }
        else:
            markets = {m: SharkMarket(market=m) for m in SHARK_MARKETS}
        return TenantProfile(
            user_id=int(row["telegram_id"]),
            username=str(row["username"] or ""),
            role=str(row["role"] or ROLE_SHIPMATE_FULL),
            tier_profile=str(row["tier_profile"] or TIER_KAIDONNO_PARITY),
            isolated_namespace=str(row["isolated_namespace"] or ""),
            account_key=str(row["account_key"] or ""),
            kalshi=KalshiCredentialState(
                key_id=str(row["kalshi_key_id"] or ""),
                environment=str(row["kalshi_env"] or "demo"),
                pending=bool(row["keys_pending"]),
                verified=bool(row["keys_verified"]) and bool(pem),
                _pem=pem,
            ),
            shark=SharkEnsembleConfig(
                markets=markets,
                enabled_15m=bool(row["shark_15m"]),
                enabled_1h=bool(row["shark_1h"]),
                scale_pct=int(row["shark_scale_pct"]),
                hourly_scale_pct=int(row["shark_hourly_scale_pct"]),
                personality=str(row["shark_personality"] or "deckhand"),
            ),
            wager=AutonomousWagerConfig(
                armed=bool(row["auto_exec_armed"]),
                max_position_usd=float(row["max_position_usd"]),
                reserve_floor_pct=float(row["reserve_floor_pct"]),
                block_high_price=bool(row["block_high_price"]),
                post_only=bool(row["post_only"]),
            ),
            created_at=int(row["created_at"] or 0),
            updated_at=int(row["updated_at"] or 0),
            open_orders=int(row["open_orders"] or 0),
            last_error=str(row["last_error"] or ""),
            membership_expires_at=int(row["membership_expires_at"] or 0),
            plan_tier=str(row["plan_tier"] or ""),
            plan_price_cents=int(row["plan_price_cents"] or 0),
        )


    def upsert(self, user_id: int, username: str, defaults: dict[str, Any]) -> TenantProfile:
        now = int(time.time())
        uid = int(user_id)
        namespace = _namespace_for(uid)
        account_key = _account_key_for(uid)
        markets_json = json.dumps({m: _market_defaults(m) for m in SHARK_MARKETS})
        with self._lock:
            self._conn.execute(
                """
                INSERT INTO tenants (
                    telegram_id, username, role, tier_profile, isolated_namespace,
                    account_key, keys_pending, keys_verified, auto_exec_armed,
                    max_position_usd, reserve_floor_pct, block_high_price, post_only,
                    shark_15m, shark_1h, shark_scale_pct, shark_hourly_scale_pct,
                    market_subscriptions, created_at, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, 1, 0, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(telegram_id) DO UPDATE SET
                    username=excluded.username, updated_at=excluded.updated_at
                """,
                (
                    uid,
                    str(username)[:64],
                    str(defaults["role"]),
                    str(defaults["tier_profile"]),
                    namespace,
                    account_key,
                    int(bool(defaults["auto_exec_armed"])),
                    float(defaults["max_position_usd"]),
                    float(defaults["reserve_floor_pct"]),
                    int(bool(defaults["block_high_price"])),
                    int(bool(defaults["post_only"])),
                    int(bool(defaults["shark_15m_enabled"])),
                    int(bool(defaults["shark_1h_enabled"])),
                    int(defaults["shark_scale_pct"]),
                    int(defaults["shark_hourly_scale_pct"]),
                    markets_json,
                    now,
                    now,
                ),
            )
            self._conn.commit()
        return self.get(uid) or TenantProfile(user_id=uid, username=str(username))

    def save_credentials(
        self, user_id: int, key_id: str, private_key_pem: str, environment: str
    ) -> TenantProfile | None:
        token = encrypt_secret(private_key_pem)
        now = int(time.time())
        with self._lock:
            cur = self._conn.execute(
                """
                UPDATE tenants SET
                    kalshi_key_id=?, encrypted_pem=?, kalshi_env=?,
                    keys_pending=0, keys_verified=1, updated_at=?
                WHERE telegram_id=?
                """,
                (str(key_id).strip(), token, str(environment or "demo"), now, int(user_id)),
            )
            self._conn.commit()
        if cur.rowcount == 0:
            return None
        return self.get(int(user_id))

    def wipe_credentials(self, user_id: int) -> bool:
        with self._lock:
            cur = self._conn.execute(
                """
                UPDATE tenants SET encrypted_pem=NULL, kalshi_key_id=NULL,
                    keys_pending=1, keys_verified=0, updated_at=?
                WHERE telegram_id=?
                """,
                (int(time.time()), int(user_id)),
            )
            self._conn.commit()
        wiped = cur.rowcount > 0
        if wiped:
            _sync_tree(self.get(int(user_id)))
        return wiped

    def delete(self, user_id: int) -> bool:
        """Permanently remove a tenant row (offboard a discontinued / non-paying user)."""
        with self._lock:
            cur = self._conn.execute(
                "DELETE FROM tenants WHERE telegram_id=?", (int(user_id),)
            )
            self._conn.commit()
        return cur.rowcount > 0

    def set_membership_expiry(self, user_id: int, expires_at: int) -> TenantProfile | None:
        """Set (or clear, with ``0``) the tenant's paid-subscription expiry epoch."""
        with self._lock:
            cur = self._conn.execute(
                "UPDATE tenants SET membership_expires_at=?, updated_at=? WHERE telegram_id=?",
                (int(expires_at), int(time.time()), int(user_id)),
            )
            self._conn.commit()
        if cur.rowcount == 0:
            return None
        return self.get(int(user_id))

    def set_plan(
        self, user_id: int, tier: str, price_cents: int, expires_at: int
    ) -> TenantProfile | None:
        """Set the tenant's paybot tier + price + expiry in ONE atomic update."""
        with self._lock:
            cur = self._conn.execute(
                "UPDATE tenants SET plan_tier=?, plan_price_cents=?, "
                "membership_expires_at=?, updated_at=? WHERE telegram_id=?",
                (str(tier), int(price_cents), int(expires_at), int(time.time()), int(user_id)),
            )
            self._conn.commit()
        if cur.rowcount == 0:
            return None
        return self.get(int(user_id))


    def patch(
        self,
        user_id: int,
        *,
        armed: bool | None = None,
        max_position_usd: float | None = None,
        reserve_floor_pct: float | None = None,
        block_high_price: bool | None = None,
        post_only: bool | None = None,
        shark_15m: bool | None = None,
        shark_1h: bool | None = None,
        shark_scale_pct: int | None = None,
        shark_hourly_scale_pct: int | None = None,
        shark_personality: str | None = None,
        open_orders: int | None = None,
        last_error: str | None = None,
    ) -> TenantProfile | None:
        fields: list[str] = []
        values: list[Any] = []
        bool_columns = {
            "auto_exec_armed",
            "block_high_price",
            "post_only",
            "shark_15m",
            "shark_1h",
        }
        mapping: list[tuple[str, Any]] = [
            ("auto_exec_armed", armed),
            ("max_position_usd", max_position_usd),
            ("reserve_floor_pct", reserve_floor_pct),
            ("block_high_price", block_high_price),
            ("post_only", post_only),
            ("shark_15m", shark_15m),
            ("shark_1h", shark_1h),
            ("shark_scale_pct", shark_scale_pct),
            ("shark_hourly_scale_pct", shark_hourly_scale_pct),
            ("shark_personality", shark_personality),
            ("open_orders", open_orders),
        ]
        for column, value in mapping:
            if value is None:
                continue
            fields.append(f"{column}=?")
            values.append(int(bool(value)) if column in bool_columns else value)
        if last_error is not None:
            fields.append("last_error=?")
            values.append(str(last_error)[:500])
        if not fields:
            return self.get(int(user_id))
        fields.append("updated_at=?")
        values.extend([int(time.time()), int(user_id)])
        with self._lock:
            cur = self._conn.execute(
                f"UPDATE tenants SET {', '.join(fields)} WHERE telegram_id=?",
                values,
            )
            self._conn.commit()
        if cur.rowcount == 0:
            return None
        return self.get(int(user_id))

    def get(self, user_id: int) -> TenantProfile | None:
        with self._lock:
            row = self._conn.execute(
                "SELECT * FROM tenants WHERE telegram_id=?", (int(user_id),)
            ).fetchone()
        return self._mk_profile(row) if row is not None else None

    def list_all(self) -> list[TenantProfile]:
        with self._lock:
            rows = self._conn.execute(
                "SELECT * FROM tenants ORDER BY created_at ASC"
            ).fetchall()
        return [self._mk_profile(r) for r in rows]

    def close(self) -> None:
        with self._lock, contextlib.suppress(Exception):
            self._conn.close()


# ---------------------------------------------------------------------------
# Hot-reload registry
# ---------------------------------------------------------------------------


def _sync_tree(profile: "TenantProfile | None", *, paid_plan_write: bool = False) -> None:
    """Mirror a vault mutation into the unified tenant tree (logs, never raises)."""
    if profile is None:
        return
    from btc_edge.accounts.vault_sync import sync_profile

    sync_profile(profile, paid_plan_write=paid_plan_write)


class TenantRegistry:
    """In-memory, hot-reloadable view of all tenant profiles."""

    def __init__(self, vault: TenantVault | None = None) -> None:
        self._vault = vault or TenantVault()
        self._lock = threading.RLock()
        self._cache: dict[int, TenantProfile] = {}
        self.reload_cache()

    def reload_cache(self) -> dict[int, TenantProfile]:
        try:
            rows = self._vault.list_all()
        except Exception as exc:  # noqa: BLE001 - fail closed
            logger.error("tenant registry: reload failed (%s); keeping cache", exc)
            with self._lock:
                return dict(self._cache)
        pool = {t.user_id: t for t in rows}
        with self._lock:
            self._cache = pool
        return pool

    def get(self, user_id: int) -> TenantProfile | None:
        with self._lock:
            return self._cache.get(int(user_id))

    def all_tenants(self) -> list[TenantProfile]:
        with self._lock:
            return list(self._cache.values())

    def register_shipmate_full(self, user_id: int, username: str) -> TenantProfile:
        profile = self._vault.upsert(int(user_id), username, KAIDONNO_PARITY_DEFAULTS)
        self.reload_cache()
        _sync_tree(profile)
        return profile

    def save_verified_credentials(
        self, user_id: int, key_id: str, private_key_pem: str, environment: str = "demo"
    ) -> TenantProfile | None:
        saved = self._vault.save_credentials(
            int(user_id), key_id, private_key_pem, environment
        )
        self.reload_cache()
        profile = self.get(int(user_id)) if saved is not None else None
        _sync_tree(profile)
        return profile

    def set_flags(self, user_id: int, **flags: Any) -> TenantProfile | None:
        self._vault.patch(int(user_id), **flags)
        self.reload_cache()
        return self.get(int(user_id))

    def remove(self, user_id: int) -> bool:
        """Offboard a tenant: delete their profile row and reload the cache."""
        removed = self._vault.delete(int(user_id))
        self.reload_cache()
        if removed:
            from btc_edge.accounts.vault_sync import revoke_user

            revoke_user(int(user_id), reason="offboarded from tenant vault")
        return removed

    def set_membership_expiry(self, user_id: int, expires_at: int) -> TenantProfile | None:
        """Set the tenant's paid-subscription expiry (epoch seconds)."""
        self._vault.set_membership_expiry(int(user_id), int(expires_at))
        self.reload_cache()
        profile = self.get(int(user_id))
        _sync_tree(profile)
        return profile

    def set_plan(
        self, user_id: int, tier: str, price_cents: int, expires_at: int
    ) -> TenantProfile | None:
        """Set the tenant's paybot tier + price + expiry, then reload the cache."""
        self._vault.set_plan(int(user_id), str(tier), int(price_cents), int(expires_at))
        self.reload_cache()
        profile = self.get(int(user_id))
        _sync_tree(profile, paid_plan_write=True)
        return profile

    def close(self) -> None:
        with contextlib.suppress(Exception):
            self._vault.close()


_registry: TenantRegistry | None = None
_registry_lock = threading.Lock()


def get_tenant_registry() -> TenantRegistry:
    global _registry
    if _registry is None:
        with _registry_lock:
            if _registry is None:
                _registry = TenantRegistry()
    return _registry


def reset_tenant_registry() -> None:
    global _registry
    with _registry_lock:
        if _registry is not None:
            with contextlib.suppress(Exception):
                _registry.close()
        _registry = None


def is_shipmate_full_user(user_id: Any) -> bool:
    """True when ``user_id`` is a registered full-tier tenant (numeric-id auth)."""
    uid = _to_int(user_id)
    if uid is None or uid == ADMIN_USER_ID:
        return False
    try:
        profile = get_tenant_registry().get(uid)
    except Exception:  # noqa: BLE001 - a broken vault yields no tenant
        return False
    return profile is not None and profile.role == ROLE_SHIPMATE_FULL


def register_shipmate_full(user_id: int, username: str) -> TenantProfile:
    """Onboard (or refresh) a full-tier tenant with Kaidonno-parity defaults."""
    return get_tenant_registry().register_shipmate_full(int(user_id), str(username))


def onboard_skubycx() -> TenantProfile:
    """Provision the new user ``@skubycx`` (6141174343) at Kaidonno parity."""
    return register_shipmate_full(SKUBCYCX_USER_ID, SKUBCYCX_USERNAME)


def onboard_tenant(user_id: int, username: str) -> TenantProfile:
    """Generic alias: provision ANY full-tier tenant at Kaidonno parity."""
    return register_shipmate_full(int(user_id), str(username))


def remove_tenant(user_id: Any) -> bool:
    """Offboard a full-tier tenant: delete their profile and reload the registry.

    Used by the operator to remove a user who discontinues service or fails to pay.
    Returns ``True`` when a row was actually deleted.
    """
    return get_tenant_registry().remove(int(user_id))


def set_tenant_shark_personality(user_id: Any, personality: Any) -> TenantProfile | None:
    """Set a tenant's 🦈 Shark personality (the "aggressive meter") to ``personality``.

    Accepts a key, name or emoji and normalizes it via ``normalize_key`` so a bad
    value fails soft to ``deckhand``.
    """
    from btc_edge.kings_picks.shark_personalities import normalize_key

    return get_tenant_registry().set_flags(int(user_id), shark_personality=normalize_key(personality))


def cycle_tenant_shark_personality(user_id: Any) -> TenantProfile | None:
    """Cycle a tenant's 🦈 Shark personality to the next-more-aggressive one."""
    from btc_edge.kings_picks.shark_personalities import next_personality

    profile = get_tenant_registry().get(int(user_id))
    if profile is None:
        return None
    return get_tenant_registry().set_flags(
        int(user_id), shark_personality=next_personality(profile.shark.personality)
    )


# ---------------------------------------------------------------------------
# Membership / subscription tracking
# ---------------------------------------------------------------------------

#: Subscription length granted on approval (seconds). 30 days.
SUBSCRIPTION_PERIOD_SEC: int = 30 * 86400
#: Alert threshold — alert admin + tenant once days-remaining drops to this.
SUBSCRIPTION_ALERT_DAYS: int = 3

# --- Trials (short, editable access windows) ---------------------------------
#: The inclusive day-range for a standard trial grant. The operator can still
#: pass any positive day count for a custom-length trial (e.g. a 10-day trial for
#: a VIP invite), so these are just the fast-click defaults.
TRIAL_MIN_DAYS: int = 2
TRIAL_MAX_DAYS: int = 7
TRIAL_DEFAULT_DAYS: int = 3
#: A trial grants FULL access (so a prospect can test everything), not just picks.
TRIAL_TIER: str = PLAN_TIER_FULL


def set_membership_expiry(user_id: Any, expires_at: int) -> TenantProfile | None:
    """Set a tenant's paid-subscription expiry (epoch seconds)."""
    return get_tenant_registry().set_membership_expiry(int(user_id), int(expires_at))


def grant_subscription(user_id: Any, *, days: int = 30) -> TenantProfile | None:
    """Grant a fresh ``days``-day subscription starting now (the approval action)."""
    expires = int(time.time()) + int(days) * 86400
    return set_membership_expiry(user_id, expires)


#: Far-future epoch (2100-01-01) for the lifetime tier (never expires).
LIFETIME_EXPIRY_EPOCH: int = 4102444800


def grant_plan(
    user_id: Any, *, tier: str = PLAN_TIER_FULL, price_cents: int | None = None
) -> TenantProfile | None:
    """Grant a paybot tier (``picks`` / ``full`` / ``lifetime``) with its price.

    ``picks`` and ``full`` grant a rolling 30-day subscription; ``lifetime`` grants
    a far-future expiry. ``price_cents`` defaults to the tier's canonical price.
    """
    t = str(tier or "").strip().lower()
    if t not in PLAN_TIERS:
        t = PLAN_TIER_FULL
    if price_cents is None:
        price_cents = PLAN_TIER_PRICE_CENTS[t]
    if t == PLAN_TIER_LIFETIME:
        expires = LIFETIME_EXPIRY_EPOCH
    else:
        expires = int(time.time()) + 30 * 86400
    return get_tenant_registry().set_plan(int(user_id), t, int(price_cents), expires)


def grant_trial(user_id: Any, *, days: int | None = None) -> TenantProfile | None:
    """Grant a FULL-access trial for ``days`` (defaults to ``TRIAL_DEFAULT_DAYS``).

    Clamps a blank value to the default and never lets a trial go below 1 day. The
    operator can pass ANY positive day count (2–7 is the standard window, but a VIP
    invite can run longer) — see :func:`grant_custom` for arbitrary tiers/lengths.
    """
    n = int(days) if days is not None else TRIAL_DEFAULT_DAYS
    n = max(1, n)
    expires = int(time.time()) + n * 86400
    return get_tenant_registry().set_plan(
        int(user_id), TRIAL_TIER, PLAN_TIER_PRICE_CENTS[TRIAL_TIER], expires
    )


def grant_custom(
    user_id: Any, *, tier: str = PLAN_TIER_FULL, days: int | None = None
) -> TenantProfile | None:
    """Grant ``tier`` for a custom ``days``-day window (or the tier's normal length).

    Unlike :func:`grant_plan` (fixed 30-day / lifetime), this lets the operator set
    an arbitrary membership length for a custom invite — e.g. 14 days of ``full``
    access, or 90 days of ``picks``. ``days=None`` falls back to the tier's canonical
    length (30 days for picks/full, lifetime for lifetime).
    """
    t = str(tier or "").strip().lower()
    if t not in PLAN_TIERS:
        t = PLAN_TIER_FULL
    if t == PLAN_TIER_LIFETIME:
        expires = LIFETIME_EXPIRY_EPOCH
    elif days is not None and int(days) > 0:
        expires = int(time.time()) + int(days) * 86400
    else:
        expires = int(time.time()) + 30 * 86400
    return get_tenant_registry().set_plan(int(user_id), t, PLAN_TIER_PRICE_CENTS[t], expires)


def membership_days_left(user_id: Any) -> int:
    """Whole days remaining on a tenant's subscription (0 = none/expired)."""
    profile = get_tenant_registry().get(_to_int(user_id) or -1)
    if profile is None:
        return 0
    return profile.membership_days_left


def is_membership_active(user_id: Any) -> bool:
    """True when the tenant has an unexpired subscription."""
    profile = get_tenant_registry().get(_to_int(user_id) or -1)
    return profile is not None and not profile.membership_expired and profile.membership_expires_at > 0


def list_expiring_tenants(threshold_days: int = SUBSCRIPTION_ALERT_DAYS) -> list[TenantProfile]:
    """Tenants whose subscription is within ``threshold_days`` of expiry (or expired).

    Only tenants with a SET expiry are considered (``membership_expires_at > 0``).
    """
    now = int(time.time())
    threshold_sec = int(threshold_days) * 86400
    out: list[TenantProfile] = []
    for profile in get_tenant_registry().all_tenants():
        if profile.membership_expires_at <= 0:
            continue
        remaining = profile.membership_expires_at - now
        if remaining <= threshold_sec:
            out.append(profile)
    return out


def subscription_alert_text(profile: TenantProfile) -> tuple[str, str]:
    """``(admin_text, user_text)`` alert lines for a tenant's expiring subscription.

    ``admin_text`` is reported to the ADMIN DM only (the operator sees every paid
    user approaching renewal). ``user_text`` is the tenant's own reminder.
    """
    handle = f"@{profile.username}" if profile.username else f"user_{profile.user_id}"
    if profile.membership_expired:
        admin_text = (
            f"⏳ SUBSCRIPTION EXPIRED — {handle} ({profile.user_id}) is past due. "
            "Follow up for renewal."
        )
        user_text = (
            "⏳ Yer THE BLACK PEARL access has EXPIRED! 🏴‍☠️\n\n"
            "Keep the autonomous whale calls + auto-wagering flowing — send /join "
            "to see the membership tiers and sign back up in one tap."
        )
    else:
        days = profile.membership_days_left
        admin_text = (
            f"⏳ SUBSCRIPTION RENEWAL — {handle} ({profile.user_id}) has {days} "
            f"day{'s' if days != 1 else ''} left."
        )
        user_text = (
            f"⏳ Heads up {handle}: yer THE BLACK PEARL access expires in "
            f"{days} day{'s' if days != 1 else ''}.\n\n"
            "Renew before it lapses so you don't miss a single call — send /join "
            "to pick yer tier. 🏴‍☠️"
        )
    return admin_text, user_text


# ---------------------------------------------------------------------------
# Credential resolution (strict, no fallback)
# ---------------------------------------------------------------------------


def resolve_kalshi_credentials(user_id: Any) -> tuple[str, str] | None:
    """Return ``(key_id, private_key_pem)`` for THIS tenant ONLY, or ``None``.

    This is the cross-wallet-bleed guard: if ``user_id`` has no own credentials,
    it returns ``None`` — never the admin's, partner's, shipmate's, kaidonno's or
    another tenant's keys.
    """
    profile = get_tenant_registry().get(_to_int(user_id) or -1)
    if profile is None:
        return None
    if not profile.kalshi.key_id or not profile.kalshi._pem or not profile.kalshi.verified:
        return None
    return profile.kalshi.key_id, profile.kalshi._pem


def kalshi_status(user_id: Any) -> str:
    profile = get_tenant_registry().get(_to_int(user_id) or -1)
    if profile is None:
        return STATUS_KEYS_PENDING
    return profile.status


def is_live_ready(user_id: Any) -> bool:
    return resolve_kalshi_credentials(user_id) is not None


# ---------------------------------------------------------------------------
# Policy guards
# ---------------------------------------------------------------------------


def price_guard_ok(price_cents: Any, *, block_high_price: bool = True) -> tuple[bool, str]:
    """Reject the 70-90c band where taker fees erode EV.

    Returns ``(allowed, reason)``. Accepts both cent and dollar-fraction inputs:
    ``0.75`` -> 75c, ``75`` -> 75c. When ``block_high_price`` is True, any
    contract in ``[70, 90]`` cents is refused.
    """
    try:
        raw = float(price_cents)
    except (TypeError, ValueError):
        return False, "invalid_price"
    if 0.0 < raw < 10.0:
        cents = int(round(raw * 100))
    else:
        cents = int(round(raw))
    if not block_high_price:
        return True, ""
    if HIGH_PRICE_BLOCK_MIN_CENTS <= cents <= HIGH_PRICE_BLOCK_MAX_CENTS:
        return False, "high_price_fee_erosion"
    return True, ""


def reserve_check_ok(
    equity_usd: Any, cash_usd: Any, reserve_floor_pct: Any
) -> tuple[bool, str]:
    """Verify the 35-60% cash-reserve policy is maintained before a wager.

    ``cash_usd`` must remain >= ``reserve_floor_pct * equity_usd`` after the
    wager; ``reserve_floor_pct`` must be within ``[0.35, 0.60]``.
    """
    try:
        equity = float(equity_usd)
        cash = float(cash_usd)
        pct = float(reserve_floor_pct)
    except (TypeError, ValueError):
        return False, "invalid_reserve_inputs"
    if not (MIN_RESERVE_PCT <= pct <= MAX_RESERVE_PCT):
        return False, "reserve_out_of_policy"
    if equity <= 0:
        return False, "no_equity"
    if cash < equity * pct:
        return False, "reserve_floor_breached"
    return True, ""


def clamp_reserve_pct(pct: Any) -> float:
    try:
        value = float(pct)
    except (TypeError, ValueError):
        return DEFAULT_RESERVE_PCT
    return max(MIN_RESERVE_PCT, min(MAX_RESERVE_PCT, value))


# ---------------------------------------------------------------------------
# Autonomous execution authorization
# ---------------------------------------------------------------------------


def authorize_live_order(
    user_id: Any,
    *,
    price_cents: Any,
    equity_usd: Any,
    cash_usd: Any,
) -> dict[str, Any]:
    """Authorize (or refuse) an autonomous live order for a tenant.

    Fails closed in this exact order:
    1. tenant must exist and be a full-tier tenant;
    2. tenant's OWN Kalshi keys must be present + verified (else DRY_RUN);
    3. auto-exec must be armed;
    4. the 70-90c price guard must pass;
    5. the 35-60% reserve floor must hold.
    """
    profile = get_tenant_registry().get(_to_int(user_id) or -1)
    if profile is None:
        return {"status": "error", "reason": "unknown_tenant"}
    if profile.role != ROLE_SHIPMATE_FULL:
        return {"status": "error", "reason": "not_shipmate_full"}
    if profile.status != STATUS_LIVE:
        return {
            "status": "dry_run",
            "reason": profile.status.lower(),
            "account_key": profile.account_key,
        }
    if not profile.wager.armed:
        return {
            "status": "disabled",
            "reason": "auto_exec_disarmed",
            "account_key": profile.account_key,
        }
    allowed, reason = price_guard_ok(
        price_cents, block_high_price=profile.wager.block_high_price
    )
    if not allowed:
        return {"status": "blocked", "reason": reason, "account_key": profile.account_key}
    ok, rreason = reserve_check_ok(equity_usd, cash_usd, profile.wager.reserve_floor_pct)
    if not ok:
        return {"status": "blocked", "reason": rreason, "account_key": profile.account_key}
    return {
        "status": "authorized",
        "account_key": profile.account_key,
        "post_only": profile.wager.post_only,
        "max_position_usd": profile.wager.max_position_usd,
    }


# ---------------------------------------------------------------------------
# Outbound routing (personal alerts)
# ---------------------------------------------------------------------------


def route_personal_alert(user_id: Any, text: str) -> str:
    """Route a personal alert/confirmation to ``user_id``'s own DM.

    Uses :func:`guard_outbound_chat` so any non-whale text aimed at the protected
    group is rerouted to THIS user's numeric DM (never the group and never another
    operator's wallet). Personal alerts therefore never leak private execution
    details into the shared whale channel.
    """
    target = str(_to_int(user_id) or int(user_id))
    guarded = guard_outbound_chat(DEFAULT_GROUP_CHAT_ID, text, admin_id=target)
    if str(guarded) == str(DEFAULT_GROUP_CHAT_ID):
        # Whale-scope text would stay in the group; a *personal* alert is always
        # kept personal unless it is an official broadcast.
        return target
    return str(guarded)


__all__ = [
    "ADMIN_USER_ID",
    "AutonomousWagerConfig",
    "DEFAULT_RESERVE_PCT",
    "HIGH_PRICE_BLOCK_MAX_CENTS",
    "HIGH_PRICE_BLOCK_MIN_CENTS",
    "KAIDONNO_PARITY_DEFAULTS",
    "KalshiCredentialState",
    "LIFETIME_EXPIRY_EPOCH",
    "L1LMANSS_RESTRICTED_DEFAULTS",
    "MAX_RESERVE_PCT",
    "MIN_RESERVE_PCT",
    "PLAN_TIER_FULL",
    "PLAN_TIER_LABELS",
    "PLAN_TIER_LIFETIME",
    "PLAN_TIER_PICKS",
    "PLAN_TIER_PRICE_CENTS",
    "PLAN_TIERS",
    "ROLE_SHIPMATE_FULL",
    "SHARK_MARKETS",
    "SKUBCYCX_USER_ID",
    "SKUBCYCX_USERNAME",
    "STATUS_KEYS_PENDING",
    "STATUS_KEYS_UNVERIFIED",
    "STATUS_LIVE",
    "SUBSCRIPTION_ALERT_DAYS",
    "SUBSCRIPTION_PERIOD_SEC",
    "SharkEnsembleConfig",
    "SharkMarket",
    "TENANT_DB_PATH",
    "TIER_KAIDONNO_PARITY",
    "TIER_L1LMANSS_RESTRICTED",
    "TenantProfile",
    "TenantRegistry",
    "TenantVault",
    "authorize_live_order",
    "clamp_reserve_pct",
    "get_tenant_registry",
    "grant_plan",
    "grant_subscription",
    "is_live_ready",
    "is_membership_active",
    "is_shipmate_full_user",
    "kalshi_status",
    "list_expiring_tenants",
    "membership_days_left",
    "onboard_skubycx",
    "onboard_tenant",
    "price_guard_ok",
    "register_shipmate_full",
    "reset_tenant_registry",
    "reserve_check_ok",
    "resolve_kalshi_credentials",
    "route_personal_alert",
    "set_membership_expiry",
    "subscription_alert_text",
]
