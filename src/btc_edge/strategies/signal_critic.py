"""Pre-trade signal critic — six structural laws enforced before any bet.

The critic is a *deterministic* pre-trade structure filter. It runs immediately
before order placement in the 1h Sniper lane (``hourly_sniper_engine``) and the
15m crypto lane (``trading_loop``), and answers one question: *is this a clean,
structured setup, or a low-quality / over-traded / chop-conflicted bet?*

The six laws, each independently scored into a 0-100 structural score:

1. **Spread & liquidity** — ``side_ask - side_bid`` must be ``<= 5c``. A wide
   book manufactures theoretical edge that is lost instantly on entry.
2. **Tighter tradable sweet-spot band** — the chosen-side ask must sit inside
   ``[0.35, 0.72]``: no ``< 0.35`` low-probability tail gambles and no
   ``> 0.72`` poor reward-to-risk entries.
3. **Volatility-adjusted strike distance** — with
   ``sigma_rem = sigma_1m * sqrt(max(1.0, t_rem / 60.0))``, an OTM strike that
   needs more than ``1.20 * sigma_rem`` to get in-the-money is rejected, and a
   fragile ITM strike (spot within ``0.20 * sigma_1m`` of the strike) is rejected
   while short-term momentum runs against the position.
4. **Multi-timeframe & order-flow alignment** — because Kalshi settles on the
   60-second CF Benchmarks BRTI TWAP, a 1-minute spike signal is vetoed when the
   5-minute trend slope **and** the order-flow imbalance (OFI) both disagree with
   the trade direction (``VETO: MTF_CHOP_CONFLICT``).
5. **Brain-bucket veto** — ``brain_lane.evaluate_signal(signal,
   mode="CONVICTION_FILTER")``; a candidate bucket with a negative historical
   after-fee Wilson lower-bound EV and ``min_samples >= 25`` vetoes the entry
   (``VETO: NEGATIVE_BRAIN_BUCKET``).
6. **Per-hour cadence & loss circuit breaker** — at most **one** live entry per
   contract window per asset (never three separate bets into the same hourly
   window), and **2 consecutive live losses** in a lane trigger a **60-minute**
   cooldown that demotes signals to shadow-only
   (``VETO: CONSECUTIVE_LOSS_COOLDOWN``).

Calibrated edge floor: when all six laws pass and ``score >= 75/100``, an entry
is allowed at ``net_edge >= 0.065`` (6.5c after fees) — so the bot trades clean,
structured setups instead of sitting permanently flat waiting for 8.5c on
illiquid strikes.

This module never places an order and never touches the network.
"""
from __future__ import annotations

import math
import time
from dataclasses import dataclass
from types import SimpleNamespace
from typing import Any

# ---------------------------------------------------------------------------
# Tunables — the six structural laws
# ---------------------------------------------------------------------------
MAX_SPREAD_FRACTION = 0.05          # law 1: 5c max spread on the chosen side
CRITIC_MIN_PRICE = 0.35             # law 2: no < 0.35 low-probability tail gambles
CRITIC_MAX_PRICE = 0.72             # law 2: no > 0.72 poor reward-to-risk entries
MAX_OTM_SIGMA = 1.20                # law 3: OTM strike must be <= 1.20 sigma_rem out
FRAGILE_SIGMA = 0.20                # law 3: ITM within 0.20 sigma_1m is fragile
MTF_MIN_MAGNITUDE = 0.05            # law 4: |trend|/|ofi| under this is pure noise
MIN_CRITIC_SCORE = 75               # law 5: 75/100 weighted structural score
CALIBRATED_EDGE_FLOOR = 0.065       # law 6: 6.5c net edge when all six pass
MAX_ENTRIES_PER_WINDOW = 1          # law 6: one live entry per window per asset
CONSECUTIVE_LOSS_LIMIT = 2          # law 6: 2 consecutive losses -> cooldown
LOSS_COOLDOWN_SECONDS = 60 * 60.0   # law 6: 60-minute cooldown


def tuned_edge_floor() -> float:
    """The auto-tuner's calibrated net-edge floor, else the 6.5c default.

    The auto-tuner writes ``data/tuned_params.json`` daily (``min_edge``, net of
    the Kalshi fee). This helper reads that value so the critic's edge law stays in
    sync with the auto-tuner's calibration — ONE knob controls the entry edge across
    the guard AND the critic. Clamped to ``[0.03, 0.12]`` (the auto-tuner's own
    bounds); falls back to :data:`CALIBRATED_EDGE_FLOOR` when the file is absent.
    """
    try:
        from btc_edge.strategies.altcoin_gate import _read_tuned_params

        value = _read_tuned_params().get("min_edge")
        if value is not None:
            return max(0.03, min(0.12, float(value)))
    except Exception:  # noqa: BLE001 - a missing file keeps the calibrated default
        pass
    return CALIBRATED_EDGE_FLOOR
BRAIN_MIN_SAMPLES = 25              # law 5: bucket must have >= 25 resolved tickets

# Veto codes — stable strings so the audit log / tests can assert on them.
VETO_WIDE_SPREAD = "VETO: WIDE_SPREAD"
VETO_PRICE_BAND = "VETO: PRICE_BAND"
VETO_OTM_DISTANCE = "VETO: OTM_DISTANCE"
VETO_FRAGILE_ITM = "VETO: FRAGILE_ITM"
VETO_MTF_CHOP_CONFLICT = "VETO: MTF_CHOP_CONFLICT"
VETO_NEGATIVE_BRAIN_BUCKET = "VETO: NEGATIVE_BRAIN_BUCKET"
VETO_PER_HOUR_CADENCE = "VETO: PER_HOUR_CADENCE"
VETO_CONSECUTIVE_LOSS_COOLDOWN = "VETO: CONSECUTIVE_LOSS_COOLDOWN"
VETO_EDGE_BELOW_FLOOR = "VETO: EDGE_BELOW_FLOOR"

# Score budget per law (sums to exactly 100).
POINTS_SPREAD = 20
POINTS_PRICE = 20
POINTS_DISTANCE = 20
POINTS_MTF = 20
POINTS_BRAIN = 15
POINTS_CADENCE = 5


def _sign(value: Any) -> int:
    """Sign of ``value`` as -1 / 0 / +1 without raising on junk input."""
    try:
        v = float(value)
    except (TypeError, ValueError):
        return 0
    if v > 0:
        return 1
    if v < 0:
        return -1
    return 0


def side_direction(side: str) -> int:
    """+1 for an UP/YES/above trade, -1 for a DOWN/NO/below trade."""
    s = str(side or "").strip().lower()
    if s in ("down", "no", "below", "short", "put", "under"):
        return -1
    return 1


def expected_remaining_sigma(sigma_1m: float, t_rem: float) -> float:
    """``sigma_rem = sigma_1m * sqrt(max(1.0, t_rem / 60.0))``.

    ``sigma_1m`` is the per-minute sigma of the underlying (fraction), so scaling
    by ``sqrt(minutes)`` gives the expected remaining move to settlement. The
    ``max(1.0, ...)`` floor keeps a sub-minute horizon from collapsing the band
    to zero (which would reject every strike as "too far").
    """
    try:
        s = max(0.0, float(sigma_1m))
    except (TypeError, ValueError):
        s = 0.0
    try:
        t = max(0.0, float(t_rem))
    except (TypeError, ValueError):
        t = 0.0
    return s * math.sqrt(max(1.0, t / 60.0))


@dataclass(frozen=True)
class CriticResult:
    """Outcome of the six-law structural critique for one candidate entry."""

    allow: bool
    score: int
    veto: str | None
    reason: str
    spread_cents: float
    tte_minutes: float
    net_edge: float
    mtf_aligned: bool
    dist_sigma: float
    checks: tuple[str, ...] = ()

    @property
    def summary(self) -> str:
        """Compact one-line summary for the Admin DM trade alert."""
        return critic_summary_line(self)


def critic_summary_line(result: CriticResult) -> str:
    """One-line Critic summary embedded in the Admin DM alert.

    Format::

        🧠 Critic: 84/100 | TTE: 32m | Spread: 2c | NetEdge: +7.1% | MTF: Aligned | Dist: 0.45σ
    """
    mtf = "Aligned" if result.mtf_aligned else "Chop"
    return (
        f"🧠 Critic: {result.score}/100 | TTE: {result.tte_minutes:.0f}m | "
        f"Spread: {result.spread_cents:.0f}c | NetEdge: {result.net_edge * 100:+.1f}% | "
        f"MTF: {mtf} | Dist: {result.dist_sigma:.2f}σ"
    )


class SignalCriticGate:
    """Stateful six-law pre-trade critic shared by the 1h and 15m lanes.

    The gate is deliberately *fail-open on missing inputs* (an absent order book
    or an unknown volatility estimate awards the law's points rather than
    blocking) but *hard-vetoes* on every structural violation it can measure.
    Callers must call :meth:`record_entry` after a verified fill and
    :meth:`record_win` / :meth:`record_loss` on settlement so the per-window
    cadence cap and the consecutive-loss circuit breaker stay accurate.
    """

    def __init__(
        self,
        *,
        max_spread_fraction: float = MAX_SPREAD_FRACTION,
        min_price: float = CRITIC_MIN_PRICE,
        max_price: float = CRITIC_MAX_PRICE,
        max_otm_sigma: float = MAX_OTM_SIGMA,
        fragile_sigma: float = FRAGILE_SIGMA,
        min_score: int = MIN_CRITIC_SCORE,
        min_edge: float = CALIBRATED_EDGE_FLOOR,
        max_entries_per_window: int = MAX_ENTRIES_PER_WINDOW,
        consecutive_loss_limit: int = CONSECUTIVE_LOSS_LIMIT,
        loss_cooldown_seconds: float = LOSS_COOLDOWN_SECONDS,
        brain_mode: str = "CONVICTION_FILTER",
        brain_min_samples: int = BRAIN_MIN_SAMPLES,
        brain_buckets: dict[str, Any] | None = None,
        ledger_path: str | None = None,
        brain_enabled: bool = True,
    ) -> None:
        self.max_spread_fraction = float(max_spread_fraction)
        self.min_price = float(min_price)
        self.max_price = float(max_price)
        self.max_otm_sigma = float(max_otm_sigma)
        self.fragile_sigma = float(fragile_sigma)
        self.min_score = int(min_score)
        self.min_edge = float(min_edge)
        self.max_entries_per_window = int(max_entries_per_window)
        self.consecutive_loss_limit = int(consecutive_loss_limit)
        self.loss_cooldown_seconds = float(loss_cooldown_seconds)
        self.brain_mode = str(brain_mode or "CONVICTION_FILTER").upper()
        self.brain_min_samples = int(brain_min_samples)
        self._brain_buckets = brain_buckets
        self._ledger_path = ledger_path
        self.brain_enabled = bool(brain_enabled)
        # --- mutable lane state (per gate instance / per lane) --------------
        self._entries: dict[str, int] = {}
        self._loss_streak: dict[str, int] = {}
        self._cooldown_until: dict[str, float] = {}
        self._buckets_loaded_at = 0.0
        self._buckets_cache: dict[str, Any] | None = None

    # -- law 5: brain lane ---------------------------------------------------
    def _load_buckets(self, now: float) -> dict[str, Any] | None:
        """Resolved-ticket buckets, cached for 120s (the ledger read is I/O)."""
        if self._brain_buckets is not None:
            return self._brain_buckets
        if self._buckets_cache is not None and (now - self._buckets_loaded_at) < 120.0:
            return self._buckets_cache
        try:
            from btc_edge.brain.brain_lane import build_buckets, load_resolved_tickets

            rows = (
                load_resolved_tickets()
                if self._ledger_path is None
                else load_resolved_tickets(self._ledger_path)
            )
            self._buckets_cache = build_buckets(rows)
            self._buckets_loaded_at = now
        except Exception:  # noqa: BLE001 - a ledger read must never block a trade
            self._buckets_cache = None
        return self._buckets_cache

    def _brain_verdict(self, signal: Any, now: float) -> Any | None:
        if not self.brain_enabled or signal is None:
            return None
        buckets = self._load_buckets(now)
        if buckets is None:
            return None
        try:
            from btc_edge.brain.brain_lane import evaluate_signal

            return evaluate_signal(signal, mode=self.brain_mode, buckets=buckets)
        except Exception:  # noqa: BLE001 - brain lane must never block a trade
            return None

    # -- law 6: cadence + consecutive-loss circuit breaker --------------------
    def entries_in_window(self, window_key: str) -> int:
        """How many live entries have already fired in this contract window."""
        return int(self._entries.get(str(window_key), 0))

    def is_cooling_down(self, asset: str | None, now: float | None = None) -> bool:
        """True while the lane is demoted to shadow-only after consecutive losses."""
        key = str(asset or "").upper()
        until = self._cooldown_until.get(key)
        if not key or until is None:
            return False
        return (time.time() if now is None else float(now)) < until

    def cooldown_remaining(self, asset: str | None, now: float | None = None) -> float:
        """Seconds left in the consecutive-loss cooldown for ``asset``."""
        until = self._cooldown_until.get(str(asset or "").upper())
        if until is None:
            return 0.0
        return max(0.0, until - (time.time() if now is None else float(now)))

    def loss_streak(self, asset: str | None) -> int:
        return int(self._loss_streak.get(str(asset or "").upper(), 0))

    def record_entry(
        self, window_key: str | None, asset: str | None = None, now: float | None = None
    ) -> None:
        """Count a VERIFIED live fill against the per-window cadence cap."""
        del now
        if window_key:
            key = str(window_key)
            self._entries[key] = self.entries_in_window(key) + 1
        if asset:
            # A fresh entry resets the asset's streak only after a win; the streak
            # itself is driven by ``record_loss`` / ``record_win``.
            _ = str(asset).upper()

    def record_loss(self, asset: str | None = None, now: float | None = None) -> None:
        """Record one live loss; 2 in a row trip the 60-minute cooldown."""
        stamp = time.time() if now is None else float(now)
        key = str(asset or "BTC").upper()
        streak = self._loss_streak.get(key, 0) + 1
        if streak >= self.consecutive_loss_limit:
            self._cooldown_until[key] = stamp + self.loss_cooldown_seconds
            streak = 0
        self._loss_streak[key] = streak

    def record_win(self, asset: str | None = None, now: float | None = None) -> None:
        """Record one live win — clears the streak and lifts the cooldown."""
        del now
        key = str(asset or "BTC").upper()
        self._loss_streak[key] = 0
        self._cooldown_until.pop(key, None)

    def reset(self) -> None:
        """Clear all lane state (window counters, streaks, cooldowns, buckets)."""
        self._entries.clear()
        self._loss_streak.clear()
        self._cooldown_until.clear()
        self._buckets_loaded_at = 0.0
        self._buckets_cache = None

    # -- the six structural laws --------------------------------------------
    def critique(
        self,
        *,
        ticker: str = "",
        side: str = "up",
        side_ask: float,
        side_bid: float | None = None,
        spot: float | None = None,
        strike: float | None = None,
        sigma_1m: float | None = None,
        sigma_1h: float | None = None,
        t_rem: float = 0.0,
        p_side: float | None = None,
        net_edge: float | None = None,
        trend_1m: float = 0.0,
        trend_5m: float = 0.0,
        ofi: float = 0.0,
        window_key: str | None = None,
        asset: str | None = None,
        now: float | None = None,
        signal: Any = None,
    ) -> CriticResult:
        """Run all six structural laws and return one allow/veto verdict.

        Every law is evaluated independently so the returned ``score`` reflects
        how much clean structure the setup has, while the *first* failing law
        (in spec order) supplies the veto code and the audit-log reason.
        """
        del ticker
        stamp = time.time() if now is None else float(now)
        direction = side_direction(side)
        ask = float(side_ask)
        horizon = max(0.0, float(t_rem or 0.0))

        # ---- law 1: spread & liquidity -------------------------------------
        spread: float | None = None
        if side_bid is not None:
            spread = max(0.0, ask - float(side_bid))
        spread_cents = round((spread or 0.0) * 100.0, 1)
        ok_spread = spread is None or spread <= self.max_spread_fraction
        r_spread = (
            f"spread {spread_cents:.0f}c > {self.max_spread_fraction * 100:.0f}c max"
        )

        # ---- law 2: tighter tradable sweet-spot band -----------------------
        ok_price = self.min_price <= ask <= self.max_price
        r_price = (
            f"side ask {ask:.2f} outside [{self.min_price:.2f}, {self.max_price:.2f}]"
        )

        # ---- law 3: volatility-adjusted strike distance --------------------
        sigma = float(sigma_1m if sigma_1m is not None else (sigma_1h or 0.0))
        sigma_rem = expected_remaining_sigma(sigma, horizon)
        dist_sigma = 0.0
        ok_distance = True
        r_distance = ""
        if spot and strike and float(spot) > 0 and float(strike) > 0 and sigma_rem > 0:
            spot_f, strike_f = float(spot), float(strike)
            dist_frac = abs(spot_f - strike_f) / spot_f
            dist_sigma = dist_frac / sigma_rem
            otm = (strike_f > spot_f) if direction > 0 else (strike_f < spot_f)
            if otm and dist_sigma > self.max_otm_sigma:
                ok_distance = False
                r_distance = f"OTM strike {dist_sigma:.2f}σ > {self.max_otm_sigma:.2f}σ"
            elif not otm and sigma > 0 and dist_frac < self.fragile_sigma * sigma:
                against = (direction > 0 and _sign(trend_5m) < 0) or (
                    direction < 0 and _sign(trend_5m) > 0
                )
                if against:
                    ok_distance = False
                    r_distance = (
                        f"fragile ITM ({dist_frac:.5f} < {self.fragile_sigma:.2f}σ_1m) "
                        "with momentum against"
                    )

        # ---- law 4: multi-timeframe + order-flow alignment ------------------
        mtf_aligned = not (
            _sign(trend_5m) * direction < 0
            and abs(float(trend_5m)) >= MTF_MIN_MAGNITUDE
            and _sign(ofi) * direction < 0
            and abs(float(ofi)) >= MTF_MIN_MAGNITUDE
        )
        r_mtf = f"5m trend {float(trend_5m):+.2f} + OFI {float(ofi):+.2f} both oppose"

        # ---- law 5: brain-bucket veto --------------------------------------
        ok_brain = True
        r_brain = ""
        verdict = self._brain_verdict(signal, stamp)
        if verdict is not None and not getattr(verdict, "allow", True):
            ok_brain = False
            r_brain = f"brain bucket: {getattr(verdict, 'reason', 'negative EV')}"

        # ---- law 6: cadence + consecutive-loss circuit breaker -------------
        entries = self.entries_in_window(window_key) if window_key else 0
        ok_cadence = entries < self.max_entries_per_window
        r_cadence = f"{entries} entry already live in {window_key}"
        ok_cooldown = not self.is_cooling_down(asset, stamp)
        r_cooldown = (
            f"{str(asset or '').upper()} in 60m cooldown after "
            f"{self.consecutive_loss_limit} consecutive losses "
            f"({self.cooldown_remaining(asset, stamp) / 60.0:.0f}m left)"
        )

        # ---- calibrated edge floor -----------------------------------------
        if net_edge is None:
            fee = 0.07 * ask * (1.0 - ask)
            edge = (float(p_side) - ask - fee) if p_side is not None else 0.0
        else:
            edge = float(net_edge)
        ok_edge = edge >= self.min_edge
        r_edge = f"net edge {edge * 100:+.1f}c < {self.min_edge * 100:.1f}c floor"

        checks: tuple[str, ...] = tuple(
            name
            for name, ok in (
                ("spread", ok_spread),
                ("price", ok_price),
                ("distance", ok_distance),
                ("mtf", mtf_aligned),
                ("brain", ok_brain),
                ("cadence", ok_cadence and ok_cooldown),
            )
            if ok
        )
        score = sum(
            points
            for ok, points in (
                (ok_spread, POINTS_SPREAD),
                (ok_price, POINTS_PRICE),
                (ok_distance, POINTS_DISTANCE),
                (mtf_aligned, POINTS_MTF),
                (ok_brain, POINTS_BRAIN),
                (ok_cadence and ok_cooldown, POINTS_CADENCE),
            )
            if ok
        )
        score = max(0, min(100, score))

        # First failing law (in spec order) supplies the veto code + reason.
        dist_code = VETO_OTM_DISTANCE if "OTM" in r_distance else VETO_FRAGILE_ITM
        veto: str | None = None
        reason = ""
        for code, text, ok in (
            (VETO_WIDE_SPREAD, r_spread, ok_spread),
            (VETO_PRICE_BAND, r_price, ok_price),
            (dist_code, r_distance, ok_distance),
            (VETO_MTF_CHOP_CONFLICT, r_mtf, mtf_aligned),
            (VETO_NEGATIVE_BRAIN_BUCKET, r_brain, ok_brain),
            (VETO_PER_HOUR_CADENCE, r_cadence, ok_cadence),
            (VETO_CONSECUTIVE_LOSS_COOLDOWN, r_cooldown, ok_cooldown),
            (VETO_EDGE_BELOW_FLOOR, r_edge, ok_edge),
        ):
            if not ok:
                veto, reason = code, text
                break

        allow = veto is None and score >= self.min_score
        if veto is None and not allow:
            reason = f"structural score {score}/100 < {self.min_score}/100"
        return CriticResult(
            allow=allow,
            score=score,
            veto=veto,
            reason=reason,
            spread_cents=spread_cents,
            tte_minutes=horizon / 60.0,
            net_edge=edge,
            mtf_aligned=mtf_aligned,
            dist_sigma=dist_sigma,
            checks=checks,
        )


def signal_for(ticker: str, asset: str | None = None, raw_text: str = "hourly") -> Any:
    """Build the minimal signal object ``brain_lane.evaluate_signal`` expects.

    ``brain_lane`` only reads ``ticker`` / ``asset`` / ``raw_text`` off the
    signal, so a ``SimpleNamespace`` is sufficient and avoids importing the
    heavyweight ``KingsSignal`` dataclass into the execution path.
    """
    return SimpleNamespace(
        ticker=str(ticker or ""),
        asset=(str(asset).upper() if asset else None),
        raw_text=str(raw_text or ""),
    )
