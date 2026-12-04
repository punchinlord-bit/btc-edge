"""Active Brain intelligence feed for Shark + Quartermaster.

Turns the months of resolved windows already on disk (``data/brain_dataset.db``)
into a lightweight, cached regime/health/sizing signal that both the Shark loop
and the Quartermaster consume at runtime — instead of letting the history sit
unused in a black hole.

Design constraints:
* **Fast**: ``get_regime_context`` is cached in memory and refreshed at most once
  per ``cache_ttl_sec`` (or on an explicit window-close), so the hot path stays
  ``<5ms``.
* **Deterministic**: the pure ``compute_regime_context`` takes plain rows and is
  trivially unit-testable without a DB or network.
* **Bounded**: ``size_multiplier`` is strictly in ``[0.25, 1.0]`` — it can scale
  *down* in chop but never exceeds the hard Kelly cap (enforced elsewhere).
"""

from __future__ import annotations

import os
import sqlite3
import time
from dataclasses import dataclass

# Rolling window used for the health score (recent resolved windows).
HEALTH_WINDOW = 100
# Bounds for the size multiplier (never below 0.25, never above 1.0).
SIZE_MULT_MIN = 0.25
SIZE_MULT_MAX = 1.0
# Brier thresholds for the low-vol regime classification.
LOW_VOL_BRIER = 0.15
TRENDING_WIN_DELTA = 0.05  # |win_rate - 0.5| above this => "trending"

DEFAULT_DB = "data/brain_dataset.db"


@dataclass(frozen=True, slots=True)
class RegimeContext:
    regime: str                 # "trending" | "choppy" | "low_vol"
    asset_health_score: float   # 0..1 (higher = healthier)
    size_multiplier: float      # 0.25..1.0
    win_rate: float             # rolling realized win rate (0..1)
    brier: float                # rolling Brier score (lower = better calibrated)
    n_samples: int              # resolved windows backing this context


def _clamp01(x: float) -> float:
    return min(1.0, max(0.0, x))


def compute_regime_context(
    outcomes: list[int],
    briers: list[float],
    *,
    n: int | None = None,
) -> RegimeContext:
    """Pure, deterministic regime/health/sizing from resolved-window history.

    ``outcomes`` is a list of 0/1 outcomes (most recent last); ``briers`` is the
    aligned list of per-window Brier scores. Empty/insufficient history yields a
    neutral (coin-flip) context with a neutral size multiplier.
    """
    n = len(outcomes) if n is None else min(n, len(outcomes))
    if n == 0:
        return RegimeContext("choppy", 0.5, 0.5, 0.5, 0.25, 0)

    outcomes = outcomes[-n:]
    briers = (briers or [])[-len(outcomes):]
    if not briers:
        briers = [0.25] * len(outcomes)
    briers = briers[-len(outcomes):]

    win_rate = sum(outcomes) / len(outcomes)
    brier = sum(briers) / len(briers)

    if brier <= LOW_VOL_BRIER:
        regime = "low_vol"
    elif abs(win_rate - 0.5) >= TRENDING_WIN_DELTA:
        regime = "trending"
    else:
        regime = "choppy"

    brier_skill = _clamp01(1.0 - brier / 0.25)          # 0.25 -> 0, 0 -> 1
    directional = _clamp01(abs(win_rate - 0.5) * 4.0)    # 0.5 -> 0, 0.625 -> 0.5
    health = _clamp01(0.6 * brier_skill + 0.4 * directional)

    if regime == "choppy":
        size_multiplier = SIZE_MULT_MIN + 0.25 * health
    else:
        size_multiplier = SIZE_MULT_MIN + (SIZE_MULT_MAX - SIZE_MULT_MIN) * health

    return RegimeContext(regime, round(health, 4), round(size_multiplier, 4),
                         round(win_rate, 4), round(brier, 4), len(outcomes))


def brier(pred: float, outcome: int) -> float:
    """Squared error between a predicted probability and a 0/1 outcome."""
    return (float(pred) - float(outcome)) ** 2


class BrainAdvisor:
    """Cached, DB-backed regime/health/sizing feed for one process."""

    def __init__(self, db_path: str | None = None, cache_ttl_sec: float = 15.0) -> None:
        self.db_path = db_path or os.getenv("BRAIN_DATASET_DB", DEFAULT_DB)
        self.cache_ttl_sec = cache_ttl_sec
        self._cache: dict[tuple[str, int], tuple[float, RegimeContext]] = {}

    def _recent_history(self, asset: str, n: int) -> tuple[list[int], list[float]]:
        """Read the last ``n`` resolved windows for ``asset`` (outcomes + briers)."""
        if not os.path.exists(self.db_path):
            return [], []
        con = sqlite3.connect(f"file:{self.db_path}?mode=ro", uri=True)
        try:
            rows = con.execute(
                """
                SELECT o.outcome, o.brier_score
                FROM window_outcomes o
                WHERE o.asset = ?
                ORDER BY o.window_id DESC LIMIT ?
                """,
                (asset.upper(), n),
            ).fetchall()
        finally:
            con.close()
        rows = list(reversed(rows))  # chronological order
        outcomes = [int(r[0]) for r in rows if r[0] is not None]
        briers = [float(r[1]) for r in rows if r[1] is not None]
        return outcomes, briers

    def get_regime_context(self, asset: str, timeframe: int = 900) -> RegimeContext:
        """Return the (cached) regime context for ``asset`` at ``timeframe``.

        Refreshes at most once per ``cache_ttl_sec``. A missing DB or a read error
        falls back to a neutral context (never raises into the hot path).
        """
        key = (asset.upper(), int(timeframe))
        now = time.time()
        cached = self._cache.get(key)
        if cached is not None and now - cached[0] < self.cache_ttl_sec:
            return cached[1]

        try:
            outcomes, briers = self._recent_history(asset, HEALTH_WINDOW)
        except Exception:  # noqa: BLE001 - a DB blip must never crash the loop
            outcomes, briers = [], []
        ctx = compute_regime_context(outcomes, briers)
        self._cache[key] = (now, ctx)
        return ctx

    def invalidate(self, asset: str | None = None) -> None:
        """Drop cached contexts (call on window close so the next read is fresh)."""
        if asset is None:
            self._cache.clear()
        else:
            for key in list(self._cache):
                if key[0] == asset.upper():
                    self._cache.pop(key, None)


__all__ = [
    "BrainAdvisor",
    "RegimeContext",
    "compute_regime_context",
    "brier",
    "SIZE_MULT_MIN",
    "SIZE_MULT_MAX",
]
