"""Windowed wallet scaler with a hard 35% reserve floor + 3-way control modes.

A hard capital manager evaluated at the start of every 15-minute window that
guarantees at least ``reserve_floor_pct`` of the wallet is preserved as an
untouchable reserve, scales the per-window bet dynamically, and exposes a manual
control-panel / Telegram override.

Modes: ``AUTO_SCALE`` (dynamic window scaling + loss-streak brake), ``MANUAL_USD``
(fixed $/window), ``MANUAL_PCT`` (fixed %/window) — all strictly clamped by the
35% reserve floor so the total committed across every lane can never breach it.
"""

from __future__ import annotations

from dataclasses import dataclass

RESERVE_FLOOR_PCT = 0.35
WINDOW_RISK_MIN = 0.15
WINDOW_RISK_MAX = 0.20
LOSS_STREAK_DAMPENER = 0.55

AUTO_SCALE = "AUTO_SCALE"
MANUAL_USD = "MANUAL_USD"
MANUAL_PCT = "MANUAL_PCT"
_VALID_MODES = (AUTO_SCALE, MANUAL_USD, MANUAL_PCT)


def _clamp(v: float, lo: float, hi: float) -> float:
    return max(lo, min(hi, v))


@dataclass(slots=True)
class WindowSnapshot:
    window_ts: int
    total_wallet_usd: float
    reserve_usd: float
    tradeable_usd: float


class WalletWindowScaler:
    """Hard per-window capital manager (fail-open: zero budget until a snapshot)."""

    def __init__(
        self,
        *,
        reserve_floor_pct: float = RESERVE_FLOOR_PCT,
        window_risk_min: float = WINDOW_RISK_MIN,
        window_risk_max: float = WINDOW_RISK_MAX,
        loss_streak_dampener: float = LOSS_STREAK_DAMPENER,
    ) -> None:
        self.reserve_floor_pct = reserve_floor_pct
        self.window_risk_min = window_risk_min
        self.window_risk_max = window_risk_max
        self.loss_streak_dampener = loss_streak_dampener

        self.mode: str = AUTO_SCALE
        self.manual_usd: float | None = None
        self.manual_pct: float | None = None

        self._window_ts: int | None = None
        self._total_wallet: float = 0.0
        self._committed: float = 0.0
        self._consecutive_losses: int = 0

    # -- window lifecycle ------------------------------------------------------

    def begin_window(self, window_ts: int, total_wallet_usd: float) -> None:
        """Snapshot the wallet at window start and reset committed notional."""
        self._window_ts = int(window_ts)
        self._total_wallet = max(0.0, float(total_wallet_usd))
        self._committed = 0.0

    @property
    def active(self) -> bool:
        return self._window_ts is not None and self._total_wallet > 0.0

    @property
    def reserve_usd(self) -> float:
        return self._total_wallet * self.reserve_floor_pct

    @property
    def tradeable_usd(self) -> float:
        """The 65% tradeable slice (hard ceiling for total committed)."""
        return max(0.0, self._total_wallet - self.reserve_usd)

    @property
    def committed_usd(self) -> float:
        return self._committed

    # -- sizing ----------------------------------------------------------------

    def window_budget(self, confidence: float = 1.0) -> float:
        """Per-window bet cap for a signal confidence (0..1), clamped to the slice."""
        if not self.active:
            return 0.0
        tradeable = self.tradeable_usd
        conf = _clamp(float(confidence), 0.0, 1.0)

        if self.mode == MANUAL_USD and self.manual_usd is not None:
            base = float(self.manual_usd)
        elif self.mode == MANUAL_PCT and self.manual_pct is not None:
            base = tradeable * float(self.manual_pct)
        else:  # AUTO_SCALE: 15-20% of tradeable, interpolated by confidence
            risk = self.window_risk_min + (self.window_risk_max - self.window_risk_min) * conf
            base = tradeable * risk

        if self._consecutive_losses > 0:
            base *= self.loss_streak_dampener ** self._consecutive_losses
        return min(base, tradeable)

    def max_window_budget(self) -> float:
        """The hard per-window cap (max confidence) that commit() enforces."""
        return self.window_budget(1.0)

    def can_commit(self, amount: float) -> bool:
        amount = float(amount)
        return self._committed + amount <= self.max_window_budget()

    def commit(self, amount: float) -> bool:
        """Commit ``amount`` against the window budget; False if it would breach."""
        amount = float(amount)
        if amount < 0 or not self.can_commit(amount):
            return False
        self._committed += amount
        return True

    def release(self, amount: float) -> None:
        self._committed = max(0.0, self._committed - float(amount))

    # -- loss streak -----------------------------------------------------------

    def record_outcome(self, won: bool) -> None:
        self._consecutive_losses = 0 if won else self._consecutive_losses + 1

    # -- control overrides -----------------------------------------------------

    def set_mode(self, mode: str, value: float | None = None) -> bool:
        """Switch mode; ``value`` is the fixed $ (MANUAL_USD) or % (MANUAL_PCT)."""
        mode = str(mode).strip().upper()
        if mode not in _VALID_MODES:
            return False
        self.mode = mode
        if mode == MANUAL_USD and value is not None:
            self.manual_usd = max(0.0, float(value))
        elif mode == MANUAL_PCT and value is not None:
            self.manual_pct = _clamp(float(value), 0.0, 1.0)
        return True

    def set_floor(self, pct: float) -> float:
        """Adjust the reserve floor % (clamped [0.0, 0.5]); returns the new value."""
        self.reserve_floor_pct = _clamp(float(pct), 0.0, 0.5)
        return self.reserve_floor_pct

    # -- telemetry -------------------------------------------------------------

    def banner(self) -> dict:
        return {
            "total_wallet_usd": round(self._total_wallet, 2),
            "reserve_floor_pct": round(self.reserve_floor_pct, 4),
            "locked_floor_usd": round(self.reserve_usd, 2),
            "tradeable_usd": round(self.tradeable_usd, 2),
            "committed_usd": round(self._committed, 2),
            "remaining_usd": round(max(0.0, self.tradeable_usd - self._committed), 2),
            "window_budget_usd": round(self.max_window_budget(), 2),
            "mode": self.mode,
            "consecutive_losses": self._consecutive_losses,
        }

    def banner_line(self) -> str:
        b = self.banner()
        return (
            f"15m Window Budget | Total ${b['total_wallet_usd']:.2f} | "
            f"Locked {b['reserve_floor_pct']:.0%} Floor ${b['locked_floor_usd']:.2f} | "
            f"Tradeable ${b['tradeable_usd']:.2f} | Committed ${b['committed_usd']:.2f} | "
            f"Mode {b['mode']}"
        )

