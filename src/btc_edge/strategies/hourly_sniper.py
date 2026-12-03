"""Isolated Hourly Sniper strategy lane (EST-window-gated Kalshi hourly BTC).

A risk-bounded lane that only activates on the 3 PM and 5 PM Eastern settlement
windows for Kalshi hourly BTC binary contracts. It reuses the shared feature stack
(``MarketContext``), the shared execution router + safety module, and the shared
Kelly allocator — it never re-implements sizing, fee models, or the kill-switch.

Paper-first by design: even with ``enabled=True`` the lane emits decisions that the
router only turns into live orders when ``trading.mode == "live"`` AND
``ALLOW_LIVE_TRADING == "TRUE"``.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any
from zoneinfo import ZoneInfo

from btc_edge.backtest.fee_models import kalshi_taker_fee
from btc_edge.config import HourlyConfig
from btc_edge.strategies.altcoin_gate import altcoin_entry_guard
from btc_edge.strategies.base import MarketContext, Strategy, StrategyDecision

logger = logging.getLogger(__name__)

STRATEGY_ID = "hourly_sniper"
EST_TZ = "America/New_York"
HOUR_SECONDS = 3600.0

# Fix #4 — never open a zero-stake phantom position and never flip an entry out
# on the very next tick. Both produced the ENTER/EXIT spam loop.
MIN_HOLD_SECONDS = 30.0
ERROR_ALERT_COOLDOWN_SECONDS = 300.0

# Strict side-price band: a directional leg at 0.98 / 0.02 cannot carry edge.
SIDE_PRICE_MIN = 0.30
SIDE_PRICE_MAX = 0.80


def _fee_per_contract(price: float, *, is_maker: bool = False) -> float:
    """Kalshi per-contract fee in dollars for an order at ``price`` (0..1)."""
    if is_maker:
        return 0.0
    return float(kalshi_taker_fee(1.0, float(price)))

# Confidence required to HOLD a position into the final 10 minutes (only when the
# book is also already one-sided).
HOLD_CONFIDENCE_FLOOR = 0.92

# The hourly lane is PAPER-FIRST by design: every decision is marked ``shadow_only``
# so the shared router logs it for learning but NEVER signs a live order. Flipping
# this to False (and wiring the hourly-market ticker into the router) is a separate,
# explicit promotion step that only happens after 5-7 clean paper sessions.
PAPER_FIRST = True


@dataclass(slots=True, frozen=True)
class WindowStatus:
    """The hourly lane's view of the current settlement window."""

    active: bool
    settlement_hour_est: int
    seconds_into: float
    seconds_remaining: float

    def in_entry_window(self, entry_minutes: int) -> bool:
        return self.active and self.seconds_into <= entry_minutes * 60.0

    def in_force_flat(self, flat_minutes: int) -> bool:
        return self.active and self.seconds_remaining <= flat_minutes * 60.0


def target_window_status(
    now_utc: datetime,
    target_hours_est: list[int],
    tz: ZoneInfo | None = None,
) -> WindowStatus:
    """DST-aware check of whether ``now_utc`` is inside a target settlement window.

    The hourly market that *settles* at hour H (Eastern) is tradable during the hour
    that precedes it, i.e. ``[H-1:00, H:00)``. So a target settlement hour of 15
    (3 PM) is active from 14:00:00 to 14:59:59 Eastern time. Using the
    ``America/New_York`` zone (not a fixed UTC offset) means the 3 PM / 5 PM windows
    map to the correct UTC instants across both EST (UTC-5) and EDT (UTC-4).
    """
    tz = tz or ZoneInfo(EST_TZ)
    local = now_utc.astimezone(tz)
    settlement_hour = (local.hour + 1) % 24
    if settlement_hour not in target_hours_est:
        return WindowStatus(False, settlement_hour, 0.0, 0.0)
    seconds_into = local.minute * 60 + local.second + local.microsecond / 1_000_000
    return WindowStatus(True, settlement_hour, seconds_into, HOUR_SECONDS - seconds_into)


def compute_edge(ctx: MarketContext, extra: dict[str, float] | None = None) -> float:
    """Fuse the shared feature stack into a single directional edge score in [0, 1].

    Blends the ensemble probability (dominant), the window-delta trend, order-book
    flow, the realized/implied volatility regime, and news magnitude. ``extra`` may
    carry wider-horizon features (``vol_30_45m``, ``session_volume_proxy``) that are
    folded in when present. Returns a value in [0, 1] where ``>= min_edge`` (0.70)
    is "high conviction, deploy".
    """
    extra = extra or {}
    p = ctx.prob_estimate
    directional = p if p >= 0.5 else (1.0 - p)  # [0.5, 1]

    trend = min(1.0, abs(ctx.window_delta_pct) / 0.15)
    flow = min(1.0, abs(ctx.book_imbalance))
    vol = 0.0
    if ctx.implied_vol and ctx.implied_vol > 0:
        vol = min(1.0, max(0.0, ctx.realized_vol / ctx.implied_vol))
    news = min(1.0, abs(ctx.news_sentiment))

    wider = 0.0
    if "vol_30_45m" in extra:
        wider += 0.5 * min(1.0, abs(float(extra["vol_30_45m"])) / 0.05)
    if "session_volume_proxy" in extra:
        wider += 0.5 * min(1.0, abs(float(extra["session_volume_proxy"])))

    edge = 0.55 * directional + 0.15 * trend + 0.15 * flow + 0.10 * vol + 0.05 * news + 0.10 * wider
    return min(1.0, max(0.0, edge))


def compute_confidence(ctx: MarketContext, extra: dict[str, float] | None = None) -> float:
    """A stability/agreement score in [0, 1] for the hold-into-final-10m check.

    High confidence requires both a strong directional read AND trend/flow agreement
    with the model's side (not merely a high probability magnitude).
    """
    extra = extra or {}
    p = ctx.prob_estimate
    side = 1.0 if p >= 0.5 else -1.0
    directional = p if p >= 0.5 else (1.0 - p)  # [0.5, 1]

    trend_agree = 1.0 if (ctx.window_delta_pct >= 0) == (side > 0) else 0.0
    flow_agree = 1.0 if (ctx.book_imbalance >= 0) == (side > 0) else 0.0

    wider_agree = 1.0
    if "vol_30_45m" in extra:
        wider_agree *= 0.5 + 0.5 * min(1.0, abs(float(extra["vol_30_45m"])) / 0.05)

    confidence = 0.5 * directional + 0.2 * trend_agree + 0.2 * flow_agree + 0.1 * wider_agree
    return min(1.0, max(0.0, confidence))


@dataclass(slots=True)
class _HourlyPosition:
    side: str
    price: float
    size: float
    prob_side: float
    entered_at: float
    settlement_hour_est: int


class HourlySniperStrategy(Strategy):
    """EST-window-gated hourly lane with isolated stake, drawdown, and exit logic."""

    name = STRATEGY_ID

    def __init__(
        self,
        config: HourlyConfig | None = None,
        *,
        kalshi_client: Any | None = None,
        alerter: Any | None = None,
    ) -> None:
        self.cfg = config or HourlyConfig()
        self.tz = ZoneInfo(EST_TZ)
        self.kalshi_client = kalshi_client
        self.alerter = alerter

        # Isolated lane risk state (never touches the 15m engine's safety state).
        self.hourly_daily_pnl: float = 0.0
        self.hourly_peak_pnl: float = 0.0
        self.hourly_drawdown: float = 0.0
        self._lane_disabled: bool = False
        self._open: _HourlyPosition | None = None
        self._last_eval: dict[str, Any] = {}
        self._day_key: str = ""
        # Per-key timestamp of the last emitted error alert (Fix #4 dedup cooldown).
        self._error_alert_ts: dict[str, float] = {}

    # -- risk isolation ---------------------------------------------------------

    def _rollover_day(self) -> None:
        """Reset the lane's daily PnL when the Eastern day rolls over."""
        key = datetime.now(UTC).astimezone(self.tz).strftime("%Y-%m-%d")
        if key != self._day_key:
            self._day_key = key
            self.hourly_daily_pnl = 0.0
            self.hourly_peak_pnl = 0.0
            self.hourly_drawdown = 0.0
            self._lane_disabled = False  # re-arm the lane on a fresh day

    def record_pnl(self, pnl: float) -> None:
        """Accumulate realized PnL and update the lane-only drawdown (isolated)."""
        self._rollover_day()
        self.hourly_daily_pnl += pnl
        self.hourly_peak_pnl = max(self.hourly_peak_pnl, self.hourly_daily_pnl)
        self.hourly_drawdown = self.hourly_peak_pnl - self.hourly_daily_pnl
        if self.daily_drawdown_breached():
            self._lane_disabled = True
            logger.warning(
                "[HOURLY] lane drawdown %.2f >= %.2f — hourly lane disabled for the day",
                self.hourly_drawdown, self.cfg.max_daily_drawdown_usd,
            )

    def daily_drawdown_breached(self) -> bool:
        return self.hourly_drawdown >= self.cfg.max_daily_drawdown_usd

    @property
    def lane_disabled(self) -> bool:
        return self._lane_disabled

    # -- sizing -----------------------------------------------------------------

    def size(self, prob_side: float, price: float, bankroll: float) -> float:
        """Size with the shared Kelly allocator, hard-capped by the hourly max stake."""
        from btc_edge.execution.router import quarter_kelly_size

        kelly = quarter_kelly_size(prob_side, price, bankroll)
        return min(self.cfg.max_stake_usd, kelly)

    # -- evaluate ----------------------------------------------------------------

    def evaluate(
        self,
        ctx: MarketContext,
        extra: dict[str, float] | None = None,
        *,
        now: datetime | None = None,
    ) -> list[StrategyDecision]:
        """Return the hourly lane's entry/exit decision for this cycle (or []).

        ``now`` is injectable for deterministic testing; it defaults to wall-clock
        UTC. It is the instant used for the target-window check (and for stamping
        the open position).
        """
        self._rollover_day()
        if not self.cfg.enabled or self._lane_disabled:
            return []
        now = now or datetime.now(UTC)
        ws = target_window_status(now, self.cfg.target_hours_est, self.tz)
        self._last_eval = {
            "active_window": ws.active,
            "settlement_hour_est": ws.settlement_hour_est,
            "seconds_into": ws.seconds_into,
            "edge": 0.0,
        }
        if not ws.active:
            d = self._exit_decision("outside target window")
            return [d] if d else []

        # Exit logic first (protect capital before considering a new entry).
        if self._open is not None:
            exit_decision = self._evaluate_exit(ctx, ws, extra, now=now)
            if exit_decision is not None:
                return [exit_decision]

        # Entry logic: only in the first N minutes, and only with a real edge.
        if not ws.in_entry_window(self.cfg.entry_window_minutes):
            return []
        edge = compute_edge(ctx, extra)
        confidence = compute_confidence(ctx, extra)
        self._last_eval["edge"] = edge
        if edge < self.cfg.min_edge:
            return []

        side = "up" if ctx.prob_estimate >= 0.5 else "down"
        # The CHOSEN SIDE's executable price. For DOWN on an "up" book that is the
        # NO ask = 1 - best_bid. A 0.98 quote here means the market is already
        # certain — no directional edge can exist at that price.
        price = ctx.best_ask if side == "up" else (1.0 - ctx.best_bid)
        prob_side = ctx.prob_estimate if side == "up" else (1.0 - ctx.prob_estimate)
        if price <= 0 or price >= 1.0:
            return []

        # Fix #3 — the edge must be measured on the SAME side's price, net of the
        # Kalshi fee. ``compute_edge`` is a 0..1 blend SCORE (the lane's conviction
        # gate), NOT a probability edge; logging it as ``edge`` next to a 0.98 price
        # produced the impossible "ENTER DOWN @ 0.98 (edge=0.750)" line.
        net_edge = prob_side - price - _fee_per_contract(price)

        # Fix #3 — unified cross-asset entry guard. Rejects $0.98/$0.02 legs, low
        # conviction (< 0.55) and overconfident/underconfident edges before sizing.
        guard_ok, guard_reason = altcoin_entry_guard(
            side,
            price,
            prob_side,
            float(ws.seconds_remaining),
            min_prob=0.55,
            min_edge=0.05,
            early_min_entry_price=0.30,
            max_entry_price=0.80,
            max_edge=0.35,
            late_window_sec=90.0,
            late_min_prob=0.65,
            fee_per_contract=_fee_per_contract(price),
            alt_spot=ctx.current_spot,
            strike_price=ctx.window_open_price,
        )
        if not guard_ok:
            logger.info("[HOURLY] entry blocked by altcoin_entry_guard: %s", guard_reason)
            return []

        size = self.size(prob_side, price, bankroll=_default_bankroll())
        # Fix #4 — NEVER open a zero-stake phantom position. A $0.00 stake used to
        # be recorded as an open position and then "exited" on the next tick,
        # producing the ENTER/EXIT spam loop.
        contracts = int(size / price) if price > 0 else 0
        if size <= 0.0 or contracts < 1:
            logger.info(
                "[HOURLY] entry skipped: zero stake (price=%.2f size=$%.2f)", price, size
            )
            return []

        decision = StrategyDecision(
            strategy=STRATEGY_ID,
            side=side,
            action="buy",
            price=round(price, 4),
            size=round(size, 4),
            order_type="taker",
            reason=(
                f"hourly sniper {ws.settlement_hour_est}:00 EST window "
                f"(score={edge:.3f}, net_edge={net_edge:+.3f}, conf={confidence:.3f})"
            ),
            prob_estimate=prob_side,
            ev_estimate=round(net_edge, 4),
            rule_snapshot={
                "edge": edge,
                "net_edge": round(net_edge, 4),
                "confidence": confidence,
                "contracts": contracts,
                "guard": guard_reason,
            },
            shadow_only=PAPER_FIRST,
        )
        self._open = _HourlyPosition(
            side=side, price=price, size=size, prob_side=prob_side,
            entered_at=now.timestamp(), settlement_hour_est=ws.settlement_hour_est,
        )
        self._alert(
            f"🎯 [HOURLY] ENTER {side.upper()} @ {price:.2f} x{contracts} "
            f"stake=${size:.2f} net_edge={net_edge:+.3f} "
            f"({ws.settlement_hour_est}:00 EST)"
        )
        return [decision]

    def _evaluate_exit(
        self,
        ctx: MarketContext,
        ws: WindowStatus,
        extra: dict[str, float] | None,
        *,
        now: datetime | None = None,
    ) -> StrategyDecision | None:
        """Time-based exit: flatten when confidence degrades or into the final 10 min."""
        assert self._open is not None
        confidence = compute_confidence(ctx, extra)
        edge = compute_edge(ctx, extra)
        self._last_eval["edge"] = edge

        # Fix #4 — minimum hold cooldown. A single-tick oscillation must never
        # open-and-close a position; that is what produced the rapid
        # "🎯 [HOURLY] EXIT NO: signal flipped" spam storm.
        clock = now or datetime.now(UTC)
        held = max(0.0, clock.timestamp() - self._open.entered_at)
        if held < MIN_HOLD_SECONDS:
            logger.info(
                "[HOURLY] exit deferred (%.1fs held < %.0fs min hold)", held, MIN_HOLD_SECONDS
            )
            return None

        # A fresh signal that now points the other way -> flatten immediately.
        new_side = "up" if ctx.prob_estimate >= 0.5 else "down"
        if new_side != self._open.side:
            return self._exit_decision("signal flipped")

        # Confidence has NOT improved by T-30 / T-20 (still below the floor) and we
        # are deep into the window -> flatten rather than ride a decaying edge.
        if ws.seconds_remaining <= 20 * 60.0 and confidence < HOLD_CONFIDENCE_FLOOR:
            return self._exit_decision(f"confidence {confidence:.2f} < floor at T-20")

        # Never hold into the final 10 minutes unless confidence > 0.92 AND the book
        # is already one-sided.
        if ws.in_force_flat(self.cfg.force_flat_minutes_before_close):
            book_one_sided = abs(ctx.book_imbalance) >= 0.6
            if not (confidence > HOLD_CONFIDENCE_FLOOR and book_one_sided):
                return self._exit_decision("force-flat final 10 min")

        return None

    def _exit_decision(self, reason: str) -> StrategyDecision | None:
        if self._open is None:
            return None
        pos = self._open
        self._open = None
        # Fix #4 — a zero-stake phantom is not a position: drop it without an
        # order or a Telegram message.
        if pos.size <= 0.0 or pos.price <= 0.0 or int(pos.size / pos.price) < 1:
            logger.info(
                "[HOURLY] phantom position dropped (size=$%.2f price=%.2f): %s",
                pos.size, pos.price, reason,
            )
            return None
        side = "yes" if pos.side == "up" else "no"
        decision = StrategyDecision(
            strategy=STRATEGY_ID,
            side=pos.side,
            action="sell",
            price=round(pos.price, 4),
            size=round(pos.size, 4),
            order_type="taker",
            reason=f"hourly exit: {reason}",
            prob_estimate=pos.prob_side,
            ev_estimate=0.0,
            entry_price=pos.price,
            shadow_only=PAPER_FIRST,
        )
        self._alert(f"🎯 [HOURLY] EXIT {side.upper()} @ {pos.price:.2f}: {reason}")
        return decision

    # -- status / telemetry ------------------------------------------------------

    def status(self) -> dict[str, Any]:
        """Lane status for the dashboard /api/status (active window, edge, PnL)."""
        return {
            "enabled": self.cfg.enabled,
            "lane_disabled": self._lane_disabled,
            "active_window": self._last_eval.get("active_window", False),
            "settlement_hour_est": self._last_eval.get("settlement_hour_est"),
            "current_edge": round(float(self._last_eval.get("edge", 0.0)), 4),
            "daily_pnl_usd": round(self.hourly_daily_pnl, 2),
            "drawdown_usd": round(self.hourly_drawdown, 2),
            "drawdown_limit_usd": self.cfg.max_daily_drawdown_usd,
            "max_stake_usd": self.cfg.max_stake_usd,
            "open_position": bool(self._open),
        }

    def _alert(self, text: str) -> None:
        """Send a ``[HOURLY]`` diagnostic to the Admin DM only (``8462870321``).

        The shared alerter's recipient is the Admin DM, so this lane's diagnostics
        never reach the whale group.

        TELEGRAM SPAM PURGE: ``[HOURLY]`` diagnostics are routine chatter — local
        Python log only unless ``TELEGRAM_VERBOSE_BROADCAST`` is explicitly enabled.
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
        except Exception:  # noqa: BLE001 - alerting must never crash the lane
            logger.warning("[HOURLY] alert failed")

    def _alert_error(self, text: str, *, key: str) -> None:
        """Deduplicated error alert (300s cooldown per ``key``) — Fix #4."""
        now = datetime.now(UTC).timestamp()
        last = self._error_alert_ts.get(key)
        if last is not None and (now - last) < ERROR_ALERT_COOLDOWN_SECONDS:
            return
        self._error_alert_ts[key] = now
        self._alert(text)


def _default_bankroll() -> float:
    """Best-effort shared bankroll read; falls back to a conservative default."""
    try:
        from btc_edge.config import get_settings

        return get_settings().trading.bankroll
    except Exception:  # noqa: BLE001
        return 20.0
