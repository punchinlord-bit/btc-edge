"""Longshot Flip engine — isolated 5¢-30¢ asymmetric lane for the Shark bot.

A dedicated, mathematically-grounded binary-flip detector that buys cheap Kalshi
YES/NO contracts ONLY when the spot is actively crossing the strike and the
digital fair value is far above the ask. It never chases blind lottery tickets:
every entry must clear a fair-value edge, an orderbook-sanity check, a
momentum-confirmation filter, and an independent micro-sizing budget.

Fully isolated behind ``SHARK_LONGSHOT_MODE=shadow|live`` (default ``shadow``) so
it logs paper fills + flip accuracy without risking a cent until verified. It is
NOT wired into the core 15m Shark lane's 10-20% sizing or the 60% royal wager;
it uses its own 2%-of-bankroll (fractional-Kelly, 3% cap) budget.

All math is pure Python/NumPy/math — zero LLM latency, zero network calls.
"""

from __future__ import annotations

import logging
import math
import os
from dataclasses import dataclass, field
from typing import Any

logger = logging.getLogger(__name__)

# --- config (env-driven with safe defaults) ---------------------------------
_DEFAULT = {
    "mode": "shadow",  # shadow | live
    "min_price": 0.05,
    "max_price": 0.30,
    "min_edge": 0.12,  # p_fair - ask - fee - slippage >= 0.12
    "max_spread": 0.08,  # reject dead/illiquid books
    "sizing_pct": 0.02,  # 2% of bankroll base sizing
    "kelly_fraction": 0.25,  # fractional Kelly multiplier
    "kelly_cap_pct": 0.03,  # hard 3% bankroll cap
    "max_dollars": 25.0,  # hard dollar cap per longshot
    "slippage": 0.02,  # 2c slippage buffer
    "final_seconds_block": 60.0,  # block entries in the final 60s unless crossing
    "velocity_lookback_seconds": 45.0,  # momentum confirmation window
    "velocity_frac": 0.50,
    "epsilon": 1e-6,
    "min_ticks": 3,
    "min_order_contracts": 2,
}


def _env_float(name: str, default: float) -> float:
    raw = os.getenv(name)
    if raw is None or raw.strip() == "":
        return default
    try:
        return float(raw)
    except ValueError:
        return default


def _env_str(name: str, default: str) -> str:
    raw = os.getenv(name)
    return raw.strip() if raw and raw.strip() else default

@dataclass(slots=True)
class LongshotFlipConfig:
    mode: str = "shadow"
    min_price: float = 0.05
    max_price: float = 0.30
    min_edge: float = 0.12
    max_spread: float = 0.08
    sizing_pct: float = 0.02
    kelly_fraction: float = 0.25
    kelly_cap_pct: float = 0.03
    max_dollars: float = 25.0
    slippage: float = 0.02
    final_seconds_block: float = 60.0
    velocity_lookback_seconds: float = 45.0
    velocity_frac: float = 0.50
    epsilon: float = 1e-6
    min_ticks: int = 3
    min_order_contracts: int = 2

    @classmethod
    def from_env(cls) -> "LongshotFlipConfig":
        return cls(
            mode=_env_str("SHARK_LONGSHOT_MODE", _DEFAULT["mode"]).strip().lower(),
            min_price=_env_float("SHARK_LONGSHOT_MIN_PRICE", _DEFAULT["min_price"]),
            max_price=_env_float("SHARK_LONGSHOT_MAX_PRICE", _DEFAULT["max_price"]),
            min_edge=_env_float("SHARK_LONGSHOT_MIN_EDGE", _DEFAULT["min_edge"]),
            max_spread=_env_float("SHARK_LONGSHOT_MAX_SPREAD", _DEFAULT["max_spread"]),
            sizing_pct=_env_float("SHARK_LONGSHOT_SIZING_PCT", _DEFAULT["sizing_pct"]),
            kelly_fraction=_env_float("SHARK_LONGSHOT_KELLY_FRACTION", _DEFAULT["kelly_fraction"]),
            kelly_cap_pct=_env_float("SHARK_LONGSHOT_KELLY_CAP_PCT", _DEFAULT["kelly_cap_pct"]),
            max_dollars=_env_float("SHARK_LONGSHOT_MAX_DOLLARS", _DEFAULT["max_dollars"]),
            slippage=_env_float("SHARK_LONGSHOT_SLIPPAGE", _DEFAULT["slippage"]),
            final_seconds_block=_env_float("SHARK_LONGSHOT_FINAL_SECONDS_BLOCK", _DEFAULT["final_seconds_block"]),
            velocity_lookback_seconds=_env_float("SHARK_LONGSHOT_VELOCITY_LOOKBACK", _DEFAULT["velocity_lookback_seconds"]),
            velocity_frac=_env_float("SHARK_LONGSHOT_VELOCITY_FRAC", _DEFAULT["velocity_frac"]),
            epsilon=_DEFAULT["epsilon"],
            min_ticks=int(_env_float("SHARK_LONGSHOT_MIN_TICKS", _DEFAULT["min_ticks"])),
            min_order_contracts=int(_env_float("SHARK_LONGSHOT_MIN_CONTRACTS", _DEFAULT["min_order_contracts"])),
        )

    @property
    def live(self) -> bool:
        return self.mode == "live"


# --- pure math ---------------------------------------------------------------


def digital_fair_prob(delta: float, sigma_rem: float) -> float:
    """Digital-option fair probability for a distance ``delta`` under vol ``sigma_rem``."""
    eps = 1e-6
    z = delta / max(abs(sigma_rem), eps)
    return 0.5 * (1.0 + math.erf(z / math.sqrt(2.0)))


def realized_vol_1m(recent_ticks: list[tuple[float, float]]) -> float:
    """Estimate 1-minute realized volatility from (timestamp, price) ticks."""
    ticks = [(float(t), float(p)) for t, p in recent_ticks if float(p) > 0]
    if len(ticks) < 2:
        return 0.0
    ticks.sort(key=lambda x: x[0])
    log_ret = []
    spans = []
    for (t0, p0), (t1, p1) in zip(ticks, ticks[1:]):
        dt = t1 - t0
        if dt <= 0:
            continue
        log_ret.append(math.log(p1 / p0))
        spans.append(dt)
    if not log_ret or not spans:
        return 0.0
    n = len(log_ret)
    mean = sum(log_ret) / n
    var = sum((r - mean) ** 2 for r in log_ret) / max(1, n - 1)
    std = math.sqrt(max(0.0, var))
    avg_dt = sum(spans) / len(spans)
    ticks_per_min = 60.0 / max(avg_dt, 0.001)
    return std * math.sqrt(max(0.0, ticks_per_min))


def spot_velocity(recent_ticks: list[tuple[float, float]], lookback_seconds: float) -> float:
    """Signed spot velocity (price units / second) over the lookback window."""
    ticks = [(float(t), float(p)) for t, p in recent_ticks if float(p) > 0]
    if len(ticks) < 2:
        return 0.0
    ticks.sort(key=lambda x: x[0])
    newest_t = ticks[-1][0]
    window_ticks = [x for x in ticks if newest_t - x[0] <= lookback_seconds]
    if len(window_ticks) < 2:
        window_ticks = ticks[-2:]
    (t0, p0), (t1, p1) = window_ticks[0], window_ticks[-1]
    dt = t1 - t0
    if dt <= 0:
        return 0.0
    return (p1 - p0) / dt


@dataclass(slots=True)
class LongshotDecision:
    approved: bool
    reason: str
    side: str  # up | down
    entry_price: float
    p_fair: float
    edge: float
    sigma_1m: float
    sigma_rem: float
    velocity: float
    contracts: int
    cost_dollars: float
    mode: str  # shadow | live
    details: dict[str, Any] = field(default_factory=dict)


class LongshotFlipEngine:
    """Self-contained longshot flip detector + sizer. No shared mutable state."""

    def __init__(self, config: LongshotFlipConfig | None = None) -> None:
        self.config = config or LongshotFlipConfig.from_env()

    def evaluate(
        self,
        *,
        spot: float,
        strike: float,
        t_rem_seconds: float,
        yes_ask: float,
        yes_bid: float,
        ask_size: float,
        recent_ticks: list[tuple[float, float]],
        bankroll: float,
        fee_est: float | None = None,
    ) -> LongshotDecision | None:
        """Return an approved ``LongshotDecision`` or ``None`` (no trade)."""
        cfg = self.config
        if not (cfg.min_price <= yes_ask <= cfg.max_price):
            return None
        spread = yes_ask - yes_bid
        if spread > cfg.max_spread or spread < 0:
            return None
        # Fee: Kalshi taker curve 0.07*p*(1-p), floored at 1c.
        fee = fee_est if fee_est is not None else max(0.01, 0.07 * yes_ask * (1.0 - yes_ask))

        delta = spot - strike
        sigma_1m = realized_vol_1m(recent_ticks)
        if sigma_1m <= 0:
            return None
        t_rem_min = max(t_rem_seconds / 60.0, 0.25)
        sigma_rem = sigma_1m * math.sqrt(t_rem_min)
        p_yes = digital_fair_prob(delta, sigma_rem)

        # Momentum/flip confirmation: spot must move TOWARD/THROUGH the strike.
        velocity = spot_velocity(recent_ticks, cfg.velocity_lookback_seconds)
        side = "up" if p_yes >= 0.5 else "down"
        if side == "up":
            if velocity <= 0:
                return None
            p_fair = p_yes
        else:
            if velocity >= 0:
                return None
            p_fair = 1.0 - p_yes

        entry_price = yes_ask if side == "up" else (1.0 - yes_bid)
        edge = p_fair - entry_price - fee - cfg.slippage
        if edge < cfg.min_edge:
            return None

        # Time-window guard: no entries in the final seconds unless crossing.
        if t_rem_seconds <= cfg.final_seconds_block:
            cross_imminent = abs(delta) <= sigma_rem * 0.5 and abs(velocity) * t_rem_seconds >= abs(delta)
            if not cross_imminent:
                return None

        contracts = self._size_contracts(entry_price, edge, bankroll)
        if contracts < cfg.min_order_contracts:
            return None
        if ask_size < contracts:
            return None

        return LongshotDecision(
            approved=True,
            reason="LONGSHOT_FLIP",
            side=side,
            entry_price=round(entry_price, 4),
            p_fair=round(p_fair, 4),
            edge=round(edge, 4),
            sigma_1m=round(sigma_1m, 6),
            sigma_rem=round(sigma_rem, 6),
            velocity=round(velocity, 6),
            contracts=contracts,
            cost_dollars=round(contracts * entry_price, 2),
            mode="live" if cfg.live else "shadow",
            details={"fee": round(fee, 4), "spread": round(spread, 4)},
        )

    def _size_contracts(self, entry_price: float, edge: float, bankroll: float) -> int:
        """Independent micro-sizing: 2% base, fractional-Kelly, hard 3% + $ cap."""
        cfg = self.config
        bankroll = max(0.0, float(bankroll))
        if bankroll <= 0:
            return 0
        raw_kelly = max(0.0, edge / max(entry_price, 1e-6))
        kelly_pct = min(raw_kelly * cfg.kelly_fraction, cfg.kelly_cap_pct)
        base_pct = cfg.sizing_pct
        alloc_pct = min(base_pct, kelly_pct) if kelly_pct > 0 else base_pct
        dollars = min(bankroll * alloc_pct, cfg.max_dollars)
        return max(0, int(dollars // max(entry_price, 0.01)))

    def free_roll_threshold(self, entry_price: float, fee: float) -> float:
        """Bid level at which a 2.2x partial cash-out locks a risk-free runner."""
        return (entry_price + fee) * 2.2


__all__ = [
    "LongshotFlipConfig",
    "LongshotFlipEngine",
    "LongshotDecision",
    "digital_fair_prob",
    "realized_vol_1m",
    "spot_velocity",
]
