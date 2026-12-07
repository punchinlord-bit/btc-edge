"""Whale Position State Machine — deterministic per-ticker ledger + Fleet alerts.

Replaces the naive one-row-per-trade model with a proper per-ticker position
ledger (``whale_positions`` + ``whale_position_legs``) so partial fills debounce
into ONE clean fleet alert (VWAP), early exits realize PnL at sale time
(``CLOSED_EARLY``), an opposite-side re-entry within the flip window is a FULL
REVERSAL, and settlement only grades legs with ``open_contracts > 0``.
"""

from __future__ import annotations

import asyncio
import logging
import time
from collections.abc import Callable
from dataclasses import dataclass, field
from typing import Any

logger = logging.getLogger(__name__)

#: Fill debounce window — partial fills within this many seconds emit ONE alert.
FILL_DEBOUNCE_SEC = 1.5

#: Flip window — an opposite-side re-entry within this many seconds of closing the
#: previous side on the same ticker is classified a FULL REVERSAL (flip).
FLIP_WINDOW_SEC = 120.0

#: Position states.
STATE_FLAT = "FLAT"
STATE_LONG_YES = "LONG_YES"
STATE_LONG_NO = "LONG_NO"

#: Leg statuses.
LEG_OPEN = "OPEN"
LEG_CLOSED_EARLY = "CLOSED_EARLY"
LEG_SETTLED = "SETTLED"

#: Kalshi taker fee coefficient (parabolic p*(1-p)).
KALSHI_TAKER_FEE_RATE = 0.07

SCHEMA = """
CREATE TABLE IF NOT EXISTS whale_positions (
    ticker TEXT PRIMARY KEY,
    state TEXT NOT NULL DEFAULT 'FLAT',
    entry_vwap INTEGER NOT NULL DEFAULT 0,
    total_contracts INTEGER NOT NULL DEFAULT 0,
    total_cost_cents INTEGER NOT NULL DEFAULT 0,
    last_updated_at REAL NOT NULL
);
CREATE TABLE IF NOT EXISTS whale_position_legs (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    ticker TEXT NOT NULL,
    side TEXT NOT NULL,
    entry_vwap INTEGER NOT NULL DEFAULT 0,
    entry_contracts INTEGER NOT NULL DEFAULT 0,
    open_contracts INTEGER NOT NULL DEFAULT 0,
    total_cost_cents INTEGER NOT NULL DEFAULT 0,
    status TEXT NOT NULL DEFAULT 'OPEN',
    closed_at REAL,
    realized_pnl REAL,
    exit_vwap INTEGER,
    whale_signal_id TEXT NOT NULL DEFAULT '',
    created_at REAL NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_whale_legs_open ON whale_position_legs(ticker, status);
"""


# --- pure PnL math -----------------------------------------------------------

def _entry_fee(entry_cents: int, contracts: int) -> float:
    p = max(0.0, min(1.0, int(entry_cents) / 100.0))
    return KALSHI_TAKER_FEE_RATE * p * (1.0 - p) * contracts


def realized_exit_pnl(entry_cents: int, exit_cents: int, contracts: int) -> float:
    """Realized PnL (USD) on an early exit — gross ``(exit - entry) * contracts``.

    Matches the Fleet alert spec: ``SOLD DOWN @ 76c (+$14.37)`` for a 479-ct exit
    from 73c to 76c (479 * 0.03 = $14.37). Fees are surfaced separately so the
    headline stays the clean "what the desk locked in" figure.
    """
    return round((int(exit_cents) - int(entry_cents)) * int(contracts) / 100.0, 2)


def settlement_pnl(entry_cents: int, contracts: int, won: bool) -> float:
    """Settlement PnL (USD): win -> $1.00/ct, lose -> $0.00, net of entry fee."""
    p_entry = int(entry_cents) / 100.0
    entry_fee = _entry_fee(entry_cents, contracts)
    if won:
        return round(contracts * 1.0 - contracts * p_entry - entry_fee, 2)
    return round(-contracts * p_entry - entry_fee, 2)


def aggregate_fills(fills: list[dict[str, Any]]) -> tuple[int, int]:
    """Aggregate partial fills into ``(total_qty, vwap_cents)``."""
    total_qty = 0
    total_cost = 0
    for f in fills:
        qty = int(f.get("qty", 0) or 0)
        price = int(f.get("price_cents", 0) or 0)
        total_qty += qty
        total_cost += qty * price
    if total_qty <= 0:
        return 0, 0
    return total_qty, int(round(total_cost / total_qty))


def scale_in_vwap(old_qty: int, old_entry: int, new_qty: int, new_entry: int) -> tuple[int, int]:
    """Blend a scale-in into ``(total_qty, blended_vwap_cents)``."""
    qty = old_qty + new_qty
    if qty <= 0:
        return 0, 0
    return qty, int(round((old_qty * old_entry + new_qty * new_entry) / qty))


def side_label(side: Any) -> str:
    return "GO UP" if str(side).strip().lower() in ("yes", "up") else "GO DOWN"


def sold_label(side: Any) -> str:
    return "🟢 SOLD UP" if str(side).strip().lower() in ("yes", "up") else "🔴 SOLD DOWN"


def bought_label(side: Any) -> str:
    return "🟢 UP" if str(side).strip().lower() in ("yes", "up") else "🔴 DOWN"


def tactical_reason(entry_cents: int, exit_cents: int, new_side: str) -> str:
    """A structured Kraken tactical explanation for the flip (feed for the
    commentary engine). Deterministic on the price move + target side."""
    if exit_cents > entry_cents:
        base = "locking profit on the closed leg"
    elif exit_cents < entry_cents:
        base = "cutting losses on a broken thesis"
    else:
        base = "scratching the closed leg"
    new = str(new_side).strip().lower()
    if new in ("yes", "up"):
        return f"{base}; orderbook imbalance flipped bullish — rotating to UP"
    return f"{base}; momentum shifted bearish — rotating to DOWN"


# --- alert formatters --------------------------------------------------------

def format_new_pick(*, ticker: str, side: str, entry_cents: int, theo_wager: float,
                    theo_contracts: int, tier: str) -> str:
    """Standard Kraken NEW PICK card (pick-first layout)."""
    dot = "🟢" if side_label(side) == "GO UP" else "🔴"
    tf = "1H" if ("KXBTCD" in ticker or "60M" in ticker) else "15M"
    return "\n".join([
        "⚡️ KRAKEN — NEW PICK",
        "━━━━━━━━━━━━━━━━━━━━━",
        f"{dot} {side_label(side)} · {tf}",
        f"💰 {int(entry_cents)}¢ entry",
        f"📈 {ticker}",
        "━━━━━━━━━━━━━━━━━━━━━",
        f"🎯 ${float(theo_wager):,.0f} wager · {int(theo_contracts)} cts",
        str(tier),
    ])


def format_position_sold(*, ticker: str, side: str, entry_cents: int, exit_cents: int,
                         pnl: float, remaining: int, urgency: str) -> str:
    """FLEET PAY ATTENTION — POSITION SOLD card (early exit realization)."""
    pnl_s = f"+${pnl:,.2f}" if pnl >= 0 else f"-${abs(pnl):,.2f}"
    tf = "1H" if ("KXBTCD" in ticker or "60M" in ticker) else "15M"
    exit_line = f"💰 {int(entry_cents)}¢ → {int(exit_cents)}¢"
    if remaining > 0:
        exit_line += f" (partial — {remaining} cts remain)"
    return "\n".join([
        "🏴‍☠️ FLEET PAY ATTENTION — POSITION SOLD",
        "━━━━━━━━━━━━━━━━━━━━━",
        f"{sold_label(side)} · {tf}",
        exit_line,
        f"📈 {ticker}",
        "━━━━━━━━━━━━━━━━━━━━━",
        f"💵 Realized PnL {pnl_s}",
        f"⚓ {urgency}",
    ])


def format_full_reversal(*, ticker: str, closed_side: str, exit_cents: int, pnl: float,
                         new_side: str, entry_cents: int, theo_wager: float,
                         theo_contracts: int, reason: str) -> str:
    """High-priority Pirate Fleet FULL REVERSAL alert."""
    pnl_s = f"+${pnl:,.2f}" if pnl >= 0 else f"-${abs(pnl):,.2f}"
    tf = "1H" if ("KXBTCD" in ticker or "60M" in ticker) else "15M"
    return "\n".join([
        "🏴‍☠️💀 BARBOSSA — THE PIRATE OVERLORD: 🚨 FLEET PAY ATTENTION — FULL REVERSAL!",
        "━━━━━━━━━━━━━━━━━━━━━",
        f"🔄 {sold_label(closed_side)} @ {int(exit_cents)}¢ ({pnl_s})",
        f"⚔️ BOUGHT {bought_label(new_side)} @ {int(entry_cents)}¢ · {tf}",
        f"📈 {ticker}",
        "━━━━━━━━━━━━━━━━━━━━━",
        f"🎯 ${float(theo_wager):,.0f} wager · {int(theo_contracts)} cts",
        "🏴‍☠️ WHALE FLIPPED SIDES — ADJUST POSITIONS NOW!",
        f"🧭 {reason}",
    ])


def format_whipsaw(*, ticker: str, reversals: int) -> str:
    """WHIPSAW CHOP DETECTED — the fleet exits to cash (no 3rd-leg re-entry)."""
    tf = "1H" if ("KXBTCD" in ticker or "60M" in ticker) else "15M"
    return "\n".join([
        "⚠️ WHIPSAW CHOP DETECTED — FLEET EXITING TO CASH",
        "━━━━━━━━━━━━━━━━━━━━━",
        f"📈 {ticker} · {tf}",
        f"🔄 {int(reversals)} intra-candle reversals — spread/fee churn detected",
        "🏴‍☠️ Standing down the 3rd leg to protect the bankroll.",
    ])


@dataclass(slots=True)
class LedgerEvent:
    """A single state-machine emission the listener routes to Telegram/fan-out."""

    kind: str  # "new_pick" | "scale_in" | "position_sold" | "full_reversal" | "settled"
    ticker: str
    side: str
    text: str
    meta: dict[str, Any] = field(default_factory=dict)


def side_to_state(side: str) -> str:
    return STATE_LONG_YES if str(side).strip().lower() in ("yes", "up") else STATE_LONG_NO


class WhalePositionLedger:
    """Async per-ticker position state machine backed by aiosqlite (WAL)."""

    def __init__(
        self,
        *,
        db_path: str,
        now_fn: Callable[[], float] | None = None,
        debounce_sec: float = FILL_DEBOUNCE_SEC,
        flip_window_sec: float = FLIP_WINDOW_SEC,
        emit: Callable[[LedgerEvent], Any] | None = None,
    ) -> None:
        self.db_path = db_path
        self._now = now_fn or time.time
        self.debounce_sec = debounce_sec
        self.flip_window_sec = flip_window_sec
        self.emit = emit
        self._conn: Any = None
        self._buffer: dict[tuple[str, str, str], list[dict[str, Any]]] = {}
        self._flush_task: asyncio.Task | None = None
        #: Last exit per ticker -> (side, ts) for flip detection.
        self._last_exit: dict[str, dict[str, Any]] = {}
        #: Intra-candle reversal count per ticker (anti-whipsaw: max 1 reversal).
        self._reversal_count: dict[str, int] = {}

    async def init(self) -> None:
        import os

        import aiosqlite

        os.makedirs(os.path.dirname(self.db_path) or ".", exist_ok=True)
        self._conn = await aiosqlite.connect(self.db_path)
        self._conn.row_factory = aiosqlite.Row
        await self._conn.execute("PRAGMA journal_mode=WAL")
        await self._conn.execute("PRAGMA synchronous=NORMAL")
        await self._conn.executescript(SCHEMA)
        await self._conn.commit()

    async def close(self) -> None:
        if self._conn is not None:
            await self._conn.close()
            self._conn = None

    def _c(self):
        if self._conn is None:
            raise RuntimeError("WhalePositionLedger is not initialized")
        return self._conn

    async def hydrate_open(self, positions: list[dict[str, Any]]) -> int:
        """Load open positions into the ledger WITHOUT emitting alerts.

        ``positions`` is a list of ``{ticker, side, qty, entry_cents}``. Used at
        startup so a mid-candle restart never loses track of an active position.
        Returns the number of legs hydrated.
        """
        n = 0
        for p in positions:
            ticker = str(p.get("ticker") or "").strip()
            side = str(p.get("side") or "").strip().lower()
            qty = int(p.get("qty") or p.get("entry_contracts") or 0)
            entry = int(p.get("entry_cents") or p.get("entry_vwap") or 0)
            if not ticker or side not in ("yes", "no") or qty <= 0:
                continue
            await self._c().execute(
                "INSERT INTO whale_position_legs (ticker, side, entry_vwap, entry_contracts, "
                "open_contracts, total_cost_cents, status, created_at) "
                "VALUES (?,?,?,?,?,?,?,?)",
                (ticker, side, entry, qty, qty, qty * entry, LEG_OPEN, self._now()),
            )
            await self._c().commit()
            await self._upsert_state(ticker, side_to_state(side), entry, qty, qty * entry)
            n += 1
        return n

    # -- fill intake + debounce ------------------------------------------------
    async def on_fill(self, ticker: str, side: str, action: str, qty: int,
                      price_cents: int, fill_id: str = "") -> None:
        if not ticker or side not in ("yes", "no") or action not in ("buy", "sell"):
            return
        key = (ticker, side, action)
        self._buffer.setdefault(key, []).append({
            "qty": int(qty), "price_cents": int(price_cents), "fill_id": fill_id,
        })
        self._schedule_flush()

    def _schedule_flush(self) -> None:
        if self._flush_task is None or self._flush_task.done():
            self._flush_task = asyncio.create_task(self._flush_after_delay())

    async def _flush_after_delay(self) -> None:
        await asyncio.sleep(self.debounce_sec)
        await self.flush_buffer()

    async def flush_buffer(self) -> list[LedgerEvent]:
        buffered, self._buffer = self._buffer, {}
        events: list[LedgerEvent] = []
        for (ticker, side, action), fills in buffered.items():
            qty, vwap = aggregate_fills(fills)
            if qty <= 0:
                continue
            fill_id = next((f["fill_id"] for f in fills if f.get("fill_id")), "")
            ev = await self._apply(ticker, side, action, qty, vwap, fill_id)
            if ev is not None:
                events.append(ev)
        return events

    # -- state machine ---------------------------------------------------------
    async def _apply(self, ticker: str, side: str, action: str, qty: int,
                     price_cents: int, fill_id: str) -> LedgerEvent | None:
        if action == "sell":
            return await self._apply_sell(ticker, side, qty, price_cents)
        return await self._apply_buy(ticker, side, qty, price_cents, fill_id)

    async def _get_state(self, ticker: str) -> dict[str, Any]:
        cur = await self._c().execute("SELECT * FROM whale_positions WHERE ticker=?", (ticker,))
        r = await cur.fetchone()
        if r is None:
            return {"ticker": ticker, "state": STATE_FLAT, "entry_vwap": 0,
                    "total_contracts": 0, "total_cost_cents": 0}
        return dict(r)

    async def _get_open_leg(self, ticker: str, side: str) -> dict[str, Any] | None:
        cur = await self._c().execute(
            "SELECT * FROM whale_position_legs WHERE ticker=? AND side=? AND status='OPEN' "
            "ORDER BY id DESC LIMIT 1", (ticker, side),
        )
        r = await cur.fetchone()
        return dict(r) if r else None

    async def _upsert_state(self, ticker: str, state: str, entry_vwap: int,
                            total_contracts: int, total_cost_cents: int) -> None:
        await self._c().execute(
            "INSERT INTO whale_positions (ticker, state, entry_vwap, total_contracts, "
            "total_cost_cents, last_updated_at) VALUES (?,?,?,?,?,?) "
            "ON CONFLICT(ticker) DO UPDATE SET state=excluded.state, "
            "entry_vwap=excluded.entry_vwap, total_contracts=excluded.total_contracts, "
            "total_cost_cents=excluded.total_cost_cents, last_updated_at=excluded.last_updated_at",
            (ticker, state, entry_vwap, total_contracts, total_cost_cents, self._now()),
        )
        await self._c().commit()

    async def _apply_buy(self, ticker: str, side: str, qty: int, price_cents: int,
                         fill_id: str) -> LedgerEvent | None:
        state = await self._get_state(ticker)
        now = self._now()

        # Flip detection: an opposite-side buy shortly after an exit on the same
        # ticker is a FULL REVERSAL.
        last_exit = self._last_exit.get(ticker)
        if last_exit and state["state"] == STATE_FLAT:
            exit_side = last_exit.get("side")
            if exit_side != side and (now - float(last_exit.get("ts", 0.0))) <= self.flip_window_sec:
                return await self._apply_flip(ticker, side, qty, price_cents, last_exit, fill_id)

        existing = await self._get_open_leg(ticker, side)
        if existing is not None:
            # Scale-in on the SAME side.
            total_qty, blended = scale_in_vwap(
                int(existing["entry_contracts"]), int(existing["entry_vwap"]), qty, price_cents,
            )
            open_cts = int(existing["open_contracts"]) + qty
            await self._c().execute(
                "UPDATE whale_position_legs SET entry_contracts=?, open_contracts=?, "
                "entry_vwap=?, total_cost_cents=total_cost_cents + ? WHERE id=?",
                (total_qty, open_cts, blended, qty * price_cents, existing["id"]),
            )
            await self._c().commit()
            await self._upsert_state(ticker, side_to_state(side), blended, open_cts,
                                     int(state["total_cost_cents"]) + qty * price_cents)
            return self._evt("scale_in", ticker, side, "", meta={
                "entry_vwap": blended, "contracts": open_cts,
            })

        # Fresh entry.
        await self._c().execute(
            "INSERT INTO whale_position_legs (ticker, side, entry_vwap, entry_contracts, "
            "open_contracts, total_cost_cents, status, whale_signal_id, created_at) "
            "VALUES (?,?,?,?,?,?,?,?,?)",
            (ticker, side, price_cents, qty, qty, qty * price_cents, LEG_OPEN, fill_id, now),
        )
        await self._c().commit()
        await self._upsert_state(ticker, side_to_state(side), price_cents, qty, qty * price_cents)
        return self._evt("new_pick", ticker, side, "", meta={
            "entry_vwap": price_cents, "contracts": qty,
        })

    async def _apply_flip(self, ticker: str, side: str, qty: int, price_cents: int,
                          last_exit: dict[str, Any], fill_id: str) -> LedgerEvent | None:
        # Anti-whipsaw: allow ONE full reversal per 15M candle. A second reversal
        # on the same ticker (intra_candle_reversals >= 2) exits to FLAT (cash)
        # and does NOT re-enter the 3rd leg, so users aren't ground by spread/fee.
        already = self._reversal_count.get(ticker, 0)
        if already >= 1:
            await self._upsert_state(ticker, STATE_FLAT, 0, 0, 0)
            return self._evt("whipsaw", ticker, side, "", meta={"reversals": already + 1})
        self._reversal_count[ticker] = already + 1

        closed_side = last_exit.get("side")
        exit_cents = int(last_exit.get("exit_cents", 0))
        pnl = float(last_exit.get("pnl", 0.0))
        now = self._now()
        await self._c().execute(
            "INSERT INTO whale_position_legs (ticker, side, entry_vwap, entry_contracts, "
            "open_contracts, total_cost_cents, status, whale_signal_id, created_at) "
            "VALUES (?,?,?,?,?,?,?,?,?)",
            (ticker, side, price_cents, qty, qty, qty * price_cents, LEG_OPEN, fill_id, now),
        )
        await self._c().commit()
        await self._upsert_state(ticker, side_to_state(side), price_cents, qty, qty * price_cents)
        reason = tactical_reason(int(last_exit.get("entry_cents", 0)), exit_cents, side)
        return self._evt("full_reversal", ticker, side, "", meta={
            "closed_side": closed_side, "exit_cents": exit_cents, "pnl": pnl,
            "entry_vwap": price_cents, "contracts": qty, "reason": reason,
        })

    async def _apply_sell(self, ticker: str, side: str, qty: int, exit_cents: int) -> LedgerEvent | None:
        leg = await self._get_open_leg(ticker, side)
        if leg is None:
            return None
        sold = min(qty, int(leg["open_contracts"]))
        if sold <= 0:
            return None
        remaining = int(leg["open_contracts"]) - sold
        entry_cents = int(leg["entry_vwap"])
        pnl = realized_exit_pnl(entry_cents, exit_cents, sold)
        now = self._now()

        if remaining <= 0:
            await self._c().execute(
                "UPDATE whale_position_legs SET open_contracts=0, status=?, closed_at=?, "
                "realized_pnl=?, exit_vwap=? WHERE id=?",
                (LEG_CLOSED_EARLY, now, pnl, exit_cents, leg["id"]),
            )
            await self._c().commit()
            await self._upsert_state(ticker, STATE_FLAT, 0, 0, 0)
            self._last_exit[ticker] = {
                "side": side, "ts": now, "exit_cents": exit_cents, "pnl": pnl,
                "entry_cents": entry_cents,
            }
            urgency = "LOCKING PROFIT" if pnl >= 0 else "CUTTING LOSSES"
            return self._evt("position_sold", ticker, side, "", meta={
                "entry_vwap": entry_cents, "exit_cents": exit_cents, "pnl": pnl,
                "remaining": 0, "urgency": urgency,
            })

        await self._c().execute(
            "UPDATE whale_position_legs SET open_contracts=? WHERE id=?", (remaining, leg["id"]),
        )
        await self._c().commit()
        await self._upsert_state(ticker, side_to_state(side), entry_cents, remaining,
                                 int(leg["total_cost_cents"]) - sold * entry_cents)
        return self._evt("position_sold", ticker, side, "", meta={
            "entry_vwap": entry_cents, "exit_cents": exit_cents, "pnl": pnl,
            "remaining": remaining, "urgency": "PARTIAL EXIT",
        })

    # -- settlement ------------------------------------------------------------
    async def on_settlement(self, ticker: str, winning_side: str) -> list[LedgerEvent]:
        """Grade ONLY legs with open_contracts > 0; skip CLOSED_EARLY legs."""
        cur = await self._c().execute(
            "SELECT * FROM whale_position_legs WHERE ticker=? AND status='OPEN' AND open_contracts > 0",
            (ticker,),
        )
        events: list[LedgerEvent] = []
        win = str(winning_side).strip().lower() in ("yes", "up")
        for leg in await cur.fetchall():
            leg = dict(leg)
            side = leg["side"]
            won = (side == "yes") == win
            pnl = settlement_pnl(int(leg["entry_vwap"]), int(leg["open_contracts"]), won)
            await self._c().execute(
                "UPDATE whale_position_legs SET open_contracts=0, status=?, closed_at=?, "
                "realized_pnl=? WHERE id=?",
                (LEG_SETTLED, self._now(), pnl, leg["id"]),
            )
            await self._c().commit()
            events.append(self._evt("settled", ticker, side, "", meta={
                "entry_vwap": int(leg["entry_vwap"]), "contracts": int(leg["open_contracts"]),
                "won": won, "pnl": pnl,
            }))
        remaining = await self._c().execute(
            "SELECT COUNT(*) FROM whale_position_legs "
            "WHERE ticker=? AND status='OPEN' AND open_contracts > 0",
            (ticker,),
        )
        if (await remaining.fetchone())[0] == 0:
            await self._upsert_state(ticker, STATE_FLAT, 0, 0, 0)
        return events

    def _evt(self, kind: str, ticker: str, side: str, text: str, *, meta: dict[str, Any]) -> LedgerEvent:
        ev = LedgerEvent(kind=kind, ticker=ticker, side=side, text=text, meta=meta)
        if self.emit is not None:
            try:
                self.emit(ev)
            except Exception as exc:  # noqa: BLE001 - an emit failure must never break the ledger
                logger.warning("whale ledger emit failed: %s", exc)
        return ev


__all__ = [
    "FLIP_WINDOW_SEC",
    "FILL_DEBOUNCE_SEC",
    "LEG_CLOSED_EARLY",
    "LEG_OPEN",
    "LEG_SETTLED",
    "LedgerEvent",
    "STATE_FLAT",
    "STATE_LONG_NO",
    "STATE_LONG_YES",
    "WhalePositionLedger",
    "aggregate_fills",
    "format_full_reversal",
    "format_new_pick",
    "format_position_sold",
    "format_whipsaw",
    "realized_exit_pnl",
    "scale_in_vwap",
    "settlement_pnl",
    "side_label",
    "tactical_reason",
]



