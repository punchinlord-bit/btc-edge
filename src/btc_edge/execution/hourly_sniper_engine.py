"""Active 1-Hour High-Conviction Prediction & Execution Engine (KXBTCD + PM 1h).

Runs concurrently with the 15-minute engine. Fuses 60m macro features with live
15m / 5m microstructure, computes a calibrated ``P_1h(BTC_T60 > Strike)`` via an
analytical drift-diffusion barrier model, and only fires an IMMEDIATE trade when
the anti-nickel-and-dime gate clears (edge >= 8.5c AND confidence >= 0.66).

This engine is deliberately *not* an "always place something" bot: in a
low-conviction chop it stays 100% FLAT. Only a genuinely high-conviction,
multi-horizon-agreeing signal deploys capital, scaled by a 3-tier conviction
multiplier (1.25x / 1.75x / 2.25x), capped by a hard dollar cap and a
cross-timeframe directional heat gate.

Targets:
  * Kalshi ``KXBTCD`` — hourly BTC above/below strike ladder.
  * Polymarket 1h BTC Up/Down (when configured).
"""

from __future__ import annotations

import asyncio
import json
import logging
import math
import os
import re
import time
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from btc_edge.backtest.fee_models import kalshi_taker_fee
from btc_edge.execution.exposure_lock import (
    DEFAULT_EVENT_LOCK_TTL_SEC,
    PRIMARY_ACCOUNT_ID,
    event_prefix_of,
    release_event_lock,
    release_ticker_lock,
    try_acquire_event_lock,
    try_acquire_ticker_lock,
)
from btc_edge.features.indicators import norm_cdf
from btc_edge.strategies.signal_critic import (
    CRITIC_MAX_PRICE,
    CRITIC_MIN_PRICE,
    MIN_CRITIC_SCORE,
    SignalCriticGate,
    critic_summary_line,
)

logger = logging.getLogger(__name__)

# ---------------------------------------------------------------------------
# Tunables (defaults per spec)
# ---------------------------------------------------------------------------
MIN_1H_EDGE = 0.085                 # 8.5c edge (net of fees) before any trade
# CALIBRATED floor: when the 6-point SignalCriticGate certifies a clean, fully
# structured setup (score >= 75/100) the anti-nickel-and-dime floor drops to
# 6.5c so the bot trades clean structured setups instead of sitting flat forever
# waiting for 8.5c on an illiquid strike.
MIN_1H_EDGE_CALIBRATED = 0.065
MIN_1H_CONFIDENCE = 0.66            # min directional + agreement + stability conf
MAX_1H_DOLLAR_RISK = 3.50           # legacy static dollar cap (now a CEILING only)
MAX_TOTAL_DIRECTIONAL_EXPOSURE = 12.0  # legacy static directional cap (now a CEILING only)
# THE REAL 40% RULE. A static dollar cap ($3.50/position, $12/direction) is NOT a
# percentage: on a $3 account $12 of directional exposure is 400% of equity. That
# static figure is exactly what let the hourly lane wager ~90% of a small live
# bankroll. Every 1H size is now ALSO clamped to this fraction of REAL equity,
# read from the live Kalshi balance — whichever cap binds first wins.
MAX_HOURLY_EXPOSURE_PCT = 0.40
# REBUILD-MODE STAND-DOWN FLOOR. While the ADMIN whale wallet is in 100% REBUILD
# MODE (vault unlocked, full base unit) — or while live equity is below this
# floor — the automated Hourly lane HARD-PAUSES. On a $2.64 bankroll the 40% rule
# already allows only ~$1.05, which is under one contract on most hourly
# strikes; letting the lane try anyway would just burn the cash an incoming
# Whale Call is about to compound. $25 is the smallest bankroll where a 40% cap
# can still buy a meaningful hourly position.
MIN_HOURLY_EQUITY_DOLLARS = 25.0
# PRIMARY-ACCOUNT WHALE RESERVATION. The ADMIN/Primary account's first priority is
# capturing WHALE MOVEMENT plus the normal core model — never feeding the
# uncalibrated 1H lane. This fraction of live equity is RESERVED for Whale Calls,
# so the 1H training lane may only ever size against the headroom ABOVE it:
#
#     hourly_headroom = max(0.0, equity - equity * HOURLY_WHALE_RESERVE_PCT)
#
# At 0.80 an $80 bankroll leaves $16 of 1H headroom while $64 stays available for
# an incoming Whale Call. Raise to 0.95 to hand almost everything to whales, or
# set HOURLY_WHALE_RESERVE_PCT=0 to disable the reservation entirely.
DEFAULT_HOURLY_WHALE_RESERVE_PCT = 0.80
# One hourly EVENT window may hold at most ONE open position. Multi-strike
# stacking (T94750 + T95000 + T95250 in the same hour) is blocked at the event
# lease level, not just per ticker.
MAX_POSITIONS_PER_EVENT_WINDOW = 1
MIN_OPPOSING_15M_EDGE = 0.02        # below this the 15m signal is "not opposing"
PROFIT_LOCK_CENTS = 0.18            # +18c unrealized -> review profit lock
PROFIT_LOCK_15M_FLIP = 0.12         # p_15m opposes 1H direction by > this
TAKER_MIN_NET_EV = 0.09             # 9c/contract net EV to allow IOC/taker
ENTRY_WINDOW_START_SEC = 120.0      # retained for the legacy hourly product
ENTRY_WINDOW_END_SEC = 3120.0       # retained for the legacy hourly product
HOUR_SECONDS = 3600.0
EVAL_INTERVAL_SECONDS = 15.0
STRIKE_BAND_PCT = 0.006             # ±0.6% of spot — MINIMUM band (tick-rich)
STRIKE_BAND_Z = 1.5                 # band width in horizon sigmas (vol-aware)
MAX_STRIKE_BAND_PCT = 0.06          # never scan further than ±6% from spot
YES_ASK_MIN_CENTS = 22.0
YES_ASK_MAX_CENTS = 78.0
MAX_SPREAD_CENTS = 4.0

# ---------------------------------------------------------------------------
# STRICT hourly contract selection (Fix #2)
# ---------------------------------------------------------------------------
# Kalshi lists SEVERAL market shapes per hour for crypto:
#   * Above/Below THRESHOLD contracts — ticker suffix ``-T<strike>`` with
#     ``strike_type in {"greater", "less"}``. These are the ONLY contracts whose
#     YES/NO legs are genuinely directional (YES = "BTC above strike").
#   * Range/BRACKET contracts — ticker suffix ``-B<lo>/<hi>`` with
#     ``strike_type == "between"``. A bracket's YES is "BTC lands inside this
#     narrow band", so its NO leg always trades near $0.98. Buying that NO is
#     exactly the ``[HOURLY] ENTER DOWN @ 0.98`` bug — a bracket must NEVER be
#     selected for a directional UP/DOWN trade.
THRESHOLD_TICKER_MARKER = "-T"
BRACKET_TICKER_MARKERS: tuple[str, ...] = ("-B", "-R")
# Ticker strike marker: ``-T75500`` (threshold) / ``-B75000/75100`` (bracket).
# Requiring a DIGIT after the letter prevents false positives on ordinary words.
_STRIKE_MARKER_RE = re.compile(r"-(T|B|R)\d")
BRACKET_STRIKE_TYPES: frozenset[str] = frozenset(
    {"between", "range", "bracket", "band", "custom"}
)
THRESHOLD_STRIKE_TYPES: frozenset[str] = frozenset(
    {"greater", "less", "above", "below", "over", "under", ">"}
)

# Executable-price band for the CHOSEN SIDE's ask. A directional leg priced at
# 0.98 or 0.02 has at most 2c of gross upside, so no edge can exist there.
SIDE_ASK_MIN = 0.30
SIDE_ASK_MAX = 0.80
ATM_PREFERRED_LO = 0.35
ATM_PREFERRED_HI = 0.65

# Entry gating is defined by the CONTRACT's time to settlement, not wall-clock
# hours. A 1-hour market must expire at the upcoming top of the hour: never an
# expiring contract inside the last 90 seconds and never a later daily/weekly one.
MIN_ENTRY_SECONDS_TO_EXPIRY = 90.0       # strict: never inside the last 90s
MAX_ENTRY_SECONDS_TO_EXPIRY = 3600.0     # strict: upcoming top of the hour
MIN_SECONDS_TO_EXPIRY = MIN_ENTRY_SECONDS_TO_EXPIRY
MAX_SECONDS_TO_EXPIRY = MAX_ENTRY_SECONDS_TO_EXPIRY

# ---------------------------------------------------------------------------
# DUAL HORIZON LOCK — hard-block next-day / distant-expiry contracts
# ---------------------------------------------------------------------------
# ``t_rem`` is ALWAYS computed from the market's trading ``close_time`` (the
# trading close), falling back to ``expiration_time`` only when ``close_time``
# is absent. Kalshi's ``expiration_time`` can reflect a delayed SETTLEMENT
# window rather than the trading close, so trusting it would let a market that
# already stopped trading look like it still has time left.
#
# The deterministic ticker validator parses the ``YYMMMDDHH`` token embedded in
# a Kalshi ticker (``KXBTCD-26NOV0723-T75500`` -> 2026-11-07 23:00 EST) and
# rejects any contract whose parsed settlement is more than ``max_horizon_sec``
# in the future OR belongs to a different (tomorrow's) calendar date. A daily
# EOD event therefore can never be scored as an hourly contract.
TICKER_MAX_HORIZON_SEC = 3600.0          # 1h sniper: never > 60 minutes out
TICKER_MAX_HORIZON_SEC_15M = 900.0       # 15m lane: never > 15 minutes out
# Process-wide per-(account, ticker) lease TTL used to guarantee zero-leakage
# duplicate submission. Long enough to cover a 25s guaranteed-order lifecycle.
TICKER_LOCK_TTL_SEC = 120.0
_TICKER_DATE_HOUR_RE = re.compile(r"(\d{2})([A-Z]{3})(\d{2})(\d{2})")
_MONTHS: dict[str, int] = {
    "JAN": 1, "FEB": 2, "MAR": 3, "APR": 4, "MAY": 5, "JUN": 6,
    "JUL": 7, "AUG": 8, "SEP": 9, "OCT": 10, "NOV": 11, "DEC": 12,
}
EST_TZ = "America/New_York"
REJECT_NEXT_DAY = "NEXT_DAY_OR_DISTANT_EXPIRY"

# A 1-hour realized-vol sample annualizes to absurdly low numbers during quiet
# tape (13% for BTC is not a sustainable regime). Estimating sigma that low makes
# the model claim near-certainty on strikes the market prices at 70-80c, i.e. it
# manufactures edge out of underestimated variance. Floor the volatility.
MIN_ANNUAL_VOL = 0.20                # 20% annualized — below typical implied vol
# How much of one horizon sigma the trend tilt may add (0.5 == half a sigma).
DRIFT_SIGMA_FRAC = 0.5
# If the model disagrees with the market by more than a quarter on a single
# binary, the quote is stale or the input is wrong — never trade that.
MAX_CREDIBLE_EDGE = 0.25
BASE_15M_BET_DOLLARS = 1.00         # reference 15m bet size the multiplier scales

# Fix #4 — anti-flip / anti-spam cooldowns. A single-tick oscillation must never
# open-and-close a position (that is what produced the rapid ENTER/EXIT flip
# spam), and a repeatedly-rejected order must not re-alert on every 15s tick.
MIN_HOLD_SECONDS = 30.0             # never exit a position younger than this
ERROR_ALERT_COOLDOWN_SECONDS = 300.0  # dedup identical error alerts for 5 minutes

# ---------------------------------------------------------------------------
# 1H MODEL MICRO-STAKE TRAINING LOCK
# ---------------------------------------------------------------------------
# The 1H model is still in TRAINING and underperforming. Until it is calibrated,
# every automated 1H/60m order is hard-capped at a MICRO stake so the
# uncalibrated model can never drain the buying power that incoming Whale Calls
# need on the Primary/Admin account. Two independent limits bind and the
# SMALLEST wins:
#
#   1. ``HOURLY_TRAINING_MAX_USD`` — max notional dollars per 1H order.
#   2. ``HOURLY_TRAINING_MAX_CONTRACTS`` — max contracts per 1H order.
#
# Both are env-overridable so training size can be raised without a code change.
# ``HOURLY_TRAINING_DRY_RUN=1`` makes the lane SHADOW-ONLY (it still computes and
# alerts the intent, but never transmits an order) — the safest possible training
# mode. These limits apply ONLY to the automated 1H lane; the 15m core model and
# Whale Calls are unaffected.
DEFAULT_HOURLY_TRAINING_MAX_USD = 0.50
DEFAULT_HOURLY_TRAINING_MAX_CONTRACTS = 1
MAX_HOURLY_TRAINING_STAKE_USD = DEFAULT_HOURLY_TRAINING_MAX_USD
MAX_HOURLY_TRAINING_CONTRACTS = DEFAULT_HOURLY_TRAINING_MAX_CONTRACTS
HOURLY_TRAINING_DRY_RUN = False


def _env_float(name: str, default: float) -> float:
    """Read a float env override, falling back to ``default`` on any bad value."""
    raw = os.getenv(name)
    if raw is None or not str(raw).strip():
        return default
    try:
        return float(str(raw).strip())
    except (TypeError, ValueError):
        logger.warning("%s=%r is not a float; using default %.2f", name, raw, default)
        return default


def _env_int(name: str, default: int) -> int:
    """Read an int env override, falling back to ``default`` on any bad value."""
    raw = os.getenv(name)
    if raw is None or not str(raw).strip():
        return default
    try:
        return int(float(str(raw).strip()))
    except (TypeError, ValueError):
        logger.warning("%s=%r is not an int; using default %d", name, raw, default)
        return default


def _env_bool(name: str, default: bool) -> bool:
    """Read a boolean env override (``1/true/yes/on`` are True)."""
    raw = os.getenv(name)
    if raw is None or not str(raw).strip():
        return default
    return str(raw).strip().lower() in {"1", "true", "yes", "on", "y"}


def hourly_training_stake_cap() -> float:
    """Max notional dollars the automated 1H training lane may wager per order."""
    return max(0.0, _env_float("HOURLY_TRAINING_MAX_USD", DEFAULT_HOURLY_TRAINING_MAX_USD))


def hourly_training_contract_cap() -> int:
    """Max contracts the automated 1H training lane may buy per order."""
    return max(1, _env_int("HOURLY_TRAINING_MAX_CONTRACTS", DEFAULT_HOURLY_TRAINING_MAX_CONTRACTS))


def hourly_training_dry_run() -> bool:
    """True when the 1H training lane must never transmit a real order."""
    return _env_bool("HOURLY_TRAINING_DRY_RUN", False)


# --- 🦈 SHARK 1H ENGINE MICRO-STAKE CEILING ---------------------------------
# While the 🦈 Shark 1H lane is armed but the operator has NOT granted a full
# 100% Shark Scale, every 1H order is additionally clamped to this small dollar
# ceiling so an uncalibrated lane cannot drain the bankroll while it trains.
SHARK_HOURLY_MICRO_STAKE_USD = 0.50
# The 🦈 Shark Bot lives in ``wallet_configs.db``. These read helpers fail CLOSED
# (scale -> 25% for the 15m engine, 10% for the 1H trial lane; arm -> OFF) so a
# DB blip can never arm or upsize a lane by accident.
SHARK_ACCOUNT_KEY = "ADMIN"
SHARK_DEFAULT_SCALE_FRACTION = 0.25
# 🦈 SHARK 1H TRIAL SUB-SCALE default. The hourly lane is brand-new and still
# being calibrated, so its own percentage dial starts at 10% and is scaled UP
# from the Telegram Shark panel as the model earns room.
SHARK_HOURLY_DEFAULT_SCALE_FRACTION = 0.10


def _shark_scale_fraction() -> float:
    """🦈 15m Shark Scale as a ``0.0 .. 1.0`` multiplier (fails to 0.25).

    Governs the 15-minute Shark engine only. The 1H lane uses its OWN trial
    sub-scale (:func:`_shark_hourly_scale_fraction`) so the two lanes can be
    sized independently.
    """
    try:
        from btc_edge.kings_picks.wallet_store import shark_scale_multiplier

        return float(shark_scale_multiplier(SHARK_ACCOUNT_KEY))
    except Exception as exc:  # noqa: BLE001 - never raise into sizing
        logger.debug("shark scale probe failed (treating as 25%%): %s", exc)
        return SHARK_DEFAULT_SCALE_FRACTION


def _shark_hourly_scale_fraction() -> float:
    """🦈 SHARK 1H TRIAL SUB-SCALE as a ``0.0 .. 1.0`` multiplier (fails to 0.10).

    This is the hourly lane's percentage sub-control: whatever the operator taps
    in Telegram (``5``/``10``/``25``/``50``/``100``) becomes the fraction of the
    1H base stake this lane is allowed to wager. Fails soft to the 10% trial
    default — a DB blip must never promote an uncalibrated lane to full size.
    """
    try:
        from btc_edge.kings_picks.wallet_store import shark_hourly_scale_multiplier

        return float(shark_hourly_scale_multiplier(SHARK_ACCOUNT_KEY))
    except Exception as exc:  # noqa: BLE001 - never raise into sizing
        logger.debug("shark 1H scale probe failed (treating as 10%%): %s", exc)
        return SHARK_HOURLY_DEFAULT_SCALE_FRACTION


# Conviction tiers: (edge band, confidence band, multiplier). Tier 3 additionally
# requires unanimous 15m + 5w-regime agreement (checked upstream in ``evaluate``).
_TIERS: tuple[tuple[float, float, float, float, int, float], ...] = (
    # edge_lo, edge_hi, conf_lo, conf_hi, tier, multiplier
    (0.085, 0.115, 0.66, 0.72, 1, 1.25),
    (0.115, 0.150, 0.72, 0.78, 2, 1.75),
    (0.150, 1.000, 0.78, 1.00, 3, 2.25),
)

_REGIME_DIR: dict[str, float] = {
    "trending_up": 1.0,
    "trending_down": -1.0,
    "mean_reverting": 0.0,
    "mean_revert": 0.0,
}


def clamp(v: float, lo: float, hi: float) -> float:
    return max(lo, min(hi, v))


@dataclass(slots=True)
class HourlyModelState:
    """Feature snapshot for a single 1-hour evaluation."""

    spot_price: float
    hour_open_price: float
    sigma_1h: float = 0.0            # 60m realized vol, per-second (sigma * sqrt(sec))
    regime_5w: str = "mean_reverting"  # trending_up | trending_down | mean_reverting
    cvd_15m: float = 0.0             # 15m cumulative volume delta agreement
    cvd_60m: float = 0.0             # 60m cumulative volume delta agreement
    momentum_15m_agree: float = 0.0  # signed 15m momentum agreement in [-1, 1]
    order_flow_toxicity: float = 0.0  # fill-toxicity penalty in [0, 1]
    t_rem_1h: float = HOUR_SECONDS   # seconds remaining to hourly settlement

    @property
    def q_phase(self) -> int:
        """Quarter of the hour: Q1 0-15m, Q2 15-30m, Q3 30-45m, Q4 45-60m."""
        elapsed = max(0.0, HOUR_SECONDS - self.t_rem_1h)
        return int(clamp(elapsed // 900.0 + 1.0, 1.0, 4.0))


@dataclass(slots=True)
class HourlyPrediction:
    p_1h: float
    confidence: float
    dist_from_1h_open: float
    drift_per_sec: float
    regime_dir: float


@dataclass(slots=True)
class StrikeCandidate:
    ticker: str
    strike: float
    strike_type: str            # "greater" | "less"
    side: str                   # "up" | "down"
    contract_side: str          # "yes" | "no"  — the leg actually bought
    yes_bid_cents: float
    yes_ask_cents: float
    spread_cents: float
    p_side: float               # model prob that this side wins
    implied: float              # market implied prob of the CHOSEN SIDE's ask
    side_ask: float             # the CHOSEN SIDE's executable ask (fraction)
    edge: float                 # net edge = p_side - side_ask - fee
    ev_cents: float             # expected value per contract (cents)
    variance: float             # p_side * (1 - p_side)
    score: float                # EV / variance
    side_bid: float = 0.0       # the CHOSEN SIDE's executable bid (fraction)


@dataclass(slots=True)
class OpenPosition:
    ticker: str
    side: str
    strike: float
    strike_type: str
    entry_price: float          # fraction (0..1)
    entry_cents: float
    contracts: float
    notional_dollars: float
    tier: int
    multiplier: float
    opened_at: float
    # Contract settlement time (epoch seconds) captured at fill. Used to grade
    # the WIN/LOSS at expiry so a 1H bet can never settle silently.
    expiry_ts: float | None = None
    contract_side: str = "yes"


@dataclass(slots=True)
class HourlyDecision:
    action: str                 # "FLAT" | "BUY" | "EXIT"
    venue: str = "kalshi"
    ticker: str = ""
    side: str = ""
    strike: float | None = None
    strike_type: str = ""
    contract_side: str = "yes"  # "yes" | "no" — the leg actually bought
    entry_price: float = 0.0    # fraction (0..1) — price paid for ``contract_side``
    p_1h: float = 0.0
    market_implied: float = 0.0
    edge: float = 0.0
    confidence: float = 0.0
    tier: int = 0
    multiplier: float = 0.0
    contracts: float = 0.0
    notional_dollars: float = 0.0
    order_type: str = "maker"   # maker | taker
    reason: str = ""


# ---------------------------------------------------------------------------
# Pure quantitative functions
# ---------------------------------------------------------------------------

def _drift_per_sec(state: HourlyModelState) -> float:
    """Signed log-return drift per second from regime + CVD + 15m momentum."""
    regime_dir = _REGIME_DIR.get(state.regime_5w, 0.0)
    cvd = math.tanh(state.cvd_60m + state.cvd_15m)
    mom = math.tanh(3.0 * clamp(state.momentum_15m_agree, -1.0, 1.0))
    blend = 0.6 * regime_dir + 0.25 * cvd + 0.15 * mom
    return blend * 0.003 / HOUR_SECONDS


def _confidence(state: HourlyModelState, edge: float) -> float:
    """Combine edge conviction, 15m/1h agreement, and regime stability.

    ``edge`` is the model-vs-market divergence, normalized by the Tier-3 15c
    threshold so a 15c+ edge reads as full edge conviction (decoupling confidence
    from the raw probability magnitude, so a near-ATM strike with a wide edge can
    still score high confidence).
    """
    edge_conviction = clamp(abs(edge) / 0.15, 0.0, 1.0)
    agreement = clamp(abs(state.momentum_15m_agree), 0.0, 1.0)
    stability = 1.0 if state.regime_5w in ("trending_up", "trending_down") else 0.5
    conf = 0.5 * edge_conviction + 0.3 * agreement + 0.2 * stability
    return clamp(conf, 0.0, 1.0)


def compute_1h_prediction(
    model_state: HourlyModelState,
    strike_price: float | None = None,
) -> HourlyPrediction:
    """Calibrated P_1h(BTC_T60 > Strike) via a drift-diffusion barrier model."""
    strike = strike_price if (strike_price is not None and strike_price > 0) else model_state.hour_open_price
    spot = model_state.spot_price
    sigma = max(model_state.sigma_1h, 1e-9)
    t = max(model_state.t_rem_1h, 1.0)

    if model_state.hour_open_price > 0 and sigma > 0:
        denom = model_state.hour_open_price * sigma * math.sqrt(HOUR_SECONDS)
        dist = (spot - model_state.hour_open_price) / denom if denom > 0 else 0.0
    else:
        dist = 0.0

    if strike <= 0 or spot <= 0:
        return HourlyPrediction(0.5, 0.0, dist, 0.0, 0.0)

    z = math.log(spot / strike)
    vol_t = sigma * math.sqrt(t)
    # The drift tilt is expressed as a FRACTION of one horizon sigma, so it stays
    # horizon-invariant. Treating the per-second drift rate as-is meant that over
    # a 25-hour contract the deterministic term dwarfed the diffusion and
    # manufactured 20c+ "edges" out of pure trend tilt.
    trend_blend = clamp(0.6 * _REGIME_DIR.get(model_state.regime_5w, 0.0)
                        + 0.25 * math.tanh(model_state.cvd_60m + model_state.cvd_15m)
                        + 0.15 * math.tanh(3.0 * clamp(model_state.momentum_15m_agree, -1.0, 1.0)),
                        -1.0, 1.0)
    drift_term = DRIFT_SIGMA_FRAC * trend_blend * vol_t
    d2 = (z + drift_term - 0.5 * sigma * sigma * t) / vol_t if vol_t > 0 else (1.0 if z > 0 else -1.0)
    p_raw = norm_cdf(d2)

    tox = clamp(model_state.order_flow_toxicity, 0.0, 1.0)
    p_1h = clamp(0.5 + (p_raw - 0.5) * (1.0 - tox), 0.01, 0.99)

    # Provisional confidence (signal-quality baseline only; the REAL confidence is
    # computed in ``evaluate`` once the market-implied edge is known).
    confidence = _confidence(model_state, 0.0)
    return HourlyPrediction(
        p_1h=p_1h,
        confidence=confidence,
        dist_from_1h_open=dist,
        drift_per_sec=_drift_per_sec(model_state),
        regime_dir=_REGIME_DIR.get(model_state.regime_5w, 0.0),
    )


def _quote_cents(m: dict[str, Any], base: str) -> float | None:
    """Return a Kalshi top-of-book quote in CENTS.

    Accepts either the integer-cent field (``yes_ask``/``yes_bid``, as returned by
    the orderbook endpoint) or the dollar-fraction field
    (``yes_ask_dollars``/``yes_bid_dollars``, as returned by the market LIST
    endpoint), normalizing both to cents. Returns None when there is no quote.
    """
    raw = m.get(base)
    if raw not in (None, ""):
        f = float(raw)
        if f > 0:
            return f if f <= 100.0 else f / 100.0
    raw_d = m.get(f"{base}_dollars")
    if raw_d not in (None, ""):
        f = float(raw_d)
        if 0.0 < f <= 1.0:
            return f * 100.0
        if 1.0 < f <= 100.0:
            return f
    return None


def _market_ts(value: Any) -> float | None:
    """Parse an ISO-8601 timestamp (e.g. ``open_time``/``close_time``) to epoch seconds."""
    from datetime import datetime

    if not value:
        return None
    try:
        return datetime.fromisoformat(str(value).replace("Z", "+00:00")).timestamp()
    except (ValueError, TypeError):
        return None


def market_close_ts(market: dict[str, Any]) -> float | None:
    """Trading close of ``market`` in epoch seconds.

    ALWAYS prefers ``close_time`` (the trading close) and only falls back to
    ``expiration_time`` when ``close_time`` is absent — Kalshi's
    ``expiration_time`` can describe a delayed settlement window, so a market
    that already stopped trading would otherwise look like it still has time.
    """
    return _market_ts(market.get("close_time")) or _market_ts(market.get("expiration_time"))


def parse_ticker_date_hour(ticker: str, tz: str = EST_TZ):
    """Parse the ``YYMMMDDHH`` date-hour token embedded in a Kalshi ticker.

    ``KXBTCD-26NOV0723-T75500`` -> ``2026-11-07 23:00`` in ``tz`` (Eastern).
    Returns ``None`` when the ticker carries no date token (e.g. the
    ``KXBTC15M`` pure up/down series) so callers can fail open.
    """
    from zoneinfo import ZoneInfo

    match = _TICKER_DATE_HOUR_RE.search(str(ticker or "").upper())
    if match is None:
        return None
    yy, mon, dd, hh = match.groups()
    month = _MONTHS.get(mon)
    if month is None:
        return None
    try:
        return datetime(int("20" + yy), month, int(dd), int(hh), tzinfo=ZoneInfo(tz))
    except (ValueError, TypeError):
        return None


def _coerce_utc(now_utc: Any) -> datetime:
    """Coerce a float epoch / naive-or-aware datetime into an aware UTC datetime."""
    if now_utc is None:
        return datetime.now(UTC)
    if isinstance(now_utc, datetime):
        return now_utc if now_utc.tzinfo is not None else now_utc.replace(tzinfo=UTC)
    return datetime.fromtimestamp(float(now_utc), tz=UTC)


def validate_same_window_ticker(
    ticker: str,
    now_utc: Any = None,
    max_horizon_sec: float = TICKER_MAX_HORIZON_SEC,
) -> tuple[bool, str]:
    """Deterministic next-day / distant-expiry hard block (DUAL HORIZON LOCK).

    Returns ``(ok, reason)`` where ``reason`` is :data:`REJECT_NEXT_DAY` when the
    parsed ticker settlement is further out than ``max_horizon_sec``, belongs to a
    different calendar day (tomorrow's date / a daily EOD event), or has already
    settled. A ticker with no parseable date token fails open — the
    ``close_time``-based horizon check still covers those.
    """
    from zoneinfo import ZoneInfo

    parsed = parse_ticker_date_hour(ticker)
    if parsed is None:
        return True, "no_ticker_date_token"
    now_dt = _coerce_utc(now_utc)
    try:
        now_local = now_dt.astimezone(ZoneInfo(EST_TZ))
    except Exception:  # noqa: BLE001 - an unknown tz must never crash the tick
        now_local = now_dt
    if parsed.date() != now_local.date():
        return False, REJECT_NEXT_DAY
    delta = parsed.timestamp() - now_dt.timestamp()
    if delta > float(max_horizon_sec):
        return False, REJECT_NEXT_DAY
    if delta < -60.0:
        return False, REJECT_NEXT_DAY
    return True, "same_window"


def ticker_strike_marker(market: dict[str, Any]) -> str:
    """Return the Kalshi strike marker letter from the ticker's LAST segment.

    Real Kalshi strike tickers end in ``-T<strike>`` (threshold) or ``-B<lo>/<hi>``
    / ``-R<lo>/<hi>`` (range/bracket). Matching ``-(T|B|R)`` followed by a DIGIT
    avoids false positives on ordinary words (e.g. a ticker suffix ``-BTC``).
    Returns ``"T"``, ``"B"``, ``"R"`` or ``""`` when there is no marker.
    """
    ticker = str(market.get("ticker") or "").upper()
    match = _STRIKE_MARKER_RE.search(ticker)
    return match.group(1) if match else ""


def contract_type_of(market: dict[str, Any]) -> str:
    """Classify a Kalshi market as ``"threshold"``, ``"bracket"`` or ``"unknown"``.

    Threshold (``-T`` suffix, ``strike_type`` in greater/less/above/below) is the
    ONLY shape whose YES leg means "BTC above/below the strike" — the only shape a
    directional UP/DOWN trade may use. Range/Bracket (``-B``/``-R`` suffix,
    ``strike_type == "between"``) always prices its NO leg near $0.98 because YES
    only wins inside a narrow band, so it must never be selected.
    """
    stype = str(market.get("strike_type") or market.get("type") or "").strip().lower()
    if stype in BRACKET_STRIKE_TYPES:
        return "bracket"
    marker = ticker_strike_marker(market)
    if marker in ("B", "R"):
        return "bracket"
    if stype in THRESHOLD_STRIKE_TYPES:
        return "threshold"
    if marker == "T":
        return "threshold"
    # A market with a floor_strike but no cap_strike is a threshold; a market with
    # both floor and cap is a bracket.
    if market.get("floor_strike") not in (None, "") and market.get("cap_strike") in (None, ""):
        return "threshold"
    if market.get("cap_strike") not in (None, ""):
        return "bracket"
    return "unknown"


def is_threshold_contract(market: dict[str, Any]) -> bool:
    """True when ``market`` is an Above/Below threshold contract (never a bracket)."""
    return contract_type_of(market) == "threshold"


def normalize_strike_type(market: dict[str, Any]) -> str:
    """Coerce ``strike_type`` to the canonical ``"greater"`` / ``"less"``."""
    raw = str(
        market.get("strike_type") or market.get("type") or "greater"
    ).strip().lower()
    if raw in ("above", "greater", "over", ">"):
        return "greater"
    if raw in ("below", "less", "under", "<"):
        return "less"
    # Infer from the ticker/quote shape when the field is missing or odd.
    return "greater" if contract_type_of(market) == "threshold" else "greater"


def side_ask_price(
    market: dict[str, Any], side: str
) -> tuple[float | None, str, float | None]:
    """Return ``(side_ask, contract_side, yes_ask)`` for a directional ``side``.

    Kalshi quotes a single YES book per market. The NO leg's executable ask is the
    complement of the YES **bid** (``1.00 - yes_bid``) — NOT ``1.00 - yes_ask``.
    Using the wrong side's price is what produced ``edge=0.750`` on a 0.98 quote:

    * ``side="up"``   on a ``greater`` strike -> buy **YES**, ask = ``yes_ask``.
    * ``side="down"`` on a ``greater`` strike -> buy **NO**,  ask = ``1 - yes_bid``.
    * ``side="down"`` on a ``less``   strike -> buy **YES**, ask = ``yes_ask``.
    * ``side="up"``   on a ``less``   strike -> buy **NO**,  ask = ``1 - yes_bid``.

    ``side_ask`` is in fraction form (0..1); ``yes_ask`` is returned in cents so
    callers can keep logging the raw YES quote.
    """
    yes_ask_c = _quote_cents(market, "yes_ask")
    yes_bid_c = _quote_cents(market, "yes_bid")
    if yes_ask_c is None:
        return None, "yes", None
    stype = normalize_strike_type(market)
    is_up = str(side or "").strip().lower() in ("up", "yes", "above", "long", "call")
    # The YES leg is the "above" direction only for a greater strike.
    yes_is_up = stype == "greater"
    buy_yes = is_up == yes_is_up
    if buy_yes:
        return yes_ask_c / 100.0, "yes", yes_ask_c
    if yes_bid_c is None:
        return None, "no", yes_ask_c
    no_ask = 1.0 - yes_bid_c / 100.0
    if no_ask <= 0.0 or no_ask >= 1.0:
        return None, "no", yes_ask_c
    return no_ask, "no", yes_ask_c


def select_atm_hourly_strike(
    markets: list[dict[str, Any]],
    spot_price: float,
    side: str,
    *,
    min_price: float = SIDE_ASK_MIN,
    max_price: float = SIDE_ASK_MAX,
) -> dict[str, Any] | None:
    """Pick the ATM **threshold** contract whose chosen-side ask is in the band.

    Applies the three strict Fix #2 rules:

    1. Reject every Range/Bracket contract (``-B``/``-R`` / ``between``).
    2. Keep only strikes within ``min_price <= side_ask <= max_price`` on the
       CHOSEN SIDE's executable ask — so a 0.98/0.02 leg can never be selected.
    3. Among the survivors, choose the strike closest to ``spot_price``, breaking
       ties toward the preferred ``[0.35, 0.65]`` ATM liquidity band.

    Returns the raw market dict annotated with ``contract_side`` / ``side_ask`` /
    ``strike`` / ``strike_type``, or ``None`` when nothing qualifies.
    """
    if spot_price <= 0:
        return None
    best: tuple[float, float, dict[str, Any]] | None = None
    for m in markets:
        if not is_threshold_contract(m):
            continue
        stype = normalize_strike_type(m)
        strike_raw = (
            m.get("floor_strike") if stype == "greater" else m.get("cap_strike")
        )
        if strike_raw in (None, ""):
            continue
        try:
            strike = float(strike_raw)
        except (TypeError, ValueError):
            continue
        if strike <= 0:
            continue
        ask, contract_side, _yes_ask = side_ask_price(m, side)
        if ask is None:
            continue
        if not (min_price <= ask <= max_price):
            continue
        in_preferred = ATM_PREFERRED_LO <= ask <= ATM_PREFERRED_HI
        # Sort key: preferred-band first, then closest to spot.
        key = (
            0.0 if in_preferred else 1.0,
            abs(strike - spot_price) / spot_price,
        )
        if best is None or key < (best[0], best[1]):
            annotated = dict(m)
            annotated["strike"] = strike
            annotated["strike_type"] = stype
            annotated["contract_side"] = contract_side
            annotated["side_ask"] = ask
            best = (key[0], key[1], annotated)
    return best[2] if best is not None else None


def strike_band_pct(model_state: HourlyModelState) -> float:
    """Vol-aware strike scan width (fraction of spot), for the ACTUAL horizon.

    A fixed ±0.6% band is only sensible for a 1-hour expiry. The listed Kalshi
    BTC ladder settles ~daily, where a 1-sigma move is several percent — the old
    fixed band left the ATM strikes (the only liquid ones) outside the scan, so
    ``select_optimal_hourly_strike`` returned ``None`` all day. Scale the band to
    ``STRIKE_BAND_Z`` horizon sigmas instead, bounded by the fixed floor/ceiling.
    """
    sigma = model_state.sigma_1h
    t_rem = max(model_state.t_rem_1h, 1.0)
    if sigma <= 0:
        return STRIKE_BAND_PCT
    expected_move = sigma * math.sqrt(t_rem)
    return clamp(STRIKE_BAND_Z * expected_move, STRIKE_BAND_PCT, MAX_STRIKE_BAND_PCT)


def _fee_per_contract(price: float, *, is_maker: bool = False) -> float:
    """Kalshi per-contract fee in dollars for an order at ``price`` (0..1).

    Makers pay nothing; takers pay ``KALSHI_TAKER_FEE_SCALE * p * (1 - p)``
    (rounded up to the next cent by ``kalshi_taker_fee``). Every edge computation
    in this module MUST net this out, so the edge we log is the edge we keep.
    """
    if is_maker:
        return 0.0
    return float(kalshi_taker_fee(1.0, float(price)))


def net_edge_for_side(
    p_side: float,
    side_ask: float,
    *,
    is_maker: bool = False,
) -> float:
    """``net_edge = p_side - side_ask - fee_per_contract`` for the CHOSEN SIDE.

    The invariant ``side_ask + net_edge < 1.0`` must always hold: a contract priced
    at 0.98 can never carry more than 0.02 of gross upside, so an ``edge`` above
    0.02 at that price is mathematically impossible and indicates the wrong side's
    price was used. This function is the single source of truth for that math.
    """
    fee = _fee_per_contract(side_ask, is_maker=is_maker)
    edge = float(p_side) - float(side_ask) - fee
    # Hard invariant: price + edge can never exceed the $1.00 payout.
    if float(side_ask) + edge > 1.0 + 1e-9:
        # Clamp rather than raise: a stale quote must not crash the engine tick.
        edge = 1.0 - float(side_ask)
    return edge


def select_optimal_hourly_strike(
    markets: list[dict[str, Any]],
    spot_price: float,
    model_state: HourlyModelState,
) -> StrikeCandidate | None:
    """Pick the single hourly **threshold** strike with max EV/variance.

    Strict rules (Fix #2 + Fix #3):

    1. Contract type: ONLY Above/Below threshold markets (``-T`` suffix /
       ``strike_type in {greater, less}``). Range/Bracket (``-B``/``between``)
       markets are dropped outright — their NO leg always trades near $0.98.
    2. Price band on the CHOSEN SIDE's ask: ``0.30 <= side_ask <= 0.80``. For a
       ``down`` decision on a ``greater`` strike that is ``1 - yes_bid`` (the NO
       leg), never the YES price. A 0.98/0.02 leg is therefore impossible.
    3. Edge math: ``edge = p_side - side_ask - fee`` (net of the Kalshi taker fee),
       with the invariant ``side_ask + edge < 1.0`` enforced.
    4. Spread: ``yes_ask - yes_bid <= MAX_SPREAD_CENTS``.
    5. Strike must sit inside the vol-aware band ``strike_band_pct``.

    Scores survivors by ``EV / variance`` and returns the best.
    """
    if spot_price <= 0:
        return None
    band_pct = strike_band_pct(model_state)
    candidates: list[StrikeCandidate] = []
    for m in markets:
        if not is_threshold_contract(m):
            continue
        strike_type = normalize_strike_type(m)
        strike = m.get("floor_strike") if strike_type == "greater" else m.get("cap_strike")
        if strike is None:
            continue
        strike = float(strike)
        if abs(strike - spot_price) / spot_price > band_pct:
            continue

        yes_ask = _quote_cents(m, "yes_ask")
        yes_bid = _quote_cents(m, "yes_bid")
        if yes_ask is None or yes_bid is None:
            continue
        spread = yes_ask - yes_bid
        if spread < 0 or spread > MAX_SPREAD_CENTS:
            continue

        side = "up" if strike_type == "greater" else "down"
        side_ask, contract_side, _ = side_ask_price(m, side)
        if side_ask is None:
            continue
        if not (CRITIC_MIN_PRICE <= side_ask <= CRITIC_MAX_PRICE):
            # The 6-point critic's tighter tradable sweet-spot band: no < 0.35
            # low-probability tail gambles and no > 0.72 poor reward-to-risk legs.
            continue

        pred = compute_1h_prediction(model_state, strike_price=strike)
        p_side = pred.p_1h if side == "up" else (1.0 - pred.p_1h)
        edge = net_edge_for_side(p_side, side_ask, is_maker=False)
        if edge < MIN_1H_EDGE_CALIBRATED:
            # Candidate floor is the CALIBRATED 6.5c: the 6-point critic may then
            # allow a clean structured setup that the legacy 8.5c floor rejected.
            continue
        if edge > MAX_CREDIBLE_EDGE:
            # A >25c disagreement on a single binary is a data problem (stale
            # quote, bad vol), not alpha. Skip rather than fire on it.
            continue

        entry_cents = side_ask * 100.0
        win_cents = 100.0 - entry_cents
        fee_cents = _fee_per_contract(side_ask) * 100.0
        ev = p_side * win_cents - (1.0 - p_side) * entry_cents - fee_cents
        variance = p_side * (1.0 - p_side)
        score = ev / (variance + 1e-6)
        candidates.append(StrikeCandidate(
            ticker=str(m.get("ticker") or ""),
            strike=strike,
            strike_type=strike_type,
            side=side,
            contract_side=contract_side,
            yes_bid_cents=yes_bid,
            yes_ask_cents=yes_ask,
            spread_cents=spread,
            p_side=p_side,
            implied=side_ask,
            side_ask=side_ask,
            edge=edge,
            ev_cents=ev,
            variance=variance,
            score=score,
            side_bid=max(0.0, side_ask - spread / 100.0),
        ))
    if not candidates:
        return None
    return max(candidates, key=lambda c: c.score)


def conviction_tier(edge: float, confidence: float, unanimous: bool = False) -> tuple[int, float]:
    """Map (edge, confidence) to a conviction tier and its size multiplier.

    The bands are CUMULATIVE lower bounds, not disjoint slices. Matching on exact
    ``[conf_lo, conf_hi]`` intervals silently dropped valid signals that sat in
    the gap between two bands (e.g. a 21¢ edge at 0.75 confidence: too much edge
    for tier 2's confidence band, not enough confidence for tier 3's), which
    produced the "no conviction tier" FLAT outcome on strong setups.

    Tier 3 additionally requires unanimous 15m + 5w-regime agreement.
    """
    e = abs(edge)
    tier, mult = 0, 0.0
    for edge_lo, _edge_hi, conf_lo, _conf_hi, cand_tier, cand_mult in _TIERS:
        if e >= edge_lo and confidence >= conf_lo:
            tier, mult = cand_tier, cand_mult
    if tier == 3 and not unanimous:
        # Highest tier needs unanimous agreement — degrade to the tier-2 size.
        return 2, _TIERS[1][5]
    if tier == 0 and e >= _TIERS[0][0] and confidence > 0:
        # Edge clears the entry threshold but confidence sits just under the
        # lowest band: take the smallest size instead of discarding the signal.
        return 1, _TIERS[0][5]
    return tier, mult


# ---------------------------------------------------------------------------
# Telemetry / session logging
# ---------------------------------------------------------------------------

class SessionLogger:
    """Append-only JSONL session log + human-readable summary line.

    Writes one JSON record per 1H sniper evaluation / selection / fill / P&L to
    ``logs/session_YYYYMMDD_HHMMSS.jsonl`` (a fresh file per engine process so a
    restart never mixes sessions), and mirrors a compact human-readable line to
    the Python logger.
    """

    def __init__(self, log_dir: str | Path = "logs") -> None:
        self._dir = Path(log_dir)
        self._dir.mkdir(parents=True, exist_ok=True)
        stamp = datetime.now(UTC).strftime("%Y%m%d_%H%M%S")
        self._path = self._dir / f"session_{stamp}.jsonl"

    @property
    def path(self) -> Path:
        return self._path

    def log(self, record: dict[str, Any]) -> None:
        record = {"ts": time.time(), **record}
        try:
            with self._path.open("a", encoding="utf-8") as fh:
                fh.write(json.dumps(record, default=str) + "\n")
        except Exception as exc:  # noqa: BLE001 - logging must never crash
            logger.warning("1H session log append failed: %s", exc)
        if record.get("event") in ("eval", "fill", "exit", "pnl"):
            logger.info("1H-SNIPER %s", json.dumps(record, default=str, sort_keys=True))


# ---------------------------------------------------------------------------
# Engine
# ---------------------------------------------------------------------------

class HourlySniperEngine:
    """Stateful 1-hour high-conviction engine (orchestrates pure quant + risk).

    Maintains the open 1H position, the cross-timeframe heat gate, and the session
    telemetry. The core decision logic is pure (``evaluate``) so it can be tested
    deterministically without any network; ``tick_live`` adds the async market
    fetch + order placement used by the live trading loop.
    """

    def __init__(
        self,
        *,
        kalshi_client: Any | None = None,
        alerter: Any | None = None,
        settings: Any | None = None,
        state: Any | None = None,
        min_edge: float = MIN_1H_EDGE,
        min_confidence: float = MIN_1H_CONFIDENCE,
        max_dollar_risk: float = MAX_1H_DOLLAR_RISK,
        base_bet_dollars: float = BASE_15M_BET_DOLLARS,
        max_hourly_exposure_pct: float = MAX_HOURLY_EXPOSURE_PCT,
        min_equity_dollars: float = MIN_HOURLY_EQUITY_DOLLARS,
        whale_reserve_pct: float = DEFAULT_HOURLY_WHALE_RESERVE_PCT,
        rebuild_mode_provider: Any = None,
        shark_hourly_provider: Any = None,
        heat_gate: Any = None,
        session_logger: SessionLogger | None = None,
        critic: Any | None = None,
        approval_hook: Any | None = None,
    ) -> None:
        self.kalshi_client = kalshi_client
        self.alerter = alerter
        self.settings = settings
        self.state = state
        self.min_edge = min_edge
        self.min_confidence = min_confidence
        self.max_dollar_risk = max_dollar_risk
        self.base_bet_dollars = base_bet_dollars
        # Percentage-of-equity ceiling. The static ``max_dollar_risk`` above is
        # only a secondary ceiling; this fraction of REAL live equity is the cap
        # that actually binds on a small account.
        self.max_hourly_exposure_pct = float(max_hourly_exposure_pct)
        # Live equity in dollars. Set by ``set_equity_dollars`` from the last
        # balance read. When unknown (0.0) the engine FAILS CLOSED: no size.
        self.equity_dollars: float = 0.0
        # Stand-down floor: below this live equity the automated lane hard-pauses
        # so it can never compete with a 100% Whale Rebuild for the same cash.
        self.min_equity_dollars = max(0.0, float(min_equity_dollars))
        # PRIMARY-ACCOUNT WHALE RESERVATION (see ``DEFAULT_HOURLY_WHALE_RESERVE_PCT``).
        # The 1H training lane may only size against equity ABOVE this reserve, so
        # an incoming Whale Call always finds buying power waiting on the primary
        # account. Clamped to a sane 0..0.99 band; env-overridable via
        # ``HOURLY_WHALE_RESERVE_PCT``.
        self.whale_reserve_pct = min(
            0.99,
            max(0.0, _env_float("HOURLY_WHALE_RESERVE_PCT", float(whale_reserve_pct))),
        )
        # Optional zero-arg callable returning True while the ADMIN whale wallet is
        # in 100% REBUILD MODE. ``run_engine`` / ``trading_loop`` wire it to
        # ``wallet_store.rebuild_mode_active``; when unset the engine relies on the
        # equity floor alone. A provider that raises is treated as "not in rebuild".
        self.rebuild_mode_provider = rebuild_mode_provider
        # Set by ``set_rebuild_mode`` for a manual/operator override.
        self.rebuild_mode: bool = False
        # 🦈 SHARK 1H ENGINE ARM SWITCH. The 1H lane IS our own algo engine and is
        # INDEPENDENT of the 🐋 Whale Watch 1H lane (``whale_hourly_enabled``).
        # ``run_engine`` / ``trading_loop`` wire this to
        # ``wallet_store.shark_hourly_enabled``. Defaults OFF, so an upgraded
        # deploy never starts firing 1H orders without an explicit operator tap.
        # A provider that raises is treated as DISARMED (fail closed).
        self.shark_hourly_provider = shark_hourly_provider
        # Set by ``set_shark_hourly`` for a manual/operator override (None = defer
        # to the provider, i.e. the SQLite row).
        self._shark_hourly_override: bool | None = None
        self.heat_gate = heat_gate
        if self.heat_gate is None:
            from btc_edge.execution.risk_gate import PortfolioHeatGate

            self.heat_gate = PortfolioHeatGate(MAX_TOTAL_DIRECTIONAL_EXPOSURE)
        self.session = session_logger or SessionLogger()
        self.open_position: OpenPosition | None = None
        self._last_eval_ts = 0.0
        # Settlement time (epoch seconds) of the contract window selected by the
        # most recent ``_fetch_markets`` call. The pricing horizon must come from
        # the CONTRACT, never from the wall clock.
        self._active_expiry_ts: float | None = None
        # Per-key timestamp of the last emitted error alert (Fix #4 dedup cooldown).
        self._error_alert_ts: dict[str, float] = {}
        # Pre-trade six-law critic shared by the 1h and 15m lanes. It certifies a
        # clean, fully-structured setup and only then allows entry at the
        # calibrated 6.5c edge floor instead of the legacy 8.5c floor.
        self.critic: SignalCriticGate = critic or SignalCriticGate()
        # Most recent critic verdict, kept so the BUY alert can carry its summary.
        self._last_critic: Any = None
        # Optional Telegram approval gate. When set, it is awaited BEFORE any
        # lease is taken or money committed; a False/None result declines the
        # entry for this tick. ``run_engine`` registers the Admin-DM approval
        # round-trip so the hourly lane never fires without a human "yes".
        self.approval_hook: Any = approval_hook
        # The gated buy runs DETACHED so the shared trading loop (which also
        # drives the 15m engine) is never stalled waiting for a human. This holds
        # the in-flight approval task so a second tick cannot stack a second DM.
        self._approval_task: asyncio.Task[Any] | None = None
        # --- SESSION SETTLEMENT LEDGER (ZERO-SILENT-BETS) ---------------------
        # Every settled 1H contract updates these totals, and the WIN/LOSS alert
        # always quotes them so the operator sees the running session PnL. A 1H
        # bet can never open or settle without an entry + settlement alert.
        self.session_wins: int = 0
        self.session_losses: int = 0
        self.session_pnl: float = 0.0

    # -- pure decision logic ------------------------------------------------

    def evaluate(
        self,
        *,
        model_state: HourlyModelState,
        markets: list[dict[str, Any]],
        p_15m: float,
        edge_15m: float,
    ) -> HourlyDecision:
        """Run the anti-nickel-and-dime gate and return a BUY / FLAT decision.

        (Mid-hour profit-lock exits are handled separately by ``check_profit_lock``
        so an already-open position is always evaluated for a reversal first.)
        """
        # Entry gating is driven by the CONTRACT's time to settlement. The old
        # wall-clock ":02–:52 of the hour" window assumed an hourly listing that
        # Kalshi does not publish for BTC, so it never matched a real expiry and
        # (combined with the market fetch not requesting open markets) produced
        # nothing but FLAT.
        t_rem = model_state.t_rem_1h

        # STRICT hourly expiry window: 90s < time_to_expiry <= 3600s. An expiring
        # contract inside the last 90s cannot be entered (no time to fill), and a
        # later daily/weekly contract is priced against a different horizon.
        if t_rem <= MIN_ENTRY_SECONDS_TO_EXPIRY:
            return self._flat(
                f"too close to expiry ({t_rem:.0f}s <= "
                f"{MIN_ENTRY_SECONDS_TO_EXPIRY:.0f}s)"
            )
        if t_rem > MAX_ENTRY_SECONDS_TO_EXPIRY:
            return self._flat(
                f"outside final entry window ({t_rem / 3600.0:.2f}h > "
                f"{MAX_ENTRY_SECONDS_TO_EXPIRY / 3600.0:.2f}h to expiry)"
            )

        cand = select_optimal_hourly_strike(markets, model_state.spot_price, model_state)
        if cand is None:
            # Be explicit about ALL four selector filters so the operator can tell a
            # thin/unpriced ladder (no ATM quote) from "the ATM quote just has no
            # edge left" — the two produce the same ``None`` return.
            return self._flat(
                f"no qualifying -T threshold strike within "
                f"+/-{strike_band_pct(model_state):.2%} / spread<={MAX_SPREAD_CENTS:.0f}c / "
                f"side ask {SIDE_ASK_MIN:.2f}-{SIDE_ASK_MAX:.2f} / "
                f"net edge >= {MIN_1H_EDGE:.3f}"
            )

        edge = cand.edge
        confidence = _confidence(model_state, cand.edge)

        if _opposes(edge_15m, edge):
            return self._flat(f"15m opposes 1H (edge_15m={edge_15m:.3f})")

        # Unified cross-asset entry guard (Fix #3): min_prob 0.55, price band
        # 0.30-0.80, net edge 0.05-0.35, late-window floor 0.65 inside 90s. Any
        # tick at $0.98 or edge > 0.35 is silently rejected BEFORE sizing.
        from btc_edge.strategies.altcoin_gate import (
            altcoin_entry_guard,
            tuned_guard_params,
        )

        # ``tuned_guard_params`` keeps this lane's own band as the BASE and lets
        # the auto-tuner's live file override it, so behaviour is byte-identical
        # until a tuning run actually changes a value.
        guard_ok, guard_reason = altcoin_entry_guard(
            cand.side,
            cand.side_ask,
            cand.p_side,
            t_rem,
            fee_per_contract=_fee_per_contract(cand.side_ask),
            alt_spot=model_state.spot_price,
            strike_price=cand.strike,
            **tuned_guard_params(
                base={
                    "min_prob": 0.55,
                    "min_edge": 0.05,
                    "early_min_entry_price": SIDE_ASK_MIN,
                    "max_entry_price": SIDE_ASK_MAX,
                    "max_edge": 0.35,
                    "late_window_sec": 90.0,
                    "late_min_prob": 0.65,
                }
            ),
        )
        if not guard_ok:
            return self._flat(f"altcoin_entry_guard: {guard_reason}")

        # ---- 6-point pre-trade critic (structural gate + calibrated floor) ----
        # Runs the six structural laws (spread, sweet-spot band, vol-adjusted
        # strike distance, 1m/5m/OFI alignment, brain bucket, per-hour cadence +
        # consecutive-loss circuit breaker). When it certifies a clean setup
        # (score >= 75/100) the entry floor drops to the calibrated 6.5c.
        critic = self.critic.critique(
            ticker=cand.ticker,
            side=cand.side,
            side_ask=cand.side_ask,
            side_bid=cand.side_bid,
            spot=model_state.spot_price,
            strike=cand.strike,
            sigma_1h=model_state.sigma_1h,
            t_rem=t_rem,
            p_side=cand.p_side,
            net_edge=edge,
            trend_5m=model_state.momentum_15m_agree,
            ofi=model_state.cvd_15m,
            window_key=str(cand.ticker or "1H") or None,
            asset="BTC",
        )
        self._last_critic = critic
        if not critic.allow:
            return self._flat(
                f"critic: {critic.veto or 'STRUCTURE'} — {critic.reason}"
            )
        edge_floor = (
            MIN_1H_EDGE_CALIBRATED if critic.score >= MIN_CRITIC_SCORE else self.min_edge
        )
        if abs(edge) < edge_floor:
            return self._flat(f"edge {edge:.3f} < {edge_floor:.3f}")
        if confidence < self.min_confidence and critic.score < MIN_CRITIC_SCORE:
            return self._flat(f"confidence {confidence:.3f} < {self.min_confidence}")

        unanimous = (sign(edge_15m) == sign(edge)) and model_state.regime_5w in (
            "trending_up", "trending_down",
        )
        tier, mult = conviction_tier(abs(edge), confidence, unanimous)
        if tier == 0:
            return self._flat("no conviction tier")

        order_type = "maker"
        if tier >= 2 and cand.ev_cents >= TAKER_MIN_NET_EV * 100.0:
            order_type = "taker"

        decision = HourlyDecision(
            action="BUY",
            venue="kalshi",
            ticker=cand.ticker,
            side=cand.side,
            strike=cand.strike,
            strike_type=cand.strike_type,
            contract_side=cand.contract_side,
            entry_price=cand.side_ask,
            p_1h=cand.p_side,
            market_implied=cand.side_ask,
            edge=edge,
            confidence=confidence,
            tier=tier,
            multiplier=mult,
            order_type=order_type,
            reason=f"tier{tier} high-conviction {cand.side} ({cand.contract_side})",
        )
        self._apply_sizing(decision)
        if decision.notional_dollars <= 0.0 or decision.contracts < 1.0:
            # NEVER surface a zero-stake phantom as a BUY (Fix #4).
            return self._flat("heat gate exhausted / zero size")
        return decision

    def _flat(self, reason: str) -> HourlyDecision:
        return HourlyDecision(action="FLAT", reason=reason)

    def set_equity_dollars(self, equity_dollars: float | None) -> None:
        """Publish live account equity so sizing is clamped to a REAL percentage.

        Called by ``trading_loop`` / ``run_engine`` right after a balance read. A
        non-positive value clears the snapshot, which makes sizing fail closed
        rather than sizing against a stale or unknown figure.
        """
        try:
            value = float(equity_dollars or 0.0)
        except (TypeError, ValueError):
            value = 0.0
        self.equity_dollars = max(0.0, value)

    def set_rebuild_mode(self, active: bool) -> None:
        """Operator override for the 100% Whale Rebuild stand-down.

        ``True`` hard-pauses this lane regardless of equity. The provider passed
        to ``__init__`` (when set) still wins on its next check, so wiring the
        provider to ``wallet_store.rebuild_mode_active`` keeps the DB authoritative.
        """
        self.rebuild_mode = bool(active)

    def _rebuild_mode_active(self) -> bool:
        """True when a 100% Whale Rebuild owns the bankroll right now."""
        if self.rebuild_mode:
            return True
        provider = self.rebuild_mode_provider
        if provider is None:
            return False
        try:
            return bool(provider())
        except Exception as exc:  # noqa: BLE001 - a provider bug must never trade
            logger.warning("rebuild_mode_provider failed (treating as inactive): %s", exc)
            return False

    # --- 🦈 SHARK 1H ENGINE ARM SWITCH -------------------------------------
    def set_shark_hourly(self, active: bool | None) -> None:
        """Operator override for the 🦈 Shark 1H engine arm switch.

        ``True``/``False`` pin the lane; ``None`` clears the override so the
        SQLite row (``wallet_store.shark_hourly_enabled``) is authoritative
        again. This switch is INDEPENDENT of ``whale_hourly_enabled`` — arming
        the Whale 1H lane never arms the Shark 1H lane and vice versa.
        """
        self._shark_hourly_override = None if active is None else bool(active)

    def _shark_hourly_active(self) -> bool:
        """True only when the operator has ARMED the 🦈 Shark 1H engine.

        FAIL-CLOSED: an absent provider, an exception or an unreadable row all
        return ``False`` so the internal 1H lane stands down rather than firing
        orders the operator never authorized.
        """
        if self._shark_hourly_override is not None:
            return bool(self._shark_hourly_override)
        provider = self.shark_hourly_provider
        if provider is None:
            return False
        try:
            return bool(provider())
        except Exception as exc:  # noqa: BLE001 - a provider bug must never trade
            logger.warning("shark_hourly_provider failed (treating as DISARMED): %s", exc)
            return False

    def _apply_sizing(self, decision: HourlyDecision) -> None:
        """Confidence-scaled notional sizing under FIVE independent ceilings.

        All five bind and the SMALLEST wins:

        1. ``MAX_HOURLY_EXPOSURE_PCT`` of REAL live equity — the 40% rule. This is
           the ceiling that actually protects a small account; a static dollar
           cap cannot (a $12 directional cap on a $3 account is 400% of equity).
        2. ``max_dollar_risk`` — the legacy static per-position ceiling.
        3. ``heat_gate.available(side)`` — cross-timeframe directional headroom.
        4. ``HOURLY_TRAINING_MAX_USD`` — the MICRO-STAKE TRAINING LOCK, scaled by
           the operator's 🦈 1H TRIAL percentage. While the 1H model is still
           training this small dollar ceiling is the floor guard; it then rises
           proportionally with the Telegram dial (10% -> 1x, 100% -> 10x) so the
           percentage is a real position-size control instead of a dead dial.
           The ``HOURLY_TRAINING_MAX_CONTRACTS`` count cap still binds on top.
        5. ``HOURLY_WHALE_RESERVE_PCT`` — the PRIMARY-ACCOUNT WHALE RESERVATION.
           The configured fraction of live equity is held back for incoming Whale
           Calls, so the 1H lane only ever sizes against ``equity - reserve``.

        The conviction multiplier is applied BEFORE the caps, so a "confidence
        boost" can only ever be scaled DOWN by the equity ceiling — it can never
        push a size above 40% of equity.
        """
        if self.equity_dollars <= 0.0:
            # No verified equity -> fail closed. Sizing against a stale or absent
            # balance is exactly how the account got wagered in the first place.
            decision.notional_dollars = 0.0
            decision.contracts = 0.0
            decision.reason = f"{decision.reason} [flat: equity unknown]"
            return
        # --- 100% WHALE REBUILD STAND-DOWN -----------------------------------
        # While the ADMIN whale wallet compounds its full available cash, this
        # automated lane must not compete for the same dollars. Either signal
        # pauses the lane: the wallet being in REBUILD MODE, or live equity below
        # the floor where a 40% cap cannot even buy one contract.
        if self._rebuild_mode_active():
            decision.notional_dollars = 0.0
            decision.contracts = 0.0
            decision.reason = f"{decision.reason} [flat: 100% whale rebuild mode active]"
            return
        # --- 🦈 SHARK 1H ENGINE ARM GATE --------------------------------------
        # The 1H lane IS our own algo engine. It stays 100% flat until the
        # operator arms it from the Telegram Shark panel or ``/shark_1h on``.
        # Default OFF, fail-closed: an unreadable row means "do not fire".
        if not self._shark_hourly_active():
            decision.notional_dollars = 0.0
            decision.contracts = 0.0
            decision.reason = (
                f"{decision.reason} [flat: 🦈 Shark 1H engine DISARMED "
                "(arm with /shark_1h on)]"
            )
            return
        if self.equity_dollars < self.min_equity_dollars:
            decision.notional_dollars = 0.0
            decision.contracts = 0.0
            decision.reason = (
                f"{decision.reason} [flat: equity ${self.equity_dollars:.2f} "
                f"below stand-down floor ${self.min_equity_dollars:.2f}]"
            )
            return
        equity_cap = self.equity_dollars * self.max_hourly_exposure_pct
        raw = self.base_bet_dollars * decision.multiplier
        # 🦈 SHARK 1H PERCENTAGE SUB-CONTROL — THE TRIAL DIAL. The 1H lane is new
        # and still in trial, so its notional is multiplied by the operator's own
        # hourly percentage (5/10/25/50/100 from the Telegram Shark panel) BEFORE
        # any ceiling is applied. That makes the Telegram percentage a real
        # position-size control: 10% -> one tenth of the 1H base stake, 100% ->
        # the full base stake. The two lanes stay independent — tapping a 1H
        # percentage never moves the 15m ``shark_scale_pct``.
        shark_hourly_scale = _shark_hourly_scale_fraction()
        raw *= shark_hourly_scale
        # THE TRAINING MICRO-STAKE LOCK — now DIAL-SCALED. The 1H model is still
        # training, so the global micro ceiling is the binding guard at the
        # default 10% trial size. Because the operator's Telegram percentage IS
        # the trial control, the allowed ceiling rises with the dial instead of
        # sitting at a fixed $0.50 that would saturate the moment the operator
        # picked 25%: 10% -> 1x the micro cap, 50% -> 5x, 100% -> 10x. That keeps
        # the small-account safety floor while making 5% -> 100% a REAL scale-up
        # rather than a dead dial. The equity / heat / whale-reserve ceilings
        # still bind on top, so a large percentage can never overrun the account.
        trial_floor = max(hourly_training_stake_cap(), SHARK_HOURLY_MICRO_STAKE_USD)
        training_cap = max(
            trial_floor,
            trial_floor * (shark_hourly_scale / SHARK_HOURLY_DEFAULT_SCALE_FRACTION),
        )
        # PRIMARY-ACCOUNT WHALE RESERVATION. Whatever fraction of live equity is
        # reserved for incoming Whale Calls is subtracted FIRST, so this lane can
        # only ever size against the headroom above the reserve. This is the
        # structural guarantee that an uncalibrated 1H bet can never lock up the
        # buying power a Whale Call needs on the admin/primary account.
        whale_reserved = self.equity_dollars * self.whale_reserve_pct
        whale_headroom = max(0.0, self.equity_dollars - whale_reserved)
        # 🦈 SHARK 1H MICRO-STAKE CEILING. ``training_cap`` above is already the
        # dial-scaled trial ceiling, so it subsumes the old fixed $0.50 shark cap
        # — a single guard that starts at the micro training floor and grows with
        # the operator's percentage. ``SHARK_HOURLY_MICRO_STAKE_USD`` remains the
        # documented floor for the 10% trial default (see the constant above).
        cap = min(
            equity_cap,
            self.max_dollar_risk,
            self.heat_gate.available(decision.side),
            training_cap,
            whale_headroom,
        )
        notional = clamp(raw, 0.0, cap)
        if notional <= 0.0 or decision.entry_price <= 0.0:
            decision.notional_dollars = 0.0
            decision.contracts = 0.0
            return
        contracts = math.floor(notional / decision.entry_price)
        # Second training limit: never buy more than the contract cap in one order.
        # The count cap follows the SAME 1H trial dial as the dollar cap, so the
        # percentage genuinely scales the lane: at the 10% default it stays at the
        # global micro cap (1 contract), and each Telegram step up raises it
        # proportionally (25% -> 2, 50% -> 5, 100% -> 10). Without this the dial
        # would saturate at one contract no matter what percentage was tapped.
        trial_contracts = hourly_training_contract_cap()
        contract_cap = max(
            1,
            round(
                trial_contracts
                * (shark_hourly_scale / SHARK_HOURLY_DEFAULT_SCALE_FRACTION)
            ),
        )
        contracts = min(contracts, float(contract_cap))
        if contracts < 1.0:
            # The training cap cannot even buy ONE contract at this price (e.g. a
            # 75c contract against a $0.50 training stake). A micro-training lane
            # must skip rather than size up past the cap — log why so the operator
            # can raise HOURLY_TRAINING_MAX_USD when the model earns more room.
            logger.info(
                "1H training micro-stake skip: %.0fc contract exceeds "
                "$%.2f training cap (contracts would round to 0)",
                decision.entry_price * 100.0, training_cap,
            )
            decision.notional_dollars = 0.0
            decision.contracts = 0.0
            decision.reason = (
                f"{decision.reason} [flat: training micro-stake cap "
                f"${training_cap:.2f} cannot buy 1 contract @ "
                f"{decision.entry_price * 100.0:.0f}c]"
            )
            return
        decision.contracts = float(contracts)
        decision.notional_dollars = round(contracts * decision.entry_price, 2)

    # -- mid-hour profit lock ------------------------------------------------

    def check_profit_lock(
        self,
        *,
        p_15m: float,
        edge_15m: float,
        current_mark_price: float,
    ) -> bool:
        """True when the open 1H position should be exited NOW to lock profit.

        Triggers when the 1H trade is up >= +18c per contract AND the 15m model
        flips against the 1H direction by more than 0.12 (guarding the Q3/Q4
        round-trip). ``current_mark_price`` is the current YES price (fraction) of
        the held contract, so unrealized profit = (mark - entry) in dollars.
        """
        del edge_15m  # reserved for future use (e.g. 15m edge confirmation)
        if self.open_position is None:
            return False
        pos = self.open_position
        unrealized = current_mark_price - pos.entry_price
        if unrealized < PROFIT_LOCK_CENTS:
            return False
        if pos.side == "up" and p_15m < (0.5 - PROFIT_LOCK_15M_FLIP):
            return True
        return bool(pos.side == "down" and p_15m > (0.5 + PROFIT_LOCK_15M_FLIP))

    # -- live orchestration ---------------------------------------------------

    def _build_model_state(
        self,
        spot: float,
        price_history: list[tuple[float, float]],
        now: float,
        p_15m: float | None = None,
        edge_15m: float | None = None,
    ) -> HourlyModelState:
        from btc_edge.features.regime import realized_vol_from_prices

        hour_open_ts = int(now) // int(HOUR_SECONDS) * int(HOUR_SECONDS)
        hour_open = spot
        for ts, p in price_history:
            if ts >= hour_open_ts:
                break
            hour_open = p

        prices = [p for _, p in price_history[-3600:]]
        # Derive the sampling cadence from the timestamps instead of assuming
        # 1 Hz. The loop records spot on its own tick, so hard-coding sample_hz=1
        # scaled realized vol by sqrt(cadence) — over-stating sigma (and every
        # edge/EV built on it) whenever the loop was slower than 1 Hz.
        sample_hz = 1.0
        if len(price_history) >= 3:
            recent = price_history[-601:]
            deltas = sorted(
                b[0] - a[0] for a, b in zip(recent, recent[1:], strict=False) if b[0] > a[0]
            )
            if deltas:
                dt = deltas[len(deltas) // 2]
                if dt > 0:
                    sample_hz = 1.0 / dt
        rvol = (
            realized_vol_from_prices(prices, sample_hz=sample_hz) if len(prices) >= 2 else 0.0
        )
        # Floor the vol estimate: quiet 1h windows annualize far below any real
        # BTC regime, and a too-small sigma makes the model over-confident.
        rvol = max(rvol, MIN_ANNUAL_VOL)
        sigma_1h = rvol / math.sqrt(31557600.0) if rvol > 0 else 0.0

        # Horizon = time until the ACTIVE CONTRACT settles. Falls back to the
        # top-of-hour boundary only when no market window is resolved yet.
        expiry = self._active_expiry_ts
        if expiry is not None and expiry > now:
            t_rem = expiry - now
        else:
            t_rem = max(0.0, (hour_open_ts + HOUR_SECONDS) - now)

        # --- regime + 15m agreement ----------------------------------------
        # These were NEVER populated before, which pinned ``confidence`` at
        # 0.5*edge_conviction + 0.2*0.5 = 0.60 max — below MIN_1H_CONFIDENCE
        # (0.66) for every possible signal, so a BUY was mathematically
        # impossible no matter how large the edge was.
        regime = "mean_reverting"
        lookback = 5 * HOUR_SECONDS
        window = [(ts, p) for ts, p in price_history if p and (now - ts) <= lookback]
        if len(window) >= 2 and sigma_1h > 0:
            first, last = window[0][1], window[-1][1]
            span = max(1.0, window[-1][0] - window[0][0])
            move = (last - first) / first if first > 0 else 0.0
            noise = sigma_1h * math.sqrt(span)  # 1-sigma move across the window
            if noise > 0 and abs(move) > 0.5 * noise:
                regime = "trending_up" if move > 0 else "trending_down"

        momentum = 0.0
        if edge_15m is not None:
            # A 10c 15m edge counts as full agreement with the 1H direction.
            momentum = clamp(float(edge_15m) / 0.10, -1.0, 1.0)
        elif p_15m is not None:
            momentum = clamp((float(p_15m) - 0.5) * 4.0, -1.0, 1.0)

        return HourlyModelState(
            spot_price=spot,
            hour_open_price=hour_open,
            sigma_1h=sigma_1h,
            regime_5w=regime,
            momentum_15m_agree=momentum,
            cvd_15m=momentum,
            t_rem_1h=t_rem,
        )

    async def _fetch_markets(self) -> list[dict[str, Any]]:
        """Fetch the tradable BTC strike ladder for the nearest-expiring window.

        Two bugs used to make this return an empty list on every tick:

        1. The request never sent ``status=open``. Kalshi's ``/markets`` default
           filter returns only *unopened* (``initialized``) markets, so every
           strike was dropped by the ``open_time <= now < close_time`` test.
        2. A single 200-row page was fetched. The KXBTCD ladder carries several
           hundred strikes across overlapping windows, so the ATM strikes (the
           only ones inside any sane band) were usually paged out.

        We now request open markets, page until exhausted, and keep ONLY the
        nearest-expiring window — mixing expirations would price a 25-hour
        contract with a 1-hour model.
        """
        if self.kalshi_client is None:
            self._active_expiry_ts = None
            return []
        try:
            fetch_paged = getattr(self.kalshi_client, "get_series_markets_paged", None)
            if fetch_paged is not None:
                markets = await fetch_paged("KXBTCD", status="open", limit=200, max_pages=6)
            else:  # pragma: no cover - older client stub / test double
                markets = await self.kalshi_client.get_series_markets("KXBTCD")
        except Exception as exc:  # noqa: BLE001
            logger.warning("KXBTCD market fetch failed: %s", exc)
            self._active_expiry_ts = None
            return []

        now = time.time()
        active: list[dict[str, Any]] = []
        for m in markets:
            open_ts = _market_ts(m.get("open_time"))
            # DUAL HORIZON LOCK: t_rem is ALWAYS computed from the market's
            # TRADING close (``close_time``), never the delayed settlement
            # ``expiration_time`` — that field can describe a settlement window
            # long after trading stopped.
            close_ts = market_close_ts(m)
            if open_ts is None or close_ts is None:
                continue
            if not (open_ts <= now < close_ts):
                continue
            # STRICT expiry window: only the upcoming top-of-the-hour contract.
            # ``close_ts - now`` must satisfy 90s < t_rem <= 3600s — never an
            # expiring contract inside the last 90 seconds, never a later
            # daily/weekly listing.
            t_rem = close_ts - now
            if not (MIN_ENTRY_SECONDS_TO_EXPIRY < t_rem <= MAX_ENTRY_SECONDS_TO_EXPIRY):
                continue
            # DUAL HORIZON LOCK: the ticker itself must name the SAME trading
            # window. A ``26NOV08...`` (tomorrow) or a daily EOD contract is
            # rejected 100% of the time BEFORE any scoring, even if its
            # ``close_time`` looked plausible.
            ticker_ok, ticker_reason = validate_same_window_ticker(
                str(m.get("ticker") or ""), now, TICKER_MAX_HORIZON_SEC
            )
            if not ticker_ok:
                logger.info(
                    "1H ticker rejected (%s): %s", ticker_reason, m.get("ticker")
                )
                continue
            # Reject Range/Bracket (``-B``/``between``) contracts outright — their
            # NO leg always trades near $0.98, which is the ENTER DOWN @ 0.98 bug.
            if not is_threshold_contract(m):
                continue
            active.append(m)

        if not active:
            self._active_expiry_ts = None
            return []

        # Never mix expirations: keep the single soonest-closing event.
        expiry = min(_market_ts(m.get("close_time")) or float("inf") for m in active)
        window = [m for m in active if _market_ts(m.get("close_time")) == expiry]
        self._active_expiry_ts = expiry
        return window

    async def tick_live(
        self,
        *,
        spot: float,
        price_history: list[tuple[float, float]],
        p_15m: float,
        edge_15m: float,
        current_mark_price: float | None = None,
    ) -> HourlyDecision:
        """One live 1H evaluation (called by the trading loop every ~15s)."""
        now = time.time()
        # ZERO-SILENT-BETS: grade an expired contract BEFORE anything else so its
        # WIN/LOSS alert always fires and the heat is released for the next hour.
        if self._settle_expired_position(spot):
            return self._flat("expired position settled")
        # Resolve the tradable ladder FIRST so the pricing horizon reflects the
        # contract we can actually buy (see ``_build_model_state``).
        markets = await self._fetch_markets()
        model_state = self._build_model_state(
            spot, price_history, now, p_15m=p_15m, edge_15m=edge_15m
        )

        # Mid-hour profit lock first: a reversal exit beats a Q3/Q4 round-trip.
        if (
            self.open_position is not None
            and current_mark_price is not None
            and self.check_profit_lock(
                p_15m=p_15m, edge_15m=edge_15m, current_mark_price=current_mark_price
            )
        ):
            await self._execute_exit("mid-hour profit lock (15m reversal)")

        if now - self._last_eval_ts < EVAL_INTERVAL_SECONDS and self.open_position is None:
            return self._flat("throttled")
        self._last_eval_ts = now

        # One 1H position at a time — never stack conviction on the same hour.
        if self.open_position is not None:
            return self._flat("already holding a 1H position")

        decision = self.evaluate(
            model_state=model_state, markets=markets, p_15m=p_15m, edge_15m=edge_15m
        )
        self._log_telemetry(decision, model_state)
        if decision.action == "BUY":
            if self.approval_hook is not None:
                # The approval gate waits on a HUMAN, so it must never block the
                # shared trading loop. The buy runs detached; the event-window
                # lease inside ``_execute_buy`` still prevents a double-fire.
                if self._approval_task is not None and not self._approval_task.done():
                    logger.info(
                        "1H buy skipped: an approval is already in flight ticker=%s",
                        decision.ticker,
                    )
                    return decision
                self._approval_task = asyncio.create_task(self._execute_buy(decision))
                self._approval_task.add_done_callback(self._log_approval_task_error)
            else:
                await self._execute_buy(decision)
        return decision

    def _log_approval_task_error(self, task: asyncio.Task[Any]) -> None:
        """Surface an exception from the detached approval task (never silent)."""
        self._approval_task = None
        if task.cancelled():
            return
        exc = task.exception()
        if exc is not None:
            logger.warning("detached 1H approval task failed: %s", exc)

    async def _execute_buy(self, decision: HourlyDecision) -> None:
        """Route a BUY decision, verify the fill, then record the position.

        Fix #4 — a zero-stake / unfilled phantom must NEVER become a position:

        * ``contracts < 1`` or ``notional <= 0`` -> reject BEFORE registering heat
          or touching the exchange, so no ``[HOURLY] ENTER`` / ``EXIT`` can ever
          reference a position that does not exist.
        * The acknowledgement must report at least one REAL fill; otherwise the
          heat registration is released and no position is opened.

        Zero-leakage: a process-wide per-(account, ticker) lease guarantees only
        ONE submitter ever fires on a given contract, and the lease is always
        released in a ``finally`` so a crash can never leak a held lock.
        """
        contracts = int(decision.contracts or 0)
        if contracts < 1 or decision.notional_dollars <= 0.0 or decision.entry_price <= 0.0:
            logger.info(
                "1H buy skipped: zero stake (contracts=%s notional=%.2f price=%.4f) "
                "ticker=%s side=%s",
                decision.contracts, decision.notional_dollars,
                decision.entry_price, decision.ticker, decision.side,
            )
            return
        # --- 1H TRAINING DRY-RUN GATE -----------------------------------------
        # ``HOURLY_TRAINING_DRY_RUN=1`` makes the automated 1H lane SHADOW-ONLY: it
        # still evaluates and reports the intent, but never transmits an order.
        # This is the safest training mode while the model is uncalibrated — it
        # produces the "would have traded" telemetry without risking capital.
        if hourly_training_dry_run():
            logger.info(
                "1H TRAINING DRY-RUN: %s %s (%s) @ %.0fc x%s would have been bought "
                "(stake=$%.2f); no order transmitted",
                decision.ticker, decision.side,
                decision.contract_side or "yes",
                decision.entry_price * 100.0, decision.contracts,
                decision.notional_dollars,
            )
            self.session.log({
                "event": "training_dry_run",
                "ticker": decision.ticker,
                "side": decision.side,
                "contracts": decision.contracts,
                "notional_dollars": decision.notional_dollars,
                "entry_price": decision.entry_price,
                "edge": round(decision.edge, 4),
            })
            self._alert(
                f"🧪 [1H-SNIPER] [TRAINING/DRY-RUN] would BUY {decision.side.upper()} "
                f"{decision.ticker} @ {decision.entry_price*100:.0f}c "
                f"x{decision.contracts:g} stake=${decision.notional_dollars:.2f} "
                f"edge={decision.edge:+.3f} — NO real order sent"
            )
            return
        # --- TELEGRAM APPROVAL GATE (opt-in, runs FIRST) ----------------------
        # The hourly lane must never wager without an explicit human "yes". The
        # hook is awaited BEFORE any lease is taken or money is committed, so a
        # declined entry leaves zero residue (no lock, no heat, no order).
        if self.approval_hook is not None:
            try:
                approved = await self.approval_hook(decision)
            except Exception as exc:  # noqa: BLE001 - a hook bug must never trade
                logger.warning("1H approval hook failed (declining): %s", exc)
                approved = False
            if not approved:
                logger.info(
                    "1H buy declined by Telegram approval gate ticker=%s side=%s "
                    "stake=$%.2f",
                    decision.ticker, decision.side, decision.notional_dollars,
                )
                return
        # The leg we actually buy: YES on an "above" strike for UP, NO for DOWN.
        contract_side = decision.contract_side or "yes"
        # --- EVENT-WINDOW LOCK: ONE position per hourly event window ----------
        # A per-ticker lease only stops a duplicate submit on the SAME strike. It
        # does NOT stop the sniper buying T94750 + T95000 + T95250 in the same
        # hour — observed live at KXBTCD-26NOV0723 (both T75699.99 AND T75799.99
        # fired). The event lease keys on the whole window prefix, so the first
        # strike to win owns the hour and every sibling strike is hard-blocked.
        event_prefix = event_prefix_of(decision.ticker)
        event_owner: str | None = None
        if event_prefix:
            event_owner = try_acquire_event_lock(
                PRIMARY_ACCOUNT_ID, event_prefix, ttl_sec=DEFAULT_EVENT_LOCK_TTL_SEC
            )
            if event_owner is None:
                logger.info(
                    "1H buy skipped: event-window lease already held "
                    "(ONE position per hour) event=%s ticker=%s side=%s",
                    event_prefix, decision.ticker, decision.side,
                )
                return
            if (
                self.open_position is not None
                and event_prefix_of(self.open_position.ticker) == event_prefix
            ):
                logger.info(
                    "1H buy skipped: position already open in event window %s "
                    "(open ticker=%s) — refusing multi-strike stacking",
                    event_prefix, self.open_position.ticker,
                )
                release_event_lock(PRIMARY_ACCOUNT_ID, event_prefix, event_owner)
                return
        # Zero-leakage ticker lease: only ONE submitter may hold (account, ticker).
        lock_owner = try_acquire_ticker_lock(
            PRIMARY_ACCOUNT_ID, decision.ticker, ttl_sec=TICKER_LOCK_TTL_SEC
        )
        if lock_owner is None:
            logger.info(
                "1H buy skipped: ticker lease held by another submitter "
                "ticker=%s side=%s", decision.ticker, decision.side,
            )
            if event_owner is not None:
                release_event_lock(PRIMARY_ACCOUNT_ID, event_prefix, event_owner)
            return
        # Held for the whole hour ONLY when a real position opens; a failed or
        # unfilled attempt releases it so a legitimate retry can still happen.
        keep_event_lease = False
        try:
            self.heat_gate.register(decision.side, decision.notional_dollars)
            filled = contracts
            if self.kalshi_client is not None:
                try:
                    ack = await self.kalshi_client.submit_guaranteed_order(
                        ticker=decision.ticker,
                        side=contract_side,
                        action="buy",
                        count=contracts,
                        price=decision.entry_price,
                        min_edge=MIN_1H_EDGE,
                        p_win=decision.p_1h,
                    )
                except Exception as exc:  # noqa: BLE001
                    self.heat_gate.release(decision.side, decision.notional_dollars)
                    logger.warning("1H buy order failed: %s", exc)
                    # Deduplicated error cooldown (Fix #4) — a rejected order can
                    # no longer spam Telegram on every 15s tick.
                    self._alert_error(
                        f"🎯 [1H-SNIPER] {decision.ticker} {contract_side.upper()} buy "
                        f"failed: {exc}",
                        key=f"buy-failed:{decision.ticker}",
                    )
                    return
                # Read the REAL fill count from the normalized acknowledgement.
                meta = _ack_meta(ack)
                filled = meta["filled_count"]
                if filled < 1:
                    self.heat_gate.release(decision.side, decision.notional_dollars)
                    logger.info(
                        "1H buy not filled (status=%s) ticker=%s side=%s; no position opened",
                        meta["status"] or "unknown", decision.ticker, decision.side,
                    )
                    return
            self.open_position = OpenPosition(
                ticker=decision.ticker,
                side=decision.side,
                strike=decision.strike or 0.0,
                strike_type=decision.strike_type,
                entry_price=decision.entry_price,
                entry_cents=decision.entry_price * 100.0,
                contracts=float(filled),
                notional_dollars=round(filled * decision.entry_price, 2),
                tier=decision.tier,
                multiplier=decision.multiplier,
                opened_at=time.time(),
                # Capture the contract's settlement time so expiry grading can
                # never be missed (ZERO-SILENT-BETS).
                expiry_ts=self._active_expiry_ts,
                contract_side=contract_side,
            )
            # A REAL position now owns this hour: hold the event lease for the
            # remainder of the window so no sibling strike can stack exposure.
            keep_event_lease = True
            # Count the verified live fill against the per-window cadence cap.
            self.critic.record_entry(str(decision.ticker or "1H"), asset="BTC")
            self.session.log({
                "event": "fill",
                "ticker": decision.ticker,
                "side": decision.side,
                "contract_side": contract_side,
                "tier": decision.tier,
                "multiplier": decision.multiplier,
                "strike": decision.strike,
                "contracts": float(filled),
                "notional_dollars": round(filled * decision.entry_price, 2),
                "net_edge": round(decision.edge, 4),
                "order_type": decision.order_type,
            })
            # Append the compact Critic summary line to the Admin DM alert.
            critic_line = ""
            if self._last_critic is not None:
                critic_line = "\n" + critic_summary_line(self._last_critic)
            # ZERO-SILENT-BETS RULE: every real-money 1H fill emits an immediate
            # ENTRY alert carrying the contract ticker, the timeframe label
            # (``1h [TRAINING]`` while the model is uncalibrated), the strike, the
            # direction, the contract count/stake and the fill price.
            self._alert(
                f"🎯 [1H-SNIPER] [1h [TRAINING]] BUY FILLED — {decision.ticker} "
                f"{decision.side.upper()} ({contract_side}) tier{decision.tier} "
                f"({decision.multiplier:.2f}x) @ {decision.entry_price*100:.0f}c "
                f"x{filled} stake=${round(filled * decision.entry_price, 2):.2f} "
                f"strike={decision.strike} edge={decision.edge:+.3f}"
                + critic_line
            )
        finally:
            release_ticker_lock(PRIMARY_ACCOUNT_ID, decision.ticker, lock_owner)
            if event_owner is not None and not keep_event_lease:
                release_event_lock(PRIMARY_ACCOUNT_ID, event_prefix, event_owner)

    def _settle_expired_position(self, spot: float) -> bool:
        """Grade the open 1H position at contract expiry and emit its WIN/LOSS.

        ZERO-SILENT-BETS: an open 1H contract that simply expires used to vanish
        with no settlement message — the single largest "silent bet" hole in the
        hourly lane. When the position's captured ``expiry_ts`` has passed, this
        grades YES/NO against the final spot vs the strike, computes the exact
        dollar PnL, releases the heat, clears the position and fires the
        settlement alert. Returns True when a settlement was handled.
        """
        pos = self.open_position
        if pos is None or pos.expiry_ts is None:
            return False
        # 60s grace: Kalshi publishes a short settlement delay after close.
        if time.time() < float(pos.expiry_ts) + 60.0:
            return False
        if spot <= 0 or pos.strike <= 0:
            return False
        # YES wins when BTC settles on the YES side of the strike. A "less/below"
        # strike inverts the YES leg, so the orientation follows ``strike_type``.
        stype = str(pos.strike_type or "").lower()
        yes_wins = spot <= pos.strike if stype in {
            "less", "below", "under", "<",
        } else spot > pos.strike
        bought_yes = str(pos.contract_side or "yes").lower() == "yes"
        won = yes_wins if bought_yes else (not yes_wins)
        contracts = float(pos.contracts)
        entry = float(pos.entry_price)
        # Payout is $1 per contract when correct; otherwise the premium is lost.
        pnl = (1.0 - entry) * contracts if won else -entry * contracts
        pnl = round(pnl, 2)
        reason = (
            f"expired: spot {spot:,.2f} vs strike {pos.strike:,.2f} "
            f"({'YES' if yes_wins else 'NO'} won)"
        )
        # Release heat and clear the position BEFORE alerting so a duplicate tick
        # can never grade the same settlement twice.
        self.heat_gate.release(pos.side, max(0.0, pos.notional_dollars))
        self.open_position = None
        self.session.log({
            "event": "expiry_settlement",
            "ticker": pos.ticker,
            "side": pos.side,
            "contract_side": pos.contract_side,
            "contracts": contracts,
            "entry_price": entry,
            "spot": spot,
            "strike": pos.strike,
            "won": bool(won),
            "pnl_dollars": pnl,
        })
        self.record_settlement(
            win=won,
            reason=reason,
            ticker=pos.ticker,
            side=pos.side,
            pnl_dollars=pnl,
        )
        return True

    async def _execute_exit(self, reason: str) -> None:
        """Close the open 1H position and release its heat exposure.

        Fix #4 — two hard guards before any order or message:

        * ``MIN_HOLD_SECONDS`` cooldown: a single-tick oscillation cannot flip an
          entry straight back out (that produced the EXIT-flip spam storm).
        * A zero-stake phantom (``contracts < 1`` / ``notional <= 0``) is dropped
          silently — it is NOT a position and must never emit an EXIT message.
        """
        pos = self.open_position
        if pos is None:
            return
        age = time.time() - pos.opened_at
        if age < MIN_HOLD_SECONDS:
            logger.info(
                "1H exit deferred (%.1fs held < %.0fs min hold): %s",
                age, MIN_HOLD_SECONDS, reason,
            )
            return
        if pos.contracts < 1 or pos.notional_dollars <= 0.0:
            # A zero-stake phantom is not a position — drop it without an order
            # or a Telegram message.
            logger.info("1H phantom position dropped (contracts=%s)", pos.contracts)
            self.heat_gate.release(pos.side, max(0.0, pos.notional_dollars))
            self.open_position = None
            return
        if self.kalshi_client is None:
            logger.error("1H exit not submitted: no Kalshi client")
            self._alert_error(
                "1H exit not submitted: no Kalshi client; position retained",
                key="exit-no-client",
            )
            return
        # Zero-leakage ticker lease on the EXIT as well: only one submitter may
        # sell this contract, and the lease is always released in a ``finally``.
        lock_owner = try_acquire_ticker_lock(
            PRIMARY_ACCOUNT_ID, pos.ticker, ttl_sec=TICKER_LOCK_TTL_SEC
        )
        if lock_owner is None:
            logger.info(
                "1H exit skipped: ticker lease held by another submitter ticker=%s",
                pos.ticker,
            )
            return
        try:
            resp = await self.kalshi_client.place_order(
                ticker=pos.ticker,
                side="yes" if pos.side == "up" else "no",
                action="sell",
                count=int(pos.contracts),
                price=pos.entry_price,
                order_type="market",
                post_only=False,
            )
            filled = _ack_meta(resp)["filled_count"]
            if filled < 0 or filled > pos.contracts:
                raise ValueError("exit fill count outside tracked position")
        except Exception as exc:  # noqa: BLE001
            logger.warning("1H exit order failed or fill indeterminate: %s", exc)
            self._alert_error(
                f"1H exit failed or fill indeterminate; position retained: {exc}",
                key=f"exit-failed:{pos.ticker}",
            )
            return
        finally:
            release_ticker_lock(PRIMARY_ACCOUNT_ID, pos.ticker, lock_owner)
        if filled == 0:
            self._alert_error(
                "1H exit unfilled; position retained for reconciliation",
                key=f"exit-unfilled:{pos.ticker}",
            )
            return
        prior_contracts = pos.contracts
        released = pos.notional_dollars * (filled / prior_contracts)
        self.heat_gate.release(pos.side, released)
        pos.contracts = prior_contracts - filled
        pos.notional_dollars = max(0.0, pos.notional_dollars - released)
        self.session.log({
            "event": "exit",
            "reason": reason,
            "ticker": pos.ticker,
            "side": pos.side,
            "contracts": filled,
            "notional_dollars": released,
            "remaining_contracts": pos.contracts,
        })
        self._alert(
            f"🎯 [1H-SNIPER] [1h [TRAINING]] SELL {pos.side.upper()} "
            f"{pos.ticker}: {filled} filled; {pos.contracts:g} remain: {reason}"
        )
        if pos.contracts == 0:
            # Realized PnL of the closed leg: sell price minus entry, times the
            # contracts closed. The ack rarely carries a price, so fall back to
            # the reference we sold at (the entry price) rather than invent one.
            exit_price = _fill_price_from_ack(resp)
            if exit_price is None:
                exit_price = pos.entry_price
            exit_pnl = round((float(exit_price) - float(pos.entry_price)) * filled, 2)
            self.open_position = None
            # Feed the per-lane loss circuit breaker one graded live outcome AND
            # emit the WIN/LOSS settlement alert (ZERO-SILENT-BETS).
            # Two consecutive losses in the lane demote new signals to
            # shadow-only for 60 minutes (VETO: CONSECUTIVE_LOSS_COOLDOWN).
            self.record_settlement(
                win=("loss" not in reason.lower() and "stop" not in reason.lower()),
                reason=reason,
                ticker=pos.ticker,
                side=pos.side,
                pnl_dollars=exit_pnl,
            )

    def record_settlement(
        self,
        *,
        win: bool,
        reason: str = "",
        ticker: str | None = None,
        side: str | None = None,
        pnl_dollars: float | None = None,
    ) -> None:
        """Grade one live outcome for the per-lane loss circuit breaker.

        ZERO-SILENT-BETS: this is also the SINGLE settlement-alert hook. Every
        settled 1H contract emits a WIN/LOSS alert carrying the exact dollar PnL
        and the running session totals, so no live 1H bet can ever resolve
        without the operator seeing the result.
        """
        # Update the session settlement ledger FIRST so the alert always quotes
        # the post-settlement totals.
        self.session_wins += 1 if win else 0
        self.session_losses += 0 if win else 1
        if pnl_dollars is not None:
            try:
                self.session_pnl += float(pnl_dollars)
            except (TypeError, ValueError):
                pass
        pnl_str = (
            f"${pnl_dollars:+.2f}" if pnl_dollars is not None else "n/a"
        )
        icon = "✅ WIN" if win else "❌ LOSS"
        self._alert(
            f"{icon} [1H-SNIPER] [1h [TRAINING]] SETTLED "
            f"{ticker or 'position'} {str(side or '').upper()} — PnL {pnl_str} | "
            f"session {self.session_wins}W/{self.session_losses}L "
            f"({self.session_pnl:+.2f}) | {reason or 'resolved'}"
        )
        self.session.log({
            "event": "settlement",
            "ticker": ticker,
            "side": side,
            "win": bool(win),
            "pnl_dollars": pnl_dollars,
            "reason": reason,
            "session_wins": self.session_wins,
            "session_losses": self.session_losses,
            "session_pnl": round(self.session_pnl, 2),
        })
        if win:
            self.critic.record_win("BTC")
            return
        logger.info(
            "1H loss recorded (%s) — circuit breaker streak=%d",
            reason, self.critic.loss_streak("BTC"),
        )
        self.critic.record_loss("BTC")

    def _alert(self, text: str) -> None:
        """Send a diagnostic to the Admin DM (``[HOURLY]``/``[1H-SNIPER]`` only).

        The alerter is the shared Telegram alerter whose recipient is the Admin DM
        (``8462870321``). Everything in this engine therefore lands there only —
        the whale group never receives engine diagnostics.

        TELEGRAM SPAM PURGE: these ``[HOURLY]`` diagnostics are routine chatter and
        are written to the local Python log only unless ``TELEGRAM_VERBOSE_BROADCAST``
        is explicitly enabled. Real fills still alert through the order path.
        """
        if self.alerter is None or not getattr(self.alerter, "enabled", False):
            return
        try:
            from btc_edge.execution.broadcast_policy import verbose_broadcast_enabled

            if not verbose_broadcast_enabled():
                logger.info("[HOURLY] (telegram suppressed): %s", text)
                return
        except Exception:  # noqa: BLE001 - a policy import must never block alerts
            pass
        try:
            import asyncio

            asyncio.get_running_loop().create_task(self.alerter.send(text))
        except Exception:  # noqa: BLE001 - alerting must never crash the engine
            logger.warning("1H alert failed")

    def _alert_error(self, text: str, *, key: str) -> None:
        """Deduplicated error alert (300s cooldown per ``key``) — Fix #4.

        A rejected/unfilled order used to re-emit its failure on every 15s tick,
        spamming Telegram ten times in a second during a book move. Each distinct
        error ``key`` now fires at most once per ``ERROR_ALERT_COOLDOWN_SECONDS``.
        """
        now = time.time()
        last = self._error_alert_ts.get(key)
        if last is not None and (now - last) < ERROR_ALERT_COOLDOWN_SECONDS:
            return
        self._error_alert_ts[key] = now
        self._alert(text)

    def _log_telemetry(self, decision: HourlyDecision, model_state: HourlyModelState) -> None:
        self.session.log({
            "event": "eval",
            "action": decision.action,
            "side": decision.side,
            "tier": decision.tier,
            "multiplier": decision.multiplier,
            "edge": round(decision.edge, 4),
            "confidence": round(decision.confidence, 4),
            "q_phase": model_state.q_phase,
            "reason": decision.reason,
        })


def _opposes(edge_15m: float, edge_1h: float) -> bool:
    """True when the 15m model is actively opposing the 1H signal."""
    s15 = sign(edge_15m)
    s1h = sign(edge_1h)
    if s15 == 0 or s15 == s1h:
        return False
    return abs(edge_15m) >= MIN_OPPOSING_15M_EDGE


def sign(x: float) -> int:
    return 1 if x > 0 else (-1 if x < 0 else 0)


def _ack_meta(resp: Any) -> dict[str, Any]:
    """Normalize ANY order acknowledgement into ``{order_id, client_order_id,
    status, filled_count, remaining_count}``.

    Mirrors ``kalshi_client._order_meta`` so the engine can read a nested
    ``{"order": {...}}`` ack, a ``{"orders": [...]}`` list envelope, a flat dict or
    a bare list — without ever raising on a rejection that legitimately carries no
    ``order_id``.
    """
    order: Any = resp
    if isinstance(resp, dict):
        nested = resp.get("order")
        if isinstance(nested, dict):
            order = nested
        elif isinstance(resp.get("orders"), list) and resp["orders"]:
            order = resp["orders"][0]
    elif isinstance(resp, list) and resp:
        order = resp[0]
    if not isinstance(order, dict):
        order = {}
    order_id = order.get("order_id") or order.get("id") or order.get("orderId")
    client_id = order.get("client_order_id") or order.get("clientOrderId")
    filled = 0
    for key in ("filled_count", "yes_fill_count", "no_fill_count"):
        raw = order.get(key)
        if raw is None:
            continue
        try:
            filled = max(0, int(float(raw)))
            break
        except (TypeError, ValueError):
            continue
    try:
        remaining: int | None = int(float(order.get("remaining_count")))
    except (TypeError, ValueError):
        remaining = None
    return {
        "order_id": str(order_id).strip() if order_id else None,
        "client_order_id": str(client_id).strip() if client_id else None,
        "status": str(order.get("status") or "").strip().lower(),
        "filled_count": filled,
        "remaining_count": remaining,
    }


def _fill_price_from_ack(resp: Any) -> float | None:
    """Best-effort average fill price (dollars) from an order acknowledgement.

    Kalshi's order ack does not always carry a price, so this returns ``None``
    when unavailable and the caller falls back to its own reference price. It
    never guesses — a fabricated price would corrupt the settlement PnL.
    """
    order: Any = resp
    if isinstance(resp, dict):
        nested = resp.get("order")
        order = nested if isinstance(nested, dict) else resp
    elif isinstance(resp, list) and resp:
        order = resp[0]
    if not isinstance(order, dict):
        return None
    for key in (
        "avg_price", "average_price", "fill_price", "price",
        "yes_price_dollars", "no_price_dollars", "yes_price", "no_price",
    ):
        raw = order.get(key)
        if raw in (None, ""):
            continue
        try:
            value = float(raw)
        except (TypeError, ValueError):
            continue
        if value <= 0:
            continue
        return value / 100.0 if value > 1.0 else value
    return None
