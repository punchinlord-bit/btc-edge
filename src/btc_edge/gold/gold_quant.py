"""Pure, deterministic quant primitives for the Kalshi Gold event lane.

Pure functions only: no I/O, no network, no clock, no module-level mutable state.
That lets the whole Gold edge be verified deterministically in CI and re-used
verbatim by both the shadow trainer and (later) the live worker.

MECHANICS VERIFIED AGAINST THE LIVE EXCHANGE (2026-11-10, api.elections.kalshi.com)
----------------------------------------------------------------------------------
KXGOLD15M  "Gold price up in next 15 mins?"
    ticker  KXGOLD15M-26NOV101345-45   (suffix = the close minute, 45 == 13:45)
    strike  greater_or_equal, floor_strike == the PREVIOUS 15m close, i.e. the
            contract is RELATIVE: close(13:45) >= close(13:30).
    close   13:45:00Z, expected_expiration_time 13:50:00Z, latest_expiration_time
            a FULL WEEK later, settlement_timer_seconds = 1.
    rules   "...close price of the 1-minute **Pyth GOLD** candlestick..." -> the
            settlement source agency is Pyth GOLD, NOT CME COMEX GC futures and
            NOT LBMA.

KXGOLDH  "Gold Hourly"
    ticker  KXGOLDH-26NOV1015-T4011.99
    strike  greater, floor_strike == a FIXED dollar strike (4011.99) -> a DIGITAL
            CALL, so theta decay is real, settlement_timer_seconds = 60.

Tick structure is NOT constant. The live price_ranges payload reports 0.001 below
0.10, 0.01 from 0.10 to 0.90, and 0.001 above 0.90. A flat one-cent slippage
assumption is therefore wrong in the tails.

Fee schedule is the standard Kalshi 0.07 curve, but the ROUNDING model matters:
docs.kalshi.com/getting_started/fee_rounding defines the net fee as
ceil_6dp(model_fee) + balance_rounding - rebate, which is NOT the legacy "ceil to
the next cent" model this repo uses elsewhere. The legacy model overstates the fee
by up to ~2x on sub-10c contracts -- exactly the tail regime a Gold lane lives in.
"""

from __future__ import annotations

import math
from collections.abc import Sequence
from dataclasses import dataclass
from statistics import NormalDist

import numpy as np

# --- Verified series identifiers ------------------------------------------------
GOLD_SERIES_15M = "KXGOLD15M"
GOLD_SERIES_HOURLY = "KXGOLDH"
GOLD_SERIES_MONTHLY = "KXGOLDMON"
GOLD_SERIES_YEAR_END = "KXGOLDY"
GOLD_SERIES_DXY = "KXDXYVSGOLD"

# The exchange's own words. Anything else (GC=F, XAUUSD, LBMA) is a DIFFERENT
# price series and therefore carries basis risk against settlement.
GOLD_SETTLEMENT_SOURCE = "Pyth GOLD"

KALSHI_FEE_RATE = 0.07
# Direct members settle balances to $0.0001; FCM/non-direct to $0.01. The legacy
# repo model implicitly assumes the coarser FCM grid.
DIRECT_MEMBER_PRECISION = 0.0001
FCM_MEMBER_PRECISION = 0.01

GOLD_TICK_SMALL = 0.001
GOLD_TICK_WIDE = 0.01
GOLD_TICK_SMALL_BELOW = 0.10
GOLD_TICK_SMALL_ABOVE = 0.90

# --- Statistical kill-criteria thresholds ---------------------------------------
KILL_MIN_OBSERVATIONS = 200          # fewer than this and no statistic is meaningful
KILL_MAX_HURST = 0.65                # H above this = super-trending, AR(1) model does not apply
KILL_MIN_HURST = 0.35                # H below this = strongly mean-reverting, different model
# The "continuous downs" hypothesis REQUIRES serial correlation to exist. A
# |z| below this means the pattern is noise and there is nothing to exploit.
# NOTE: this is a MINIMUM, not a maximum -- an earlier draft treated a
# significant VR as a kill, which inverted the test and made the tool abort
# exactly when an edge was present.
KILL_MIN_VR_Z = 1.96                 # structure must clear 95% significance
KILL_MIN_NET_EV_CENTS = 0.50         # net EV per contract must clear half a cent
KILL_MAX_FEE_DRAG_PCT = 35.0         # fees+slippage may not exceed 35% of gross edge
KILL_MAX_SETTLEMENT_DELAY_HOURS = 168.0   # 7-day late-determination lockup
KILL_MIN_RUNS_P = 0.01               # runs-test p-value floor for the CORROBORATING direction

# --- Markov / breakeven-derived thresholds ---------------------------------------
# "Continuous downs" is a TWO-STATE MARKOV statement: P(down|down) > P(down|up).
# Testing a marginal against 0.50 is the wrong null and has almost no power
# against state memory (see Section 1 of docs/audit-log.md). The direct test is
# the 2x2 Fisher exact test on the transition table.
#
# MARKOV_ALPHA is a statistical significance level, not an economic cutoff. The
# economic cutoff is NOT hard-coded: it is derived per-call from the breakeven
# identity q* = entry_price + fee_per_contract + slippage, because a contract
# pays $1 so one dollar of cost == one probability point of required edge.
MARKOV_ALPHA = 0.05


def _clean(values: Sequence[float] | np.ndarray) -> np.ndarray:
    """Return a 1-D float64 array with non-finite entries dropped.

    Guarding here stops a single NaN from poisoning every downstream statistic
    (a NaN Hurst silently reads as "no edge" and disables the lane).
    """
    arr = np.asarray(values, dtype=np.float64).ravel()
    if arr.size == 0:
        return arr
    return arr[np.isfinite(arr)]


def _clamp(value: float, lo: float, hi: float) -> float:
    return max(lo, min(hi, float(value)))


@dataclass(frozen=True, slots=True)
class GoldMechanics:
    """The certified contract terms that drive every downstream assumption."""

    series: str
    title: str
    strike_type: str
    relative_strike: bool
    settlement_source: str
    settlement_timer_seconds: int
    tick_small: float = GOLD_TICK_SMALL
    tick_wide: float = GOLD_TICK_WIDE
    fee_rate: float = KALSHI_FEE_RATE

    @property
    def theta_applies(self) -> bool:
        """True when the contract is a FIXED-strike digital (real theta decay).

        A RELATIVE contract (strike == previous close) is a pure sign bet: its
        fair value is a martingale at 0.50 and carries no time decay. A FIXED
        strike digital does decay toward 0/1 as the clock runs down, so only that
        shape can produce "continuous downs" that are a theta artifact rather
        than an underlying trend.
        """
        return not self.relative_strike


GOLD_15M_MECHANICS = GoldMechanics(
    series=GOLD_SERIES_15M,
    title="Gold price up in next 15 mins?",
    strike_type="greater_or_equal",
    relative_strike=True,
    settlement_source=GOLD_SETTLEMENT_SOURCE,
    settlement_timer_seconds=1,
)

GOLD_HOURLY_MECHANICS = GoldMechanics(
    series=GOLD_SERIES_HOURLY,
    title="Will the gold close price be above the strike on the settlement date?",
    strike_type="greater",
    relative_strike=False,
    settlement_source=GOLD_SETTLEMENT_SOURCE,
    settlement_timer_seconds=60,
)


def gold_tick_for(price: float) -> float:
    """Return the exchange tick size that actually applies at ``price``.

    Verified from the live ``price_ranges`` payload: 0.001 in both tails, 0.01 in
    the 0.10-0.90 body. Slippage must be charged in the tick that actually
    applies, otherwise a 5.5c contract looks like it has 18% slippage.
    """
    p = _clamp(price, 0.0, 1.0)
    if p < GOLD_TICK_SMALL_BELOW or p > GOLD_TICK_SMALL_ABOVE:
        return GOLD_TICK_SMALL
    return GOLD_TICK_WIDE


def log_returns(prices: Sequence[float] | np.ndarray) -> np.ndarray:
    """Log returns of a positive price series; non-positive prices are dropped."""
    arr = _clean(prices)
    arr = arr[arr > 0.0]
    if arr.size < 2:
        return np.empty(0, dtype=np.float64)
    return np.diff(np.log(arr))


def hurst_exponent(
    returns: Sequence[float] | np.ndarray,
    *,
    min_obs: int = 64,
) -> float | None:
    """Hurst exponent of the PATH implied by ``returns`` (variogram estimator).

    The returns are cumulated into the price path first, then ``H`` is fitted from
    the scaling of the variance of m-step increments, ``Var(x_{t+m} - x_t) ~ m^(2H)``,
    so the fitted slope is halved.

    Why the variogram and not R/S: the rescaled-range estimator is badly biased in
    the short-memory regime a 15-minute binary actually lives in (an AR(1) return
    process returns ~0.38 for a *trending* series -- the wrong sign of signal).
    The variogram is unbiased on the same input and degrades gracefully.

    IMPORTANT INTERPRETATION NOTE: for any SHORT-memory process (AR(1) with
    geometrically decaying autocorrelation) ``H`` tends to 0.5 asymptotically no
    matter how strong the momentum is, because the increment variance grows
    linearly in ``m`` once the autocorrelations have decayed. So ``H`` alone can
    NOT clear a 15-minute gold edge -- the Variance Ratio at the traded horizon is
    the load-bearing test, and ``H`` is reported as corroboration only.

    ``H ~ 0.5``  random walk; ``H > 0.5`` persistent; ``H < 0.5`` anti-persistent.
    Returns ``None`` when the sample is too short or degenerate.
    """
    r = _clean(returns)
    if r.size < min_obs:
        return None
    level = np.cumsum(r)
    lags: list[int] = []
    var_m: list[float] = []
    m = 2
    while m <= level.size // 4:
        diff = level[m:] - level[:-m]
        v = float(np.var(diff, ddof=1))
        if v > 0.0 and math.isfinite(v):
            lags.append(m)
            var_m.append(v)
        m *= 2
    if len(lags) < 3:
        return None
    slope = float(np.polyfit(np.log(np.asarray(lags)), np.log(np.asarray(var_m)), 1)[0])
    if not math.isfinite(slope):
        return None
    return _clamp(slope / 2.0, 0.0, 1.0)


@dataclass(frozen=True, slots=True)
class VarianceRatio:
    """Lo-MacKinlay variance ratio with its homoskedastic z-statistic."""

    q: int
    vr: float
    z: float
    n_obs: int
    p_value: float


def variance_ratio(
    returns: Sequence[float] | np.ndarray, q: int = 4
) -> VarianceRatio | None:
    """Variance ratio ``VR(q) = Var(r_q) / (q * Var(r_1))``.

    ``VR ~ 1``  random walk; ``VR > 1`` positive serial correlation (trending);
    ``VR < 1`` negative serial correlation (mean reversion).

    The z-statistic uses the Lo-MacKinlay (1988) homoskedastic null variance
    ``2(2q-1)(q-1) / (3qT)``. It is intentionally conservative for heavy-tailed
    data -- it over-rejects rather than under-rejects, so a "significant" reading
    here is a strong result.
    """
    r = _clean(returns)
    if q < 2 or r.size < q + 2:
        return None
    t_obs = int(r.size)
    var_1 = float(np.var(r, ddof=1))
    if var_1 <= 0.0 or not math.isfinite(var_1):
        return None
    cum = np.cumsum(r)
    agg = cum[q - 1 :] - np.concatenate(([0.0], cum[: -(q - 1)]))[:-1]
    if agg.size < 2:
        return None
    var_q = float(np.var(agg, ddof=1)) / q
    if var_q <= 0.0 or not math.isfinite(var_q):
        return None
    vr = var_q / var_1
    null_var = 2.0 * (2 * q - 1) * (q - 1) / (3.0 * q * t_obs)
    if null_var <= 0.0:
        return None
    z = (vr - 1.0) / math.sqrt(null_var)
    p = min(1.0, math.erfc(abs(z) / math.sqrt(2.0)))
    return VarianceRatio(q=q, vr=vr, z=z, n_obs=t_obs, p_value=p)


def variance_ratio_z(returns: Sequence[float] | np.ndarray, q: int = 4) -> float | None:
    """Convenience wrapper returning just the VR z-statistic."""
    result = variance_ratio(returns, q=q)
    return None if result is None else result.z


def autocorrelation(returns: Sequence[float] | np.ndarray, lag: int = 1) -> float | None:
    """Sample autocorrelation of ``returns`` at ``lag`` (``None`` if degenerate)."""
    r = _clean(returns)
    if lag < 1 or r.size <= lag + 2:
        return None
    dev = r - r.mean()
    denom = float(np.dot(dev, dev))
    if denom <= 0.0 or not math.isfinite(denom):
        return None
    num = float(np.dot(dev[lag:], dev[:-lag]))
    ac = num / denom
    if not math.isfinite(ac):
        return None
    return _clamp(ac, -1.0, 1.0)


@dataclass(frozen=True, slots=True)
class RunsTest:
    """Wald-Wolfowitz runs test on a 0/1 outcome sequence."""

    n: int
    runs: int
    expected: float
    z: float
    p_value: float


def runs_test(outcomes: Sequence[float] | np.ndarray) -> RunsTest | None:
    """Wald-Wolfowitz runs test for the SIGN sequence of the outcomes.

    This is the direct test of the operator's "continuous downs" hypothesis: a
    random sequence alternates far more often than a trending one. ``z`` far
    below zero means FEWER runs than chance -> runs/clustering -> persistence.

    Returns ``None`` for a degenerate sequence (all wins or all losses), because
    the normal approximation is undefined there.
    """
    arr = _clean(outcomes)
    if arr.size < 10:
        return None
    signs = (arr > 0.5).astype(np.int8)
    n1 = int(signs.sum())
    n0 = int(signs.size - n1)
    if n1 == 0 or n0 == 0:
        return None
    n = int(signs.size)
    runs = int(1 + np.count_nonzero(np.diff(signs)))
    expected = 2.0 * n1 * n0 / n + 1.0
    var = (2.0 * n1 * n0 * (2.0 * n1 * n0 - n)) / (n * n * (n - 1))
    if var <= 0.0 or not math.isfinite(var):
        return None
    z = (runs - expected) / math.sqrt(var)
    p = min(1.0, math.erfc(abs(z) / math.sqrt(2.0)))
    return RunsTest(n=n, runs=runs, expected=expected, z=z, p_value=p)


def _fisher_exact_two_sided(a: int, b: int, c: int, d: int) -> float:
    """Exact two-sided Fisher test for a 2x2 table, computed in log-space.

    Rows are the PREVIOUS state (down / up), columns the NEXT state. The
    two-sided p-value is the sum of the probabilities of every table whose
    hypergeometric probability is <= the observed one (the "sum of
    probabilities" convention that ``scipy.stats.fisher_exact`` returns).
    ``math.lgamma`` keeps the factorials from overflowing at n in the thousands.
    """
    if min(a, b, c, d) < 0:
        return 1.0
    r1, r2 = a + b, c + d
    c1 = a + c
    n = r1 + r2
    if n == 0 or r1 == 0 or r2 == 0 or c1 == 0 or c1 == n:
        return 1.0

    def _lg(x: int) -> float:
        return math.lgamma(x + 1)

    def _log_prob(x: int) -> float:
        return (
            _lg(r1) + _lg(r2) + _lg(c1) + _lg(n - c1)
            - _lg(n) - _lg(x) - _lg(r1 - x) - _lg(c1 - x) - _lg(r2 - c1 + x)
        )

    obs = _log_prob(a)
    total = 0.0
    for x in range(max(0, c1 - r2), min(r1, c1) + 1):
        lp = _log_prob(x)
        if lp <= obs + 1e-12:
            total += math.exp(lp)
    return _clamp(total, 0.0, 1.0)


@dataclass(frozen=True, slots=True)
class MarkovPersistence:
    """Exact two-state Markov test of the "downs continue" hypothesis.

    ``p_down_given_down`` is the probability a window is DOWN given the previous
    window was DOWN. The correct null for a relative-strike contract is
    ``p_down_given_down == p_down_given_up`` (no state memory), NOT a marginal
    equal to 0.50. Testing the marginal against 0.50 has almost no power against
    state memory -- exactly the defect Section 1 documents.
    """

    p_down_given_down: float
    p_down_given_up: float
    edge: float
    odds_ratio: float
    fisher_p: float
    table: tuple[int, int, int, int]  # (DD, DU, UD, UU)
    n_down_states: int
    n_up_states: int

    @property
    def continuation(self) -> bool:
        """True when the DOWN state is more likely to persist than to flip."""
        return self.edge > 0.0


def binary_markov(
    returns: Sequence[float] | np.ndarray,
    *,
    down_threshold: float = 0.0,
) -> MarkovPersistence | None:
    """Transition-table test of P(down|down) vs P(down|up).

    ``down`` is ``return < down_threshold``; a flat window (== threshold) is
    excluded so a stale quote cannot manufacture a state. Returns ``None`` when
    the series is too short or a transition row is empty (the 2x2 is undefined).
    """
    arr = _clean(returns)
    # A flat window (exactly at the threshold) is NOT a state. Dropping it keeps a
    # stale quote from being counted as an "up" leg and inflating the U row.
    moved = arr[arr != down_threshold]
    if moved.size < 10:
        return None
    down = moved < down_threshold
    prev, nxt = down[:-1], down[1:]
    dd = int(np.count_nonzero(prev & nxt))
    du = int(np.count_nonzero(prev & ~nxt))
    ud = int(np.count_nonzero(~prev & nxt))
    uu = int(np.count_nonzero(~prev & ~nxt))
    if dd + du == 0 or ud + uu == 0:
        return None
    p_dd = dd / (dd + du)
    p_du = ud / (ud + uu)
    odds = (dd * uu) / (du * ud) if du * ud > 0 else float("inf")
    return MarkovPersistence(
        p_down_given_down=p_dd,
        p_down_given_up=p_du,
        edge=p_dd - p_du,
        odds_ratio=odds,
        fisher_p=_fisher_exact_two_sided(dd, du, ud, uu),
        table=(dd, du, ud, uu),
        n_down_states=dd + du,
        n_up_states=ud + uu,
    )


# --- Confidence intervals / exact tails ------------------------------------------
# Section 1 conflated two DIFFERENT questions and reported one number for both:
#   (i)  DEPENDENCE -- is P(D|D) different from P(D|U)?          -> 2x2 Fisher exact
#   (ii) ECONOMICS  -- does the traded win rate clear breakeven? -> one-sided tail
# The helpers below separate them and add interval estimates.


def wilson_interval(k: int, n: int, confidence: float = 0.95) -> tuple[float, float]:
    """Two-sided Wilson score interval for a binomial proportion."""
    if n <= 0:
        return (0.0, 1.0)
    z = NormalDist().inv_cdf(1.0 - (1.0 - confidence) / 2.0)
    phat = k / n
    denom = 1.0 + z * z / n
    centre = (phat + z * z / (2.0 * n)) / denom
    half = (z * math.sqrt(phat * (1.0 - phat) / n + z * z / (4.0 * n * n))) / denom
    return (_clamp(centre - half, 0.0, 1.0), _clamp(centre + half, 0.0, 1.0))


def wilson_lower_bound(k: int, n: int, confidence: float = 0.95) -> float:
    """One-sided Wilson lower bound at ``confidence``.

    An economic gate must compare THIS against breakeven, not the point estimate:
    a point estimate can clear breakeven purely on noise, a lower bound cannot.
    """
    if n <= 0:
        return 0.0
    z = NormalDist().inv_cdf(confidence)
    phat = k / n
    denom = 1.0 + z * z / n
    centre = (phat + z * z / (2.0 * n)) / denom
    half = (z * math.sqrt(phat * (1.0 - phat) / n + z * z / (4.0 * n * n))) / denom
    return _clamp(centre - half, 0.0, 1.0)


def binom_tail_p(k: int, n: int, p0: float) -> float:
    """Exact one-sided P(X >= k | n, p0) -- "is the win rate above p0?"."""
    if n <= 0 or not 0.0 <= p0 <= 1.0:
        return float("nan")
    if k <= 0:
        return 1.0
    if k > n:
        return 0.0
    log_p0 = math.log(p0) if p0 > 0.0 else float("-inf")
    log_q0 = math.log(1.0 - p0) if p0 < 1.0 else float("-inf")
    lg = math.lgamma
    total = 0.0
    for i in range(k, n + 1):
        lp = lg(n + 1) - lg(i + 1) - lg(n - i + 1) + i * log_p0 + (n - i) * log_q0
        if lp > -700.0:
            total += math.exp(lp)
    return _clamp(total, 0.0, 1.0)


def diff_proportions_ci(
    k1: int, n1: int, k2: int, n2: int, confidence: float = 0.95
) -> tuple[float, float]:
    """Wald interval for ``p1 - p2`` on independent samples."""
    if n1 <= 0 or n2 <= 0:
        return (float("nan"), float("nan"))
    p1, p2 = k1 / n1, k2 / n2
    se = math.sqrt(p1 * (1.0 - p1) / n1 + p2 * (1.0 - p2) / n2)
    z = NormalDist().inv_cdf(1.0 - (1.0 - confidence) / 2.0)
    return (_clamp(p1 - p2 - z * se, -1.0, 1.0), _clamp(p1 - p2 + z * se, -1.0, 1.0))


def holm_adjust(pvalues: Sequence[float]) -> tuple[float, ...]:
    """Holm-Bonferroni step-down adjustment, preserving the input order."""
    m = len(pvalues)
    if m == 0:
        return ()
    order = sorted(range(m), key=lambda i: pvalues[i])
    out = [1.0] * m
    running = 0.0
    for rank, idx in enumerate(order):
        running = max(running, min(1.0, pvalues[idx] * (m - rank)))
        out[idx] = running
    return tuple(out)


@dataclass(frozen=True, slots=True)
class MarkovReport:
    """The two separated questions, each with its own statistic.

    ``dependence_p`` answers "is there state memory?" (Fisher, P(D|D) vs P(D|U)).
    ``economics_p`` answers "does the win rate clear breakeven?" (one-sided tail).
    ``edge_ci`` is the 95% interval on P(D|D) - P(D|U), so the magnitude of the
    dependence the data CANNOT exclude is on the record rather than implied.
    """

    p_down_given_down: float
    p_down_given_up: float
    edge: float
    edge_ci: tuple[float, float]
    dependence_p: float
    win_rate: float
    win_rate_ci: tuple[float, float]
    win_rate_lb95: float
    breakeven: float
    economics_p: float
    n_win_opportunities: int
    unconditional_down: float
    unconditional_down_ci: tuple[float, float]
    continuation: bool


def markov_report(
    markov: MarkovPersistence,
    *,
    breakeven: float,
    confidence: float = 0.95,
) -> MarkovReport:
    """Build the separated dependence/economics report for a transition table."""
    dd, du, ud, uu = markov.table
    n_dd = dd + du  # windows that FOLLOWED a down window == tradeable "down" bets
    n_all = dd + du + ud + uu
    edge_lo, edge_hi = diff_proportions_ci(dd, n_dd, ud, ud + uu, confidence)
    return MarkovReport(
        p_down_given_down=markov.p_down_given_down,
        p_down_given_up=markov.p_down_given_up,
        edge=markov.edge,
        edge_ci=(edge_lo, edge_hi),
        dependence_p=markov.fisher_p,
        win_rate=markov.p_down_given_down,
        win_rate_ci=wilson_interval(dd, n_dd, confidence),
        win_rate_lb95=wilson_lower_bound(dd, n_dd, confidence),
        breakeven=breakeven,
        economics_p=binom_tail_p(dd, n_dd, breakeven),
        n_win_opportunities=n_dd,
        unconditional_down=(dd + ud) / n_all if n_all else float("nan"),
        unconditional_down_ci=wilson_interval(dd + ud, n_all, confidence),
        continuation=markov.continuation,
    )


@dataclass(frozen=True, slots=True)
class LeadLag:
    """Best cross-correlation lag between a leader and a follower series."""

    best_lag: int
    best_corr: float
    lags: tuple[int, ...]
    corrs: tuple[float, ...]


def lead_lag_corr(
    leader: Sequence[float] | np.ndarray,
    follower: Sequence[float] | np.ndarray,
    max_lag: int = 8,
) -> LeadLag | None:
    """Cross-correlation of ``leader`` against ``follower`` over ``[-max_lag, max_lag]``.

    A POSITIVE ``best_lag`` means the leader's value at ``t`` lines up with the
    follower at ``t + lag`` -- i.e. the leader LEADS the follower by ``lag``
    bars, which is the only shape that is tradeable. A negative best lag means
    the follower leads, and any "edge" built on it is look-ahead.

    Both series are aligned on their overlapping tail so a length mismatch cannot
    silently shift the correlation.
    """
    a = _clean(leader)
    b = _clean(follower)
    n = min(a.size, b.size)
    if n < max_lag + 10:
        return None
    a = a[-n:]
    b = b[-n:]
    if float(a.std()) <= 0.0 or float(b.std()) <= 0.0:
        return None
    lags: list[int] = []
    corrs: list[float] = []
    for lag in range(-max_lag, max_lag + 1):
        if lag >= 0:
            x = a[: n - lag] if lag else a
            y = b[lag:]
        else:
            x = a[-lag:]
            y = b[: n + lag]
        if x.size < 10:
            continue
        sx = float(x.std())
        sy = float(y.std())
        if sx <= 0.0 or sy <= 0.0:
            continue
        c = float(np.corrcoef(x, y)[0, 1])
        if not math.isfinite(c):
            continue
        lags.append(lag)
        corrs.append(_clamp(c, -1.0, 1.0))
    if not lags:
        return None
    best_idx = int(np.argmax(np.abs(np.asarray(corrs))))
    return LeadLag(
        best_lag=lags[best_idx],
        best_corr=corrs[best_idx],
        lags=tuple(lags),
        corrs=tuple(corrs),
    )


def binary_theta(
    *,
    moneyness: float,
    sigma: float,
    tau_hours: float,
    rate: float = 0.0,
    relative: bool = False,
) -> float:
    """Time decay of a binary/digital option's fair value, per HOUR.

    ``moneyness = ln(S/K)``. Under Black-Scholes a digital is ``N(d2)`` with
    ``d2 = (moneyness + (r - sigma^2/2) tau) / (sigma sqrt(tau))``, so

        theta = -dP/dtau = phi(d2) * [ (r - sigma^2/2)/(sigma sqrt(tau)) - d2/(2 tau) ]

    A RELATIVE (at-the-money) contract has ``moneyness == 0`` and, in the
    discrete exchange formulation, a fair value pinned at 0.50 for every tau --
    so its theta is ZERO. That is the crux of the audit: for ``KXGOLD15M`` the
    "continuous downs" CANNOT be theta, because there is no strike distance to
    decay toward. Only a FIXED-strike contract (``KXGOLDH``) has real theta.

    Returns 0.0 for degenerate inputs rather than raising or returning NaN.
    """
    if relative:
        # A relative (strike == previous close) contract is a pure sign bet: its
        # fair value is pinned at 0.50 for every tau, so it cannot decay.
        return 0.0
    if not math.isfinite(sigma) or sigma <= 0.0 or tau_hours <= 0.0:
        return 0.0
    if not math.isfinite(moneyness):
        return 0.0
    tau_years = tau_hours / (24.0 * 365.0)
    if tau_years <= 0.0:
        return 0.0
    sqrt_tau = math.sqrt(tau_years)
    d2 = (moneyness + (rate - 0.5 * sigma * sigma) * tau_years) / (sigma * sqrt_tau)
    phi = math.exp(-0.5 * d2 * d2) / math.sqrt(2.0 * math.pi)
    term = (rate - 0.5 * sigma * sigma) / (sigma * sqrt_tau) - d2 / (2.0 * tau_years)
    theta_per_year = -phi * term
    if not math.isfinite(theta_per_year):
        return 0.0
    return theta_per_year / (24.0 * 365.0)


def realized_sigma(
    returns: Sequence[float] | np.ndarray,
    *,
    bar_hours: float = 0.25,
) -> float:
    """Per-sqrt-hour realised vol (the Bachelier ``sigma``) from bar returns.

    ``bar_hours`` is the wall-clock length of one observation, so a 15-minute bar
    is ``0.25``. The result is in PRICE units per sqrt(hour), which is the unit
    the Bachelier z-score needs: ``z = (S - K) / (sigma * sqrt(tau_hours))``.
    """
    r = _clean(returns)
    if r.size < 2 or bar_hours <= 0.0:
        return 0.0
    sd = float(r.std(ddof=1))
    return sd / math.sqrt(bar_hours) if math.isfinite(sd) else 0.0


def bachelier_z(
    *,
    spot: float,
    strike: float,
    sigma: float,
    tau_hours: float,
) -> float:
    """Driftless Bachelier standardised distance ``z = (S - K)/(sigma*sqrt(tau))``."""
    if not math.isfinite(sigma) or sigma <= 0.0 or tau_hours <= 0.0:
        return 0.0
    denom = sigma * math.sqrt(tau_hours)
    if denom <= 0.0:
        return 0.0
    return (float(spot) - float(strike)) / denom


def bachelier_digital(
    *,
    spot: float,
    strike: float,
    sigma: float,
    tau_hours: float,
) -> float:
    """Driftless Bachelier digital price, ``P(S_T >= K) = Phi(z)``.

    This is the FAIR VALUE of a $1 cash-or-nothing call with NO drift. It is NOT
    a theta model: at the money (``spot == strike``, ``z == 0``) it is exactly
    ``0.50`` for EVERY ``tau``, which is precisely why the relative-strike
    ``KXGOLD15M`` contract carries no decay. Time only enters through how ``z``
    scales as ``tau`` shrinks.
    """
    z = bachelier_z(spot=spot, strike=strike, sigma=sigma, tau_hours=tau_hours)
    return 0.5 * math.erfc(-z / math.sqrt(2.0))


@dataclass(frozen=True, slots=True)
class BachelierPoint:
    """Digital fair value at one elapsed-time fraction of the window."""

    minutes_elapsed: float
    tau_hours: float
    z: float
    fair_value: float


def bachelier_profile(
    *,
    spot: float,
    strike: float,
    sigma: float,
    tau_hours: float,
    minutes: Sequence[float] | None = None,
) -> tuple[BachelierPoint, ...]:
    """Fair value vs minutes elapsed for a fixed spot/strike distance.

    ``spot`` and ``strike`` are held fixed while ``tau`` shrinks, so a
    non-at-the-money digital converges toward 0/1 (its ``z`` grows). The
    ``spot == strike`` entry is flat at 0.50 at every elapsed time.
    """
    grid = tuple(minutes) if minutes is not None else (0.0, 5.0, 10.0, 12.5, 15.0)
    out: list[BachelierPoint] = []
    for m in grid:
        tau = max(tau_hours - float(m) / 60.0, 1e-9)
        out.append(
            BachelierPoint(
                minutes_elapsed=float(m),
                tau_hours=tau,
                z=bachelier_z(spot=spot, strike=strike, sigma=sigma, tau_hours=tau),
                fair_value=bachelier_digital(spot=spot, strike=strike, sigma=sigma, tau_hours=tau),
            )
        )
    return tuple(out)



def _ceil_to(value: float, step: float) -> float:
    """Ceil ``value`` to the next multiple of ``step`` (floating-point safe)."""
    if step <= 0.0:
        return value
    return math.ceil(round(value / step, 9)) * step


def _floor_to(value: float, step: float) -> float:
    """Floor ``value`` to the previous multiple of ``step`` (floating-point safe)."""
    if step <= 0.0:
        return value
    return math.floor(round(value / step, 9)) * step


def kalshi_fee_exact(
    price: float,
    contracts: float = 1.0,
    precision: float = FCM_MEMBER_PRECISION,
) -> float:
    """Kalshi's DOCUMENTED net fee for a single fill, in dollars.

    From ``docs.kalshi.com/getting_started/fee_rounding``::

        model_fee = 0.07 * p * (1 - p) * contracts
        trade_fee = ceil_6dp(model_fee)
        revenue   = -price * contracts            # a buyer pays out
        aligned   = floor_precision(revenue - trade_fee)
        rounding  = (revenue - trade_fee) - aligned
        net_fee   = trade_fee + rounding - rebate        # rebate is per-ORDER

    For a single isolated fill there is no accumulated rebate yet, so the net fee
    is ``trade_fee + rounding``. Verified against the doc's worked example:
    ``p=0.055`` -> trade fee 0.003639, rounding 0.001361, net 0.005.
    """
    p = _clamp(price, 0.0, 1.0)
    c = max(0.0, float(contracts))
    if c == 0.0:
        return 0.0
    model_fee = KALSHI_FEE_RATE * p * (1.0 - p) * c
    trade_fee = _ceil_to(model_fee, 1e-6)
    revenue = -p * c
    net = revenue - trade_fee
    aligned = _floor_to(net, precision)
    rounding = net - aligned
    total = trade_fee + rounding
    return 0.0 if total < 0.0 else round(total, 6)


def kalshi_fee_legacy(price: float, contracts: float = 1.0) -> float:
    """The repo's existing fee model (``backtest/fee_models.kalshi_taker_fee``).

    Kept here ONLY so the Gold audit can quantify the divergence: the legacy
    model ceils to the next CENT, which for a sub-10c contract can be 2x the
    documented fee. Every other lane in this repo uses this model, so it is a
    regression baseline, not dead code.
    """
    raw = KALSHI_FEE_RATE * max(0.0, float(contracts)) * _clamp(price, 0.0, 1.0) * (
        1.0 - _clamp(price, 0.0, 1.0)
    ) * 100.0
    return math.ceil(round(raw, 9)) / 100.0


def net_ev(
    *,
    win_prob: float,
    entry_price: float,
    contracts: float = 1.0,
    is_maker: bool = False,
    precision: float = FCM_MEMBER_PRECISION,
    slippage_ticks: float = 1.0,
    exact_fee: bool = True,
) -> float:
    """Net expected value PER CONTRACT, in dollars, after fees and slippage.

    A binary pays $1 on a win and $0 on a loss, so gross EV per contract is
    ``win_prob - entry_price``. We then charge

      * the exchange fee (maker pays nothing; taker pays the 0.07 curve), and
      * ``slippage_ticks`` of adverse price movement, charged in the tick size
        that ACTUALLY applies at ``entry_price`` (0.001 in the Gold tails).

    Returns dollars per contract (positive == tradeable edge).
    """
    p = _clamp(win_prob, 0.0, 1.0)
    price = _clamp(entry_price, 0.0, 1.0)
    c = max(0.0, float(contracts))
    if c == 0.0:
        return 0.0
    tick = gold_tick_for(price)
    slip = max(0.0, float(slippage_ticks)) * tick
    fee_total = 0.0 if is_maker else (
        kalshi_fee_exact(price, c, precision) if exact_fee else kalshi_fee_legacy(price, c)
    )
    gross = (p - price) * c
    return round((gross - fee_total) / c - slip, 6)


@dataclass(frozen=True, slots=True)
class ThetaDecomposition:
    """Empirical separation of binary theta from underlying serial correlation."""

    theta_per_hour: float
    drift_per_hour: float
    autocorr_1: float | None
    hurst: float | None
    vr: VarianceRatio | None
    runs: RunsTest | None
    n_obs: int
    theta_share: float
    serial_share: float
    decomposition_note: str


def decompose_theta_vs_serial(
    returns: Sequence[float] | np.ndarray,
    *,
    sigma: float | None = None,
    tau_hours: float = 0.25,
    moneyness: float = 0.0,
    q: int = 4,
) -> ThetaDecomposition:
    """Split an observed return series into a theta component and a serial component.

    ``drift_per_hour`` is the empirical mean return, annualised to one hour. The
    ``theta_per_hour`` is the *theoretical* time decay of the digital's fair
    value at the given moneyness. For a RELATIVE (moneyness == 0) contract theta
    is exactly 0, which means any observed drift must be attributed to the
    underlying, not to decay.

    ``theta_share`` / ``serial_share`` are the relative magnitudes of the two
    components (``|theta|`` and ``|autocorr|`` respectively). They are a
    *reporting aid*, not a hypothesis test -- the hypothesis test is the VR z and
    the runs-test p-value.
    """
    r = _clean(returns)
    n = int(r.size)
    vol = float(sigma) if (sigma is not None and math.isfinite(sigma) and sigma > 0) else (
        float(r.std(ddof=1)) if n > 1 else 0.0
    )
    drift_per_hour = float(r.mean()) if n else 0.0
    theta = binary_theta(
        moneyness=moneyness,
        sigma=vol,
        tau_hours=tau_hours,
        relative=(moneyness == 0.0),
    )
    ac1 = autocorrelation(r, 1)
    h = hurst_exponent(r)
    vr = variance_ratio(r, q=q)
    runs = runs_test(r)
    theta_mag = abs(theta)
    serial_mag = abs(ac1) if ac1 is not None else 0.0
    total = theta_mag + serial_mag
    if total <= 0.0:
        theta_share = 0.0
        serial_share = 0.0
    else:
        theta_share = theta_mag / total
        serial_share = serial_mag / total
    if moneyness == 0.0:
        note = (
            "RELATIVE (at-the-money) contract: theoretical theta is exactly 0, so "
            "any 'continuous downs' is underlying drift/serial correlation, not decay."
        )
    else:
        note = (
            "FIXED-strike digital: theta is non-zero and must be netted out before "
            "attributing any drift to an exploitable underlying signal."
        )
    return ThetaDecomposition(
        theta_per_hour=theta,
        drift_per_hour=drift_per_hour,
        autocorr_1=ac1,
        hurst=h,
        vr=vr,
        runs=runs,
        n_obs=n,
        theta_share=theta_share,
        serial_share=serial_share,
        decomposition_note=note,
    )


@dataclass(frozen=True, slots=True)
class KillCriteria:
    """The abort lines. Any single breach means: do NOT deploy capital.

    ``min_vr_z`` is the STRUCTURE requirement (the edge must be statistically
    real), NOT a cap. ``max_hurst``/``min_hurst`` are conservative regime
    guardrails: outside them the AR(1) sizing model does not describe the market.
    """

    min_observations: int = KILL_MIN_OBSERVATIONS
    min_hurst: float = KILL_MIN_HURST
    max_hurst: float = KILL_MAX_HURST
    min_vr_z: float = KILL_MIN_VR_Z
    min_net_ev_cents: float = KILL_MIN_NET_EV_CENTS
    max_fee_drag_pct: float = KILL_MAX_FEE_DRAG_PCT
    max_settlement_delay_hours: float = KILL_MAX_SETTLEMENT_DELAY_HOURS
    min_runs_p: float = KILL_MIN_RUNS_P
    # Two-state Markov gate -- the BINARY analogue of ``min_vr_z``. It tests
    # P(down|down) vs P(down|up) directly instead of a marginal against 0.50.
    # ``markov_alpha`` is only a significance level; the ECONOMIC cutoff is
    # derived per-call from the breakeven identity and is never hard-coded here.
    markov_alpha: float = MARKOV_ALPHA
    # One-sided confidence level for the ECONOMIC gate's lower bound. The gate
    # compares this bound against breakeven, so a noisy point estimate cannot
    # authorise capital.
    markov_confidence: float = 0.95


@dataclass(frozen=True, slots=True)
class GoldEdgeVerdict:
    """The audited conclusion for one series."""

    series: str
    deployable: bool
    breaches: tuple[str, ...]
    net_ev_per_contract: float
    fee_drag_per_contract: float
    fee_drag_pct: float
    gross_edge_per_contract: float
    theta: ThetaDecomposition | None
    lead_lag: LeadLag | None
    markov: MarkovPersistence | None
    summary: str
    markov_report: MarkovReport | None = None
    gate_p_raw: tuple[tuple[str, float], ...] = ()
    gate_p_adjusted: tuple[tuple[str, float], ...] = ()

    @property
    def reason(self) -> str:
        return "PASS" if self.deployable else "; ".join(self.breaches)


def evaluate_gold_edge(
    *,
    series: str,
    returns: Sequence[float] | np.ndarray,
    win_prob: float,
    entry_price: float,
    settlement_delay_hours: float,
    contracts: float = 1.0,
    is_maker: bool = False,
    precision: float = FCM_MEMBER_PRECISION,
    slippage_ticks: float = 1.0,
    moneyness: float = 0.0,
    tau_hours: float = 0.25,
    q: int = 4,
    lead_lag: LeadLag | None = None,
    criteria: KillCriteria | None = None,
) -> GoldEdgeVerdict:
    """Run every kill criterion against one Gold series and return the verdict.

    This is the single gate the operator reads before capital moves. It never
    raises on bad input: a degenerate series yields ``deployable=False`` with an
    explicit breach reason, so a silent NaN can never authorise a trade.
    """
    crit = criteria or KillCriteria()
    theta = decompose_theta_vs_serial(
        returns, tau_hours=tau_hours, moneyness=moneyness, q=q
    )
    markov = binary_markov(returns)
    fee = 0.0 if is_maker else kalshi_fee_exact(entry_price, contracts, precision)
    fee_per_contract = fee / max(contracts, 1e-12)
    gross_edge = float(win_prob) - float(entry_price)
    net = net_ev(
        win_prob=win_prob,
        entry_price=entry_price,
        contracts=contracts,
        is_maker=is_maker,
        precision=precision,
        slippage_ticks=slippage_ticks,
    )
    slip = slippage_ticks * gold_tick_for(entry_price)
    drag_per_contract = fee_per_contract + slip
    drag_pct = (
        (drag_per_contract / gross_edge * 100.0)
        if gross_edge > 0.0
        else float("inf")
    )
    # Breakeven is ONE number shared by the Markov economics gate: a $1 contract
    # pays one dollar, so $1 of cost == one probability point of required edge.
    breakeven = entry_price + fee_per_contract + slip
    report = (
        markov_report(markov, breakeven=breakeven, confidence=crit.markov_confidence)
        if markov is not None
        else None
    )

    breaches: list[str] = []
    # Holm-Bonferroni across every gate tried. Raw p-values are reported AND the
    # adjusted ones drive the breaches, so a lane cannot pass by quoting the best
    # of several correlated tests.
    gate_p: dict[str, float] = {}
    if theta.vr is not None and math.isfinite(theta.vr.z):
        gate_p["vr_robust"] = math.erfc(abs(theta.vr.z) / math.sqrt(2.0))
    if theta.runs is not None and math.isfinite(theta.runs.p_value):
        gate_p["runs"] = theta.runs.p_value
    if report is not None:
        gate_p["markov_dependence"] = report.dependence_p
        gate_p["markov_economics"] = report.economics_p
    adj = dict(zip(gate_p.keys(), holm_adjust(tuple(gate_p.values())), strict=False))
    # --- 1. DATA SUFFICIENCY ---------------------------------------------------
    if theta.n_obs < crit.min_observations:
        breaches.append(
            f"insufficient_observations:{theta.n_obs}<{crit.min_observations}"
        )
    if theta.hurst is None:
        breaches.append("hurst_uncomputable")
    # --- 2. STRUCTURE MUST EXIST AND POINT THE RIGHT WAY -----------------------
    # The hypothesis is "downs continue". That requires the variance ratio to be
    # BOTH significant AND positive. An insignificant VR means the pattern is
    # noise; a negative VR means the truth is mean reversion (bounces), which is
    # the opposite trade and must not be silently deployed as a continuation bet.
    if theta.vr is None:
        breaches.append("variance_ratio_uncomputable")
    else:
        if abs(theta.vr.z) < crit.min_vr_z:
            breaches.append(
                f"no_serial_correlation:z={theta.vr.z:+.2f}<{crit.min_vr_z:.2f}"
            )
        elif theta.vr.z < 0.0:
            breaches.append(
                f"serial_correlation_wrong_sign:z={theta.vr.z:+.2f}"
                " (mean reversion, not continuation)"
            )
    # The runs test only kills in the ANTI-persistent direction: significantly
    # MORE runs than chance means alternation, which invalidates "downs continue".
    if theta.runs is not None and theta.runs.p_value < crit.min_runs_p and theta.runs.z > 0:
        breaches.append(
            f"runs_test_anti_persistent:p={theta.runs.p_value:.4f}<{crit.min_runs_p:.2f}"
        )
    # --- 2b. MARKOV STATE MEMORY (the BINARY analogue of the VR gate) ----------
    # Two SEPARATE questions, reported separately (Section 1 conflated them):
    #   (i)  DEPENDENCE: is P(D|D) != P(D|U)?   -> Fisher exact, report.dependence_p
    #   (ii) ECONOMICS:  does the win rate clear breakeven? -> one-sided tail,
    #        report.economics_p, AND a one-sided LOWER BOUND compared to breakeven.
    if markov is None or report is None:
        breaches.append("markov_uncomputable")
    else:
        if adj["markov_dependence"] >= crit.markov_alpha:
            breaches.append(
                f"markov_dependence_insignificant:p={report.dependence_p:.4f}"
                f" (holm {adj['markov_dependence']:.3f})>={crit.markov_alpha:.2f}"
            )
        elif not report.continuation:
            breaches.append(
                f"markov_no_continuation:edge={report.edge:+.4f}"
                f" ci95=[{report.edge_ci[0]:+.4f},{report.edge_ci[1]:+.4f}]"
            )
        # ECONOMIC gate on the ONE-SIDED LOWER BOUND, never the point estimate.
        if adj["markov_economics"] >= crit.markov_alpha or report.win_rate_lb95 <= report.breakeven:
            breaches.append(
                f"markov_below_breakeven:lb95={report.win_rate_lb95:.4f}"
                f"<={report.breakeven:.4f}"
                f" (point={report.win_rate:.4f},"
                f" ci95=[{report.win_rate_ci[0]:.4f},{report.win_rate_ci[1]:.4f}],"
                f" n={report.n_win_opportunities},"
                f" holm_p={adj['markov_economics']:.3f})"
            )
    # --- 3. REGIME WE MODELLED --------------------------------------------------
    if theta.hurst is not None and theta.hurst > crit.max_hurst:
        breaches.append(f"hurst_too_trending:{theta.hurst:.3f}>{crit.max_hurst:.2f}")
    if theta.hurst is not None and theta.hurst < crit.min_hurst:
        breaches.append(f"hurst_too_mean_reverting:{theta.hurst:.3f}<{crit.min_hurst:.2f}")
    # --- 4. ECONOMICS AFTER EXACT FEES + SLIPPAGE ------------------------------
    if net * 100.0 < crit.min_net_ev_cents:
        breaches.append(f"net_ev_below_floor:{net * 100.0:.2f}c<{crit.min_net_ev_cents:.2f}c")
    if drag_pct > crit.max_fee_drag_pct:
        breaches.append(f"fee_drag_too_high:{drag_pct:.1f}%>{crit.max_fee_drag_pct:.1f}%")
    if settlement_delay_hours > crit.max_settlement_delay_hours:
        breaches.append(
            f"settlement_delay_too_long:{settlement_delay_hours:.0f}h"
            f">{crit.max_settlement_delay_hours:.0f}h"
        )

    deployable = not breaches
    if deployable:
        vr_z = theta.vr.z if theta.vr is not None else float("nan")
        markov_p = markov.p_down_given_down if markov is not None else float("nan")
        summary = (
            f"{series}: PASS -- net EV {net * 100.0:+.2f}c/contract, "
            f"H={theta.hurst:.3f}, VR z={vr_z:+.2f}, "
            f"P(D|D)={markov_p:.4f}, drag {drag_pct:.1f}%"
        )
    else:
        summary = f"{series}: ABORT -- {len(breaches)} breach(es): " + ", ".join(breaches)
    return GoldEdgeVerdict(
        series=series,
        deployable=deployable,
        breaches=tuple(breaches),
        net_ev_per_contract=round(net, 6),
        fee_drag_per_contract=round(drag_per_contract, 6),
        fee_drag_pct=round(drag_pct, 2) if math.isfinite(drag_pct) else float("inf"),
        gross_edge_per_contract=round(gross_edge, 6),
        theta=theta,
        lead_lag=lead_lag,
        markov=markov,
        summary=summary,
        markov_report=report,
        gate_p_raw=tuple(gate_p.items()),
        gate_p_adjusted=tuple(adj.items()),
    )
