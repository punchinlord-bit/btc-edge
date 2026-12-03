"""BTC lead-lag confirmation gate for the KXETH15M / KXSOL15M altcoin engines.

ETH and SOL 15-minute up/down contracts only fire when three conditions align:

1. BTC's own 1m AND 5m spot velocity point in the SAME direction as the altcoin
   signal (we never fade BTC on an altcoin 15m window).
2. The Kalshi altcoin spread is ``<= 3¢``.
3. The altcoin has its own distance-to-strike edge (checked upstream by the risk
   gate, not here — this module only owns the BTC-alignment + spread conditions).
"""

from __future__ import annotations

import json
import math
import time
from pathlib import Path
from typing import Any

#: Runtime file written by :mod:`btc_edge.brain.auto_tuner` and read by the guard
#: on every call — this is the hot-reload seam (no engine restart needed).
TUNED_PARAMS_PATH = Path("data/tuned_params.json")

#: Keys the guard accepts from the tuned file.
TUNED_GUARD_KEYS: tuple[str, ...] = (
    "min_prob",
    "min_edge",
    "early_min_entry_price",
    "max_entry_price",
    "max_edge",
    "late_window_sec",
    "late_min_prob",
    "longshot_min_prob",
    "frozen_price_floor",
    "block_negative_ev_above_frozen",
)

_TUNED_CACHE: dict[str, Any] = {"mtime": None, "params": {}}


def btc_velocity_1m(prices: list[float]) -> float:
    """Percent change over the trailing ~60s (the ``1m`` velocity).

    ``prices`` is a time-ordered list of spot prints (oldest first). Returns 0.0
    when there are fewer than 2 points.
    """
    if len(prices) < 2:
        return 0.0
    # Use the last ~60 points (1s cadence); fall back to whatever we have.
    window = prices[-60:] if len(prices) >= 60 else prices
    first, last = window[0], window[-1]
    if first <= 0:
        return 0.0
    return (last - first) / first * 100.0


def btc_velocity_5m(prices: list[float]) -> float:
    """Percent change over the trailing ~300s (the ``5m`` velocity)."""
    if len(prices) < 2:
        return 0.0
    window = prices[-300:] if len(prices) >= 300 else prices
    first, last = window[0], window[-1]
    if first <= 0:
        return 0.0
    return (last - first) / first * 100.0


def btc_velocity_15s_bps(prices: list[float]) -> float:
    """BTC spot return in basis points over the trailing ~15s.

    ``prices`` is a time-ordered list of BTC spot prints (oldest first, ~1s
    cadence). Returns 0.0 when there are fewer than 2 points.
    """
    if len(prices) < 2:
        return 0.0
    window = prices[-15:] if len(prices) >= 15 else prices
    first, last = window[0], window[-1]
    if first <= 0:
        return 0.0
    return (last - first) / first * 10000.0  # bps (1% = 100 bps)


#: Default adverse-selection threshold (bps) for the stale-quote guard.
DEFAULT_STALE_QUOTE_BPS = 18.0


def stale_quote_guard(
    side: str,
    btc_velocity_bps: float,
    threshold_bps: float = DEFAULT_STALE_QUOTE_BPS,
) -> tuple[bool, str]:
    """Adverse-selection guard for a RESTING altcoin maker quote (LIVE).

    A resting post-only quote on ETH/SOL/XRP is exposed to toxic flow when BTC
    moves sharply *against* it (altcoins are BTC-beta). If ``btc_velocity_15s_bps``
    exceeds ``threshold_bps`` in the adverse direction, return ``(True, reason)`` so
    the maker engine cancels/requotes before the stale quote is picked off. An
    aligned or small move leaves the quote untouched.
    """
    v = float(btc_velocity_bps)
    t = float(threshold_bps)
    s = str(side).strip().lower()
    if s in ("up", "yes", "long", "buy"):
        adverse = v <= -t  # BTC dumps against a resting UP (yes) quote
    else:
        adverse = v >= t  # BTC pumps against a resting DOWN (no) quote
    if adverse:
        return True, f"btc_velocity_15s_bps={v:+.1f} adverse to {s}"
    return False, ""


def btc_lead_lag_gate(
    side: str,
    btc_prices: list[float],
    spread_cents: float,
    max_spread_cents: float = 3.0,
    *,
    min_align: float = 1e-6,
) -> tuple[bool, str]:
    """Return ``(approved, reason)`` for an altcoin UP/DOWN entry.

    - ``side``: ``"up"`` or ``"down"`` (the altcoin signal direction).
    - ``btc_prices``: BTC spot prints (oldest first) for the velocity check.
    - ``spread_cents``: the Kalshi altcoin top-of-book spread in cents.
    """
    v1 = btc_velocity_1m(btc_prices)
    v5 = btc_velocity_5m(btc_prices)
    up_aligned = v1 >= min_align and v5 >= min_align
    down_aligned = v1 <= -min_align and v5 <= -min_align
    if side == "up" and not up_aligned:
        return False, (
            f"BTC 1m {v1:+.3f}% / 5m {v5:+.3f}% not both up (lead-lag veto)"
        )
    if side == "down" and not down_aligned:
        return False, (
            f"BTC 1m {v1:+.3f}% / 5m {v5:+.3f}% not both down (lead-lag veto)"
        )
    if spread_cents > max_spread_cents:
        return False, f"spread {spread_cents:.1f}¢ > {max_spread_cents:.0f}¢ cap"
    return True, f"BTC 1m {v1:+.3f}% / 5m {v5:+.3f}% aligned, spread {spread_cents:.1f}¢"


def _logit(p: float) -> float:
    return math.log(p / (1.0 - p))


def _sigmoid(x: float) -> float:
    return 1.0 / (1.0 + math.exp(-x))


def altcoin_shrink_weight(
    time_remaining: float,
    btc_velocity_15s_bps: float,
    model_favors_up: bool,
    *,
    w_base: float = 0.50,
    time_decay_start_sec: float = 240.0,
    time_decay_max_penalty: float = 0.35,
    velocity_relief: float = 0.20,
    velocity_threshold_bps: float = 12.0,
    velocity_relief_min_remaining_sec: float = 180.0,
) -> float:
    """Time- and velocity-aware book-anchor shrinkage weight for altcoins.

    Returns ``w_book`` (the weight placed on the book mid in the logit blend),
    clamped to ``[0.25, 0.88]``:

    * ``w_base`` is the structural anchor (0.50 — higher than BTC because the
      BTC-trained ensemble is noisy on alts).
    * As ``time_remaining`` drops below ``time_decay_start_sec``, a linear
      ``time_penalty`` ramps up to ``time_decay_max_penalty`` at ~60s remaining
      (theta decay kills the contract, so trust the book more).
    * If there is still meaningful time left AND BTC's 15s velocity is a real
      impulse (``>= velocity_threshold_bps``) aligned with the side the model
      favors, ``velocity_relief`` is subtracted (let the model fire into stale
      altcoin quotes during genuine BTC lead-lag).
    """
    time_penalty = 0.0
    if time_remaining < time_decay_start_sec:
        time_penalty = max(
            0.0,
            min(
                time_decay_max_penalty,
                ((time_decay_start_sec - time_remaining) / 180.0) * time_decay_max_penalty,
            ),
        )
    relief = 0.0
    if (
        time_remaining > velocity_relief_min_remaining_sec
        and abs(btc_velocity_15s_bps) >= velocity_threshold_bps
    ):
        btc_up = btc_velocity_15s_bps > 0
        aligned = (model_favors_up and btc_up) or ((not model_favors_up) and (not btc_up))
        if aligned:
            relief = velocity_relief
    return min(0.88, max(0.25, w_base + time_penalty - relief))


def calibrate_altcoin_prob(
    p_raw_model: float,
    p_book_mid: float,
    time_remaining: float,
    btc_velocity_15s_bps: float,
    *,
    w_base: float = 0.50,
    time_decay_start_sec: float = 240.0,
    time_decay_max_penalty: float = 0.35,
    velocity_relief: float = 0.20,
    velocity_threshold_bps: float = 12.0,
    velocity_relief_min_remaining_sec: float = 180.0,
) -> tuple[float, float]:
    """Log-odds (logit) shrinkage of the altcoin model toward the book mid.

    Blending in logit space (instead of a linear average) makes extreme tail
    prices (24c / 85c) pull the posterior strongly unless the model signal is
    overwhelming — which kills the ``76%`` vs ``24c`` hallucination at its root
    while still preserving real lead-lag edge during BTC impulses.

    Returns ``(p_calibrated, w_book)``.
    """
    p_raw = max(0.02, min(0.98, p_raw_model))
    p_book = max(0.02, min(0.98, p_book_mid))
    model_favors_up = p_raw >= p_book
    w_book = altcoin_shrink_weight(
        time_remaining,
        btc_velocity_15s_bps,
        model_favors_up,
        w_base=w_base,
        time_decay_start_sec=time_decay_start_sec,
        time_decay_max_penalty=time_decay_max_penalty,
        velocity_relief=velocity_relief,
        velocity_threshold_bps=velocity_threshold_bps,
        velocity_relief_min_remaining_sec=velocity_relief_min_remaining_sec,
    )
    logit_posterior = (1.0 - w_book) * _logit(p_raw) + w_book * _logit(p_book)
    p_calibrated = _sigmoid(logit_posterior)
    return p_calibrated, w_book


# --- Regime guard policies ---------------------------------------------------
# The forensic audit of the provider's tape found three distinct trade types the
# standard guard would refuse even though they are genuinely profitable:
#
# * Regime C — LONGSHOT. Tail entries at 5-30c. The 0.30 price floor and the 0.55
#   conviction floor both block them, yet they carry the tape's entire upside
#   (+$100,330.90 across 6 settled calls). They are admitted under a lower floor
#   but hard-capped at 15% of bankroll with an explicit slippage guard, because
#   a tail entry fills terribly when it fills at all.
# * Regime D — FLIP. A mid-window directional reversal. Same price band as the
#   standard guard, but the executor must use the ``FLIP_OVERRIDE`` lease so the
#   leg it is reversing cannot block it.
# * Regime E — SWEEP. A correlated multi-strike hourly ladder. Each leg passes
#   the standard rules, but the SUM of the ladder's allocation is firewall-capped
#   at 40% so a single hourly outcome cannot take the whole book.
REGIME_GUARD_STANDARD = "STANDARD"
REGIME_GUARD_LONGSHOT = "C_LONGSHOT"
REGIME_GUARD_FLIP = "D_FLIP"
REGIME_GUARD_SWEEP = "E_SWEEP"
REGIME_GUARD_ALIASES: dict[str, str] = {
    # The tape labels, the guard labels and the ``angel_whale_mock`` regime names
    # all mean the same thing. Normalising here keeps the callers honest.
    "REGIME_A_GRIND": REGIME_GUARD_STANDARD,
    "REGIME_B_LATE_LOCK": REGIME_GUARD_STANDARD,
    "REGIME_C_LONGSHOT": REGIME_GUARD_LONGSHOT,
    "REGIME_D_FLIP": REGIME_GUARD_FLIP,
    "REGIME_E_HOURLY_SWEEP": REGIME_GUARD_SWEEP,
    "C": REGIME_GUARD_LONGSHOT,
    "D": REGIME_GUARD_FLIP,
    "E": REGIME_GUARD_SWEEP,
}
# Regime C hard ceiling — 15% of bankroll per longshot, per the audit.
LONGSHOT_MAX_ALLOC_PCT = 0.15
# Regime E firewall — 40% of bankroll across the whole hourly ladder.
SWEEP_MAX_ALLOC_PCT = 0.40
# Regime D ceiling — a flip is a re-entry, not a fresh full-size position.
FLIP_MAX_ALLOC_PCT = 0.25


def normalize_guard_regime(regime: Any) -> str:
    """Map any regime spelling onto one of the four guard policies.

    Unknown / empty values fall back to ``STANDARD`` so an unrecognised label can
    never accidentally relax the guard.
    """
    token = str(regime or "").strip().upper()
    if not token:
        return REGIME_GUARD_STANDARD
    if token in REGIME_GUARD_ALIASES:
        return REGIME_GUARD_ALIASES[token]
    if token in (
        REGIME_GUARD_STANDARD,
        REGIME_GUARD_LONGSHOT,
        REGIME_GUARD_FLIP,
        REGIME_GUARD_SWEEP,
    ):
        return token
    return REGIME_GUARD_STANDARD


def net_ev_cents(model_prob: float, price: float, *, fee_rate: float = 0.07) -> float:
    """True net EV per contract, in cents, after the Kalshi V2 taker fee.

    For a binary: winning pays $1.00, losing pays $0.00, and we paid ``price``.
    So the net EV per contract is ``(P_model - price)`` dollars minus the
    quadratic fee ``fee_rate * price * (1 - price)``. Positive means the trade is
    +EV after fees; non-positive means it is fee-negative and should not fire at
    full size (or at all, depending on the guard tier).
    """
    p = max(0.0, min(1.0, float(model_prob)))
    px = max(0.0, min(1.0, float(price)))
    fee_cents = float(fee_rate) * px * (1.0 - px) * 100.0
    return (p - px) * 100.0 - fee_cents


#: Empirical win rate by entry-price bucket, derived from the graded-ticket audit
#: (``whale_score_ledger``). These are REAL observed outcomes, not assumptions — they
#: are the calibration anchor for :func:`dynamic_min_prob` and :func:`calibrate_prob`.
#: The 30-45c bucket is n=5 (low confidence); the 61-80c bands are the ones dragging
#: net EV negative despite the ~69% headline win rate.
_EMPIRICAL_WIN_RATE: tuple[tuple[float, float, float], ...] = (
    (0.30, 0.45, 0.20),  # n=5  (low sample — treated as a weak, high-variance band)
    (0.46, 0.60, 0.81),  # n=16 (the profitable sweet spot)
    (0.61, 0.72, 0.64),  # n=36 (fee-negative: ~64% < ~69% breakeven)
    (0.73, 0.80, 0.61),  # n=23 (fee-negative: ~61% < ~73% breakeven)
    (0.81, 1.00, 0.86),  # n=21
)


def _observed_win_rate(price: float) -> float:
    px = max(0.0, min(1.0, float(price)))
    for lo, hi, wr in _EMPIRICAL_WIN_RATE:
        if lo <= px < hi + 1e-9:
            return wr
    return 0.50


def dynamic_min_prob(entry_price: float, *, base_min_prob: float = 0.55) -> float:
    """Price-aware conviction floor.

    A FLAT ``min_prob`` is the wrong shape: a 55% floor that is right for a 45c
    asymmetric contract is far too loose for a 75c one, where a single loss erases
    three wins. The graded-ticket audit confirms it — the 61-80c band wins only
    ~62% (below its ~71%+ breakeven) and is net-negative, while 46-60c wins ~81%.
    So the floor RISES with price instead of being tightened uniformly (which would
    choke the profitable cheap band).
    """
    p = max(0.0, float(entry_price))
    if p < 0.56:
        return base_min_prob  # cheap: the 46-60c band observed ~81% win (strongly +EV)
    if p < 0.68:
        # mid: the 61-67c band observed only ~64% win — below its ~66-68% breakeven
        # after fee — so the floor must sit ABOVE that observed rate to stop the bleed.
        return max(base_min_prob, 0.65)
    return max(base_min_prob, 0.72)  # 0.68+: breakeven ~71%+ after fee


def calibrate_prob(raw_prob: float, price: float) -> float:
    """Empirically calibrate a raw model probability toward the graded-ticket
    outcomes for its price bucket.

    A mild 60/40 blend (raw model vs. observed bucket win rate) keeps the model's
    own signal dominant while pulling it back toward reality, so ``P_model = 0.65``
    on a 70c contract stops being treated as a 65% coin-flip when that band only
    actually wins ~61% of the time. No network/DB access — the anchor is the
    audited constant table above.
    """
    raw = max(0.0, min(1.0, float(raw_prob)))
    return 0.6 * raw + 0.4 * _observed_win_rate(float(price))


# --- Source win-rate weighting + signal-age decay -----------------------------
# These weight a signal's stated confidence toward the SOURCE's observed win rate
# and decay it as the signal ages. They are PURE and in-memory (no I/O, no
# network, no LLM) so they can run on the hot order path without ever blocking the
# event loop. Every input is defensively clamped so a missing timestamp, a
# zero-history source, or clock jitter can never produce None/NaN/Inf — or an
# oversized wager (decay must only ever SHRINK the stake, never inflate it).

#: Minimum settled samples before a source's win rate is trusted at all.
SOURCE_WIN_RATE_MIN_SAMPLES = 10
#: Seconds of signal age after which the confidence decay begins to ramp.
SIGNAL_AGE_DECAY_START_SEC = 45.0
#: Maximum confidence penalty at full staleness (30% -> scale floors at 0.70).
SIGNAL_AGE_DECAY_MAX_PENALTY = 0.30


def signal_age_sec(signal_timestamp: float | None, now: float | None = None) -> float:
    """Elapsed seconds since a signal's timestamp, floored at 0.

    A missing / unparseable / non-positive timestamp returns ``0.0`` (no decay). A
    NEGATIVE elapsed age (clock jitter or a forward clock) is clamped to ``0.0`` so
    the decay can never invert into an *oversized* wager.
    """
    if signal_timestamp is None:
        return 0.0
    try:
        ts = float(signal_timestamp)
    except (TypeError, ValueError):
        return 0.0
    if not math.isfinite(ts) or ts <= 0.0:
        return 0.0
    try:
        ref = float(now) if now is not None else time.time()
    except (TypeError, ValueError):
        ref = time.time()
    if not math.isfinite(ref):
        ref = time.time()
    return max(0.0, ref - ts)


def confidence_decay(
    age_sec: float,
    *,
    start_sec: float = SIGNAL_AGE_DECAY_START_SEC,
    max_penalty: float = SIGNAL_AGE_DECAY_MAX_PENALTY,
) -> float:
    """``1.0 -> (1.0 - max_penalty)`` multiplier as a signal ages; never inverts.

    Full confidence up to ``start_sec``, then a linear ramp down to
    ``1 - max_penalty`` over the following 120s. Age is floored at 0 and the result
    is clamped to ``[1 - max_penalty, 1.0]`` so a stale signal fires SMALLER, never
    larger.
    """
    a = max(0.0, float(age_sec))
    start = max(1.0, float(start_sec))
    penalty = max(0.0, min(1.0, float(max_penalty)))
    if a <= start:
        return 1.0
    ramp = min(1.0, (a - start) / 120.0)
    return 1.0 - ramp * penalty


def source_win_rate_weight(
    source_win_rate: float | None,
    source_samples: int = 0,
    *,
    min_samples: int = SOURCE_WIN_RATE_MIN_SAMPLES,
) -> float:
    """Reliability weight (0..1) for a source's historical win rate.

    Returns ``0.0`` (no weighting) when the rate is missing / unparseable / out of
    range or the sample count is below ``min_samples``; ramps linearly to ``1.0`` at
    ``2 * min_samples``. Always finite and in ``[0, 1]`` — never ``None``/NaN/Inf —
    so a zero-history source can never divide-by-zero or corrupt the blend.
    """
    try:
        wr = float(source_win_rate)
    except (TypeError, ValueError):
        return 0.0
    if not math.isfinite(wr) or not 0.0 <= wr <= 1.0:
        return 0.0
    try:
        n = int(source_samples)
    except (TypeError, ValueError):
        n = 0
    n = max(0, n)
    if n < min_samples:
        return 0.0
    return min(1.0, (n - min_samples) / float(max(1, min_samples)))


def signal_confidence(
    raw_confidence: float | None,
    price: float,
    *,
    source_win_rate: float | None = None,
    source_samples: int = 0,
    signal_age_sec: float = 0.0,
) -> float:
    """Calibrated + source-weighted + age-decayed confidence in ``[0, 1]``.

    PURE, in-memory, never raises. Pipeline:

    1. Clamp the raw confidence to ``[0.02, 0.98]`` (a missing / unparseable value
       falls back to a neutral ``0.5``).
    2. Calibrate toward the graded-ticket price-bucket win rate
       (:func:`calibrate_prob`).
    3. When a RELIABLE source win rate exists (:func:`source_win_rate_weight` > 0),
       blend the calibrated value toward it; otherwise keep the calibrated value
       (a missing source history is NOT a penalty — safe fallback).
    4. Apply the age decay (:func:`confidence_decay`) so a stale signal shrinks.

    The result is always a finite float in ``[0, 1]``.
    """
    try:
        raw = float(raw_confidence)
    except (TypeError, ValueError):
        raw = 0.5
    if not math.isfinite(raw):
        raw = 0.5
    raw = max(0.02, min(0.98, raw))

    calibrated = calibrate_prob(raw, price)

    w_src = source_win_rate_weight(source_win_rate, source_samples)
    blended = calibrated
    if w_src > 0.0:
        try:
            src = float(source_win_rate)
        except (TypeError, ValueError):
            src = calibrated
        if not math.isfinite(src) or not 0.0 <= src <= 1.0:
            src = calibrated
        blended = (1.0 - w_src) * calibrated + w_src * src

    blended *= confidence_decay(signal_age_sec)
    return max(0.0, min(1.0, blended))


def size_tier(
    *,
    prob_for_side: float,
    entry_price: float,
    min_prob: float,
    min_edge: float,
    fee_rate: float = 0.07,
    spread_cents: float | None = None,
    lead_lag_ok: bool = True,
) -> tuple[bool, float, str]:
    """Tiered entry decision: ``(pass, size_multiplier, reason)``.

    Replaces the hard binary veto for SECONDARY friction. Core EV/edge/conviction
    checks still hard-block (they are fundamental), but a signal that clears those
    yet has secondary friction (a wide spread, or a borderline lead-lag read) is
    SCALED DOWN to 0.5x instead of being discarded 100% of the time — preserving
    trade participation without chasing a bad price.
    """
    prob = float(prob_for_side)
    px = float(entry_price)
    floor = dynamic_min_prob(px, base_min_prob=min_prob)
    ev = net_ev_cents(prob, px, fee_rate=fee_rate)
    edge = prob - px - float(fee_rate) * px * (1.0 - px)

    if prob < floor:
        return False, 0.0, f"entry conviction {prob:.0%} < {floor:.0%} floor"
    if edge < min_edge:
        return False, 0.0, f"net edge {edge:+.3f} < {min_edge:.3f}"
    if ev <= 0.0:
        return False, 0.0, f"fee-negative EV {ev:+.2f}c"

    multiplier = 1.0
    friction: list[str] = []
    if spread_cents is not None and float(spread_cents) > 3.0:
        multiplier = min(multiplier, 0.5)
        friction.append(f"wide spread {float(spread_cents):.0f}c")
    if not lead_lag_ok:
        multiplier = min(multiplier, 0.5)
        friction.append("borderline lead-lag")
    if multiplier < 1.0:
        return True, multiplier, f"pass @{multiplier:.1f}x (" + "; ".join(friction) + ")"
    return True, 1.0, "pass @1.0x"


def altcoin_entry_guard(
    side: str,
    entry_price: float,
    prob_for_side: float,
    time_remaining: float,
    *,
    min_prob: float = 0.55,
    min_edge: float = 0.05,
    early_min_entry_price: float = 0.30,
    max_entry_price: float = 0.80,
    max_edge: float = 0.35,
    late_window_sec: float = 90.0,
    late_min_prob: float = 0.65,
    fee_per_contract: float | None = None,
    fee_rate: float = 0.07,
    alt_spot: float | None = None,
    strike_price: float | None = None,
    regime: str = REGIME_GUARD_STANDARD,
    longshot_min_prob: float = 0.35,
    longshot_min_entry_price: float = 0.05,
    longshot_max_edge: float = 0.55,
    frozen_price_floor: float = 0.70,
    block_negative_ev_above_frozen: bool = False,
    max_alloc_pct: float = 0.50,
    sweep_alloc_pct: float = 0.0,
    slippage_cents: float | None = None,
    max_slippage_cents: float = 3.0,
    audit: dict[str, Any] | None = None,
) -> tuple[bool, str]:
    """Unified entry guard for ALL FOUR assets: BTC, ETH, SOL and XRP.

    The SAME boundaries are enforced for every asset so a signal cannot slip through
    one lane by virtue of being BTC rather than an altcoin:

    * ``min_prob = 0.55``  — directional conviction floor on every entry.
    * ``early_min_entry_price = 0.30`` / ``max_entry_price = 0.80`` — price band.
    * ``min_edge = 0.05`` / ``max_edge = 0.35`` — NET of Kalshi V2 fee drag
      (``fee_rate * p * (1 - p)`` per contract, or an explicit ``fee_per_contract``).
    * ``late_window_sec = 90`` — inside the final 90 seconds the conviction floor
      rises to ``late_min_prob = 0.65`` and the spot must already be on the winning
      side of the strike when both are supplied.

    ``regime`` selects the policy for the three regimes the standard rules would
    otherwise refuse:

    * ``C_LONGSHOT`` — the price floor drops to ``longshot_min_entry_price`` (0.05)
      and the conviction floor to ``longshot_min_prob`` (0.35), the edge cap rises
      to ``longshot_max_edge`` (0.55), and the allocation is hard-capped at
      ``LONGSHOT_MAX_ALLOC_PCT`` (15%) with a ``max_slippage_cents`` guard.
    * ``D_FLIP`` — the standard rules, but the allocation is capped at
      ``FLIP_MAX_ALLOC_PCT`` (25%) because a flip is a re-entry. The executor must
      pair it with the ``FLIP_OVERRIDE`` event lease so the leg being reversed
      cannot block it.
    * ``E_SWEEP`` — the standard rules per leg plus a cumulative ``sweep_alloc_pct``
      firewall: the ladder may never exceed ``SWEEP_MAX_ALLOC_PCT`` (40%).

    Returns ``(ok, reason)``; ``reason`` always explains the block for the audit
    log. When ``audit`` is a dict it is populated with the resolved policy so the
    caller can log the allocation band without re-deriving it.
    """
    policy = normalize_guard_regime(regime)
    is_longshot = policy == REGIME_GUARD_LONGSHOT
    is_flip = policy == REGIME_GUARD_FLIP
    is_sweep = policy == REGIME_GUARD_SWEEP

    # Per-regime floors. Regime C is the ONLY tier allowed below the standard 0.30
    # price band, because a 5-30c tail is the entire point of that regime.
    floor_prob = longshot_min_prob if is_longshot else min_prob
    # Price-aware conviction floor (standard regime only). A flat 55% floor is too
    # loose for expensive contracts: the graded-ticket audit shows the 61-80c band
    # wins ~62% (below its ~71%+ breakeven) and is net-negative, so the floor rises
    # with price (0.72 for 0.68+) instead of being tightened uniformly. Longshot
    # keeps its own asymmetric floor.
    if not is_longshot:
        floor_prob = dynamic_min_prob(entry_price, base_min_prob=floor_prob)
    floor_price = longshot_min_entry_price if is_longshot else early_min_entry_price
    edge_cap = longshot_max_edge if is_longshot else max_edge
    if is_longshot:
        alloc_cap = LONGSHOT_MAX_ALLOC_PCT
    elif is_flip:
        alloc_cap = FLIP_MAX_ALLOC_PCT
    elif is_sweep:
        alloc_cap = SWEEP_MAX_ALLOC_PCT
    else:
        alloc_cap = max_alloc_pct
    if audit is not None:
        audit.clear()
        audit.update(
            {
                "regime": policy,
                "alloc_cap_pct": alloc_cap,
                "floor_prob": floor_prob,
                "floor_price": floor_price,
                "edge_cap": edge_cap,
                "slippage_cents": slippage_cents,
                "max_slippage_cents": max_slippage_cents,
                # Evaluation telemetry (raw/calibrated prob + net EV + decision), so
                # every tick's audit row is self-describing for future audits.
                "raw_prob": float(prob_for_side),
                "calibrated_prob": calibrate_prob(prob_for_side, entry_price),
                "net_ev_cents": net_ev_cents(prob_for_side, entry_price, fee_rate=fee_rate),
                "size_tier": 1.0,
                "decision": "",
                "skip_reason": "",
            }
        )

    def _block(reason: str) -> tuple[bool, str]:
        if audit is not None:
            audit["blocked"] = True
            audit["block_reason"] = reason
            audit["decision"] = "block"
            audit["skip_reason"] = reason
        return False, reason

    is_up = (side or "").upper() in ("YES", "UP", "ABOVE", "LONG", "CALL")

    # Fee drag per contract: explicit value wins, otherwise the Kalshi V2 schedule.
    if fee_per_contract is None:
        fee = max(0.0, float(fee_rate)) * float(entry_price) * (1.0 - float(entry_price))
    else:
        fee = max(0.0, float(fee_per_contract))

    # 1) Conviction floor — applies to every asset and every window.
    if prob_for_side < floor_prob:
        return _block(
            f"entry conviction {prob_for_side:.0%} < {floor_prob:.0%} floor"
        )

    # 2) Late window (final 90s): stronger conviction + already winning.
    if time_remaining <= late_window_sec:
        if prob_for_side < late_min_prob:
            return _block(
                f"late conviction {prob_for_side:.0%} < {late_min_prob:.0%}"
            )
        if alt_spot is not None and strike_price and strike_price > 0:
            winning = (is_up and alt_spot > strike_price) or (
                (not is_up) and alt_spot < strike_price
            )
            if not winning:
                return _block("late window: spot not on the winning side of the strike")

    # 3) Price band. Regime C may sit BELOW the floor but never above the ceiling.
    if entry_price < floor_price or entry_price > max_entry_price:
        return _block(
            f"price {entry_price:.0%} outside "
            f"[{floor_price:.0%}, {max_entry_price:.0%}]"
        )

    # 4) Regime C slippage guard — a tail entry fills badly when it fills at all.
    if is_longshot and slippage_cents is not None and max_slippage_cents > 0:
        if abs(float(slippage_cents)) > float(max_slippage_cents):
            return _block(
                f"longshot slippage {float(slippage_cents):+.2f}c exceeds "
                f"{float(max_slippage_cents):.2f}c guard"
            )

    # 5) Regime E firewall — the cumulative hourly ladder may never exceed 40%.
    if is_sweep and sweep_alloc_pct > SWEEP_MAX_ALLOC_PCT + 1e-9:
        return _block(
            f"sweep allocation {sweep_alloc_pct:.0%} exceeds "
            f"{SWEEP_MAX_ALLOC_PCT:.0%} firewall"
        )

    # 6) Fee-adjusted edge band (anti-hallucination + fee drag).
    edge = prob_for_side - entry_price - fee
    if edge > edge_cap:
        return _block(
            f"overconfidence: net edge {edge:+.0%} > {edge_cap:.0%} cap "
            f"(model {prob_for_side:.0%} vs book {entry_price:.0%}, fee {fee:.2%})"
        )
    if edge < min_edge:
        return _block(f"net edge {edge:+.3f} < {min_edge:.3f} (fee {fee:.3f})")

    # 7) Frozen-band fee firewall. Above ``frozen_price_floor`` (the low-earning
    #    70c+ band) a contract must carry a STRICTLY POSITIVE after-fee edge. The
    #    auto-tuner switches this on only when the historical 70c+ tier is
    #    measured as fee-negative, so the default is a no-op.
    if block_negative_ev_above_frozen and entry_price >= frozen_price_floor and edge <= 0.0:
        return _block(
            f"frozen band {entry_price:.0%} >= {frozen_price_floor:.0%} with "
            f"non-positive after-fee edge {edge:+.3f}"
        )
    if audit is not None:
        audit["blocked"] = False
        audit["block_reason"] = ""
        audit["edge"] = edge
        audit["decision"] = "pass"
        audit["skip_reason"] = ""
        audit["net_ev_cents"] = net_ev_cents(prob_for_side, entry_price, fee_rate=fee_rate)
        audit["calibrated_prob"] = calibrate_prob(prob_for_side, entry_price)
    if policy == REGIME_GUARD_STANDARD:
        # Keep the historical wording for the default lane so existing log greps
        # and operator dashboards do not change behaviour.
        return True, (
            f"entry guard passed (P={prob_for_side:.0%}, net edge {edge:+.3f} after fee)"
        )
    return True, (
        f"entry guard passed ({policy}, P={prob_for_side:.0%}, "
        f"net edge {edge:+.3f} after fee)"
    )


# Venue -> (Kalshi series ticker, ledger key, Coinbase spot symbol, state market attr).
ALTCOIN_ENGINES: dict[str, dict[str, str]] = {
    "kalshi_eth": {
        "ticker": "KXETH15M",
        "ledger": "ETH",
        "spot_symbol": "ETH-USD",
        "market_attr": "kalshi_eth_market",
        "spot_attr": "eth_price",
        "history_attr": "eth_price_history",
    },
    "kalshi_sol": {
        "ticker": "KXSOL15M",
        "ledger": "SOL",
        "spot_symbol": "SOL-USD",
        "market_attr": "kalshi_sol_market",
        "spot_attr": "sol_price",
        "history_attr": "sol_price_history",
    },
}


def _read_tuned_params() -> dict[str, Any]:
    """The auto-tuner's tuned params, re-read only when the file changes.

    One ``stat()`` per guard call, a JSON parse only when the mtime moves — so
    hot-reloading costs effectively nothing on the execution path.
    """
    try:
        mtime = TUNED_PARAMS_PATH.stat().st_mtime
    except OSError:
        _TUNED_CACHE["mtime"] = None
        _TUNED_CACHE["params"] = {}
        return {}
    if _TUNED_CACHE["mtime"] == mtime:
        return _TUNED_CACHE["params"]
    params: dict[str, Any] = {}
    try:
        payload = json.loads(TUNED_PARAMS_PATH.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        payload = {}
    raw = payload.get("params") if isinstance(payload, dict) else None
    if isinstance(raw, dict):
        for key, value in raw.items():
            name = str(key).strip().lower()
            if name not in TUNED_GUARD_KEYS:
                continue
            if name == "block_negative_ev_above_frozen":
                params[name] = bool(value)
                continue
            try:
                params[name] = float(value)
            except (TypeError, ValueError):
                continue
    _TUNED_CACHE["mtime"] = mtime
    _TUNED_CACHE["params"] = params
    return params


def tuned_guard_params(base: Any = None) -> dict[str, Any]:
    """Guard kwargs = the current config, overridden by the auto-tuner's file.

    ``base`` may be a Pydantic ``AltcoinGuardConfig`` or a plain mapping; any key
    it does not carry is omitted so the guard's own defaults apply. The tuned
    file always WINS over the config, which is what lets a tuning run take effect
    on the very next entry without an engine restart.
    """
    params: dict[str, Any] = {}
    if base is not None:
        for key in TUNED_GUARD_KEYS:
            if isinstance(base, dict):
                value = base.get(key)
            else:
                value = getattr(base, key, None)
            if value is not None:
                params[key] = value
    params.update(_read_tuned_params())
    return params
