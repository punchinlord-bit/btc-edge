"""Per-account wallet personalization + whale live-scoring ledger (SQLite WAL).

Two tables live in ``data/wallet_configs.db`` (WAL journalled so the Telegram bot
process and the engine process can read/write concurrently without blocking):

``wallet_configs``
    One row per Kalshi account (``ADMIN`` / ``PARTNER``). Holds the operator's
    personalization knobs — bot on/off, the locked reserve percentage, the tier
    allocations and the base unit — plus ``high_water_bankroll_cents`` which
    powers *floor locking* (the locked reserve never shrinks back below the
    reserve implied by the account's all-time peak balance).

``whale_score_ledger``
    One row per (whale call, account). Written ``OPEN`` when the dual executor
    submits the order and flipped to ``WON`` / ``LOST`` when the contract
    settles, so the group scorecard always reflects real fills for BOTH wallets.

All bankroll math lives in :meth:`WalletConfigStore.compute_sizing` so the bot
menus, the dual executor and the partner executor all size identically.
"""

from __future__ import annotations

import json
import logging
import math
import os
import sqlite3
import threading
import time
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Any

logger = logging.getLogger(__name__)

DEFAULT_WALLET_DB_PATH = "data/wallet_configs.db"

# --- account keys -----------------------------------------------------------
ADMIN_ACCOUNT_KEY = "ADMIN"
PARTNER_ACCOUNT_KEY = "PARTNER"
#: Tier-3 third execution wallet (@l1lmanss). First-class account key so it gets
#: its own seeded row, locked-bankroll sizing, ledger rows and scorecard — exactly
#: like ADMIN and PARTNER.
SHIPMATE_ACCOUNT_KEY = "SHIPMATE"
#: Fourth execution wallet (@kaidonno). First-class account key so it gets its
#: own seeded row, locked-bankroll sizing, ledger rows and scorecard — exactly
#: like ADMIN, PARTNER and SHIPMATE.
KAIDONNO_ACCOUNT_KEY = "KAIDONNO"
ACCOUNT_KEYS: tuple[str, ...] = (
    ADMIN_ACCOUNT_KEY,
    PARTNER_ACCOUNT_KEY,
    SHIPMATE_ACCOUNT_KEY,
    KAIDONNO_ACCOUNT_KEY,
)

# --- Per-account ASSET TOGGLES + RISK GUARDRAILS ---------------------------
# Each authorized account independently chooses which assets its Shark Bot
# trades and which execution guardrails are enforced. Defaults preserve the
# pre-hardening behaviour: BTC/ETH/SOL on, XRP/GOLD off, maker-first (taker
# fallback allowed), no strict band, no late-window guard.
ASSET_TICKERS: dict[str, str] = {
    "BTC": "KXBTC15M",
    "ETH": "KXETH15M",
    "SOL": "KXSOL15M",
    "XRP": "KXXRP15M",
    "GOLD": "KXGOLD15M",
}
TRADABLE_ASSETS: tuple[str, ...] = ("BTC", "ETH", "SOL", "XRP", "GOLD")
#: Reserve-floor cycle offered in the Telegram menu (35% -> 45% -> 60%).
RESERVE_CHOICES: tuple[float, ...] = (0.35, 0.45, 0.60)
#: Cash-reserve policy band (the per-account ``reserve_pct`` toggle).
MIN_RESERVE_PCT: float = 0.35
MAX_RESERVE_PCT: float = 0.60
DEFAULT_RESERVE_PCT: float = 0.40
#: 70c-90c "trap band" where taker fees erode EV (blocked when strict_price_band).
HIGH_PRICE_BAND_MIN_CENTS: int = 70
HIGH_PRICE_BAND_MAX_CENTS: int = 90
#: Late-window guard defaults (enforced when ``late_window_guard`` is True).
LATE_WINDOW_SEC: float = 90.0
LATE_MIN_PROB: float = 0.65


def _asset_column(asset: Any) -> str:
    """Map an asset token (``BTC``) to its ``trade_*`` column name."""
    mapping = {
        "BTC": "trade_btc",
        "ETH": "trade_eth",
        "SOL": "trade_sol",
        "XRP": "trade_xrp",
        "GOLD": "trade_gold",
    }
    return mapping.get(str(asset or "").strip().upper(), "")

# --- 🦈 SHARK BOT (internal algo engine) ------------------------------------
# The Shark Bot is our OWN automated engine (15-minute regular lane plus an
# INDEPENDENT 1-hour lane). It is deliberately separate from the 🐋 Whale Watch
# lane: Whale Watch follows the incoming whale feed, the Shark Bot trades our
# own signals. Every switch defaults to OFF so a fresh deploy (and an upgraded
# production DB) never starts auto-firing our own engine without an explicit
# operator tap from the Telegram panel or ``/shark on``.
SHARK_BOT_DEFAULT_ENABLED = 0          # master ON/OFF for the 15m Shark engine
SHARK_HOURLY_DEFAULT_ENABLED = 0       # independent ON/OFF for Shark 1H contracts
DEFAULT_SHARK_SCALE_PCT = 25           # allocation/scaling percentage when active
MIN_SHARK_SCALE_PCT = 0
MAX_SHARK_SCALE_PCT = 100
# The four one-tap scaling steps offered in the Telegram panels.
SHARK_SCALE_CHOICES: tuple[int, ...] = (10, 25, 50, 100)
# 🦈 SHARK 1H SUB-SCALE — the TRIAL dial for the 1-hour lane ONLY.
# The 1H lane is brand new and still in trial, so it gets its OWN percentage
# sub-control, separate from the 15m ``shark_scale_pct``. The operator starts
# tiny (5% of the 1H base stake) and steps up as the model earns trust. Unlike
# the 15m lane this value MULTIPLIES the 1H order notional directly, so each step
# is a real, visible change in position size (5% -> $0.05/order ... 100% -> full).
DEFAULT_SHARK_HOURLY_SCALE_PCT = 10
SHARK_HOURLY_SCALE_CHOICES: tuple[int, ...] = (5, 10, 25, 50, 100)
# Micro-stake cap for 1H training: while the Shark 1H lane is armed but the
# operator has NOT granted a full 100% scale, every 1H order is additionally
# clamped to this small dollar ceiling so an uncalibrated lane cannot drain the
# bankroll while it trains.
SHARK_HOURLY_MICRO_STAKE_USD = 0.50

# Per-account seed defaults. ``data/wallet_configs.db`` is created and seeded on
# engine startup so production is NEVER missing the database and never runs the
# locked math against an unintended 0% reserve.
#
# ADMIN  : fully deployed whale follower — no locked vault, full Standard band.
# PARTNER: conservative — 40% of equity fenced off in the vault, half-size bands.
ACCOUNT_DEFAULTS: dict[str, dict[str, Any]] = {
    ADMIN_ACCOUNT_KEY: {
        "bot_enabled": 1,
        "locked_reserve_pct": 0.0,
        "standard_alloc_pct": 1.0,
        "experimental_alloc_pct": 1.0,
        "longshot_alloc_pct": 0.15,
        # 100% REBUILD MODE: the ADMIN whale wallet compounds its FULL available
        # cash into each Regular 50-60c Whale Call. PARTNER stays at the
        # conservative 10% unit below.
        "base_unit_pct": 1.0,
        # 🕒 WHALE 1H CALLS: OFF by default. The whale lane only snipes
        # 15-minute ``KXBTC15M`` calls unless the operator explicitly arms the
        # hourly lane from the Telegram control panel or ``/whale_1h on``.
        "whale_hourly_enabled": 0,
        # 🦈 SHARK BOT — our own algo engine. OFF on seed for BOTH wallets so a
        # fresh deploy never starts firing without an explicit operator tap.
        "shark_bot_enabled": SHARK_BOT_DEFAULT_ENABLED,
        "shark_hourly_enabled": SHARK_HOURLY_DEFAULT_ENABLED,
        "shark_scale_pct": DEFAULT_SHARK_SCALE_PCT,
        "shark_hourly_scale_pct": DEFAULT_SHARK_HOURLY_SCALE_PCT,
    },
    PARTNER_ACCOUNT_KEY: {
        "bot_enabled": 0,
        "locked_reserve_pct": 0.40,
        "standard_alloc_pct": 0.50,
        "experimental_alloc_pct": 0.25,
        "longshot_alloc_pct": 0.15,
        "base_unit_pct": 0.10,
        "whale_hourly_enabled": 0,
        "shark_bot_enabled": SHARK_BOT_DEFAULT_ENABLED,
        "shark_hourly_enabled": SHARK_HOURLY_DEFAULT_ENABLED,
        "shark_scale_pct": DEFAULT_SHARK_SCALE_PCT,
        "shark_hourly_scale_pct": DEFAULT_SHARK_HOURLY_SCALE_PCT,
    },
    # SHIPMATE seeds IDENTICAL to PARTNER (conservative: 40% vault floor,
    # half-size bands, 10% base unit). A fresh deploy therefore treats the third
    # wallet exactly like the second unless the operator dials it independently.
    SHIPMATE_ACCOUNT_KEY: {
        "bot_enabled": 1,
        "locked_reserve_pct": 0.40,
        "standard_alloc_pct": 0.50,
        "experimental_alloc_pct": 0.25,
        "longshot_alloc_pct": 0.15,
        "base_unit_pct": 0.10,
        "whale_hourly_enabled": 0,
        "shark_bot_enabled": SHARK_BOT_DEFAULT_ENABLED,
        "shark_hourly_enabled": SHARK_HOURLY_DEFAULT_ENABLED,
        "shark_scale_pct": DEFAULT_SHARK_SCALE_PCT,
        "shark_hourly_scale_pct": DEFAULT_SHARK_HOURLY_SCALE_PCT,
    },
    # KAIDONNO seeds IDENTICAL to PARTNER/SHIPMATE (conservative: 40% vault
    # floor, half-size bands, 10% base unit) so the fourth wallet is treated
    # exactly like the second/third unless the operator dials it independently.
    KAIDONNO_ACCOUNT_KEY: {
        "bot_enabled": 1,
        "locked_reserve_pct": 0.40,
        "standard_alloc_pct": 0.50,
        "experimental_alloc_pct": 0.25,
        "longshot_alloc_pct": 0.15,
        "base_unit_pct": 0.10,
        "whale_hourly_enabled": 0,
        "shark_bot_enabled": SHARK_BOT_DEFAULT_ENABLED,
        "shark_hourly_enabled": SHARK_HOURLY_DEFAULT_ENABLED,
        "shark_scale_pct": DEFAULT_SHARK_SCALE_PCT,
        "shark_hourly_scale_pct": DEFAULT_SHARK_HOURLY_SCALE_PCT,
    },
}

# --- whale call tiers -------------------------------------------------------
TIER_STANDARD = "STANDARD"
TIER_BOMB = "BOMB"
TIER_EXPERIMENTAL = "EXPERIMENTAL"
# The longshot tier is price-derived (15c-35c), not tag-derived: ANY call in that
# band is a longshot regardless of how the whale labelled it.
TIER_LONGSHOT = "LONGSHOT"
TIER_ORDER: tuple[str, ...] = (TIER_STANDARD, TIER_BOMB, TIER_EXPERIMENTAL, TIER_LONGSHOT)
# Normal and Bomb calls both draw on the "standard" allocation band; only
# Experimental calls use the smaller experimental band.
STANDARD_TIERS: frozenset[str] = frozenset({TIER_STANDARD, TIER_BOMB})

# Longshot price band in cents -- 15c through 35c inclusive.
LONGSHOT_MIN_PRICE_CENTS = 15
LONGSHOT_MAX_PRICE_CENTS = 35
# Hard-capped 15% allocation for the longshot tier on BOTH wallets.
DEFAULT_LONGSHOT_ALLOC_PCT = 0.15

#: 🕒 WHALE 1H LANE SCALING — a SEPARATE per-wallet allocation for HOURLY Whale
#: Calls, deliberately BELOW the 15m ``standard_alloc_pct`` (50%).
#:
#: WHY IT EXISTS: the whale regularly posts 2-3 hourly calls back to back, often
#: with a 15m call at the same time. Sizing every hourly call on the 15m tier band
#: compounded the SAME 50% across three hourly contracts PLUS the 15m one, which
#: is how one whale session could commit the entire tradable band at once. Hourly
#: contracts are also held ~4x longer, so that exposure stays live far longer.
#:
#: The value is an OVERRIDE for STANDARD/BOMB/EXPERIMENTAL hourly calls and a
#: CEILING for an hourly LONGSHOT (whose own 15% band is already lower). ``0``
#: disables the override so the hourly lane falls back to the 15m tier band.
DEFAULT_WHALE_1H_ALLOC_PCT = 0.30
WHALE_1H_ALLOC_CHOICES: tuple[int, ...] = (10, 20, 30, 40, 50)

# --- settlement states ------------------------------------------------------
STATUS_OPEN = "OPEN"
STATUS_WON = "WON"
STATUS_LOST = "LOST"
#: A stale OPEN row quarantined out of active grading — it settled long ago (or
#: its contract expired) and must never re-trigger a settlement alert on restart.
STATUS_QUARANTINED = "QUARANTINED"

# --- personalization guard rails -------------------------------------------
MIN_LOCKED_RESERVE_PCT = 0.0
MAX_LOCKED_RESERVE_PCT = 0.95
MIN_ALLOC_PCT = 0.05
MAX_ALLOC_PCT = 1.0
MIN_BASE_UNIT_PCT = 0.01
# 1.00 = "100% REBUILD MODE": the base unit may consume the entire tradable
# band in one whale call. It was previously capped at 0.50, which silently
# clamped an operator's 100% request back down to 50% and — combined with the
# 10% seed default — rounded a 50c call on a $2.64 bankroll down to ZERO
# contracts. The locked vault floor is still subtracted BEFORE this multiplier,
# so 100% always means "100% of the cash above the reserve", never "100% of
# equity" and never "more than the account actually holds".
MAX_BASE_UNIT_PCT = 1.00

# --- high-water-mark (HWM) confirmation gate ---------------------------------
# A single transient balance spike (e.g. a degraded /portfolio/balance read) must
# NEVER pin the all-time peak — the peak drives the locked-reserve floor, so a
# spiked peak over-locks the wallet and shrinks every wager. ``record_high_water``
# therefore requires ``HWM_CONFIRM_READS`` consecutive reads above the stored peak,
# each separated by at least ``HWM_CONFIRM_MIN_INTERVAL_SEC``, before persisting,
# and it persists the LOWEST of the confirmed reads (never the spike). Both are
# overridable via env with safe defaults.
def _hwm_confirm_reads() -> int:
    raw = os.getenv("HWM_CONFIRM_READS", "3").strip()
    try:
        return max(1, int(raw))
    except (TypeError, ValueError):
        return 3


def _hwm_confirm_interval_sec() -> float:
    raw = os.getenv("HWM_CONFIRM_MIN_INTERVAL_SEC", "5.0").strip()
    try:
        return max(0.0, float(raw))
    except (TypeError, ValueError):
        return 5.0


HWM_CONFIRM_READS = _hwm_confirm_reads()
HWM_CONFIRM_MIN_INTERVAL_SEC = _hwm_confirm_interval_sec()

_SCHEMA = (
    """
    CREATE TABLE IF NOT EXISTS wallet_configs (
        account_key TEXT PRIMARY KEY,
        telegram_user_id INTEGER UNIQUE,
        telegram_username TEXT,
        bot_enabled INTEGER NOT NULL DEFAULT 1,
        locked_reserve_pct REAL NOT NULL DEFAULT 0.0,
        standard_alloc_pct REAL NOT NULL DEFAULT 0.50,
        experimental_alloc_pct REAL NOT NULL DEFAULT 0.25,
        longshot_alloc_pct REAL NOT NULL DEFAULT 0.15,
        base_unit_pct REAL NOT NULL DEFAULT 0.10,
        whale_1h_alloc_pct REAL NOT NULL DEFAULT 0.30,
        whale_hourly_enabled INTEGER NOT NULL DEFAULT 0,
        shark_bot_enabled INTEGER NOT NULL DEFAULT 0,
        shark_hourly_enabled INTEGER NOT NULL DEFAULT 0,
        shark_scale_pct INTEGER NOT NULL DEFAULT 25,
        shark_hourly_scale_pct INTEGER NOT NULL DEFAULT 10,
        shark_personality TEXT NOT NULL DEFAULT 'deckhand',
        trade_btc INTEGER NOT NULL DEFAULT 1,
        trade_eth INTEGER NOT NULL DEFAULT 1,
        trade_sol INTEGER NOT NULL DEFAULT 1,
        trade_xrp INTEGER NOT NULL DEFAULT 0,
        trade_gold INTEGER NOT NULL DEFAULT 0,
        maker_only_mode INTEGER NOT NULL DEFAULT 0,
        strict_price_band INTEGER NOT NULL DEFAULT 0,
        late_window_guard INTEGER NOT NULL DEFAULT 0,
        kraken_enabled INTEGER NOT NULL DEFAULT 0,
        kraken_wager_floor_usd REAL NOT NULL DEFAULT 150.0,
        kraken_wager_ceiling_usd REAL NOT NULL DEFAULT 500.0,
        kraken_alloc_pct REAL NOT NULL DEFAULT 0.10,
        kraken_hourly_outside_wallet INTEGER NOT NULL DEFAULT 0,
        high_water_bankroll_cents INTEGER NOT NULL DEFAULT 0,
        updated_at TEXT NOT NULL
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS whale_score_ledger (
        call_id TEXT NOT NULL,
        account_key TEXT NOT NULL,
        ticker TEXT NOT NULL,
        tier TEXT NOT NULL,
        contracts INTEGER NOT NULL,
        entry_price_cents INTEGER NOT NULL,
        settlement_status TEXT NOT NULL,
        net_pnl_cents INTEGER NOT NULL DEFAULT 0,
        settled_at TEXT,
        opened_at REAL,
        flip_meta TEXT,
        PRIMARY KEY (call_id, account_key)
    )
    """,
    "CREATE INDEX IF NOT EXISTS idx_whale_score_account "
    "ON whale_score_ledger(account_key, settlement_status)",
)


def _utcnow_iso() -> str:
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())


def _clamp(value: float, low: float, high: float) -> float:
    return max(low, min(high, float(value)))


def _coerce_pct_fraction(value: Any, default: float = 0.0) -> float:
    """Normalise ``30`` / ``"30%"`` / ``0.30`` to a 0..1 FRACTION.

    The whale-scaling dials are stored as fractions (``0.30`` == 30%) while the
    Telegram console speaks whole percentages, so every write funnels through
    here: anything above 1 is treated as a percentage and divided by 100.
    """
    text = str(value if value is not None else "").strip().rstrip("%").strip()
    try:
        number = float(text)
    except (TypeError, ValueError):
        return float(default)
    if number < 0:
        return 0.0
    if number > 1.0:
        number /= 100.0
    return number


def normalize_tier(tier: Any) -> str:
    """Map any caller-supplied tier label onto the canonical three tiers."""
    text = str(tier or TIER_STANDARD).strip().upper()
    if text in TIER_ORDER:
        return text
    # Legacy / alias spellings seen in the whale feed.
    if text in {"NORMAL", "NORM"}:
        return TIER_STANDARD
    if text in {"DROP", "DROPPED", "DROPPED_BOMB"}:
        return TIER_BOMB
    if text in {"EXP", "SPECULATIVE", "TEST"}:
        return TIER_EXPERIMENTAL
    if text in {"LONG", "LONGSHOT", "OTM", "MOON"}:
        return TIER_LONGSHOT
    return TIER_STANDARD


def is_longshot_price(ask_price_cents: Any) -> bool:
    """True when a contract's ask sits AT OR BELOW the 35c longshot ceiling.

    Accepts a dollar fraction (``0.27``) or integer cents (``27``). This single
    predicate is what ``compute_sizing`` uses to force the 15% band, so the rule
    lives in exactly one place.

    The floor of the 15c-35c band is DELIBERATELY NOT a lower bound here: a
    contract priced 5c-14c is an even MORE extreme longshot than a 27c one, so
    sizing it on the REGULAR 50% band (the old behaviour, which let sub-15c
    calls fall through to the standard allocation) over-risks the wallet on the
    riskiest tickets in the book. Anything at or below the 35c ceiling takes the
    hard-capped 15% longshot band; sub-3c dust is still refused separately by the
    executor's ``min_contract_price`` guard.
    """
    if ask_price_cents is None or isinstance(ask_price_cents, bool):
        return False
    try:
        value = float(ask_price_cents)
    except (TypeError, ValueError):
        return False
    if value <= 0:
        return False
    cents = value * 100.0 if value <= 1.0 else value
    return 0 < cents <= LONGSHOT_MAX_PRICE_CENTS


CALL_ID_SEPARATOR = "|"


def make_call_id(ticker: Any, side: Any) -> str:
    """Deterministic ledger ``call_id`` for one whale contract + direction.

    ``whale_score_ledger`` is keyed on ``(call_id, account_key)`` and stores no
    ``side`` column (the schema is fixed), so the direction is folded into the
    call id as ``"<TICKER>|<yes|no>"``. :meth:`WhaleScoreLedgerStore.settle_ticker`
    parses it back out to grade WON/LOST correctly for YES and NO buyers alike.
    """
    t = str(ticker or "").strip().upper()
    s = "yes" if str(side or "yes").strip().lower() == "yes" else "no"
    return f"{t}{CALL_ID_SEPARATOR}{s}" if t else ""


def call_id_side(call_id: Any) -> str:
    """Recover the ``yes``/``no`` direction encoded in a ``call_id``."""
    text = str(call_id or "")
    if CALL_ID_SEPARATOR in text:
        side = text.rsplit(CALL_ID_SEPARATOR, 1)[1].strip().lower()
        if side in {"yes", "no"}:
            return side
    return "yes"


def call_id_ticker(call_id: Any) -> str:
    """Recover the contract ticker encoded in a ``call_id``."""
    text = str(call_id or "")
    return text.split(CALL_ID_SEPARATOR, 1)[0].strip().upper()


@dataclass(frozen=True)
class WalletConfig:
    """One account's personalization + locked-bankroll configuration."""

    account_key: str
    telegram_user_id: int | None = None
    telegram_username: str | None = None
    bot_enabled: bool = True
    locked_reserve_pct: float = 0.0
    standard_alloc_pct: float = 0.50
    experimental_alloc_pct: float = 0.25
    longshot_alloc_pct: float = 0.15
    base_unit_pct: float = 0.10
    # 🕒 WHALE 1H LANE SCALING — the HOURLY allocation, kept SEPARATE from the 15m
    # tier band below. Hourly calls are held ~4x longer and arrive in back-to-back
    # bursts (often alongside a 15m call), so they are sized on THIS dial instead of
    # inheriting ``standard_alloc_pct``. 0 = fall back to the 15m tier band.
    whale_1h_alloc_pct: float = DEFAULT_WHALE_1H_ALLOC_PCT
    # 🕒 WHALE 1H CALLS. OFF by default: the whale lane only snipes 15-minute
    # ``KXBTC15M`` calls unless the operator arms the hourly lane from the
    # Telegram control panel (or sends ``/whale_1h on``). When OFF an hourly
    # Whale Call is skipped for BOTH wallets without touching balance or orders.
    whale_hourly_enabled: bool = False
    # 🦈 SHARK BOT — our OWN automated engine, fully independent of Whale Watch.
    # ``shark_bot_enabled`` masters the 15-minute regular lane;
    # ``shark_hourly_enabled`` arms ONLY the Shark 1H contracts (separate from
    # ``whale_hourly_enabled``); ``shark_scale_pct`` multiplies standard sizing.
    # Both lanes default to OFF: the operator arms them from Telegram.
    shark_bot_enabled: bool = False
    shark_hourly_enabled: bool = False
    shark_scale_pct: int = DEFAULT_SHARK_SCALE_PCT
    # 🦈 SHARK 1H SUB-SCALE — a SEPARATE trial percentage for the 1-hour lane.
    # The 1H engine is new and in trial, so it scales independently of the 15m
    # ``shark_scale_pct``. It multiplies the 1H base stake directly (10 -> 10%).
    shark_hourly_scale_pct: int = DEFAULT_SHARK_HOURLY_SCALE_PCT
    # 🦈 SHARK PERSONALITY — one of "turtle" / "deckhand" / "hunter" / "blood".
    # Bundles entry thresholds + sizing for THIS account's regular Shark (per-user).
    shark_personality: str = "deckhand"
    # Per-account ASSET TOGGLES (each account trades its own chosen set).
    trade_btc: bool = True
    trade_eth: bool = True
    trade_sol: bool = True
    trade_xrp: bool = False
    trade_gold: bool = False
    # Execution & risk guardrails (OFF by default = pre-hardening behaviour).
    maker_only_mode: bool = False
    strict_price_band: bool = False
    late_window_guard: bool = False
    # 🐙 KRAKEN (rebranded Squid) — per-account control plane. OFF by default so an
    # upgraded production DB never begins broadcasting the manual-trade mirror until
    # the operator arms it from Telegram. ``kraken_alloc_pct`` is the Kraken slice
    # of the tradable pool used by the cross-bot shared-wallet budget math; the
    # wager floor/ceiling are the hard $150-$500 bounds (skip below, clamp above).
    kraken_enabled: bool = False
    kraken_wager_floor_usd: float = 150.0
    kraken_wager_ceiling_usd: float = 500.0
    kraken_alloc_pct: float = 0.10
    # 🐙 KRAKEN hourly "run outside the wallet" — when ON, a Kraken 1H copy is
    # sized OUTSIDE the locked-reserve budget (separate allocation), mirroring the
    # Whale 1H outside-wallet switch. Defaults OFF.
    kraken_hourly_outside_wallet: bool = False
    high_water_bankroll_cents: int = 0
    updated_at: str = ""

    @property
    def tier_alloc_pct(self) -> dict[str, float]:
        """Resolved allocation percentage per whale tier."""
        return {
            TIER_STANDARD: self.standard_alloc_pct,
            TIER_BOMB: self.standard_alloc_pct,
            TIER_EXPERIMENTAL: self.experimental_alloc_pct,
            TIER_LONGSHOT: self.longshot_alloc_pct,
        }

    def summary(self) -> str:
        state = "ON 🟢" if self.bot_enabled else "OFF 🔴"
        hourly = "ON 🟢" if self.whale_hourly_enabled else "OFF 🔴"
        shark = "ON 🟢" if self.shark_bot_enabled else "OFF 🔴"
        shark_1h = "ON 🟢" if self.shark_hourly_enabled else "OFF 🔴"
        return (
            f"{self.account_key}: bot {state} | 1H {hourly} | "
            f"shark {shark} | shark1H {shark_1h} @ {self.shark_hourly_scale_pct}% | "
            f"lock {self.locked_reserve_pct * 100:.0f}% | "
            f"std {self.standard_alloc_pct * 100:.0f}% | "
            f"1H {self.whale_1h_alloc_pct * 100:.0f}% | exp "
            f"{self.experimental_alloc_pct * 100:.0f}% | "
            f"long {self.longshot_alloc_pct * 100:.0f}% | unit {self.base_unit_pct * 100:.0f}%"
        )


@dataclass(frozen=True)
class SizingPlan:
    """Outcome of the locked-bankroll math for ONE candidate whale call."""

    account_key: str
    tier: str
    bankroll_cents: int
    locked_reserve_cents: int
    tradable_cents: int
    base_unit_pct: float
    tier_alloc_pct: float
    scale: float
    wager_cents: int
    bot_enabled: bool = True
    # ``available_cash_cents`` is the spendable cash ABOVE the locked floor when a
    # ``cash_cents`` cap was supplied to :meth:`WalletConfigStore.compute_sizing`;
    # ``None`` means the wager was sized off the equity-only tradable pool.
    available_cash_cents: int | None = None
    # 🕒 True when this plan was sized by the SEPARATE hourly dial
    # (``whale_1h_alloc_pct``) rather than the 15m tier band.
    is_hourly: bool = False

    @property
    def wager_usd(self) -> float:
        return round(self.wager_cents / 100.0, 2)

    @property
    def locked_reserve_usd(self) -> float:
        return round(self.locked_reserve_cents / 100.0, 2)

    @property
    def tradable_usd(self) -> float:
        return round(self.tradable_cents / 100.0, 2)

    @property
    def blocked(self) -> bool:
        """True when the account cannot trade this call (paused or fully locked)."""
        return not self.bot_enabled or self.wager_cents <= 0

    def summary(self) -> str:
        if not self.bot_enabled:
            return f"{self.account_key}: PAUSED (bot OFF)"
        if self.wager_cents <= 0:
            return (
                f"{self.account_key}: locked — tradable ${self.tradable_usd:.2f} "
                f"after ${self.locked_reserve_usd:.2f} reserve"
            )
        return (
            f"{self.account_key}: wager ${self.wager_usd:.2f} "
            f"({self.tier} {self.tier_alloc_pct * 100:.0f}% of unit"
            f"{' [1H dial]' if self.is_hourly else ''}, "
            f"scale {self.scale * 100:.0f}%) | tradable ${self.tradable_usd:.2f} | "
            f"reserve ${self.locked_reserve_usd:.2f}"
        )


@dataclass(frozen=True)
class Scorecard:
    """Live whale scoring summary for one account."""

    account_key: str
    open_calls: int = 0
    won_calls: int = 0
    lost_calls: int = 0
    contracts: int = 0
    staked_cents: int = 0
    net_pnl_cents: int = 0

    @property
    def settled_calls(self) -> int:
        return self.won_calls + self.lost_calls

    @property
    def win_rate(self) -> float:
        return (self.won_calls / self.settled_calls) if self.settled_calls else 0.0

    @property
    def net_pnl_usd(self) -> float:
        return round(self.net_pnl_cents / 100.0, 2)

    def text(self) -> str:
        """Telegram-ready one-block scorecard (whale-group safe wording)."""
        wr = f"{self.win_rate * 100:.0f}%" if self.settled_calls else "n/a"
        return (
            f"WHALE SCORECARD [{self.account_key}]\n"
            f"• Open calls: {self.open_calls}\n"
            f"• Settled: {self.settled_calls} (W {self.won_calls} / L {self.lost_calls})\n"
            f"• Win rate: {wr}\n"
            f"• Contracts: {self.contracts}\n"
            f"• Staked: ${self.staked_cents / 100:.2f}\n"
            f"• Net P&L: ${self.net_pnl_usd:+.2f}"
        )


class WalletConfigStore:
    """SQLite WAL store for per-account personalization + locked bankroll math."""

    def __init__(self, path: str | Path = DEFAULT_WALLET_DB_PATH, now_fn: Any = None) -> None:
        self._path = Path(path)
        self._path.parent.mkdir(parents=True, exist_ok=True)
        self._lock = threading.RLock()
        self._conn = sqlite3.connect(str(self._path), check_same_thread=False)
        self._conn.row_factory = sqlite3.Row
        # HWM confirmation-gate state (in-memory, per wallet). ``now_fn`` is
        # injectable for deterministic tests; production uses a monotonic clock.
        self._now_fn = now_fn if now_fn is not None else time.monotonic
        self.hwm_confirm_reads = HWM_CONFIRM_READS
        self.hwm_confirm_interval = HWM_CONFIRM_MIN_INTERVAL_SEC
        #: account_key -> list of (monotonic_ts, balance_cents) pending reads.
        self._pending_hwm: dict[str, list[tuple[float, int]]] = {}
        with self._lock:
            self._conn.execute("PRAGMA journal_mode=WAL")
            self._conn.execute("PRAGMA busy_timeout=30000")
            self._conn.execute("PRAGMA synchronous=NORMAL")
            for statement in _SCHEMA:
                self._conn.execute(statement)
            self._migrate()
            self._conn.commit()

    def _migrate(self) -> None:
        """Add columns introduced after the first deploy (idempotent).

        ``longshot_alloc_pct`` arrived with the 15% Longshot tier. A production
        ``data/wallet_configs.db`` created before that change would otherwise
        raise ``no such column`` on every read, so the column is added in place
        with the 15% default.
        """
        existing = {
            str(row["name"])
            for row in self._conn.execute("PRAGMA table_info(wallet_configs)").fetchall()
        }
        for name, ddl in (
            ("longshot_alloc_pct", "REAL NOT NULL DEFAULT 0.15"),
            # 🕒 WHALE 1H CALLS arrived after the first deploy. Defaults to 0
            # (OFF) so an upgraded production DB keeps the safe 15m-only lane
            # until the operator explicitly arms hourly from Telegram.
            ("whale_hourly_enabled", "INTEGER NOT NULL DEFAULT 0"),
            # 🦈 SHARK BOT controls arrived after the first deploy. Both lanes
            # default to 0 (OFF) and the scale to 25%, so an upgraded production
            # DB never begins firing our own engine without an operator tap.
            ("shark_bot_enabled", "INTEGER NOT NULL DEFAULT 0"),
            ("shark_hourly_enabled", "INTEGER NOT NULL DEFAULT 0"),
            ("shark_scale_pct", "INTEGER NOT NULL DEFAULT 25"),
            # 🦈 SHARK 1H SUB-SCALE — the trial percentage for the 1H lane only.
            # Defaults to 10% so an upgraded production DB starts the new lane tiny.
            ("shark_hourly_scale_pct", "INTEGER NOT NULL DEFAULT 10"),
            # 🦈 SHARK PERSONALITY — per-account pirate personality (default balanced).
            ("shark_personality", "TEXT NOT NULL DEFAULT 'deckhand'"),
            # 🕒 WHALE 1H LANE SCALING arrived after the 1H arm toggle. Defaults to
            # 30% — BELOW the 50% 15m band — so an upgraded production DB
            # immediately stops sizing back-to-back hourly calls on the 15m band.
            ("whale_1h_alloc_pct", "REAL NOT NULL DEFAULT 0.30"),
            # Per-account asset toggles + risk guardrails (post-hardening).
            ("trade_btc", "INTEGER NOT NULL DEFAULT 1"),
            ("trade_eth", "INTEGER NOT NULL DEFAULT 1"),
            ("trade_sol", "INTEGER NOT NULL DEFAULT 1"),
            ("trade_xrp", "INTEGER NOT NULL DEFAULT 0"),
            ("trade_gold", "INTEGER NOT NULL DEFAULT 0"),
            ("maker_only_mode", "INTEGER NOT NULL DEFAULT 0"),
            ("strict_price_band", "INTEGER NOT NULL DEFAULT 0"),
            ("late_window_guard", "INTEGER NOT NULL DEFAULT 0"),
            # 🐙 KRAKEN control plane columns. Default OFF + $150/$500 bounds + 10%
            # slice, so an upgraded production DB is safe until armed from Telegram.
            ("kraken_enabled", "INTEGER NOT NULL DEFAULT 0"),
            ("kraken_wager_floor_usd", "REAL NOT NULL DEFAULT 150.0"),
            ("kraken_wager_ceiling_usd", "REAL NOT NULL DEFAULT 500.0"),
            ("kraken_alloc_pct", "REAL NOT NULL DEFAULT 0.10"),
            # 🐙 KRAKEN hourly "run outside the wallet" — when ON, a Kraken 1H copy
            # is sized OUTSIDE the locked-reserve budget (a separate allocation),
            # mirroring the Whale 1H outside-wallet switch. Defaults OFF.
            ("kraken_hourly_outside_wallet", "INTEGER NOT NULL DEFAULT 0"),
        ):
            if name in existing:
                continue
            try:
                self._conn.execute(f"ALTER TABLE wallet_configs ADD COLUMN {name} {ddl}")
                logger.info("wallet store: added column %s", name)
            except sqlite3.OperationalError as exc:
                logger.warning("wallet store: column %s not added: %s", name, exc)

    # -- read ---------------------------------------------------------------
    def get(self, account_key: str) -> WalletConfig | None:
        with self._lock:
            row = self._conn.execute(
                "SELECT * FROM wallet_configs WHERE account_key=?",
                (str(account_key).strip().upper(),),
            ).fetchone()
        return _row_to_config(row) if row else None

    def by_telegram_user(self, telegram_user_id: Any) -> WalletConfig | None:
        try:
            uid = int(telegram_user_id)
        except (TypeError, ValueError):
            return None
        with self._lock:
            row = self._conn.execute(
                "SELECT * FROM wallet_configs WHERE telegram_user_id=?", (uid,)
            ).fetchone()
        return _row_to_config(row) if row else None

    def list_all(self) -> list[WalletConfig]:
        with self._lock:
            rows = self._conn.execute(
                "SELECT * FROM wallet_configs ORDER BY account_key"
            ).fetchall()
        return [_row_to_config(r) for r in rows]

    # -- create / bind ------------------------------------------------------
    def get_or_create(
        self,
        account_key: str,
        *,
        telegram_user_id: int | None = None,
        telegram_username: str | None = None,
        defaults: dict[str, Any] | None = None,
    ) -> WalletConfig:
        """Return the row for ``account_key``, inserting defaults on first touch.

        ``defaults`` supplies per-account seed personalization (see
        :data:`ACCOUNT_DEFAULTS`) for the FIRST insert only. Without it the schema
        defaults apply. Existing rows are always returned untouched.
        """
        key = str(account_key).strip().upper()
        existing = self.get(key)
        if existing is not None:
            if telegram_user_id is not None and existing.telegram_user_id is None:
                return self.bind_telegram(key, telegram_user_id, telegram_username)
            return existing
        seed = _validated_patch(dict(defaults or {}))
        columns = ["account_key", "telegram_user_id", "telegram_username", "updated_at"]
        values: list[Any] = [key, telegram_user_id, telegram_username, _utcnow_iso()]
        for name in (
            "bot_enabled",
            "locked_reserve_pct",
            "standard_alloc_pct",
            "experimental_alloc_pct",
            "longshot_alloc_pct",
            "base_unit_pct",
            "whale_1h_alloc_pct",
            "whale_hourly_enabled",
            "shark_bot_enabled",
            "shark_hourly_enabled",
            "shark_scale_pct",
            "shark_hourly_scale_pct",
            "trade_btc",
            "trade_eth",
            "trade_sol",
            "trade_xrp",
            "trade_gold",
            "maker_only_mode",
            "strict_price_band",
            "late_window_guard",
        ):
            if name in seed:
                columns.append(name)
                values.append(seed[name])
        placeholders = ",".join("?" for _ in columns)
        with self._lock:
            self._conn.execute(
                f"INSERT OR IGNORE INTO wallet_configs({','.join(columns)}) "
                f"VALUES ({placeholders})",
                tuple(values),
            )
            self._conn.commit()
        created = self.get(key)
        assert created is not None  # noqa: S101 - the insert just happened
        return created

    def bind_telegram(
        self, account_key: str, telegram_user_id: Any, telegram_username: str | None = None
    ) -> WalletConfig:
        """Bind a Telegram user id/username to an account (auto-bind on first DM)."""
        key = str(account_key).strip().upper()
        uid = int(telegram_user_id)
        self.get_or_create(key)
        with self._lock:
            self._conn.execute(
                "UPDATE wallet_configs SET telegram_user_id=?, telegram_username=?, "
                "updated_at=? WHERE account_key=?",
                (uid, telegram_username, _utcnow_iso(), key),
            )
            self._conn.commit()
        bound = self.get(key)
        assert bound is not None  # noqa: S101 - row guaranteed by get_or_create
        return bound

    # -- update -------------------------------------------------------------
    def update(self, account_key: str, **fields: Any) -> WalletConfig:
        """Validate + persist personalization fields, returning the new row."""
        key = str(account_key).strip().upper()
        current = self.get_or_create(key)
        patch = _validated_patch(fields)
        if not patch:
            return current
        patch["updated_at"] = _utcnow_iso()
        assignments = ", ".join(f"{name}=?" for name in patch)
        with self._lock:
            self._conn.execute(
                f"UPDATE wallet_configs SET {assignments} WHERE account_key=?",  # noqa: S608 - fixed column names
                (*patch.values(), key),
            )
            self._conn.commit()
        updated = self.get(key)
        assert updated is not None  # noqa: S101 - row guaranteed by get_or_create
        return updated

    def set_bot_enabled(self, account_key: str, enabled: bool) -> WalletConfig:
        return self.update(account_key, bot_enabled=bool(enabled))

    def toggle_bot_enabled(self, account_key: str) -> WalletConfig:
        current = self.get_or_create(account_key)
        return self.set_bot_enabled(account_key, not current.bot_enabled)

    def set_whale_hourly_enabled(self, account_key: str, enabled: bool) -> WalletConfig:
        """Arm/disarm the 🕒 WHALE 1H CALLS lane for ``account_key``."""
        return self.update(account_key, whale_hourly_enabled=bool(enabled))

    def toggle_whale_hourly_enabled(self, account_key: str) -> WalletConfig:
        """Flip the 🕒 WHALE 1H CALLS lane and return the new row."""
        current = self.get_or_create(account_key)
        return self.set_whale_hourly_enabled(account_key, not current.whale_hourly_enabled)

    # -- 🕒 WHALE 1H LANE SCALING --------------------------------------------
    def set_whale_1h_alloc_pct(self, account_key: str, pct: Any) -> WalletConfig:
        """Persist the 🕒 1H Whale lane allocation (0.05-1.00 fraction).

        Accepts ``30``, ``"30%"`` or ``0.30``. ``0`` (or a non-positive value) is
        stored as 0 and DISABLES the override, so the hourly lane falls back to
        the 15m tier band — the escape hatch if the operator wants them equal.
        """
        value = _clamp(_coerce_pct_fraction(pct), 0.0, MAX_ALLOC_PCT)
        return self.update(account_key, whale_1h_alloc_pct=value)

    def get_whale_1h_alloc_pct(self, account_key: str) -> float:
        """Current 🕒 1H Whale lane allocation for ``account_key`` (fraction)."""
        return float(self.get_or_create(account_key).whale_1h_alloc_pct)

    # -- 🦈 SHARK BOT --------------------------------------------------------
    def set_shark_bot_enabled(self, account_key: str, enabled: bool) -> WalletConfig:
        """Arm/disarm the 🦈 SHARK BOT 15-minute engine for ``account_key``."""
        return self.update(account_key, shark_bot_enabled=bool(enabled))

    def toggle_shark_bot_enabled(self, account_key: str) -> WalletConfig:
        """Flip the 🦈 SHARK BOT 15-minute engine and return the new row."""
        current = self.get_or_create(account_key)
        return self.set_shark_bot_enabled(account_key, not current.shark_bot_enabled)

    def set_shark_hourly_enabled(self, account_key: str, enabled: bool) -> WalletConfig:
        """Arm/disarm the 🦈 SHARK 1H engine (separate from the whale 1H lane)."""
        return self.update(account_key, shark_hourly_enabled=bool(enabled))

    def toggle_shark_hourly_enabled(self, account_key: str) -> WalletConfig:
        """Flip the 🦈 SHARK 1H engine and return the new row."""
        current = self.get_or_create(account_key)
        return self.set_shark_hourly_enabled(account_key, not current.shark_hourly_enabled)

    def set_shark_scale_pct(self, account_key: str, pct: Any) -> WalletConfig:
        """Persist the 🦈 Shark Scale percentage (clamped to 0-100)."""
        return self.update(account_key, shark_scale_pct=_coerce_shark_scale(pct))

    def get_shark_scale_pct(self, account_key: str) -> int:
        """Current 🦈 Shark Scale percentage for ``account_key``."""
        return _coerce_shark_scale(self.get_or_create(account_key).shark_scale_pct)

    def set_shark_hourly_scale_pct(self, account_key: str, pct: Any) -> WalletConfig:
        """Persist the 🦈 Shark 1H SUB-SCALE percentage (clamped to 0-100).

        This is the TRIAL dial for the 1-hour lane only. It multiplies the 1H
        order notional, so stepping it from 5% to 100% visibly scales the lane
        without touching the 15m Shark scale or the whale lanes.
        """
        return self.update(account_key, shark_hourly_scale_pct=_coerce_shark_hourly_scale(pct))

    def get_shark_hourly_scale_pct(self, account_key: str) -> int:
        """Current 🦈 Shark 1H SUB-SCALE percentage for ``account_key``."""
        return _coerce_shark_hourly_scale(
            self.get_or_create(account_key).shark_hourly_scale_pct
        )

    def set_shark_personality(self, account_key: str, personality: Any) -> WalletConfig:
        """Set THIS account's 🦈 Shark personality (turtle/deckhand/hunter/blood)."""
        from btc_edge.kings_picks.shark_personalities import normalize_key

        return self.update(account_key, shark_personality=normalize_key(personality))

    def get_shark_personality(self, account_key: str) -> str:
        """Current 🦈 Shark personality key for ``account_key`` (default deckhand)."""
        from btc_edge.kings_picks.shark_personalities import normalize_key

        return normalize_key(self.get_or_create(account_key).shark_personality)

    def cycle_shark_personality(self, account_key: str) -> WalletConfig:
        """Cycle to the next-more-aggressive Shark personality for ``account_key``."""
        from btc_edge.kings_picks.shark_personalities import next_personality

        current = self.get_shark_personality(account_key)
        return self.set_shark_personality(account_key, next_personality(current))

    # -- 🐙 KRAKEN control plane ----------------------------------------------
    def set_kraken_enabled(self, account_key: str, enabled: bool) -> WalletConfig:
        """Arm/disarm the 🐙 Kraken manual-trade mirror for ``account_key``."""
        return self.update(account_key, kraken_enabled=bool(enabled))

    def toggle_kraken_enabled(self, account_key: str) -> WalletConfig:
        """Flip the 🐙 Kraken ON/OFF toggle for ``account_key``."""
        cfg = self.get_or_create(account_key)
        return self.update(account_key, kraken_enabled=not cfg.kraken_enabled)

    def set_kraken_hourly_outside_wallet(self, account_key: str, enabled: bool) -> WalletConfig:
        """Arm/disarm the 🐙 Kraken 1H "run outside the wallet" switch."""
        return self.update(account_key, kraken_hourly_outside_wallet=bool(enabled))

    def toggle_kraken_hourly_outside_wallet(self, account_key: str) -> WalletConfig:
        """Flip the 🐙 Kraken 1H "run outside the wallet" switch and return the row."""
        cfg = self.get_or_create(account_key)
        return self.update(
            account_key, kraken_hourly_outside_wallet=not cfg.kraken_hourly_outside_wallet
        )

    def set_kraken_wager_floor_usd(self, account_key: str, usd: Any) -> WalletConfig:
        """Persist the 🐙 Kraken wager FLOOR (dollars, clamped 1-5000)."""
        return self.update(account_key, kraken_wager_floor_usd=usd)

    def set_kraken_wager_ceiling_usd(self, account_key: str, usd: Any) -> WalletConfig:
        """Persist the 🐙 Kraken wager CEILING (dollars, clamped 1-5000)."""
        return self.update(account_key, kraken_wager_ceiling_usd=usd)

    def set_kraken_wager_bounds(
        self, account_key: str, floor_usd: Any, ceiling_usd: Any
    ) -> WalletConfig:
        """Set BOTH 🐙 Kraken wager bounds in one atomic update.

        Rejects an inverted band (``floor > ceiling``) with ``ValueError`` so a
        bad preset can never be persisted — the caller surfaces the rejection
        instead of silently storing a nonsensical range.
        """
        try:
            floor = float(floor_usd)
            ceiling = float(ceiling_usd)
        except (TypeError, ValueError) as exc:
            raise ValueError(
                f"invalid kraken wager bounds: floor={floor_usd!r} ceiling={ceiling_usd!r}"
            ) from exc
        if floor > ceiling:
            raise ValueError(
                f"kraken wager floor ${floor:.0f} exceeds ceiling ${ceiling:.0f}"
            )
        return self.update(
            account_key,
            kraken_wager_floor_usd=floor,
            kraken_wager_ceiling_usd=ceiling,
        )

    def set_kraken_alloc_pct(self, account_key: str, pct: Any) -> WalletConfig:
        """Persist the 🐙 Kraken tradable-pool slice (fraction, 0-1)."""
        return self.update(account_key, kraken_alloc_pct=pct)

    def get_kraken_alloc_pct(self, account_key: str) -> float:
        """Current 🐙 Kraken tradable-pool slice fraction for ``account_key``."""
        return float(self.get_or_create(account_key).kraken_alloc_pct)

    # -- per-account asset toggles + risk guardrails ------------------------
    def set_trade_asset(self, account_key: str, asset: Any, enabled: bool) -> WalletConfig:
        """Toggle one asset (BTC/ETH/SOL/XRP/GOLD) for ``account_key``."""
        column = _asset_column(asset)
        if not column:
            raise ValueError(f"unknown asset: {asset!r}")
        return self.update(account_key, **{column: bool(enabled)})

    def toggle_trade_asset(self, account_key: str, asset: Any) -> WalletConfig:
        """Flip one asset's trade toggle and return the new row."""
        column = _asset_column(asset)
        if not column:
            raise ValueError(f"unknown asset: {asset!r}")
        current = self.get_or_create(account_key)
        return self.set_trade_asset(account_key, asset, not getattr(current, column))

    def set_maker_only_mode(self, account_key: str, enabled: bool) -> WalletConfig:
        """Arm/disarm $0-fee post-only maker mode for ``account_key``."""
        return self.update(account_key, maker_only_mode=bool(enabled))

    def set_strict_price_band(self, account_key: str, enabled: bool) -> WalletConfig:
        """Arm/disarm the 70c-90c trap-band block for ``account_key``."""
        return self.update(account_key, strict_price_band=bool(enabled))

    def set_late_window_guard(self, account_key: str, enabled: bool) -> WalletConfig:
        """Arm/disarm the late-window (90s / 0.65 prob) guard."""
        return self.update(account_key, late_window_guard=bool(enabled))

    def set_reserve_pct(self, account_key: str, pct: Any) -> WalletConfig:
        """Persist the cash-reserve floor, clamped to the 35-60% policy band."""
        value = _coerce_pct_fraction(pct, DEFAULT_RESERVE_PCT)
        value = _clamp(value, MIN_RESERVE_PCT, MAX_RESERVE_PCT)
        return self.update(account_key, locked_reserve_pct=value)

    def cycle_reserve_pct(self, account_key: str) -> WalletConfig:
        """Step the reserve floor 35% -> 45% -> 60% -> 35%."""
        current = self.get_or_create(account_key)
        pct = _clamp(current.locked_reserve_pct, MIN_RESERVE_PCT, MAX_RESERVE_PCT)
        try:
            idx = RESERVE_CHOICES.index(round(pct, 2))
            nxt = RESERVE_CHOICES[(idx + 1) % len(RESERVE_CHOICES)]
        except ValueError:
            nxt = RESERVE_CHOICES[0]
        return self.update(account_key, locked_reserve_pct=nxt)

    def record_high_water(self, account_key: str, bankroll_cents: Any) -> int:
        """Confirmation-gated peak raise; never lowers it. Returns the stored peak.

        A single transient balance spike must NOT pin the all-time peak (the peak
        drives the locked-reserve floor, so a spiked peak over-locks the wallet and
        shrinks every wager). A new peak is only persisted after ``hwm_confirm_reads``
        CONSECUTIVE reads — each separated by at least ``hwm_confirm_interval``
        seconds — all exceed the current stored HWM, and the persisted value is the
        LOWEST of those confirmed reads (so a spike inside the window still can't
        inflate the peak). Invalid reads (``None`` / ``<= 0``) are ignored; any read
        at or below the stored HWM resets the pending streak.
        """
        key = str(account_key).strip().upper()
        current = self.get_or_create(key)
        try:
            value = int(round(float(bankroll_cents)))
        except (TypeError, ValueError):
            return int(current.high_water_bankroll_cents)
        if value <= 0:
            # Degraded/zero read: ignore, never count and never reset the streak.
            return int(current.high_water_bankroll_cents)

        stored = int(current.high_water_bankroll_cents)
        if value <= stored:
            # A read at/below the stored peak resets the confirmation streak.
            self._pending_hwm.pop(key, None)
            return stored

        now = self._now_fn()
        pending = self._pending_hwm.setdefault(key, [])
        if not pending or (now - pending[-1][0]) >= self.hwm_confirm_interval:
            pending.append((now, value))

        if len(pending) >= self.hwm_confirm_reads:
            confirmed = pending[-self.hwm_confirm_reads:]
            new_peak = min(v for _, v in confirmed)
            self._pending_hwm.pop(key, None)
            if new_peak > stored:
                with self._lock:
                    self._conn.execute(
                        "UPDATE wallet_configs SET high_water_bankroll_cents=?, updated_at=? "
                        "WHERE account_key=?",
                        (new_peak, _utcnow_iso(), key),
                    )
                    self._conn.commit()
                logger.info(
                    "wallet store: HWM %s promoted %d -> %d (confirmed %d reads)",
                    key, stored, new_peak, len(confirmed),
                )
                return new_peak
        return stored

    def admin_reset_high_water(self, wallet_id: Any, new_peak_cents: Any, reason: str = "") -> int:
        """Manually SET the stored peak (e.g. a legitimate withdrawal). Logs at WARNING.

        This is the ONLY path that lowers the peak — it never happens automatically.
        Returns the newly persisted peak (unchanged on an invalid value).
        """
        key = str(wallet_id).strip().upper()
        current = self.get_or_create(key)
        try:
            value = max(0, int(round(float(new_peak_cents))))
        except (TypeError, ValueError):
            return int(current.high_water_bankroll_cents)
        old = int(current.high_water_bankroll_cents)
        with self._lock:
            self._conn.execute(
                "UPDATE wallet_configs SET high_water_bankroll_cents=?, updated_at=? "
                "WHERE account_key=?",
                (value, _utcnow_iso(), key),
            )
            self._conn.commit()
        self._pending_hwm.pop(key, None)
        logger.warning(
            "wallet store: ADMIN HWM reset %s %d -> %d (reason: %s)",
            key, old, value, str(reason or "").strip() or "manual reset",
        )
        return value


    # -- locked bankroll math ----------------------------------------------
    def compute_sizing(
        self,
        account_key: str,
        total_bankroll_cents: Any,
        *,
        tier: str = TIER_STANDARD,
        scale: float = 1.0,
        cash_cents: Any = None,
        ask_price_cents: Any = None,
        hourly: bool = False,
        conviction: str | None = None,
    ) -> SizingPlan:
        """Locked-bankroll sizing for ONE call on ONE account.

        Order of operations (never negotiable):

        1. ``high_water`` is raised to at least the current bankroll.
        2. ``locked`` = the LARGER of the reserve implied by the current balance
           and the reserve implied by the all-time peak — the reserve is a FLOOR
           that cannot be spent down as the balance decays.
        3. ``tradable`` = bankroll - locked (never negative).
        4. ``wager`` = tradable x base_unit x tier_alloc x scale.
        5. When ``cash_cents`` is supplied (the REAL uninvested cash), the wager
           is capped to ``max(0, cash - locked)`` so a call can never draw the
           reserve down while cash is tied up in open positions. ``total_bankroll_cents``
           stays the TOTAL equity (cash + open exposure); ``cash_cents`` only caps
           the spend — it never moves the floor.

        ``ask_price_cents`` drives the LONGSHOT classification: ANY call priced
        15c-35c is sized on ``longshot_alloc_pct`` (15%) regardless of the tier
        label the caller passed, so a 27c binary can never inherit the 100%/50%
        regular band. The locked-floor cap still applies afterwards.

        ``hourly`` selects the SEPARATE 🕒 1H WHALE LANE SCALING dial. Hourly
        calls are held ~4x longer and arrive in back-to-back bursts (often
        alongside a 15m call), so they are sized on ``whale_1h_alloc_pct``
        instead of the 15m tier band. It is an OVERRIDE for STANDARD/BOMB/
        EXPERIMENTAL and a CEILING for an hourly LONGSHOT (already the lowest
        band). A ``whale_1h_alloc_pct`` of 0 disables the override entirely.
        """
        cfg = self.get_or_create(account_key)
        total = max(0, int(round(float(total_bankroll_cents or 0))))
        # The stored peak is the CONFIRMED all-time high. A transient spike in the
        # current balance only raises it via ``record_high_water``'s multi-read gate,
        # never here — ``compute_sizing`` is a pure read/calc and never LOWERS the
        # peak (that is exclusively ``admin_reset_high_water``). ``high_water`` is
        # the max of the confirmed peak and the current balance, so a genuine new
        # high still sizes the reserve on the current balance while a drawdown keeps
        # the confirmed peak as an un-spendable floor.
        high_water = max(int(cfg.high_water_bankroll_cents), total)
        if high_water > int(cfg.high_water_bankroll_cents):
            self.record_high_water(cfg.account_key, high_water)

        pct = _clamp(cfg.locked_reserve_pct, MIN_LOCKED_RESERVE_PCT, MAX_LOCKED_RESERVE_PCT)
        locked = max(round(total * pct), round(high_water * pct))
        # STRANDED-WALLET GUARD. When the balance has decayed BELOW the peak floor
        # (locked >= total), the floor would lock the ENTIRE remaining balance and
        # strand the wallet at $0 tradable — an ON wallet holding real cash could
        # never trade again (the PARTNER's 25% reserve of a stale $44.49 peak locked
        # its whole $11.10). Re-anchor the floor to the CURRENT balance in that case,
        # so it always leaves (1 - pct) tradable. The peak floor still holds for
        # normal drawdowns where the balance stays above it.
        if locked >= total:
            locked = round(total * pct)
        locked = min(locked, total)
        tradable = max(0, total - locked)

        canonical = normalize_tier(tier)
        # Price band wins: a 15c-35c binary is a longshot whatever the label says.
        if is_longshot_price(ask_price_cents):
            canonical = TIER_LONGSHOT
        tier_alloc = cfg.tier_alloc_pct.get(canonical, cfg.standard_alloc_pct)
        # 🕒 1H WHALE LANE SCALING. The hourly lane gets its OWN percentage so a
        # burst of hourly calls (plus a simultaneous 15m) can never compound the
        # 15m band across every contract. Longshots keep their hard-capped band —
        # the 1H value can only LOWER it.
        one_hour_dial = _clamp(
            float(cfg.whale_1h_alloc_pct), 0.0, MAX_ALLOC_PCT
        )
        hourly_applied = bool(hourly) and one_hour_dial > 0.0
        if hourly_applied:
            tier_alloc = (
                min(float(tier_alloc), one_hour_dial)
                if canonical == TIER_LONGSHOT
                else one_hour_dial
            )
        # King's conviction tier (BRONZE/SILVER/GOLD/PLATINUM). Applied BEFORE the
        # family cap (min(sized_stake, hard_cap)): the multiplier may only LOWER the
        # band (BRONZE) or leave it unchanged (GOLD/PLATINUM are clamped back to the
        # family ceiling), so a PLATINUM longshot can never exceed the 15% cap.
        from btc_edge.kings_picks.conviction import apply_conviction_alloc

        tier_alloc = apply_conviction_alloc(tier_alloc, conviction)
        clamped_scale = _clamp(scale, 0.0, 1.0)
        wager = int(round(tradable * cfg.base_unit_pct * tier_alloc * clamped_scale))

        # The locked reserve is mathematically untouchable: when the REAL cash is
        # known, only the cash ABOVE the floor may be risked. A call fired while
        # $590 of the $1000 equity sits in open positions (cash = $410) therefore
        # clamps its stake to $10 and never eats into the $400 reserve.
        available_cash: int | None = None
        if cash_cents is not None:
            try:
                cash_total = max(0, int(round(float(cash_cents))))
            except (TypeError, ValueError):
                cash_total = None
            if cash_total is not None:
                available_cash = max(0, cash_total - int(locked))
                wager = min(wager, available_cash)

        return SizingPlan(
            account_key=cfg.account_key,
            tier=canonical,
            bankroll_cents=total,
            locked_reserve_cents=int(locked),
            tradable_cents=int(tradable),
            base_unit_pct=cfg.base_unit_pct,
            tier_alloc_pct=float(tier_alloc),
            scale=float(clamped_scale),
            wager_cents=int(max(0, wager)),
            bot_enabled=cfg.bot_enabled,
            available_cash_cents=available_cash,
            is_hourly=hourly_applied,
        )

    def account_payout(
        self, account_key: str, ledger: Any = None
    ) -> dict[str, Any]:
        """Live vault payout snapshot for ONE account (grader card block).

        Returns the exact key set :func:`whale_grader._payout_block` reads:
        ``pnl_cents``, ``locked_cents``, ``tradable_cents``, ``wins``,
        ``losses``, ``cum_pnl_cents`` — plus a few extras (``bankroll_cents``,
        ``staked_cents``, ``open_calls``, ``locked_reserve_pct``) that the
        operator menus reuse.

        The reserve/floor math comes from this store's config row. The P&L and
        the W/L record come from ``ledger`` (a
        :class:`WhaleScoreLedgerStore`) when one is supplied; without a ledger
        the block renders a clean zeroed vault rather than raising, so a
        mis-wired process can never lose the grading card.
        """
        cfg = self.get(account_key)
        if cfg is None:
            return {
                "account_key": str(account_key).strip().upper(),
                "pnl_cents": 0,
                "cum_pnl_cents": 0,
                "locked_cents": 0,
                "tradable_cents": 0,
                "bankroll_cents": 0,
                "staked_cents": 0,
                "wins": 0,
                "losses": 0,
                "open_calls": 0,
                "locked_reserve_pct": 0.0,
            }

        bankroll = max(0, int(cfg.high_water_bankroll_cents or 0))
        pct = _clamp(
            cfg.locked_reserve_pct, MIN_LOCKED_RESERVE_PCT, MAX_LOCKED_RESERVE_PCT
        )
        locked = min(round(bankroll * pct), bankroll)
        tradable = max(0, bankroll - int(locked))

        wins = 0
        losses = 0
        open_calls = 0
        staked = 0
        pnl = 0
        if ledger is not None:
            try:
                card = ledger.scorecard(cfg.account_key)
            except Exception as exc:  # noqa: BLE001 - a cosmetic block never raises
                logger.debug("wallet store: scorecard(%s) failed: %s", account_key, exc)
                card = None
            if card is not None:
                wins = int(getattr(card, "won_calls", 0) or 0)
                losses = int(getattr(card, "lost_calls", 0) or 0)
                open_calls = int(getattr(card, "open_calls", 0) or 0)
                staked = int(getattr(card, "staked_cents", 0) or 0)
                pnl = int(getattr(card, "net_pnl_cents", 0) or 0)

        return {
            "account_key": cfg.account_key,
            "pnl_cents": pnl,
            "cum_pnl_cents": pnl,
            "locked_cents": int(locked),
            "tradable_cents": int(tradable),
            "bankroll_cents": bankroll,
            "staked_cents": staked,
            "wins": wins,
            "losses": losses,
            "open_calls": open_calls,
            "locked_reserve_pct": float(pct),
        }

    def reset(self, account_key: str) -> WalletConfig:
        """Restore an account to factory personalization defaults."""
        key = str(account_key).strip().upper()
        with self._lock:
            self._conn.execute(
                "UPDATE wallet_configs SET bot_enabled=1, locked_reserve_pct=0.0, "
                "standard_alloc_pct=0.50, experimental_alloc_pct=0.25, "
                "longshot_alloc_pct=0.15, base_unit_pct=0.10, "
                "whale_hourly_enabled=0, "
                # 🦈 SHARK BOT: a reset always lands back on the SAFE default —
                # both lanes OFF, the 25% 15m scaling step and the 10% 1H trial step.
                "shark_bot_enabled=0, shark_hourly_enabled=0, shark_scale_pct=25, "
                "shark_hourly_scale_pct=10, "
                "high_water_bankroll_cents=0, updated_at=? WHERE account_key=?",
                (_utcnow_iso(), key),
            )
            self._conn.commit()
        return self.get_or_create(key)

    def remove_account(self, account_key: str) -> bool:
        """Permanently offboard an account: delete its wallet row AND score ledger.

        Used by the operator to remove a user who discontinues service or fails to
        pay. The account vanishes from the wallet settings, every future auto-wager
        and the score ledger, so no blank/ghost member lingers in reports.
        """
        key = str(account_key).strip().upper()
        with self._lock:
            self._conn.execute(
                "DELETE FROM whale_score_ledger WHERE account_key=?", (key,)
            )
            cur = self._conn.execute(
                "DELETE FROM wallet_configs WHERE account_key=?", (key,)
            )
            removed = cur.rowcount > 0
            self._conn.commit()
        return removed

    def close(self) -> None:
        with self._lock:
            self._conn.close()


class WhaleScoreLedgerStore:
    """SQLite WAL store for the dual-account whale scoring ledger."""

    def __init__(self, path: str | Path = DEFAULT_WALLET_DB_PATH) -> None:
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
        """Add the ``opened_at`` / ``flip_meta`` columns to a pre-existing ledger."""
        existing = {
            str(row["name"])
            for row in self._conn.execute("PRAGMA table_info(whale_score_ledger)").fetchall()
        }
        for column in ("opened_at REAL", "flip_meta TEXT"):
            name = column.split(" ")[0]
            if name in existing:
                continue
            try:
                self._conn.execute(f"ALTER TABLE whale_score_ledger ADD COLUMN {column}")
            except sqlite3.OperationalError as exc:
                logger.warning("wallet store: %s column not added: %s", name, exc)

    def record_open(
        self,
        *,
        call_id: str,
        account_key: str,
        ticker: str,
        tier: str,
        contracts: int,
        entry_price_cents: int,
        flip_meta: Any = None,
    ) -> None:
        """Upsert an OPEN ledger row the moment an order is submitted.

        ``flip_meta`` (optional JSON-able dict) stamps the entry as a WHALE FLIP
        leg — ``{"trigger": "early_whale_exit_flip", "prior_side": "no",
        "parent_call_id": "..."}`` — so the completion ledger links the flipped
        opposite-side entry back to the contract + direction that spawned it.
        """
        cid = str(call_id or "").strip()
        key = str(account_key).strip().upper()
        if not cid or not key:
            return
        meta_json = None
        if flip_meta:
            try:
                meta_json = json.dumps(dict(flip_meta))
            except (TypeError, ValueError):
                meta_json = None
        with self._lock:
            self._conn.execute(
                "INSERT INTO whale_score_ledger("
                "call_id, account_key, ticker, tier, contracts, entry_price_cents, "
                "settlement_status, net_pnl_cents, settled_at, opened_at, flip_meta"
                ") VALUES (?,?,?,?,?,?,?,0,NULL,?,?) "
                "ON CONFLICT(call_id, account_key) DO UPDATE SET "
                "ticker=excluded.ticker, tier=excluded.tier, "
                "contracts=excluded.contracts, entry_price_cents=excluded.entry_price_cents, "
                "opened_at=COALESCE(whale_score_ledger.opened_at, excluded.opened_at), "
                "flip_meta=COALESCE(whale_score_ledger.flip_meta, excluded.flip_meta)",
                (
                    cid,
                    key,
                    str(ticker or ""),
                    normalize_tier(tier),
                    max(0, int(contracts)),
                    max(0, int(entry_price_cents)),
                    STATUS_OPEN,
                    time.time(),
                    meta_json,
                ),
            )
            self._conn.commit()

    def record_flip_open(
        self,
        *,
        call_id: str,
        account_key: str,
        ticker: str,
        tier: str,
        contracts: int,
        entry_price_cents: int,
        trigger: str,
        prior_side: str,
        parent_call_id: str = "",
    ) -> None:
        """Record a WHALE FLIP opposite-side leg with its parent/trigger metadata."""
        self.record_open(
            call_id=call_id,
            account_key=account_key,
            ticker=ticker,
            tier=tier,
            contracts=contracts,
            entry_price_cents=entry_price_cents,
            flip_meta={
                "trigger": str(trigger or ""),
                "prior_side": str(prior_side or "").strip().lower(),
                "parent_call_id": str(parent_call_id or ""),
            },
        )

    def settle(
        self,
        *,
        call_id: str,
        account_key: str,
        won: bool,
        net_pnl_cents: Any = None,
        contracts: int | None = None,
        entry_price_cents: int | None = None,
    ) -> bool:
        """Flip an OPEN row to WON/LOST. Returns True when a row was updated."""
        cid = str(call_id or "").strip()
        key = str(account_key).strip().upper()
        if not cid or not key:
            return False
        with self._lock:
            row = self._conn.execute(
                "SELECT contracts, entry_price_cents FROM whale_score_ledger "
                "WHERE call_id=? AND account_key=?",
                (cid, key),
            ).fetchone()
            if row is None:
                return False
            n_contracts = int(contracts if contracts is not None else row["contracts"])
            entry = int(
                entry_price_cents if entry_price_cents is not None else row["entry_price_cents"]
            )
            if net_pnl_cents is None:
                # Win pays $1/contract; loss pays $0 — both minus the stake.
                stake = n_contracts * entry
                payout = n_contracts * 100 if won else 0
                pnl = payout - stake
            else:
                pnl = int(round(float(net_pnl_cents)))
            self._conn.execute(
                "UPDATE whale_score_ledger SET settlement_status=?, net_pnl_cents=?, "
                "settled_at=? WHERE call_id=? AND account_key=?",
                (STATUS_WON if won else STATUS_LOST, pnl, _utcnow_iso(), cid, key),
            )
            self._conn.commit()
        return True

    def settle_ticker(
        self,
        ticker: str,
        won_yes: bool,
        *,
        account_key: str | None = None,
    ) -> list[dict[str, Any]]:
        """Grade every OPEN row for ``ticker`` against the settled YES/NO result.

        The ledger stores no ``side`` column, so the direction is recovered from
        the deterministic ``call_id`` (``"<TICKER>|<side>"``). A YES buyer wins
        when the market resolved YES; a NO buyer wins when it resolved NO.

        Returns one dict per settled row: ``{call_id, account_key, won, pnl_cents}``.
        """
        t = str(ticker or "").strip().upper()
        if not t:
            return []
        query = (
            "SELECT call_id, account_key, contracts, entry_price_cents "
            "FROM whale_score_ledger WHERE ticker=? AND settlement_status=?"
        )
        params: list[Any] = [t, STATUS_OPEN]
        if account_key:
            query += " AND account_key=?"
            params.append(str(account_key).strip().upper())
        with self._lock:
            rows = self._conn.execute(query, params).fetchall()

        settled: list[dict[str, Any]] = []
        for row in rows:
            cid = str(row["call_id"])
            key = str(row["account_key"])
            contracts = int(row["contracts"] or 0)
            entry = int(row["entry_price_cents"] or 0)
            won = (call_id_side(cid) == "yes") == bool(won_yes)
            if self.settle(
                call_id=cid,
                account_key=key,
                won=won,
                contracts=contracts,
                entry_price_cents=entry,
            ):
                stake = contracts * entry
                payout = contracts * 100 if won else 0
                settled.append(
                    {
                        "call_id": cid,
                        "account_key": key,
                        "won": won,
                        "pnl_cents": payout - stake,
                        # Contract/price context lets the settlement card render
                        # "(Nx)" without a second ledger lookup.
                        "contracts": contracts,
                        "entry_price_cents": entry,
                        "ticker": t,
                    }
                )
        return settled

    def open_entries(self, account_key: str | None = None, min_opened_at: float | None = None) -> list[dict[str, Any]]:
        query = "SELECT * FROM whale_score_ledger WHERE settlement_status=?"
        params: list[Any] = [STATUS_OPEN]
        if account_key:
            query += " AND account_key=?"
            params.append(str(account_key).strip().upper())
        if min_opened_at is not None:
            # Rows opened BEFORE the bound are treated as absent from the active
            # set (``opened_at IS NULL`` -> legacy row, still surfaced so it can be
            # quarantined by the caller rather than silently dropped).
            query += " AND (opened_at IS NULL OR opened_at >= ?)"
            params.append(float(min_opened_at))
        with self._lock:
            rows = self._conn.execute(query, params).fetchall()
        return [dict(r) for r in rows]

    def quarantine_stale_open(self, max_age_s: float) -> int:
        """Flip OPEN rows older than ``max_age_s`` (UTC) out of active grading.

        A stale/historical contract (e.g. an expired ``KXBTCD-26NOV3008-*``) must
        never re-enter the settlement path on restart, so it is marked
        :data:`STATUS_QUARANTINED` and returned as a count for the caller to log.
        """
        cutoff = time.time() - float(max_age_s)
        with self._lock:
            cur = self._conn.execute(
                "UPDATE whale_score_ledger SET settlement_status=?, settled_at=? "
                "WHERE settlement_status=? AND opened_at IS NOT NULL AND opened_at < ?",
                (STATUS_QUARANTINED, _utcnow_iso(), STATUS_OPEN, cutoff),
            )
            self._conn.commit()
            return cur.rowcount

    def entries(self, account_key: str | None = None, limit: int = 50) -> list[dict[str, Any]]:
        query = "SELECT * FROM whale_score_ledger"
        params: list[Any] = []
        if account_key:
            query += " WHERE account_key=?"
            params.append(str(account_key).strip().upper())
        query += " ORDER BY rowid DESC LIMIT ?"
        params.append(max(1, int(limit)))
        with self._lock:
            rows = self._conn.execute(query, params).fetchall()
        return [dict(r) for r in rows]

    def scorecard(self, account_key: str) -> Scorecard:
        """Aggregate the live scorecard for one account."""
        key = str(account_key).strip().upper()
        with self._lock:
            row = self._conn.execute(
                "SELECT "
                "SUM(CASE WHEN settlement_status='OPEN' THEN 1 ELSE 0 END) AS open_calls, "
                "SUM(CASE WHEN settlement_status='WON' THEN 1 ELSE 0 END) AS won_calls, "
                "SUM(CASE WHEN settlement_status='LOST' THEN 1 ELSE 0 END) AS lost_calls, "
                "SUM(contracts) AS contracts, "
                "SUM(contracts * entry_price_cents) AS staked_cents, "
                "SUM(net_pnl_cents) AS net_pnl_cents "
                "FROM whale_score_ledger WHERE account_key=?",
                (key,),
            ).fetchone()
        return Scorecard(
            account_key=key,
            open_calls=int(row["open_calls"] or 0) if row else 0,
            won_calls=int(row["won_calls"] or 0) if row else 0,
            lost_calls=int(row["lost_calls"] or 0) if row else 0,
            contracts=int(row["contracts"] or 0) if row else 0,
            staked_cents=int(row["staked_cents"] or 0) if row else 0,
            net_pnl_cents=int(row["net_pnl_cents"] or 0) if row else 0,
        )

    def live_scorecard_text(self, account_key: str) -> str:
        return self.scorecard(account_key).text()

    def reset(self, account_key: str | None = None) -> None:
        with self._lock:
            if account_key:
                self._conn.execute(
                    "DELETE FROM whale_score_ledger WHERE account_key=?",
                    (str(account_key).strip().upper(),),
                )
            else:
                self._conn.execute("DELETE FROM whale_score_ledger")
            self._conn.commit()

    def close(self) -> None:
        with self._lock:
            self._conn.close()


def _row_value(row: sqlite3.Row, name: str, default: Any = None) -> Any:
    """Read ``row[name]`` tolerating a column a pre-migration DB does not have."""
    try:
        value = row[name]
    except (IndexError, KeyError):
        return default
    return default if value is None else value


def _coerce_shark_scale(value: Any, default: int = DEFAULT_SHARK_SCALE_PCT) -> int:
    """Coerce a 🦈 Shark Scale value to an INTEGER percentage in 0-100.

    ``shark_scale_pct`` is stored as a whole percentage (``25`` == 25%), NOT a
    fraction like the allocation columns. The value is clamped to the documented
    band so junk input (``None``, ``"n/a"``, ``250``, ``-5``) can never widen the
    sizing multiplier past 100% or invert it below zero. Fails soft to
    ``default`` on anything unparseable.
    """
    if value is None or isinstance(value, bool):
        return default
    try:
        numeric = float(str(value).strip().rstrip("%"))
    except (TypeError, ValueError):
        return default
    # Tolerate a fraction supplied by a caller that read the alloc columns
    # (``0.25`` means 25%, never 0.25%).
    if 0.0 < numeric <= 1.0:
        numeric *= 100.0
    return int(max(MIN_SHARK_SCALE_PCT, min(MAX_SHARK_SCALE_PCT, round(numeric))))


def _coerce_shark_hourly_scale(
    value: Any, default: int = DEFAULT_SHARK_HOURLY_SCALE_PCT
) -> int:
    """Coerce a 🦈 Shark 1H SUB-SCALE value to an INTEGER percentage in 0-100.

    Same clamping rules as :func:`_coerce_shark_scale` (tolerates ``"25%"`` and a
    ``0.25`` fraction) but fails soft to the 1H trial default (10%) instead of the
    15m default, so a junk read can never silently promote the brand-new 1H lane.
    """
    return _coerce_shark_scale(value, default)


def _row_to_config(row: sqlite3.Row) -> WalletConfig:
    return WalletConfig(
        account_key=str(row["account_key"]),
        telegram_user_id=(
            int(row["telegram_user_id"]) if row["telegram_user_id"] is not None else None
        ),
        telegram_username=row["telegram_username"],
        bot_enabled=bool(row["bot_enabled"]),
        locked_reserve_pct=float(row["locked_reserve_pct"]),
        standard_alloc_pct=float(row["standard_alloc_pct"]),
        experimental_alloc_pct=float(row["experimental_alloc_pct"]),
        longshot_alloc_pct=float(_row_value(row, "longshot_alloc_pct", 0.15)),
        base_unit_pct=float(row["base_unit_pct"]),
        whale_1h_alloc_pct=float(
            _row_value(row, "whale_1h_alloc_pct", DEFAULT_WHALE_1H_ALLOC_PCT)
        ),
        whale_hourly_enabled=bool(int(_row_value(row, "whale_hourly_enabled", 0) or 0)),
        shark_bot_enabled=bool(int(_row_value(row, "shark_bot_enabled", 0) or 0)),
        shark_hourly_enabled=bool(int(_row_value(row, "shark_hourly_enabled", 0) or 0)),
        shark_scale_pct=_coerce_shark_scale(_row_value(row, "shark_scale_pct", 25)),
        shark_hourly_scale_pct=_coerce_shark_hourly_scale(
            _row_value(row, "shark_hourly_scale_pct", DEFAULT_SHARK_HOURLY_SCALE_PCT)
        ),
        shark_personality=str(_row_value(row, "shark_personality", "deckhand")),
        trade_btc=bool(int(_row_value(row, "trade_btc", 1))),
        trade_eth=bool(int(_row_value(row, "trade_eth", 1))),
        trade_sol=bool(int(_row_value(row, "trade_sol", 1))),
        trade_xrp=bool(int(_row_value(row, "trade_xrp", 0))),
        trade_gold=bool(int(_row_value(row, "trade_gold", 0))),
        maker_only_mode=bool(int(_row_value(row, "maker_only_mode", 0))),
        strict_price_band=bool(int(_row_value(row, "strict_price_band", 0))),
        late_window_guard=bool(int(_row_value(row, "late_window_guard", 0))),
        kraken_enabled=bool(int(_row_value(row, "kraken_enabled", 0) or 0)),
        kraken_wager_floor_usd=float(_row_value(row, "kraken_wager_floor_usd", 150.0)),
        kraken_wager_ceiling_usd=float(_row_value(row, "kraken_wager_ceiling_usd", 500.0)),
        kraken_alloc_pct=float(_row_value(row, "kraken_alloc_pct", 0.10)),
        kraken_hourly_outside_wallet=bool(
            int(_row_value(row, "kraken_hourly_outside_wallet", 0) or 0)
        ),
        high_water_bankroll_cents=int(row["high_water_bankroll_cents"]),
        updated_at=str(row["updated_at"]),
    )


def _validated_patch(fields: dict[str, Any]) -> dict[str, Any]:
    """Clamp and whitelist personalization fields before they reach SQL."""
    patch: dict[str, Any] = {}
    if "bot_enabled" in fields and fields["bot_enabled"] is not None:
        patch["bot_enabled"] = 1 if bool(fields["bot_enabled"]) else 0
    if "whale_hourly_enabled" in fields and fields["whale_hourly_enabled"] is not None:
        patch["whale_hourly_enabled"] = 1 if bool(fields["whale_hourly_enabled"]) else 0
    # 🦈 SHARK BOT switches — both stored as 0/1 INTEGER, both default OFF.
    if "shark_bot_enabled" in fields and fields["shark_bot_enabled"] is not None:
        patch["shark_bot_enabled"] = 1 if bool(fields["shark_bot_enabled"]) else 0
    if "shark_hourly_enabled" in fields and fields["shark_hourly_enabled"] is not None:
        patch["shark_hourly_enabled"] = 1 if bool(fields["shark_hourly_enabled"]) else 0
    # 🦈 SHARK SCALE — an INTEGER percentage clamped to 0-100 (not a fraction).
    if "shark_scale_pct" in fields and fields["shark_scale_pct"] is not None:
        patch["shark_scale_pct"] = _coerce_shark_scale(fields["shark_scale_pct"])
    # 🦈 SHARK 1H SUB-SCALE — the separate trial percentage for the 1-hour lane.
    if "shark_hourly_scale_pct" in fields and fields["shark_hourly_scale_pct"] is not None:
        patch["shark_hourly_scale_pct"] = _coerce_shark_hourly_scale(
            fields["shark_hourly_scale_pct"]
        )
    # 🦈 SHARK PERSONALITY — normalize to a canonical key (turtle/deckhand/hunter/blood).
    if "shark_personality" in fields and fields["shark_personality"]:
        from btc_edge.kings_picks.shark_personalities import normalize_key

        patch["shark_personality"] = normalize_key(fields["shark_personality"])
    # Per-account asset toggles + risk guardrails (0/1 INTEGER columns).
    for name in (
        "trade_btc",
        "trade_eth",
        "trade_sol",
        "trade_xrp",
        "trade_gold",
        "maker_only_mode",
        "strict_price_band",
        "late_window_guard",
        "kraken_enabled",
        "kraken_hourly_outside_wallet",
    ):
        if name in fields and fields[name] is not None:
            patch[name] = 1 if bool(fields[name]) else 0
    if "telegram_user_id" in fields:
        uid = fields["telegram_user_id"]
        patch["telegram_user_id"] = None if uid is None else int(uid)
    if "telegram_username" in fields:
        username = fields["telegram_username"]
        patch["telegram_username"] = None if username is None else str(username)
    for name, low, high in (
        ("locked_reserve_pct", MIN_LOCKED_RESERVE_PCT, MAX_LOCKED_RESERVE_PCT),
        ("standard_alloc_pct", MIN_ALLOC_PCT, MAX_ALLOC_PCT),
        ("experimental_alloc_pct", MIN_ALLOC_PCT, MAX_ALLOC_PCT),
        ("longshot_alloc_pct", MIN_ALLOC_PCT, MAX_ALLOC_PCT),
        ("base_unit_pct", MIN_BASE_UNIT_PCT, MAX_BASE_UNIT_PCT),
        # 🕒 1H WHALE LANE SCALING accepts 0 (0.05 floor does NOT apply) so the
        # operator can explicitly disable the override and fall back to the 15m band.
        ("whale_1h_alloc_pct", 0.0, MAX_ALLOC_PCT),
        # 🐙 KRAKEN — wager bounds (dollars) and the tradable-pool slice fraction.
        ("kraken_wager_floor_usd", 1.0, 5000.0),
        ("kraken_wager_ceiling_usd", 1.0, 5000.0),
        ("kraken_alloc_pct", 0.0, MAX_ALLOC_PCT),
    ):
        if name in fields and fields[name] is not None:
            patch[name] = _clamp(float(fields[name]), low, high)
    if "high_water_bankroll_cents" in fields and fields["high_water_bankroll_cents"] is not None:
        patch["high_water_bankroll_cents"] = max(0, int(fields["high_water_bankroll_cents"]))
    return patch


# --- process-wide singletons ------------------------------------------------
_WALLET_STORE: WalletConfigStore | None = None
_SCORE_STORE: WhaleScoreLedgerStore | None = None
_STORE_LOCK = threading.Lock()


def get_wallet_config_store(path: str | Path = DEFAULT_WALLET_DB_PATH) -> WalletConfigStore:
    """Process-wide wallet-config store (created lazily, thread-safe)."""
    global _WALLET_STORE
    with _STORE_LOCK:
        if _WALLET_STORE is None:
            _WALLET_STORE = WalletConfigStore(path)
        return _WALLET_STORE


def get_whale_score_store(path: str | Path = DEFAULT_WALLET_DB_PATH) -> WhaleScoreLedgerStore:
    """Process-wide whale-score ledger store (created lazily, thread-safe)."""
    global _SCORE_STORE
    with _STORE_LOCK:
        if _SCORE_STORE is None:
            _SCORE_STORE = WhaleScoreLedgerStore(path)
        return _SCORE_STORE


def reset_wallet_stores() -> None:
    """Drop the process-wide singletons (tests / hot reload)."""
    global _WALLET_STORE, _SCORE_STORE
    with _STORE_LOCK:
        if _WALLET_STORE is not None:
            _WALLET_STORE.close()
            _WALLET_STORE = None
        if _SCORE_STORE is not None:
            _SCORE_STORE.close()
            _SCORE_STORE = None


def seed_account_defaults(store: WalletConfigStore, account_key: str) -> WalletConfig:
    """Insert ``account_key``'s seeded row if absent, else return the live row.

    The schema defaults (0% lock / 50% standard) are wrong for BOTH accounts, so
    the first insert must carry the per-account seed values from
    :data:`ACCOUNT_DEFAULTS`. Existing rows are never overwritten — an operator's
    Telegram personalization always wins.
    """
    key = str(account_key).strip().upper()
    existing = store.get(key)
    if existing is not None:
        return existing
    defaults = ACCOUNT_DEFAULTS.get(key, {})
    store.get_or_create(
        key,
        defaults=defaults or None,
    )
    return store.get_or_create(key)


def ensure_wallet_configs(
    account_keys: tuple[str, ...] = ACCOUNT_KEYS,
    path: str | Path = DEFAULT_WALLET_DB_PATH,
) -> list[WalletConfig]:
    """Materialise + seed the wallet-config rows so the locked math is always armed.

    Called once at engine startup (and by the Telegram wallet menu) so both
    accounts always have a persisted personalization row with the documented
    defaults: ADMIN ``bot_enabled=1, locked=0.0, std=1.0, exp=0.5`` and PARTNER
    ``bot_enabled=1, locked=0.40, std=0.50, exp=0.25``. Idempotent — existing rows
    are returned untouched, so an operator's personalization is never clobbered.
    """
    store = get_wallet_config_store(path)
    return [seed_account_defaults(store, key) for key in account_keys]


def contracts_for(
    sizing: SizingPlan,
    price_cents: Any,
    *,
    min_contracts: int = 1,
    require_bot_enabled: bool = True,
) -> int:
    """Convert a locked-bankroll ``SizingPlan`` into an integer contract count.

    The locked reserve is a FLOOR, so the wager may only ever be spent from the
    cash ABOVE it. When an account can afford at least one contract above its
    vault floor, a call must never round down to zero: ``min_contracts`` (default
    1) is enforced whenever the bot is enabled and the tier allocation is
    positive. The floor is still strictly respected — the minimum is only
    granted when ``available_cash_cents`` (or the wager itself) can cover it.
    """
    try:
        price = int(round(float(price_cents)))
    except (TypeError, ValueError):
        return 0
    if price <= 0:
        return 0
    if require_bot_enabled and not sizing.bot_enabled:
        return 0
    if sizing.tier_alloc_pct <= 0.0:
        return 0

    wager = int(max(0, sizing.wager_cents))
    # The real cash above the vault floor is the hard ceiling on this call.
    ceiling = wager
    if sizing.available_cash_cents is not None:
        ceiling = min(ceiling, int(max(0, sizing.available_cash_cents)))
    contracts = ceiling // price

    if contracts >= 1:
        return contracts
    # 1-contract minimum: only when the cash above the locked floor can pay for it.
    floor_contracts = max(0, int(min_contracts))
    if floor_contracts <= 0:
        return 0
    affordable_cents = wager
    if sizing.available_cash_cents is not None:
        affordable_cents = min(affordable_cents, int(max(0, sizing.available_cash_cents)))
    if affordable_cents >= price:
        return floor_contracts
    return 0


# A wallet is in "100% REBUILD MODE" when the vault is fully unlocked AND the
# base unit is the full band: every available dollar is earmarked for the next
# Whale Call. The automated Hourly Sniper consults this so it can never compete
# with a rebuild for the same cash.
REBUILD_MODE_UNIT_PCT = 1.0


def rebuild_mode_active(
    account_key: str = ADMIN_ACCOUNT_KEY,
    path: str | Path = DEFAULT_WALLET_DB_PATH,
) -> bool:
    """True when ``account_key`` is running 100% REBUILD MODE.

    Rebuild Mode = bot enabled AND no locked vault floor AND the full base unit.
    The Hourly BTC Sniper reads this to hard-pause while a whale rebuild is in
    flight, so the automated lane can never steal cash that an incoming Whale
    Call is about to compound.

    Returns ``False`` on any read failure: a DB blip must never be the reason a
    lane is silently disabled. The Hourly engine still fails closed on its OWN
    equity gate (unknown equity -> zero size), so safety never depends on this.
    """
    try:
        cfg = get_wallet_config_store(path).get(account_key)
    except Exception as exc:  # noqa: BLE001 - a DB blip must not raise here
        logger.debug("rebuild_mode_active(%s) failed: %s", account_key, exc)
        return False
    if cfg is None:
        return False
    try:
        return (
            bool(cfg.bot_enabled)
            and float(cfg.locked_reserve_pct) <= 0.0
            and float(cfg.base_unit_pct) >= REBUILD_MODE_UNIT_PCT
        )
    except (TypeError, ValueError):
        return False


def whale_hourly_enabled(
    account_key: str = ADMIN_ACCOUNT_KEY,
    path: str | Path = DEFAULT_WALLET_DB_PATH,
) -> bool:
    """True only when the operator has ARMED 🕒 WHALE 1H CALLS.

    The whale lane defaults to 15-minute ``KXBTC15M`` calls ONLY. An hourly
    ``KXBTCD`` Whale Call is skipped for BOTH wallets unless this returns True.

    Fails CLOSED (``False``) on any read failure: a DB blip must never be the
    reason an hourly order fires while the operator believes the lane is OFF.
    """
    try:
        cfg = get_wallet_config_store(path).get_or_create(account_key)
    except Exception as exc:  # noqa: BLE001 - fail closed, never raise into a trade path
        logger.debug("whale_hourly_enabled(%s) failed: %s", account_key, exc)
        return False
    try:
        return bool(cfg.whale_hourly_enabled)
    except (TypeError, ValueError):
        return False


def shark_bot_enabled(
    account_key: str = ADMIN_ACCOUNT_KEY,
    path: str | Path = DEFAULT_WALLET_DB_PATH,
) -> bool:
    """True only when the operator has ARMED the 🦈 SHARK BOT 15m engine.

    The Shark Bot is our OWN automated engine and is fully independent of the
    🐋 Whale Watch lane. It defaults to OFF, so an upgraded production DB never
    starts auto-firing our own signals without an explicit operator tap.

    Fails CLOSED (``False``) on any read failure: a DB blip must never be the
    reason an order fires while the operator believes the Shark Bot is OFF.
    """
    try:
        cfg = get_wallet_config_store(path).get_or_create(account_key)
    except Exception as exc:  # noqa: BLE001 - fail closed, never raise into a trade path
        logger.warning("shark_bot_enabled(%s) failed: %s", account_key, exc)
        return False
    try:
        return bool(cfg.shark_bot_enabled)
    except (TypeError, ValueError):
        return False


def get_shark_personality(
    account_key: str = ADMIN_ACCOUNT_KEY,
    path: str | Path = DEFAULT_WALLET_DB_PATH,
) -> str:
    """Current 🦈 Shark personality key for ``account_key`` (default ``deckhand``).

    Fails SOFT to the balanced personality so a DB blip, a legacy row, or a null
    ``shark_personality`` never crashes the trade path or bypasses a risk floor.
    """
    from btc_edge.kings_picks.shark_personalities import normalize_key

    try:
        cfg = get_wallet_config_store(path).get_or_create(account_key)
        return normalize_key(getattr(cfg, "shark_personality", None))
    except Exception as exc:  # noqa: BLE001 - fail soft to a safe default
        logger.warning("get_shark_personality(%s) failed: %s", account_key, exc)
        return "deckhand"


def shark_hourly_enabled(
    account_key: str = ADMIN_ACCOUNT_KEY,
    path: str | Path = DEFAULT_WALLET_DB_PATH,
) -> bool:
    """True only when the operator has ARMED the 🦈 SHARK 1H engine.

    This switch is COMPLETELY SEPARATE from ``whale_hourly_enabled``: arming the
    whale 1H lane must never arm the Shark 1H lane and vice versa. Defaults to
    OFF and fails CLOSED on any read failure.
    """
    try:
        cfg = get_wallet_config_store(path).get_or_create(account_key)
    except Exception as exc:  # noqa: BLE001 - fail closed, never raise into a trade path
        logger.warning("shark_hourly_enabled(%s) failed: %s", account_key, exc)
        return False
    try:
        return bool(cfg.shark_hourly_enabled)
    except (TypeError, ValueError):
        return False


def get_shark_scale_pct(
    account_key: str = ADMIN_ACCOUNT_KEY,
    path: str | Path = DEFAULT_WALLET_DB_PATH,
) -> int:
    """Current 🦈 Shark Scale percentage for ``account_key`` (0-100 INTEGER).

    Fails soft to :data:`DEFAULT_SHARK_SCALE_PCT` (25) on any read failure — a
    DB blip must never silently promote the scaling multiplier to 100%.
    """
    try:
        cfg = get_wallet_config_store(path).get_or_create(account_key)
    except Exception as exc:  # noqa: BLE001 - a DB blip must not raise here
        logger.debug("get_shark_scale_pct(%s) failed: %s", account_key, exc)
        return DEFAULT_SHARK_SCALE_PCT
    return _coerce_shark_scale(cfg.shark_scale_pct)


def shark_scale_multiplier(
    account_key: str = ADMIN_ACCOUNT_KEY,
    path: str | Path = DEFAULT_WALLET_DB_PATH,
) -> float:
    """🦈 Shark Scale as a sizing multiplier in ``0.0 .. 1.0``.

    Standard position sizing is multiplied by this when the Shark Bot is armed.
    ``25`` -> ``0.25``, ``100`` -> ``1.0``. Fails soft to the 25% default.
    """
    return get_shark_scale_pct(account_key, path) / 100.0


def get_shark_hourly_scale_pct(
    account_key: str = ADMIN_ACCOUNT_KEY,
    path: str | Path = DEFAULT_WALLET_DB_PATH,
) -> int:
    """Current 🦈 Shark 1H SUB-SCALE percentage for ``account_key`` (0-100 INTEGER).

    This is the TRIAL dial for the 1-hour lane ONLY — separate from the 15m
    ``shark_scale_pct``. Fails soft to :data:`DEFAULT_SHARK_HOURLY_SCALE_PCT`
    (10) on any read failure so a DB blip can never promote the brand-new lane.
    """
    try:
        cfg = get_wallet_config_store(path).get_or_create(account_key)
    except Exception as exc:  # noqa: BLE001 - a DB blip must not raise here
        logger.debug("get_shark_hourly_scale_pct(%s) failed: %s", account_key, exc)
        return DEFAULT_SHARK_HOURLY_SCALE_PCT
    return _coerce_shark_hourly_scale(cfg.shark_hourly_scale_pct)


def shark_hourly_scale_multiplier(
    account_key: str = ADMIN_ACCOUNT_KEY,
    path: str | Path = DEFAULT_WALLET_DB_PATH,
) -> float:
    """🦈 Shark 1H SUB-SCALE as a sizing multiplier in ``0.0 .. 1.0``.

    The 1-hour lane multiplies its base stake by this on every order, so the
    Telegram percentage is a real position-size control: ``5`` -> ``0.05``,
    ``100`` -> ``1.0``. Fails soft to the 10% trial default.
    """
    return get_shark_hourly_scale_pct(account_key, path) / 100.0


def asset_enabled(cfg: WalletConfig, asset: Any) -> bool:
    """True when ``cfg`` trades ``asset`` (BTC/ETH/SOL/XRP/GOLD)."""
    column = _asset_column(asset)
    return bool(getattr(cfg, column, False)) if column else False


def enabled_assets(cfg: WalletConfig) -> list[str]:
    """The asset tokens ``cfg`` currently trades, in canonical order."""
    return [asset for asset in TRADABLE_ASSETS if asset_enabled(cfg, asset)]


def ticker_for_asset(asset: Any) -> str:
    """Kalshi series ticker for an asset token (``BTC`` -> ``KXBTC15M``)."""
    return ASSET_TICKERS.get(str(asset or "").strip().upper(), "")


def asset_for_ticker(ticker: Any) -> str:
    """Asset token for a Kalshi series ticker (``KXETH15M...`` -> ``ETH``)."""
    t = str(ticker or "").strip().upper()
    for asset in TRADABLE_ASSETS:
        if t.startswith(ASSET_TICKERS[asset]):
            return asset
    return ""


def any_account_wants_asset(
    asset: Any, path: str | Path = DEFAULT_WALLET_DB_PATH
) -> bool:
    """True when at least one armed account trades ``asset``.

    The early-signal filter: when False, the engine skips orderbook/model
    evaluation for ``asset`` entirely (saving rate-limit tokens). Fails OPEN on
    a DB read error so a transient blip can never silently drop a live signal.
    """
    try:
        store = get_wallet_config_store(path)
        for cfg in store.list_all():
            if bool(cfg.shark_bot_enabled) and asset_enabled(cfg, asset):
                return True
    except Exception as exc:  # noqa: BLE001 - fail open, never drop a signal
        logger.warning("any_account_wants_asset(%s) failed: %s", asset, exc)
        return True
    return False


def dual_scorecard_text(
    path: str | Path = DEFAULT_WALLET_DB_PATH,
    account_keys: tuple[str, ...] = ACCOUNT_KEYS,
) -> str:
    """Combined ADMIN + PARTNER whale scorecard block (whale-group safe)."""
    store = get_whale_score_store(path)
    blocks = [store.scorecard(key).text() for key in account_keys]
    return "\n\n".join(blocks)


SETTLEMENT_HRULE = "━━━━━━━━━━━━━━━━━━━━━━"


def _as_int(value: Any, default: int = 0) -> int:
    """Coerce ``value`` to an int without ever raising on junk input."""
    try:
        return int(round(float(value)))
    except (TypeError, ValueError):
        return default


def _settlement_vault(
    account_key: str,
    config_store: WalletConfigStore | None,
    bankroll_cents: int,
) -> tuple[int, int, float]:
    """Resolve ``(locked_cents, tradable_cents, lock_pct)`` for one account.

    Uses the SAME high-water floor as :meth:`WalletConfigStore.compute_sizing` so
    the card's vault balance can never under-report the reserve.
    """
    cfg: WalletConfig | None = None
    if config_store is not None:
        try:
            cfg = config_store.get_or_create(account_key)
        except Exception:  # noqa: BLE001 - the settlement card must always render
            cfg = None
    bankroll = max(0, int(bankroll_cents))
    if cfg is None:
        return 0, bankroll, 0.0
    pct = float(cfg.locked_reserve_pct)
    peak = max(cfg.high_water_bankroll_cents, bankroll)
    locked = max(round(bankroll * pct), round(peak * pct))
    locked = min(int(locked), bankroll)
    return locked, max(0, bankroll - locked), pct


def _scorecard_for(account_key: str, ledger: WhaleScoreLedgerStore | None) -> Scorecard:
    """Live scorecard for ``account_key`` (empty when no ledger is supplied)."""
    if ledger is None:
        return Scorecard(account_key=account_key)
    try:
        return ledger.scorecard(account_key)
    except Exception:  # noqa: BLE001 - the settlement card must always render
        return Scorecard(account_key=account_key)


def format_dual_settlement_card(
    call_title: str,
    outcomes: Any,
    *,
    bankroll_by_account: Mapping[str, Any] | None = None,
    config_store: WalletConfigStore | None = None,
    ledger: WhaleScoreLedgerStore | None = None,
) -> str:
    """Render the post-settlement celebration card for BOTH whale accounts.

    ``outcomes`` accepts either shape:

    * the row list returned by :meth:`WhaleScoreLedgerStore.settle_ticker`
      (``call_id``, ``account_key``, ``won``, ``pnl_cents``), or
    * a mapping keyed by account with richer fields (``net_pnl_cents``,
      ``contracts``, ``lock_pct``, ``locked_cents``, ``tradable_cents``,
      ``wins``, ``losses``, ``cum_pnl_cents``).

    Anything missing is derived from ``config_store`` (locked-vault balance) and
    ``ledger`` (W-L record / session P&L), so the card always shows both accounts'
    P&L, W-L record and vault balances with the 🔥 / 💰 outcome emojis.
    """
    title = str(call_title or "whale call").strip() or "whale call"
    bankrolls: Mapping[str, Any] = bankroll_by_account or {}
    entries: list[dict[str, Any]] = []

    def _add_entry(account: str, data: Any) -> None:
        key = str(account or "").strip().upper()
        if not key:
            return
        info: Mapping[str, Any] = data if isinstance(data, Mapping) else {}
        pnl = _as_int(info.get("net_pnl_cents", info.get("pnl_cents", 0)))
        contracts = _as_int(info.get("contracts", 0))
        lock_pct = info.get("lock_pct")
        locked_cents = info.get("locked_cents")
        tradable_cents = info.get("tradable_cents")
        if lock_pct is None or locked_cents is None or tradable_cents is None:
            derived_locked, derived_tradable, derived_pct = _settlement_vault(
                key, config_store, _as_int(bankrolls.get(key, 0))
            )
            locked_cents = derived_locked if locked_cents is None else locked_cents
            tradable_cents = derived_tradable if tradable_cents is None else tradable_cents
            lock_pct = derived_pct if lock_pct is None else lock_pct
        wins = info.get("wins")
        losses = info.get("losses")
        cum = info.get("cum_pnl_cents")
        if wins is None or losses is None or cum is None:
            card = _scorecard_for(key, ledger)
            wins = card.won_calls if wins is None else wins
            losses = card.lost_calls if losses is None else losses
            cum = card.net_pnl_cents if cum is None else cum
        entries.append(
            {
                "account_key": key,
                "net_pnl_cents": pnl,
                "contracts": contracts,
                "lock_pct": float(lock_pct or 0.0),
                "locked_cents": _as_int(locked_cents),
                "tradable_cents": _as_int(tradable_cents),
                "wins": _as_int(wins),
                "losses": _as_int(losses),
                "cum_pnl_cents": _as_int(cum),
            }
        )

    if isinstance(outcomes, Mapping):
        for account, data in outcomes.items():
            _add_entry(str(account), data)
    else:
        for row in outcomes or ():
            if isinstance(row, Mapping):
                _add_entry(str(row.get("account_key") or ""), row)

    if not entries:
        return f"{SETTLEMENT_HRULE}\n🧊 📉 THE BLACK PEARL SETTLEMENT: no account rows for {title}"

    pnls = [entry["net_pnl_cents"] for entry in entries]
    if any(p >= 5_000 for p in pnls):
        header = "🔥🔥🔥 💰💰💰 THE BLACK PEARL WHALE SMASH! 💰💰💰 🔥🔥🔥"
    elif any(p > 0 for p in pnls):
        header = "🔥 💰 THE BLACK PEARL WINNER SETTLED 💰 🔥"
    else:
        header = "🧊 📉 THE BLACK PEARL SETTLEMENT UPDATE"

    lines = [header, f"🎯 Call: {title}", SETTLEMENT_HRULE]
    for entry in entries:
        pnl = entry["net_pnl_cents"]
        usd = pnl / 100.0
        if pnl > 0:
            badge = "🔥💰"
        elif entry["contracts"] == 0:
            badge = "⏸️"
        else:
            badge = "📉"
        # Losses must render as "-$18.00", never "$-18.00".
        pnl_text = f"-${abs(usd):.2f}" if pnl < 0 else f"+${usd:.2f}"
        cum_cents = entry["cum_pnl_cents"]
        cum_text = (
            f"-${abs(cum_cents) / 100:,.2f}"
            if cum_cents < 0
            else f"+${cum_cents / 100:,.2f}"
        )
        lines.append(
            f"👤 {entry['account_key']}: {pnl_text} {badge} "
            f"({entry['contracts']}x)\n"
            f"   🔒 Vault Lock ({entry['lock_pct'] * 100:.0f}%): "
            f"${entry['locked_cents'] / 100:,.2f} | "
            f"Tradable: ${entry['tradable_cents'] / 100:,.2f}\n"
            f"   📊 Score: {entry['wins']}W-{entry['losses']}L | "
            f"Session: {cum_text}"
        )
    return "\n".join(lines)


def call_scale(signal: Any, price: Any = None) -> float:
    """Scale factor (0..1) for a whale call — calibrated + age-decayed confidence.

    ``p_win`` is the whale-stated win probability. A missing / invalid ``p_win``
    falls back to a full 100% unit (no calibration, no decay) so a call without a
    stated probability is never shrunk. When ``p_win`` IS present it is calibrated
    toward the empirical price-bucket win rate (when ``price`` is supplied) and
    decayed by signal age — a stale call fires SMALLER, never larger (clock jitter
    / negative age is clamped to zero so the decay can never invert).

    Source win-rate weighting applies when the signal carries a ``source_win_rate``
    with a positive ``source_samples``; a missing / zero-history source falls back
    to the empirical calibration with no penalty. Pure and in-memory — no I/O.
    """
    p_win = getattr(signal, "p_win", None)
    try:
        value = float(p_win)
    except (TypeError, ValueError):
        value = None
    if value is None or not math.isfinite(value) or not 0.0 < value <= 1.0:
        return 1.0

    try:
        px = float(price)
    except (TypeError, ValueError):
        px = 0.5
    if not math.isfinite(px) or not 0.0 < px < 1.0:
        px = 0.5

    from btc_edge.strategies.altcoin_gate import signal_age_sec, signal_confidence

    return signal_confidence(
        value,
        px,
        source_win_rate=getattr(signal, "source_win_rate", None),
        source_samples=getattr(signal, "source_samples", 0),
        signal_age_sec=signal_age_sec(getattr(signal, "timestamp", None)),
    )


# --------------------------------------------------------------------------- #
# 🐙 Kraken (rebranded Squid) module-level helpers
# --------------------------------------------------------------------------- #

# 🐙 KRAKEN wager-bounds presets: label-key -> (floor_usd, ceiling_usd).
# ``standard`` is the default (matches the $150-$500 WalletConfig defaults).
KRAKEN_BOUNDS_PRESETS: dict[str, tuple[float, float]] = {
    "conservative": (150.0, 300.0),
    "standard": (150.0, 500.0),
    "aggressive": (300.0, 500.0),
}


def kraken_bounds_key(floor_usd: Any, ceiling_usd: Any) -> str:
    """Resolve a stored ``(floor, ceiling)`` pair back to its preset key.

    Returns ``"custom"`` when the stored bounds don't match any preset (e.g. a
    hand-set value), and ``"standard"`` on unparseable input.
    """
    try:
        f = float(floor_usd)
        c = float(ceiling_usd)
    except (TypeError, ValueError):
        return "standard"
    for key, (pf, pc) in KRAKEN_BOUNDS_PRESETS.items():
        if f == pf and c == pc:
            return key
    return "custom"


def kraken_enabled(
    account_key: str = ADMIN_ACCOUNT_KEY,
    path: str | Path = DEFAULT_WALLET_DB_PATH,
) -> bool:
    """True only when the operator has ARMED the 🐙 Kraken manual-trade mirror.

    Fails CLOSED (OFF) on any read failure — a DB blip must never silently arm the
    broadcast mirror.
    """
    try:
        cfg = get_wallet_config_store(path).get_or_create(account_key)
        return bool(cfg.kraken_enabled)
    except Exception as exc:  # noqa: BLE001 - fail closed
        logger.warning("kraken_enabled(%s) failed: %s", account_key, exc)
        return False


def kraken_wager_bounds(
    account_key: str = ADMIN_ACCOUNT_KEY,
    path: str | Path = DEFAULT_WALLET_DB_PATH,
) -> tuple[float, float]:
    """Current 🐙 Kraken wager ``(floor, ceiling)`` in USD, default ``($150, $500)``."""
    try:
        cfg = get_wallet_config_store(path).get_or_create(account_key)
        return float(cfg.kraken_wager_floor_usd), float(cfg.kraken_wager_ceiling_usd)
    except Exception as exc:  # noqa: BLE001 - fail soft to defaults
        logger.warning("kraken_wager_bounds(%s) failed: %s", account_key, exc)
        return 150.0, 500.0


def kraken_alloc_pct(
    account_key: str = ADMIN_ACCOUNT_KEY,
    path: str | Path = DEFAULT_WALLET_DB_PATH,
) -> float:
    """Current 🐙 Kraken tradable-pool slice fraction (default 0.10)."""
    try:
        cfg = get_wallet_config_store(path).get_or_create(account_key)
        return float(cfg.kraken_alloc_pct)
    except Exception as exc:  # noqa: BLE001 - fail soft to 0.10
        logger.warning("kraken_alloc_pct(%s) failed: %s", account_key, exc)
        return 0.10
