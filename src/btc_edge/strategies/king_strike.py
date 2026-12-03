"""King-Strike — isolated experimental longshot/reversal sleeve (Sleeve B).

A fully isolated, event-driven sleeve for the Shark Bot that trades cheap
(8¢–30¢) Kalshi contracts on confirmed opposite-trend velocity reversals. It
shares the ``DualSpotFeed`` WebSocket, the Kalshi client, and ``BrainDataset``
but NEVER touches Sleeve A's ``ProbabilityEnsemble`` or
``PerAssetBrierCalibration``: every row it writes is tagged ``sleeve='king_strike'``
so a normal ~70% longshot loss rate can never trigger Sleeve A's Brier
auto-throttle.

Hard-gated behind ``KING_STRIKE_LIVE_ENABLED=False`` (shadow-only by default) with
its own risk budget and entry band — Sleeve A's ``min_entry_price=0.30`` and
``min_prob=0.55`` guards stay untouched.
"""

from __future__ import annotations

import logging
import os
import time
from dataclasses import dataclass, field
from typing import Any

logger = logging.getLogger(__name__)

SLEEVE_TAG = "king_strike"


def _env_float(name: str, default: float) -> float:
    raw = os.getenv(name)
    if raw is None or raw.strip() == "":
        return default
    try:
        return float(raw)
    except ValueError:
        return default


def _env_bool(name: str, default: bool) -> bool:
    raw = os.getenv(name)
    if raw is None or raw.strip() == "":
        return default
    return raw.strip().lower() in {"1", "true", "yes", "on"}


def king_strike_live_enabled() -> bool:
    """True only when the operator has EXPLICITLY armed Sleeve B into live money."""
    return _env_bool("KING_STRIKE_LIVE_ENABLED", False)


@dataclass(slots=True)
class KingStrikeConfig:
    min_entry_price: float = 0.08
    max_entry_price: float = 0.30
    max_spread: float = 0.06
    min_time_remaining: float = 180.0
    stretch_bps: float = 40.0
    reversal_bps: float = 5.0
    stretch_ticks: int = 12
    max_risk_per_trade_usd: float = 5.0
    daily_loss_cap_usd: float = 25.0
    fee_rate: float = 0.07

    @classmethod
    def from_env(cls) -> "KingStrikeConfig":
        return cls(
            min_entry_price=_env_float("KING_MIN_ENTRY_PRICE", 0.08),
            max_entry_price=_env_float("KING_MAX_ENTRY_PRICE", 0.30),
            max_spread=_env_float("KING_MAX_SPREAD", 0.06),
            min_time_remaining=_env_float("KING_MIN_TIME_REMAINING", 180.0),
            stretch_bps=_env_float("KING_STRETCH_BPS", 40.0),
            reversal_bps=_env_float("KING_REVERSAL_BPS", 5.0),
            stretch_ticks=int(_env_float("KING_STRETCH_TICKS", 12)),
            max_risk_per_trade_usd=_env_float("KING_MAX_RISK_PER_TRADE_USD", 5.0),
            daily_loss_cap_usd=_env_float("KING_DAILY_LOSS_CAP_USD", 25.0),
        )


def stretch_reversal(spot_history: list[tuple[float, float]], lookback_ticks: int) -> tuple[float, float]:
    """Return ``(stretch_bps, reversal_bps)`` from a tick history, or ``(0, 0)``."""
    prices = [float(p) for _, p in spot_history if float(p) > 0]
    if len(prices) < lookback_ticks + 2:
        return 0.0, 0.0
    rets = [
        (prices[i] - prices[i - 1]) / prices[i - 1] * 10_000.0
        for i in range(1, len(prices))
    ]
    stretch = sum(rets[-(lookback_ticks + 1):-1])
    reversal = rets[-1]
    return stretch, reversal


@dataclass(slots=True)
class KingStrikeDecision:
    approved: bool
    reason: str
    side: str  # up | down
    entry_price: float
    stretch_bps: float
    reversal_bps: float
    distance_pct: float
    time_remaining: float
    spread: float
    contracts: int
    live: bool


class KingStrikeEngine:
    """Pure inflection detector + sizer. No I/O, no shared mutable state."""

    def __init__(self, config: KingStrikeConfig | None = None) -> None:
        self.config = config or KingStrikeConfig.from_env()

    def evaluate(
        self,
        *,
        spot_history: list[tuple[float, float]],
        strike: float,
        time_remaining: float,
        yes_bid: float,
        yes_ask: float,
        ask_size: float,
        bankroll: float,
    ) -> KingStrikeDecision | None:
        cfg = self.config
        if strike is None or strike <= 0:
            return None
        if time_remaining < cfg.min_time_remaining:
            return None
        spread = yes_ask - yes_bid
        if spread <= 0 or spread > cfg.max_spread:
            return None

        stretch, reversal = stretch_reversal(spot_history, cfg.stretch_ticks)
        if abs(stretch) < cfg.stretch_bps:
            return None
        if abs(reversal) < cfg.reversal_bps:
            return None
        # Opposite-trend reversal: spot stretched one way, then ticked the other.
        if stretch > 0 and reversal >= 0:
            return None
        if stretch < 0 and reversal <= 0:
            return None
        side = "down" if stretch > 0 else "up"

        entry = yes_ask if side == "up" else (1.0 - yes_bid)
        if not (cfg.min_entry_price <= entry <= cfg.max_entry_price):
            return None

        contracts = self._size(entry, bankroll)
        if contracts < 1 or ask_size < contracts:
            return None

        spot = spot_history[-1][1] if spot_history else 0.0
        distance_pct = (spot - strike) / strike * 100.0
        return KingStrikeDecision(
            approved=True,
            reason="KING_STRIKE_REVERSAL",
            side=side,
            entry_price=round(entry, 4),
            stretch_bps=round(stretch, 4),
            reversal_bps=round(reversal, 4),
            distance_pct=round(distance_pct, 6),
            time_remaining=round(time_remaining, 2),
            spread=round(spread, 4),
            contracts=contracts,
            live=king_strike_live_enabled(),
        )

    def _size(self, entry_price: float, bankroll: float) -> int:
        cfg = self.config
        bankroll = max(0.0, float(bankroll))
        if bankroll <= 0 or entry_price <= 0:
            return 0
        dollars = min(cfg.max_risk_per_trade_usd, bankroll * 0.02)
        return max(0, int(dollars // max(entry_price, 0.01)))

class KingStrikeSleeve:
    """Event-driven Sleeve B: detect reversals, log setups + markouts, stay isolated.

    Shadow-only by default (``KING_STRIKE_LIVE_ENABLED=False``). Every setup and
    markout is written to ``BrainDataset`` tagged ``sleeve='king_strike'`` so it can
    never leak into Sleeve A's Brier/auto-throttle metrics.
    """

    def __init__(
        self,
        dataset: Any = None,
        kalshi_client: Any = None,
        config: KingStrikeConfig | None = None,
    ) -> None:
        self.dataset = dataset
        self.kalshi_client = kalshi_client
        self.config = config or KingStrikeConfig.from_env()
        self.engine = KingStrikeEngine(self.config)
        self._pending: dict[str, dict[str, Any]] = {}
        self._daily_loss = 0.0
        self._daily_key: str | None = None

    def on_tick(
        self,
        *,
        spot_history: list[tuple[float, float]],
        strike: float,
        time_remaining: float,
        yes_bid: float,
        yes_ask: float,
        ask_size: float,
        bankroll: float,
        window_id: int,
        venue: str = "kalshi",
        asset: str = "BTC",
    ) -> KingStrikeDecision | None:
        self._capture_markouts(yes_bid, yes_ask)
        decision = self.engine.evaluate(
            spot_history=spot_history,
            strike=strike,
            time_remaining=time_remaining,
            yes_bid=yes_bid,
            yes_ask=yes_ask,
            ask_size=ask_size,
            bankroll=bankroll,
        )
        if decision is None or self.dataset is None:
            return decision
        setup_id = f"ks_{int(time.time() * 1000)}"
        self.dataset.record_king_strike_setup(
            {
                "setup_id": setup_id,
                "window_id": window_id,
                "asset": asset,
                "venue": venue,
                "side": decision.side,
                "entry_price": decision.entry_price,
                "strike": strike,
                "distance_pct": decision.distance_pct,
                "stretch_bps": decision.stretch_bps,
                "reversal_bps": decision.reversal_bps,
                "time_remaining": decision.time_remaining,
                "spread": decision.spread,
                "status": "setup",
            }
        )
        self._pending[setup_id] = {
            "trigger_ts": time.time(),
            "window_id": window_id,
            "side": decision.side,
            "entry_price": decision.entry_price,
        }
        return decision

    def _contract_mid(self, side: str, yes_bid: float, yes_ask: float) -> float:
        mid = (yes_bid + yes_ask) / 2.0
        return mid if side == "up" else 1.0 - mid

    def _capture_markouts(self, yes_bid: float, yes_ask: float) -> None:
        if self.dataset is None or not self._pending:
            return
        now = time.time()
        for setup_id, p in list(self._pending.items()):
            age = now - p["trigger_ts"]
            mid = self._contract_mid(p["side"], yes_bid, yes_ask)
            if p.get("m15") is None and age >= 15.0:
                self.dataset.record_king_strike_markout(setup_id, "markout_15s", mid)
                p["m15"] = mid
            if p.get("m60") is None and age >= 60.0:
                self.dataset.record_king_strike_markout(setup_id, "markout_60s", mid)
                p["m60"] = mid

    def on_settle(self, window_id: int, outcome: int, settle_price: float | None = None) -> None:
        if self.dataset is None:
            return
        for setup_id, p in list(self._pending.items()):
            if p["window_id"] != window_id:
                continue
            won = (p["side"] == "up" and outcome == 1) or (p["side"] == "down" and outcome == 0)
            net_ev = (1.0 if won else 0.0) - p["entry_price"]
            if settle_price is not None:
                self.dataset.record_king_strike_markout(setup_id, "markout_settlement", settle_price)
            self.dataset.record_king_strike_markout(setup_id, "outcome", 1 if won else 0)
            self.dataset.record_king_strike_markout(setup_id, "net_ev", net_ev)
            self.dataset.record_king_strike_markout(setup_id, "status", "settled")
            del self._pending[setup_id]


__all__ = [
    "KingStrikeConfig",
    "KingStrikeEngine",
    "KingStrikeSleeve",
    "KingStrikeDecision",
    "stretch_reversal",
    "king_strike_live_enabled",
    "SLEEVE_TAG",
]
