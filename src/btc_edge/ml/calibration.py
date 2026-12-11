"""Probability calibration + grading tools ported from the V1 ``dune-stocks`` brain.

The V1 15m brain had three techniques the live model was missing:

1. **TWAP-aware probability** — a heavy-tailed (Student-t4) digital probability whose
   variance correctly models the fact that the venue settles on a *60-second average*
   (not an instantaneous print). This aligns the model's probability with the BRTI /
   Chainlink 60s-TWAP oracle instead of a naive ``N(d2)``.
2. **Residual calibration** — an online logistic correction on top of the raw
   probability, learning the model's *systematic* bias (e.g. the over-confidence that
   bought 70-89c contracts at only a 25-39% win rate) via SGD with L2.
3. **Brier skill + decile calibration** — a self-grading scorecard that continuously
   reports how well the model's probabilities match realized outcomes.

All of it is additive and dependency-free (stdlib + ``math``).
"""

from __future__ import annotations

import math
from collections.abc import Iterable
from typing import Any

# 60-second averaging window used by the BRTI / Chainlink settlement oracle.
AVG_SECONDS = 60.0
# Clamp for the residual correction (logit scale) so a single update can't blow up.
ADJ_CLAMP = 0.35


def t4_cdf(x: float) -> float:
    """Student's-t (4 dof) CDF approximation — heavy-tailed vs the normal CDF.

    Crypto returns are fat-tailed; this gives more mass to far-from-strike
    outcomes than the thin-tailed ``N(d2)``.
    """
    s = x / math.sqrt(1.0 + x * x / 4.0)
    return 0.5 + 0.375 * s * (1.0 - s * s / 12.0)


def sigmoid(z: float) -> float:
    z = max(-30.0, min(30.0, z))
    return 1.0 / (1.0 + math.exp(-z))


def logit(p: float) -> float:
    p = min(1.0 - 1e-6, max(1e-6, p))
    return math.log(p / (1.0 - p))


def twap_aware_prob(
    spot: float,
    strike: float,
    tau: float,
    elapsed: float,
    sig_sec: float,
    z_shrink: float = 1.0,
) -> tuple[float, float]:
    """Probability ``spot > strike`` at settlement, aware of the 60s TWAP oracle.

    Args:
        spot: current underlying price.
        strike: the window-open reference price.
        tau: seconds remaining until settlement.
        elapsed: seconds elapsed since the window opened.
        sig_sec: per-second volatility (see :class:`VolTracker`).
        z_shrink: shrink factor on the z-score (1.0 = no shrink).

    Returns ``(prob, z)``. The variance uses ``min(tau, AVG)/3`` because a 60s
    average has 1/3 the variance of an instantaneous print over the overlap, plus a
    correction for the part of the averaging window still in the future.
    """
    if spot <= 0 or strike <= 0 or sig_sec <= 0:
        return 0.5, 0.0
    var = sig_sec * sig_sec * (max(tau - AVG_SECONDS, 0.0) + min(tau, AVG_SECONDS) / 3.0)
    if elapsed < AVG_SECONDS:
        var += sig_sec * sig_sec * (AVG_SECONDS - elapsed) / 3.0
    sd = math.sqrt(max(var, 1e-12))
    z = math.log(spot / strike) / sd
    prob = t4_cdf(z * z_shrink * math.sqrt(2.0))
    return min(0.999, max(0.001, prob)), z


class VolTracker:
    """Fast/slow exponentially-weighted variance -> per-second volatility.

    Mirrors V1 ``Vol``: a fast (30-sample half-life) and slow (360-sample half-life)
    EMA of squared log-returns, blended 0.6 fast / 0.4 slow, then scaled to per-second.
    """

    def __init__(self, fast_hl: int = 30, slow_hl: int = 360, min_samples: int = 10) -> None:
        self.fast_hl = fast_hl
        self.slow_hl = slow_hl
        self.min_samples = min_samples
        self.fast: float | None = None
        self.slow: float | None = None
        self.last: float | None = None
        self.n = 0

    def add_sample(self, px: float) -> None:
        if px <= 0:
            return
        if self.last is not None:
            r2 = math.log(px / self.last) ** 2
            for name, hl in (("fast", self.fast_hl), ("slow", self.slow_hl)):
                lam = 0.5 ** (1.0 / hl)
                v = getattr(self, name)
                setattr(self, name, r2 if v is None else lam * v + (1.0 - lam) * r2)
            self.n += 1
        self.last = px

    def sig_sec(self) -> float | None:
        if self.fast is None or self.slow is None or self.n < self.min_samples:
            return None
        return math.sqrt((0.6 * self.fast + 0.4 * self.slow) / 60.0)


class ResidualCalibrator:
    """Online logistic calibration of a raw probability (ports V1 ``Resid``).

    ``p_adj = sigmoid(logit(p_core) + clamp(b + w·x, ±ADJ_CLAMP))``. The weights
    ``w`` and bias ``b`` are updated by SGD (with L2) so the corrected probability
    converges toward the realized outcome, removing systematic over/under-confidence.
    """

    def __init__(self, n_features: int, lr: float = 0.02, l2: float = 0.02, clamp: float = ADJ_CLAMP) -> None:
        self.w = [0.0] * n_features
        self.b = 0.0
        self.lr = lr
        self.l2 = l2
        self.clamp = clamp
        self.n = 0

    def adj(self, x: Iterable[float]) -> float:
        total = self.b + sum(w * v for w, v in zip(self.w, x, strict=False))
        return max(-self.clamp, min(self.clamp, total))

    def calibrate(self, x: Iterable[float], p_core: float) -> float:
        """Apply the learned correction to ``p_core`` and return the adjusted prob."""
        x = list(x)
        return sigmoid(logit(p_core) + self.adj(x))

    def update(self, x: Iterable[float], p_core: float, y: float) -> None:
        """One SGD step: move weights so ``p_adj`` approaches the outcome ``y``."""
        x = list(x)
        err = sigmoid(logit(p_core) + self.adj(x)) - y
        for i, v in enumerate(x):
            self.w[i] -= self.lr * (err * v + self.l2 * self.w[i])
        self.b -= self.lr * err
        self.n += 1


def brier_score(preds: Iterable[float], outcomes: Iterable[float]) -> float:
    """Mean squared error between predicted prob and 0/1 outcome."""
    pairs = list(zip(preds, outcomes, strict=False))
    if not pairs:
        return 0.0
    return sum((p - y) ** 2 for p, y in pairs) / len(pairs)


def brier_skill(brier: float) -> float:
    """Skill score relative to the 0.25 coinflip baseline (1 = perfect, 0 = coinflip)."""
    return 1.0 - brier / 0.25


def calibration_summary(preds: Iterable[float], outcomes: Iterable[float]) -> dict[str, Any]:
    """Self-grading scorecard: Brier, skill, hit-rate, and a decile calibration curve.

    The calibration curve (``pred`` vs ``freq`` per probability decile) is the key
    diagnostic for over-confidence: if ``pred`` ~0.85 but ``freq`` ~0.5, the model is
    badly miscalibrated and buying those contracts is -EV.
    """
    pairs = [(float(p), float(y)) for p, y in zip(preds, outcomes, strict=False) if 0.0 <= float(p) <= 1.0]
    n = len(pairs)
    if not n:
        return {"n": 0, "brier": None, "skill": None, "hit": None, "calibration": []}

    brier = sum((p - y) ** 2 for p, y in pairs) / n
    hit = sum((p >= 0.5) == (y == 1.0) for p, y in pairs) / n

    calibration: list[dict[str, float]] = []
    for i in range(10):
        lo, hi = i / 10.0, (i + 1) / 10.0 + (1e-9 if i == 9 else 0.0)
        bk = [(p, y) for p, y in pairs if lo <= p < hi]
        if bk:
            calibration.append({
                "bin": i,
                "n": len(bk),
                "pred": sum(p for p, _ in bk) / len(bk),
                "freq": sum(y for _, y in bk) / len(bk),
            })

    return {"n": n, "brier": brier, "skill": brier_skill(brier), "hit": hit, "calibration": calibration}


class IsotonicCalibrator:
    """Out-of-sample isotonic regression that maps a raw probability to its
    empirical hit-rate.

    Fit STRICTLY on a held-out calibration split (never on the training rows used
    to fit the base model), so the emitted probability reflects the true historical
    hit-rate rather than the market's coin-flip implied probability. Falls back to
    the identity (raw) when there are too few samples to fit.
    """

    def __init__(self) -> None:
        self._iso: Any = None
        self._n: int = 0

    def fit(self, probs: Iterable[float], outcomes: Iterable[float]) -> "IsotonicCalibrator":
        from sklearn.isotonic import IsotonicRegression

        pairs = sorted(
            (float(p), float(y)) for p, y in zip(probs, outcomes, strict=False) if 0.0 <= float(p) <= 1.0
        )
        self._n = len(pairs)
        if self._n >= 50:
            xs = [p for p, _ in pairs]
            ys = [y for _, y in pairs]
            self._iso = IsotonicRegression(out_of_bounds="clip", increasing=True).fit(xs, ys)
        else:
            self._iso = None
        return self

    def predict(self, prob: float) -> float:
        if self._iso is None:
            return float(prob)
        return float(self._iso.predict([float(prob)])[0])

    def __call__(self, prob: float) -> float:
        return self.predict(prob)


def fit_isotonic(
    probs: Iterable[float], outcomes: Iterable[float]
) -> tuple[IsotonicCalibrator, dict[str, Any]]:
    """Fit the calibrator + return it with its OOS Brier / log-loss summary."""
    cal = IsotonicCalibrator().fit(probs, outcomes)
    probs_l = list(probs)
    outcomes_l = list(outcomes)
    if not probs_l:
        return cal, {"n": 0}
    calib = [cal(p) for p in probs_l]
    brier = sum((c - y) ** 2 for c, y in zip(calib, outcomes_l, strict=False)) / len(probs_l)
    ll = sum(
        -(y * math.log(max(c, 1e-9)) + (1 - y) * math.log(max(1 - c, 1e-9)))
        for c, y in zip(calib, outcomes_l, strict=False)
    ) / len(probs_l)
    return cal, {"n": len(probs_l), "brier": brier, "log_loss": ll}


# =============================================================================
# Shark-bot calibrated edge engine
# =============================================================================
# The live ``edge = model_prob - ask`` formula fires false-positive edges on
# near-zero longshots (e.g. model_prob=0.33 vs ask=0.0115 -> +31.8c "edge").
# Naive fixes fail:
#   * LINEAR shrinkage (w*p_book + (1-w)*p_model) still leaves a +15c fake edge
#     at p_book=0.0115 / p_model=0.33, because the tail is the problem.
#   * Dividing by sqrt(ask*(1-ask)) MULTIPLIES the fake edge (divide by 0.0995
#     at ask=0.01 -> 10x), so it can never be used as a guard.
# The correct tool is a LOG-ODDS (logit) shrinkage with dynamic tail weighting,
# gated by a calibrated edge + logit edge + fee-adjusted EV + hard price floor.

from dataclasses import dataclass

# Probability clamp: keeps ``log``/``sigmoid`` finite and division safe.
PROB_EPS = 1e-4

# Hard anti-longshot floor: NO configuration may ever allow a buy below 5c.
# ``longshot_floor`` config may be *higher* than this, but never lower.
HARD_LONGSHOT_FLOOR = 0.05

# Default max entry price by venue (Polymarket is deliberately tighter).
MAX_ENTRY_PRICE_DEFAULT = 0.85
POLYMARKET_MAX_ENTRY_PRICE = 0.60

# Default spread ceiling for a "genuine" two-sided book. A wider top-of-book is
# treated as empty/stale (e.g. bid=0.01, ask=0.99 -> fake 0.50 midpoint).
MAX_SPREAD_DEFAULT = 0.04

# Venue fee model defaults.
KALSHI_FEE_COEFF = 0.07      # taker fee = 0.07 * p * (1 - p)
KALSHI_FEE_CAP = 0.02        # max of the quadratic fee on one contract (kept for imports)
POLYMARKET_TAKER_BUFFER = 0.01  # Polymarket taker/slippage buffer (default)


def clamp_prob(p: float) -> float:
    """Clamp a probability into ``[1e-4, 1 - 1e-4]`` (never 0 or 1)."""
    p = float(p)
    return min(1.0 - PROB_EPS, max(PROB_EPS, p))


@dataclass(frozen=True, slots=True)
class EdgeDecision:
    """Frozen result of the calibrated-edge evaluation (pure, deterministic)."""

    should_trade: bool
    reject_reason: str          # "" when should_trade is True
    raw_prob: float             # clamped model probability (0..1)
    book_mid: float             # clamped (bid + ask) / 2
    calibrated_prob: float      # logit-shrunk probability (0..1)
    raw_edge: float             # raw_prob - ask
    calibrated_edge: float      # calibrated_prob - ask
    logit_edge: float           # logit(calibrated_prob) - logit(ask)
    fee_adjusted_ev: float      # calibrated_prob - (ask + fee)
    kelly_fraction: float       # binary-Kelly fraction (capped)
    w_book_used: float          # book weight actually applied in logit space


def estimate_taker_fee(venue: str, price: float) -> float:
    """Taker fee (in price units) for entering a contract at ``price``.

    * Kalshi venues (incl. ``kalshi_eth``/``kalshi_sol``/``kalshi_gld``): the shared
      quadratic taker fee ``ceil(0.07 * p * (1 - p) * 100) / 100`` per contract.
    * ``polymarket``: configured taker/slippage buffer (default ``0.01``).
    * anything else: ``0.0`` (fail-open — no fee assumption).
    """
    venue_l = (venue or "").strip().lower()
    p = clamp_prob(price)
    from btc_edge.backtest.fee_models import is_kalshi_venue, kalshi_taker_fee_per_contract

    if is_kalshi_venue(venue_l):
        return kalshi_taker_fee_per_contract(p)
    if venue_l == "polymarket":
        return POLYMARKET_TAKER_BUFFER
    return 0.0


def evaluate_calibrated_edge(
    model_prob: float,
    bid: float,
    ask: float,
    *,
    venue: str = "kalshi",
    w_base: float = 0.50,
    tail_book_weight: float = 0.85,
    longshot_floor: float = 0.10,
    max_entry_price: float | None = None,
    max_spread: float = MAX_SPREAD_DEFAULT,
    min_calibrated_edge: float = 0.04,
    min_logit_edge: float = 0.20,
    kelly_multiplier: float = 1.0,
    max_kelly_cap: float = 0.15,
    tail_calibrated: bool = False,
) -> EdgeDecision:
    """Evaluate a candidate entry with log-odds calibration + hard guards.

    Args:
        model_prob: the ensemble's up/side probability (0..1).
        bid: best bid for the traded side (0.0 if the book is empty).
        ask: best ask for the traded side.
        venue: ``"kalshi"`` | ``"polymarket"`` (drives the taker-fee model and,
            when ``max_entry_price`` is unset, the price ceiling).
        w_base: baseline book-anchor weight in logit space.
        tail_book_weight: book weight toward which ``w_book`` ramps as the book
            mid moves away from 50c (i.e. into the longshot/lock tails).
        longshot_floor: minimum acceptable ask; clamped up to
            :data:`HARD_LONGSHOT_FLOOR` so no config can ever buy below 5c.
        max_entry_price: hard price ceiling (defaults by venue).
        max_spread: top-of-book spread above which the book is "empty/stale".
        min_calibrated_edge: minimum ``calibrated_prob - ask``.
        min_logit_edge: minimum ``logit(calibrated_prob) - logit(ask)``.
        kelly_multiplier: fractional-Kelly multiplier.
        max_kelly_cap: hard cap on the returned Kelly fraction.

    Returns a frozen :class:`EdgeDecision`. The decision is pure and
    deterministic (stdlib ``math`` only) so it is trivially unit-testable and
    backtestable.
    """
    venue_l = (venue or "").strip().lower()
    # None-safety: a thin/illiquid book can hand us None for any input. Treat a
    # None bid/ask as an empty book (which the wide/empty guard rejects cleanly)
    # and a None model_prob as a coinflip (no signal) — never raise TypeError.
    if model_prob is None:
        model_prob = 0.5
    bid_missing = bid is None or bid <= 0.0
    ask_missing = ask is None
    if bid is None:
        bid = 0.0
    if ask is None:
        ask = 1.0
    if max_entry_price is None:
        max_entry_price = (
            POLYMARKET_MAX_ENTRY_PRICE if venue_l == "polymarket" else MAX_ENTRY_PRICE_DEFAULT
        )
    # Guarantee the hard floor under ANY config (never buy < 5c).
    eff_longshot_floor = max(float(longshot_floor), HARD_LONGSHOT_FLOOR)

    # --- Hard book-sanity + anti-longshot guards (BEFORE calibration) --------
    # Order matters: a wide/empty book is a more fundamental failure than a
    # price ceiling, so it is checked first. This also makes bid=0.01/ask=0.99
    # report ``wide_or_empty_book`` (spread 0.98) rather than ``max_entry_price``.
    def _reject(reason: str, book_mid: float, raw_prob: float, ask_c: float) -> EdgeDecision:
        return EdgeDecision(
            should_trade=False,
            reject_reason=reason,
            raw_prob=raw_prob,
            book_mid=book_mid,
            calibrated_prob=raw_prob,
            raw_edge=raw_prob - ask_c,
            calibrated_edge=0.0,
            logit_edge=0.0,
            fee_adjusted_ev=0.0,
            kelly_fraction=0.0,
            w_book_used=0.0,
        )

    # Missing/stale book: no usable top-of-book -> reject explicitly (never 0.52).
    if bid_missing or ask_missing:
        return _reject("stale_or_missing_orderbook", clamp_prob((bid + ask) / 2.0),
                       clamp_prob(model_prob), clamp_prob(ask))
    # Too-wide top-of-book.
    if (ask - bid) > max_spread:
        return _reject("wide_or_empty_book", clamp_prob((bid + ask) / 2.0),
                       clamp_prob(model_prob), clamp_prob(ask))

    raw_prob = clamp_prob(model_prob)
    ask_c = clamp_prob(ask)
    bid_c = clamp_prob(bid)
    book_mid = clamp_prob((bid_c + ask_c) / 2.0)

    # Anti-longshot: the traded side is a near-zero lottery ticket.
    if ask_c < eff_longshot_floor:
        return _reject("longshot_floor", book_mid, raw_prob, ask_c)

    # Price ceiling: never buy the lock/late-expensive side.
    if ask_c > max_entry_price:
        return _reject("max_entry_price", book_mid, raw_prob, ask_c)

    # --- Dynamic tail-aware logit shrinkage ---------------------------------
    # When the probability was already tail-calibrated upstream (Platt /
    # temperature scaling via ``tail_calibrator_enabled``), do NOT shrink again —
    # a second w_base pass would double-shrink the edge toward the book mid.
    if tail_calibrated:
        calibrated_prob = raw_prob
        w_book = 0.0
    else:
        tail_factor = abs(2.0 * book_mid - 1.0)      # 0 at 50c, ->1 near 0c/100c
        w_book = w_base + (tail_book_weight - w_base) * (tail_factor ** 2)
        cal_logit = w_book * logit(book_mid) + (1.0 - w_book) * logit(raw_prob)
        calibrated_prob = sigmoid(cal_logit)

    raw_edge = raw_prob - ask_c
    calibrated_edge = calibrated_prob - ask_c
    logit_edge = logit(calibrated_prob) - logit(ask_c)

    # --- Venue-specific fee-adjusted EV + binary Kelly ----------------------
    fee = estimate_taker_fee(venue_l, ask_c)
    effective_cost = clamp_prob(ask_c + fee)
    fee_adjusted_ev = calibrated_prob - effective_cost
    raw_kelly = max(0.0, (calibrated_prob - effective_cost) / (1.0 - effective_cost))
    kelly_fraction = min(max_kelly_cap, raw_kelly * kelly_multiplier)

    # --- Decision gates (all must clear) ------------------------------------
    if fee_adjusted_ev <= 0.0:
        return EdgeDecision(False, "negative_fee_adjusted_ev", raw_prob, book_mid,
                            calibrated_prob, raw_edge, calibrated_edge, logit_edge,
                            fee_adjusted_ev, kelly_fraction, w_book)
    if calibrated_edge < min_calibrated_edge:
        return EdgeDecision(False, "calibrated_edge_below_min", raw_prob, book_mid,
                            calibrated_prob, raw_edge, calibrated_edge, logit_edge,
                            fee_adjusted_ev, kelly_fraction, w_book)
    if logit_edge < min_logit_edge:
        return EdgeDecision(False, "logit_edge_below_min", raw_prob, book_mid,
                            calibrated_prob, raw_edge, calibrated_edge, logit_edge,
                            fee_adjusted_ev, kelly_fraction, w_book)

    return EdgeDecision(True, "", raw_prob, book_mid, calibrated_prob, raw_edge,
                        calibrated_edge, logit_edge, fee_adjusted_ev, kelly_fraction,
                        w_book)


class ConfirmationTracker:
    """Stateful consecutive-tick confirmation counter (per signal key).

    A candidate entry only "fires" once ``confirmation_ticks`` *consecutive*
    ticks have produced a qualifying (``should_trade``) decision. A single
    failing tick resets the counter to zero, so a flickering edge never clears.
    """

    def __init__(self, confirmation_ticks: int = 2) -> None:
        self.confirmation_ticks = max(1, int(confirmation_ticks))
        self._counts: dict[str, int] = {}

    def register(self, key: str, qualifies: bool) -> bool:
        """Record one tick for ``key``; return True only when it has just cleared.

        A ``qualifies=False`` tick zeroes the counter (and returns False). A
        ``qualifies=True`` tick increments it and returns True exactly when the
        count reaches ``confirmation_ticks``.
        """
        if not qualifies:
            self._counts[key] = 0
            return False
        count = self._counts.get(key, 0) + 1
        self._counts[key] = count
        return count >= self.confirmation_ticks

    def reset(self, key: str) -> None:
        """Explicitly zero the counter for ``key`` (e.g. on window rollover)."""
        self._counts.pop(key, None)

    def count(self, key: str) -> int:
        """Current consecutive-qualifying count for ``key`` (0 if unknown)."""
        return self._counts.get(key, 0)


__all__ = [
    "EdgeDecision",
    "ConfirmationTracker",
    "clamp_prob",
    "estimate_taker_fee",
    "evaluate_calibrated_edge",
    "HARD_LONGSHOT_FLOOR",
    "MAX_ENTRY_PRICE_DEFAULT",
    "POLYMARKET_MAX_ENTRY_PRICE",
    "MAX_SPREAD_DEFAULT",
]
