"""Real-time trading loop: features → strategies → router → live settlement.

Ties the live market feed into the four strategies. Each tick it computes
features (regime, ``N(d2)`` implied probability, window delta, book imbalance,
micro-acceleration), runs the ensemble for ``prob_estimate``, evaluates the
strategies, routes decisions through the live router (Quarter-Kelly
sizing), settles closed windows, and mirrors results (signals, per-strategy
metrics, equity curve, regime, at-risk) into the dashboard state.

Live-only: orders route to the exchange when ``ALLOW_LIVE_TRADING == "TRUE"``.
"""

from __future__ import annotations

import asyncio
import contextlib
import hashlib
import logging
import math
import os
import time
from collections import deque
from typing import TYPE_CHECKING, Any

from btc_edge.backtest import fee_models
from btc_edge.config import Settings
from btc_edge.connectors.kalshi_client import KalshiUnfilledError
from btc_edge.execution import broadcast_policy
from btc_edge.execution.hourly_rollup import (
    HourlyRollup,
    format_hourly_digest,
)
from btc_edge.execution.hourly_sniper_engine import HourlySniperEngine
from btc_edge.execution.killswitch import KillSwitch
from btc_edge.execution.risk_gate import PortfolioHeatGate, RiskController
from btc_edge.execution.router import Router
from btc_edge.execution.safety import SafetyWatchdog
from btc_edge.features import indicators
from btc_edge.features.regime import RegimeClassifier, realized_vol_from_prices
from btc_edge.features.time_decay_gate import PreGraderGate
from btc_edge.ml.adversarial_grader import AdversarialGrader, build_adversarial_grader
from btc_edge.ml.calibration import ConfirmationTracker, evaluate_calibrated_edge, twap_aware_prob
from btc_edge.ml.model import ProbabilityEnsemble
from btc_edge.ml.ollama_gate import OllamaGate, build_ollama_gate, compute_signal_state
from btc_edge.ml.shadow_ledger import Brain, ShadowLedger
from btc_edge.ml.strategy_registry import Registry
from btc_edge.strategies.altcoin_gate import (
    altcoin_entry_guard,
    btc_lead_lag_gate,
    btc_velocity_15s_bps,
    calibrate_altcoin_prob,
    tuned_guard_params,
)
from btc_edge.execution.exposure_lock import (
    DEFAULT_TICKER_LOCK_TTL_SEC,
    LANE_SHARK,
    PRIMARY_ACCOUNT_ID,
    acquire_directional_lease,
    is_confirmed_rejection,
    order_confirmed_unfilled,
    release_directional_lease,
    release_directional_lease_if_unfilled,
    release_ticker_lock,
    try_acquire_ticker_lock,
)
from btc_edge.strategies.base import MarketContext
from btc_edge.strategies.signal_critic import (
    SignalCriticGate,
    critic_summary_line,
)
from btc_edge.strategies.crowd_follow import CrowdFadeStrategy, CrowdFollowStrategy
from btc_edge.strategies.iv_mispricing import IvMispricingStrategy
from btc_edge.strategies.cross_venue import cross_venue_signal
from btc_edge.strategies.late_scalp import LateScalpStrategy
from btc_edge.strategies.market_maker import MarketMakerStrategy
from btc_edge.strategies.strategy_manager import StrategyManager
from btc_edge.strategies.strategy_mutator import STRATEGY_SPECS, StrategyMutator
if TYPE_CHECKING:  # type-hint-only imports — avoid the heavy web.app -> trial_kraken chain
    from btc_edge.web.app import EngineState
    from btc_edge.web.live_feed import LiveMarketFeed

logger = logging.getLogger(__name__)


def polymarket_entries_enabled() -> bool:
    """Polymarket BUY entries need a wired CLOB book; off unless explicitly enabled."""
    return os.getenv("POLYMARKET_ENTRIES_ENABLED", "0").strip().lower() in ("1", "true", "yes", "on")

#: The PHYSICAL wallet the baseline Shark engine trades (``wallet_store``'s
#: ``ADMIN_ACCOUNT_KEY``). The shared directional lease is keyed by the physical
#: wallet — NOT the per-engine ticker-lease id — so Shark and the Kings whale
#: lane (which also trades ADMIN) see each other's open side.
SHARK_WALLET_ID = "ADMIN"

# (timeframe_seconds, venue, countdown_label). The bot actively trades every
# window: 5m on Polymarket, 15m on BOTH Polymarket and Kalshi. Each
# (venue, timeframe) pair trains its own ensemble so the model tracks each
# market independently.
TRADING_WINDOWS: tuple[tuple[int, str, str], ...] = (
    (900, "polymarket", "15m"),  # Polymarket US cpc-btc-updown-15m up/down binary
    (900, "kalshi", "15m"),  # KXBTC15M = "BTC price up in next 15 mins?" up/down binary
    (900, "kalshi_eth", "15m"),  # KXETH15M = "ETH price up in next 15 mins?" (BTC-aligned)
    (900, "kalshi_sol", "15m"),  # KXSOL15M = "SOL price up in next 15 mins?" (BTC-aligned)
    (900, "kalshi_gld", "15m"),  # 🥇 KXGOLD15M = SHADOW-ONLY (GLD_LIVE_ENABLED=False hard gate)
)
IMPLIED_VOL_DEFAULT = 0.5  # annualized BTC IV proxy when Deribit DVOL is unavailable
FEED_SAMPLE_HZ = 1.0  # live feed polls ~every 1s (finer-grained features)

# Passive/market-making strategies that only belong on Kalshi. Polymarket follows
# the disciplined directional triggers (MOMENTUM_BREAK + flip_reversal) instead of
# resting stale maker quotes that fire recklessly at candle rollovers.
_POLYMARKET_DISABLED = frozenset({
    "market_maker", "EARLY_SCALP", "LATE_SNIPE", "late_scalp", "crowd_follow", "iv_mispricing",
})

# Swarm consensus gate (Phase 4): entries require a strong, low-dispersion
# consensus; a collapse in quorum or a flip to negative edge triggers a scratch.
SWARM_MIN_QUORUM = 0           # of 20 agents must have after-fee edge (0 = disabled)
SWARM_MAX_DISPERSION = 1.0     # P75-P25 must be reasonably tight (1.0 = disabled)

# Every asset lane that must pass the SAME ``altcoin_entry_guard`` boundaries before
# an order is submitted: BTC (``kalshi``), ETH, SOL and XRP. ``polymarket`` keeps its
# own Polymarket-specific gates and is intentionally excluded.
UNIFIED_GUARD_VENUES = frozenset({"kalshi", "kalshi_eth", "kalshi_sol", "kalshi_xrp"})
SWARM_EXIT_QUORUM = 7          # drop below this while holding -> exit
SWARM_MIN_NET_EDGE = 0.01      # consensus edge must clear this to enter

# Weight given to the DeepSeek oracle's independent p_up when blending it into the
# ensemble's prob_estimate. Small by design: the LLM informs, it doesn't dominate.
DEEPSEEK_BLEND_WEIGHT = 0.15

# Per-strategy auto-kill switch (Phase 15): a strategy whose TRAILING win rate over
# the last ``STRATEGY_KILL_WINDOW`` trades drops below ``STRATEGY_KILL_FLOOR`` (once
# it has at least ``STRATEGY_KILL_MIN_SAMPLES`` recent trades) is automatically
# disabled for the rest of the session so a dead strategy stops bleeding while the
# healthy ones keep compounding. Fully autonomous: it re-enables only on restart.
STRATEGY_KILL_FLOOR = 0.45        # <45% trailing win rate => disable
STRATEGY_KILL_WINDOW = 20         # look at the last 20 trades
STRATEGY_KILL_MIN_SAMPLES = 10    # need >=10 recent trades before judging

# Celebration sound played on Telegram + the dashboard when the bot closes a
# position at a profit ("yeaaa"). Relative to the engine's working directory
# (the repo root when launched via scripts/run_engine.py).
WIN_AUDIO_PATH = "yeaaa_yeaaa.mp3"


# ---------------------------------------------------------------------------
# Two-tiered exit engine (Phase 3). Replaces the flat +12c scalp, the slow
# spot-confirmed -11c stop, and the 3c hopeless salvage with an asymmetric
# take-profit + trailing ratchet and a microstructure-aware hard floor with a
# liquidity-vacuum guard. All prices are in dollars (0..1); spread is in dollars.
# ---------------------------------------------------------------------------
EXIT_CEILING_BID = 0.88           # tp_ceiling_lock: near-max payout, don't risk reversal
EXIT_TARGET_PNL = 0.26            # tp_target_26c: expanded profit target
EXIT_TRAIL_ARM_PNL = 0.16         # trailing ratchet arms once peak >= entry + 16c
EXIT_TRAIL_DROP = 0.08            # trailing ratchet fires on an 8c pullback from peak
EXIT_LATE_WINDOW_SECS = 150.0     # final 2.5m: tighten take-profit to +14c
EXIT_LATE_WINDOW_PNL = 0.14
EXIT_SPOT_STOP_PNL = -0.11        # stop_spot_confirmed: -11c (needs spot confirm)
EXIT_SPOT_STOP_SPREAD = 0.10      # spot-confirmed stop only on spread <= this
EXIT_HARD_BID_FLOOR = 0.16        # hard floor: bid <= 16c => hard breach
EXIT_MAX_LOSS_PNL = -0.24         # max loss guard: pnl <= -24c => hard breach
EXIT_TIGHT_SPREAD = 0.07          # spread <= this => real crash (fire immediately)
EXIT_BREACH_PERSIST_SECS = 1.5    # wide-book breach must persist this long
EXIT_EMERGENCY_BID = 0.04         # unconditional emergency floor (bid <= 4c)
EXIT_EMERGENCY_SPREAD = 0.08      # emergency floor only on spread <= this (anti-vacuum)
EXIT_PEAK_SPREAD = 0.08           # only update peak_bid when spread <= this (anti-spoof)
EXIT_IN_FLIGHT_SECS = 3.0         # suppress duplicate exit orders within this window


def evaluate_exit_gate(
    *,
    entry_price: float,
    current_bid: float,
    current_ask: float,
    spot_confirmed_against: bool,
    time_remaining: float,
    now_ts: float,
    peak_bid: float | None,
    breach_start_ts: float | None,
    exit_in_flight_ts: float | None,
) -> tuple[str | None, float, float | None]:
    """Microstructure-aware exit gate for one open position.

    Pure and side-agnostic (the caller resolves ``current_bid``/``current_ask`` and
    ``spot_confirmed_against`` to the held contract). Returns
    ``(reason_or_None, updated_peak_bid, updated_breach_start_ts)``; the caller is
    responsible for persisting the two updated state fields back onto the position.
    """
    peak = peak_bid if peak_bid is not None else entry_price

    # Duplicate-exit suppression: an exit was already triggered and its sell order is
    # still in flight — do not fire another on a rapid WebSocket tick.
    if exit_in_flight_ts is not None and now_ts - exit_in_flight_ts < EXIT_IN_FLIGHT_SECS:
        return None, peak, breach_start_ts

    spread = max(0.0, current_ask - current_bid)
    pnl = current_bid - entry_price

    # Only trust the peak on a tight (non-spoofed) book so a lone wide quote can't
    # ratchet our trailing stop up to an illiquid level.
    if spread <= EXIT_PEAK_SPREAD:
        peak = max(peak, current_bid)

    reason: str | None = None

    # --- Profit side: asymmetric take-profit + trailing ratchet. -------------------
    if current_bid >= EXIT_CEILING_BID:
        reason = "tp_ceiling_lock"
    elif pnl >= EXIT_TARGET_PNL:
        reason = "tp_target_26c"
    elif (
        peak - entry_price >= EXIT_TRAIL_ARM_PNL
        and peak - current_bid >= EXIT_TRAIL_DROP
        and spread <= EXIT_PEAK_SPREAD
    ):
        reason = "tp_trailing_lock"
    elif time_remaining <= EXIT_LATE_WINDOW_SECS and pnl >= EXIT_LATE_WINDOW_PNL:
        reason = "tp_late_window_lock"
    # --- Tight stop: -11c, still requires spot confirmation + a sane book. ---------
    elif pnl <= EXIT_SPOT_STOP_PNL and spot_confirmed_against and spread <= EXIT_SPOT_STOP_SPREAD:
        reason = "stop_spot_confirmed"

    # --- Hard floor / max-loss guard (no spot confirmation needed). ----------------
    is_hard_breach = (current_bid <= EXIT_HARD_BID_FLOOR) or (pnl <= EXIT_MAX_LOSS_PNL)
    if is_hard_breach:
        if spread <= EXIT_TIGHT_SPREAD:
            # An actual offer followed the bid down => genuine crash, exit now.
            reason = reason or "hard_stop_tight_book"
        else:
            # Wide book => possible quote pull / liquidity vacuum. Start (or continue)
            # a persistence timer; only exit once the breach holds for 1.5s+.
            if breach_start_ts is None:
                breach_start_ts = now_ts
            if now_ts - breach_start_ts >= EXIT_BREACH_PERSIST_SECS:
                reason = reason or "hard_stop_persisted"
    else:
        breach_start_ts = None

    # --- Emergency floor: bid essentially dead (<=4c), slightly wider spread. ------
    if current_bid <= EXIT_EMERGENCY_BID and spread <= EXIT_EMERGENCY_SPREAD:
        reason = reason or "hard_stop_emergency"

    return reason, peak, breach_start_ts


def resolve_maker_fill_price(maker_price: float) -> float:
    """Fill price for a post-only maker fill.

    A post-only order fills at exactly its limit price, so the fill price IS the
    limit (``maker_price``) — already the held contract's own price (YES for "up",
    NO for "down") — clamped to the tradable 0.01..0.99 range. We never reverse the
    price from the exchange's ``yes_price`` field because Kalshi reports that in
    integer CENTS (and sometimes omits it), which previously recorded every "down"
    fill as 0.99 and produced phantom -$1.80 ledger losses.
    """
    return max(0.01, min(0.99, maker_price))


# --- 🦈 SHARK BOT (internal 15m algo engine) gates --------------------------
# The Shark Bot is our OWN automated engine and is fully independent of the 🐋
# Whale Watch lane. Both switches default OFF in ``data/wallet_configs.db`` so an
# upgraded deploy never starts auto-firing without an explicit operator tap.
# These helpers are module-level (not instance state) so the SAME DB row governs
# the 15m lane, the 1H lane and the Telegram panels — there is exactly one source
# of truth. Every failure path fails CLOSED.
SHARK_ACCOUNT_KEY = "ADMIN"


def _shark_bot_enabled() -> bool:
    """True only when the operator has ARMED the 🦈 Shark Bot 15m engine."""
    try:
        from btc_edge.kings_picks.wallet_store import shark_bot_enabled

        return shark_bot_enabled(SHARK_ACCOUNT_KEY)
    except Exception as exc:  # noqa: BLE001 - never raise into a trade path
        logger.warning("shark 15m probe failed (treating as OFF): %s", exc)
        return False


def _shark_scale_multiplier() -> float:
    """🦈 Shark Scale as a sizing multiplier in ``0.0 .. 1.0`` (fails to 0.25)."""
    try:
        from btc_edge.kings_picks.wallet_store import shark_scale_multiplier

        return float(shark_scale_multiplier(SHARK_ACCOUNT_KEY))
    except Exception as exc:  # noqa: BLE001 - never raise into sizing
        logger.warning("shark scale probe failed (treating as 25%%): %s", exc)
        return 0.25


def _recorded_model_prob(window: dict[str, Any] | None) -> float | None:
    """Calibrated P(up) at decision time, else at the last mid-window tick.

    Never the closing-tick ``last_model_prob`` (look-ahead). ``None`` when the
    window produced neither snapshot.
    """
    w = window or {}
    dq = w.get("decision_quote")
    for raw in ((dq or {}).get("model_prob") if isinstance(dq, dict) else None,
                w.get("mid_window_model_prob")):
        try:
            p = float(raw)
        except (TypeError, ValueError):
            continue
        if 0.0 <= p <= 1.0:
            return p
    return None


def _settled_window_start(window: dict[str, Any] | None, tf: int) -> int:
    """Start of the window being recorded: its own ``window_ts`` when known, else
    the window before ``now`` (settlement runs on the next window's first tick)."""
    ts = (window or {}).get("window_ts")
    if ts is not None:
        try:
            return int(ts)
        except (TypeError, ValueError):
            pass
    return (int(time.time()) // int(tf)) * int(tf) - int(tf)


def _recorded_book_quote(window: dict[str, Any] | None) -> dict[str, Any] | None:
    """The executable quote to record for a resolved window.

    Priority (each only if it belongs to THIS window — its ticker matches the
    window's stamped ``window_ticker`` and its ``window_ts`` matches, so a
    skipped/late rollover can never leak a stale quote):

    1. ``decision_quote`` — frozen at the window's first buy decision (the quote
       the engine could actually have traded at);
    2. ``mid_window_quote`` — the latest quote with >= 120s left, when no
       decision ran (not the decided closing book);
    3. ``last_valid_quote`` — the last real quote seen at all;
    4. the final-tick ``book_quote`` (usually None -> NULL row, P1-9 filtered).
    """
    w = window or {}
    for key in ("decision_quote", "mid_window_quote", "last_valid_quote"):
        snap = w.get(key)
        if not isinstance(snap, dict):
            continue
        tick = snap.get("ticker")
        stale = bool(tick) and (
            tick != w.get("window_ticker")
            or (snap.get("window_ts") is not None and snap.get("window_ts") != w.get("window_ts"))
        )
        if not stale:
            return snap
        logger.warning(
            "dropping stale %s (ticker=%s window_ts=%s) for window %s/%s",
            key, tick, snap.get("window_ts"), w.get("window_ticker"), w.get("window_ts"),
        )
    return w.get("book_quote")


def _maker_fill_count(order: Any) -> int:
    """Filled contracts from ANY Kalshi order shape (incl. V2 ``fill_count_fp``)."""
    if not isinstance(order, dict) or not order:
        return 0
    from btc_edge.connectors.kalshi_client import _order_count

    return _order_count(order)


class TradingLoop:
    """Orchestrates the strategy → router → settlement cycle against live data."""

    def __init__(
        self,
        state: EngineState,
        settings: Settings,
        feed: LiveMarketFeed,
        kalshi_client: Any | None = None,
        poly_client: Any | None = None,
        registry: Registry | None = None,
        brain: Any | None = None,
        agent: Any | None = None,
    ) -> None:
        self.state = state
        self.settings = settings
        self.feed = feed
        self.registry = registry or Registry()
        self.kalshi_client = kalshi_client
        self.brain = brain
        # Optional AutonomousDeskAgent (Ollama narrator + Telegram) — wired by the
        # run_engine entrypoint. Additive: it NEVER replaces the deterministic alerts.
        self.agent = agent
        self._ensembles: dict[tuple[int, str], ProbabilityEnsemble] = {
            (tf, venue): ProbabilityEnsemble() for tf, venue, _ in TRADING_WINDOWS
        }
        # The 20-agent swarm "Brain": dynamic-shrinkage consensus (shadow signal
        # exposed via state.swarm for telemetry; learning runs on every settlement).
        from btc_edge.brain.swarm import Swarm

        self.swarm = Swarm(seed=0)
        self.regime_cls = RegimeClassifier(
            rv_iv_threshold=settings.features.vol_rv_iv_threshold,
            funding_zscore_threshold=settings.features.funding_zscore_threshold,
        )
        self.router = Router(settings, kalshi_client=kalshi_client, poly_client=poly_client)
        self.safety = SafetyWatchdog(
            bankroll=settings.trading.bankroll,
            max_daily_loss_pct=settings.trading.max_daily_loss_pct,
        )
        # Daily drawdown kill-switch + per-window position cap (execution-layer,
        # independent of the SafetyWatchdog's bankroll-scaling). Enforced before
        # every ADMIN order and fed on settlement.
        from btc_edge.execution.execution_guards import DailyDrawdownGuard

        self._drawdown_guard = DailyDrawdownGuard()
        # Persisted out-of-band kill switch: re-read from disk every tick so an arm
        # from ANY external process (Telegram bot, cron, manual file edit) halts
        # trading even if the dashboard/process is unreachable.
        self._killswitch = KillSwitch(settings.safety.kill_switch_file)
        self.strategies = self._build_strategies(settings)
        # Dynamic self-optimizing meta-orchestrator: when the auto-kill switch trips
        # on a bleeding strategy, the manager quarantines it, logs a post-mortem, and
        # hot-swaps in a freshly mutated variant (no process restart / feed drop).
        self.strategy_manager = StrategyManager()
        self.strategy_mutator = StrategyMutator()
        self._register_strategies()
        # Deterministic time-decay gate: blocks early-window coinflips and the
        # settlement freeze, only letting entries through with a real theta edge.
        self._pre_gate = PreGraderGate()
        # Altcoin (KXETH15M / KXSOL15M) calibration + guard runtime state lives on
        # the shared ``EngineState`` (``altcoin_w_book`` / ``altcoin_blocked``) so
        # the Telegram ``/brain_stats`` diagnostic can read it without a loop ref.
        # Venue risk gate (price cap + fee-adjusted net edge) and the shadow
        # paper-trading ledger that keeps training the model when a venue is $0.
        self._risk_gate = RiskController(
            certainty_all_in_pct=settings.trading.certainty_all_in_pct / 100.0,
            polymarket_max_contract_price=settings.trading.polymarket_max_contract_price,
            min_contract_price=settings.trading.min_contract_price,
            min_net_edge=settings.trading.min_net_edge,
        )
        self._shadow_ledger = ShadowLedger()
        self._shadow_brain = Brain(self._shadow_ledger)
        # 🦈 Activity scorecard: windows/identified/qualified/rejected/wagers/failures.
        from btc_edge.scorecard import SharkScorecard

        self.scorecard = SharkScorecard()
        # Adversarial grader (DeepSeek-only until OpenAI keys are added). Used to
        # veto buy entries after the deterministic gates pass.
        self._grader: AdversarialGrader | None = build_adversarial_grader()
        if not self._grader.configured:
            self._grader = None
        # Local Ollama execution gate (fast, on-premise). Returns Y/N/H to
        # confirm the direction of a BUY entry; fails safe to Hold.
        self._ollama: OllamaGate | None = build_ollama_gate(settings)

        # Out-of-band Telegram alerts for real order fills (throttled to avoid spam).
        from btc_edge.execution.alerts import build_alerter

        self._alerter = build_alerter(settings)
        # Wire the shared Telegram alerter into the hourly lane so its [HOURLY]
        # alerts flow through the exact same send path as the 15m engine.
        if getattr(self, "hourly_lane", None) is not None:
            self.hourly_lane.alerter = self._alerter
        # --- Hard 40% exposure guard -> Admin DM ------------------------------
        # ``KalshiClient._enforce_exposure_cap`` is the LAST line of defense: it
        # clamps or blocks any order that would push total account exposure past
        # 40%. A silent block is unacceptable, so the guard's alert hook is wired
        # to the Admin DM here. Without this wiring the firewall still protects
        # the bankroll but the operator never learns it fired.
        _client = getattr(self, "kalshi_client", None)
        if _client is not None:
            try:
                _client.exposure_alert_hook = self._alerter.send_dm
            except Exception as _exc:  # noqa: BLE001 - alerting must never block boot
                logger.warning("could not wire exposure alert hook: %s", _exc)
        # --- Telegram approval gate for the 1H lane -------------------------
        # The hourly lane wagered ~90% of a live bankroll with no human in the
        # loop. The 40% firewall inside KalshiClient now makes that impossible
        # mathematically; this gate additionally requires an explicit Admin "yes"
        # before every hourly order. FAIL-CLOSED: a disabled alerter, a failed DM
        # send or an unanswered request all decline the entry. Set
        # ``trading.hourly_require_telegram_approval = False`` to opt out.
        _trading_cfg = getattr(settings, "trading", None)
        _require_approval = bool(
            getattr(_trading_cfg, "hourly_require_telegram_approval", True)
        )
        if _require_approval:
            from btc_edge.execution.hourly_approval import build_approval_hook

            self._hourly_approval_hook: Any = build_approval_hook(self._alerter)
        else:
            self._hourly_approval_hook = None
        self._last_alert_ts = 0.0
        self._last_order_error_alert_ts = 0.0
        # Active 1-hour high-conviction sniper engine (KXBTCD + PM 1h). Runs
        # CONCURRENTLY with the 15m engine, sharing the same spot feed, 15m model
        # readout, and cross-timeframe directional heat gate. Only fires when a
        # high-conviction edge clears the anti-nickel-and-dime gate (>=8.5c edge
        # AND >=0.66 confidence) — otherwise it stays 100% flat.
        self._portfolio_heat_gate = PortfolioHeatGate(
            max_directional_exposure=getattr(
                settings.trading, "max_total_directional_exposure", 12.0
            )
        )
        # Windowed wallet scaler: hard 35% reserve floor + per-window budget. Snapshot
        # at each 15m rollover and veto any order that would breach the floor.
        from btc_edge.execution.wallet_window_scaler import WalletWindowScaler

        self.wallet_scaler = WalletWindowScaler()
        self._last_scaler_window_ts: int | None = None
        #: Last observed whale rebuild-mode state (None = not yet probed), so the
        #: stand-down/resume transitions below are logged instead of silently applied.
        self._rebuild_active_seen: bool | None = None
        # 100% WHALE REBUILD stand-down signal. The provider reads the ADMIN wallet
        # row from ``data/wallet_configs.db`` so the automated Hourly lane stands
        # down the moment the operator flips the whale wallet into rebuild mode —
        # and comes back on its own when the vault is re-locked. Any read failure
        # is swallowed by ``rebuild_mode_active`` (returns False) so a DB blip can
        # never silently disable the lane.
        def _whale_rebuild_active() -> bool:
            try:
                from btc_edge.kings_picks.wallet_store import rebuild_mode_active

                active = bool(rebuild_mode_active("ADMIN"))
            except Exception as exc:  # noqa: BLE001 - never raise into sizing
                logger.debug("hourly rebuild-mode probe failed: %s", exc)
                active = False
            # Surface a silent stand-down: log the FIRST read and every transition,
            # so the operator always knows when the whale wallet has flipped the
            # automated Hourly lane into rebuild mode (and back).
            if active != self._rebuild_active_seen:
                previous = (
                    "unknown"
                    if self._rebuild_active_seen is None
                    else ("ACTIVE" if self._rebuild_active_seen else "INACTIVE")
                )
                logger.warning(
                    "whale rebuild mode %s (was %s): Hourly lane %s",
                    "ACTIVE" if active else "INACTIVE",
                    previous,
                    "STANDS DOWN" if active else "RESUMES",
                )
                self._rebuild_active_seen = active
            return active

        # 🦈 SHARK BOT 1H ENGINE stand-down signal. The Shark 1H lane is our OWN
        # algo engine and is INDEPENDENT of the whale 1H lane; it defaults OFF.
        # While OFF the 1H engine keeps evaluating in shadow mode but submits no
        # real order. Any read failure returns False (fail closed -> stand down).
        def _shark_hourly_active() -> bool:
            try:
                from btc_edge.kings_picks.wallet_store import shark_hourly_enabled

                return shark_hourly_enabled("ADMIN")
            except Exception as exc:  # noqa: BLE001 - never raise into sizing
                logger.debug("shark 1H probe failed (treating as OFF): %s", exc)
                return False

        self._shark_hourly_active = _shark_hourly_active

        # Startup status line: probe once at boot so the rebuild-mode baseline is
        # logged explicitly (the transition handler above emits the WARNING).
        _whale_rebuild_active()

        self.hourly_sniper = HourlySniperEngine(
            kalshi_client=self.kalshi_client,
            alerter=self._alerter,
            settings=settings,
            state=state,
            heat_gate=self._portfolio_heat_gate,
            # Admin-DM approval round-trip: no hourly order fires without a "yes".
            approval_hook=self._hourly_approval_hook,
            # Hard stand-down while the whale wallet compounds its full cash.
            rebuild_mode_provider=_whale_rebuild_active,
            # 🦈 SHARK 1H ENGINE ARM SWITCH — our OWN 1H algo lane. Defaults OFF
            # (DEFAULT 0 in wallet_configs.db) and is INDEPENDENT of the whale
            # 1H lane, so the internal engine never fires an hourly order until
            # the operator arms it from the Telegram Shark panel.
            shark_hourly_provider=_shark_hourly_active,
        )
        # Pre-trade 6-point critic for the 15m lane (per-window cadence cap +
        # consecutive-loss circuit breaker). Kept independent from the 1h
        # sniper's own critic so each lane's cadence/cooldown state is separate.
        # The edge floor is the CONSERVATIVE calibrated 6.5c default: the model's
        # true OOS edge is ~coin-flip (50.1%) after the lookahead-leak fix, so the
        # critic must NOT be loosened toward the auto-tuner's (leak-inflated) value.
        self._critic = SignalCriticGate()
        # Last 15m-lane critic verdict (None until the first BUY is critiqued).
        self._last_critic: Any = None
        self._last_hourly_eval_ts = 0.0
        # Maker-entry + exit telemetry (survives across ticks).
        self._entry_modes: dict[str, int] = {
            "maker_filled": 0, "maker_ttl_canceled": 0, "maker_spot_aborted": 0
        }
        self._realized_wins: list[float] = []
        self._realized_losses: list[float] = []
        # Round-skip notification dedup: one "ROUND SKIPPED" per 15m window. Keyed by
        # the active window start so it auto-resets when the bot rolls to the next
        # Kalshi 15m ticker.
        self._skip_notified_rounds: set[int] = set()
        self._current_skip_reason: str | None = None
        # Per-window "ENTRY PAUSE" dedup (warmup/early pauses, distinct from a full sit-out).
        self._pause_notified_rounds: set[int] = set()
        # Hard per-window state lock: once a window is FULLY skipped (⚠️ ROUND SKIPPED),
        # no further entries may fire in that 15m window (blocks the contradictory
        # "skipped -> pause -> fires a trade 1 minute later" sequence).
        self._locked_skip_rounds: set[int] = set()
        # 15m autonomous session narrator dedup: one WINDOW START / SCANNER UPDATE per
        # window ticker (keyed by window_ts) so the narrative never repeats mid-window.
        self._window_start_notified: set[int] = set()
        self._scanner_notified: set[int] = set()
        # Content-hash notification dedup: message hash -> last-sent timestamp (short TTL).
        self._last_notification_ts: dict[str, float] = {}
        # Final-60s settlement lock-in engine (per-window, re-created on rollover).
        self._settlement_lock: Any = None
        # Start the digest timer at "now" so a restart does NOT re-fire the daily
        # digest immediately (it only fires after a genuine 24h has elapsed).
        self._last_digest_ts = time.time()
        # --- UNIFIED HOURLY RECAP (TELEGRAM SPAM PURGE) --------------------
        # Per-window settlement cards are no longer broadcast. Every closed 15m
        # window is accumulated into this SQLite rollup instead, and ONE
        # ``📊 [HOURLY RECAP]`` card is emitted at the top of each clock hour.
        self._hourly_rollup = HourlyRollup()
        # Hour bucket (int(now // 3600)) of the last recap dispatch. Seeded to the
        # CURRENT hour so a restart mid-hour waits for the next genuine :00
        # instead of firing an off-schedule recap on boot.
        self._last_hourly_digest_hour: int | None = int(time.time() // 3600)
        # Per-asset AI SHADOW W/L ledgers (BTC/ETH/SOL) — the shadow engine's own
        # directional record, graded independently of real money. Feeds the
        # "Shadow Record" block of the hourly recap.
        self._shadow_ledgers: dict[str, dict[str, int]] = {
            eng: {"wins": 0, "losses": 0} for eng in ("BTC", "ETH", "SOL")
        }
        # Track which (window_start, alert_type) we've already sent a heads-up for,
        # so each 15m window fires exactly one notification — idempotent even
        # across loop resets or WebSocket reconnects.
        self._notified_last_minute: set[tuple[int, str]] = set()
        # Last ensemble signal direction per venue (for flip detection).
        self._last_signal_dir: dict[str, str] = {}
        self._master_bias: str = "NEUTRAL"
        self._last_edge_diag_ts: dict[str, float] = {}
        self._last_risk_block_ts: dict[str, float] = {}
        # Consecutive-tick confirmation for the calibrated-edge gate: a candidate
        # entry must clear ``confirmation_ticks`` ticks in a row before firing.
        self._confirmation = ConfirmationTracker(settings.calibration.confirmation_ticks)

        self._windows: dict[tuple[int, str], dict[str, Any]] = {
            (tf, venue): {"window_ts": None, "open_price": None, "last_features": {}}
            for tf, venue, _ in TRADING_WINDOWS
        }
        self._open: list[dict[str, Any]] = []
        # Idempotency guard: keys of orders already placed this window, so the
        # market-maker's periodic re-quotes don't stack duplicate orders.
        self._placed_order_keys: set[str] = set()
        # Shadow paper-trades already logged this window (dedup so a $0 venue doesn't
        # re-log the same hypothetical entry every tick).
        self._shadow_logged: set[str] = set()
        # Venues that just rolled over this tick (so tick() cancels stale resting
        # orders, e.g. Polymarket's open maker quotes from the previous window).
        self._rollover_venues: set[str] = set()
        self._total_pnl = 0.0
        self._equity_curve: list[tuple[float, float]] = []
        # AI shadow directional W/L (the model's own call vs. the settle, graded
        # independently of any real-money position — used by the settlement narrator).
        self._shadow_wins = 0
        self._shadow_losses = 0
        # Per-engine REAL W/L ledgers (BTC/ETH/SOL), for the settlement summary.
        self._engine_ledgers: dict[str, dict[str, int]] = {
            eng: {"wins": 0, "losses": 0} for eng in ("BTC", "ETH", "SOL")
        }
        # Command Deck heartbeat counters (only increase on REAL work).
        self._ops_tick_count = 0
        self._ops_graded_rounds = 0
        self._metrics: dict[str, dict[str, Any]] = {
            s.name: {
                "net_ev": 0.0,
                "win_rate": 0.0,
                "trades": 0,
                "wins": 0,
                "losses": 0,
                "notional_usd": 0.0,
                "pnl_usd": 0.0,
                "fees_usd": 0.0,
            }
            for s in self.strategies
        }
        self._recent_trades: list[dict[str, Any]] = []
        self._venue_stats: dict[str, dict[str, Any]] = {
            v: {"notional_usd": 0.0, "pnl_usd": 0.0, "trades": 0, "wins": 0, "losses": 0}
            for v in ("polymarket", "kalshi", "kalshi_eth", "kalshi_sol")
        }
        # Per-strategy trailing W/L (recent outcomes) + auto-kill state. A strategy
        # that falls below STRATEGY_KILL_FLOOR is disabled for the session so it stops
        # bleeding; the healthy strategies keep compounding. Re-enables only on restart.
        self._strategy_outcomes: dict[str, deque[bool]] = {}
        self._disabled_strategies: set[str] = set()
        # Strategy-guard health demotions (Brier/drawdown kill switch): strategies
        # demoted to shadow at runtime, keyed by strategy_id. Populated by
        # ``_enforce_strategy_health_guards``; re-armed only on restart.
        self._health_demoted: set[str] = set()
        # Calibrated-edge reject-reason histogram (fed to the Supervisor's
        # Executive Pulse so a quiet bot is immediately explainable).
        self._reject_reasons: dict[str, int] = {}
        # Structured per-gate reject histogram (Gates #1-#5), keyed gate:reason.
        # Surfaces the TRUE top blocking gate (not only Gate #5 calibrated-edge).
        self._gate_rejects: dict[str, int] = {}
        # Persisted pre-edge entry-filter drops (venue/side/reason, hourly on disk).
        from btc_edge.execution.filter_drop_ledger import FilterDropLedger

        self._filter_drops = FilterDropLedger()
        # Total BUY candidates that entered the gate chain (before any filtering).
        # Distinguishes "upstream stall (0)" from "gate-filtered abstention (N)".
        self._candidates_evaluated = 0
        # Live fill counter across the 15m lanes (for the zero-fill watchdog).
        self._live_fills = 0
        # Synchronous TTL-cached Kalshi top-of-book (fail-closed, no synthetic book).
        from btc_edge.connectors.kalshi_book_cache import KalshiBookCache

        self._book_cache = KalshiBookCache()

    @property
    def ollama_gate(self) -> OllamaGate | None:
        """The shared Ollama gate instance (used by the pre-warm/heartbeat loop)."""
        return self._ollama

    def _metric(self, name: str) -> dict[str, Any]:
        """Return (creating if needed) the per-strategy metrics dict.

        Internal strategy names (``take_profit``, ``flip_reversal``,
        ``position_manager``) aren't registered in ``self.strategies``, so they
        are created lazily here instead of raising ``KeyError`` when the first
        order for them is recorded.
        """
        m = self._metrics.get(name)
        if m is None:
            m = {
                "net_ev": 0.0,
                "win_rate": 0.0,
                "trades": 0,
                "wins": 0,
                "losses": 0,
                "notional_usd": 0.0,
                "pnl_usd": 0.0,
                "fees_usd": 0.0,
            }
            self._metrics[name] = m
        return m

    def _record_strategy_outcome(self, strategy: str, won: bool) -> None:
        """Append a resolved W/L and, on a floor breach, trigger the mutation cycle."""
        outcomes = self._strategy_outcomes.setdefault(strategy, deque(maxlen=STRATEGY_KILL_WINDOW))
        outcomes.append(bool(won))
        if strategy in self._disabled_strategies:
            return
        n = len(outcomes)
        if n < STRATEGY_KILL_MIN_SAMPLES:
            return
        wins = sum(1 for o in outcomes if o)
        wr = wins / n
        if wr < STRATEGY_KILL_FLOOR:
            self._disabled_strategies.add(strategy)
            logger.warning(
                "AUTO-KILL strategy %s: trailing %.0f%% (%dW/%dL over %d) < %.0f%% — mutating",
                strategy, wr * 100, wins, n - wins, n, STRATEGY_KILL_FLOOR * 100,
            )
            # Fire-and-forget the regeneration cycle (never blocks the OMS).
            with contextlib.suppress(Exception):
                asyncio.create_task(self._mutation_cycle(strategy, wins, n - wins, n))

    def _strategy_is_disabled(self, strategy: str) -> bool:
        return strategy in self._disabled_strategies

    def _register_strategies(self) -> None:
        """Register every live strategy in the lifecycle manager (gen 0)."""
        for s in self.strategies:
            name = getattr(s, "name", "")
            params = self.strategy_mutator.extract_params(s, name)
            self.strategy_manager.register(name, s, params=params, generation=0)

    async def _mutation_cycle(self, strategy_name: str, wins: int, losses: int, n: int) -> None:
        """Orchestrate post-mortem -> AI mutation -> hot-swap for a dead strategy."""
        try:
            instance = next(
                (s for s in self.strategies if getattr(s, "name", "") == strategy_name), None
            )
            if instance is None or strategy_name not in STRATEGY_SPECS:
                # Not mutable (no spec) -> stays quarantined (can't synthesize a variant).
                logger.info("strategy %s not mutable; left quarantined", strategy_name)
                return

            old_params = self.strategy_mutator.extract_params(instance, strategy_name)
            self.strategy_manager.mark_mutating(f"{strategy_name}-g0")
            post_mortem = self.strategy_manager.post_mortem(
                {
                    "strategy_id": strategy_name,
                    "name": strategy_name,
                    "generation": 0,
                    "trailing_win_rate": round(wins / n, 4) if n else 0.0,
                    "trailing_n": n,
                    "wins": wins,
                    "losses": losses,
                    "params": old_params,
                },
                diagnosis="volatility regime shift / whipsaw chop",
            )

            new_params, diagnosis = await self.strategy_mutator.mutate(
                post_mortem, strategy_name, tick_context=self._mutation_tick_context()
            )
            new_instance = self.strategy_mutator.build_instance(strategy_name, new_params)
            # Set the instance name so decisions stay tagged by the base name.
            new_instance.name = strategy_name

            # Atomically hot-swap in the new variant + re-enable.
            self.strategies = [
                new_instance if getattr(s, "name", "") == strategy_name else s
                for s in self.strategies
            ]
            self.strategy_manager.hot_swap(
                f"{strategy_name}-g0", new_instance, new_params=new_params
            )
            self._disabled_strategies.discard(strategy_name)
            self._strategy_outcomes[strategy_name] = deque(maxlen=STRATEGY_KILL_WINDOW)
            logger.info(
                "MUTATED %s -> %s (params=%s)", strategy_name, diagnosis, new_params,
            )

            # Broadcast the mutation card over Telegram.
            self._emit_mutation_card(strategy_name, wins, losses, n, new_params, diagnosis)
        except Exception as exc:  # noqa: BLE001 - mutation must never crash the loop
            logger.warning("mutation cycle for %s failed: %s", strategy_name, exc)

    def _mutation_tick_context(self) -> dict[str, Any]:
        """A light snapshot of recent micro-structure for the mutator."""
        prices = [p for _, p in self.state.price_history[-60:] if p is not None]
        return {
            "regime": self.state.regime,
            "btc_price": self.state.btc_price,
            "news_sentiment": self.state.news_sentiment,
            "recent_prices": prices[-5:] if prices else [],
        }

    def _emit_mutation_card(
        self,
        strategy_name: str,
        wins: int,
        losses: int,
        n: int,
        new_params: dict[str, float],
        diagnosis: str,
    ) -> None:
        """Push the rich mutation status card verbatim to Telegram (no Ollama)."""
        edge = new_params.get("min_edge", 0.0)
        text = (
            "🧬 AUTO-KILL & MUTATION EVENT\n"
            f"❌ Killed: {strategy_name} (Trailing Win Rate: {wins / n * 100:.0f}% over {n} trades)\n"
            f"🔍 Diagnosis: {diagnosis}\n"
            f"✨ Spawned: {strategy_name} (mutated: edge floor {edge * 100:.1f}%, "
            f"{len(new_params)} params)\n"
            f"🟢 Engine Status: Healthy (active strategies: {len(self.strategy_manager.active())})"
        )
        # TELEGRAM SPAM PURGE: the mutation card is routine engine chatter (not a
        # fill, a whale call or the hourly recap), so it stays in the local log
        # unless verbose broadcast is explicitly enabled.
        if not broadcast_policy.verbose_broadcast_enabled():
            logger.info("mutation card (telegram suppressed): %s", text)
            return
        if self.agent is not None:
            with contextlib.suppress(Exception):
                asyncio.create_task(self.agent.broadcast_status_card(text))
        else:
            self._deduped_send(text)
        logger.info("mutation card: %s", text)

    def _build_strategies(self, settings: Settings) -> list[Any]:
        s = settings.strategies
        out: list[Any] = []
        if s.late_scalp.enabled:
            c = s.late_scalp
            out.append(LateScalpStrategy(
                min_time_remaining=c.min_time_remaining,
                max_time_remaining=c.max_time_remaining,
                min_prob=c.min_prob,
                max_prob=c.max_prob,
                min_window_delta_pct=c.min_window_delta_pct,
                min_ev_threshold=settings.trading.min_ev_threshold,
            ))
        if s.market_maker.enabled:
            c = s.market_maker
            out.append(MarketMakerStrategy(
                min_time_remaining=c.min_time_remaining,
                levels=c.levels,
                min_spread=c.min_spread,
                refresh_seconds=c.refresh_seconds,
                spot_move_pct=c.spot_move_pct,
                min_edge=c.min_edge,
            ))
        if s.crowd_follow.enabled:
            c = s.crowd_follow
            out.append(CrowdFollowStrategy(
                min_time_remaining=c.min_time_remaining,
                max_time_remaining=c.max_time_remaining,
                min_contract_price=c.min_contract_price,
            ))
        if getattr(s, "crowd_fade", None) is not None and s.crowd_fade.enabled:
            c = s.crowd_fade
            out.append(CrowdFadeStrategy(
                min_time_remaining=c.min_time_remaining,
                max_time_remaining=c.max_time_remaining,
                min_contract_price=c.min_contract_price,
            ))
        if s.iv_mispricing.enabled:
            out.append(IvMispricingStrategy(min_divergence=s.iv_mispricing.min_divergence))
        # Three tagged intra-window strategies (always on).
        from btc_edge.strategies.intra_window import (
            EarlyScalpStrategy,
            LateSnipeStrategy,
            MomentumBreakStrategy,
        )

        out.append(EarlyScalpStrategy())
        out.append(MomentumBreakStrategy())
        out.append(LateSnipeStrategy())
        # Isolated hourly sniper lane (EST-window-gated, paper-first via shadow_only).
        # Registered alongside the 15m strategies so the lifecycle manager can
        # quarantine it independently; its evaluate() is time-gated and stays flat
        # outside the 3 PM / 5 PM Eastern windows.
        self.hourly_lane = None
        if settings.hourly.enabled:
            from btc_edge.strategies.hourly_sniper import HourlySniperStrategy

            self.hourly_lane = HourlySniperStrategy(config=settings.hourly)
            out.append(self.hourly_lane)
        return out

    async def _cancel_stale_orders(self) -> None:
        """Cancel stale resting orders for venues that just rolled over.

        A 15m window rollover leaves last-minute maker/limit orders from the prior
        candle resting on the book; clearing them prevents the bot from carrying a
        stale bias into the new window.
        """
        if not self._rollover_venues:
            return
        venues = self._rollover_venues
        self._rollover_venues = set()
        if "polymarket" in venues and self.router.poly_client is not None:
            try:
                await self.router.poly_client.cancel_all()
                logger.info("polymarket: cancelled stale resting orders on rollover")
            except Exception as exc:  # noqa: BLE001 - best-effort
                logger.warning("polymarket cancel_all failed: %s", exc)

    def _sync_window(self, now: float) -> None:
        """Detect rollover for each trading window and settle the expired one."""
        # Snapshot the wallet at the top of each 15m window (35% reserve floor).
        self._maybe_snapshot_wallet_scaler(now)
        from btc_edge.connectors.poly_client import compute_window_ts
        from btc_edge.features.indicators import time_weighted_average

        # Each asset (BTC/ETH/SOL) settles on its own 60s TWAP reference, so resolve
        # the spot + history PER VENUE inside the loop rather than once for BTC.
        for tf, venue, _ in TRADING_WINDOWS:
            if venue == "kalshi_gld":
                from btc_edge.gold.gold_gate import gld_shadow_enabled

                if not gld_shadow_enabled():
                    continue  # GLD shadow lane paused (GLD_SHADOW_ENABLED=False)
            w = self._windows[(tf, venue)]
            spot, price_history = self._venue_spot(venue)
            ref = time_weighted_average(price_history, 60.0, now) or spot
            window_ts = compute_window_ts(now, tf)
            is_btc_15m = venue == "kalshi" and int(tf) == 900
            if w["window_ts"] is None:
                w["window_ts"] = window_ts
                w["open_price"] = ref
                if is_btc_15m:
                    self._anchor_window_open(window_ts, price_history, spot, now)
                elif ref is not None and venue == "kalshi":
                    self.state.open_strike = ref
                continue
            if window_ts != w["window_ts"]:
                self._settle_window(tf, venue)
                # The settled window's quote snapshot must never leak into the next.
                w["last_valid_quote"] = None
                w["mid_window_quote"] = None
                w["mid_window_model_prob"] = None
                w["decision_quote"] = None
                w["window_ticker"] = None
                w["window_ts"] = window_ts
                w["open_price"] = ref
                # New window -> allow fresh (non-duplicate) orders again.
                self._placed_order_keys.clear()
                self._shadow_logged.clear()
                # Flag the rollover so tick() can cancel stale resting orders.
                self._rollover_venues.add(venue)
                # Expose the new BTC window-open reference to the dashboard / rocket
                # widgets. It is resolved at the EXACT window open (t0) and LOCKED
                # for the window, so a late tick, reconnect or restart can never
                # drift the strike line. Provenance is published alongside it.
                if is_btc_15m:
                    self._anchor_window_open(window_ts, price_history, spot, now)
                elif ref is not None and venue == "kalshi":
                    self.state.open_strike = ref

    def _strike_resolver(self):
        """Lazily build the durable, lock-once strike-anchor resolver."""
        resolver = getattr(self, "_anchor_resolver", None)
        if resolver is not None:
            return resolver
        from btc_edge.features.strike_anchor import StrikeAnchorResolver, StrikeAnchorStore

        store = None
        try:
            store = StrikeAnchorStore()
        except Exception as exc:  # noqa: BLE001 - memory-only is still correct
            logger.warning("strike-anchor store unavailable (%s); memory-only", exc)
        resolver = StrikeAnchorResolver(store=store)
        self._anchor_resolver = resolver
        return resolver

    def _anchor_window_open(self, window_ts: Any, price_history: Any, spot: Any, now: float) -> None:
        """Resolve + publish the BTC 15m strike anchor for ``window_ts``.

        Prefers the venue's own ``floor_strike`` (the BRTI reference the series
        settles against), else the tick printed exactly at ``t0``, and **locks**
        the result for the window. When nothing trustworthy is available it
        publishes ``open_strike = None`` with an explicit ``resolution_mode`` of
        ``pending``/``stale`` rather than silently reusing a previous window's
        value or a boundary-straddling 60s average.
        """
        try:
            kalshi = getattr(self.state, "kalshi_market", None) or {}
            anchor = self._strike_resolver().resolve(
                series="KXBTC15M",
                t0=float(window_ts),
                ticks=price_history or (),
                kalshi_floor=kalshi.get("floor_strike"),
                spot=spot,
                spot_ts=float(now),
                now=float(now),
            )
            self.state.open_strike = anchor.anchor_price if anchor.usable else None
            self.state.open_strike_anchor = anchor.as_payload()
            if not anchor.usable:
                logger.warning(
                    "Blocking trade: Kalshi strike not locked yet for %s (mode=%s)",
                    anchor.window_id, anchor.resolution_mode.value,
                )
        except Exception as exc:  # noqa: BLE001 - anchor resolution must never kill the loop
            logger.warning("strike anchor resolution failed: %s", exc)

    def _settle_window(self, tf: int, venue: str) -> None:
        w = self._windows[(tf, venue)]
        spot, price_history = self._venue_spot(venue)
        from btc_edge.features.indicators import time_weighted_average

        # Settle against the 60s TWAP reference (matching the market's oracle),
        # not the instantaneous spot, so the recorded outcome aligns with how the
        # venue actually resolves the window.
        ref = time_weighted_average(price_history, 60.0, time.time()) or spot
        open_price = w["open_price"]
        if ref is None or open_price is None or open_price <= 0:
            self._open = [p for p in self._open if not (p.get("tf") == tf and p.get("venue") == venue)]
            return
        outcome = 1.0 if ref >= open_price else 0.0
        # King-Strike sleeve settlement: finalize any shadow setups for this window.
        if venue == "kalshi":
            ks = self._get_king_strike()
            if ks is not None:
                ks.on_settle(int(w.get("window_ts") or 0), int(outcome), ref)
        # Grade the AI's own directional call (shadow W/L) independent of any real
        # money: "up" when the calibrated model prob >= 0.5, else "down".
        model_prob = float(w.get("last_model_prob", 0.5) or 0.5)
        shadow_called_up = model_prob >= 0.5
        shadow_won = shadow_called_up == (outcome >= 0.5)
        # 2B: feed the per-asset Brier calibration (model prob vs market mid).
        cal = getattr(self, "_asset_calibration", None)
        if cal is not None:
            mid = float((w.get("last_features") or {}).get("contract_price", 0.5) or 0.5)
            cal.record(self._asset_for_venue(venue), model_prob, mid, outcome)
        if shadow_won:
            self._shadow_wins += 1
        else:
            self._shadow_losses += 1
        # Per-asset AI SHADOW W/L ledger (BTC/ETH/SOL) — feeds the hourly recap's
        # "Shadow Record" block so the operator sees which engine's AI is sharpest.
        shadow_key = self._ledger_key(venue)
        if shadow_key:
            if shadow_won:
                self._shadow_ledgers[shadow_key]["wins"] += 1
            else:
                self._shadow_ledgers[shadow_key]["losses"] += 1
        pnl = self._settle_positions(tf, venue, outcome)
        # 🥇 GLD oracle-basis logging (shadow-only): spot vs Kalshi settlement value,
        # so feed-to-oracle alignment is verified over 200+ windows before live money.
        if venue == "kalshi_gld":
            from btc_edge.gold.gold_gate import log_oracle_basis

            gld_spot = getattr(self.state, "gld_price", None)
            if gld_spot is not None:
                log_oracle_basis(
                    spot_xau_at_close=float(gld_spot),
                    kalshi_settlement_value=float(open_price or 0.0),
                    window_start_ts=int(w.get("window_ts") or 0),
                )
        # Windowed wallet scaler: feed the BTC 15m outcome into the loss-streak brake.
        if venue == "kalshi" and tf == 900 and pnl != 0.0:
            self.wallet_scaler.record_outcome(pnl > 0)
        # Update the per-engine REAL W/L ledger (BTC/ETH/SOL; flat windows don't count).
        ledger_key = self._ledger_key(venue)
        if ledger_key and pnl != 0.0:
            if pnl > 0:
                self._engine_ledgers[ledger_key]["wins"] += 1
            else:
                self._engine_ledgers[ledger_key]["losses"] += 1
        # Command Deck: the grader finished a real settlement pass.
        self._ops_graded_rounds += 1
        self._ops_beat("grader", self._ops_graded_rounds)
        # Grade + retrain the SHADOW paper-trades for this window (Brier + Hedge).
        self._shadow_brain.settle(f"{venue}-{tf}-{w.get('window_ts')}", int(outcome))
        # Enforce the strategy-guard health kill switch: after settlement, demote
        # any ``live`` strategy whose rolling Brier/drawdown has broken.
        self._enforce_strategy_health_guards()
        if w["last_features"]:
            ens = self._ensembles[(tf, venue)]
            self._record_and_gate(
                ens, tf, venue, w["last_features"], outcome, open_price, ref, window=w
            )
        # Feed the online calibration engine (bounded autonomous layer) with this
        # resolved window. Freezes learning when the order-book/feed telemetry is stale.
        self._feed_calibration(tf, venue, int(outcome), w)
        self._total_pnl += pnl
        self._equity_curve.append((time.time(), self._total_pnl))
        # --- UNIFIED HOURLY RECAP: accumulate instead of broadcasting ---------
        # Per-window settlement cards are NO LONGER sent to Telegram (three assets
        # x four windows = up to 12 cards/hour buried the Whale Calls). Each closed
        # window is folded into the SQLite hourly rollup and reported ONCE at :00.
        try:
            self._hourly_rollup.record_window(
                asset=self._ledger_key(venue) or self._asset_for_venue(venue),
                pnl=pnl,
                shadow_won=shadow_won,
                real_won=(pnl > 0) if pnl != 0.0 else None,
                window_ts=time.time(),
            )
        except Exception as exc:  # noqa: BLE001 - accumulation must never block settlement
            logger.debug("hourly rollup record failed: %s", exc)
        # Local-log-only round-outcome line (verbose broadcast re-enables Telegram).
        self._notify_window_settlement(venue, outcome, pnl)
        if len(self._equity_curve) > 200:
            self._equity_curve = self._equity_curve[-200:]

    def _feed_calibration(self, tf: int, venue: str, y: int, w: dict[str, Any]) -> None:
        """Feed a resolved window into the online calibration engine (never raises)."""
        del tf, w
        try:
            from btc_edge.autonomous_calibration import get_calibration_engine

            engine = get_calibration_engine()
            raw_prob = float(self.state.model_prob.get(venue, 0.5))
            # Feed the real per-archetype swarm decomposition so the Hedge weight layer
            # adapts on true sub-strategy signals, not a flat arbiter blend.
            swarm = self.state.swarm.get(venue) or {}
            sub_agent_probs = swarm.get("archetype_probs") or {
                "momentumAgent": raw_prob, "orderflowAgent": raw_prob,
                "volatilityAgent": raw_prob,
            }
            now = time.time()
            feed_age = now - getattr(self.state, "feed_updated_at", now)
            stale = feed_age > 2.0
            engine.on_settlement(
                raw_prob=raw_prob, y=int(y), stale=stale,
                sub_agent_probs=dict(sub_agent_probs),
            )
        except Exception as exc:  # noqa: BLE001 - calibration must never crash the loop
            logger.debug("calibration feed failed: %s", exc)

    def _capture_calibration_tick(
        self, venue: str, d: Any, entry_mode: str, fill_price: float
    ) -> None:
        """Record the raw decision tick (lifecycle + fill price) for calibration."""
        try:
            from btc_edge.autonomous_calibration import DecisionTickRecord, get_calibration_engine

            # Venue-specific market + spot + strike: ETH/SOL have their own feeds and
            # contracts, so a calibration tick must never borrow BTC's price/strike.
            kal = self._venue_market(venue, "15m")
            mid = float(kal.get("prob_up") or 0.5)
            prob = float(getattr(d, "prob_estimate", 0.5) or 0.5)
            # Real per-archetype sub-strategy decomposition from the 20-agent swarm
            # (tape_sniper / strike_pinner / mean_reverter / book_watcher), falling back
            # to a flat proxy when the swarm snapshot isn't populated yet.
            swarm = self.state.swarm.get(venue) or {}
            sub = swarm.get("archetype_probs") or {
                "momentumAgent": prob, "orderflowAgent": prob, "volatilityAgent": prob,
            }
            # Normalized strike distance: (spot - strike) / (vol_per_sec * sqrt(tte)).
            spot = self._venue_spot(venue)[0]
            # Authoritative Kalshi floor_strike ONLY — no cap_strike/open_price/spot
            # fallback. A missing strike is skipped below (dist stays 0), never
            # approximated from a candle open or live spot.
            strike = kal.get("floor_strike")
            close_ts = kal.get("close_time")
            tte = max(0.0, float(close_ts) - time.time()) if close_ts else 0.0
            dist = 0.0
            if spot is not None and strike is not None and strike > 0:
                vol_per_sec = max(self._realized_vol_proxy(), 1e-6)
                dist = (spot - strike) / (vol_per_sec * math.sqrt(max(tte, 1.0)))
            get_calibration_engine().record_tick(DecisionTickRecord(
                ts=time.time(), venue=venue, side=str(getattr(d, "side", "up")),
                raw_model_prob=prob,
                sub_agent_probs=dict(sub),
                normalized_strike_dist=round(dist, 4),
                book_imbalance=float(swarm.get("book_imbalance", 0.0) or 0.0),
                kalshi_mid_price=mid,
                seconds_to_expiry=round(tte, 3), entry_price=float(fill_price),
                execution_lifecycle=entry_mode,
                fill_price=float(fill_price) if entry_mode == "maker_filled" else None,
            ))
        except Exception as exc:  # noqa: BLE001 - capture must never crash the loop
            logger.debug("calibration tick capture failed: %s", exc)

    def _realized_vol_proxy(self) -> float:
        """Per-second realized-vol proxy from the trailing price history (best-effort)."""
        try:
            prices = [p for _, p in self.state.price_history if p is not None]
            if len(prices) < 2:
                return 1e-6
            rets = [math.log(prices[i] / prices[i - 1]) for i in range(1, len(prices))]
            mean = sum(rets) / len(rets)
            var = sum((r - mean) ** 2 for r in rets) / len(rets)
            per_sec = math.sqrt(var)
            return per_sec if per_sec > 0 else 1e-6
        except Exception:  # noqa: BLE001
            return 1e-6

    def _sample_calibration_mid(self, ctx: MarketContext) -> None:
        """Advance in-flight post-fill markouts with the live contract mid (never raises)."""
        try:
            from btc_edge.autonomous_calibration import get_calibration_engine

            get_calibration_engine().sample_mid(time.time(), float(ctx.contract_price))
        except Exception as exc:  # noqa: BLE001 - markout sampling must never crash
            logger.debug("calibration markout sample failed: %s", exc)

    def _arm_anti_snipe(self, order_id: str, side: str) -> None:
        """Arm the anti-snipe reflex: cancel the resting maker on an adverse impulse."""
        try:
            from btc_edge.fast_quorum_feed import get_quorum_feed

            quorum = get_quorum_feed()
            if quorum is None:
                return
            quorum.maker_side = side

            def _cancel(_reason: str) -> None:
                client = self.router.kalshi_client
                if client is not None:
                    asyncio.create_task(client.cancel_order(order_id))

            quorum.maker_cancel_callback = _cancel
        except Exception as exc:  # noqa: BLE001 - arming must never crash
            logger.debug("anti-snipe arm failed: %s", exc)

    def _disarm_anti_snipe(self) -> None:
        try:
            from btc_edge.fast_quorum_feed import get_quorum_feed

            quorum = get_quorum_feed()
            if quorum is not None:
                quorum.maker_side = None
                quorum.maker_cancel_callback = None
        except Exception:  # noqa: BLE001
            pass

    def _calibrate_model_prob(self, prob: float) -> float:
        """Apply online probability calibration to the model's up-probability (never raises)."""
        try:
            from btc_edge.autonomous_calibration import get_calibration_engine

            return get_calibration_engine().calibrate_probability(prob, "up")
        except Exception as exc:  # noqa: BLE001 - calibration must never crash the loop
            logger.debug("model calibration failed: %s", exc)
            return prob

    def _apply_settlement_lock(self, prob: float, time_remaining: float,
                               open_price: float) -> float:
        """Override the model prob with the analytic final-60s settlement probability."""
        if time_remaining > 60.0:
            return prob
        try:
            from btc_edge.fast_quorum_feed import SettlementLockEngine, get_quorum_feed

            lock = self._settlement_lock
            if lock is None or abs(lock.target_strike - open_price) > 1e-9:
                lock = SettlementLockEngine(open_price)
                self._settlement_lock = lock
                self._last_lock_sec = 0
            quorum = get_quorum_feed()
            synthetic = quorum.synthetic_brti if quorum is not None else self.state.btc_price
            if synthetic is None:
                return prob
            # Record one BRTI print per 1-second boundary in the final minute.
            sec = int(time.time())
            if sec != getattr(self, "_last_lock_sec", 0):
                self._last_lock_sec = sec
                lock.record_print(synthetic)
            sigma_1s = max(self._realized_vol_proxy() * synthetic, 1e-6)
            override = lock.endgame_override(synthetic, sigma_1s, time_remaining)
            if override is not None:
                return float(override)
        except Exception as exc:  # noqa: BLE001 - override must never crash the loop
            logger.debug("settlement lock override failed: %s", exc)
        return prob

    def _record_and_gate(
        self,
        ens: ProbabilityEnsemble,
        tf: int,
        venue: str,
        features: dict[str, Any],
        outcome: float,
        open_price: float,
        spot: float,
        window: dict[str, Any] | None = None,
    ) -> None:
        """Record the resolved window and update the model directly (no gate)."""
        from btc_edge.ml.model import feature_dict
        from btc_edge.ml.promotion_gate import WindowEvaluation, classify_3regime

        normalized = feature_dict(features, tf)
        abs_move_pct = abs(spot - open_price) / open_price * 100.0
        regime = classify_3regime(abs_move_pct)

        # Record the resolved window to the OOS ledger (the "brain").
        book_quote = _recorded_book_quote(window)
        w_floor_strike = (window or {}).get("floor_strike")
        # P2-1: record Kalshi's quadratic taker fee at the live YES ask (EV
        # consumers recompute it per side); legacy flat 0.015 only without a quote.
        from btc_edge.backtest.fee_models import is_kalshi_venue, kalshi_taker_fee_per_contract

        _yes_ask = (book_quote or {}).get("yes_ask")
        w_fee_rate = (
            kalshi_taker_fee_per_contract(float(_yes_ask))
            if is_kalshi_venue(venue) and _yes_ask and 0.0 < float(_yes_ask) < 1.0
            else 0.015
        )
        self.registry.record_window(WindowEvaluation(
            # The SETTLED window's own start. ``_settle_window`` runs on the first
            # tick of the NEXT window, so ``now // tf`` labelled every row with the
            # following window's start (off by one window).
            window_start_sec=_settled_window_start(window, tf),
            strike_price=open_price,
            close_price=spot,
            outcome=1 if outcome >= 0.5 else 0,
            regime=regime,
            market_key=venue,  # venue-scoped OOS sample (kalshi vs polymarket)
            features=normalized,
            market_ask_up=(book_quote or {}).get("yes_ask"),
            market_ask_down=(book_quote or {}).get("no_ask"),
            yes_bid=(book_quote or {}).get("yes_bid"),
            no_bid=(book_quote or {}).get("no_bid"),
            spread_cents=(book_quote or {}).get("spread_cents"),
            floor_strike=w_floor_strike,
            fee_rate=w_fee_rate,
            model_prob_up=_recorded_model_prob(window),
        ))

        # Direct online learning — no champion/challenger gate.
        ens.update(features, outcome, tf)
        ens.schedule_retrain()  # non-blocking: trains off-thread, atomic booster swap
        # Persist the resolved window (dataset snapshot/outcome + swarm + brain ledger).
        self._persist_learning(tf, venue, features, outcome, ens, regime, open_price, spot, window)

    def _get_brain_dataset(self) -> Any:
        """Lazily create + start the unified brain dataset (never raises)."""
        ds = getattr(self, "_brain_dataset", None)
        if ds is None:
            try:
                from btc_edge.ml.brain_dataset import BrainDataset

                ds = BrainDataset()
                ds.start()
                self._brain_dataset = ds
            except Exception as exc:  # noqa: BLE001
                logger.debug("brain dataset init failed: %s", exc)
                return None
        return ds

    def _get_king_strike(self) -> Any:
        """Lazily create the isolated King-Strike sleeve (never raises)."""
        ks = getattr(self, "_king_strike", None)
        if ks is None:
            try:
                from btc_edge.strategies.king_strike import KingStrikeSleeve

                ks = KingStrikeSleeve(
                    dataset=self._get_brain_dataset(),
                    kalshi_client=self.kalshi_client,
                )
                self._king_strike = ks
            except Exception as exc:  # noqa: BLE001
                logger.debug("king-strike sleeve init failed: %s", exc)
                return None
        return ks

    def _king_strike_tick(self, ctx: Any) -> None:
        """Feed the BTC context into the isolated Sleeve B (shadow-only by default)."""
        ks = self._get_king_strike()
        if ks is None:
            return
        try:
            ks.on_tick(
                spot_history=self.state.price_history,
                strike=ctx.window_open_price,
                time_remaining=ctx.time_remaining,
                yes_bid=ctx.best_bid,
                yes_ask=ctx.best_ask,
                ask_size=5.0,
                bankroll=self._total_wallet_usd(),
                window_id=ctx.window_ts,
            )
        except Exception as exc:  # noqa: BLE001 - sleeve B must never break Sleeve A
            logger.debug("king-strike tick failed: %s", exc)

    def _record_execution(self, *, venue: str, side: str, price: float, size: float,
                          fee: float, order_id: str, fill_ts: float) -> None:
        """Record a fill to ``execution_ledger`` + schedule +15s/+60s markouts.

        Markout prices are captured from the live BTC spot buffer (``price_history``)
        at +15s / +60s so adverse selection is measurable; settlement markout is
        written later by ``_settle_positions``.
        """
        # Live-fill counter (feeds the Supervisor's zero-fill watchdog).
        self._live_fills += 1
        ds = self._get_brain_dataset()
        if ds is None:
            return
        try:
            ds.record_execution({
                "order_id": order_id,
                "window_id": (int(fill_ts) // 900) * 900,
                "asset": self._asset_for_venue(venue),
                "venue": venue,
                "side": side,
                "post_only_maker_price": float(price),
                "size": float(size),
                "fill_status": "filled",
                "fill_ts": fill_ts,
                "queue_time_ms": 0.0,
                "fee_paid": float(fee),
                "markout_15s": None,
                "markout_60s": None,
                "markout_settlement": None,
            })
        except Exception as exc:  # noqa: BLE001
            logger.debug("execution record failed: %s", exc)
        # Async +15s / +60s markout captures (best-effort, never block the loop).
        for delay, field in ((15.0, "markout_15s"), (60.0, "markout_60s")):
            try:
                loop = asyncio.get_running_loop()
                loop.call_later(
                    delay,
                    lambda f=field, o=order_id: self._capture_markout(o, f),
                )
            except RuntimeError:
                pass

    def _capture_markout(self, order_id: str, field: str) -> None:
        """Write a deferred markout price for ``order_id`` (spot at capture time)."""
        ds = self._get_brain_dataset()
        if ds is None:
            return
        prices = [p for _, p in self.state.price_history if p is not None]
        if not prices:
            return
        ds.record_execution_markout(order_id, field, prices[-1])

    # Part 2: persist the resolved window to the unified dataset + swarm/brain.
    def _persist_learning(self, tf: int, venue: str, features: dict, outcome: float,
                          ens: Any, regime: str, open_price: float, spot: float,
                          window: dict | None) -> None:
        # (1) unified dataset snapshot + outcome (fire-and-forget, batched).
        ds = self._get_brain_dataset()
        if ds is not None:
            try:
                win_id = (int(time.time()) // tf) * tf
                ds.record_snapshot({
                    "window_id": win_id,
                    "asset": self._asset_for_venue(venue),
                    "venue": venue,
                    "features": features,
                    "raw_prob": float(ens.predict(features, tf)),
                    "market_mid": float(features.get("contract_price", 0.5) or 0.5),
                    "book_imbalance": float(features.get("book_imbalance", 0.0) or 0.0),
                    "btc_velocity_15s_bps": float(features.get("btc_velocity_15s_bps", 0.0) or 0.0),
                    "ts": time.time(),
                })
                ds.record_outcome({
                    "window_id": win_id,
                    "asset": self._asset_for_venue(venue),
                    "venue": venue,
                    "outcome": int(outcome >= 0.5),
                    "brier_score": (float(ens.predict(features, tf)) - float(outcome)) ** 2,
                })
            except Exception as exc:  # noqa: BLE001
                logger.debug("brain dataset record failed: %s", exc)
        # (2) Shadow-update the 20-agent swarm on the resolved window (online SGD +
        # Brier EMA) so its consensus keeps learning alongside the ensemble.
        self.swarm.update(self._swarm_feats(features, tf), outcome)
        self._persist_registry()
        # Command Deck: the brain finished a real learning pass.
        self._ops_beat("brain", len(ens._history_y))
        logger.info(
            "brain learn %s %ds: outcome=%s regime=%s samples=%d",
            venue, tf, "up" if outcome >= 0.5 else "down", regime, len(ens._history_y),
        )

        # Persist the resolved window to the SQLite brain ledger.
        if self.brain is not None:
            ws = (int(time.time()) // tf) * tf
            updown = "up" if outcome >= 0.5 else "down"
            # Model probability for calibration. ``w`` is the resolved-window dict the
            # caller owns (passed as ``window``); it is NOT in this method's scope, so
            # falling back to an empty dict keeps the brain ledger write alive instead
            # of raising ``NameError: name 'w' is not defined`` mid-settlement.
            model_prob = float((window or {}).get("last_model_prob", 0.5) or 0.5)
            # Brier score: (predicted_prob - actual_outcome)^2
            actual = 1.0 if outcome >= 0.5 else 0.0
            brier = round((model_prob - actual) ** 2, 4)
            if venue == "kalshi":
                self.brain.record_outcome({
                    "window_start_ts": ws, "regime": regime,
                    "kalshi_strike": open_price, "kalshi_close": spot, "kalshi_outcome": updown,
                    "model_prob_up": model_prob, "brier_score": brier,
                })
            elif venue == "kalshi_eth":
                self.brain.record_outcome({
                    "window_start_ts": ws, "regime": regime,
                    "eth_strike": open_price, "eth_close": spot, "eth_outcome": updown,
                    "model_prob_up": model_prob, "brier_score": brier,
                })
            elif venue == "kalshi_sol":
                self.brain.record_outcome({
                    "window_start_ts": ws, "regime": regime,
                    "sol_strike": open_price, "sol_close": spot, "sol_outcome": updown,
                    "model_prob_up": model_prob, "brier_score": brier,
                })
            else:
                self.brain.record_outcome({
                    "window_start_ts": ws, "regime": regime,
                    "poly_strike": open_price, "poly_close": spot, "poly_outcome": updown,
                    "model_prob_up": model_prob, "brier_score": brier,
                })

    def _persist_registry(self) -> None:
        """Best-effort persist the registry to SQLite (throttled, never crashes)."""
        now = time.time()
        if now - getattr(self, "_last_registry_save", 0.0) < 60.0:
            return
        self._last_registry_save = now
        try:
            from btc_edge.db.session import Database
            from btc_edge.ml.strategy_registry import save_registry

            db = Database(self.settings.db_path)
            save_registry(db.session(), self.registry)
            db.close()
        except Exception as exc:  # noqa: BLE001 - persistence is best-effort
            logger.warning("registry persist failed: %s", exc)

    def _settle_positions(self, tf: int, venue: str, outcome: float) -> float:
        pnl = 0.0
        remaining: list[dict[str, Any]] = []
        for pos in self._open:
            if pos.get("tf") != tf or pos.get("venue") != venue:
                remaining.append(pos)
                continue
            payoff = outcome if pos["side"] == "up" else (1.0 - outcome)
            if pos["action"] == "buy":
                trade_pnl = (payoff - pos["price"]) * pos["size"] - pos["fee"]
            else:
                trade_pnl = (pos["price"] - payoff) * pos["size"] - pos["fee"]
            pnl += trade_pnl
            self.state.last_settled_bet = {
                "id": f"{venue}-{pos['side']}-{int(time.time())}",
                "t": time.time(),
                "venue": venue,
                "dir": pos.get("side", "up"),
                "cents": round(float(pos.get("price", 0.5)) * 100),
                "size": pos.get("size", 0.0),
                "won": trade_pnl > 0,
                "pnlUsd": trade_pnl,
                "strategy": pos.get("strategy", ""),
                "dollarCost": round(float(pos.get("price", 0.5)) * pos.get("size", 0.0), 2),
                "exitType": pos.get("exit_type", "SETTLED"),
            }
            # Clean win/loss Telegram ping (throttled) so the operator sees the result.
            self._maybe_alert_settlement(pos, trade_pnl)
            # Grade the critic: a settled loss arms its consecutive-loss circuit
            # breaker (60-minute cooldown) for that asset; a win resets the streak.
            if self._critic is not None:
                try:
                    if trade_pnl < 0:
                        self._critic.record_loss(self._asset_for_venue(venue))
                    else:
                        self._critic.record_win(self._asset_for_venue(venue))
                except Exception as exc:  # noqa: BLE001 - never block settlement
                    logger.debug("critic record outcome failed: %s", exc)
            if self.brain is not None and pos.get("trade_id"):
                self.brain.record_trade({
                    "trade_id": pos["trade_id"],
                    "venue": venue,
                    "window_start_ts": (int(time.time()) // tf) * tf,
                    "placed_at": pos.get("ts", time.time()),
                    "dir": pos.get("side", "up"),
                    "entry_cents": round(float(pos.get("price", 0.5)) * 100),
                    "contracts": pos.get("size", 0.0),
                    "btc_price_at_entry": pos.get("btc_price"),
                    "status": "settled",
                    "settled_pnl_usd": trade_pnl,
                    "won": 1 if trade_pnl > 0 else 0,
                })
            m = self._metric(pos["strategy"])
            m["wins"] += 1 if trade_pnl > 0 else 0
            m["losses"] += 1 if trade_pnl < 0 else 0
            self._record_strategy_outcome(pos["strategy"], trade_pnl > 0)
            m["pnl_usd"] += trade_pnl
            if m["trades"]:
                m["win_rate"] = m["wins"] / m["trades"]
            vs = self._venue_stats[venue]
            vs["wins"] += 1 if trade_pnl > 0 else 0
            vs["losses"] += 1 if trade_pnl < 0 else 0
            self._recent_trades.append({
                "ts": time.time(),
                "tf": tf,
                "venue": pos.get("venue", ""),
                "strategy": pos["strategy"],
                "side": pos["side"],
                "action": pos["action"],
                "price": pos["price"],
                "size": pos["size"],
                "notional": pos.get("notional", pos["price"] * pos["size"]),
                "fee": pos["fee"],
                "pnl": trade_pnl,
            })
            self._append_trade_log({
                "type": "settle", "ts": time.time(), "tf": tf,
                "venue": pos.get("venue", ""), "strategy": pos["strategy"],
                "side": pos["side"], "action": pos["action"], "price": pos["price"],
                "size": pos["size"], "notional": pos.get("notional"),
                "fee": pos["fee"], "pnl": trade_pnl,
            })
        self._open = remaining
        self._recent_trades = self._recent_trades[-50:]
        self._venue_stats[venue]["pnl_usd"] += pnl
        self.safety.record_pnl(pnl)
        return pnl

    def _micro_acceleration(self, now: float) -> float:
        """1-minute candle delta acceleration from the live price history.

        Buckets ``(ts, price)`` samples into 60s candles, computes close-to-close
        returns, and returns the acceleration (last delta - previous delta) — the
        same ``indicators.micro_acceleration`` signal the backtest uses. Returns 0
        when there isn't enough history yet.
        """
        samples = self.state.price_history
        if len(samples) < 3:
            return 0.0
        closes_by_bucket: dict[int, float] = {}
        for ts, p in samples:
            if p is None:
                continue
            try:
                closes_by_bucket[int(float(ts) // 60.0)] = float(p)
            except (TypeError, ValueError):
                continue
        closes = [closes_by_bucket[k] for k in sorted(closes_by_bucket)]
        deltas: list[float] = []
        for i in range(1, len(closes)):
            prev = closes[i - 1]
            if prev > 0:
                deltas.append((closes[i] - prev) / prev)
        return indicators.micro_acceleration(deltas)

    def _tape_feats(self) -> dict:
        """Short-horizon tape features derived from the 1s price buffer.

        We don't yet run a true 100ms tape, but the 1s buffer still exposes the
        short-horizon velocity + realized vol the swarm's Tape Sniper archetype
        needs, instead of leaving those inputs flat at 0 (which made the Tape
        Snipers dead weight). Velocity is percent-per-second; realized vol is
        annualized to match ``realized_vol_60s``.
        """
        prices = [p for _, p in self.state.price_history if p is not None]
        if len(prices) < 3:
            return {"micro_velocity_500ms": 0.0, "micro_velocity_2s": 0.0, "realized_vol_10s": 0.0}
        last, prev, anchor = prices[-1], prices[-2], prices[-3]
        v500 = (last - prev) / prev * 100.0 if prev > 0 else 0.0
        v2s = (last - anchor) / anchor * 100.0 if anchor > 0 else 0.0
        rv10 = realized_vol_from_prices(prices[-10:], sample_hz=FEED_SAMPLE_HZ)
        return {"micro_velocity_500ms": v500, "micro_velocity_2s": v2s, "realized_vol_10s": rv10}

    def _swarm_feats(self, feats: dict, tf: int, spread_cents: float = 2.0) -> dict:
        """Map the trading-loop feature dict to the swarm's feature set.

        Short-horizon tape features (micro_velocity_*, realized_vol_10s) are
        derived from the 1s price buffer via :meth:`_tape_feats` so the Tape
        Sniper archetype receives real signal at the current feed cadence.
        """
        tape = self._tape_feats()
        return {
            "micro_velocity_500ms": tape["micro_velocity_500ms"],
            "micro_velocity_2s": tape["micro_velocity_2s"],
            "micro_acceleration": float(feats.get("micro_acceleration", 0.0)),
            "realized_vol_10s": tape["realized_vol_10s"],
            "realized_vol_60s": float(feats.get("realized_vol", 0.0)),
            "strike_distance_zscore": float(feats.get("window_delta_pct", 0.0)) / 10.0,
            "orderbook_imbalance": float(feats.get("book_imbalance", 0.0)),
            "spread_cents": spread_cents,
            "time_remaining_norm": float(feats.get("time_remaining", 0.0)) / max(tf, 1),
            "news_sentiment": float(feats.get("news_sentiment", 0.0)),
        }

    def _venue_spot(self, venue: str) -> tuple[float | None, list[tuple[float, float]]]:
        """Return ``(spot, price_history)`` for a venue (BTC vs ETH/SOL alt engines)."""
        if venue == "kalshi_eth":
            return (
                getattr(self.state, "eth_price", None),
                getattr(self.state, "eth_price_history", []),
            )
        if venue == "kalshi_sol":
            return (
                getattr(self.state, "sol_price", None),
                getattr(self.state, "sol_price_history", []),
            )
        if venue == "kalshi_gld":
            # 🥇 No live gold spot feed yet — the gold lane is shadow-only (no spot
            # -> no decisions -> no orders), plus the gld_live_guard hard-blocks.
            return getattr(self.state, "gld_price", None), getattr(self.state, "gld_price_history", [])
        return self.state.btc_price, self.state.price_history

    def _venue_market(self, venue: str, label: str) -> dict[str, Any]:
        """Return the market/orderbook dict for a venue (BTC vs ETH/SOL alt engines)."""
        if venue == "kalshi_eth":
            return getattr(self.state, "kalshi_eth_market", {}) or {}
        if venue == "kalshi_sol":
            return getattr(self.state, "kalshi_sol_market", {}) or {}
        if venue == "kalshi_gld":
            return getattr(self.state, "kalshi_gld_market", {}) or {}
        if venue == "kalshi":
            return self.state.kalshi_market or {}
        return self.state.polymarket_markets.get(label, {})

    @staticmethod
    def _ledger_key(venue: str) -> str | None:
        """Map a venue to its per-engine W/L ledger key (BTC/ETH/SOL)."""
        if venue == "kalshi":
            return "BTC"
        if venue == "kalshi_eth":
            return "ETH"
        if venue == "kalshi_sol":
            return "SOL"
        if venue == "kalshi_gld":
            return "GLD"
        return None

    @staticmethod
    def _is_kalshi_venue(venue: str) -> bool:
        """True for the Kalshi BTC engine AND the ETH/SOL/GLD altcoin engines."""
        return venue in ("kalshi", "kalshi_eth", "kalshi_sol", "kalshi_gld")

    def _kalshi_ticker(self, venue: str) -> str:
        """The Kalshi series ticker for a venue (KXBTC15M / KXETH15M / KXSOL15M / KXGOLD15M)."""
        if venue == "kalshi_eth":
            return (getattr(self.state, "kalshi_eth_market", {}) or {}).get("ticker") or "KXETH15M"
        if venue == "kalshi_sol":
            return (getattr(self.state, "kalshi_sol_market", {}) or {}).get("ticker") or "KXSOL15M"
        if venue == "kalshi_gld":
            return (getattr(self.state, "kalshi_gld_market", {}) or {}).get("ticker") or "KXGOLD15M"
        return (self.state.kalshi_market or {}).get("ticker") or "KXBTC15M"

    @staticmethod
    def _venue_label(venue: str) -> str:
        """Human-readable asset + timeframe label for Telegram alerts.

        Makes every fill/settlement/exit message explicit about WHICH contract type
        is being traded (BTC 15m vs ETH 15m vs SOL 15m vs Polymarket BTC), so the
        operator can't confuse a KXBTC15M fill with a KXETH15M one.
        """
        if venue == "kalshi":
            return "BTC 15m"
        if venue == "polymarket":
            return "BTC 15m (PM)"
        if venue == "kalshi_eth":
            return "ETH 15m"
        if venue == "kalshi_sol":
            return "SOL 15m"
        if venue == "kalshi_gld":
            return "GLD 15m"
        return str(venue)

    @staticmethod
    def _asset_for_venue(venue: str) -> str:
        """Short asset token (BTC/ETH/SOL/PM) for the desk-agent dedup keys."""
        if venue in ("kalshi", "polymarket"):
            return "BTC"
        if venue == "kalshi_eth":
            return "ETH"
        if venue == "kalshi_sol":
            return "SOL"
        if venue == "kalshi_gld":
            return "GLD"
        return "BTC"

    def _emit_desk_event(self, event: dict[str, Any]) -> None:
        """Push a structured telemetry event into the desk narrator (non-blocking).

        The agent dedups by (window_id, asset, event_type) and never blocks the OMS.
        """
        if self.agent is None:
            return
        try:
            self.agent.emit_decision_event(event)
        except Exception as exc:  # noqa: BLE001 - narration must never affect trading
            logger.debug("desk agent emit failed: %s", exc)

    def _venue_balance(self, venue: str) -> float | None:
        """Live balance for a venue; ETH/SOL share the Kalshi crypto wallet."""
        bal = self.state.wallet_balances.get(venue)
        if bal is None and venue in ("kalshi_eth", "kalshi_sol"):
            bal = self.state.wallet_balances.get("kalshi")
        return bal

    def _total_wallet_usd(self) -> float:
        """Total settled + available equity across venues (fallback to bankroll)."""
        total = 0.0
        for v in ("kalshi", "polymarket"):
            b = self.state.wallet_balances.get(v)
            if b is not None:
                total += float(b)
        return total if total > 0 else float(self.settings.trading.bankroll)

    def _maybe_snapshot_wallet_scaler(self, now: float) -> None:
        """Snapshot the wallet once per 15m window (best-effort, never raises)."""
        window_ts = (int(now) // 900) * 900
        if window_ts == self._last_scaler_window_ts:
            return
        self._last_scaler_window_ts = window_ts
        try:
            self.wallet_scaler.begin_window(window_ts, self._total_wallet_usd())
        except Exception as exc:  # noqa: BLE001 - fail-open
            logger.debug("wallet scaler snapshot failed: %s", exc)

    async def _build_context(self, tf: int, venue: str, label: str) -> MarketContext | None:
        # EARLY ASSET GATE — skip orderbook/model work when no armed account has
        # this venue's asset enabled (saves Kalshi read tokens). Fails open: an
        # unknown ticker (empty asset) or a store read error never drops a lane.
        from btc_edge.kings_picks.wallet_store import any_account_wants_asset, asset_for_ticker

        asset = asset_for_ticker(self._kalshi_ticker(venue))
        if asset and not any_account_wants_asset(asset):
            logger.debug(
                "0 active accounts enabled for %s; skipping orderbook/model work", asset
            )
            return None
        spot, price_history = self._venue_spot(venue)
        if spot is None:
            return None
        now = time.time()
        from btc_edge.connectors.poly_client import compute_window_ts
        from btc_edge.features.indicators import time_weighted_average

        window_ts = compute_window_ts(now, tf)
        w = self._windows[(tf, venue)]
        open_price = w["open_price"] if w["open_price"] else spot
        # Reference proxy = trailing 60s TWAP (the market's oracle is a 60s TWAP).
        ref = time_weighted_average(price_history, 60.0, now) or spot
        time_remaining = self.state.window_countdowns.get(label, float(tf))

        if venue in ("kalshi", "kalshi_eth", "kalshi_sol"):
            kal = self._venue_market(venue, label)
            contract_price = float(kal.get("prob_up") or 0.5)
            # KXBTC15M/KXETH15M/KXSOL15M settle against ``floor_strike`` (spot at
            # window open). Anchor the open reference to it so ``window_delta_pct`` is
            # correct immediately (including right after a restart, instead of reading
            # 0 for the first partial window).
            fs = kal.get("floor_strike")
            if fs is not None:
                with contextlib.suppress(TypeError, ValueError):
                    open_price = float(fs)
            # Pure up/down binary (no strike): the reference price is the spot at
            # window open, and time_remaining is until close.
            close_ts = kal.get("close_time")
            if close_ts is not None:
                time_remaining = max(0.0, float(close_ts) - now)
        else:
            pm = self.state.polymarket_markets.get(label, {})
            contract_price = float(pm.get("prob_up") or pm.get("up") or 0.5)

        prices = [p for _, p in price_history]
        rvol = realized_vol_from_prices(prices, sample_hz=FEED_SAMPLE_HZ) if len(prices) >= 2 else 0.0
        implied = IMPLIED_VOL_DEFAULT
        regime = self.regime_cls.classify_raw(rvol / implied if implied > 0 else 0.0)
        regime_str = str(regime.value)

        window_delta = indicators.window_delta_pct(ref, open_price)
        # Oracle-aligned probability (ported from V1 ``core_prob``): a heavy-tailed
        # Student-t4 CDF with TWAP-aware variance and REALIZED vol, instead of the
        # thin-tailed ``N(d2)`` with a constant implied vol. ``N(d2)`` on a 15m
        # horizon was far too confident in small moves (a ~0.15% move read ~71% "up"),
        # which drove the historical ~39% realized win rate on Kalshi. The t4 model
        # also accounts for the 60s-TWAP settlement oracle (the ``/3`` averaging term),
        # aligning the model with how the venue actually resolves each window.
        sig_sec = rvol / math.sqrt(indicators.SECONDS_PER_YEAR) if rvol > 0 else 0.0
        elapsed = max(0.0, tf - time_remaining)
        option_prob, _ = twap_aware_prob(ref, open_price, time_remaining, elapsed, sig_sec)
        book_imb = 0.0
        # Live order-flow imbalance (top-of-book depth) — populated by the feed's
        # order-book fetch. A real imbalance (vs the old hardcoded 0.0) gives the
        # ensemble a genuine short-horizon order-flow signal on the Kalshi lanes.
        if venue in ("kalshi", "kalshi_eth", "kalshi_sol"):
            book_imb = float((kal or {}).get("book_imbalance") or 0.0)
        # Micro-acceleration: the model's momentum signal, computed from 1-minute
        # candle deltas of the live price history (acceleration = last delta - prev
        # delta). This was previously hardcoded to 0 in live (only the backtest had
        # it), so the live model was missing its fastest signal.
        micro = self._micro_acceleration(now)

        feats: dict[str, float] = {
            "time_remaining": time_remaining,
            "contract_price": contract_price,
            "option_implied_prob": option_prob,
            "window_delta_pct": window_delta,
            "book_imbalance": book_imb,
            "micro_acceleration": micro,
            "news_sentiment": self.state.news_sentiment,
            "realized_vol": rvol,
            "implied_vol": implied,
            "current_spot": spot,
            "window_open_price": open_price,
            "regime_dampening": 1.0 if regime_str == "DAMPENING" else 0.0,
            "regime_amplifying": 1.0 if regime_str == "AMPLIFYING" else 0.0,
        }
        prob = self._ensembles[(tf, venue)].predict(feats, tf)
        # Adaptive calibration: shrink the (overconfident, small-sample) ensemble
        # toward the venue's ORDER-BOOK mid (``contract_price``) — the actual price
        # the bot trades against — not the N(d2) spot-implied probability. N(d2)
        # with a 15m horizon is far too confident in small BTC moves (a 0.15% move
        # reads ~71% "up"), which made the bot bet ~60% "up" while reality settled
        # ~39% "up". Calibrating toward the book mid means the model only leans away
        # from the market when it has a *demonstrated* Brier edge over it.
        market_prob = max(0.01, min(0.99, contract_price))
        prob = self._ensembles[(tf, venue)].calibrate(prob, market_prob)
        # Blend in the DeepSeek oracle's independent p_up (small weight, only when a
        # cached value exists) so the LLM adds a non-correlated signal to the model.
        ds = self.state.deepseek_prob
        if ds is not None:
            prob = (1.0 - DEEPSEEK_BLEND_WEIGHT) * prob + DEEPSEEK_BLEND_WEIGHT * ds
        prob = max(0.01, min(0.99, prob))
        # Online probability calibration: correct the model's systematic directional
        # bias (a raw 0.57 "down" that empirically wins ~0.37) so the strategies and
        # risk gate act on the TRUE win rate, not the over/under-confident raw signal.
        prob = self._calibrate_model_prob(prob)
        # Altcoin calibration (KXETH15M / KXSOL15M): the BTC-trained ensemble is
        # structurally noisy on thin ETH/SOL books, so shrink the up-probability
        # toward the book mid in log-odds space (time- and velocity-aware). This
        # kills the "76% vs 24c" tail hallucination at its root while preserving
        # real lead-lag edge during genuine BTC impulses.
        altcoin_w_book = 0.0
        if venue in ("kalshi_eth", "kalshi_sol"):
            ag = self.settings.altcoin_guard
            btc_vel_15s = btc_velocity_15s_bps(
                [p for _, p in self.state.price_history if p is not None]
            )
            prob, altcoin_w_book = calibrate_altcoin_prob(
                prob,
                market_prob,
                time_remaining,
                btc_vel_15s,
                w_base=ag.w_base,
                time_decay_start_sec=ag.time_decay_start_sec,
                time_decay_max_penalty=ag.time_decay_max_penalty,
                velocity_relief=ag.velocity_relief,
                velocity_threshold_bps=ag.velocity_threshold_bps,
                velocity_relief_min_remaining_sec=ag.velocity_relief_min_remaining_sec,
            )
        self.state.altcoin_w_book = altcoin_w_book
        # Final-60s settlement lock-in override (Kalshi): when the 60s arithmetic
        # mean is mathematically locked in the deterministic endgame, replace the AI
        # prob with the analytic settlement probability.
        if venue == "kalshi":
            prob = self._apply_settlement_lock(prob, time_remaining, open_price)
        w["last_features"] = feats
        # Tail calibration (Platt) applied ONCE upstream (tail_calibrator_enabled)
        # so Gate #2 and Gate #5 share the EXACT same calibrated probability.
        # Gate #5 then skips w_base shrinkage via tail_calibrated=True.
        w["last_raw_model_prob"] = prob
        if self.settings.calibration.tail_calibrator_enabled:
            cal = self.settings.calibration
            if 0.0 < prob < 1.0:
                z = math.log(prob / (1.0 - prob))
                prob = 1.0 / (1.0 + math.exp(-(cal.tail_calibrator_a * z + cal.tail_calibrator_b)))
        # Store the final calibrated up-probability per window so the settlement
        # narrator can grade the AI's directional call (shadow W/L) independently of
        # any real-money position.
        w["last_model_prob"] = prob
        w["altcoin_w_book"] = altcoin_w_book

        # LIVE Kalshi top-of-book (fail-closed). A missing/stale/crossed book
        # yields empty ladders -> best_bid=0.0 / best_ask=1.0 -> the downstream
        # gate rejects as stale_or_missing_orderbook (never a synthetic 2c spread).
        book_quote = None
        floor_strike = None
        ticker = None
        if venue in ("kalshi", "kalshi_eth", "kalshi_sol", "kalshi_gld"):
            ticker = self._kalshi_ticker(venue)
            if ticker:
                # Offload the synchronous Kalshi HTTP fetch off the event loop so a
                # 183ms-1.5s call can never block BTC/ETH/SOL/XRP tick routing.
                book_quote = await asyncio.to_thread(self._book_cache.get, ticker)
            fs = (self._venue_market(venue, label) or {}).get("floor_strike")
            if fs is not None:
                with contextlib.suppress(TypeError, ValueError):
                    floor_strike = float(fs)
        # Persist the live quote (or None) for the resolved-window recording.
        w["book_quote"] = book_quote
        w["floor_strike"] = floor_strike
        # Snapshot the LAST VALID executable quote for this window. In the closing
        # seconds a decided 15m book goes one-sided (99.9c / empty) and then empty,
        # so ``book_quote`` is None at settlement; that None must never wipe the
        # last real quote. Only a quote from the market that closes at THIS
        # window's end is accepted, and the window is stamped with that ticker.
        if book_quote is not None and ticker:
            _w_ts = w.get("window_ts")
            _mk_close = (self._venue_market(venue, label) or {}).get("close_time")
            _close_ok = True
            if _w_ts is not None and _mk_close is not None:
                with contextlib.suppress(TypeError, ValueError):
                    _close_ok = abs(float(_mk_close) - (float(_w_ts) + tf)) <= 1.0
            if _close_ok:
                if not w.get("window_ticker"):
                    w["window_ticker"] = ticker
                if w["window_ticker"] == ticker:
                    w["last_valid_quote"] = {
                        **book_quote,
                        "ts": now,
                        "time_remaining": time_remaining,
                        "ticker": ticker,
                        "window_ts": _w_ts,
                    }
                    # Latest quote while the window was still actionable (not the
                    # decided closing book): the fallback when no decision ran.
                    if time_remaining >= self.MID_WINDOW_MIN_REMAINING_S:
                        w["mid_window_quote"] = w["last_valid_quote"]
                        # The model's calibrated P(up) on the SAME tick: never the
                        # closing-tick probability (that one already "knows").
                        w["mid_window_model_prob"] = w.get("last_model_prob")
        if book_quote is not None:
            bid_price = book_quote["yes_bid"]
            ask_price = book_quote["yes_ask"]
            bids = [(bid_price, book_quote["yes_bid_size"] or 0.0)]
            asks = [(ask_price, book_quote["yes_ask_size"] or 0.0)]
        else:
            bid_price = 0.0
            ask_price = 1.0
            bids = []
            asks = []

        # Swarm shadow consensus (the Brain): map live features to the swarm's
        # sub-second feature set (sub-second tape features are absent at a 1s feed,
        # so they default to 0) and expose quorum/dispersion/consensus for the
        # dashboard and a future quorum execution gate.
        swarm_res = self.swarm.consensus(
            self._swarm_feats(feats, tf), market_prob, min_edge=0.01
        )
        if not isinstance(getattr(self.state, "swarm", None), dict):
            self.state.swarm = {}
        self.state.swarm[venue] = swarm_res

        return MarketContext(
            venue=venue,
            timeframe_seconds=tf,
            window_ts=window_ts,
            window_open_price=open_price,
            current_spot=spot,
            time_remaining=time_remaining,
            contract_price=contract_price,
            prob_estimate=prob,
            window_delta_pct=window_delta,
            option_implied_prob=option_prob,
            book_imbalance=book_imb,
            micro_acceleration=micro,
            regime=regime_str,
            news_sentiment=self.state.news_sentiment,
            realized_vol=rvol,
            implied_vol=implied,
            bids=bids,
            asks=asks,
            brti_lead=(self.state.spot_prices.get("kalshi") or 0.0)
            - (self.state.spot_prices.get("polymarket") or 0.0),
        )

    async def _place_maker_entry(self, venue: str, d: Any, size: float) -> dict[str, Any]:
        """Zero-leakage account/ticker lease around the whole maker-entry lifecycle.

        The resting-order lifetime (place -> 25s TTL -> cancel / spot-abort) runs
        under ONE SQLite ticker lease so a second submitter in this process (or the
        partner process on its own account) can never quote the same contract at
        the same time. The lease is released in ``finally`` on every single return
        path, so an exception can never leak a lock. Non-Kalshi venues keep the
        original unlocked behaviour.
        """
        # Daily drawdown kill-switch + per-window position cap (hard stop before
        # ANY ADMIN order is placed).
        asset = self._asset_for_venue(venue)
        allowed, reason = self._drawdown_guard.can_open(venue, asset)
        if not allowed:
            logger.info("ADMIN entry blocked: %s (%s)", reason, venue)
            return {"mode": "drawdown_blocked", "price": d.price, "order_id": ""}

        ticker = self._kalshi_ticker(venue)
        if not self._is_kalshi_venue(venue) or not ticker:
            return await self._place_maker_entry_unlocked(venue, d, size)
        owner = try_acquire_ticker_lock(
            PRIMARY_ACCOUNT_ID, ticker, ttl_sec=DEFAULT_TICKER_LOCK_TTL_SEC
        )
        if owner is None:
            logger.info(
                "maker entry skipped: ticker lease held by another submitter (%s %s)",
                venue,
                ticker,
            )
            return {"mode": "maker_ttl_canceled", "price": d.price, "order_id": ""}
        # Shared cross-lane DIRECTIONAL lease (P1-8): Shark may never take the
        # opposite side of a Kings/Kraken leg on ADMIN, nor stack on another
        # lane's same-side leg. Held after a fill; dropped only on a CONFIRMED
        # zero fill (``confirmed_unfilled``), never on an ambiguous outcome.
        dir_owner, dir_reason = acquire_directional_lease(
            SHARK_WALLET_ID, ticker, d.side, LANE_SHARK
        )
        if dir_owner is None:
            release_ticker_lock(PRIMARY_ACCOUNT_ID, ticker, owner)
            logger.info("maker entry skipped: %s (%s %s)", dir_reason, venue, ticker)
            return {
                "mode": "maker_ttl_canceled",
                "price": d.price,
                "order_id": "",
                "skip_reason": dir_reason,
            }
        try:
            result = await self._place_maker_entry_unlocked(venue, d, size)
        finally:
            release_ticker_lock(PRIMARY_ACCOUNT_ID, ticker, owner)
        if result.get("confirmed_unfilled"):
            release_directional_lease(SHARK_WALLET_ID, ticker, dir_owner)
        return result

    @staticmethod
    async def _maker_cancel_confirmed_unfilled(client: Any, order_id: str) -> bool:
        """After a cancel, re-read the order: True only for a terminal ZERO fill."""
        if not order_id:
            return False
        try:
            o = await client.get_order(order_id)
        except Exception:  # noqa: BLE001 - unknown state -> keep the lease
            return False
        return order_confirmed_unfilled(o)

    async def _place_maker_entry_unlocked(
        self, venue: str, d: Any, size: float
    ) -> dict[str, Any]:
        """Post-only maker entry with smart pricing, 25s TTL + spot-invalidation guard.
        
        Returns ``{"mode", "price", "order_id"}`` where mode is ``maker_filled``,
        ``maker_ttl_canceled``, or ``maker_spot_aborted``. A maker fill pays $0 taker
        fee; an unfilled order is canceled (never left to get run over on a reversal).
        
        === SMART MAKER PRICING (gated to 10-30% / whale mode) ===
        - If spread >= 2¢: set limit_price = best_bid + 1¢ (improve by 1¢)
        - If spread == 1¢: set limit_price = best_bid (match bid)
        - post_only: True guarantees $0 maker fees
        - 25-second TTL auto-cancel prevents toxic fills
        """
        client = self.router.kalshi_client
        ticker = self._kalshi_ticker(venue)
        if client is None or not ticker:
            return {
                "mode": "maker_ttl_canceled", "price": d.price, "order_id": "",
                "confirmed_unfilled": True,  # nothing transmitted
            }
        
        side = "yes" if d.side == "up" else "no"
        
        # === SMART MAKER PRICING ===
        # Use the decision's book info if available, otherwise fallback to d.price
        best_bid = getattr(d, "best_bid", None) or 0.50
        best_ask = getattr(d, "best_ask", None) or 0.50
        spread_cents = round((best_ask - best_bid) * 100, 1)
        
        if spread_cents >= 2.0:
            maker_price = max(0.01, min(0.99, best_bid + 0.01))
        elif spread_cents >= 1.0:
            maker_price = max(0.01, min(0.99, best_bid))
        else:
            maker_price = max(0.01, min(0.99, d.price - 0.01))
        
        entry_spot = self._venue_spot(venue)[0]
        ttl_s = 25.0
        abort_pct = self.settings.trading.maker_spot_abort_pct

        # Stale-feed gate: a spot tick older than 3s blocks submission cleanly.
        from btc_edge.connectors.spot_feeds import spot_is_fresh

        if not spot_is_fresh(self.state):
            logger.info("maker entry blocked: stale spot feed (%s)", venue)
            return {
                "mode": "maker_spot_aborted", "price": maker_price, "order_id": "",
                "confirmed_unfilled": True,  # nothing transmitted
                # A skip, not an abort: the taker fallback would fire on the SAME
                # stale feed (fail-open). Stand aside until the feed recovers.
                "skip_reason": "stale_spot_feed",
            }

        # Idempotent client_order_id so a timeout + retry never double-fills.
        from btc_edge.connectors.kalshi_client import idempotent_client_order_id

        price_cents = max(1, min(99, int(round(maker_price * 100))))
        cid = idempotent_client_order_id(
            PRIMARY_ACCOUNT_ID, ticker, ticker, side, price_cents
        )

        requested = max(1, int(round(size)))
        try:
            resp = await client.place_order(
                ticker=ticker, side=side, action="buy",
                count=requested, price=maker_price,
                order_type="limit", post_only=True,
                client_order_id=cid,
            )
        except Exception as exc:  # noqa: BLE001
            logger.warning("maker entry place failed (%s): %s", venue, exc)
            # Only an explicit 4xx rejection proves no order exists; a timeout or
            # 5xx may have placed it, so the directional lease is kept.
            return {
                "mode": "maker_ttl_canceled", "price": maker_price, "order_id": "",
                "confirmed_unfilled": is_confirmed_rejection(exc),
            }

        order = (resp.get("order") or resp) if isinstance(resp, dict) else {}
        order_id = str(order.get("order_id") or "")
        if not order_id:
            return {"mode": "maker_ttl_canceled", "price": maker_price, "order_id": ""}
        # Register a confirmed resting maker order with the shared sweeper tracker
        # so run_engine's _maker_sweeper_loop cancels it on expiry/flip/disable.
        if str(order.get("status") or "").lower() == "resting":
            from btc_edge.kings_picks.account_guards import get_resting_maker_tracker

            get_resting_maker_tracker().add(PRIMARY_ACCOUNT_ID, ticker, order_id)

        # Arm the anti-snipe reflex: a confirmed adverse quorum impulse cancels this
        # resting maker order before slower takers hit our stale bid.
        self._arm_anti_snipe(order_id, side)

        start = time.monotonic()
        while (time.monotonic() - start) < ttl_s:
            # Spot-invalidation: cancel the instant this venue's spot moves
            # >abort_pct% against us (BTC / ETH / SOL each check their own spot).
            spot = self._venue_spot(venue)[0]
            if spot is not None and entry_spot is not None and entry_spot > 0:
                move_pct = (spot - entry_spot) / entry_spot * 100.0
                against = (move_pct < -abort_pct) if d.side == "up" else (move_pct > abort_pct)
                if against:
                    with contextlib.suppress(Exception):
                        await client.cancel_order(order_id)
                    self._disarm_anti_snipe()
                    return await self._maker_after_cancel(
                        client, order_id, maker_price, "maker_spot_aborted"
                    )
            # Poll the resting order's status.
            try:
                o = await client.get_order(order_id)
            except Exception:  # noqa: BLE001 - transient poll error, keep waiting
                await asyncio.sleep(0.2)
                continue
            o = (o.get("order") or o) if isinstance(o, dict) else {}
            status = str(o.get("status") or "").lower()
            # Fill confirmation: read every fill-count field Kalshi may report
            # (``filled_count`` is the aggregate; ``yes_fill_count``/``no_fill_count``
            # are the per-outcome legs). A resting order with ZERO fills must never be
            # treated as filled — only ``executed`` status or a positive fill count
            # registers a real position.
            filled = _maker_fill_count(o)
            if filled > 0 and status != "executed" and filled < requested:
                # PARTIAL maker fill: cancel the resting remainder and keep exactly
                # what traded (never chase the rest with a taker order).
                with contextlib.suppress(Exception):
                    await client.cancel_order(order_id)
                self._disarm_anti_snipe()
                return await self._maker_after_cancel(
                    client, order_id, maker_price, "maker_ttl_canceled", floor_filled=filled
                )
            if status == "executed" or filled > 0:
                # A post-only maker order fills at exactly its limit price
                # (``maker_price``), which is already the contract's OWN price (YES
                # for "up", NO for "down"). Do NOT reverse-engineer the fill from the
                # order's ``yes_price`` field: Kalshi reports it in integer CENTS (and
                # sometimes omits it), so ``1.0 - yes_price`` on a missing field
                # recorded every "down" fill as 0.99 -> phantom -$1.80 ledger losses
                # AND an immediate spurious hard-stop (the position looked -61c
                # underwater when it was actually ~flat).
                fill_price = resolve_maker_fill_price(maker_price)
                self._disarm_anti_snipe()
                return {
                    "mode": "maker_filled", "price": fill_price, "order_id": order_id,
                    "filled_count": filled if filled > 0 else requested,
                }
            if status in ("canceled", "rejected", "expired"):
                self._disarm_anti_snipe()
                if filled > 0:  # cancelled by the exchange AFTER a partial fill
                    return {
                        "mode": "maker_filled",
                        "price": resolve_maker_fill_price(maker_price),
                        "order_id": order_id, "filled_count": filled, "partial": True,
                    }
                return {
                    "mode": "maker_ttl_canceled", "price": maker_price, "order_id": order_id,
                    "confirmed_unfilled": order_confirmed_unfilled(o),
                }
            await asyncio.sleep(0.2)

        # TTL expired — cancel, never leave a stale bid on the book. A fill that
        # landed between the last poll and the cancel is still read back.
        with contextlib.suppress(Exception):
            await client.cancel_order(order_id)
        self._disarm_anti_snipe()
        return await self._maker_after_cancel(
            client, order_id, maker_price, "maker_ttl_canceled"
        )

    async def _maker_after_cancel(
        self, client: Any, order_id: str, maker_price: float, unfilled_mode: str,
        *, floor_filled: int = 0,
    ) -> dict[str, Any]:
        """Read the order's FINAL state after a cancel and classify it.

        Any contracts that traded before the cancel (partial fill, or a fill racing
        the TTL / spot-abort) are a real position: return ``maker_filled`` with the
        actual ``filled_count`` so the caller records it and does NOT fall back to
        a taker order. Only a confirmed zero fill reports ``unfilled_mode``.
        """
        final: dict[str, Any] = {}
        try:
            raw = await client.get_order(order_id)
            final = (raw.get("order") or raw) if isinstance(raw, dict) else {}
        except Exception:  # noqa: BLE001 - unknown state: keep the lease, trust floor
            final = {}
        filled = max(_maker_fill_count(final), int(floor_filled))
        if filled > 0:
            return {
                "mode": "maker_filled",
                "price": resolve_maker_fill_price(maker_price),
                "order_id": order_id, "filled_count": filled, "partial": True,
            }
        return {
            "mode": unfilled_mode, "price": maker_price, "order_id": order_id,
            "confirmed_unfilled": bool(final) and order_confirmed_unfilled(final),
        }

    def _record_entry_mode(self, mode: str) -> None:
        if mode in self._entry_modes:
            self._entry_modes[mode] += 1
        if mode in self.state.entry_modes:
            self.state.entry_modes[mode] += 1

    def realized_rr_ratio(self) -> float | None:
        """avg_win / |avg_loss| across realized closes; None if no data yet."""
        wins = [w for w in self._realized_wins if w > 0]
        losses = [abs(loss) for loss in self._realized_losses if loss < 0]
        if not wins or not losses:
            return None
        return (sum(wins) / len(wins)) / (sum(losses) / len(losses))

    #: A quote is "mid-window" (actionable, not a decided closing book) while at
    #: least this many seconds remain in the window.
    MID_WINDOW_MIN_REMAINING_S = 120.0
    #: The decision-time snapshot must come from THIS tick's quote.
    DECISION_QUOTE_MAX_AGE_S = 5.0

    def _taker_blocked_by_stale_spot(self, venue: str, d: Any) -> bool:
        """Same 3s stale-feed gate as the maker path, for a Kalshi taker BUY.

        Never size a taker against a phantom spot (fail CLOSED); sets the
        ``stale_spot_feed`` reason code on the venue status.
        """
        if not (self._is_kalshi_venue(venue) and getattr(d, "action", None) == "buy"):
            return False
        from btc_edge.connectors.spot_feeds import spot_is_fresh

        if spot_is_fresh(self.state):
            return False
        logger.info("taker entry blocked: stale spot feed (%s)", venue)
        self.state.bot_status[venue] = "SKIP: stale_spot_feed"
        return True

    def _snapshot_decision_quote(self, tf: int, venue: str, d: Any) -> None:
        """Freeze the executable quote at the window's FIRST buy decision.

        ``btc_15m_window_evaluations`` should record the quote the engine could
        actually have traded at when it decided, not the decided closing book.
        Taken from this tick's ``last_valid_quote`` (same ticker / window_ts
        provenance); never overwritten later in the window.
        """
        w = self._windows.get((tf, venue))
        if not isinstance(w, dict) or w.get("decision_quote"):
            return
        lvq = w.get("last_valid_quote")
        if not isinstance(lvq, dict):
            return
        now = time.time()
        if now - float(lvq.get("ts") or 0.0) > self.DECISION_QUOTE_MAX_AGE_S:
            return
        w["decision_quote"] = {
            **lvq,
            "decision_ts": now,
            "decision_side": getattr(d, "side", None),
            "decision_strategy": getattr(d, "strategy", None),
            "model_prob": w.get("last_model_prob"),
        }

    async def _route_decisions(self, decisions: list[Any], tf: int, venue: str, label: str) -> None:
        # 🦈 Scorecard: count each BTC 15-minute window evaluation exactly once.
        if tf == 900 and str(venue).lower() == "kalshi":
            self.scorecard.record_window()
        # Dynamic Capital & Preemption Engine:
        # - KingsPicks ACTIVE + a royal whale call owns the *current* 15m window
        #   (preemption) -> the baseline engine stands down for that window only.
        # - Otherwise (no active call, or /kings_off) the baseline runs normally on
        #   the 10-20% allocation rule.
        from btc_edge.kings_picks.executor import baseline_allocation, contracts_from_usd
        from btc_edge.kings_picks.state import (
            KINGS_PREEMPTION,
            baseline_pct_bounds,
            get_kings_config,
            kings_picks_active,
        )

        # === STRICT SYSTEM STATE GATING ===
        # Live trading ONLY executes when:
        # 1. whale_mode == True, OR
        # 2. baseline_min_pct >= 0.10 AND baseline_max_pct <= 0.30 (10-30% allocation mode)
        cfg = get_kings_config()
        live_enabled, gate_reason = cfg.is_live_trading_enabled()
        
        # Log gating state changes
        current_mode = "LIVE" if live_enabled else "SHADOW"
        if getattr(self, "_last_gate_mode", None) != current_mode:
            self._last_gate_mode = current_mode
            logger.info("SYSTEM STATE GATE: %s — %s", current_mode, gate_reason)
        
        # 🥇 GLD shadow-only gate: hard-block any live order on the gold lane
        # unless GLD_LIVE_ENABLED=true AND the session/macro filter passes.
        if venue == "kalshi_gld":
            from btc_edge.gold.gold_gate import gld_live_guard, gld_session_filter

            allowed, reason = gld_live_guard(venue)
            if not allowed:
                if time.time() - getattr(self, "_last_gld_block_ts", 0.0) > 30.0:
                    self._last_gld_block_ts = time.time()
                    logger.info("🥇 GLD shadow-only: %s", reason)
                return
            sess_ok, sess_reason = gld_session_filter()
            if not sess_ok:
                if time.time() - getattr(self, "_last_gld_block_ts", 0.0) > 30.0:
                    self._last_gld_block_ts = time.time()
                    logger.info("🥇 GLD session filter blocked: %s", sess_reason)
                return

        # === 🦈 SHARK BOT MASTER GATE ===
        # The internal 15-minute engine is our OWN algo lane and defaults OFF.
        # While the Shark Bot is DISARMED the engine keeps running its brain and
        # logs paper trades (so the model keeps training) but NO real order is
        # ever signed. This mirrors the ``not live_enabled`` shadow path exactly.
        shark_enabled = _shark_bot_enabled()
        shark_scale = _shark_scale_multiplier() if shark_enabled else 0.0
        if getattr(self, "_last_shark_state", None) != shark_enabled:
            self._last_shark_state = shark_enabled
            logger.info(
                "🦈 SHARK BOT GATE: %s (scale %.0f%%) — %s",
                "ARMED" if shark_enabled else "DISARMED",
                shark_scale * 100.0,
                "live order submission enabled" if shark_enabled else "shadow/paper only",
            )

        # === FIX: 10% POT ALLOCATION & ROUNDING TRAP ===
        # When in 10-30% mode, enforce minimum 1 contract floor to prevent
        # double-haircut sizing bug (equity * active_fraction * allocation -> 0)
        MIN_CONTRACTS_FLOOR = 1 if (live_enabled and shark_enabled) else 0

        current_ticker = self._kalshi_ticker(venue) if self._is_kalshi_venue(venue) else None
        if kings_picks_active() and KINGS_PREEMPTION.is_preempted(current_ticker):
            logger.info(
                "KingsPicks PREEMPTED — baseline 15m stand-down for %s (%s)",
                current_ticker or "n/a", venue,
            )
            return
        pm = self.state.polymarket_markets.get(label, {})
        # Polymarket US uses one market slug for both sides (no per-outcome token IDs).
        pm_slug = pm.get("slug") or pm.get("up_token_id") or ""
        # Scale to the venue's LIVE wallet balance (the portfolio poller keeps
        # engine_state.wallet_balances current). Never trade on an unknown or drained
        # balance — sizing against a stale/unknown balance is exactly what let a
        # single cycle bet the whole account.
        live_balance = self._venue_balance(venue)
        # SHADOW mode: a $0 (or below-minimum) venue still runs the full Brain and
        # logs paper trades (graded later via Brier) so the model keeps training,
        # but no real order is ever signed against an empty/dust balance.
        # === GATED: Also shadow mode when live_enabled is False (outside 10-30% AND not whale_mode) ===
        shadow_mode = (
            live_balance is None or 
            live_balance < self._risk_gate.min_bet_dollars or
            not live_enabled or
            not shark_enabled
        )
        if shadow_mode:
            if not shark_enabled:
                # 🦈 Shark Bot DISARMED: paper-trade only. Highest-priority reason
                # so the operator sees "Shark Bot OFF" instead of a stale gate.
                self.state.bot_status[venue] = "SHADOW: 🦈 Shark Bot OFF (paper trading)"
            elif not live_enabled:
                self.state.bot_status[venue] = f"SHADOW: {gate_reason} (paper trading)"
            else:
                self.state.bot_status[venue] = "SHADOW: $0 balance (paper trading)"
            if time.time() - getattr(self, "_last_nobal_ts", 0.0) > 30.0:
                self._last_nobal_ts = time.time()
                if not shark_enabled:
                    logger.info(
                        "SHADOW mode %s: 🦈 Shark Bot DISARMED — paper-trading only "
                        "(arm with /shark on)",
                        venue,
                    )
                elif not live_enabled:
                    logger.info(
                        "SHADOW mode %s: %s — paper-trading only",
                        venue, gate_reason,
                    )
                else:
                    logger.info(
                        "SHADOW mode %s: no live balance (wallet_balances=%s) — paper-trading",
                        venue, live_balance,
                    )
            # Do NOT return: fall through and log shadow trades below.
        # "Don't burn the bankroll": cap the total open notional for this venue at
        # max_exposure_pct% of the live balance. We track the notional of orders
        # already recorded this run (self._open) plus what we're about to place, so
        # the bot can never stack many minimum-size orders into a full-bankroll
        # position between balance polls.
        br = (
            live_balance
            if (live_balance is not None and live_balance > 0)
            else self.settings.trading.bankroll
        )
        exposure_pct = self.settings.trading.max_exposure_pct
        if venue == "polymarket":
            exposure_pct = self.settings.trading.polymarket_exposure_pct
        # Gusto recovery (keyword-gated): let Polymarket commit the full balance to
        # aggressive recovery bets instead of the conservative per-trade cap.
        gusto = self.state.gusto_mode and venue == "polymarket"
        if gusto:
            exposure_pct = 100.0
        max_exposure = br * exposure_pct / 100.0
        # Dynamic Capital & Preemption: hard 20% baseline gate. Total active baseline
        # exposure + resting orders must NEVER exceed baseline_max% of total equity,
        # guaranteeing >=80% liquid cash is preserved for an incoming whale call.
        baseline_min, baseline_max = baseline_pct_bounds()
        equity = self._total_wallet_usd()
        if not gusto:
            max_exposure = min(max_exposure, equity * baseline_max)
        exposure = sum(p["price"] * p["size"] for p in self._open if p.get("venue") == venue)
        window_ts = self._windows.get((tf, venue), {}).get("window_ts") or int(time.time() // tf) * tf
        market_id = f"{venue}-{tf}-{window_ts}"
        regime = str(self.state.regime or "UNKNOWN")
        for d in decisions:
            self.scorecard.record_identified()
            if d.action == "buy":
                self._snapshot_decision_quote(tf, venue, d)
            # Venue risk gate: hard price cap + fee-adjusted net EV (BUY entries only).
            # Stops Polymarket buying 85-90c traps and Kalshi churning low-edge noise.
            if d.action == "buy":
                model_prob_yes = d.prob_estimate if d.side == "up" else (1.0 - d.prob_estimate)
                risk = self._risk_gate.evaluate_decision(
                    venue=venue, side=d.side, win_prob=d.prob_estimate,
                    entry_price=d.price, live_balance=(live_balance or 0.0),
                    # Kalshi buys route through the post-only maker engine ($0 taker
                    # fee), so the risk gate must use maker friction, not the taker
                    # fee — otherwise the phantom ~1.75% taker fee pushed every net
                    # edge below the 3% threshold and froze the bot out of the market.
                    is_maker=(self._is_kalshi_venue(venue) and bool(self.settings.trading.maker_entries)),
                    personality=self._admin_shark_personality(),
                )
                shadow_key = f"{venue}|{d.side}|{d.price:.4f}"
                # Shadow-only strategies (crowd_fade): log the decision for learning
                # but NEVER route a live exchange order, regardless of balance.
                if getattr(d, "shadow_only", False):
                    if shadow_key not in self._shadow_logged:
                        self._shadow_logged.add(shadow_key)
                        self._shadow_brain.record_decision(
                            market_id=market_id, venue=venue,
                            agent_signals={"momentumAgent": model_prob_yes,
                                           "orderflowAgent": model_prob_yes,
                                           "volatilityAgent": model_prob_yes},
                            decision=risk, model_prob_yes=model_prob_yes,
                            regime=regime,
                        )
                    continue
                # 🦈 PARTNER MIRROR: fire independently of the ADMIN wallet's balance.
                # The partner has its OWN Shark toggle + its OWN Kalshi balance, so a
                # $0 (or shadowed) admin wallet must never block the partner's mirror.
                # Only fire when the risk gate approved the decision AND we're inside
                # the live trading window — the partner's own armed state + funding are
                # re-checked inside ``_fire_partner_shark``.
                if risk.approved and live_enabled:
                    self.scorecard.record_qualified()
                    await self._fire_partner_shark(venue, d)
                    await self._fire_member_shark_fanout(venue, d)
                # SHADOW ($0 balance): paper-train the model, never sign a real order.
                if shadow_mode:
                    if shadow_key not in self._shadow_logged:
                        self._shadow_logged.add(shadow_key)
                        self._shadow_brain.record_decision(
                            market_id=market_id, venue=venue,
                            agent_signals={"momentumAgent": model_prob_yes,
                                           "orderflowAgent": model_prob_yes,
                                           "volatilityAgent": model_prob_yes},
                            decision=risk, model_prob_yes=model_prob_yes,
                            regime=regime,
                        )
                    continue
                # Risk-gate filtered: log it so the brain still learns the outcome,
                # but never route a price-capped / low-edge trade to the exchange.
                if not risk.approved:
                    self.scorecard.record_rejected(reason=risk.reason)
                    if shadow_key not in self._shadow_logged:
                        self._shadow_logged.add(shadow_key)
                        self._shadow_brain.record_decision(
                            market_id=market_id, venue=venue,
                            agent_signals={"momentumAgent": model_prob_yes,
                                           "orderflowAgent": model_prob_yes,
                                           "volatilityAgent": model_prob_yes},
                            decision=risk, model_prob_yes=model_prob_yes,
                            regime=regime,
                        )
                    # Throttled diagnostic so the operator can SEE why the bot is
                    # standing aside (price floor / price cap / thin net edge).
                    if time.time() - self._last_risk_block_ts.get(venue, 0.0) > 15.0:
                        self._last_risk_block_ts[venue] = time.time()
                        logger.info("risk-gate block %s %s @ %.2f: %s", venue, d.side, d.price, risk.reason)
                    continue
            size = self.router.size_for(d, venue=venue, bankroll=live_balance, gusto=gusto)
            # 🦈 MIN-CONTRACT FLOOR: when ARMED + funded for at least one contract,
            # floor a 0-contract rounding result to 1 so a small-but-real balance
            # never silently skips (the "10% pot allocation rounding trap").
            if (
                size <= 0
                and MIN_CONTRACTS_FLOOR > 0
                and live_balance is not None
                and live_balance >= float(d.price)
            ):
                size = MIN_CONTRACTS_FLOOR
            if size <= 0:
                continue
            # 2B: per-asset Brier auto-throttle — an asset whose rolling Brier skill
            # is <= 0 is throttled to shadow-only (0 live contracts) without
            # stopping the healthy lanes.
            cal = getattr(self, "_asset_calibration", None)
            if cal is None:
                from btc_edge.ml.asset_calibration import PerAssetBrierCalibration

                cal = PerAssetBrierCalibration()
                self._asset_calibration = cal
            if cal.live_contract_scale(self._asset_for_venue(venue)) == 0:
                logger.info(
                    "2B throttle: %s shadow-only (rolling Brier skill <= 0)",
                    self._asset_for_venue(venue),
                )
                continue
            # 🦈 SHARK SCALE: operator-set sizing multiplier from the Telegram
            # panel (``w_cfg:shark_scale:ADMIN:<pct>``). Defaults to 25%, so the
            # internal engine risks a conservative slice of each computed size
            # until the operator scales it up. Only applied when armed.
            if shark_enabled and 0.0 < shark_scale < 1.0:
                scaled = size * shark_scale
                # Never round a real size down to zero — keep the 1-contract floor.
                size = max(1.0, round(scaled)) if size >= 1.0 else scaled
                if size <= 0:
                    continue
            # Dynamic baseline allocation (10-20%): scale per-trade notional by model
            # confidence so high-edge signals get closer to 20% and coin-flips stay at 10%.
            if equity > 0 and float(d.price) > 0:
                # Confidence edge: coin-flip (prob 0.5) -> 0.0 (10%), certain (0/1) -> 1.0 (20%).
                edge = abs(float(d.prob_estimate) - 0.5) * 2.0
                cap_usd = baseline_allocation(
                    equity, edge, min_pct=baseline_min, max_pct=baseline_max
                )
                capped = contracts_from_usd(cap_usd, float(d.price))
                if 0 < capped < size:
                    size = float(capped)
            # Windowed wallet scaler: hard 35% reserve floor. Veto any NEW buy that
            # would push this window's committed notional past the tradeable slice.
            if d.action == "buy" and not self.wallet_scaler.commit(float(d.price) * size):
                logger.warning(
                    "wallet scaler veto (%s %s): $%.2f exceeds window budget",
                    venue, d.side, float(d.price) * size,
                )
                continue
            if d.action == "sell":
                self.wallet_scaler.release(float(d.price) * size)
            # Idempotency: the market-maker re-quotes the same levels every 15s;
            # skip an order we already placed this window so it doesn't stack.
            key = f"{venue}|{d.side}|{d.action}|{d.price:.6f}"
            if key in self._placed_order_keys:
                continue
            # Anti-scale-in: only ONE entry per (venue, side) per window. Scaling
            # into a mid-candle probability spike (e.g. a phantom 73% "up") turns a
            # single losing bet into a blown position. Only closing (sell) orders
            # may run against an existing position.
            if d.action == "buy" and any(
                p.get("venue") == venue and p.get("side") == d.side and p.get("action") == "buy"
                for p in self._open
            ):
                logger.info(
                    "scale-in blocked (%s %s): already holding this side this window",
                    venue, d.side,
                )
                continue
            # Live-only: when the ALLOW_LIVE_TRADING switch is off, stand aside
            # (there is no simulation — we simply don't place the order).
            if not self.router.live_allowed:
                continue
            fill_price = d.price
            entry_mode = None
            maker_filled = False
            verified_order_id: str | None = None
            # Maker entry engine (Kalshi BUY): post-only + TTL + spot invalidation so
            # we pay $0 taker fee and never leave a stale bid to get run over. On a
            # rejection (400) or TTL expiry we FALL BACK to a taker (IOC) order so the
            # bot keeps trading non-stop instead of standing aside.
            if (
                self._is_kalshi_venue(venue)
                and d.action == "buy"
                and self.settings.trading.maker_entries
            ):
                result = await self._place_maker_entry(venue, d, size)
                if result.get("skip_reason"):
                    # Cross-lane directional lock refused this entry: no taker
                    # fallback either (it would hit the same lock).
                    self.state.bot_status[venue] = f"SKIP: {result['skip_reason']}"
                    continue
                entry_mode = result["mode"]
                self._record_entry_mode(entry_mode)
                self._capture_calibration_tick(venue, d, entry_mode, result["price"])
                if entry_mode == "maker_filled":
                    maker_filled = True
                    verified_order_id = result.get("order_id") or None
                    fill_price = result["price"]
                    is_maker = True  # maker fill -> $0 taker fee
                    # Record the ACTUAL filled quantity (a partial maker fill is a
                    # real position of ``filled_count``); the unfilled remainder was
                    # cancelled and is never chased with a taker order.
                    filled_ct = result.get("filled_count")
                    if filled_ct is not None and 0 < float(filled_ct) < float(size):
                        logger.warning(
                            "maker entry PARTIAL fill (%s %s): %s/%s filled; remainder "
                            "cancelled, no taker fallback", venue, d.side, filled_ct, size,
                        )
                        self.wallet_scaler.release(float(d.price) * (float(size) - float(filled_ct)))
                        size = float(filled_ct)
                    fee = fee_models.fee(venue, size, fill_price, is_maker)
                    notional = fill_price * size
                    if exposure + notional > max_exposure:
                        # The contracts are ALREADY bought: dropping them here would
                        # orphan a live position. Record it and flag the breach.
                        logger.warning(
                            "maker fill exceeds exposure cap (%s): %.2f + %.2f > %.2f "
                            "— recording the filled position anyway",
                            venue, exposure, notional, max_exposure,
                        )
                else:
                    logger.info("maker entry (%s %s): %s — falling back to taker",
                                venue, d.side, entry_mode)

            if not maker_filled:
                # Taker fallback (or Polymarket / non-maker path).
                if self._taker_blocked_by_stale_spot(venue, d):
                    continue
                is_maker = False
                fee = fee_models.fee(venue, size, d.price, is_maker)
                notional = d.price * size
                if exposure + notional > max_exposure:
                    logger.info(
                        "exposure cap hit (%s): %.2f + %.2f > %.2f",
                        venue, exposure, notional, max_exposure,
                    )
                    continue
                token = pm_slug
                ticker = self._kalshi_ticker(venue)
                # Zero-leakage ticker lease on the TAKER fallback path too. The
                # lease is taken immediately before submission and always released
                # in ``finally`` — no branch may leak a lock.
                lease_owner: str | None = None
                dir_owner: str | None = None
                if self._is_kalshi_venue(venue) and ticker:
                    lease_owner = try_acquire_ticker_lock(
                        PRIMARY_ACCOUNT_ID, ticker, ttl_sec=DEFAULT_TICKER_LOCK_TTL_SEC
                    )
                    if lease_owner is None:
                        logger.info(
                            "taker entry skipped: ticker lease held by another "
                            "submitter (%s %s)",
                            venue,
                            ticker,
                        )
                        continue
                    if d.action == "buy":
                        # Shared cross-lane DIRECTIONAL lease (P1-8). Opening buys
                        # only: a sell-to-close reduces exposure and is never locked.
                        dir_owner, dir_reason = acquire_directional_lease(
                            SHARK_WALLET_ID, ticker, d.side, LANE_SHARK
                        )
                        if dir_owner is None:
                            release_ticker_lock(PRIMARY_ACCOUNT_ID, ticker, lease_owner)
                            logger.info(
                                "taker entry skipped: %s (%s %s)", dir_reason, venue, ticker
                            )
                            self.state.bot_status[venue] = f"SKIP: {dir_reason}"
                            continue
                try:
                    order_resp = await self.router.place_order_async(
                        venue, d, d.price, size, is_maker,
                        token_id=token,
                        kalshi_ticker=ticker if self._is_kalshi_venue(venue) else None,
                    )
                except KalshiUnfilledError as exc:
                    # Accepted but never filled within the slippage cap (canceled):
                    # a CONFIRMED zero fill, so the directional lease is dropped.
                    release_directional_lease_if_unfilled(
                        SHARK_WALLET_ID, ticker, dir_owner, never_sent=True
                    )
                    logger.warning("kalshi order unfilled/canceled: %s", exc)
                    self._maybe_alert_order_unfilled(venue, ticker)
                    continue  # do not record failed placements
                except Exception as exc:  # noqa: BLE001 - never crash the loop
                    detail = getattr(getattr(exc, "response", None), "text", "") or str(exc)
                    code = getattr(getattr(exc, "response", None), "status_code", None)
                    # Explicit 4xx only; a timeout / 5xx keeps the lease (may have filled).
                    release_directional_lease_if_unfilled(
                        SHARK_WALLET_ID, ticker, dir_owner, exc=exc
                    )
                    logger.warning("live order placement error (%s): %s", venue, detail)
                    self.scorecard.record_failure(reason="placement_error")
                    self._maybe_alert_order_rejected(venue, code, detail)
                    continue  # do not record failed placements
                finally:
                    if lease_owner is not None:
                        release_ticker_lock(PRIMARY_ACCOUNT_ID, ticker, lease_owner)
                # Verify the fill BEFORE tracking a position: Kalshi must have returned
                # an order_id AND filled_count > 0. An unfilled/rejected order must never
                # create a ghost position or fire a 🎯/win/loss alert.
                verified_order_id = self._extract_verified_fill(order_resp)
                if verified_order_id is None:
                    release_directional_lease_if_unfilled(
                        SHARK_WALLET_ID, ticker, dir_owner, resp=order_resp
                    )
                if self._is_kalshi_venue(venue) and verified_order_id is None:
                    logger.warning("kalshi order NOT verified filled — skipping position track")
                    self._maybe_alert_order_unfilled(venue, ticker)
                    continue

            # Record the REAL order that was just submitted to the exchange.
            self.scorecard.record_wager()
            trade_id = f"{venue}-{d.side}-{d.action}-{int(time.time())}"
            if d.action == "sell":
                # Sell-to-close: this closes a long we already entered, so its P&L is
                # realized NOW (exit - entry), not at window settlement. Re-recording
                # the close as a new open "sell" position made _settle_positions treat
                # it as a fresh short and settle it against the outcome — flipping a
                # real win into a spurious "Lost $..." (bought DOWN, closed at profit,
                # then reported a loss when DOWN actually won).
                self._realize_close(
                    venue=venue, tf=tf, strategy=d.strategy, side=d.side,
                    price=d.price, size=size,
                    entry_price=float(getattr(d, "entry_price", None) or d.price),
                    entry_fee=float(getattr(d, "entry_fee", 0.0) or 0.0),
                    exit_fee=fee, btc_price=self.state.btc_price, trade_id=trade_id,
                )
                self._placed_order_keys.add(key)
                self.state.bot_status[venue] = f"CLOSED {d.side.upper()} @ {round(d.price * 100)}¢"
                continue
            exposure += notional
            # Optimistic balance deduction so the wallet widget doesn't sit frozen
            # until the next 30s poll — deduct the notional immediately.
            bal = self.state.wallet_balances.get(venue)
            if bal is not None:
                self.state.wallet_balances[venue] = max(0.0, bal - notional)
            self._open.append({
                "tf": tf, "venue": venue, "side": d.side, "action": d.action,
                "price": fill_price, "size": size, "fee": fee,
                "strategy": d.strategy, "prob": d.prob_estimate,
                "notional": notional, "ts": time.time(),
                "btc_price": self.state.btc_price,
                "trade_id": trade_id, "entry_mode": entry_mode,
                # Verified-fill tracking: only a Kalshi order with a real order_id and
                # filled_count > 0 may enter the live position ledger (no ghosts).
                "verified_order_id": verified_order_id,
                "verified_fill": verified_order_id is not None,
                # Two-tiered exit-engine state (Phase 3): peak bid for the trailing
                # ratchet, a persistence timer for the wide-book hard floor, and a
                # re-fire guard for rapid WebSocket ticks.
                "peak_bid": fill_price,
                "breach_start_ts": None,
                "exit_in_flight_ts": None,
            })
            self._placed_order_keys.add(key)
            # Feed the 15m-lane critic one certified live entry so its per-window
            # cadence cap and consecutive-loss breaker stay accurate.
            if self._critic is not None:
                try:
                    self._critic.record_entry(
                        f"{venue}-{int(time.time()) // tf * tf}", asset=self._asset_for_venue(venue)
                    )
                except Exception as exc:  # noqa: BLE001 - never block a live fill
                    logger.debug("critic record_entry failed: %s", exc)
            self.state.bot_status[venue] = f"FIRING {d.side.upper()} @ {round(fill_price * 100)}¢"
            if self.brain is not None:
                self.brain.record_trade({
                    "trade_id": trade_id,
                    "venue": venue,
                    "window_start_ts": (int(time.time()) // tf) * tf,
                    "placed_at": time.time(),
                    "dir": d.side,
                    "entry_cents": round(fill_price * 100),
                    "contracts": size,
                    "btc_price_at_entry": self.state.btc_price,
                    "status": "filled",
                })
            # Part 3: emit the fill to execution_ledger + schedule +15s/+60s markouts.
            self._record_execution(
                venue=venue, side=d.side, price=fill_price, size=size,
                fee=fee, order_id=verified_order_id or trade_id, fill_ts=time.time(),
            )
            self._append_trade_log({
                "type": "signal", "ts": time.time(), "tf": tf, "venue": venue,
                "strategy": d.strategy, "side": d.side, "action": d.action,
                "price": fill_price, "size": size, "prob": d.prob_estimate,
                "notional": notional, "fee": fee, "entry_mode": entry_mode,
            })
            m = self._metric(d.strategy)
            m["trades"] += 1
            m["net_ev"] += d.ev_estimate
            m["notional_usd"] += notional
            m["fees_usd"] += fee
            vs = self._venue_stats[venue]
            vs["notional_usd"] += notional
            vs["trades"] += 1

            # Fire a throttled Telegram alert for the verified fill.
            self._maybe_alert_order(venue, d, size, notional, fee, verified_order_id)

    def _admin_shark_personality(self) -> str:
        """The ADMIN account's 🦈 Shark personality (fail-soft to deckhand)."""
        from btc_edge.kings_picks.wallet_store import get_shark_personality

        try:
            return get_shark_personality()
        except Exception:  # noqa: BLE001 - fail soft, never crash the trade path
            return "deckhand"

    async def _fire_member_shark_fanout(self, venue: str, d: Any) -> None:
        """Fan an approved Shark decision out to armed member accounts.

        Evaluates each armed ``WalletConfigStore`` account with ITS OWN
        ``shark_personality`` via ``submit_shark_fanout``, then submits through a
        per-account dispatcher. ADMIN and PARTNER are handled by their own dedicated
        lanes, so the dispatcher marks them ``skipped`` (never double-submit). Every
        outcome and personality rejection is folded into the activity scorecard, and
        a single account error is isolated so it never aborts another account.
        """
        if not self._is_kalshi_venue(venue):
            return
        from btc_edge.execution.shark_fanout import submit_shark_fanout
        from btc_edge.kings_picks.wallet_store import (
            ADMIN_ACCOUNT_KEY,
            PARTNER_ACCOUNT_KEY,
            get_wallet_config_store,
        )

        try:
            store = get_wallet_config_store()
            armed = [c for c in store.list_all() if bool(getattr(c, "shark_bot_enabled", False))]
        except Exception as exc:  # noqa: BLE001 - a DB blip must never crash the loop
            logger.warning("member fanout account list failed: %s", exc)
            return
        if not armed:
            return

        asset = self._asset_for_venue(venue)
        ticker = self._kalshi_ticker(venue)
        equity_by_account = {c.account_key: 0.0 for c in armed}
        cash_by_account = {c.account_key: 0.0 for c in armed}

        async def _member_submit(account_key, ticker_, side, count, price, *, maker_only, client_order_id):
            # ADMIN + PARTNER are already handled by their own lanes; mark them
            # skipped here so this fanout never double-submits them. Every other
            # armed account is a tenant — route it through its OWN isolated Kalshi
            # client (per-tenant personality + SHARK_TEST_MODE clamp apply upstream).
            from btc_edge.execution.tenant_fanout import tenant_submit

            if str(account_key).strip().upper() in (ADMIN_ACCOUNT_KEY, PARTNER_ACCOUNT_KEY):
                return {"status": "skipped", "reason": "dedicated_lane"}
            return await tenant_submit(
                account_key, ticker_, side, count, price,
                maker_only=maker_only, client_order_id=client_order_id,
                p_win=float(d.prob_estimate),
            )

        try:
            result = await submit_shark_fanout(
                store=store, submit=_member_submit, asset=asset, ticker=ticker,
                side=("up" if str(d.side).lower() in ("up", "yes") else "down"),
                price=float(d.price), count=1,
                equity_by_account=equity_by_account, cash_by_account=cash_by_account,
                spot_last_update_ts=time.time(), risk_controller=self._risk_gate,
                venue=venue, win_prob=float(d.prob_estimate),
                is_maker=(self._is_kalshi_venue(venue) and bool(self.settings.trading.maker_entries)),
            )
        except Exception as exc:  # noqa: BLE001 - never crash the loop
            self.scorecard.record_failure(reason="fanout_exception")
            logger.warning("member shark fanout failed (%s): %s", venue, exc)
            return

        rejected = result.get("rejected_by_personality") or {}
        if rejected:
            self.scorecard.absorb_rejections(rejected)
        for outcome in (result.get("outcomes") or []):
            if str(outcome.get("status") or "").lower() in ("error", "unfilled", "rejected"):
                self.scorecard.record_failure(reason="submission")

    async def _fire_partner_shark(self, venue: str, d: Any) -> None:
        """Mirror a live Shark BUY onto the PARTNER wallet (independent of ADMIN).

        Fires a fault-isolated taker order through the partner's OWN Kalshi client
        only when the partner's Shark toggle is ON and it has spendable cash. Sizing
        is computed from the PARTNER's own balance — never the admin's — so a $0
        admin wallet can never block the partner's mirror. A partner failure can
        never block or double-fire the primary (admin) entry.
        """
        if not self._is_kalshi_venue(venue):
            return
        from btc_edge.kings_picks.partner_executor import build_partner_client
        from btc_edge.kings_picks.wallet_store import (
            PARTNER_ACCOUNT_KEY,
            shark_bot_enabled,
            shark_scale_multiplier,
        )

        try:
            if not shark_bot_enabled(PARTNER_ACCOUNT_KEY):
                return
        except Exception:  # noqa: BLE001 - fail closed, never crash the loop
            return
        ticker = self._kalshi_ticker(venue)
        if not ticker:
            return
        client = build_partner_client()
        if client is None:
            return
        try:
            data = await client.get_balance()
            cash_cents = data.get("balance")
            cash = float(cash_cents) / 100.0 if cash_cents is not None else 0.0
        except Exception:  # noqa: BLE001
            return
        if cash <= 0 or not (0.0 < float(d.price) < 1.0):
            return
        # Per-account personality: re-evaluate the PARTNER's risk with ITS OWN
        # personality (never the admin's), so a conservative partner stands aside on
        # signals an aggressive admin would take — and vice versa.
        from btc_edge.kings_picks.wallet_store import get_shark_personality

        partner_personality = get_shark_personality(PARTNER_ACCOUNT_KEY)
        partner_risk = self._risk_gate.evaluate_decision(
            venue=venue, side=str(d.side), win_prob=float(d.prob_estimate),
            entry_price=float(d.price), live_balance=cash,
            is_maker=(self._is_kalshi_venue(venue) and bool(self.settings.trading.maker_entries)),
            personality=partner_personality,
        )
        if not partner_risk.approved:
            return
        scale = 0.25
        try:
            scale = float(shark_scale_multiplier(PARTNER_ACCOUNT_KEY))
        except Exception:  # noqa: BLE001
            pass
        # Size from the PARTNER's own cash: risk `scale` of cash, floored at 1
        # contract so a small-but-funded wallet still fires (the old 2% hard cap
        # rounded a ~$25 balance to zero contracts and silently skipped the partner).
        price = float(d.price)
        budget = cash * max(scale, 0.01)
        psize = int(budget // price)
        if psize < 1 and cash >= price:
            psize = 1
        if psize < 1:
            return
        side = "yes" if str(d.side).lower() in ("up", "yes") else "no"
        # Anti-stacking: one partner mirror per (ticker, side) per window, mirroring
        # the admin's "one entry per side per window" guard so the partner can never
        # stack the same contract across consecutive ticks.
        fired = getattr(self, "_partner_shark_fired", None)
        if fired is None:
            fired = set()
            self._partner_shark_fired = fired
        wkey = f"{ticker}|{side}"
        if wkey in fired:
            return
        fired.add(wkey)
        try:
            await client.submit_guaranteed_order(
                ticker=ticker,
                side=side,
                action="buy",
                count=psize,
                price=float(d.price),
                max_slippage_cents=6,
                lane="shark_partner",
            )
            logger.info("🦈 SHARK partner mirror: %s %s %dx @ %.2f", venue, side, psize, float(d.price))
        except Exception as exc:  # noqa: BLE001 - a partner failure never blocks primary
            logger.warning("🦈 SHARK partner mirror failed (%s %s): %s", venue, d.side, exc)

    @staticmethod
    def _extract_verified_fill(resp: Any) -> str | None:
        """Return the Kalshi order_id only when the order is verified FILLED (>0)."""
        if not isinstance(resp, dict):
            return None
        order = resp.get("order") or resp
        if not isinstance(order, dict):
            return None
        from btc_edge.connectors.kalshi_client import order_fill_snapshot

        order_id = str(order.get("order_id") or "")
        filled = order_fill_snapshot(resp)["filled"]  # V2 fill_count_fp aware
        if not order_id or filled <= 0:
            return None
        return order_id

    def _maybe_alert_order(
        self,
        venue: str,
        d: Any,
        size: float,
        notional: float,
        fee: float = 0.0,
        order_id: str | None = None,
    ) -> None:
        """Send a throttled Telegram alert for a VERIFIED fill (order_id + fills > 0).

        Only fires after the fill is confirmed, and prints the exact integer
        contracts, fill price, fee, and net profit on win.
        """
        # Desk narrator TRADE_ENTRY (additive; never blocks, dedup'd by the agent).
        asset = self._asset_for_venue(venue)
        window_ts = (int(time.time()) // 900) * 900
        self._emit_desk_event({
            "event_type": "TRADE_ENTRY",
            "asset": asset,
            "window_id": f"{asset}-{window_ts}",
            "direction": "YES" if d.side == "up" else "NO",
            "stake_usd": float(notional),
            "contract_price": float(d.price),
            "prob_pct": float(d.prob_estimate) * 100.0,
            "implied_pct": float(d.price) * 100.0,
            "edge_pct": (float(d.prob_estimate) - float(d.price)) * 100.0,
            "sizing_rationale": f"{d.strategy} strategy; {size:.1f} contracts",
            "regime": self.state.regime,
        })
        if not self._alerter.enabled:
            return
        now = time.time()
        if now - self._last_alert_ts < 30.0:
            return
        self._last_alert_ts = now
        venue_label = self._venue_label(venue)
        direction = "UP" if d.side == "up" else "DOWN"
        pct = int(round(d.price * 100))
        contracts = max(1, int(round(size)))
        # Each contract pays $1 if it resolves correct, so the payout is the contract
        # count; net profit is payout minus the notional spent and the fee.
        payout = contracts
        profit = payout - notional - fee
        oid = f" #{order_id}" if order_id else ""
        text = (
            f"🎯 {venue_label} {direction} FILLED: {contracts} contracts @ {pct}¢{oid} — "
            f"pay ${notional:.2f} (fee ${fee:.2f}) → win ${payout:.2f} (net +${profit:.2f}). 🚀"
        )
        self._deduped_send(text)

    def _maybe_alert_order_unfilled(self, venue: str, ticker: str) -> None:
        """``🚫 ORDER CANCELED/UNFILLED`` — order accepted but no liquidity within cap.

        Distinct from an HTTP rejection: this is a *canceled/unfilled* order (we
        already ``DELETE``d any resting maker leg before this), NOT a server error.
        """
        if not self._alerter.enabled:
            return
        now = time.time()
        if now - self._last_order_error_alert_ts < 300.0:
            return
        self._last_order_error_alert_ts = now
        del venue
        text = f"🚫 ORDER CANCELED/UNFILLED: {ticker} — No liquidity within 3¢ slippage cap"
        self._deduped_send(text)

    def _maybe_alert_order_rejected(self, venue: str, code: int | None, detail: str) -> None:
        """``🚨 KALSHI API REJECTED ORDER`` — strictly for HTTP 4xx/5xx errors."""
        if not self._alerter.enabled:
            return
        now = time.time()
        if now - self._last_order_error_alert_ts < 300.0:
            return
        self._last_order_error_alert_ts = now
        vlabel = self._venue_label(venue)
        code_str = str(code) if code is not None else "?"
        text = f"🚨 {vlabel} API REJECTED ORDER: HTTP {code_str}: {detail or 'unknown error'}"
        self._deduped_send(text)

    def _fire_forget(self, coro) -> None:
        """Schedule a coroutine fire-and-forget without ever blocking the OMS.

        In an async context the coroutine is scheduled on the running loop; in a
        sync/test context (no running loop) it is explicitly discarded via ``close()``
        so it never leaks an un-awaited warning AND never fires a real network call.
        Failures are always swallowed — alerting must never crash or stall the loop.
        """
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            close = getattr(coro, "close", None)
            if close is not None:
                close()
            return
        with contextlib.suppress(Exception):
            loop.create_task(coro)

    def _deduped_send(
        self,
        text: str,
        ttl_seconds: float = 60.0,
        channel_type: str | None = None,
    ) -> None:
        """Send a Telegram message, deduped by content hash within a short TTL.

        Identical alerts (same message content) within ``ttl_seconds`` are suppressed
        so a rapid sequence of duplicate state/events never spams the operator twice.
        ``channel_type="knights_group"`` targets the protected whale group; the
        default (``None``) keeps the alerter's admin-DM routing.
        """
        if not self._alerter.enabled or not text:
            return
        key = hashlib.md5(text.encode("utf-8")).hexdigest()
        now = time.time()
        if now - self._last_notification_ts.get(key, 0.0) < ttl_seconds:
            return
        self._last_notification_ts[key] = now
        if len(self._last_notification_ts) > 500:
            keep = sorted(self._last_notification_ts.items(), key=lambda kv: -kv[1])[:250]
            self._last_notification_ts = dict(keep)
        if channel_type is None:
            self._fire_forget(self._alerter.send(text))
        else:
            self._fire_forget(self._alerter.send(text, channel_type=channel_type))

    def _verbose_send(
        self,
        text: str,
        ttl_seconds: float = 60.0,
        channel_type: str | None = None,
    ) -> None:
        """Route ROUTINE chatter to Telegram — only when verbose broadcast is ON.

        TELEGRAM SPAM PURGE: ``WINDOW START`` / ``SCANNER UPDATE`` / ``ENTRY PAUSE``
        / ``ROUND SKIPPED`` / ``WINDOW SETTLED`` / ``⏰ 1 min left`` are diagnostics.
        With ``TELEGRAM_VERBOSE_BROADCAST`` off (the default) they are written to
        the local Python log only, so the feed stays reserved for fills and live
        whale calls. (The hourly recap is personal-bot/DM only, not feed traffic.)
        Flip ``TELEGRAM_VERBOSE_BROADCAST=1`` to restore the old verbose
        behaviour without a code change.
        """
        if not text:
            return
        if not broadcast_policy.verbose_broadcast_enabled():
            logger.debug(
                "telegram suppressed (verbose broadcast off): %s",
                str(text)[:200].replace("\n", " | "),
            )
            return
        self._deduped_send(text, ttl_seconds=ttl_seconds, channel_type=channel_type)

    # Early-window / temporary pause reasons are reported as an "ENTRY PAUSE", not a
    # misleading "ROUND SKIPPED" that implies the whole 15m window is dead.
    _PAUSE_REASONS = frozenset({
        "entry warmup",
        "swarm consensus too weak",
        "chasing an already-moved side",
    })

    def _maybe_notify_round_skip(self, venue: str, ticker: str, window_ts: int) -> None:
        """Emit ONE "ENTRY PAUSE" (temporary) or "ROUND SKIPPED" (full sit-out) per window."""
        asset = self._asset_for_venue(venue)
        reason = self._current_skip_reason or "no qualifying entry"
        # Desk narrator ROUND_PASS (dedup'd by the agent itself; never blocks the OMS).
        self._emit_desk_event({
            "event_type": "ROUND_PASS",
            "asset": asset,
            "window_id": f"{asset}-{window_ts}",
            "reason": reason,
            "edge_pct": (self.state.model_prob.get(venue, 0.5)
                         - float((self._venue_market(venue, "15m") or {}).get("prob_up") or 0.5)) * 100.0,
            "required_edge_pct": self.settings.trading.min_net_edge * 100.0,
            "regime": self.state.regime,
        })
        del venue
        # --- TELEGRAM SPAM PURGE -------------------------------------------
        # ``⏸️ ENTRY PAUSE`` / ``⚠️ ROUND SKIPPED`` are pure scanner chatter and
        # must NOT reach Telegram. They are routed to the local Python log only.
        # The per-window state lock below is still enforced — a declared sit-out
        # must keep blocking later entries in that window regardless of alerting.
        reason = self._current_skip_reason or "no qualifying entry"
        is_pause = reason in self._PAUSE_REASONS
        dedup_set = self._pause_notified_rounds if is_pause else self._skip_notified_rounds
        if window_ts in dedup_set:
            return
        dedup_set.add(window_ts)
        if len(dedup_set) > 1000:
            dedup_set.intersection_update(sorted(dedup_set)[-500:])
        if is_pause:
            logger.info("ENTRY PAUSE: %s — %s", ticker, reason)
            self._verbose_send(
                f"⏸️ ENTRY PAUSE: {ticker} — {reason}", ttl_seconds=300.0
            )
        else:
            logger.info("ROUND SKIPPED: %s — %s", ticker, reason)
            self._verbose_send(
                f"⚠️ ROUND SKIPPED: {ticker} — {reason}", ttl_seconds=300.0
            )
            # Lock the window: once we declare a full sit-out, block any later entry
            # in the same 15m window so the state machine can't contradict itself.
            self._locked_skip_rounds.add(window_ts)

    def current_round_skipped(self) -> bool:
        """True when the active round has been skipped (for suppressing routine pings)."""
        return self._current_skip_reason is not None

    def _maybe_alert_settlement(self, pos: dict, pnl: float) -> None:
        """Clean win/loss Telegram ping when a position settles.

        On a win, also bumps ``state.sell_win_seq`` (so the dashboard plays the
        "yeaaa" sound) and pushes the celebration audio to Telegram.
        """
        # Ghost-position guard: never emit a win/loss for an unverified (unfilled /
        # rejected) order. Only Kalshi orders with order_id + filled_count > 0 may
        # produce a real-money result.
        if pos.get("verified_fill", True) is False:
            return
        # Desk narrator ROUND_OUTCOME (additive; never blocks, dedup'd by the agent).
        venue = pos.get("venue", "kalshi")
        outcome_asset = self._asset_for_venue(venue)
        outcome_ts = (int(time.time()) // 900) * 900
        vs = self.state.venue_stats.get(venue, {}) or {}
        _wins = int(vs.get("wins", 0))
        _losses = int(vs.get("losses", 0))
        _total = _wins + _losses
        self._emit_desk_event({
            "event_type": "ROUND_OUTCOME",
            "asset": outcome_asset,
            "window_id": f"{outcome_asset}-{outcome_ts}",
            "result": "WIN" if pnl > 0 else "LOSS",
            "net_pnl_usd": float(pnl),
            "entry_price": float(pos.get("price", 0.0)),
            "session_win_rate_pct": (_wins / _total * 100.0) if _total else 0.0,
            "session_pnl_usd": float(vs.get("pnl_usd", 0.0)),
            "regime": self.state.regime,
        })
        asset = self._venue_label(pos.get("venue", "kalshi"))
        direction = "UP" if pos.get("side") == "up" else "DOWN"
        pct = int(round(float(pos.get("price", 0.5)) * 100))
        fee = float(pos.get("fee", 0.0) or 0.0)
        if pnl > 0:
            # Bump the win counter regardless of Telegram, so the dashboard's
            # celebration sound fires even if the bot token is unset.
            self.state.sell_win_seq += 1
            text = f"✅ [{asset}] Won ${pnl:.2f} on {direction} (bought at {pct}%). Nice! 🎉"
        elif fee > 0 and abs(pnl) <= fee + 0.005:
            # The "loss" is fully explained by fees — a flat/break-even close, not a
            # real price move against us. Say so instead of a scary "Lost $0.16".
            text = f"🏁 [{asset}] {direction} closed flat — fees ${fee:.2f} (no real loss)."
        else:
            text = f"❌ [{asset}] Lost ${-pnl:.2f} on {direction} (bought at {pct}%). On to the next one."
        if not self._alerter.enabled:
            return
        self._deduped_send(text)
        if pnl > 0:
            self._fire_forget(self._alerter.send_audio(WIN_AUDIO_PATH, caption=text))

    def _engine_ledger_summary(self) -> str:
        """``BTC: XW/YL | ETH: XW/YL | SOL: XW/YL`` per-engine real W/L summary."""
        parts = []
        for eng in ("BTC", "ETH", "SOL"):
            ld = self._engine_ledgers.get(eng, {"wins": 0, "losses": 0})
            parts.append(f"{eng}: {ld['wins']}W/{ld['losses']}L")
        return " | ".join(parts)

    def _notify_window_start(self, ctx: MarketContext, ticker: str) -> None:
        """``🟢 WINDOW START`` — LOCAL LOG ONLY (Telegram spam purge).

        Window-start telemetry is routed to the Python log so the production
        Telegram feed stays reserved for real money events (BUY/SELL/WIN/LOSS and
        Whale Calls). The signal is still computed and logged for diagnostics.
        """
        asset = self._venue_label(ctx.venue)
        strike = ctx.window_open_price
        spot = ctx.current_spot
        spread_c = int(round((ctx.best_ask - ctx.best_bid) * 100))
        regime = str(getattr(ctx, "regime", "") or "UNKNOWN")
        logger.info(
            "WINDOW START [%s] %s — strike=%s spot=%s spread=%dc regime=%s",
            asset, ticker, strike, spot, spread_c, regime,
        )
        self._verbose_send(
            f"🟢 WINDOW START [{asset}] {ticker} — strike={strike} spot={spot} "
            f"spread={spread_c}c regime={regime}",
            ttl_seconds=600.0,
        )

    def _notify_scanner_update(self, ctx: MarketContext, ticker: str) -> None:
        """``🔍 SCANNER UPDATE`` — LOCAL LOG ONLY (Telegram spam purge)."""
        strike = ctx.window_open_price
        spot = ctx.current_spot
        delta = (spot - strike) if (strike and spot) else 0.0
        model_pct = int(round(ctx.prob_estimate * 100))
        kalshi_pct = int(round(ctx.best_ask * 100))
        edge_pct = ctx.prob_estimate - ctx.best_ask
        vlabel = self._venue_label(ctx.venue)
        logger.info(
            "SCANNER UPDATE [%s] %s — spot-strike=%+.2f model=%d%% vs %dc "
            "edge=%+.1fc",
            vlabel, ticker, delta, model_pct, kalshi_pct, edge_pct * 100.0,
        )
        self._verbose_send(
            f"🔍 SCANNER UPDATE [{vlabel}] {ticker} — spot-strike={delta:+.2f} "
            f"model={model_pct}% vs {kalshi_pct}c edge={edge_pct * 100.0:+.1f}c",
            ttl_seconds=600.0,
        )

    def _maybe_narrate_window(self, ctx: MarketContext, venue: str, tf: int, ticker: str, now: float) -> None:
        """Fire the 15m session narrative (WINDOW START + SCANNER UPDATE) once each."""
        if not self._is_kalshi_venue(venue):
            return
        window_ts = (int(now) // tf) * tf
        elapsed = max(0.0, tf - ctx.time_remaining)
        if window_ts not in self._window_start_notified:
            self._window_start_notified.add(window_ts)
            self._notify_window_start(ctx, ticker)
        # Scanner update once per window, after warmup (~min 3-5) and only while no
        # trade has been taken yet this window (dedup'd; a fill supersedes it).
        if 180.0 <= elapsed < 300.0 and window_ts not in self._scanner_notified:
            self._scanner_notified.add(window_ts)
            self._notify_scanner_update(ctx, ticker)

    def _notify_window_settlement(self, venue: str, outcome: float, window_pnl: float) -> None:
        """``🏁 [ASSET 15m] WINDOW SETTLED`` — LOCAL LOG ONLY (Telegram spam purge).

        TELEGRAM SPAM PURGE / HOURLY CONSOLIDATION: individual 15-minute asset
        settlements must NEVER be broadcast. Three engines x four windows per hour
        meant up to 12 ``WINDOW SETTLED`` cards an hour, which buried the Whale
        Calls. Every closed window is now accumulated into
        :attr:`_hourly_rollup` (SQLite) and reported ONCE per hour by
        :meth:`_maybe_send_hourly_digest`.

        The full card text is still composed and written to the local Python log
        at INFO so the operator can reconstruct any window from the logs, and it
        is pushed to Telegram only when ``TELEGRAM_VERBOSE_BROADCAST`` is ON.
        """
        if not self._is_kalshi_venue(venue):
            return
        direction = "UP 📈" if outcome >= 0.5 else "DOWN 📉"
        total = self._total_pnl
        sw, sl = self._shadow_wins, self._shadow_losses
        # Per-engine real W/L ledgers (BTC/ETH/SOL).
        ledgers = self._engine_ledger_summary()
        ticker = self._kalshi_ticker(venue)
        asset = self._venue_label(venue)
        text = (
            f"🏁 [{asset}] WINDOW SETTLED: {ticker} — {direction}\n"
            f"Real window PnL {window_pnl:+.2f} | Session PnL {total:+.2f}\n"
            f"🤖 AI Shadow: {sw}W/{sl}L\n"
            f"Engines: {ledgers}"
        )
        logger.info(
            "WINDOW SETTLED [%s] %s — %s | real PnL %+.2f | session %+.2f "
            "| shadow %dW/%dL | %s (telegram suppressed; folded into hourly recap)",
            asset, ticker, direction, float(window_pnl), total, sw, sl, ledgers,
        )
        self._verbose_send(text, ttl_seconds=600.0)

    def _realize_close(
        self,
        *,
        venue: str,
        tf: int,
        strategy: str,
        side: str,
        price: float,
        size: float,
        entry_price: float,
        entry_fee: float,
        exit_fee: float,
        btc_price: float | None,
        trade_id: str,
    ) -> float:
        """Realize the P&L of a sell-to-close and record it as a settled trade.

        A close already has its cash flow (bought at ``entry_price``, sold at
        ``price``), so — unlike ``_settle_positions`` — it never touches the window
        outcome. Returns the realized P&L.
        """
        trade_pnl = (price - entry_price) * size - entry_fee - exit_fee
        # Credit the sale proceeds back to the wallet (optimistic, mirroring the
        # buy-side debit) so the wallet widget doesn't sit frozen until the poll.
        bal = self.state.wallet_balances.get(venue)
        if bal is not None:
            self.state.wallet_balances[venue] = bal + price * size
        self._recent_trades.append({
            "ts": time.time(), "tf": tf, "venue": venue, "strategy": strategy,
            "side": side, "action": "sell", "price": price, "size": size,
            "notional": price * size, "fee": entry_fee + exit_fee, "pnl": trade_pnl,
        })
        self._append_trade_log({
            "type": "settle", "ts": time.time(), "tf": tf, "venue": venue,
            "strategy": strategy, "side": side, "action": "sell", "price": price,
            "size": size, "notional": price * size, "fee": entry_fee + exit_fee,
            "pnl": trade_pnl,
        })
        m = self._metric(strategy)
        m["trades"] += 1
        m["wins"] += 1 if trade_pnl > 0 else 0
        m["losses"] += 1 if trade_pnl < 0 else 0
        self._record_strategy_outcome(strategy, trade_pnl > 0)
        m["pnl_usd"] += trade_pnl
        m["fees_usd"] += entry_fee + exit_fee
        if m["trades"]:
            m["win_rate"] = m["wins"] / m["trades"]
        vs = self._venue_stats[venue]
        vs["wins"] += 1 if trade_pnl > 0 else 0
        vs["losses"] += 1 if trade_pnl < 0 else 0
        vs["notional_usd"] += price * size
        vs["trades"] += 1
        vs["pnl_usd"] += trade_pnl
        self._recent_trades = self._recent_trades[-50:]
        self._total_pnl += trade_pnl
        self._equity_curve.append((time.time(), self._total_pnl))
        if len(self._equity_curve) > 200:
            self._equity_curve = self._equity_curve[-200:]
        self.safety.record_pnl(trade_pnl)
        # Feed the daily drawdown guard so it can trip the hard kill-switch.
        self._drawdown_guard.record_pnl(trade_pnl)
        if self.brain is not None:
            self.brain.record_trade({
                "trade_id": trade_id,
                "venue": venue,
                "window_start_ts": (int(time.time()) // tf) * tf,
                "placed_at": time.time(),
                "dir": side,
                "entry_cents": round(entry_price * 100),
                "contracts": size,
                "btc_price_at_entry": btc_price,
                "status": "settled",
                "settled_pnl_usd": trade_pnl,
                "won": 1 if trade_pnl > 0 else 0,
            })
        self._maybe_alert_settlement(
            {"side": side, "price": entry_price, "fee": entry_fee + exit_fee, "venue": venue},
            trade_pnl,
        )
        # Track realized win/loss for the rr_ratio (avg_win / |avg_loss|) telemetry.
        if trade_pnl > 0:
            self._realized_wins.append(trade_pnl)
        elif trade_pnl < 0:
            self._realized_losses.append(trade_pnl)
        if len(self._realized_wins) > 200:
            self._realized_wins = self._realized_wins[-200:]
        if len(self._realized_losses) > 200:
            self._realized_losses = self._realized_losses[-200:]
        return trade_pnl

    def _sync_bot_bets(self) -> None:
        """Mirror this run's open orders into ``engine_state.bot_bets``.

        Maps each open position to the shape the rocket widgets expect so a bet's
        horizontal entry line + callout pill render at the correct BTC price.
        """
        bets: list[dict[str, Any]] = []
        for p in self._open:
            venue = p.get("venue") or "kalshi"
            side = str(p.get("side") or "up").lower()
            ts = float(p.get("ts") or time.time())
            price = float(p.get("price") or 0.5)
            size = float(p.get("size") or 0.0)
            bet: dict[str, Any] = {
                "id": f"{venue}-{side}-{int(ts)}",
                "t": ts,
                "btcPrice": p.get("btc_price"),
                "dir": side,
                "cents": round(price * 100),
                "status": "filled",
                "venue": venue,
                "strategy": p.get("strategy", ""),
                "dollarCost": round(price * size, 2),
                "exitType": p.get("exit_type", "OPEN"),
            }
            if venue == "kalshi":
                bet["contracts"] = size
            else:
                bet["shares"] = size
            bets.append(bet)
        self.state.bot_bets = bets

    def _update_state(self, ctx: MarketContext, decisions: list[Any]) -> None:
        self.state.regime = ctx.regime
        self._sync_bot_bets()
        # Per-strategy metrics + equity curve are the bot's *internal* accounting of
        # the real orders it placed. Venue totals / trade history / P&L come from
        # the REAL portfolio poller (portfolio_poller.py), not local settlement.
        self.state.strategy_metrics = self._metrics
        self.state.equity_curve = self._equity_curve[-200:]
        self.state.risk["at_risk_usd"] = sum(p["price"] * p["size"] for p in self._open)
        if decisions:
            self.state.signals = [
                f"{d.strategy}: {d.action} {d.side} @ {d.price:.3f} (EV {d.ev_estimate:+.3f})"
                for d in decisions[:6]
            ]
        else:
            tone = "bullish" if self.state.news_sentiment > 0.15 else (
                "bearish" if self.state.news_sentiment < -0.15 else "neutral"
            )
            self.state.signals = [f"No edge yet — news is {tone}. Waiting for a setup."]

    def _record_gate_reject(self, reason: str) -> None:
        """Record one rejection at a specific gate/reason for the Supervisor."""
        self._gate_rejects[reason] = self._gate_rejects.get(reason, 0) + 1

    def _drop_unbookable_polymarket_entries(self, decisions: list[Any], ctx: Any, venue: str) -> list[Any]:
        """Polymarket BUY entries are disabled until a real CLOB book is wired.

        ``_build_context`` only fetches a live book for Kalshi venues, so every
        Polymarket context carries bid 0 / ask 1 and every BUY dies as
        ``stale_or_missing_orderbook`` - except under gusto mode, which bypasses
        ``_filter_entries`` for Polymarket entirely (a latent ask=1.0 order path).
        Exits/sells and the shadow strategies are untouched.
        """
        if venue != "polymarket" or polymarket_entries_enabled():
            return decisions
        kept = []
        for d in decisions:
            if getattr(d, "action", None) == "buy":
                self._record_filter_drop(ctx, d, "polymarket_entries_disabled")
                continue
            kept.append(d)
        return kept

    def _record_filter_drop(self, ctx: Any, d: Any, reason: str) -> None:
        """One ``_filter_entries`` drop: Supervisor counter + persisted funnel row."""
        self._record_gate_reject(reason)
        try:
            self._filter_drops.add(getattr(ctx, "venue", ""), getattr(d, "side", ""), reason)
        except Exception:  # noqa: BLE001 - telemetry never blocks a decision
            pass

    def _filter_entries(self, decisions: list[Any], ctx: MarketContext, tf: int) -> list[Any]:
        """Drop entries that chase an already-moved side or fire too early.

        - Warmup: stay flat for the first ``entry_warmup_seconds`` of the window
          (no information to act on yet).
        - Anti-chase: skip "up" bets once BTC is already up ``chase_guard_pct``%
          since open (and symmetrically for "down"), so the bot never buys a move
          that has already happened.

        Gusto recovery mode bypasses both filters for Polymarket so the bot can
        fire immediately and on already-moved sides to claw a balance back.
        """
        if self.state.gusto_mode and getattr(ctx, "venue", "") == "polymarket":
            return decisions
        chase = self.settings.trading.chase_guard_pct
        warmup = self.settings.trading.entry_warmup_seconds
        longshot = getattr(self.settings.trading, "longshot_guard_pct", 0.15)
        delta = ctx.window_delta_pct
        remaining = ctx.time_remaining
        kept: list[Any] = []
        had_buys = any(d.action == "buy" for d in decisions)
        skip_reason: str | None = None
        for d in decisions:
            if d.action == "buy":
                self._candidates_evaluated += 1
            # Swarm quorum gate (Phase 4): a BUY entry only fires when the 20-agent
            # swarm has a strong, low-dispersion consensus on that side (>=14/20
            # agents agree and the IQR is tight). This replaces the naive "any
            # strategy with a hair of edge fires" behavior with a robust quorum vote.
            if d.action == "buy":
                swarm = self.state.swarm.get(ctx.venue) or {}
                qkey = "quorum_up" if d.side == "up" else "quorum_down"
                quorum = int(swarm.get(qkey, 0) or 0)
                dispersion = float(swarm.get("dispersion_iqr", 1.0) or 1.0)
                if quorum < SWARM_MIN_QUORUM or dispersion > SWARM_MAX_DISPERSION:
                    skip_reason = skip_reason or "swarm consensus too weak"
                    self._record_filter_drop(ctx, d, "swarm_consensus")
                    continue
                # Fail-closed book check: a missing/stale/crossed book
                # (best_bid<=0 / best_ask>=1) rejects BEFORE the unified guard so
                # the tick terminates strictly as stale_or_missing_orderbook.
                if ctx.best_bid <= 0.0 or ctx.best_ask >= 1.0:
                    skip_reason = skip_reason or "stale or missing orderbook"
                    self._record_filter_drop(ctx, d, "stale_or_missing_orderbook")
                    continue
                # BTC lead-lag confirmation gate (KXETH15M / KXSOL15M): an altcoin
                # entry only fires when BTC 1m & 5m velocity align with the signal
                # side AND the Kalshi altcoin spread is <= 3¢ (never fade BTC on an
                # altcoin 15m window).
                # Unified 4-asset entry guard: BTC (kalshi), ETH, SOL and XRP all pass
                # the SAME boundaries before any order is submitted. Altcoin venues keep
                # their BTC lead-lag pre-filter on top; BTC and XRP get the guard alone.
                if ctx.venue in ("kalshi_eth", "kalshi_sol", "kalshi_xrp"):
                    btc_prices = [p for _, p in self.state.price_history if p is not None]
                    spread_c = (ctx.best_ask - ctx.best_bid) * 100.0
                    ok, reason = btc_lead_lag_gate(d.side, btc_prices, spread_c)
                    if not ok:
                        skip_reason = skip_reason or "BTC lead-lag alignment"
                        self._record_filter_drop(ctx, d, f"btc_lead_lag:{reason}")
                        logger.info("altcoin gate block %s %s: %s", ctx.venue, d.side, reason)
                        continue
                if ctx.venue in UNIFIED_GUARD_VENUES:
                    ag = self.settings.altcoin_guard
                    asset = self._asset_for_venue(ctx.venue)
                    edge_cfg = self.settings.asset_edge(asset)
                    entry_price = ctx.best_ask if d.side == "up" else (1.0 - ctx.best_bid)
                    prob_for_side = ctx.prob_estimate if d.side == "up" else (1.0 - ctx.prob_estimate)
                    # ``tuned_guard_params`` layers the auto-tuner's LIVE values on
                    # top of config.yaml, so a tuning run applies on THIS entry
                    # instead of after a cold reboot.
                    guard_kwargs = tuned_guard_params(base=ag)
                    # Per-asset min_edge decoupling: each asset carries its own
                    # edge floor (per_asset_edge.<ASSET>.min_edge) so a shared
                    # altcoin_guard.min_edge can never lock out BTC via altcoins.
                    if getattr(edge_cfg, "min_edge", None) is not None:
                        guard_kwargs["min_edge"] = float(edge_cfg.min_edge)
                    ok, reason = altcoin_entry_guard(
                        d.side, entry_price, prob_for_side, remaining,
                        alt_spot=ctx.current_spot,
                        strike_price=ctx.window_open_price,
                        **guard_kwargs,
                    )
                    if not ok:
                        self.state.altcoin_blocked["blocked"] += 1
                        if "longshot" in reason:
                            self.state.altcoin_blocked["late_longshot"] += 1
                        if "overconfidence" in reason:
                            self.state.altcoin_blocked["overconfident"] += 1
                        skip_reason = skip_reason or "unified entry guard"
                        self._record_filter_drop(ctx, d, f"unified_entry_guard:{reason}")
                        logger.info("entry guard block %s %s: %s", ctx.venue, d.side, reason)
                        continue
                # Deterministic time-decay gate: hard-block the early-window
                # coinflip (Phase 1) and settlement freeze (Phase 4), and only let
                # a buy through inside the theta-crush / late-pin phases when the
                # move is structurally clear of the strike with a real EV edge.
                gate = self._pre_gate.evaluate(
                    elapsed_seconds=max(0.0, tf - remaining),
                    spot_price=ctx.current_spot,
                    strike_price=ctx.window_open_price,
                    realized_vol_per_sec=self._realized_vol_per_sec(ctx),
                    market_ask=(ctx.best_ask if d.side == "up" else (1.0 - ctx.best_bid)),
                    swarm_consensus=float(swarm.get("consensus_prob", 0.5) or 0.5),
                    true_prob=(ctx.prob_estimate if d.side == "up" else (1.0 - ctx.prob_estimate)),
                    recent_ticks=[p for _, p in self.state.price_history[-5:] if p is not None],
                    is_altcoin=ctx.venue in ("kalshi_eth", "kalshi_sol"),
                )
                if not gate.allow:
                    skip_reason = skip_reason or (
                        "settlement freeze (late window)" if gate.phase == "freeze"
                        else "volatility / no structural edge"
                    )
                    self._record_filter_drop(ctx, d, 
                        "settlement_freeze" if gate.phase == "freeze" else "time_decay"
                    )
                    continue
            if remaining > tf - warmup:
                skip_reason = skip_reason or "entry warmup"
                self._record_filter_drop(ctx, d, "entry_warmup")
                continue
            if d.side == "up" and delta > chase:
                skip_reason = skip_reason or "chasing an already-moved side"
                self._record_filter_drop(ctx, d, "chase_guard")
                continue
            if d.side == "down" and delta < -chase:
                skip_reason = skip_reason or "chasing an already-moved side"
                self._record_filter_drop(ctx, d, "chase_guard")
                continue
            # Longshot guard: never buy the FAR side once BTC has already run hard the
            # other way (e.g. "up" at ~1c when BTC is down $150+ with minutes left) —
            # that's a guaranteed-not-win lottery ticket with no opposing order flow.
            if d.side == "up" and delta < -longshot:
                skip_reason = skip_reason or "longshot (far side after a big move)"
                self._record_filter_drop(ctx, d, "longshot_guard")
                continue
            if d.side == "down" and delta > longshot:
                skip_reason = skip_reason or "longshot (far side after a big move)"
                self._record_filter_drop(ctx, d, "longshot_guard")
                continue
            kept.append(d)
        # Record the skip so tick() can emit ONE "ROUND SKIPPED" Telegram warning.
        if had_buys and not kept:
            self._current_skip_reason = skip_reason or "no qualifying entry"
        return kept

    def _calibrated_edge_for_side(self, ctx: MarketContext, venue: str, side: str):
        """Run the calibrated-edge engine for one side (up/down) of ``ctx``."""
        asset = self._asset_for_venue(venue)
        edge_cfg = self.settings.asset_edge(asset)
        cal_cfg = self.settings.calibration
        if side == "up":
            side_prob = ctx.prob_estimate
            side_bid = ctx.best_bid
            side_ask = ctx.best_ask
        else:
            side_prob = 1.0 - ctx.prob_estimate
            side_bid = 1.0 - ctx.best_ask
            side_ask = 1.0 - ctx.best_bid
        return evaluate_calibrated_edge(
            side_prob, side_bid, side_ask,
            venue=("polymarket" if venue == "polymarket" else "kalshi"),
            w_base=cal_cfg.w_base,
            tail_book_weight=cal_cfg.tail_book_weight,
            longshot_floor=edge_cfg.longshot_floor,
            max_entry_price=edge_cfg.max_entry_price,
            max_spread=edge_cfg.max_spread,
            min_calibrated_edge=edge_cfg.min_calibrated_edge,
            min_logit_edge=edge_cfg.min_logit_edge,
            kelly_multiplier=1.0,
            max_kelly_cap=self.settings.trading.quarter_kelly_cap_pct / 100.0,
            tail_calibrated=cal_cfg.tail_calibrator_enabled,
        )

    def _apply_calibrated_edge_gate(
        self, decisions: list[Any], ctx: MarketContext, venue: str, tf: int
    ) -> list[Any]:
        """Replace raw ``model_prob - ask`` with the calibrated-edge engine.

        Every surviving BUY is re-evaluated through
        :func:`evaluate_calibrated_edge` (logit-space shrinkage + hard
        anti-longshot/spread/price guards + fee-adjusted EV). A buy must also
        clear ``confirmation_ticks`` *consecutive* qualifying ticks and (when
        enabled) a spot-momentum agreement before it survives. SELLs pass
        through untouched (you can always flatten).
        """
        if not decisions:
            return decisions
        # Health-guard demotion: if ``shark_core`` has been demoted to shadow, drop
        # its live BUYs (SELLs still pass so any open position can flatten).
        if "shark_core" in self._health_demoted:
            return [d for d in decisions if d.action != "buy"]
        asset = self._asset_for_venue(venue)
        cal_cfg = self.settings.calibration
        kept: list[Any] = []
        for d in decisions:
            if d.action != "buy":
                kept.append(d)
                continue
            decision = self._calibrated_edge_for_side(ctx, venue, d.side)
            key = f"{venue}:{asset}:{ctx.window_ts}:{d.side}"
            # Register every tick so a failed tick resets the streak to zero.
            confirmed = self._confirmation.register(key, decision.should_trade)
            if not decision.should_trade:
                self._reject_reasons[decision.reject_reason] = (
                    self._reject_reasons.get(decision.reject_reason, 0) + 1
                )
                self._record_gate_reject(f"calibrated_edge:{decision.reject_reason}")
                logger.info(
                    "calibrated-edge reject (%s %s %s): %s raw_edge=%+.4f cal_edge=%+.4f ev=%+.4f",
                    venue, asset, d.side, decision.reject_reason,
                    decision.raw_edge, decision.calibrated_edge, decision.fee_adjusted_ev,
                )
                continue
            if not confirmed:
                logger.info(
                    "calibrated-edge pending (%s %s %s): %d/%d ticks",
                    venue, asset, d.side, self._confirmation.count(key), cal_cfg.confirmation_ticks,
                )
                continue
            if cal_cfg.require_spot_momentum:
                delta = ctx.window_delta_pct
                if delta is None:
                    momentum_ok = False  # no spot delta -> fail closed (no signal)
                else:
                    momentum_ok = (d.side == "up" and delta > 0.0) or (d.side == "down" and delta < 0.0)
                if not momentum_ok:
                    logger.info(
                        "calibrated-edge no spot momentum (%s %s): delta=%+.4f%%", venue, d.side, delta,
                    )
                    continue
            kept.append(d)
        return kept

    def _shadow_record_fill(
        self,
        ctx: MarketContext,
        venue: str,
        tf: int,
        strategy_id: str,
        side: str,
        price: float,
        model_prob: float,
        decision,
    ) -> None:
        """Record one hypothetical fill into the ShadowLedger under ``strategy_id``.

        Uses the calibrated ``decision`` for the Brier/book-baseline telemetry.
        Never routes to an exchange — this is paper attribution only.

        The ``market_id`` MUST match the settlement key
        ``f"{venue}-{tf}-{window_ts}"`` used by ``_settle_window`` so the fill is
        actually resolved against the real window outcome.
        """
        from types import SimpleNamespace

        market_id = f"{venue}-{tf}-{ctx.window_ts}"
        dec = SimpleNamespace(
            mode="SHADOW",
            approved=True,
            reason=f"{strategy_id} shadow edge",
            side=side,
            entry_price=float(price),
            contracts=1,
            cost_dollars=float(price),
            net_edge=float(getattr(decision, "calibrated_edge", 0.0)),
        )
        self._shadow_brain.record_decision(
            market_id, venue, {}, dec, float(model_prob),
            strategy_id=strategy_id,
            calibrated_prob=float(decision.calibrated_prob),
            book_mid=float(decision.book_mid),
        )

    def _shadow_record_calibrated(
        self, ctx: MarketContext, venue: str, tf: int, strategy_id: str, raw_prob: float
    ) -> None:
        """Record a shadow fill when ``raw_prob`` clears the calibrated edge (up side)."""
        asset = self._asset_for_venue(venue)
        edge_cfg = self.settings.asset_edge(asset)
        cal_cfg = self.settings.calibration
        decision = evaluate_calibrated_edge(
            raw_prob, ctx.best_bid, ctx.best_ask,
            venue=("polymarket" if venue == "polymarket" else "kalshi"),
            w_base=cal_cfg.w_base, tail_book_weight=cal_cfg.tail_book_weight,
            longshot_floor=edge_cfg.longshot_floor, max_entry_price=edge_cfg.max_entry_price,
            max_spread=edge_cfg.max_spread,
            min_calibrated_edge=edge_cfg.min_calibrated_edge,
            min_logit_edge=edge_cfg.min_logit_edge,
            max_kelly_cap=self.settings.trading.quarter_kelly_cap_pct / 100.0,
            tail_calibrated=cal_cfg.tail_calibrator_enabled,
        )
        if not decision.should_trade:
            return
        dedup = f"{strategy_id}:{ctx.window_ts}:up"
        if dedup in self._shadow_logged:
            return
        self._shadow_logged.add(dedup)
        self._shadow_record_fill(ctx, venue, tf, strategy_id, "up", ctx.best_ask, raw_prob, decision)

    def _shadow_record_cross_venue(self, ctx: MarketContext, tf: int) -> None:
        """Record a shadow cross-venue fill when Polymarket vs Kalshi diverges."""
        poly = self.state.polymarket_markets.get("15m") or {}
        poly_prob = poly.get("prob_up")
        if poly_prob is None:
            poly_prob = poly.get("up")
        if poly_prob is None:
            return
        signal = cross_venue_signal(ctx.contract_price, float(poly_prob))
        if signal.side is None:
            return
        side = "up" if signal.side == "yes" else "down"
        dedup = f"cross_venue:{ctx.window_ts}:{side}"
        if dedup in self._shadow_logged:
            return
        self._shadow_logged.add(dedup)
        price = ctx.best_ask if side == "up" else (1.0 - ctx.best_bid)
        model_prob = ctx.prob_estimate if side == "up" else (1.0 - ctx.prob_estimate)
        decision = self._calibrated_edge_for_side(ctx, "kalshi", side)
        self._shadow_record_fill(ctx, "kalshi", tf, "cross_venue", side, price, model_prob, decision)

    def _crowd_consensus_prob(self, ctx: MarketContext) -> float:
        """Crowd-follow raw probability: swarm consensus, else the ensemble."""
        swarm = self.state.swarm.get(ctx.venue) or {}
        consensus = swarm.get("consensus_prob")
        if consensus is None:
            return ctx.prob_estimate
        return float(consensus)

    def _shadow_evaluate_resurrected(self, ctx: MarketContext, venue: str, tf: int) -> None:
        """Record hypothetical fills for shadow-mode resurrected strategies.

        These strategies (cross_venue, option_iv, crowd_follow, post_only_maker)
        are NOT in ``self.strategies``, so they never route live; they accumulate
        paper PnL + Brier telemetry in the ShadowLedger under their own
        ``strategy_id`` until manually promoted to ``live`` in ``strategy_guards``.
        """
        guards = self.settings.strategy_guards
        if venue == "kalshi" and guards.cross_venue == "shadow":
            self._shadow_record_cross_venue(ctx, tf)
        sources: list[tuple[str, str, float]] = [
            ("option_iv", guards.option_iv, ctx.option_implied_prob),
            ("crowd_follow", guards.crowd_follow, self._crowd_consensus_prob(ctx)),
            ("post_only_maker", guards.post_only_maker, ctx.prob_estimate),
        ]
        for strategy_id, mode, raw_prob in sources:
            if mode == "shadow":
                self._shadow_record_calibrated(ctx, venue, tf, strategy_id, raw_prob)

    def _enforce_strategy_health_guards(self) -> None:
        """Auto-demote a live strategy whose rolling Brier/drawdown has broken.

        Checks every ``live`` strategy in ``strategy_guards`` against the rolling
        50-window Brier-vs-book baseline and the cumulative-R drawdown. A tripped
        strategy is demoted to shadow for the session (WARNING logged) WITHOUT
        stopping the rest of the Shark bot; it re-arms only on restart.
        """
        guards = self.settings.strategy_guards
        for sid in ("shark_core", "cross_venue", "option_iv", "crowd_follow", "post_only_maker"):
            mode = getattr(guards, sid, "shadow")
            if mode != "live" or sid in self._health_demoted:
                continue
            healthy, reason = self._shadow_ledger.check_strategy_health(
                sid,
                min_resolved_windows=guards.min_resolved_windows,
                max_drawdown_r=guards.max_drawdown_r,
                max_brier_vs_book_delta=guards.max_brier_vs_book_delta,
            )
            if not healthy:
                self._health_demoted.add(sid)
                logger.warning("strategy health guard demoted %s -> shadow: %s", sid, reason)

    def _realized_vol_per_sec(self, ctx: MarketContext) -> float:
        """Annualized realized vol -> per-second, for the time-decay gate's zScore."""
        rv = float(getattr(ctx, "realized_vol", 0.0) or 0.0)
        if rv <= 0:
            return 0.0
        return rv / (indicators.SECONDS_PER_YEAR ** 0.5)

    def _apply_critic_gate(
        self, decisions: list[Any], ctx: MarketContext, tf: int, venue: str
    ) -> list[Any]:
        """Six-point pre-trade ``SignalCriticGate`` for the 15m lane.

        Runs the SAME structural laws as the 1h sniper (spread, sweet-spot band,
        vol-adjusted strike distance, 1m/5m/OFI alignment, brain bucket, per-window
        cadence + consecutive-loss circuit breaker) over every surviving BUY.
        SELLs are never gated — you can always flatten a position.

        Fail-open by design: a missing order book / strike / volatility estimate
        awards the law's points instead of blocking, but any measurable structural
        violation hard-vetoes. The certified score is stashed on
        ``self._last_critic`` for the Admin DM alert.
        """
        if self._critic is None or not decisions:
            return decisions
        window_key = f"{venue}-{int(getattr(ctx, 'window_ts', 0) or 0)}"
        asset = self._asset_for_venue(venue)
        sigma_1m = self._realized_vol_per_sec(ctx) * 60.0
        kept: list[Any] = []
        for d in decisions:
            if d.action != "buy":
                kept.append(d)
                continue
            try:
                verdict = self._critic.critique(
                    ticker=self._kalshi_ticker(venue),
                    side=d.side,
                    side_ask=float(d.price),
                    side_bid=getattr(d, "best_bid", None),
                    spot=ctx.current_spot,
                    # 15m BTC/ETH/SOL contracts are threshold markets whose strike
                    # is not carried on the decision; ``None`` fails open on law 3.
                    strike=getattr(d, "strike", None),
                    sigma_1m=sigma_1m if sigma_1m > 0 else None,
                    t_rem=float(getattr(ctx, "time_remaining", 0.0) or 0.0),
                    p_side=float(d.prob_estimate),
                    net_edge=float(d.prob_estimate) - float(d.price),
                    trend_1m=float(getattr(ctx, "window_delta_pct", 0.0) or 0.0),
                    trend_5m=float(getattr(ctx, "micro_acceleration", 0.0) or 0.0),
                    ofi=float(getattr(ctx, "book_imbalance", 0.0) or 0.0),
                    window_key=window_key,
                    asset=asset,
                )
            except Exception as exc:  # noqa: BLE001 - a critic bug must never block trading
                logger.warning("critic error (%s %s): %s", venue, d.side, exc)
                kept.append(d)
                continue
            self._last_critic = verdict
            if not verdict.allow:
                logger.info(
                    "critic veto (%s %s): %s — %s",
                    venue, d.side, verdict.veto or "STRUCTURE", verdict.reason,
                )
                continue
            kept.append(d)
        return kept

    async def _grade_buys(
        self, decisions: list[Any], ctx: MarketContext, tf: int, venue: str
    ) -> list[Any]:
        """Run the LLM gates over surviving BUY entries.

        Each buy that already passed the deterministic gates (PreGraderGate + swarm +
        RiskController) is confirmed by (1) the local Ollama 7B direction gate and
        (2) the remote DeepSeek adversarial grader. Only entries that survive both
        are routed. Sells/exits are never gated (you can always flatten a position).

        The deterministic six-point critic runs FIRST (before the LLM gates and
        before the "no graders configured" early return) so the 15m lane is always
        structurally filtered even when the LLM gates are disabled in fast mode.
        """
        decisions = self._apply_critic_gate(decisions, ctx, tf, venue)
        if not decisions:
            return decisions
        if self._grader is None and self._ollama is None:
            return decisions
        # Fast mode: LLM veto gates disabled -> the deterministic gates decide alone.
        if not getattr(self.settings.trading, "llm_gates", True):
            return decisions
        swarm = self.state.swarm.get(venue) or {}
        consensus = float(swarm.get("consensus_prob", 0.5) or 0.5)
        elapsed = max(0.0, tf - ctx.time_remaining)
        sigma_remaining = self._realized_vol_per_sec(ctx) * (max(0.0, tf - elapsed) ** 0.5)
        if sigma_remaining > 0:
            z_score = abs(ctx.current_spot - ctx.window_open_price) / (
                ctx.current_spot * sigma_remaining
            )
        else:
            z_score = 0.0

        # One Ollama prompt per window (same signal state + tape for every buy).
        ollama_input: str | None = None
        if self._ollama is not None:
            signal_state = compute_signal_state(ctx.prob_estimate, ctx.window_delta_pct)
            tape_note = (
                f"BTC {ctx.window_delta_pct:+.2f}% since open, {int(elapsed)}s in, "
                f"model P(up) {ctx.prob_estimate:.0%}"
            )
            ollama_input = self._ollama.build_input(signal_state, tape_note)

        kept: list[Any] = []
        for d in decisions:
            if d.action != "buy":
                kept.append(d)
                continue
            # 1. Local Ollama 7B direction gate (fast, ~400ms). "H" (Hold) and any
            # timeout/error are FAIL-OPEN — they mean "no strong opinion", so the
            # deterministic gates decide. Only a clear Y<->N contradiction vetoes.
            # (Previously "H" vetoed, which held every signal for hours.)
            if self._ollama is not None and ollama_input is not None:
                verdict = await self._ollama.chat(ollama_input)
                want = "Y" if d.side == "up" else "N"
                if verdict in ("Y", "N") and verdict != want:
                    self._ollama.note_veto()
                    logger.info("ollama veto (%s %s): got %s want %s", venue, d.side, verdict, want)
                    continue
            # 2. Remote DeepSeek adversarial grader (slower, 1600ms).
            if self._grader is not None:
                telemetry = self._grader.build_telemetry(
                    elapsed_seconds=elapsed,
                    z_score=z_score,
                    true_prob=d.prob_estimate,
                    market_ask=d.price,
                    ev_edge=d.prob_estimate - d.price,
                    order_book_imbalance=float(getattr(ctx, "book_imbalance", 0.0) or 0.0),
                    swarm_consensus=consensus,
                )
                try:
                    verdict = await self._grader.grade(
                        telemetry, z_score=z_score, swarm_consensus=consensus
                    )
                except Exception as exc:  # noqa: BLE001 - never crash the loop
                    logger.warning("grader error (%s): %s", venue, exc)
                    kept.append(d)  # fail-open on grader error
                    continue
                if verdict.approved:
                    kept.append(d)
                else:
                    logger.info("grader veto (%s %s): %s", venue, d.side, verdict.source)
            else:
                kept.append(d)
        return kept

    def _flip_reversals(self, ctx: MarketContext, venue: str, decisions: list[Any]) -> None:
        """Exit-and-reverse when the ensemble signal flips mid-window.

        Tracks the last signal direction per venue. When it flips (up <-> down) we
        emit a taker decision on the NEW side immediately, so money isn't held on
        the stale side for the rest of the window. The router then buys the new
        side at the market, which (combined with settlement of the old side) nets
        out to a reversal.
        """
        # Two-sided net EV at the EXECUTABLE asks (YES ask / NO ask = 1 - YES bid),
        # never ``prob >= 0.5``: the "signal direction" is the side with positive
        # fee-adjusted EV, so a +EV underdog can flip and a -EV favourite cannot.
        from btc_edge.backtest.fee_models import two_sided_net_ev

        up_ask = ctx.best_ask if ctx.asks else ctx.contract_price
        down_ask = (1.0 - ctx.best_bid) if ctx.bids else (1.0 - ctx.contract_price)
        side, net_ev, price, win_prob = two_sided_net_ev(
            venue, ctx.prob_estimate, up_ask, down_ask
        )
        if net_ev <= 0.0:
            return  # no +EV side: hold the last direction, emit nothing
        direction = side
        prev = self._last_signal_dir.get(venue)
        self._last_signal_dir[venue] = direction
        if prev is None or prev == direction:
            return
        from btc_edge.strategies.base import StrategyDecision

        decisions.append(StrategyDecision(
            strategy="flip_reversal",
            side=direction,
            action="buy",
            price=price,  # the NEW side's own executable ask
            size=5.0,
            order_type="taker",
            reason=f"signal flipped {prev} -> {direction} (net EV {net_ev:+.3f})",
            prob_estimate=win_prob,  # win prob of THIS side (risk gate contract)
            ev_estimate=net_ev,
            rule_snapshot={},
        ))

    def _take_profit(self, ctx: MarketContext, venue: str, tf: int, decisions: list[Any]) -> None:
        """Close a position that is up >= take_profit_pct% and free capital to re-enter.

        Marks each open buy to market (up -> contract_price, down -> 1 - contract_price);
        once the gain vs entry exceeds the threshold we emit a sell-to-close and drop
        the position so the strategies can re-enter if there is still edge.
        """
        threshold = 1.0 + self.settings.trading.take_profit_pct / 100.0
        mark_up = ctx.contract_price
        for pos in list(self._open):
            if pos.get("venue") != venue or pos.get("tf") != tf:
                continue
            if pos.get("action") != "buy" or pos.get("price", 0.0) <= 0:
                continue
            mark = mark_up if pos["side"] == "up" else (1.0 - mark_up)
            if mark / pos["price"] < threshold:
                continue
            from btc_edge.strategies.base import StrategyDecision

            decisions.append(StrategyDecision(
                strategy="take_profit",
                side=pos["side"],
                action="sell",
                price=mark,
                size=pos["size"],
                order_type="taker",
                reason=f"take profit {round((mark / pos['price'] - 1.0) * 100.0)}%",
                prob_estimate=ctx.prob_estimate,
                ev_estimate=0.0,
                rule_snapshot={},
                entry_price=pos["price"],
                entry_fee=float(pos.get("fee", 0.0) or 0.0),
            ))
            self._open.remove(pos)

    def _manage_positions(self, ctx: MarketContext, venue: str, tf: int, decisions: list[Any]) -> None:
        """Two-tiered exit engine (Phase 3): asymmetric take-profit + trailing ratchet
        and a microstructure-aware hard floor with a liquidity-vacuum guard.

        Replaces the flat +12c scalp, the slow spot-confirmed -11c stop, and the 3c
        hopeless salvage so winners run to +26c/88c (or lock a trailing +8c..+12c) while
        crashes are cut at a 16c bid / -24c loss WITHOUT waiting for spot confirmation
        (guarded only against empty-book quote vacuums).
        """
        from btc_edge.strategies.base import StrategyDecision

        now = time.time()
        spot = ctx.current_spot
        strike = ctx.window_open_price
        # YES-leg book. The position may be on YES ("up") or NO ("down"), so resolve
        # the held contract's own bid/ask: NO bid = 1 - YES ask, NO ask = 1 - YES bid.
        yes_bid = max(0.01, min(0.99, ctx.best_bid))
        yes_ask = max(0.01, min(0.99, ctx.best_ask))
        for pos in list(self._open):
            if pos.get("venue") != venue or pos.get("tf") != tf:
                continue
            if pos.get("action") != "buy" or pos.get("price", 0.0) <= 0:
                continue
            side = pos.get("side", "up")
            if side == "up":
                current_bid = yes_bid
                current_ask = yes_ask
            else:
                current_bid = 1.0 - yes_ask
                current_ask = 1.0 - yes_bid
            # Spot-confirmation only gates the -11c tight stop (never the hard floor).
            spot_confirmed_against = False
            if spot is not None and strike is not None and strike > 0:
                spot_confirmed_against = (spot < strike) if side == "up" else (spot > strike)

            entry = float(pos.get("price", 0.0))

            # --- Cashout engine: tiered free-roll / hard-TP / trailing-stop. ---
            # Runs FIRST so a 2.2x free-roll locks principal before the legacy
            # 26c/88c scalps, and the anti-ghost trailing stop fires on live bid
            # (never mid/last). Whale 100% dump overrides still take priority
            # upstream in the Discord/Telegram path.
            from btc_edge.execution.cashout_engine import evaluate_cashout

            cashout = evaluate_cashout(
                entry_price=entry,
                entry_fee=float(pos.get("fee", 0.0) or 0.0),
                contracts=int(round(pos.get("size", 1.0))),
                best_bid=current_bid,
                best_ask=current_ask,
                time_remaining=ctx.time_remaining,
                high_water_bid=pos.get("cashout_high_water_bid"),
                free_rolled=bool(pos.get("free_rolled")),
                below_stop_ticks=int(pos.get("cashout_below_ticks", 0)),
            )
            pos["cashout_high_water_bid"] = cashout.high_water_bid
            pos["free_rolled"] = cashout.free_rolled
            pos["cashout_below_ticks"] = cashout.below_stop_ticks
            if cashout.action in ("hard_tp", "trailing_stop", "free_roll"):
                sell_n = cashout.sell_contracts
                decisions.append(StrategyDecision(
                    strategy="position_manager",
                    side=side,
                    action="sell",
                    price=cashout.sell_price,
                    size=float(sell_n),
                    order_type="taker",
                    reason=cashout.reason,
                    prob_estimate=ctx.prob_estimate,
                    ev_estimate=0.0,
                    rule_snapshot={},
                    entry_price=entry,
                    entry_fee=float(pos.get("fee", 0.0) or 0.0),
                ))
                if cashout.action == "free_roll":
                    # Partial: reduce size, keep the risk-free runner in _open.
                    remaining = float(pos.get("size", 0.0)) - float(sell_n)
                    pos["size"] = max(0.0, remaining)
                    logger.info(
                        "cashout free-roll %s %s: sold %d, %.2f left",
                        venue, side, sell_n, pos["size"],
                    )
                    continue
                # Full flatten: drop the position like the legacy exits.
                pos["exit_in_flight_ts"] = now
                self._open.remove(pos)
                logger.info("cashout %s %s %s: %s", venue, side, cashout.action, cashout.reason)
                continue

            reason, peak_bid, breach_start_ts = evaluate_exit_gate(
                entry_price=entry,
                current_bid=current_bid,
                current_ask=current_ask,
                spot_confirmed_against=spot_confirmed_against,
                time_remaining=ctx.time_remaining,
                now_ts=now,
                peak_bid=pos.get("peak_bid"),
                breach_start_ts=pos.get("breach_start_ts"),
                exit_in_flight_ts=pos.get("exit_in_flight_ts"),
            )
            # Persist the updated state (peak/breach) even when we hold, so the
            # trailing ratchet and the persistence timer survive across ticks.
            pos["peak_bid"] = peak_bid
            pos["breach_start_ts"] = breach_start_ts
            if reason is None:
                continue

            unrealized = (current_bid - entry) * pos.get("size", 0.0)
            exit_type = "SCALP_WIN" if reason.startswith("tp_") else "STOP_LOSS"
            self.state.last_settled_bet = {
                "id": f"{venue}-{side}-{int(time.time())}",
                "t": time.time(),
                "venue": venue,
                "dir": side,
                "cents": round(entry * 100),
                "size": pos.get("size", 0.0),
                "won": unrealized > 0,
                "pnlUsd": unrealized,
                "strategy": pos.get("strategy", ""),
                "dollarCost": round(entry * pos.get("size", 0.0), 2),
                "exitType": exit_type,
            }
            decisions.append(StrategyDecision(
                strategy="position_manager",
                side=side,
                action="sell",
                price=current_bid,
                size=pos["size"],
                order_type="taker",
                reason=reason,
                prob_estimate=ctx.prob_estimate,
                ev_estimate=0.0,
                rule_snapshot={},
                entry_price=pos["price"],
                entry_fee=float(pos.get("fee", 0.0) or 0.0),
            ))
            # Mark the exit as in-flight and drop the position so a rapid next tick
            # cannot emit a second sell for the same contract.
            pos["exit_in_flight_ts"] = now
            self._open.remove(pos)
            logger.info("position manager %s %s: %s", venue, side, reason)

    def _compute_master_bias(self) -> str:
        """Single cross-venue directional thesis from the synthetic BRTI lead.

        The Kalshi synthetic BRTI leads Polymarket's Chainlink by ~1s, so a spread
        of >$1.5 in either direction is a real momentum signal. Returns UP / DOWN /
        NEUTRAL so both venues stop hedging against each other.
        """
        kalshi = self.state.spot_prices.get("kalshi")
        poly = self.state.spot_prices.get("polymarket")
        if kalshi is None or poly is None:
            return "NEUTRAL"
        spread = kalshi - poly
        if spread > 1.5:
            return "UP"
        if spread < -1.5:
            return "DOWN"
        return "NEUTRAL"

    def _maybe_disarm_gusto(self) -> None:
        """Auto-disarm "gusto" recovery mode after its timeout so it can't leak.

        The keyword only arms it; a timer always closes the window so an operator
        can't forget it on and drain the wallet unattended.
        """
        if not self.state.gusto_mode:
            return
        timeout = self.settings.gusto_mode_timeout_seconds
        if timeout > 0 and time.time() - self.state.gusto_armed_at >= timeout:
            self.state.gusto_mode = False
            logger.info("gusto mode auto-disarmed after %ds timeout", timeout)

    def set_aggressiveness(self, name: str) -> str:
        """Switch the trading aggressiveness preset at runtime (dashboard-pickable).

        Updates the risk gate's longshot floor + net-edge threshold AND mirrors them
        into ``settings.trading`` so the router's sizing floor stays in sync. Returns
        the preset that is now active (the old name if the new one was unknown).
        """
        from btc_edge.execution.risk_gate import TRADING_PRESETS

        if name not in TRADING_PRESETS:
            return self.settings.trading.aggressiveness
        self._risk_gate.apply_preset(name)
        self.settings.trading.aggressiveness = name
        self.settings.trading.min_contract_price = self._risk_gate.min_contract_price
        self.settings.trading.min_net_edge = self._risk_gate.min_net_edge
        logger.info("aggressiveness -> %s (floor %.2f, edge %.1f%%)",
                    name, self._risk_gate.min_contract_price, self._risk_gate.min_net_edge * 100)
        return name

    def _ops_beat(self, name: str, progress: int | None = None) -> None:
        """Send a Command Deck heartbeat (never raises, never blocks)."""
        with contextlib.suppress(Exception):
            from btc_edge.web.app import get_ops_monitor  # lazy: avoid heavy import at module load
            get_ops_monitor().beat(name, {"progress": progress} if progress is not None else None)

    async def tick(self) -> None:
        if self.state.btc_price is None:
            return
        now = time.time()
        self._ops_tick_count += 1
        self._ops_beat("kalshi-exec", self._ops_tick_count)
        self._ops_beat("polymarket-exec", self._ops_tick_count)
        # Re-read the persisted kill switch from disk EVERY tick so an out-of-band
        # arm (Telegram bot, cron, manual file edit) halts new entries immediately,
        # independent of the in-memory state that's only synced at startup.
        self.state.kill_switch = self._killswitch.is_armed()
        self._maybe_disarm_gusto()
        self._sync_window(now)
        # Clear stale resting orders for any venue that just rolled over.
        await self._cancel_stale_orders()
        self._master_bias = self._compute_master_bias()
        all_decisions: list[Any] = []
        last_ctx: MarketContext | None = None
        self._current_skip_reason = None
        for tf, venue, label in TRADING_WINDOWS:
            ctx = await self._build_context(tf, venue, label)
            if ctx is None:
                continue
            last_ctx = ctx
            # Expose our model's own up-probability per venue (the "ahead" reading).
            self.state.model_prob[venue] = ctx.prob_estimate
            # Isolated King-Strike sleeve (Sleeve B): event-driven longshot/reversal
            # detector. Shadow-only by default; never touches Sleeve A's ensemble.
            if venue == "kalshi":
                self._king_strike_tick(ctx)
            # 15m autonomous session narrator (WINDOW START + SCANNER UPDATE).
            if self._is_kalshi_venue(venue):
                ticker = self._kalshi_ticker(venue)
                self._maybe_narrate_window(ctx, venue, tf, ticker, now)
            # Throttled diagnostic: log model prob vs book + edge side-by-side so a
            # scale mismatch (0-1 vs 0-100) or a None/0 book is visible in the logs.
            # Throttle is per-venue so BOTH kalshi and polymarket show up.
            if venue == "polymarket" and not polymarket_entries_enabled():
                # No Polymarket CLOB book is wired (book_quote is Kalshi-only), so a
                # diag line here is always ``REJECT:stale_or_missing_orderbook``
                # (5,137/day). One status line per hour instead.
                if time.time() - self._last_edge_diag_ts.get(venue, 0.0) > 3600.0:
                    self._last_edge_diag_ts[venue] = time.time()
                    logger.info("edge-diag polymarket: entries disabled (no CLOB book wired; "
                                "set POLYMARKET_ENTRIES_ENABLED=1 once one is) - shadow data only")
            elif time.time() - self._last_edge_diag_ts.get(venue, 0.0) > 15.0:
                self._last_edge_diag_ts[venue] = time.time()
                # BOTH sides: an up-only sample can never show a tradeable DOWN
                # (NO) edge, which made the funnel look dead. ``ticks`` is the
                # calibrated-gate CONFIRMATION streak for that side (not a feed
                # counter); ``filter_drops`` are this venue's pre-edge
                # ``_filter_entries`` drops since the previous diag line.
                drops = self._filter_drops.take_recent(venue)
                for _side in ("up", "down"):
                    diag = self._calibrated_edge_for_side(ctx, venue, _side)
                    logger.info(
                        "edge-diag %s side=%s: raw=%.4f cal=%.4f bid=%.4f ask=%.4f raw_edge=%+.4f "
                        "cal_edge=%+.4f logit_edge=%+.4f ev=%+.4f kelly=%.4f confirm_ticks=%d "
                        "filter_drops=%s %s",
                        venue, _side, ctx.prob_estimate, diag.calibrated_prob, ctx.best_bid,
                        ctx.best_ask, diag.raw_edge, diag.calibrated_edge, diag.logit_edge,
                        diag.fee_adjusted_ev, diag.kelly_fraction,
                        self._confirmation.count(
                            f"{venue}:{self._asset_for_venue(venue)}:{ctx.window_ts}:{_side}"
                        ),
                        drops,
                        "OK" if diag.should_trade else f"REJECT:{diag.reject_reason}",
                    )
                self._filter_drops.maybe_flush()
            decisions: list[Any] = []
            for strat in self.strategies:
                # Polymarket discipline: drop passive/reckless entries (market_maker,
                # scalps, crowd/iv) and keep only the directional MOMENTUM_BREAK
                # trigger + flip_reversal, matching Kalshi's disciplined behavior.
                if venue == "polymarket" and strat.name in _POLYMARKET_DISABLED:
                    continue
                # Auto-kill: a strategy whose trailing win rate fell below the floor
                # is disabled for the session (dead strategies stop bleeding).
                if self._strategy_is_disabled(strat.name):
                    continue
                try:
                    decisions.extend(strat.evaluate(ctx))
                except Exception as exc:  # noqa: BLE001
                    logger.debug("%s evaluate error: %s", strat.name, exc)
            # Shadow-only resurrected strategies (cross_venue / option_iv /
            # crowd_follow / post_only_maker): record hypothetical fills under their
            # own strategy_id. Never routed live.
            self._shadow_evaluate_resurrected(ctx, venue, tf)
            self._take_profit(ctx, venue, tf, decisions)
            self._manage_positions(ctx, venue, tf, decisions)
            self._flip_reversals(ctx, venue, decisions)
            decisions = self._drop_unbookable_polymarket_entries(decisions, ctx, venue)
            decisions = self._filter_entries(decisions, ctx, tf)
            # Calibrated-edge gate (logit shrinkage + anti-longshot/spread/price
            # guards + fee-adjusted EV + consecutive-tick confirmation + spot
            # momentum). Replaces the naive ``model_prob - ask`` decisioning.
            decisions = self._apply_calibrated_edge_gate(decisions, ctx, venue, tf)
            # LLM gates (local Ollama 7B direction gate + remote DeepSeek adversarial
            # grader): veto buy entries that don't clear both. Runs for kalshi AND
            # polymarket.
            decisions = await self._grade_buys(decisions, ctx, tf, venue)
            # Hard per-window state lock: if this 15m window was declared a full
            # sit-out (⚠️ ROUND SKIPPED), block any later entry so the bot can't
            # contradict itself by firing a trade 1 minute after sitting out.
            if venue == "kalshi":
                window_ts = (int(time.time()) // tf) * tf
                if window_ts in self._locked_skip_rounds:
                    decisions = []
            if decisions and not self.state.kill_switch:
                await self._route_decisions(decisions, tf, venue, label)
            all_decisions.extend(decisions)

        if last_ctx is not None:
            self._update_state(last_ctx, all_decisions)

        # Advance post-fill markouts (1s/5s/30s) for any in-flight maker fills.
        if last_ctx is not None:
            self._sample_calibration_mid(last_ctx)

        # Emit ONE "ROUND SKIPPED" warning if this 15m window produced candidate buys
        # that were all filtered out (volatility / wide spread / late-window). Dedup
        # keyed on window_ts so it won't re-spam during the same window.
        if self._current_skip_reason is not None:
            self.state.round_skipped = True
            kal = self.state.kalshi_market or {}
            ticker = kal.get("ticker") or "KXBTC15M"
            window_ts = (int(now) // 900) * 900
            self._maybe_notify_round_skip("kalshi", ticker, window_ts)
        else:
            self.state.round_skipped = False

        # The kill switch is USER-ONLY: nothing in the engine may auto-halt. The
        # daily-loss circuit breaker is intentionally disabled so the bot never
        # stops itself — halting is always a deliberate dashboard action.
        self.safety.state.kill_switch = self.state.kill_switch

    def _append_trade_log(self, record: dict[str, Any]) -> None:
        """Append one signal/settlement record to ``data/trades.jsonl`` (best-effort).

        This is the permanent "brain" ledger of every bet the bot makes and its
        outcome, independent of the in-memory loops, so the learning process can
        be audited and replayed.
        """
        import json
        from pathlib import Path

        try:
            path = Path("data/trades.jsonl")
            path.parent.mkdir(parents=True, exist_ok=True)
            with path.open("a", encoding="utf-8") as fh:
                fh.write(json.dumps(record, default=str) + "\n")
        except Exception as exc:  # noqa: BLE001 - logging must never crash the loop
            logger.warning("trade log append failed: %s", exc)

    async def _maybe_tick_hourly_sniper(self, now: float) -> None:
        """Run the 1-hour high-conviction sniper every ~15s, alongside the 15m engine.

        Feeds the sniper the live BTC spot, the rolling price history (for 60m
        realized-vol / hour-open anchor), and the 15m model's own up-probability
        and edge so the 15m-opposition guard and Tier-3 unanimity checks are real.
        """
        if now - self._last_hourly_eval_ts < 15.0:
            return
        self._last_hourly_eval_ts = now
        spot = self.state.btc_price
        if spot is None:
            return
        p_15m = self.state.model_prob.get("kalshi")
        if p_15m is None:
            p_15m = 0.5
        contract_price = float((self.state.kalshi_market or {}).get("prob_up") or 0.5)
        edge_15m = p_15m - contract_price
        # Publish REAL live equity to the 1H engine so its 40% ceiling is a real
        # percentage of the account instead of a static dollar figure. Without
        # this the engine's $3.50/$12.00 static caps can exceed the entire
        # balance on a small account — the exact failure that wagered ~90%.
        # A failed read clears the snapshot, which makes sizing fail closed.
        try:
            _bal = await self.kalshi_client.get_balance()
            if isinstance(_bal, dict):
                _cash = float(_bal.get("balance") or 0.0) / 100.0
                _open = float(_bal.get("portfolio_value") or 0.0) / 100.0
                self.hourly_sniper.set_equity_dollars(_cash + _open)
            else:
                self.hourly_sniper.set_equity_dollars(0.0)
        except Exception as exc:  # noqa: BLE001 - never crash the loop on a read
            logger.warning("1H equity refresh failed (sizing fails closed): %s", exc)
            self.hourly_sniper.set_equity_dollars(0.0)
        try:
            await self.hourly_sniper.tick_live(
                spot=spot,
                price_history=list(self.state.price_history),
                p_15m=p_15m,
                edge_15m=edge_15m,
            )
        except Exception as exc:  # noqa: BLE001 - the sniper must never crash the loop
            logger.warning("1H sniper tick error: %s", exc)

    async def run(self, interval: float = 2.0) -> None:
        while True:
            try:
                await self.tick()
                await self._maybe_tick_hourly_sniper(time.time())
                self._maybe_notify_last_minute(time.time())
                # THE one summary the feed allows: fires once per clock hour (:00).
                self._maybe_send_hourly_digest(time.time())
                # 24h digest is verbose-mode only now (superseded by the hourly recap).
                self._maybe_send_daily_digest(time.time())
            except Exception as exc:  # noqa: BLE001 - the loop must never die
                logger.warning("Trading loop error: %s", exc)
            await asyncio.sleep(interval)

    def _maybe_notify_last_minute(self, now: float) -> None:
        """``⏰ 1 min left`` — ROUTINE CHATTER, verbose broadcast only.

        TELEGRAM SPAM PURGE: this fired once per 15m window for every open
        position and is not a fill, a whale call or the hourly recap, so it is
        written to the local Python log only unless ``TELEGRAM_VERBOSE_BROADCAST``
        is explicitly enabled. The position/PnL numbers still reach the operator
        through the per-position settlement alert and the hourly recap.
        """
        if not self._alerter.enabled:
            return
        tf = TRADING_WINDOWS[0][0]  # 900
        window_end = (int(now) // tf + 1) * tf
        remaining = window_end - now
        if remaining <= 0 or remaining > 60:
            return
        # Only bother the operator when there's a real position on the line.
        if not self._open:
            return
        window_start = (int(now) // tf) * tf
        key = (window_start, "closing_in")
        if key in self._notified_last_minute:
            return
        self._notified_last_minute.add(key)

        parts = []
        for pos in self._open:
            venue = pos.get("venue", "kalshi")
            vlabel = self._venue_label(venue)
            side = str(pos.get("side", "up")).upper()
            size = float(pos.get("size", 0.0))
            entry = float(pos.get("price", 0.5))
            pct = int(round(entry * 100))
            model_up = self.state.model_prob.get(venue)
            if model_up is not None:
                win_prob = model_up if side == "UP" else (1.0 - model_up)
                win_pct = int(round(win_prob * 100))
                outlook = "win" if win_prob >= 0.5 else "loss"
                parts.append(f"{vlabel} {side} {size:.1f}x @ {pct}¢ → {win_pct}% {outlook}")
            else:
                parts.append(f"{vlabel} {side} {size:.1f}x @ {pct}¢")
        text = "⏰ 1 min left: " + " · ".join(parts) + ". 🤞"
        logger.info("1-min-left (telegram suppressed): %s", " | ".join(parts))
        self._verbose_send(text, ttl_seconds=300.0)

    def _hourly_training_summary(self) -> str:
        """One-line 1H [TRAINING] performance read-out for the daily digest.

        Reads the live ``HourlySniperEngine`` session counters when the lane is
        attached. A missing lane (or a disabled ``settings.hourly`` block) yields
        ``"not armed"`` rather than raising — the digest must never fail to send.
        """
        engine = getattr(self, "hourly_sniper", None)
        if engine is None:
            return "1h [TRAINING]: not armed"
        wins = int(getattr(engine, "session_wins", 0) or 0)
        losses = int(getattr(engine, "session_losses", 0) or 0)
        pnl = float(getattr(engine, "session_pnl", 0.0) or 0.0)
        try:
            from btc_edge.execution.hourly_sniper_engine import (
                hourly_training_dry_run,
                hourly_training_stake_cap,
            )

            mode = "DRY-RUN" if hourly_training_dry_run() else "MICRO-LIVE"
            cap = hourly_training_stake_cap()
        except Exception:  # noqa: BLE001 - cosmetic only
            mode, cap = "MICRO-LIVE", 0.50
        return (
            f"1h [TRAINING]: {wins}W/{losses}L ({pnl:+.2f}) | "
            f"cap ${cap:.2f}/order | mode {mode}"
        )

    def _strategy_learning_brief(self) -> str:
        """Compact strategy learning brief: which engine is actually earning.

        Built from the live per-engine W/L ledgers so the operator gets ONE
        actionable sentence instead of the retired mid-day chatter. Returns an
        empty string when no engine has graded a window yet.
        """
        graded: list[tuple[str, int, int]] = []
        for eng in ("BTC", "ETH", "SOL"):
            ld = self._engine_ledgers.get(eng, {"wins": 0, "losses": 0}) or {}
            w = int(ld.get("wins", 0) or 0)
            l = int(ld.get("losses", 0) or 0)
            if w + l > 0:
                graded.append((eng, w, l))
        if not graded:
            return ""

        def _wr(item: tuple[str, int, int]) -> float:
            w, l = item[1], item[2]
            return (w / (w + l) * 100.0) if (w + l) else 0.0

        best = max(graded, key=_wr)
        worst = min(graded, key=_wr)
        if best[0] == worst[0]:
            return f"📚 Strategy: {best[0]} {_wr(best):.0f}% win rate so far."
        return (
            f"📚 Strategy: {best[0]} leading at {_wr(best):.0f}% WR; "
            f"{worst[0]} lagging at {_wr(worst):.0f}% WR — weight capital toward "
            f"{best[0]}."
        )

    def _maybe_send_daily_digest(self, now: float) -> None:
        """Send ONE consolidated daily brain digest (once per 24h).

        TELEGRAM SPAM PURGE / CONSOLIDATION: every interim stat broadcast — the
        mid-day ``🤖 AI so far:`` reconciler push, the ``🧠 12h learning brief``
        and the scanner chatter — is silenced and folded into this single message
        so the feed stays readable and Whale Calls stay visible. Components:

        * 15m core model: real W/L, dollar PnL and the per-engine ledgers.
        * AI shadow book: shadow W/L (no real money).
        * 1h [TRAINING] lane: session W/L, PnL, active micro-stake cap + mode.
        * Strategy learning brief: which engine is actually earning.
        """
        # TELEGRAM SPAM PURGE: the 24h digest is superseded by the unified HOURLY
        # recap (``_maybe_send_hourly_digest``), which already carries the real
        # PnL, shadow record and whale-grader totals. It is kept only as a
        # verbose-mode diagnostic so the feed never gets two summary cards.
        if not broadcast_policy.verbose_broadcast_enabled():
            return
        if not self._alerter.enabled:
            return
        if now - self._last_digest_ts < 86400.0:
            return
        self._last_digest_ts = now

        wins = losses = 0
        pnl = 0.0
        for venue in ("kalshi", "polymarket"):
            vs = self.state.venue_stats.get(venue, {}) or {}
            wins += int(vs.get("wins", 0))
            losses += int(vs.get("losses", 0))
            pnl += float(vs.get("pnl_usd", 0.0))
        trades = wins + losses
        if trades == 0:
            core = "15m core: no trades — waiting for the right setup."
        else:
            tone = "Keep it up! 💪" if pnl >= 0 else "Better luck tomorrow. 🙏"
            core = (
                f"15m core: {wins}W/{losses}L ({pnl:+.2f}) — {tone}"
            )
        lines = [
            "🧠 DAILY BRAIN DIGEST",
            core,
            f"🤖 AI Shadow: {self._shadow_wins}W/{self._shadow_losses}L",
            f"Engines: {self._engine_ledger_summary()}",
            self._hourly_training_summary(),
        ]
        brief = self._strategy_learning_brief()
        if brief:
            lines.append(brief)
        text = "\n".join(lines)
        logger.info("daily brain digest dispatched (24h cadence)")
        self._fire_forget(self._alerter.send(text))

    # -- UNIFIED HOURLY RECAP (the ONE summary the feed allows) --------------
    def _hourly_whale_counts(self) -> tuple[int, int]:
        """``(signals_processed, filled)`` from the Whale Call Grader ledger.

        Best-effort: a locked/missing grader DB must never stop the recap, so any
        failure degrades to ``(0, 0)`` and is logged at debug level only.
        """
        try:
            from btc_edge.kings_picks.whale_grader import get_grader_store

            counts = get_grader_store().ledger_counts()
            return int(counts.get("processed", 0)), int(counts.get("filled", 0))
        except Exception as exc:  # noqa: BLE001 - the recap must always send
            logger.debug("hourly recap: whale ledger unavailable (%s)", exc)
            return 0, 0

    def _hourly_digest_text(self, now: float) -> str:
        """Compose the ONE consolidated hourly recap card.

        Components (per the approved template):
        * ``💰 Net PnL (Hour)`` — real money settled inside this clock hour, plus
          the running session total.
        * ``🎯 Shadow Record`` — the AI shadow engine's per-asset W/L for the hour
          and the combined win rate.
        * ``🐋 Whale Watch`` — signals processed vs. calls that actually filled.
        """
        hour_ts = (int(now) // 3600) * 3600
        buckets = self._hourly_rollup.totals(hour_ts)
        hour_pnl = float((buckets.get("ALL") or {}).get("real_pnl", 0.0) or 0.0)
        shadow = {
            asset: {
                "shadow_wins": (buckets.get(asset) or {}).get("shadow_wins", 0),
                "shadow_losses": (buckets.get(asset) or {}).get("shadow_losses", 0),
            }
            for asset in ("BTC", "ETH", "SOL")
        }
        signals, fills = self._hourly_whale_counts()
        extra: list[str] = []
        # The 1H lane's training read-out is genuinely actionable and fits the
        # "one card" budget, so it rides along instead of broadcasting separately.
        with contextlib.suppress(Exception):
            training = self._hourly_training_summary()
            if training and "not armed" not in training:
                extra.append(f"🎓 {training}")
        healthy = bool(getattr(self.state, "btc_price", None)) and not bool(
            getattr(self.state, "kill_switch", False)
        )
        return format_hourly_digest(
            hour_ts=hour_ts,
            hour_pnl=hour_pnl,
            session_pnl=self._total_pnl,
            shadow=shadow,
            whale_signals=signals,
            whale_fills=fills,
            extra_lines=extra,
            healthy=healthy,
        )

    def _maybe_send_hourly_digest(self, now: float) -> None:
        """DISABLED — the hourly recap was removed (operator request).

        It fired every clock hour but re-rendered the same rollup buckets with no
        fresh data, so it read as pure spam in the personal DM. The per-window
        settlement alerts and the Whale Grader OFFICIAL VERDICT cards already carry
        the real P&L / W-L signal, so this recap is now a no-op.
        """
        return

    async def seed_from_history(self) -> None:
        """Best-effort: pre-train both venue ensembles from real resolved markets.

        Called once at startup so neither model starts blank. Kalshi is warm-started
        on real settled windows (BTC move + outcome); Polymarket is warm-started on
        the resolved up/down base rate from the Gamma API.
        """
        from btc_edge.ml.seed_history import (
            seed_ensemble_from_kalshi,
            seed_ensemble_from_polymarket,
        )

        if self.kalshi_client is not None:
            ens = self._ensembles.get((900, "kalshi"))
            if ens is not None:
                await seed_ensemble_from_kalshi(ens, self.kalshi_client, 900)

        ens = self._ensembles.get((900, "polymarket"))
        if ens is not None:
            await seed_ensemble_from_polymarket(
                ens, self.settings.polymarket.gamma_api_url, 900
            )
