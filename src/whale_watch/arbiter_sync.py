"""Shadow arbiter: PnL-weighted whale conviction + kill-switch.

Computes a net conviction bias for a KXBTC15M contract by weighting each whale's
YES/NO signal by their historical PnL (log-scaled) and reputation score, then
exposes a three-way operational toggle:

* ``OFF``    — arbiter disabled; ``get_active_whale_bias`` returns neutral.
* ``SHADOW`` — bias is computed and theoretical PnL is logged against settling
  prices, but no live order is ever routed.
* ``ACTIVE`` — bias is returned for the caller to act on (the caller is still
  responsible for the final live-order gate).

A kill-switch enforces trust decay: a whale that incurs three consecutive
settlement losses, or a net-negative edge over the trailing ten settlements, is
auto-quarantined and their weight is forced to zero.
"""

from __future__ import annotations

import logging
import math
import os
from dataclasses import dataclass, field
from typing import Any, Literal, cast

from whale_watch.database import SignalRecord, WhaleRecord, WhaleWatchDatabase
from whale_watch.link_resolver import normalize_side

logger = logging.getLogger(__name__)

ArbiterMode = Literal["OFF", "SHADOW", "ACTIVE"]

CONSECUTIVE_LOSS_QUARANTINE = 3
NET_EDGE_WINDOW = 10  # trailing settlements used for the net-negative-edge check

_MODES = ("OFF", "SHADOW", "ACTIVE")


def parse_arbiter_mode(value: Any) -> ArbiterMode:
    """Coerce an arbitrary value into a valid ``ArbiterMode`` (fail-safe SHADOW)."""
    if value is None:
        return _default_mode()
    v = str(value).strip().upper()
    if v in _MODES:
        return cast(ArbiterMode, v)
    return _default_mode()


def _clamp(value: float, low: float, high: float) -> float:
    return max(low, min(high, value))


def whale_weight(net_pnl: float, reputation_score: float, quarantined: bool) -> float:
    """Signed PnL-weighted trust weight for a single whale.

    * Magnitude is ``log1p(|net_pnl|)`` (so a $10k whale out-ranks a $1k whale,
      but the scale saturates instead of exploding).
    * Sign follows PnL: a net-losing whale becomes a contrarian (negative) weight.
    * Reputation (0..100) modulates the magnitude by ``0.5 + 0.5 * rep/100``.
    * Quarantined whales are zeroed entirely (kill-switch).
    """
    if quarantined:
        return 0.0
    pnl = float(net_pnl)
    magnitude = math.log1p(abs(pnl)) if pnl != 0.0 else 0.0
    rep = _clamp(float(reputation_score), 0.0, 100.0) / 100.0
    factor = 0.5 + 0.5 * rep
    sign = 1.0 if pnl >= 0.0 else -1.0
    return sign * magnitude * factor


def _dedupe(items: list[str]) -> list[str]:
    seen: set[str] = set()
    out: list[str] = []
    for item in items:
        if item in seen:
            continue
        seen.add(item)
        out.append(item)
    return out


@dataclass(slots=True)
class WeightedBiasResult:
    """Raw weighted aggregation of whale signals for one ticker."""

    net_score: float
    yes_weight: float
    no_weight: float
    yes_whales: list[str] = field(default_factory=list)
    no_whales: list[str] = field(default_factory=list)


def weighted_bias(
    whales: list[WhaleRecord],
    signals: list[SignalRecord],
    quarantined: set[str] | None = None,
) -> WeightedBiasResult:
    """Aggregate whale signals into a net conviction score (pure, testable).

    ``net_score = yes_weight - no_weight`` where each whale's YES/NO contribution
    is ``whale_weight(...) * confidence`` (confidence defaults to 1.0).
    """
    quarantined = quarantined or set()
    weights: dict[str, float] = {
        w.user_id: whale_weight(w.net_pnl, w.reputation_score, w.user_id in quarantined)
        for w in whales
    }
    yes_weight = 0.0
    no_weight = 0.0
    yes_ids: list[str] = []
    no_ids: list[str] = []
    for s in signals:
        w = weights.get(s.user_id, 0.0)
        conf = s.confidence if s.confidence > 0.0 else 1.0
        contribution = w * _clamp(conf, 0.0, 1.0)
        side = normalize_side(s.side)
        if side == "YES":
            yes_weight += contribution
            yes_ids.append(s.user_id)
        elif side == "NO":
            no_weight += contribution
            no_ids.append(s.user_id)
    return WeightedBiasResult(
        net_score=yes_weight - no_weight,
        yes_weight=yes_weight,
        no_weight=no_weight,
        yes_whales=_dedupe(yes_ids),
        no_whales=_dedupe(no_ids),
    )


@dataclass(slots=True)
class WhaleBias:
    """The public query result from :meth:`WhaleArbiter.get_active_whale_bias`."""

    ticker: str
    net_score: float = 0.0
    conviction: float = 0.0  # normalized net_score in [-1, 1]
    yes_weight: float = 0.0
    no_weight: float = 0.0
    yes_whales: list[str] = field(default_factory=list)
    no_whales: list[str] = field(default_factory=list)
    signal_count: int = 0
    mode: str = "OFF"

    @property
    def dominant_side(self) -> str:
        if self.yes_weight > self.no_weight:
            return "YES"
        if self.no_weight > self.yes_weight:
            return "NO"
        return "NONE"

    def as_dict(self) -> dict[str, Any]:
        return {
            "ticker": self.ticker,
            "net_score": self.net_score,
            "conviction": self.conviction,
            "yes_weight": self.yes_weight,
            "no_weight": self.no_weight,
            "dominant_side": self.dominant_side,
            "yes_whales": self.yes_whales,
            "no_whales": self.no_whales,
            "signal_count": self.signal_count,
            "mode": self.mode,
        }


def shadow_pnl(
    entry_price: float,
    side: str,
    contracts: float,
    settled_side: str,
) -> float:
    """Theoretical PnL for a SHADOW trade settled at contract resolution.

    ``entry_price`` is the price paid (0..1) for the *chosen side's* contract;
    a win pays ``1 - entry`` per contract and a loss costs ``-entry`` per contract.
    """
    side = normalize_side(side)
    settled = normalize_side(settled_side)
    if side == "NONE" or settled == "NONE":
        return 0.0
    entry = _clamp(float(entry_price), 0.0, 1.0)
    won = side == settled
    per_contract = (1.0 - entry) if won else -entry
    return float(contracts) * per_contract


def _default_mode() -> ArbiterMode:
    """Resolve the arbiter mode from ``WHALE_WATCH_MODE`` (fail-safe SHADOW)."""
    env = os.getenv("WHALE_WATCH_MODE", "SHADOW").strip().upper()
    if env in _MODES:
        return cast(ArbiterMode, env)
    return "SHADOW"

class WhaleArbiter:
    """Query API + kill-switch for the whale-conviction engine."""

    def __init__(
        self,
        db: WhaleWatchDatabase,
        mode: ArbiterMode | str | None = None,
    ) -> None:
        self.db = db
        self._mode: ArbiterMode = parse_arbiter_mode(mode)

    @property
    def mode(self) -> ArbiterMode:
        return self._mode

    def set_mode(self, mode: ArbiterMode | str) -> None:
        self._mode = parse_arbiter_mode(mode)

    def get_active_whale_bias(self, ticker: str) -> WhaleBias:
        """Net conviction score for an active contract.

        In ``OFF`` mode the result is neutral (zero weights, no signals read);
        in ``SHADOW`` / ``ACTIVE`` mode the PnL-weighted bias is computed with
        quarantined whales zeroed out.
        """
        if self._mode == "OFF":
            return WhaleBias(ticker=ticker, mode="OFF")

        whales = self.db.list_whales()
        signals = self.db.list_signals(ticker)
        quarantined = self.db.quarantined_user_ids()
        result = weighted_bias(whales, signals, quarantined)
        return WhaleBias(
            ticker=ticker,
            net_score=result.net_score,
            conviction=math.tanh(result.net_score),
            yes_weight=result.yes_weight,
            no_weight=result.no_weight,
            yes_whales=result.yes_whales,
            no_whales=result.no_whales,
            signal_count=len(signals),
            mode=self._mode,
        )

    def record_settlement(self, user_id: str, ticker: str, won: bool, pnl: float) -> dict[str, Any]:
        """Record a whale settlement and re-evaluate their quarantine state.

        Returns a dict describing the new quarantine status.
        """
        self.db.record_whale_settlement(user_id, ticker, won, pnl)
        quarantined, reason, consecutive, recent_pnl = self._evaluate_quarantine(user_id)
        self.db.set_quarantine(
            user_id,
            quarantined=quarantined,
            reason=reason,
            consecutive_losses=consecutive,
            recent_pnl=recent_pnl,
        )
        if quarantined:
            logger.warning(
                "Whale %s quarantined (weight -> 0): %s", user_id, reason
            )
        return {
            "user_id": user_id,
            "quarantined": quarantined,
            "reason": reason,
            "consecutive_losses": consecutive,
            "recent_pnl": recent_pnl,
        }

    def _evaluate_quarantine(self, user_id: str) -> tuple[bool, str, int, float]:
        """Decide whether a whale must be quarantined (kill-switch).

        Triggers on:
        * ``CONSECUTIVE_LOSS_QUARANTINE`` consecutive settlement losses, or
        * a net-negative cumulative PnL over the trailing ``NET_EDGE_WINDOW``
          settlements (once that many have been recorded).
        """
        recent = self.db.recent_settlements(user_id, NET_EDGE_WINDOW)
        consecutive = 0
        for s in recent:  # newest-first
            if s.won:
                break
            consecutive += 1
        recent_pnl = sum(s.pnl for s in recent)

        if consecutive >= CONSECUTIVE_LOSS_QUARANTINE:
            reason = f"{consecutive} consecutive settlement losses"
            return True, reason, consecutive, recent_pnl
        if len(recent) >= NET_EDGE_WINDOW and recent_pnl < 0.0:
            reason = f"negative net edge ({recent_pnl:.2f}) over {NET_EDGE_WINDOW} contracts"
            return True, reason, consecutive, recent_pnl
        return False, "", consecutive, recent_pnl

    def record_shadow_trade(
        self,
        ticker: str,
        side: str,
        entry_price: float,
        contracts: float,
        settled_side: str,
    ) -> float:
        """Log a theoretical SHADOW trade's PnL without routing any live order."""
        pnl = shadow_pnl(entry_price, side, contracts, settled_side)
        self.db.insert_shadow_settlement(ticker, side, entry_price, contracts, settled_side, pnl)
        logger.info(
            "SHADOW settle ticker=%s side=%s entry=%.3f contracts=%s settled=%s pnl=%+.4f",
            ticker,
            normalize_side(side),
            entry_price,
            contracts,
            normalize_side(settled_side),
            pnl,
        )
        return pnl
