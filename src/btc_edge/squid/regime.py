"""Volatility & flip-regime detector for 15M BTC/crypto candles.

Computes a rolling 60-minute Market Chop & Flip Score and classifies the regime
into ``TRENDING`` / ``ELEVATED_VOL`` / ``HIGH_CHOP_WHIPSAW`` so the paid fleet
and Trial Kraken can down-size, widen edges, and tighten exits during chop.
Pure, deterministic functions — no I/O — for direct unit-testing.
"""

from __future__ import annotations

from collections.abc import Iterable

# Regime labels.
REGIME_TRENDING = "TRENDING"
REGIME_ELEVATED_VOL = "ELEVATED_VOL"
REGIME_HIGH_CHOP_WHIPSAW = "HIGH_CHOP_WHIPSAW"

# Thresholds (calibrated for 15M crypto binaries; tunable).
MAX_REVERSALS_FOR_TRENDING = 1
MAX_REVERSALS_FOR_ELEVATED = 3
VOL_ELEVATED_BPS = 12.0        # 5m realized vol (bps) that marks elevated
SPREAD_CHOP_CENTS = 6          # spread (cents) that marks a choppy book
CHOP_FLIP_COUNT = 3            # 60m flips that mark whipsaw


def direction_reversals(prices: Iterable[float]) -> int:
    """Count sign reversals in a price series (a flip of the 1-step trend)."""
    seq = [float(p) for p in prices]
    reversals = 0
    prev_direction = 0
    for i in range(1, len(seq)):
        delta = seq[i] - seq[i - 1]
        direction = 0 if delta == 0 else (1 if delta > 0 else -1)
        if direction != 0 and prev_direction != 0 and direction != prev_direction:
            reversals += 1
        if direction != 0:
            prev_direction = direction
    return reversals


def realized_vol_bps(prices: Iterable[float]) -> float:
    """Realized 5m volatility in basis points (std of log-returns, annualized-free).

    Uses log-return standard deviation scaled to a per-bar basis-point figure.
    """
    import math

    seq = [float(p) for p in prices if float(p) > 0]
    if len(seq) < 2:
        return 0.0
    logrets = [math.log(seq[i] / seq[i - 1]) for i in range(1, len(seq))]
    n = len(logrets)
    mean = sum(logrets) / n
    var = sum((r - mean) ** 2 for r in logrets) / n
    return math.sqrt(var) * 10_000.0


def flip_score(*, flip_count_60m: int, intra_candle_reversals: int,
               realized_vol_5m: float, spread_cents: float) -> float:
    """0..1 chop score — higher = more whipsaw."""
    score = 0.0
    score += min(1.0, flip_count_60m / 6.0) * 0.4
    score += min(1.0, intra_candle_reversals / 3.0) * 0.3
    score += min(1.0, float(realized_vol_5m) / 30.0) * 0.2
    score += min(1.0, float(spread_cents) / 12.0) * 0.1
    return round(min(1.0, score), 4)


def classify_regime(*, flip_count_60m: int, intra_candle_reversals: int,
                    realized_vol_5m: float, spread_cents: float) -> str:
    """Classify the market regime from the four chop/vol inputs."""
    if (
        flip_count_60m >= CHOP_FLIP_COUNT
        or intra_candle_reversals >= 2
        or float(spread_cents) >= SPREAD_CHOP_CENTS
    ):
        return REGIME_HIGH_CHOP_WHIPSAW
    if flip_count_60m > MAX_REVERSALS_FOR_ELEVATED or float(realized_vol_5m) >= VOL_ELEVATED_BPS:
        return REGIME_ELEVATED_VOL
    return REGIME_TRENDING


def regime_sizing_multiplier(regime: str, personality: str = "deckhand") -> float:
    """Per-personality wager multiplier for the active regime.

    ``HIGH_CHOP_WHIPSAW`` scales paid wagers down (Hunter/Blood 0.5x, Turtle
    0.25x / pause) and raises the post-fee edge floor (handled by the caller).
    """
    p = str(personality).strip().lower()
    if regime == REGIME_HIGH_CHOP_WHIPSAW:
        return {"turtle": 0.25, "deckhand": 0.4, "hunter": 0.5, "blood": 0.5}.get(p, 0.4)
    if regime == REGIME_ELEVATED_VOL:
        return {"turtle": 0.5, "deckhand": 0.7, "hunter": 0.8, "blood": 0.8}.get(p, 0.7)
    return 1.0


#: Early profit-lock zone (cents) used ONLY during HIGH_CHOP_WHIPSAW so a position
#: doesn't ride chop into a late-candle reversal (tighter than the normal 92-95c).
HIGH_CHOP_PROFIT_LOCK_MIN_CENTS = 85
HIGH_CHOP_PROFIT_LOCK_MAX_CENTS = 89

#: Process-global regime state. Set by the regime detector (RegimeTracker or the
#: WhalePositionLedger flip counter) as it ingests candles; read by sizing + exit
#: paths. Defaults to TRENDING so a missing/stale regime fails safe to no scaling.
_current_regime: str = REGIME_TRENDING


def get_current_regime() -> str:
    """Return the process-global regime (defaults to ``TRENDING`` when unset)."""
    return _current_regime


def set_current_regime(regime: str) -> None:
    """Update the process-global regime (normalized to a known label)."""
    global _current_regime
    r = str(regime or "").strip().upper()
    known = (REGIME_TRENDING, REGIME_ELEVATED_VOL, REGIME_HIGH_CHOP_WHIPSAW)
    _current_regime = r if r in known else REGIME_TRENDING


def regime_multiplier_for(personality: str = "deckhand") -> float:
    """Return the regime sizing multiplier for ``personality`` under the CURRENT
    regime. Fails safe to ``1.0`` if the regime is missing/stale or raises."""
    try:
        return regime_sizing_multiplier(get_current_regime(), personality)
    except Exception:  # noqa: BLE001 - never crash the tick loop on regime state
        return 1.0


class RegimeTracker:
    """Rolling 60-minute flip/vol tracker over a candle stream."""

    def __init__(self, window_sec: float = 3600.0) -> None:
        self.window_sec = window_sec
        self._candles: list[tuple[float, float]] = []  # (ts, price)

    def add(self, ts: float, price: float) -> None:
        self._candles.append((ts, price))
        cutoff = ts - self.window_sec
        self._candles = [(t, p) for t, p in self._candles if t >= cutoff]

    def flip_count_60m(self) -> int:
        return direction_reversals([p for _t, p in self._candles])

    def realized_vol_5m(self) -> float:
        # Last ~5 minutes of candles.
        if not self._candles:
            return 0.0
        latest = self._candles[-1][0]
        recent = [p for t, p in self._candles if t >= latest - 300.0]
        return realized_vol_bps(recent or [p for _t, p in self._candles])


__all__ = [
    "REGIME_ELEVATED_VOL",
    "REGIME_HIGH_CHOP_WHIPSAW",
    "REGIME_TRENDING",
    "RegimeTracker",
    "classify_regime",
    "direction_reversals",
    "flip_score",
    "get_current_regime",
    "HIGH_CHOP_PROFIT_LOCK_MIN_CENTS",
    "HIGH_CHOP_PROFIT_LOCK_MAX_CENTS",
    "realized_vol_bps",
    "regime_multiplier_for",
    "regime_sizing_multiplier",
    "set_current_regime",
]
