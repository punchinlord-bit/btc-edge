"""Per-asset rolling Brier-skill calibration + auto-throttle for the Shark bot.

A single pooled LightGBM is kept (see ``ml/model.py``), but the adaptive
calibration layer is split **per asset** so a losing asset can be throttled to
shadow-only without stopping the profitable lanes. Each asset tracks its own
rolling Brier score vs. the Kalshi order-book mid and its own shrinkage weight.
"""

from __future__ import annotations

from collections import deque
from typing import Any

#: Rolling window (settled windows) for the per-asset Brier skill.
DEFAULT_CALIBRATION_WINDOW = 100

#: Skill at/below this value throttles an asset to shadow-only (0 live contracts).
THROTTLE_SKILL_FLOOR = 0.0


class PerAssetBrierCalibration:
    """Rolling Brier-skill tracker + auto-throttle decision per asset."""

    def __init__(self, window: int = DEFAULT_CALIBRATION_WINDOW) -> None:
        self.window = max(10, int(window))
        self._hist: dict[str, deque[tuple[float, float, float]]] = {}

    def record(
        self, asset: str, model_prob: float, market_mid: float, outcome: float
    ) -> None:
        """Record one settled window: ``(model_prob, market_mid, outcome)``."""
        key = str(asset).strip().upper()
        q = self._hist.setdefault(key, deque(maxlen=self.window))
        q.append((float(model_prob), float(market_mid), float(outcome)))

    def skill(self, asset: str) -> float | None:
        """Brier Skill Score (``1 - model_brier/market_brier``) over the window.

        ``None`` when fewer than 2 samples exist (insufficient evidence).
        """
        q = self._hist.get(str(asset).strip().upper())
        if not q or len(q) < 2:
            return None
        model_brier = sum((p - y) ** 2 for p, _m, y in q) / len(q)
        market_brier = sum((m - y) ** 2 for _p, m, y in q) / len(q)
        if market_brier <= 1e-9:
            return 0.0
        return 1.0 - model_brier / market_brier

    def should_throttle(self, asset: str) -> bool:
        """True -> throttle this asset to shadow-only (0 live contracts).

        Only throttles on *proven* under-performance (skill known and <= 0).
        Insufficient data does NOT throttle — the GLD kill-switch and entry gates
        already keep untested lanes shadow-only.
        """
        s = self.skill(asset)
        return s is not None and s <= THROTTLE_SKILL_FLOOR

    def throttle_decision(self, asset: str) -> dict[str, Any]:
        s = self.skill(asset)
        return {
            "asset": str(asset).strip().upper(),
            "skill": s,
            "throttled": s is not None and s <= THROTTLE_SKILL_FLOOR,
        }

    def live_contract_scale(self, asset: str) -> int:
        """1 (live) when not throttled, 0 (shadow-only) when throttled."""
        return 0 if self.should_throttle(asset) else 1
