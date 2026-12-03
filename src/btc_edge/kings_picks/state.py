"""Thread-safe global flag + controller for the KingsPicks override mode."""

from __future__ import annotations

import json
import os
import threading
import time
from pathlib import Path
from typing import Any

DEFAULT_CONFIG_PATH = "data/kings_picks_config.json"

# Experimental ("Dropped Bomb") call gate defaults.
#   exp_mode       : "shadow" (default) | "micro" | "off"
#   exp_alloc_pct  : micro-allocation cap (% of equity) when exp_mode == "micro"
KINGS_EXP_ALLOCATION_PCT = 0.10
KINGS_EXP_MODE_DEFAULT = "shadow"
_EXP_MODES = {"shadow", "micro", "off"}


def _to_int(v: Any) -> int:
    try:
        return int(v)
    except (TypeError, ValueError):
        return 0


def _env_exp_mode() -> str:
    val = (os.getenv("KINGS_EXPERIMENTAL_MODE", "") or KINGS_EXP_MODE_DEFAULT).strip().lower()
    return val if val in _EXP_MODES else KINGS_EXP_MODE_DEFAULT


def _env_exp_alloc_pct() -> float:
    try:
        return float(os.getenv("KINGS_EXP_ALLOCATION_PCT", "") or KINGS_EXP_ALLOCATION_PCT)
    except (TypeError, ValueError):
        return KINGS_EXP_ALLOCATION_PCT


class KingsPicksConfig:
    """Persistent JSON store for KingsPicks credentials + settings.

    Loads from ``data/kings_picks_config.json``, falling back to ``.env`` for any
    key not present in the file. Managed entirely at runtime via Telegram commands
    (no manual ``.env`` edits).
    """

    def __init__(self, path: str | Path = DEFAULT_CONFIG_PATH) -> None:
        self.path = Path(path)
        self._lock = threading.RLock()
        self.data: dict[str, Any] = self._load()

    def _defaults(self) -> dict[str, Any]:
        return {
            "discord_token": os.getenv("DISCORD_BOT_TOKEN", "") or "",
            "channel_id": _to_int(os.getenv("KINGS_PICKS_CHANNEL_ID", "1561735559616012338")),
            "guild_id": _to_int(os.getenv("KINGS_PICKS_GUILD_ID", "1561726909103079455")),
            "allowed_channel_ids": [1561735559616012338, 1561735555895656494],
            "per_trade_usd": float(os.getenv("KINGS_PICKS_PER_TRADE_USD", "2.0") or "2.0"),
            "active": False,
            "baseline_min_pct": 0.10,
            "baseline_max_pct": 0.20,
            "kings_alloc_pct": 0.40,
            "sound_enabled": True,
            "sound_path": "data/im_rich_biatch00.mp3",
            "exp_mode": _env_exp_mode(),
            "exp_alloc_pct": _env_exp_alloc_pct(),
            # Direct Discord API polling is OFF by default. Pinging discord.com/api
            # from Python got our previous account suspended, so the ONLY safe
            # ingestion path is the local Firefox DOM bridge on 127.0.0.1:4555.
            "use_direct_discord_token": False,
            # Passive bridge rejects any DOM message older than this many seconds so
            # refreshing the Discord tab can never replay the whale book. 120s (2
            # min) covers the observed 45-50s bridge stalls without accepting a
            # genuinely dead call; replay protection is the persisted
            # ``discord_message_id`` claim, not this time floor.
            "bridge_max_age_seconds": 120.0,
            "whale_mode": False,
        }

    def _load(self) -> dict[str, Any]:
        if self.path.exists():
            try:
                with self.path.open("r", encoding="utf-8") as fh:
                    stored = json.load(fh)
                if isinstance(stored, dict):
                    merged = self._defaults()
                    merged.update(stored)
                    return merged
            except (json.JSONDecodeError, OSError):
                pass
        return self._defaults()

    def save(self) -> None:
        with self._lock:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            with self.path.open("w", encoding="utf-8") as fh:
                json.dump(self.data, fh, indent=2)

    def get(self, key: str, default: Any = None) -> Any:
        return self.data.get(key, default)

    def set(self, key: str, value: Any) -> None:
        with self._lock:
            self.data[key] = value
            self.save()

    @property
    def discord_token(self) -> str:
        return str(self.data.get("discord_token", "") or "")

    @property
    def channel_id(self) -> int:
        return _to_int(self.data.get("channel_id", 0))

    @property
    def guild_id(self) -> int:
        return _to_int(self.data.get("guild_id", 0))

    @property
    def use_direct_discord_token(self) -> bool:
        """True only when direct discord.com/api polling is explicitly enabled."""
        return bool(self.data.get("use_direct_discord_token", False))

    @property
    def bridge_max_age_seconds(self) -> float:
        """Maximum age (seconds) a bridged DOM message may have to be accepted."""
        try:
            return max(0.0, float(self.data.get("bridge_max_age_seconds", 120.0)))
        except (TypeError, ValueError):
            return 120.0

    @property
    def allowed_channel_ids(self) -> list[int]:
        """Channel allow-list; always includes ``channel_id`` when it is set."""
        raw = self.data.get("allowed_channel_ids") or []
        ids: list[int] = []
        for item in raw:
            value = _to_int(item)
            if value > 0 and value not in ids:
                ids.append(value)
        channel = self.channel_id
        if channel > 0 and channel not in ids:
            ids.insert(0, channel)
        return ids

    @property
    def per_trade_usd(self) -> float:
        try:
            return float(self.data.get("per_trade_usd", 2.0))
        except (TypeError, ValueError):
            return 2.0

    @property
    def active(self) -> bool:
        return bool(self.data.get("active", False))

    @property
    def has_credentials(self) -> bool:
        return bool(self.discord_token) and self.channel_id > 0

    @property
    def baseline_min_pct(self) -> float:
        try:
            return float(self.data.get("baseline_min_pct", 0.10))
        except (TypeError, ValueError):
            return 0.10

    @property
    def baseline_max_pct(self) -> float:
        try:
            return float(self.data.get("baseline_max_pct", 0.20))
        except (TypeError, ValueError):
            return 0.20

    @property
    def kings_alloc_pct(self) -> float:
        try:
            return float(self.data.get("kings_alloc_pct", 0.60))
        except (TypeError, ValueError):
            return 0.60

    @property
    def exp_mode(self) -> str:
        """Experimental call gate: ``shadow`` | ``micro`` | ``off``."""
        val = str(self.data.get("exp_mode", KINGS_EXP_MODE_DEFAULT)).strip().lower()
        return val if val in _EXP_MODES else KINGS_EXP_MODE_DEFAULT

    @property
    def exp_alloc_pct(self) -> float:
        try:
            v = float(self.data.get("exp_alloc_pct", KINGS_EXP_ALLOCATION_PCT))
        except (TypeError, ValueError):
            return KINGS_EXP_ALLOCATION_PCT
        return max(0.0, min(1.0, v))

    @property
    def sound_enabled(self) -> bool:
        return bool(self.data.get("sound_enabled", True))

    @property
    def sound_path(self) -> str:
        return str(self.data.get("sound_path", "data/im_rich_biatch00.mp3") or "")

    @property
    def whale_mode(self) -> bool:
        return bool(self.data.get("whale_mode", False))

    def is_live_trading_enabled(self) -> tuple[bool, str]:
        """Check if live trading is enabled based on system state.

        Returns:
            (enabled: bool, reason: str)

        Live trading is enabled when:
        1. whale_mode == True, OR
        2. baseline_min_pct >= 0.10 AND baseline_max_pct <= 0.30 (10-30% allocation mode)

        Otherwise, the system runs in SHADOW/PAPER-TRADING mode only.
        """
        if self.whale_mode:
            return True, "whale_mode enabled"

        min_pct = self.baseline_min_pct
        max_pct = self.baseline_max_pct

        # Check if in valid 10-30% allocation range
        if min_pct >= 0.10 and max_pct <= 0.30:
            return True, f"allocation mode {min_pct*100:.0f}-{max_pct*100:.0f}%"

        return False, (
            f"allocation {min_pct * 100:.0f}-{max_pct * 100:.0f}% outside 10-30% "
            "range AND whale_mode=False"
        )


class KingsPreemption:
    """Process-wide preemption lock: which 15m ticker a royal whale call owns.

    When a whale call is parsed, the current 15m ticker is locked for ~15 minutes;
    the baseline engine stands down for that ticker, then auto-resumes the moment
    the window rolls over (or the lock expires).
    """

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self.active_king_ticker: str | None = None
        self.preempted_until: float = 0.0
        self.last_order_status: str = ""
        self.last_order_id: str = ""
        self.last_wager_usd: float = 0.0

    def preempt(self, ticker: str, duration_seconds: float = 900.0) -> None:
        with self._lock:
            self.active_king_ticker = ticker
            self.preempted_until = time.time() + duration_seconds

    def clear(self) -> None:
        with self._lock:
            self.active_king_ticker = None
            self.preempted_until = 0.0

    def is_preempted(self, current_ticker: str | None) -> bool:
        """True if the baseline engine must stand down for ``current_ticker``.

        Auto-clears when the lock expires OR the ticker rolls over (auto-bounce).
        """
        with self._lock:
            if self.active_king_ticker is None:
                return False
            if time.time() >= self.preempted_until:
                self.active_king_ticker = None
                self.preempted_until = 0.0
                return False
            if current_ticker is not None and current_ticker != self.active_king_ticker:
                # The 15m window rolled over -> seamless auto-bounce.
                self.active_king_ticker = None
                self.preempted_until = 0.0
                return False
            return True


# Global singletons.
KINGS_PREEMPTION = KingsPreemption()

_SHARED_CONFIG: KingsPicksConfig | None = None


def set_kings_config(cfg: KingsPicksConfig) -> None:
    """Inject the process-wide KingsPicks config (used by the trading loop)."""
    global _SHARED_CONFIG
    _SHARED_CONFIG = cfg


def get_kings_config() -> KingsPicksConfig:
    """Return the shared KingsPicks config, creating a lazy singleton if needed."""
    global _SHARED_CONFIG
    if _SHARED_CONFIG is None:
        _SHARED_CONFIG = KingsPicksConfig()
    return _SHARED_CONFIG


def baseline_pct_bounds() -> tuple[float, float]:
    """(min_pct, max_pct) for the baseline engine's 10-20% dynamic sizing."""
    cfg = get_kings_config()
    return cfg.baseline_min_pct, cfg.baseline_max_pct


class KingsPicksController:
    """A process-wide, thread-safe on/off switch.

    When ``active`` is True the baseline 15m strategy must stand aside and order
    routing is diverted exclusively to the KingsPicks whale-follow engine.
    """

    def __init__(self) -> None:
        self._active = threading.Event()

    @property
    def active(self) -> bool:
        return self._active.is_set()

    def set_active(self, active: bool) -> None:
        if active:
            self._active.set()
        else:
            self._active.clear()

    def toggle(self) -> bool:
        if self._active.is_set():
            self._active.clear()
            return False
        self._active.set()
        return True


# Global singleton consumed by the Telegram toggle and the trading-loop guard.
KINGS_PICKS_ACTIVE = KingsPicksController()


def kings_picks_active() -> bool:
    return KINGS_PICKS_ACTIVE.active
