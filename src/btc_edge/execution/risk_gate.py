"""Venue risk gate: price cap, fee-adjusted net EV, and fractional-Kelly sizing.

Implements the two quant-execution fixes:

* **Polymarket adverse selection** — hard price ceiling (never buy > 0.72) stops
  the "85-90c lock" trap where one wick wipes out 8 prior wins.
* **Kalshi fee churn** — a fee-adjusted minimum net EV (+4.5%) stops the model from
  firing tiny low-conviction bets that the quadratic taker fee eats alive.

A signal below the minimum bet dollars (or a venue with a $0 balance) flips into
``SHADOW`` mode: it is logged and later graded (Brier) but never routed to the
exchange.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass

logger = logging.getLogger(__name__)

#: Fallback values, used ONLY when ``config.yaml`` is unreadable. The authoritative
#: values live in config.yaml (``trading.min_net_edge``, ``baseline.max_contract_price``).
DEFAULT_MIN_NET_EDGE = 0.045
DEFAULT_MAX_CONTRACT_PRICE = 0.72


def _configured_min_net_edge() -> float:
    """The single configured edge floor (``trading.min_net_edge``), else fallback."""
    try:
        from btc_edge.config import get_settings

        value = float(get_settings().trading.min_net_edge)
        if value < 0.0:
            raise ValueError(value)
        return value
    except Exception as exc:  # noqa: BLE001 - fail closed at the floor
        logger.warning(
            "risk gate: trading.min_net_edge unavailable (%s); using %.4f",
            exc,
            DEFAULT_MIN_NET_EDGE,
        )
        return DEFAULT_MIN_NET_EDGE


def _configured_max_contract_price() -> float:
    """The baseline hard price cap (``baseline.max_contract_price``), else fallback."""
    try:
        from btc_edge.config import get_settings

        value = float(get_settings().baseline.max_contract_price)
        if not 0.0 < value < 1.0:
            raise ValueError(value)
        return value
    except Exception as exc:  # noqa: BLE001 - fail closed at the cap
        logger.warning(
            "risk gate: baseline.max_contract_price unavailable (%s); using %.2f",
            exc,
            DEFAULT_MAX_CONTRACT_PRICE,
        )
        return DEFAULT_MAX_CONTRACT_PRICE


def _calibrate_effective_prob(win_prob: float, side: str) -> float:
    """Apply fill-toxicity discounting only (calibration is applied upstream in the
    trading loop's ``_build_context``), failing safe to raw."""
    del side
    try:
        from btc_edge.autonomous_calibration import get_calibration_engine

        engine = get_calibration_engine()
        return max(0.01, win_prob - engine.maker_toxicity_penalty)
    except Exception:  # noqa: BLE001 - the gate must never crash on calibration
        return win_prob


@dataclass(slots=True)
class RiskDecision:
    approved: bool
    mode: str  # "LIVE" | "SHADOW" | "SHADOW_FILTERED"
    reason: str
    side: str  # "up" | "down"
    entry_price: float
    win_prob: float
    friction: float = 0.0
    net_edge: float = 0.0
    contracts: int = 0
    cost_dollars: float = 0.0


# Operator-pickable aggressiveness presets + the four 🦈 Shark personalities.
# ``min_contract_price`` is the floor below which the bot refuses longshot tickets;
# ``min_net_edge`` is the required fee-adjusted edge before firing. The personalities
# also carry ``kelly_fraction`` (fractional-Kelly) and ``max_bankroll_pct`` (per-trade
# cap) so switching a personality changes sizing, not just the edge floor.
TRADING_PRESETS: dict[str, dict[str, float]] = {
    "conservative": {"min_contract_price": 0.20},
    "moderate": {"min_contract_price": 0.10},
    "aggressive": {"min_contract_price": 0.03, "min_net_edge": 0.015},
    # 🦈 Shark personalities (per-account pirate personas):
    "turtle": {"min_contract_price": 0.20, "min_net_edge": 0.05,
               "kelly_fraction": 0.10, "max_bankroll_pct": 0.02},
    "deckhand": {"min_contract_price": 0.10, "min_net_edge": 0.03,
                 "kelly_fraction": 0.15, "max_bankroll_pct": 0.03},
    "hunter": {"min_contract_price": 0.03, "min_net_edge": 0.015,
               "kelly_fraction": 0.20, "max_bankroll_pct": 0.05},
    "blood": {"min_contract_price": 0.02, "min_net_edge": 0.01,
              "kelly_fraction": 0.25, "max_bankroll_pct": 0.06},
}


class RiskController:
    """Shared risk + tuning engine (applies Kalshi discipline to Polymarket too)."""

    def __init__(
        self,
        max_contract_price: float | None = None,
        polymarket_max_contract_price: float = 0.60,
        min_contract_price: float = 0.20,
        min_net_edge: float | None = None,
        kelly_fraction: float = 0.15,
        max_bankroll_pct: float = 0.03,
        min_bet_dollars: float = 2.00,
        shadow_virtual_bankroll: float = 500.00,
        certainty_all_in_pct: float = 0.50,
        certainty_min_price: float = 0.93,
        certainty_min_win_prob: float = 0.97,
    ) -> None:
        self.max_contract_price = (
            float(max_contract_price)
            if max_contract_price is not None
            else _configured_max_contract_price()
        )  # HARD CAP: never buy above baseline.max_contract_price
        # Polymarket gets a TIGHTER price ceiling than Kalshi: only enter when the
        # contract is genuinely cheap (value), never chase a 70-90c first bid.
        self.polymarket_max_contract_price = polymarket_max_contract_price
        self.min_contract_price = min_contract_price  # avoid lotto-ticket dust
        self.min_net_edge = (
            float(min_net_edge) if min_net_edge is not None else _configured_min_net_edge()
        )  # require +net edge AFTER fee/spread (single config source)
        self.kelly_fraction = kelly_fraction  # conservative fractional Kelly
        self.max_bankroll_pct = max_bankroll_pct  # max 3% of bankroll per 15m tick
        self.min_bet_dollars = min_bet_dollars  # minimum real bet size
        self.shadow_virtual_bankroll = shadow_virtual_bankroll  # virtual $ when balance $0
        # Near-certain all-in: the late-scalp fires at 93-97c in the final seconds
        # with the model >=97% confident. In that narrow case the 0.72 price cap and
        # the 3% Kelly cap are BOTH lifted, and the bot sizes to certainty_all_in_pct
        # of the live balance (default 50%, never 100%).
        self.certainty_all_in_pct = certainty_all_in_pct
        self.certainty_min_price = certainty_min_price
        self.certainty_min_win_prob = certainty_min_win_prob

    def apply_preset(self, name: str) -> None:
        """Switch aggressiveness at runtime (dashboard-pickable).

        Updates ``min_contract_price`` (longshot floor) and ``min_net_edge``
        (required fee-adjusted edge). Unknown names are ignored.
        """
        preset = TRADING_PRESETS.get(name)
        if not preset:
            return
        self.min_contract_price = float(preset["min_contract_price"])
        # The edge floor is the single configured value (trading.min_net_edge)
        # unless a preset explicitly overrides it (aggressive lowers it to 0.015).
        if "min_net_edge" in preset:
            self.min_net_edge = float(preset["min_net_edge"])
        # Shark personalities also carry fractional-Kelly + per-trade bankroll cap.
        if "kelly_fraction" in preset:
            self.kelly_fraction = float(preset["kelly_fraction"])
        if "max_bankroll_pct" in preset:
            self.max_bankroll_pct = float(preset["max_bankroll_pct"])

    def estimate_friction(
        self, venue: str, ask_price: float, bid_price: float, is_maker: bool = False
    ) -> float:
        """Per-contract friction ON TOP of ``ask_price`` (the entry price).

        Kalshi (BTC/ETH/SOL/GLD engines): the exact quadratic taker fee
        ``ceil(0.07 * C * P * (1-P) * 100) / 100`` per contract (P2-1); a post-only
        MAKER order pays $0. NO half-spread is added (P2-2): ``ask_price`` is already
        the price we pay — crossing the spread is in the entry, so adding half of it
        again double-counted it. Polymarket keeps its lighter direct fee plus a
        half-spread proxy for its wider book-sweep slippage on 15m markets.
        """
        from btc_edge.backtest.fee_models import is_kalshi_venue, kalshi_taker_fee_per_contract

        if is_kalshi_venue(venue):
            return 0.0 if is_maker else kalshi_taker_fee_per_contract(ask_price)
        half_spread = max(0.005, (ask_price - bid_price) / 2.0)
        return 0.02 * ask_price * (1.0 - ask_price) + half_spread

    def evaluate_signal(
        self,
        *,
        venue: str,
        model_prob_yes: float,
        yes_ask: float,
        yes_bid: float,
        no_ask: float,
        no_bid: float,
        live_balance: float,
        is_maker: bool = False,
        personality: Any = None,
        forced_side: str | None = None,
    ) -> RiskDecision:
        """Gate a two-sided opportunity on NET EV, never on ``prob >= 0.5``.

        With ``forced_side`` (``up``/``down``) only that side is evaluated — the
        caller's strategy chose it and the gate must never flip it (a +EV underdog
        stays an underdog). Without it, BOTH YES and NO are evaluated and the side
        with the better fee-adjusted net edge is returned (an approved side always
        beats a rejected one).
        """
        kw = dict(
            venue=venue, model_prob_yes=model_prob_yes, yes_ask=yes_ask,
            yes_bid=yes_bid, no_ask=no_ask, no_bid=no_bid,
            live_balance=live_balance, is_maker=is_maker, personality=personality,
        )
        if forced_side is not None:
            return self._evaluate_side(buy_yes=_normalize_side(forced_side) == "up", **kw)
        up = self._evaluate_side(buy_yes=True, **kw)
        down = self._evaluate_side(buy_yes=False, **kw)
        if up.approved != down.approved:
            return up if up.approved else down
        return up if up.net_edge >= down.net_edge else down

    def _evaluate_side(
        self,
        *,
        buy_yes: bool,
        venue: str,
        model_prob_yes: float,
        yes_ask: float,
        yes_bid: float,
        no_ask: float,
        no_bid: float,
        live_balance: float,
        is_maker: bool = False,
        personality: Any = None,
    ) -> RiskDecision:
        """Run every gate for ONE explicit side (no probability-based flip)."""
        win_prob = model_prob_yes if buy_yes else (1.0 - model_prob_yes)
        entry_price = yes_ask if buy_yes else no_ask
        opp_bid = yes_bid if buy_yes else no_bid
        side = "up" if buy_yes else "down"
        # Per-account personality override: a personality's thresholds supersede the
        # shared defaults for THIS evaluation only (never mutates the shared gate).
        min_price, edge_floor, kelly, max_bankroll = (
            self.min_contract_price, self.min_net_edge,
            self.kelly_fraction, self.max_bankroll_pct,
        )
        if personality is not None:
            from btc_edge.kings_picks.shark_personalities import get as _get_personality

            _p = _get_personality(personality)
            min_price, edge_floor = _p.min_contract_price, _p.min_net_edge
            kelly, max_bankroll = _p.kelly_fraction, _p.max_bankroll_pct

        # Winner-only calibration gate (optional, default OFF via
        # ``SHARK_WINNER_ONLY_GATE``): block live routing of asset x price buckets
        # that have >=25 settled samples and non-positive net EV. Fail-open so an
        # unknown/under-sampled bucket can never be blocked by a missing table.
        try:
            from btc_edge.brain.winner_whitelist import winner_only_blocked

            if winner_only_blocked(venue, entry_price):
                return RiskDecision(
                    False, "SHADOW_FILTERED",
                    f"WINNER_ONLY_QUARANTINED ({venue} {entry_price:.2f})",
                    side, entry_price, win_prob,
                )
        except Exception:  # noqa: BLE001 - the gate must never crash a trade path
            pass

        # Near-certain all-in: the late-scalp fires at 93-97c in the final seconds
        # with the model >=97% confident. Uses the RAW probability so calibration
        # cannot break the genuine near-certain bypass.
        certainty = (entry_price >= self.certainty_min_price) and (win_prob >= self.certainty_min_win_prob)

        # Online probability calibration + fill-toxicity discounting ("winner's
        # curse") applied to the net-edge gate only: effective_prob = calibrated_prob
        # - maker_toxicity_penalty. Fails safe to the raw probability if the engine is
        # unavailable, and never unclamps the (already-bounded) edge gate.
        effective_prob = _calibrate_effective_prob(win_prob, side)

        # $0 / below-min balance -> SHADOW (paper) mode.
        is_shadow = live_balance < self.min_bet_dollars
        effective_bankroll = self.shadow_virtual_bankroll if is_shadow else live_balance

        # GATE 1: hard price ceiling & floor. Polymarket uses its own, tighter
        # ceiling so it only enters cheap (value) instead of throwing 70-90c at the
        # first bid; Kalshi keeps the standard 72c cap.
        max_price = self.polymarket_max_contract_price if venue == "polymarket" else self.max_contract_price
        if entry_price > max_price and not certainty:
            return RiskDecision(
                False, "SHADOW_FILTERED",
                f"PRICE_CAP_EXCEEDED ({entry_price:.2f} > {max_price:.2f})",
                side, entry_price, win_prob,
            )
        if entry_price < min_price:
            return RiskDecision(
                False, "SHADOW_FILTERED",
                f"PRICE_FLOOR_BREACHED ({entry_price:.2f} < {self.min_contract_price})",
                side, entry_price, win_prob,
            )

        # GATE 2: fee-adjusted expected value. The certainty all-in (near-certain in
        # the final seconds) only needs a POSITIVE net edge — a 97%-confident 95c
        # entry has a thin (~0.7%) edge but a very high win rate, so the 4.5% churn
        # guard (which protects against low-conviction 70-90c churn) doesn't apply.
        friction = self.estimate_friction(venue, entry_price, opp_bid, is_maker=is_maker)
        effective_cost = entry_price + friction
        net_edge = effective_prob - effective_cost
        min_edge = 0.0 if certainty else edge_floor
        if net_edge < min_edge:
            return RiskDecision(
                False, "SHADOW_FILTERED",
                f"INSUFFICIENT_NET_EDGE ({net_edge * 100:.2f}% < {min_edge * 100:.2f}%)",
                side, entry_price, win_prob, friction, net_edge,
            )

        # GATE 3: fractional Kelly sizing with hard bankroll cap (certainty all-in
        # overrides the cap with a larger, but still bounded, fraction).
        if certainty:
            dollar_allocation = round(effective_bankroll * self.certainty_all_in_pct, 2)
        else:
            raw_kelly = max(0.0, net_edge / (1.0 - effective_cost))
            scaled_kelly_pct = min(raw_kelly * kelly, max_bankroll)
            dollar_allocation = round(effective_bankroll * scaled_kelly_pct, 2)
            # 🐙 Regime down-scale (HIGH_CHOP_WHIPSAW / ELEVATED_VOL), applied AFTER
            # base Kelly sizing and BEFORE the 1-contract floor. Fails safe to 1.0
            # when the regime is missing/stale. A scaled wager below one contract
            # skips the submission cleanly instead of forcing a dust order.
            from btc_edge.squid.regime import regime_multiplier_for

            mult = regime_multiplier_for(personality)
            if mult < 1.0:
                dollar_allocation = round(dollar_allocation * mult, 2)
                if dollar_allocation < entry_price:
                    return RiskDecision(
                        False, "SHADOW_FILTERED",
                        f"REGIME_SCALED_BELOW_MIN_CONTRACT "
                        f"(${dollar_allocation:.2f} < 1 ct @ {entry_price:.2f})",
                        side, entry_price, win_prob, friction, net_edge,
                    )
        # Sizing is AUTHORITATIVE in the router (which clamps to $0.50-$1.15 and lifts
        # to the 1-contract / 5-share minimum). Here we only need a non-zero count so a
        # genuine-edge entry is never blocked by this redundant, over-conservative
        # fractional-Kelly gate — the router re-sizes it correctly downstream.
        contracts = max(1, int(dollar_allocation // entry_price))
        actual_cost = round(contracts * entry_price, 2)
        # 🧪 TEST MODE — clamp every wager to a single contract (a few cents) so the
        # Shark Bot can prove its per-account execution path without risking real size.
        import os as _os

        if _os.getenv("SHARK_TEST_MODE", "").strip().lower() in {"1", "true", "on", "yes"}:
            contracts = 1
            actual_cost = round(entry_price, 2)

        return RiskDecision(
            True, "SHADOW" if is_shadow else "LIVE", "PASSED_ALL_GATES",
            side, entry_price, round(win_prob, 4), round(friction, 4),
            round(net_edge, 4), contracts, actual_cost,
        )

    def evaluate_decision(
        self,
        *,
        venue: str,
        side: str,
        win_prob: float,
        entry_price: float,
        live_balance: float,
        is_maker: bool = False,
        personality: Any = None,
    ) -> RiskDecision:
        """Evaluate a strategy decision directly (side + win-prob + entry price).

        Reconstructs a minimal symmetric 2-cent book from the entry price so the
        fee-adjusted net-edge and price-cap gates apply uniformly to every entry.
        The decision's own ``side`` is evaluated as-is (``forced_side``): the gate
        never flips an underdog to the favourite because ``win_prob < 0.5``.
        """
        side = _normalize_side(side)
        if side == "up":
            yes_ask = entry_price
            yes_bid = max(0.0, entry_price - 0.02)
            no_ask = 1.0 - yes_bid
            no_bid = 1.0 - yes_ask
            model_prob_yes = win_prob
        else:
            no_ask = entry_price
            no_bid = max(0.0, entry_price - 0.02)
            yes_ask = 1.0 - no_bid
            yes_bid = 1.0 - no_ask
            model_prob_yes = 1.0 - win_prob
        return self.evaluate_signal(
            forced_side=side,
            venue=venue,
            model_prob_yes=model_prob_yes,
            yes_ask=yes_ask,
            yes_bid=yes_bid,
            no_ask=no_ask,
            no_bid=no_bid,
            live_balance=live_balance,
            is_maker=is_maker,
            personality=personality,
        )


class PortfolioHeatGate:
    """Cross-timeframe directional exposure cap (15m + 1h in the same direction).

    The 1-hour sniper engine and the 15-minute engine can both be long the SAME
    direction at the same time. This gate ensures their combined notional exposure
    in a single direction never exceeds ``max_directional_exposure``, so a stacked
    conviction bet can never pile the whole bankroll into one side of the market.

    It is a simple side-bucketed ledger: ``register`` adds notional when a position
    opens, ``release`` removes it when it closes/settles, and ``available`` reports
    the remaining headroom before the cap.
    """

    def __init__(self, max_directional_exposure: float = 12.0) -> None:
        if max_directional_exposure <= 0:
            raise ValueError("max_directional_exposure must be positive")
        self.max_directional_exposure = max_directional_exposure
        self._exposure: dict[str, float] = {"up": 0.0, "down": 0.0}

    def register(self, side: str, notional_dollars: float) -> None:
        """Record newly-opened notional exposure on a side (never negative)."""
        s = _normalize_side(side)
        self._exposure[s] += max(0.0, float(notional_dollars))

    def release(self, side: str, notional_dollars: float) -> None:
        """Remove notional from a side once a position closes/settles."""
        s = _normalize_side(side)
        self._exposure[s] = max(0.0, self._exposure[s] - max(0.0, float(notional_dollars)))

    def exposure(self, side: str) -> float:
        return self._exposure[_normalize_side(side)]

    def available(self, side: str) -> float:
        """Remaining headroom (dollars) on a side before the cap is hit."""
        s = _normalize_side(side)
        return max(0.0, self.max_directional_exposure - self._exposure[s])

    def would_breach(self, side: str, notional_dollars: float) -> bool:
        """True if adding ``notional_dollars`` on ``side`` exceeds the cap."""
        s = _normalize_side(side)
        return self._exposure[s] + max(0.0, float(notional_dollars)) > self.max_directional_exposure


def _normalize_side(side: str) -> str:
    """Normalize ``up``/``down``/``yes``/``no`` to a canonical ``up``/``down``."""
    s = str(side).strip().lower()
    if s in ("up", "yes", "long", "above", "greater"):
        return "up"
    if s in ("down", "no", "short", "below", "less"):
        return "down"
    raise ValueError(f"unsupported side {side!r}")

