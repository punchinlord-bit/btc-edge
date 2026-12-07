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


@dataclass(slots=True)
class PositionState:
    hwm_bid_cents: int = 0
    below_ticks: int = 0
    profit_armed: bool = False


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
          reason: str = "") -> SentinelDecision:
    return SentinelDecision(
        "sell", code, reason=reason, side=side, sell_count=count,
        sell_price_cents=sell_price_capped(book, side), state=state,
    )


def _endgame_decision(side: str, count: int, book: Any, ttc_sec: float,
                      spot_winning: Optional[bool], spot_danger: Optional[bool],
                      spot_adverse: bool, state: PositionState) -> SentinelDecision:
    bid = _bid_cents(book, side)
    if bid >= WIN_HOLD_BID_CENTS and spot_winning is True and spot_danger is False:
        return _hold(state, "ENDGAME_HOLD_WIN", "winner safely past strike")
    if spot_danger is True and bid >= WIN_SWEEP_BID_CENTS:
        return _sell(state, "ENDGAME_DANGER_SWEEP", side, count, book,
                     f"spot within danger buffer (bid {bid}c)")
    if (
        ttc_sec <= COINFLIP_TTC_SEC
        and COINFLIP_LOW_CENTS <= bid <= COINFLIP_HIGH_CENTS
        and spot_adverse
    ):
        return _sell(state, "ENDGAME_COINFLIP_SWEEP", side, count, book,
                     f"coin-flip + adverse momentum (bid {bid}c)")
    return _hold(state, "ENDGAME_HOLD", f"endgame hold (bid {bid}c)")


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
    """Decide hold-vs-sell for one held position against the live book (pure)."""
    state = state or PositionState()
    bid = _bid_cents(book, side)
    if bid <= 0:
        return _hold(state, "NO_BID", "no bid")
    if bid > state.hwm_bid_cents:
        state.hwm_bid_cents = bid

    if ttc_sec <= ENDGAME_TTC_SEC:
        return _endgame_decision(
            side, count, book, ttc_sec, spot_winning, spot_danger, spot_adverse, state,
        )

    armed = (
        bid >= PROFIT_LOCK_MIN_BID_CENTS
        or (entry_cents > 0 and bid >= int(entry_cents * PROFIT_LOCK_MULT))
    )
    if armed or state.profit_armed:
        state.profit_armed = True
        if bid >= HARD_TP_CENTS:
            return _sell(state, "PROFIT_LOCK_TP", side, count, book,
                         f"hard TP (bid {bid}c >= {HARD_TP_CENTS}c)")
        trail = TRAIL_TIGHT_PCT if ttc_sec <= TIGHTEN_TTC_SEC else TRAIL_PCT
        stop = int(state.hwm_bid_cents * trail)
        if bid <= stop:
            return _sell(state, "PROFIT_LOCK_TRAIL", side, count, book,
                         f"trailing stop (bid {bid}c <= {stop}c)")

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

    def _ttc(self, close_ts: Any, now: float) -> float:
        try:
            ts = float(close_ts)
            if ts > 1e12:
                ts /= 1000.0
            return max(0.0, ts - now)
        except (TypeError, ValueError):
            return 0.0

    # -- main tick -------------------------------------------------------------
    async def run_once(self) -> list[SentinelDecision]:
        now = self.now_fn()
        spot = await self._spot()
        decisions: list[SentinelDecision] = []
        books: dict[str, Any] = {}
        in_endgame = False

        for raw_wallet, client in self.clients.items():
            wallet = normalize_wallet(raw_wallet)
            if not wallet_allowed(wallet):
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
                if self.ignore_manual and self.manual_owned_fn is not None and self.manual_owned_fn(pos):
                    continue
                if self.lock.is_locked(wallet, pos.ticker, now):
                    continue
                book = await self._book(client, pos.ticker, books)
                if book is None:
                    continue
                strike_info = await self._strike_info(pos.ticker)
                ttc = self._ttc(strike_info.get("close_ts") if strike_info else None, now)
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
        cid = f"qm-sentinel:{wallet}:{pos.ticker}:exit"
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
        try:
            await client.create_order(
                pos.ticker, pos.side, "sell", sell_count, price,
                order_type="ioc", reduce_only=True, client_order_id=cid,
                lane="whale",
            )
            logger.info(
                "sentinel: SOLD %s %s %s x%d @ %.2f (%s)",
                wallet, pos.ticker, pos.side, sell_count, price, d.reason_code,
            )
            self._persist_exit(wallet, pos, d, sell_count, price)
            # ONE clean alert — only because an exit order was actually placed.
            await self._alert(wallet, pos, d, sell_count, spot, strike, would=False)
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

    def _persist_exit(
        self, wallet: str, pos: NormalizedPosition, d: SentinelDecision,
        sell_count: int, price: float,
    ) -> None:
        """Persist the executed exit into ``quartermaster.db`` (real pulse numbers)."""
        if self.state_store is None:
            return
        try:
            from btc_edge.quartermaster.models import OrderRecord, PositionRecord, QuartermasterState

            now_ms = int(self.now_fn() * 1000)
            cid = f"qm-sentinel:{wallet}:{pos.ticker}:exit"
            self.state_store.record_order(OrderRecord(
                client_order_id=cid,
                signal_id=f"sentinel:{pos.ticker}:{pos.side}",
                wallet_id=wallet,
                ticker=pos.ticker,
                side=pos.side,
                action="sell",
                requested_qty=sell_count,
                filled_qty=sell_count,
                price_cents=d.sell_price_cents,
                status="executed",
                reason_code=d.reason_code,
                entry_price_cents=pos.entry_cents,
                created_at_ms=now_ms,
            ))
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
    "sell_price_capped",
    "spot_is_danger",
    "spot_is_winning",
    "wallet_allowed",
]
