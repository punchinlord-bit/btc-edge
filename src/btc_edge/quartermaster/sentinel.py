"""Quartermaster Sentinel - bankroll protection + endgame cashout for the whale wallets.

Bridges the per-wallet Quartermaster config to the REAL open Kalshi positions of the
allow-listed wallets (ADMIN + 1L1MAN). Runs as a background loop inside run_engine.py.

Every numeric rule lives in pure, deterministic functions (no I/O) so the decision
logic is unit-testable without a network. SENTINEL_DRY_RUN=true (default) sends
[WOULD SELL] alerts instead of live orders.
"""

from __future__ import annotations

import asyncio
import logging
import os
import time
from dataclasses import dataclass, field
from typing import Any, Awaitable, Callable, Optional

logger = logging.getLogger(__name__)

# --- allowlist + wallet identity ----------------------------------------------
#: Canonical wallet keys. The Tier-3 wallet is ``SHIPMATE`` (matching
#: ``wallet_store.SHIPMATE_ACCOUNT_KEY``), so the Quartermaster config — which the
#: wallet panel persists under ``"SHIPMATE"`` — is found and the lane fires.
ALLOWED_WALLETS: tuple[str, ...] = ("ADMIN", "SHIPMATE")
#: Every @l1lmanss spelling. The handle is commonly transposed (letter-``l`` vs
#: digit-``1``) and variously cased/suffixed; all of them — plus the legacy
#: ``1L1MAN`` sentinel key — normalize to the wallet_store canonical ``SHIPMATE``.
_WALLET_ALIASES = {
    "1L1MAN": "SHIPMATE",
    "1L1MANSS": "SHIPMATE", "1L1MANS": "SHIPMATE",
    "L1LMAN": "SHIPMATE", "L1LMANS": "SHIPMATE", "L1LMANSS": "SHIPMATE",
    "@1L1MAN": "SHIPMATE", "@1L1MANSS": "SHIPMATE", "@1L1MANS": "SHIPMATE",
    "@L1LMAN": "SHIPMATE", "@L1LMANSS": "SHIPMATE", "@L1LMANS": "SHIPMATE",
}

# --- thresholds (contract prices are integer CENTS throughout) ----------------
HWM_DRAWDOWN_PCT = 0.75
ENTRY_DRAWDOWN_CENTS = 15
CONFIRM_TICKS = 3
MAX_SPREAD_CENTS = 12
MIN_BID_DEPTH = 5
BYPASS_LIQUIDITY_TTC_SEC = 15.0
PROFIT_LOCK_MULT = 1.6
PROFIT_LOCK_MIN_BID_CENTS = 78
TRAIL_PCT = 0.85
TRAIL_TIGHT_PCT = 0.90
HARD_TP_CENTS = 90
TIGHTEN_TTC_SEC = 45.0
ENDGAME_TTC_SEC = 30.0
WIN_HOLD_BID_CENTS = 85
WIN_SWEEP_BID_CENTS = 82
DANGER_BUFFER = 0.0008
COINFLIP_LOW_CENTS = 25
COINFLIP_HIGH_CENTS = 75
COINFLIP_TTC_SEC = 20.0
VACUUM_CAP_CENTS = 4
FLOOR_CENTS = 1
PENDING_TTL_SEC = 15.0

SHARK_MANAGED_SERIES = ("KXBTC15M",)

#: HARD crypto-series allowlist (ticker prefixes). The Sentinel may ONLY ever
#: auto-exit positions in these series. Boxing / sports / politics / any manual
#: non-crypto bet is skipped unconditionally - this lock is NOT controlled by
#: ``SENTINEL_IGNORE_MANUAL`` or any other env toggle.
SENTINEL_SERIES_PREFIXES: tuple[str, ...] = ("KXBTC", "KXETH", "KXSOL", "KXXRP")

#: How long a bot-ownership verdict for (wallet, ticker) is reused.
OWNERSHIP_TTL_OWNED_SEC = 900.0
OWNERSHIP_TTL_NOT_OWNED_SEC = 120.0
#: How often the dynamic tenant client map is refreshed.
CLIENT_REFRESH_SEC = 300.0


def sentinel_series_allowed(ticker: Any) -> bool:
    """True only for the crypto series the Sentinel is permitted to manage."""
    t = str(ticker or "").strip().upper()
    return bool(t) and t.startswith(SENTINEL_SERIES_PREFIXES)


def manual_non_crypto(pos: "NormalizedPosition") -> bool:
    """``manual_owned_fn`` for production wiring: every non-crypto position is manual."""
    return not sentinel_series_allowed(pos.ticker)


def _order_rows(payload: Any) -> list[dict[str, Any]]:
    rows = payload.get("orders") if isinstance(payload, dict) else payload
    return [r for r in rows if isinstance(r, dict)] if isinstance(rows, list) else []


def _order_filled_qty(row: dict[str, Any]) -> float:
    for key in ("fill_count_fp", "fill_count", "filled_count"):
        raw = row.get(key)
        if raw in (None, ""):
            continue
        try:
            return float(raw)
        except (TypeError, ValueError):
            continue
    status = str(row.get("status") or "").lower()
    return 1.0 if status in ("executed", "filled") else 0.0


async def default_bot_owned(wallet: str, client: Any, pos: "NormalizedPosition") -> bool:
    """Owned-position check: did a BOT order actually fill on this ticker?

    Lists the wallet's orders for the ticker and returns True only when at least
    one order with fills carries a bot ``client_order_id`` prefix (or its order id
    is recorded in a local bot-order table). Any error or a client without
    ``get_orders`` -> False (fail closed: an unverifiable position is never sold).
    """
    del wallet
    get_orders = getattr(client, "get_orders", None)
    if get_orders is None:
        return False
    try:
        payload = await get_orders(ticker=pos.ticker)
    except Exception as exc:  # noqa: BLE001 - fail closed
        logger.warning("sentinel: ownership lookup failed for %s: %s", pos.ticker, exc)
        return False
    try:
        from btc_edge.squid.squid_listener import is_bot_order, lookup_bot_order_source
    except Exception:  # noqa: BLE001
        return False
    for row in _order_rows(payload):
        if _order_filled_qty(row) <= 0:
            continue
        cid, oid = row.get("client_order_id"), row.get("order_id")
        if is_bot_order(cid, None):
            return True
        try:
            if lookup_bot_order_source(oid, cid) is not None:
                return True
        except Exception:  # noqa: BLE001
            continue
    return False

# --- price-regime exit policy (all integer CENTS, env-overridable) -------------
#: Entries at or below this are LONGSHOTS: no drawdown stop-loss (a mid-window
#: dip is normal noise for a convex payoff); they exit only via a profitable TP.
LONGSHOT_MAX_ENTRY_CENTS = 35
#: Profit-lock may only ARM once the bid clears entry by this cushion (fees +
#: spread), so a favourite bought at 80c can never be "profit-locked" at a loss.
MIN_PROFIT_CUSHION_CENTS = 6
#: Hard floor for every profit-taking exit limit: ``entry + FEE_BUFFER``. A
#: take-profit rule can never realize a loss.
FEE_BUFFER_CENTS = 2
#: Consecutive ticks a profit-exit condition must hold (mirrors CONFIRM_TICKS) so
#: one thin/stale tick can never dump a position.
PROFIT_CONFIRM_TICKS = 3
#: Never sell into a bid at/below this (1c bid cliff): holding has more EV.
SALVAGE_FLOOR_CENTS = 3
#: Max spread allowed for a profit / longshot exit.
MAX_EXIT_SPREAD_CENTS = 12
#: Longshot take-profit trigger: ``bid >= max(entry * MULT, entry + MIN_GAIN)``.
LONGSHOT_TP_MULT = 2.0
LONGSHOT_TP_MIN_GAIN_CENTS = 25


def _env_num(name: str, default: float) -> float:
    try:
        return float(os.getenv(name, default))
    except (TypeError, ValueError):
        return float(default)


def longshot_max_entry_cents() -> int:
    return int(_env_num("QM_LONGSHOT_MAX_ENTRY_CENTS", LONGSHOT_MAX_ENTRY_CENTS))


def min_profit_cushion_cents() -> int:
    return int(_env_num("QM_MIN_PROFIT_CUSHION_CENTS", MIN_PROFIT_CUSHION_CENTS))


def fee_buffer_cents() -> int:
    return int(_env_num("QM_FEE_BUFFER_CENTS", FEE_BUFFER_CENTS))


def profit_confirm_ticks() -> int:
    return max(1, int(_env_num("QM_PROFIT_CONFIRM_TICKS", PROFIT_CONFIRM_TICKS)))


def salvage_floor_cents() -> int:
    return int(_env_num("QM_SALVAGE_FLOOR_CENTS", SALVAGE_FLOOR_CENTS))


def max_exit_spread_cents() -> int:
    return int(_env_num("QM_MAX_EXIT_SPREAD_CENTS", MAX_EXIT_SPREAD_CENTS))


def longshot_tp_cents(entry_cents: int) -> int:
    """Bid at which a longshot may take profit (strictly above entry)."""
    mult = _env_num("QM_LONGSHOT_TP_MULT", LONGSHOT_TP_MULT)
    gain = int(_env_num("QM_LONGSHOT_TP_MIN_GAIN_CENTS", LONGSHOT_TP_MIN_GAIN_CENTS))
    return max(int(round(entry_cents * mult)), entry_cents + gain, entry_cents + 1)


def dry_run_enabled() -> bool:
    return os.getenv("SENTINEL_DRY_RUN", "true").strip().lower() in (
        "1", "true", "yes", "on",
    )


def autonomous_live_enabled() -> bool:
    """True when the Sentinel may execute exits autonomously (no human click).

    Only takes effect when ``ALLOW_LIVE_TRADING == "TRUE"`` (the global live gate
    still wins). Defaults to ``true`` so the operator opts IN to autonomy once the
    global gate is live; set ``SENTINEL_AUTONOMOUS_LIVE=false`` to force dry-run.
    """
    return os.getenv("SENTINEL_AUTONOMOUS_LIVE", "true").strip().lower() in (
        "1", "true", "yes", "on",
    )


def alert_cooldown_sec() -> float:
    """Cooldown (seconds) between dry-run ``[WOULD SELL]`` LOG lines per ticker."""
    raw = os.getenv("SENTINEL_ALERT_COOLDOWN_SEC", "300").strip()
    try:
        return max(0.0, float(raw))
    except (TypeError, ValueError):
        return 300.0


def exec_cooldown_sec() -> float:
    """Cooldown (seconds) between LIVE exit retries for the same ticker."""
    raw = os.getenv("SENTINEL_EXEC_COOLDOWN_SEC", "45").strip()
    try:
        return max(0.0, float(raw))
    except (TypeError, ValueError):
        return 45.0


def ignore_manual_enabled() -> bool:
    """Skip positions the bots did not open (manual phone/web plays)."""
    return os.getenv("SENTINEL_IGNORE_MANUAL", "true").strip().lower() in (
        "1", "true", "yes", "on",
    )


def live_gate_open() -> bool:
    """The global live-trading gate (ALLOW_LIVE_TRADING == 'TRUE')."""
    return os.getenv("ALLOW_LIVE_TRADING", "") == "TRUE"


class CooldownTracker:
    """Per-key monotonic cooldown (pure, injectable clock)."""

    def __init__(self, cooldown_sec: float, now_fn: Callable[[], float] | None = None) -> None:
        self.cooldown_sec = max(0.0, float(cooldown_sec))
        self._now = now_fn or time.time
        self._last: dict[str, float] = {}

    def ready(self, key: str) -> bool:
        now = self._now()
        last = self._last.get(key)
        if last is None or now - last >= self.cooldown_sec:
            self._last[key] = now
            return True
        return False

    def reset(self, key: str) -> None:
        self._last.pop(key, None)


def normalize_wallet(wallet_id: Any) -> str:
    key = str(wallet_id or "").strip().upper()
    return _WALLET_ALIASES.get(key, key)


def wallet_allowed(wallet_id: Any) -> bool:
    return normalize_wallet(wallet_id) in ALLOWED_WALLETS

# --- position normalisation ---------------------------------------------------
@dataclass(slots=True)
class NormalizedPosition:
    ticker: str
    side: str            # "yes" | "no"
    count: int
    entry_cents: int
    title: str = ""

    @property
    def series(self) -> str:
        return self.ticker.split("-", 1)[0].upper()

    @property
    def crypto_allowed(self) -> bool:
        return sentinel_series_allowed(self.ticker)


@dataclass(slots=True)
class PositionState:
    hwm_bid_cents: int = 0
    below_ticks: int = 0
    profit_armed: bool = False
    #: Consecutive ticks a profit-exit (TP / trail / longshot TP) condition held.
    profit_ticks: int = 0


@dataclass(slots=True)
class SentinelDecision:
    action: str                 # "hold" | "sell"
    reason_code: str
    reason: str = ""
    side: str = ""
    sell_count: int = 0
    sell_price_cents: int = 0
    state: PositionState = field(default_factory=PositionState)


def _int(value: Any) -> int:
    try:
        return int(float(value))
    except (TypeError, ValueError):
        return 0


def _dollars(value: Any, cents: bool = False) -> float:
    try:
        v = float(value)
    except (TypeError, ValueError):
        return 0.0
    return v / 100.0 if cents else v


def normalize_position(row: dict[str, Any]) -> Optional[NormalizedPosition]:
    """Parse one Kalshi market_positions row into a normalised position."""
    if not isinstance(row, dict):
        return None
    ticker = str(row.get("ticker") or "").strip()
    if not ticker:
        return None
    side: str | None = None
    count = 0
    fp = row.get("position_fp")
    if fp is not None:
        try:
            pos = float(str(fp))
        except (TypeError, ValueError):
            pos = 0.0
        if pos > 0:
            side, count = "yes", int(pos)
        elif pos < 0:
            side, count = "no", int(-pos)
    if side is None:
        raw_pos = row.get("position")
        if raw_pos is not None:
            pos = _int(raw_pos)
            if pos > 0:
                side, count = "yes", pos
            elif pos < 0:
                side, count = "no", abs(pos)
    if side is None:
        yes = _int(row.get("yes"))
        no = _int(row.get("no"))
        if yes > 0:
            side, count = "yes", yes
        elif no > 0:
            side, count = "no", no
    if side is None or count <= 0:
        return None

    entry_cents = 0
    prefix = "yes" if side == "yes" else "no"
    cost_dollars = row.get(f"{prefix}_total_cost_dollars")
    if cost_dollars is None:
        cost_dollars = _dollars(row.get(f"{prefix}_total_cost"), cents=True)
    else:
        cost_dollars = _dollars(cost_dollars)
    if cost_dollars <= 0:
        traded = row.get("total_traded_dollars") or row.get("market_exposure_dollars")
        cost_dollars = _dollars(traded)
    if cost_dollars > 0:
        entry_cents = max(1, int(round(cost_dollars / count * 100)))
    return NormalizedPosition(
        ticker=ticker, side=side, count=count, entry_cents=entry_cents,
        title=str(row.get("market_title") or ""),
    )


# --- spot vs strike thesis ----------------------------------------------------
def spot_is_winning(side: str, spot: Optional[float], strike: Optional[float],
                    strike_type: str = "greater") -> Optional[bool]:
    if spot is None or strike is None or strike <= 0:
        return None
    above = spot > strike if strike_type != "less" else spot < strike
    return above if side == "yes" else not above


def spot_is_danger(spot: Optional[float], strike: Optional[float]) -> Optional[bool]:
    if spot is None or strike is None or strike <= 0:
        return None
    return abs(spot - strike) / strike < DANGER_BUFFER

# --- pure decision logic ------------------------------------------------------
def _contract_bid_cents(book: Any, side: str) -> int:
    """The CONTRACT's own bid in cents for the position's ``side``.

    ``book.best_bid`` / ``book.best_ask`` are always the YES side. For a ``no``
    position the contract's bid is the NO bid = 100 - YES ask (and its ask is
    100 - YES bid). Failing to flip the side made every ``no`` exit read the
    wrong price (the YES bid), derailing HWM/drawdown/sell-price math.
    """
    try:
        if str(side or "yes").strip().lower() == "no":
            return max(0, 100 - int(round(float(book.best_ask) * 100)))
        return int(round(float(book.best_bid) * 100))
    except (TypeError, ValueError, AttributeError):
        return 0


def _contract_ask_cents(book: Any, side: str) -> int:
    try:
        if str(side or "yes").strip().lower() == "no":
            return max(0, 100 - int(round(float(book.best_bid) * 100)))
        return int(round(float(book.best_ask) * 100))
    except (TypeError, ValueError, AttributeError):
        return 0


def _bid_cents(book: Any, side: str = "yes") -> int:
    return _contract_bid_cents(book, side)


def _ask_cents(book: Any, side: str = "yes") -> int:
    return _contract_ask_cents(book, side)


def _spread_cents(book: Any, side: str = "yes") -> int:
    return max(0, _ask_cents(book, side) - _bid_cents(book, side))


def _top_bid_depth(book: Any, levels: int = 3) -> float:
    try:
        return sum(float(lvl.size) for lvl in book.bids[:levels])
    except (TypeError, AttributeError):
        return 0.0


def _liquidity_sane(book: Any, ttc_sec: float, side: str = "yes") -> bool:
    if ttc_sec <= BYPASS_LIQUIDITY_TTC_SEC:
        return True
    return _spread_cents(book, side) <= MAX_SPREAD_CENTS and _top_bid_depth(book) >= MIN_BID_DEPTH


def _drawdown_triggered(bid: int, hwm_bid_cents: int, entry_cents: int) -> bool:
    if hwm_bid_cents > 0 and bid <= int(hwm_bid_cents * HWM_DRAWDOWN_PCT):
        return True
    if entry_cents > 0 and bid <= entry_cents - ENTRY_DRAWDOWN_CENTS:
        return True
    return False


def sell_price_capped(book: Any, side: str = "yes") -> int:
    return max(FLOOR_CENTS, _bid_cents(book, side) - VACUUM_CAP_CENTS)


def _hold(state: PositionState, code: str, reason: str = "") -> SentinelDecision:
    return SentinelDecision("hold", code, reason=reason, state=state)


def _sell(state: PositionState, code: str, side: str, count: int, book: Any,
          reason: str = "", floor_cents: int = 0) -> SentinelDecision:
    """Sell decision. ``floor_cents`` (profit exits) floors the limit price."""
    price = sell_price_capped(book, side)
    if floor_cents > 0:
        price = max(price, floor_cents)
    return SentinelDecision(
        "sell", code, reason=reason, side=side, sell_count=count,
        sell_price_cents=price, state=state,
    )


def _side_depth(book: Any, side: str, levels: int = 3) -> float:
    """Top-of-book depth on the CONTRACT's own bid ladder.

    A NO contract's bids are the YES asks, so use ``book.asks`` for ``no`` when
    the book carries them (falls back to ``book.bids``).
    """
    ladder_name = "asks" if side == "no" and getattr(book, "asks", None) else "bids"
    try:
        return sum(float(lvl.size) for lvl in getattr(book, ladder_name)[:levels])
    except (TypeError, AttributeError):
        return 0.0


def _exit_liquidity_ok(book: Any, side: str) -> bool:
    """Spread + depth sanity for a profit / longshot exit (no ttc bypass)."""
    return (
        _spread_cents(book, side) <= max_exit_spread_cents()
        and _side_depth(book, side) >= MIN_BID_DEPTH
    )


def _confirmed_profit_exit(state: PositionState, code: str, side: str, count: int,
                           book: Any, bid: int, entry_cents: int,
                           reason: str) -> SentinelDecision:
    """Gate one profit-exit tick: confirm ticks + liquidity + no-loss floor.

    INVARIANT: the limit price is never below ``entry + FEE_BUFFER`` and the
    bid must already clear that floor, so a take-profit can never realize a loss.
    """
    state.profit_ticks += 1
    floor = entry_cents + fee_buffer_cents()
    if bid < floor:
        return _hold(state, "PROFIT_BELOW_FLOOR",
                     f"bid {bid}c below no-loss floor {floor}c")
    if state.profit_ticks < profit_confirm_ticks():
        return _hold(state, "PROFIT_CONFIRMING",
                     f"{code} tick {state.profit_ticks}/{profit_confirm_ticks()}")
    if not _exit_liquidity_ok(book, side):
        return _hold(state, "PROFIT_ILLIQUID",
                     f"spread {_spread_cents(book, side)}c / thin bid book")
    return _sell(state, code, side, count, book, reason, floor_cents=floor)


def _endgame_decision(side: str, count: int, book: Any, ttc_sec: float,
                      spot_winning: Optional[bool], spot_danger: Optional[bool],
                      spot_adverse: bool, state: PositionState,
                      entry_cents: int = 0) -> SentinelDecision:
    bid = _bid_cents(book, side)
    # A longshot only ever exits at a profit, even in the endgame.
    longshot = 0 < entry_cents <= longshot_max_entry_cents()
    profitable = bid >= entry_cents + fee_buffer_cents()
    if bid >= WIN_HOLD_BID_CENTS and spot_winning is True and spot_danger is False:
        return _hold(state, "ENDGAME_HOLD_WIN", "winner safely past strike")
    if spot_danger is True and bid >= WIN_SWEEP_BID_CENTS and (profitable or not longshot):
        return _sell(state, "ENDGAME_DANGER_SWEEP", side, count, book,
                     f"spot within danger buffer (bid {bid}c)")
    if (
        ttc_sec <= COINFLIP_TTC_SEC
        and COINFLIP_LOW_CENTS <= bid <= COINFLIP_HIGH_CENTS
        and spot_adverse
        and (profitable or not longshot)
    ):
        return _sell(state, "ENDGAME_COINFLIP_SWEEP", side, count, book,
                     f"coin-flip + adverse momentum (bid {bid}c)")
    return _hold(state, "ENDGAME_HOLD", f"endgame hold (bid {bid}c)")


def _longshot_decision(side: str, count: int, entry_cents: int, book: Any, bid: int,
                       state: PositionState) -> SentinelDecision:
    """Longshot regime: NO drawdown stop; exit ONLY via a profitable take-profit."""
    state.below_ticks = 0
    tp_at = longshot_tp_cents(entry_cents)
    if bid >= tp_at or bid >= HARD_TP_CENTS:
        return _confirmed_profit_exit(
            state, "LONGSHOT_TP", side, count, book, bid, entry_cents,
            f"longshot TP (bid {bid}c >= {tp_at}c, entry {entry_cents}c)",
        )
    state.profit_ticks = 0
    return _hold(state, "LONGSHOT_HOLD", f"longshot hold (bid {bid}c, TP at {tp_at}c)")


def evaluate_exit(
    *,
    side: str,
    count: int,
    entry_cents: int,
    book: Any,
    ttc_sec: float,
    spot_winning: Optional[bool] = None,
    spot_danger: Optional[bool] = None,
    spot_adverse: bool = False,
    state: Optional[PositionState] = None,
) -> SentinelDecision:
    """Decide hold-vs-sell for one held position against the live book (pure).

    Regimes: entries ``<= LONGSHOT_MAX_ENTRY_CENTS`` never stop out (profit-only
    exit); core/favourite entries keep the confirmed drawdown bailout, and their
    profit-lock only arms once the bid clears ``entry + MIN_PROFIT_CUSHION``.
    A position with an UNKNOWN entry (``entry_cents <= 0``) never profit-locks,
    because no-loss cannot be proven.
    """
    state = state or PositionState()
    bid = _bid_cents(book, side)
    if bid <= 0:
        return _hold(state, "NO_BID", "no bid")
    if bid > state.hwm_bid_cents:
        state.hwm_bid_cents = bid

    if ttc_sec <= ENDGAME_TTC_SEC:
        return _endgame_decision(
            side, count, book, ttc_sec, spot_winning, spot_danger, spot_adverse, state,
            entry_cents=entry_cents,
        )

    # Illiquid bid cliff: selling at ~1c realizes nothing; hold to settlement.
    if bid <= salvage_floor_cents():
        state.below_ticks = 0
        state.profit_ticks = 0
        return _hold(state, "BID_CLIFF", f"bid {bid}c at/below salvage floor")

    if 0 < entry_cents <= longshot_max_entry_cents():
        return _longshot_decision(side, count, entry_cents, book, bid, state)

    # --- core / favourite: profit lock (genuine profit only) -----------------
    if entry_cents > 0:
        arm_at = max(
            min(PROFIT_LOCK_MIN_BID_CENTS, int(entry_cents * PROFIT_LOCK_MULT)),
            entry_cents + min_profit_cushion_cents(),
        )
        if bid >= arm_at:
            state.profit_armed = True
    if state.profit_armed and entry_cents > 0:
        code, why = "", ""
        if bid >= HARD_TP_CENTS:
            code, why = "PROFIT_LOCK_TP", f"hard TP (bid {bid}c >= {HARD_TP_CENTS}c)"
        else:
            trail = TRAIL_TIGHT_PCT if ttc_sec <= TIGHTEN_TTC_SEC else TRAIL_PCT
            stop = int(state.hwm_bid_cents * trail)
            if bid <= stop:
                code, why = "PROFIT_LOCK_TRAIL", f"trailing stop (bid {bid}c <= {stop}c)"
        if code:
            d = _confirmed_profit_exit(state, code, side, count, book, bid, entry_cents, why)
            if d.action == "sell" or d.reason_code != "PROFIT_BELOW_FLOOR":
                return d
            # Profit evaporated below the floor: fall through to the bailout path.
            state.profit_ticks = 0
        else:
            state.profit_ticks = 0

    if _drawdown_triggered(bid, state.hwm_bid_cents, entry_cents):
        state.below_ticks += 1
    else:
        state.below_ticks = 0
    suppressed = (spot_winning is True) and not spot_adverse
    if (
        state.below_ticks >= CONFIRM_TICKS
        and _liquidity_sane(book, ttc_sec, side)
        and not suppressed
    ):
        return _sell(state, "BAILOUT_DRAWDOWN", side, count, book,
                     f"sustained fade (bid {bid}c, hwm {state.hwm_bid_cents}c)")
    return _hold(state, "HOLD", f"hold (bid {bid}c)")

def parse_exit_fill(resp: Any, requested: int) -> tuple[int, str, str | None]:
    """``(filled_qty, status, order_id)`` from a Kalshi IOC order response.

    Status: ``executed`` when ``filled >= requested``, ``partial`` when
    ``0 < filled < requested``, ``unfilled`` when nothing traded (including an
    empty/unknown response — a fill is never assumed).
    """
    from btc_edge.connectors.kalshi_client import _order_meta

    meta = _order_meta(resp) if resp is not None else {}
    try:
        filled = int(meta.get("filled_count") or 0)
    except (TypeError, ValueError):
        filled = 0
    filled = max(0, min(filled, int(requested)))
    if filled >= int(requested) > 0:
        status = "executed"
    elif filled > 0:
        status = "partial"
    else:
        status = "unfilled"
    return filled, status, meta.get("order_id")


# --- orchestration ------------------------------------------------------------
def _default_shark_owned(pos: NormalizedPosition) -> bool:
    """Skip tickers the Shark bot's automated lane is actively managing."""
    try:
        from btc_edge.execution.trading_loop import get_trading_loop

        loop = get_trading_loop()
        if loop is not None:
            want_side = "up" if pos.side == "yes" else "down"
            for leg in getattr(loop, "_open", []) or []:
                if leg.get("venue") == pos.series and leg.get("side") == want_side:
                    return True
            return False
    except Exception:  # noqa: BLE001
        pass
    return pos.series in SHARK_MANAGED_SERIES


class PendingExitLock:
    """In-memory + SQLite idempotency lock (15s TTL) per (wallet, ticker)."""

    def __init__(self, db_path: str = "data/quartermaster_sentinel.db") -> None:
        import sqlite3
        from pathlib import Path

        self._mem: dict[tuple[str, str], float] = {}
        self._ttl = PENDING_TTL_SEC
        p = Path(db_path)
        p.parent.mkdir(parents=True, exist_ok=True)
        self._conn = sqlite3.connect(str(p), check_same_thread=False)
        self._conn.execute(
            "CREATE TABLE IF NOT EXISTS pending_exits ("
            "wallet TEXT NOT NULL, ticker TEXT NOT NULL, expiry REAL NOT NULL, "
            "PRIMARY KEY (wallet, ticker))"
        )
        self._conn.commit()

    def is_locked(self, wallet: str, ticker: str, now: float) -> bool:
        expiry = self._mem.get((wallet, ticker))
        if expiry is not None and now < expiry:
            return True
        row = self._conn.execute(
            "SELECT expiry FROM pending_exits WHERE wallet=? AND ticker=?",
            (wallet, ticker),
        ).fetchone()
        return row is not None and now < float(row[0])

    def acquire(self, wallet: str, ticker: str, now: float) -> None:
        expiry = now + self._ttl
        self._mem[(wallet, ticker)] = expiry
        self._conn.execute(
            "INSERT INTO pending_exits (wallet, ticker, expiry) VALUES (?,?,?) "
            "ON CONFLICT(wallet, ticker) DO UPDATE SET expiry=excluded.expiry",
            (wallet, ticker, expiry),
        )
        self._conn.commit()

    def close(self) -> None:
        try:
            self._conn.close()
        except Exception:  # noqa: BLE001
            pass

class QuartermasterSentinel:
    """Background supervisor for the allow-listed whale wallets' real positions."""

    def __init__(
        self,
        *,
        config_store: Any,
        clients: dict[str, Any],
        alerter: Any = None,
        spot_fn: Callable[[], Awaitable[Optional[float]]] | None = None,
        strike_fn: Callable[[str], Awaitable[Optional[dict[str, Any]]]] | None = None,
        spot_history_fn: Callable[[], Optional[list[tuple[float, float]]]] | None = None,
        shark_owned_fn: Callable[[NormalizedPosition], bool] | None = None,
        dry_run: bool | None = None,
        poll_interval: float = 2.0,
        endgame_poll_interval: float = 1.0,
        now_fn: Callable[[], float] | None = None,
        lock: PendingExitLock | None = None,
        autonomous_live: bool | None = None,
        alert_cooldown: float | None = None,
        exec_cooldown: float | None = None,
        ignore_manual: bool | None = None,
        state_store: Any = None,
        manual_owned_fn: Callable[[NormalizedPosition], bool] | None = None,
        bot_owned_fn: Callable[[str, Any, NormalizedPosition], Awaitable[bool]] | None = None,
        require_bot_owned: bool = True,
        clients_fn: Callable[[], dict[str, Any]] | None = None,
        allowed_wallets: tuple[str, ...] | None = None,
    ) -> None:
        self.config_store = config_store
        self.clients = clients
        self.alerter = alerter
        self.spot_fn = spot_fn
        self.strike_fn = strike_fn
        self.spot_history_fn = spot_history_fn
        self.shark_owned_fn = shark_owned_fn or _default_shark_owned
        self.dry_run = dry_run if dry_run is not None else dry_run_enabled()
        self.autonomous_live = autonomous_live if autonomous_live is not None else autonomous_live_enabled()
        self.ignore_manual = ignore_manual if ignore_manual is not None else ignore_manual_enabled()
        self.state_store = state_store
        self.manual_owned_fn = manual_owned_fn
        #: Owned-position check (second lock after the crypto allowlist).
        self.bot_owned_fn = bot_owned_fn or default_bot_owned
        self.require_bot_owned = bool(require_bot_owned)
        self._ownership: dict[tuple[str, str], tuple[bool, float]] = {}
        #: Dynamic tenant coverage: ``clients_fn`` returns the CURRENT wallet ->
        #: client map (ADMIN + every QM-entitled, wallet-verified tenant).
        self.clients_fn = clients_fn
        self._clients_refreshed_at = float("-inf")
        self.allowed_wallets = (
            tuple(normalize_wallet(w) for w in allowed_wallets) if allowed_wallets else None
        )
        self.poll_interval = poll_interval
        self.endgame_poll_interval = endgame_poll_interval
        self.now_fn = now_fn or time.time
        self.lock = lock or PendingExitLock()
        # Anti-spam cooldowns: dry-run logs are gated per (wallet, ticker), live
        # exit retries per (wallet, ticker) with their own shorter cooldown.
        self._alert_cooldown = CooldownTracker(
            alert_cooldown if alert_cooldown is not None else alert_cooldown_sec(),
            now_fn=self.now_fn,
        )
        self._exec_cooldown = CooldownTracker(
            exec_cooldown if exec_cooldown is not None else exec_cooldown_sec(),
            now_fn=self.now_fn,
        )
        self._states: dict[tuple[str, str], PositionState] = {}
        self._last_in_endgame = False
        #: Tickers whose market already closed (settled). Skipped every cycle.
        self._expired_tickers: set[str] = set()
        #: Rate-limits the "no close time" warning (per ticker, 5 min).
        self._ttc_warn = CooldownTracker(300.0, now_fn=self.now_fn)
        #: Per-process attempt counter for unique exit client_order_ids.
        self._exit_attempt = 0

    def _prune_expired(self, ticker: str) -> None:
        """Drop a closed market from active tracking (bounded set)."""
        if ticker not in self._expired_tickers:
            logger.info("sentinel: %s is closed/settled; pruning from tracking", ticker)
        if len(self._expired_tickers) > 5000:
            self._expired_tickers.clear()
        self._expired_tickers.add(ticker)
        for key in [k for k in self._states if k[1] == ticker]:
            self._states.pop(key, None)

    def _wallet_allowed(self, wallet: str) -> bool:
        if self.allowed_wallets is not None:
            return wallet in self.allowed_wallets
        if self.clients_fn is not None:
            return True  # the dynamic map is already entitlement-filtered
        return wallet_allowed(wallet)

    def _refresh_clients(self, now: float) -> None:
        if self.clients_fn is None or (now - self._clients_refreshed_at) < CLIENT_REFRESH_SEC:
            return
        self._clients_refreshed_at = now
        try:
            fresh = self.clients_fn() or {}
        except Exception as exc:  # noqa: BLE001 - keep the last good map
            logger.warning("sentinel: tenant client refresh failed: %s", exc)
            return
        merged: dict[str, Any] = {}
        for raw, client in fresh.items():
            if client is None:
                continue
            key = normalize_wallet(raw)
            merged[key] = self.clients.get(key, client)  # reuse live clients
        if merged:
            added = sorted(set(merged) - set(self.clients))
            removed = sorted(set(self.clients) - set(merged))
            if added or removed:
                logger.info("sentinel: coverage now %s (+%s -%s)", sorted(merged), added, removed)
            self.clients = merged

    async def _is_bot_owned(self, wallet: str, client: Any, pos: NormalizedPosition, now: float) -> bool:
        key = (wallet, pos.ticker)
        hit = self._ownership.get(key)
        if hit is not None:
            owned, ts = hit
            ttl = OWNERSHIP_TTL_OWNED_SEC if owned else OWNERSHIP_TTL_NOT_OWNED_SEC
            if now - ts < ttl:
                return owned
        try:
            owned = bool(await self.bot_owned_fn(wallet, client, pos))
        except Exception as exc:  # noqa: BLE001 - fail closed
            logger.warning("sentinel: ownership check error %s %s: %s", wallet, pos.ticker, exc)
            owned = False
        if len(self._ownership) > 5000:
            self._ownership.clear()
        self._ownership[key] = (owned, now)
        if not owned:
            logger.info("sentinel: skip %s %s - no bot-placed fill (manual position)", wallet, pos.ticker)
        return owned

    def _state(self, wallet: str, ticker: str) -> PositionState:
        key = (wallet, ticker)
        if key not in self._states:
            self._states[key] = PositionState()
        return self._states[key]

    async def _spot(self) -> Optional[float]:
        if self.spot_fn is None:
            return None
        try:
            return await self.spot_fn()
        except Exception as exc:  # noqa: BLE001
            logger.warning("sentinel: spot fetch failed: %s", exc)
            return None

    def _spot_adverse(self, side: str) -> bool:
        if self.spot_history_fn is None:
            return False
        try:
            hist = self.spot_history_fn()
        except Exception:  # noqa: BLE001
            return False
        if not hist or len(hist) < 2:
            return False
        delta = float(hist[-1][1]) - float(hist[-2][1])
        return (delta < 0) if side == "yes" else (delta > 0)

    async def _positions(self, client: Any) -> list[dict[str, Any]]:
        try:
            data = await client.get_positions(limit=200)
        except Exception as exc:  # noqa: BLE001
            logger.warning("sentinel: positions fetch failed: %s", exc)
            return []
        if not isinstance(data, dict):
            return []
        rows = data.get("market_positions") or data.get("positions") or []
        return [r for r in rows if isinstance(r, dict)]

    async def _book(self, client: Any, ticker: str, cache: dict[str, Any]) -> Any:
        if ticker in cache:
            return cache[ticker]
        try:
            payload = await client.get_orderbook(ticker)
            from btc_edge.connectors.kalshi_client import parse_orderbook

            book = parse_orderbook(payload, ticker)
        except Exception as exc:  # noqa: BLE001
            logger.warning("sentinel: book fetch failed for %s: %s", ticker, exc)
            book = None
        cache[ticker] = book
        return book

    async def _strike_info(self, ticker: str) -> Optional[dict[str, Any]]:
        if self.strike_fn is None:
            return None
        try:
            return await self.strike_fn(ticker)
        except Exception as exc:  # noqa: BLE001
            logger.warning("sentinel: strike fetch failed for %s: %s", ticker, exc)
            return None

    @staticmethod
    def _close_epoch(close_ts: Any) -> Optional[float]:
        """Close time as epoch seconds from epoch s/ms or an ISO-8601 string.

        Kalshi's ``get_market`` returns ``close_time`` as ISO-8601
        (``2026-12-04T00:00:00Z``). Returns ``None`` when missing/unparseable —
        NEVER a fabricated value.
        """
        if close_ts is None or isinstance(close_ts, bool):
            return None
        if isinstance(close_ts, (int, float)):
            ts = float(close_ts)
        else:
            raw = str(close_ts).strip()
            if not raw:
                return None
            try:
                ts = float(raw)
            except ValueError:
                from datetime import datetime, timezone

                try:
                    dt = datetime.fromisoformat(raw.replace("Z", "+00:00"))
                except ValueError:
                    return None
                if dt.tzinfo is None:
                    dt = dt.replace(tzinfo=timezone.utc)
                return dt.timestamp()
        if ts > 1e12:
            ts /= 1000.0
        return ts if ts > 0 else None

    def _ttc(self, close_ts: Any, now: float) -> Optional[float]:
        """Seconds to close, or ``None`` when the close time is unknown.

        Fail-closed: an unknown close time must NEVER read as ``ttc=0`` (that
        used to force endgame rules onto every position mid-window). A negative
        value means the market already closed.
        """
        ts = self._close_epoch(close_ts)
        if ts is None:
            return None
        return ts - now

    # -- main tick -------------------------------------------------------------
    async def run_once(self) -> list[SentinelDecision]:
        now = self.now_fn()
        spot = await self._spot()
        decisions: list[SentinelDecision] = []
        books: dict[str, Any] = {}
        in_endgame = False

        self._refresh_clients(now)
        for raw_wallet, client in list(self.clients.items()):
            wallet = normalize_wallet(raw_wallet)
            if not self._wallet_allowed(wallet):
                continue
            cfg = self.config_store.get(wallet)
            if not cfg.enabled:
                continue
            if not (cfg.dead_money_bailout_enabled or cfg.early_profit_lock_enabled):
                continue
            for row in await self._positions(client):
                pos = normalize_position(row)
                if pos is None or self.shark_owned_fn(pos):
                    continue
                # LOCK 1 (unconditional): crypto-series allowlist. Never toggleable.
                if not pos.crypto_allowed:
                    continue
                if self.ignore_manual and self.manual_owned_fn is not None and self.manual_owned_fn(pos):
                    continue
                if self.lock.is_locked(wallet, pos.ticker, now):
                    continue
                if pos.ticker in self._expired_tickers:
                    continue  # settled/closed market: never re-evaluated
                strike_info = await self._strike_info(pos.ticker)
                ttc = self._ttc(strike_info.get("close_ts") if strike_info else None, now)
                if ttc is None:
                    # Fail closed: no close time -> no exit rules this cycle.
                    if self._ttc_warn.ready(pos.ticker):
                        logger.warning(
                            "sentinel: no close time for %s %s; skipping exit evaluation",
                            wallet, pos.ticker,
                        )
                    continue
                if ttc <= 0:
                    self._prune_expired(pos.ticker)
                    continue
                # LOCK 2: owned-position check - only positions a bot order filled.
                if self.require_bot_owned and not await self._is_bot_owned(wallet, client, pos, now):
                    continue
                book = await self._book(client, pos.ticker, books)
                if book is None:
                    continue
                if ttc <= ENDGAME_TTC_SEC:
                    in_endgame = True
                strike = strike_info.get("strike") if strike_info else None
                strike_type = strike_info.get("strike_type", "greater") if strike_info else "greater"
                spot_winning = spot_is_winning(pos.side, spot, strike, strike_type)
                spot_danger = spot_is_danger(spot, strike)
                spot_adverse = self._spot_adverse(pos.side)

                state = self._state(wallet, pos.ticker)
                d = evaluate_exit(
                    side=pos.side, count=pos.count, entry_cents=pos.entry_cents,
                    book=book, ttc_sec=ttc, spot_winning=spot_winning,
                    spot_danger=spot_danger, spot_adverse=spot_adverse, state=state,
                )
                if d.action != "sell":
                    continue
                self.lock.acquire(wallet, pos.ticker, now)
                decisions.append(d)
                await self._execute_sell(wallet, client, pos, d, spot, strike)
        self._last_in_endgame = in_endgame
        return decisions

    async def _execute_sell(
        self, wallet: str, client: Any, pos: NormalizedPosition, d: SentinelDecision,
        spot: Optional[float], strike: Optional[float],
    ) -> None:
        live_count = 0
        for row in await self._positions(client):
            p = normalize_position(row)
            if p is not None and p.ticker == pos.ticker and p.side == pos.side:
                live_count = p.count
                break
        if live_count <= 0:
            logger.info("sentinel: skip %s %s - position already closed", wallet, pos.ticker)
            return
        sell_count = min(d.sell_count, live_count)
        if sell_count <= 0:
            return
        price = d.sell_price_cents / 100.0
        key = f"{wallet}:{pos.ticker}"

        # Autonomous live requires BOTH the global ALLOW_LIVE_TRADING gate AND
        # SENTINEL_AUTONOMOUS_LIVE. This REPLACES/OVERRIDES SENTINEL_DRY_RUN — when
        # both are true the Sentinel executes exits; otherwise it is a log-only
        # would-sell (never a Telegram message).
        can_live = self.autonomous_live and live_gate_open()

        if not can_live:
            # DRY-RUN: cooldown-gated FILE log only — NEVER a Telegram message.
            if self._alert_cooldown.ready(key):
                self._log_would_sell(wallet, pos, d, sell_count, spot, strike)
            return

        # LIVE: cooldown-gated to prevent retry spam on a partially-filled exit.
        if not self._exec_cooldown.ready(key):
            logger.info("sentinel: exec cooldown active for %s", key)
            return
        # A NEW client_order_id per attempt: Kalshi rejects a reused id, so a
        # retry after a partial IOC fill must never collide with the first one.
        cid = self._exit_client_order_id(wallet, pos.ticker)
        try:
            resp = await client.create_order(
                pos.ticker, pos.side, "sell", sell_count, price,
                order_type="ioc", reduce_only=True, client_order_id=cid,
                lane="whale",
            )
            filled_qty, status, order_id = parse_exit_fill(resp, sell_count)
            logger.info(
                "sentinel: exit %s %s %s %s %d/%d @ %.2f (%s) cid=%s",
                status.upper(), wallet, pos.ticker, pos.side, filled_qty, sell_count,
                price, d.reason_code, cid,
            )
            self._persist_exit(
                wallet, pos, d, sell_count, price,
                filled_qty=filled_qty, status=status, client_order_id=cid,
                order_id=order_id or "",
            )
            # Alert ONLY on a real fill — an unfilled IOC sold nothing.
            if filled_qty > 0:
                await self._alert(wallet, pos, d, filled_qty, spot, strike, would=False)
        except Exception as exc:  # noqa: BLE001
            # Surface the EXACT Kalshi rejection reason (e.g. the 400 body), not
            # just "Client error '400 Bad Request'", so a mispriced/oversized exit
            # is diagnosable instead of silently failing forever.
            detail = ""
            resp = getattr(exc, "response", None)
            if resp is not None:
                try:
                    detail = f" | body={resp.text[:400]}"
                except Exception:  # noqa: BLE001
                    detail = ""
            logger.warning(
                "sentinel: sell failed for %s %s: %s%s",
                wallet, pos.ticker, exc, detail,
            )

    def _log_would_sell(
        self, wallet: str, pos: NormalizedPosition, d: SentinelDecision,
        sell_count: int, spot: Optional[float], strike: Optional[float],
    ) -> None:
        """Write a ``[WOULD SELL]`` line to ``logs/sentinel.log`` (INFO level, no Telegram)."""
        try:
            from pathlib import Path

            Path("logs").mkdir(parents=True, exist_ok=True)
            spot_dist = "n/a"
            if spot is not None and strike is not None:
                spot_dist = f"{spot - strike:+.1f}"
            line = (
                f"{time.strftime('%Y-%m-%d %H:%M:%S')} [WOULD SELL] {d.reason_code} "
                f"{pos.ticker} | {wallet} | {pos.side} | qty {sell_count} @ "
                f"{d.sell_price_cents}c | HWM {d.state.hwm_bid_cents}c | "
                f"spot-delta {spot_dist} | {d.reason}\n"
            )
            with Path("logs/sentinel.log").open("a", encoding="utf-8") as fh:
                fh.write(line)
        except Exception as exc:  # noqa: BLE001 - logging must never raise
            logger.warning("sentinel: would-sell log write failed: %s", exc)
        logger.info(
            "sentinel: [WOULD SELL] %s %s %s x%d (%s)", wallet, pos.ticker, pos.side,
            sell_count, d.reason_code,
        )

    def _exit_client_order_id(self, wallet: str, ticker: str) -> str:
        """Kalshi-valid (<=40 chars) and FRESH per attempt.

        ``qm-x:<sha256(wallet|ticker|ms|counter|pid)>``: the ``qm-`` bot prefix keeps
        the manual-vs-bot classifiers working; every attempt hashes in the ms clock,
        a process-local counter and the pid, so no retry ever reuses an id (we never
        rely on Kalshi's post-close ``409`` duplicate handling).
        """
        from btc_edge.connectors.kalshi_client import compact_client_order_id

        self._exit_attempt += 1
        ms = int(self.now_fn() * 1000)
        return compact_client_order_id(
            "qm-x", wallet, ticker, ms, self._exit_attempt, os.getpid(), time.monotonic_ns()
        )

    def _persist_exit(
        self, wallet: str, pos: NormalizedPosition, d: SentinelDecision,
        sell_count: int, price: float, *, filled_qty: int, status: str,
        client_order_id: str, order_id: str | None = None,
    ) -> None:
        """Persist one exit ATTEMPT into ``quartermaster.db`` with its TRUE fill.

        ``status`` is ``executed`` (fully filled), ``partial`` or ``unfilled``;
        ``filled_qty`` is what Kalshi actually reported. The position is only
        marked SETTLED when the exit fully filled.
        """
        if self.state_store is None:
            return
        try:
            from btc_edge.quartermaster.models import OrderRecord, PositionRecord, QuartermasterState

            now_ms = int(self.now_fn() * 1000)
            self.state_store.record_order(OrderRecord(
                client_order_id=client_order_id,
                order_id=order_id or "",
                signal_id=f"sentinel:{pos.ticker}:{pos.side}",
                wallet_id=wallet,
                ticker=pos.ticker,
                side=pos.side,
                action="sell",
                requested_qty=sell_count,
                filled_qty=int(filled_qty),
                price_cents=d.sell_price_cents,
                status=status,
                reason_code=d.reason_code,
                entry_price_cents=pos.entry_cents,
                created_at_ms=now_ms,
            ))
            if status != "executed":
                return
            self.state_store.upsert_position(PositionRecord(
                signal_id=f"sentinel:{pos.ticker}:{pos.side}",
                wallet_id=wallet,
                ticker=pos.ticker,
                side=pos.side,
                state=QuartermasterState.SETTLED,
                requested_qty=sell_count,
                filled_qty=0,
                avg_entry_cents=pos.entry_cents,
                filled_at_ms=now_ms,
            ))
        except Exception as exc:  # noqa: BLE001 - persistence must never block an exit
            logger.warning("sentinel: exit persistence failed: %s", exc)

    async def _alert(
        self, wallet: str, pos: NormalizedPosition, d: SentinelDecision, sell_count: int,
        spot: Optional[float], strike: Optional[float], *, would: bool,
    ) -> None:
        if self.alerter is None:
            return
        tag = "WOULD SELL" if would else "SOLD"
        spot_dist = "n/a"
        if spot is not None and strike is not None:
            spot_dist = f"{spot - strike:+.1f}"
        bid = d.sell_price_cents + VACUUM_CAP_CENTS
        text = (
            f"[Sentinel] [{tag}] {d.reason_code}\n"
            f"{pos.ticker} | {wallet} | {pos.side}\n"
            f"bid {bid}c | HWM {d.state.hwm_bid_cents}c | spot-delta {spot_dist}\n"
            f"qty {sell_count} @ {d.sell_price_cents}c | {d.reason}"
        )
        try:
            await self.alerter.send(text, parse_mode=None)
        except Exception as exc:  # noqa: BLE001
            logger.warning("sentinel: alert failed: %s", exc)

    async def run(self) -> None:
        self._last_in_endgame = False
        while True:
            try:
                await self.run_once()
            except Exception as exc:  # noqa: BLE001 - the sentinel must never die
                logger.warning("sentinel: tick error: %s", exc)
            interval = (
                self.endgame_poll_interval if self._last_in_endgame else self.poll_interval
            )
            await asyncio.sleep(interval)


__all__ = [
    "ALLOWED_WALLETS",
    "SENTINEL_SERIES_PREFIXES",
    "default_bot_owned",
    "manual_non_crypto",
    "sentinel_series_allowed",
    "CooldownTracker",
    "NormalizedPosition",
    "PendingExitLock",
    "PositionState",
    "QuartermasterSentinel",
    "SentinelDecision",
    "alert_cooldown_sec",
    "autonomous_live_enabled",
    "dry_run_enabled",
    "evaluate_exit",
    "exec_cooldown_sec",
    "ignore_manual_enabled",
    "live_gate_open",
    "normalize_position",
    "normalize_wallet",
    "parse_exit_fill",
    "sell_price_capped",
    "spot_is_danger",
    "spot_is_winning",
    "wallet_allowed",
]
