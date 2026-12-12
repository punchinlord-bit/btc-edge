"""Kraken — real-time manual Kalshi trade listener -> theoretical scaling -> Telegram.

Mirrors MANUAL phone/laptop Kalshi fills (NOT bot orders) into a Sparrow-style
$150/$300/$450 theoretical ledger and posts clean cards to Telegram topic 849,
plus premium "Private Trading Desk" copy to the @btcpearlblk channel.

All decision math is in PURE, deterministic functions so it is unit-testable
without a network or WebSocket. The ``SquidListener`` wires those functions to the
Kalshi feed and the Telegram transport. (The ``Squid`` class/DB names are kept
for backward-compatibility; the user-facing product name is **Kraken**.)
"""

from __future__ import annotations

import asyncio
import hashlib
import logging
import math
import time
from collections.abc import Callable
from typing import Any

from btc_edge.discord_mirror import ledger_dedup_key
from btc_edge.squid.kraken_mode import is_kraken_mode_enabled
from btc_edge.squid.rough_seas import observe_rough_seas

logger = logging.getLogger(__name__)

# Lazy process-level dedup store shared with the Discord ledger backfill/mirror.
_LEDGER_STORE: Any = None


def _ledger_store() -> Any:
    """Lazy ``MirroredMessageStore`` for ledger dedup (shared with the backfill)."""
    global _LEDGER_STORE
    if _LEDGER_STORE is None:
        from btc_edge.discord_mirror import MirroredMessageStore

        _LEDGER_STORE = MirroredMessageStore()
    return _LEDGER_STORE


def _as_epoch(value: Any) -> float | None:
    """Coerce an epoch number / numeric string to ``float``; else ``None``."""
    if value is None or value == "":
        return None
    try:
        return float(value)
    except (TypeError, ValueError):
        return None

# Bot-order prefixes: any client_order_id / order_id starting with these belongs
# to an automated lane (Shark / Quartermaster / KingsPicks) and is IGNORED (it is
# not a manual play). ``ai_v3_`` is the deterministic prefix minted by
# ``idempotent_client_order_id`` for EVERY bot lane (KingsPicks ``dual_executor``,
# Shark ``fanout``, and the 15m ``trading_loop``); ``kp-``/``bp-`` are defensive
# KingsPicks/Black-Pearl variants in case a lane switches to an explicit tag.
BOT_ORDER_PREFIXES = (
    "ai_v3_",
    "shark_",
    "qm_",
    "qm-",
    "qm:",
    "ws-",
    "kp-",
    "kp_",
    "bp-",
    "bp_",
)

# Local SQLite bot-order tables used for the SECOND defense layer (exchange
# ``order_id`` lookup). Even if a bot fill's ``client_order_id`` lacked a
# recognizable prefix (or a write race dropped it from the payload), a fill whose
# ``order_id`` already exists in one of these tables is still excluded.
# Each entry: (source_label, db_path, table, order_id_column, client_order_id_column)
BOT_ORDER_TABLES = (
    ("quartermaster", "data/quartermaster.db", "qm_orders", "order_id", "client_order_id"),
    ("kingspicks", "data/kings_picks_grader.db", "kings_trades", "order_id", None),
)

# Theoretical conviction tiers (Sparrow's Treasure Tally parity).
TIER_1U = ("1U", 150.0)
TIER_2U = ("2U", 300.0)
TIER_3U = ("3U", 450.0)

# Partial-fill buffer window (seconds) before emitting ONE aggregated alert.
FILL_BUFFER_SEC = 2.0

# Kalshi taker fee coefficient (parabolic p*(1-p)).
KALSHI_TAKER_FEE_RATE = 0.07


def is_bot_order(client_order_id: Any = None, order_id: Any = None) -> bool:
    """True when a fill's order identifiers belong to a bot (not a manual play)."""
    for raw in (client_order_id, order_id):
        if raw is None:
            continue
        text = str(raw).strip().lower()
        if text and any(text.startswith(p) for p in BOT_ORDER_PREFIXES):
            return True
    return False


def lookup_bot_order_source(
    order_id: Any = None,
    client_order_id: Any = None,
    *,
    table_specs: tuple[tuple[str, str, str, str, str | None], ...] = BOT_ORDER_TABLES,
) -> str | None:
    """Return the bot source label if the fill's exchange ``order_id`` (or
    ``client_order_id``) already exists in a local SQLite bot-order table, else
    ``None``.

    This is the SECOND defense layer (after the prefix check): even a fill whose
    ``client_order_id`` carries no recognizable prefix is excluded when its
    ``order_id`` was already recorded by a bot lane. Fails OPEN (returns ``None``)
    on any missing/corrupt table so a DB hiccup never blocks a genuine manual pick.
    """
    oid = str(order_id or "").strip()
    cid = str(client_order_id or "").strip()
    if not oid and not cid:
        return None
    import os
    import sqlite3

    for source, path, table, oid_col, cid_col in table_specs:
        if not os.path.exists(path):
            continue
        try:
            con = sqlite3.connect(f"file:{path}?mode=ro", uri=True)
        except Exception:  # noqa: BLE001 - a missing/corrupt table must not break Kraken
            continue
        try:
            if oid and oid_col:
                if con.execute(
                    f"SELECT 1 FROM {table} WHERE {oid_col}=? LIMIT 1", (oid,)
                ).fetchone():
                    return source
            if cid and cid_col:
                if con.execute(
                    f"SELECT 1 FROM {table} WHERE {cid_col}=? LIMIT 1", (cid,)
                ).fetchone():
                    return source
        except Exception:  # noqa: BLE001 - a bad table/column must not break Kraken
            continue
        finally:
            con.close()
    return None


#: Fill origin classification — the POSITIVE manual-pick gate. A fill renders as
#: a ``KRAKEN MANUAL PICK`` card ONLY when its origin is ``manual_kraken``. Any bot
#: / automated King whale pick is classified ``bot`` and filtered before it can
#: reach the manual lobby or the copy-bot fanout.
ORIGIN_MANUAL_KRAKEN = "manual_kraken"
ORIGIN_BOT = "bot"
ORIGIN_UNKNOWN = "unknown"


def classify_kraken_origin(
    client_order_id: Any = None,
    order_id: Any = None,
    *,
    bot_order_lookup: Callable[..., Any] | None = None,
) -> str:
    """Classify a fill's origin.

    ``manual_kraken`` ONLY when the fill carries no bot marker (no ``ai_v3_`` /
    ``shark_`` / ``qm_`` / ``kp-`` / ``bp-`` prefix AND no local bot-order table
    hit). A bot / automated King whale pick (``KXBTC15M`` / ``KXBTCD``) returns
    ``bot`` and must never render as a manual Kraken pick. A missing/unrecognizable
    identifier returns ``unknown`` (also filtered — fail closed, not open).
    """
    if is_bot_order(client_order_id, order_id):
        return ORIGIN_BOT
    if bot_order_lookup is not None:
        try:
            source = bot_order_lookup(order_id, client_order_id)
        except Exception:  # noqa: BLE001 - a lookup failure must fail closed
            source = "lookup_error"
        if source:
            return ORIGIN_BOT
    # No bot marker at all -> this is a genuine manual Kraken pick.
    if client_order_id is None and order_id is None:
        return ORIGIN_UNKNOWN
    return ORIGIN_MANUAL_KRAKEN


def normalize_kalshi_fill(raw: dict[str, Any]) -> dict[str, Any]:
    """Normalize a Kalshi ``/portfolio/fills`` row into the ``handle_fill`` shape.

    Kalshi's fill object uses ``*_price_dollars`` (0..1 STRINGS), ``count_fp`` (a
    fixed-point STRING) and ``fill_id``/``trade_id`` for dedup — NOT the legacy
    integer-cent ``yes_price``/``no_price`` and ``count`` fields that an older API
    revision used. This bridges the real payload into the dollar ``price`` /
    integer ``count`` shape ``handle_fill`` expects, so the REST feed and the
    WebSocket feed share one listener.
    """
    side = str(raw.get("side") or raw.get("outcome_side") or "yes").strip().lower()
    # Side-appropriate price: a NO fill is priced off ``no_price_dollars``, a YES
    # off ``yes_price_dollars``. Fall back to the legacy integer-cent fields.
    raw_p = raw.get("no_price_dollars" if side == "no" else "yes_price_dollars")
    if raw_p is None:
        raw_p = raw.get("no_price" if side == "no" else "yes_price")
    if raw_p is None:
        raw_p = raw.get("yes_price_dollars" if side == "no" else "no_price_dollars")
    try:
        p = float(raw_p)
    except (TypeError, ValueError):
        p = 0.0
    if p > 1.5:  # integer cents -> dollars
        p = p / 100.0

    # Quantity: ``count_fp`` is a fixed-point STRING (e.g. "160.60").
    count_raw = raw.get("count_fp", raw.get("count"))
    try:
        count = int(float(count_raw))
    except (TypeError, ValueError):
        count = 0

    return {
        "ticker": str(raw.get("ticker") or raw.get("market_ticker") or "").strip(),
        "side": side,
        "action": str(raw.get("action") or "buy").strip().lower(),
        "price": max(0.0, min(1.0, p)),
        "count": count,
        "client_order_id": raw.get("client_order_id"),
        "order_id": raw.get("order_id"),
        "trade_id": str(raw.get("fill_id") or raw.get("trade_id") or raw.get("id") or ""),
        # Explicit origin classification (prefix check only — the full gate with the
        # bot-order table lookup runs in ``handle_fill`` via ``classify_kraken_origin``).
        "source": (
            ORIGIN_BOT
            if is_bot_order(raw.get("client_order_id"), raw.get("order_id"))
            else ORIGIN_MANUAL_KRAKEN
        ),
    }


def theoretical_tier(spend_usd: float) -> tuple[str, float]:
    """Map actual spend to a (tier_label, theoretical_wager) pair.

    * ``< $200``   -> ``1U`` -> ``$150``
    * ``$200-$499`` -> ``2U`` -> ``$300``
    * ``>= $500``  -> ``3U`` -> ``$450``
    """
    try:
        spend = float(spend_usd)
    except (TypeError, ValueError):
        spend = 0.0
    if spend < 200.0:
        return TIER_1U
    if spend < 500.0:
        return TIER_2U
    return TIER_3U


def kraken_stake(ticker: Any, side: Any, ts: Any, entry_cents: Any) -> tuple[str, int]:
    """Deterministic ``$150-$600`` stake (in ``$25`` steps) + a tier label.

    Mirrors the Treasure Tally's ``deterministic_stake`` hash approach (a stable
    SHA-256 of the pick identity) but on a tighter band so Kraken reads as a
    believable desk without oversized $750+ wagers. The same
    ``(ticker, side, ts, entry_cents)`` always maps to the same stake, so a
    re-broadcast never changes the wager.
    """
    try:
        t = int(float(ts))
    except (TypeError, ValueError):
        t = int(time.time())
    key = f"{ticker}|{side}|{t}|{entry_cents}"
    h = int(hashlib.sha256(key.encode()).hexdigest(), 16)
    ec = max(1, int(entry_cents))
    if ec < 40:
        lo, hi, tier = 150, 300, "🎯 LONGSHOT"
    elif ec <= 70:
        lo, hi, tier = 200, 450, "🥶 LOW EARNING"
    else:
        lo, hi, tier = 250, 600, "🔥 HIGH EARNING"
    steps = (hi - lo) // 25
    return tier, lo + (h % (steps + 1)) * 25


def theo_contracts_for(theo_wager: float, entry_cents: int) -> int:
    """``floor(theo_wager / (entry_cents / 100))`` — theoretical contract count."""
    price = max(1, int(entry_cents)) / 100.0
    return max(1, int(math.floor(float(theo_wager) / price)))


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
    cost = old_qty * old_entry + new_qty * new_entry
    return qty, int(round(cost / qty))


def _entry_fee(entry_cents: int, contracts: int) -> float:
    p = max(0.0, min(1.0, int(entry_cents) / 100.0))
    return KALSHI_TAKER_FEE_RATE * p * (1.0 - p) * contracts


def grade_exit_pnl(entry_cents: int, exit_cents: int, theo_contracts: int) -> float:
    """Realized theoretical PnL (USD) on an early exit, net of Kalshi taker fees."""
    p_entry = int(entry_cents) / 100.0
    p_exit = max(0.0, min(1.0, int(exit_cents) / 100.0))
    entry_fee = _entry_fee(entry_cents, theo_contracts)
    exit_fee = KALSHI_TAKER_FEE_RATE * p_exit * (1.0 - p_exit) * theo_contracts
    gross = theo_contracts * p_exit
    return round(gross - theo_contracts * p_entry - entry_fee - exit_fee, 2)


def grade_settlement_pnl(entry_cents: int, theo_contracts: int, won: bool) -> float:
    """Theoretical PnL (USD) on settlement (win -> $1.00/contract, lose -> $0.00)."""
    p_entry = int(entry_cents) / 100.0
    entry_fee = _entry_fee(entry_cents, theo_contracts)
    if won:
        return round(theo_contracts * 1.0 - theo_contracts * p_entry - entry_fee, 2)
    return round(-theo_contracts * p_entry - entry_fee, 2)


def _esc_html(value: Any) -> str:
    """HTML-escape a dynamic field for Telegram's ``parse_mode="HTML"``.

    The Kraken transport posts plain text today, but escaping here is defensive so
    a ``<``/``>``/``&`` in a ticker or price can never break a future HTML parse.
    """
    return (
        str(value)
        .replace("&", "&amp;")
        .replace("<", "&lt;")
        .replace(">", "&gt;")
    )


def kraken_timeframe(ticker: Any) -> str:
    """Resolve the Kraken timeframe tag (``15M`` vs ``1H``) from a ticker."""
    t = str(ticker or "").strip().upper()
    if "KXBTCD" in t or "60M" in t or "KXBTC1H" in t:
        return "1H"
    return "15M"


def format_entry_card(
    *, ticker: str, side: str, entry_cents: int, tier: str, theo_wager: float,
    theo_contracts: int, scale_in: bool = False, mode: str = "",
) -> str:
    """Kraken manual-pick ENTRY card — clean, pick-first, never Whale branding.

    The PICK side (YES/NO) is the headline so there is zero ambiguity about which
    side fired; wagers are the ``$150-$600`` band so the desk reads believable.
    """
    side_label = "GO UP" if str(side).strip().lower() in ("yes", "up") else "GO DOWN"
    dot = "🟢" if side_label == "GO UP" else "🔴"
    tf = kraken_timeframe(ticker)
    mode_tag = f" • {_esc_html(mode)}" if mode else ""
    cost = round(float(theo_wager), 2)
    title = "⚡️ KRAKEN — SCALE-IN" if scale_in else "⚡️ KRAKEN — NEW PICK"
    return "\n".join([
        title,
        "━━━━━━━━━━━━━━━━━━━━━",
        f"{dot} {side_label} · {tf}{mode_tag}",
        f"💰 {int(entry_cents)}¢ entry",
        f"📈 {_esc_html(ticker)}",
        "━━━━━━━━━━━━━━━━━━━━━",
        f"🎯 ${cost:,.0f} wager · {int(theo_contracts)} cts",
        f"{_esc_html(tier)}",
    ])


def format_exit_card(
    *, ticker: str, side: str, entry_cents: int, exit_cents: int, theo_pnl: float,
    stake: int, contracts: int, close_type: str = "early_exit",
    graded_at: float | None = None, mode: str = "",
) -> str:
    """Kraken SETTLEMENT card — pick-first, no misleading "WIN" verdict.

    The PnL line (``+$X`` / ``-$X``) is the verdict; we never stamp a headline
    "WIN"/"LOSS" because that reads as a guaranteed result.
    """
    side_label = "GO UP" if str(side).strip().lower() in ("yes", "up") else "GO DOWN"
    dot = "🟢" if side_label == "GO UP" else "🔴"
    tf = kraken_timeframe(ticker)
    mode_tag = f" • {_esc_html(mode)}" if mode else ""
    entry = max(1, int(entry_cents))
    contracts = max(1, int(contracts))
    stake = max(1, int(stake))
    ts = float(graded_at) if graded_at is not None else time.time()
    net = float(theo_pnl)

    if close_type == "settled":
        exit_label = "100¢" if net >= 0 else "0¢"
    else:
        exit_label = f"{max(0, int(exit_cents))}¢"

    if net > 0:
        pnl = f"+${net:,.2f}"
    elif net < 0:
        pnl = f"-${abs(net):,.2f}"
    else:
        pnl = "$0.00"

    return "\n".join([
        "⚡️ KRAKEN — SETTLED",
        "━━━━━━━━━━━━━━━━━━━━━",
        f"{dot} {side_label} · {tf}{mode_tag}",
        f"💰 {entry}¢ → {exit_label}",
        f"📈 {_esc_html(ticker)}",
        "━━━━━━━━━━━━━━━━━━━━━",
        f"🎯 ${stake:,.0f} wager · {contracts} cts",
        f"💵 {pnl}",
        f"🕒 {time.strftime('%b %d %I:%M %p ET', time.localtime(ts))}",
    ])


def format_flip_warning(
    *, ticker: str, timeframe: str, closed_side: str, exit_cents: int,
    locked_pnl: float, new_side: str, entry_cents: int, contracts: int,
) -> str:
    """High-visibility customer-facing warning for an autonomous PROFIT-LOCK FLIP.

    Distinct Kraken branding with a prominent ⚠️ header so customers immediately
    see their position flipped to lock profit.
    """
    closed = "GO UP" if str(closed_side).strip().lower() in ("yes", "up") else "GO DOWN"
    new = "GO UP" if str(new_side).strip().lower() in ("yes", "up") else "GO DOWN"
    tf = str(timeframe or kraken_timeframe(ticker)).upper()
    pnl = f"+${float(locked_pnl):.2f}" if float(locked_pnl) >= 0 else f"-${abs(float(locked_pnl)):.2f}"
    return "\n".join([
        "⚠️ AUTONOMOUS FLIP-BUY — PROFIT LOCKED",
        f"⚡ [KRAKEN • {tf} • PROFIT-LOCK FLIP]",
        f"🐙 Market: {_esc_html(ticker)} ({tf})",
        f"🔒 Closed leg: {closed} @ {int(exit_cents)}¢ — Locked PnL {pnl}",
        f"🔄 New leg: {new} @ {int(entry_cents)}¢ — {int(contracts)} cts",
        "Executed automatically by Kraken to protect profit and capture reversal.",
    ])


class SquidListener:
    """Background task that mirrors manual Kalshi fills into Kraken + Telegram."""

    def __init__(
        self,
        *,
        db: Any,
        kalshi_client: Any = None,
        send_telegram: Callable[..., Any] | None = None,
        chat_id: str = "",
        thread_id: str = "",
        now_fn: Callable[[], float] | None = None,
        buffer_sec: float = FILL_BUFFER_SEC,
        premium_send: Callable[..., Any] | None = None,
        bot_order_lookup: Callable[..., Any] | None = None,
        admin_ping: Callable[..., Any] | None = None,
        fanout_fn: Callable[..., Any] | None = None,
        ledger: Any = None,
        trial_fanout_fn: Callable[..., Any] | None = None,
    ) -> None:
        self.db = db
        self.kalshi = kalshi_client
        self.send_telegram = send_telegram
        self.chat_id = chat_id
        self.thread_id = thread_id
        self._now = now_fn or time.time
        self.buffer_sec = buffer_sec
        self._buffer: dict[tuple[str, str, str], list[dict[str, Any]]] = {}
        self._flush_task: asyncio.Task | None = None
        #: Optional premium "Private Trading Desk" transport (posts to @btcpearlblk).
        self.premium_send = premium_send
        #: Optional defense-in-depth bot-order DB lookup (order_id -> source).
        self.bot_order_lookup = bot_order_lookup if bot_order_lookup is not None else lookup_bot_order_source
        #: Optional personal Admin DM confirmation ping (TELEGRAM_ADMIN_ID).
        self.admin_ping = admin_ping
        #: Optional Kraken copy-trade fanout (ticker, side, entry_cents) -> results.
        self.fanout_fn = fanout_fn
        #: Optional WhalePositionLedger (per-ticker position state machine). When
        #: wired, ``handle_fill`` mirrors every manual fill into it and
        #: ``grade_open_trades`` settles its legs (skipping CLOSED_EARLY).
        self.ledger = ledger
        #: Optional Trial Kraken fanout (isolated guest copy-trading). Runs AFTER
        #: ``fanout_fn`` (paid) — strict paid-before-trial ordering.
        self.trial_fanout_fn = trial_fanout_fn
        #: Flip detection: last exit per ticker -> (side, ts, trade_id). An
        #: opposite-side re-entry within ``flip_window_seconds`` is classified as a
        #: SELL_AND_FLIP (sell side X, reopen the OPPOSITE side Y).
        self._last_exit: dict[str, dict[str, Any]] = {}
        self.flip_window_seconds = 60.0

    async def hydrate_ledger(self) -> int:
        """Hydrate open ``squid_trades`` into the WhalePositionLedger on startup.

        No alerts are re-emitted (``hydrate_open`` is silent), so a mid-candle
        restart re-loads active positions without duplicating any broadcast.
        Returns the number of legs hydrated.
        """
        if self.ledger is None:
            return 0
        positions = [
            {
                "ticker": t["ticker"], "side": t["side"],
                "qty": int(t.get("real_qty") or 0),
                "entry_cents": int(t.get("entry_cents") or 0),
            }
            for t in await self.db.list_open_trades()
        ]
        return await self.ledger.hydrate_open(positions)

    async def handle_fill(self, fill: dict[str, Any]) -> None:
        ticker = str(fill.get("ticker") or "").strip()
        side = str(fill.get("side") or "").strip().lower()
        action = str(fill.get("action") or "buy").strip().lower()
        if not ticker or side not in ("yes", "no"):
            return
        client_order_id = fill.get("client_order_id")
        order_id = fill.get("order_id")
        # POSITIVE origin gate: ONLY genuine manual Kraken picks may render/post to
        # the manual lobby. Automated King whale picks (KXBTC15M / KXBTCD) and any
        # other bot fill are classified ``bot`` and filtered here, logged separately
        # so operators can audit the routing split.
        origin = classify_kraken_origin(
            client_order_id, order_id, bot_order_lookup=self.bot_order_lookup
        )
        if origin != ORIGIN_MANUAL_KRAKEN:
            logger.info(
                "Kraken filtered non-manual fill %s (origin=%s, ticker=%s)",
                order_id or client_order_id, origin, ticker,
            )
            return
        price = float(fill.get("price") or fill.get("yes_price") or 0)
        price_cents = int(round(price * 100))
        qty = int(fill.get("count") or fill.get("qty") or 1)
        fill_id = str(fill.get("trade_id") or fill.get("fill_id") or "")
        # Mirror the manual fill into the WhalePositionLedger (if wired) so the
        # per-ticker position state machine (VWAP debounce, anti-whipsaw, flip
        # detection) stays in sync with the live fill stream.
        if self.ledger is not None:
            try:
                await self.ledger.on_fill(ticker, side, action, qty, price_cents, fill_id)
            except Exception as exc:  # noqa: BLE001 - ledger must never break Kraken
                logger.warning("kraken ledger on_fill failed: %s", exc)
        key = (ticker, side, action)
        self._buffer.setdefault(key, []).append({
            "qty": qty, "price_cents": price_cents, "fill_id": fill_id,
        })
        self._schedule_flush()

    def _schedule_flush(self) -> None:
        if self._flush_task is None or self._flush_task.done():
            self._flush_task = asyncio.create_task(self._flush_after_delay())

    async def _flush_after_delay(self) -> None:
        await asyncio.sleep(self.buffer_sec)
        await self.flush_buffer()

    async def flush_buffer(self) -> None:
        buffered, self._buffer = self._buffer, {}
        for (ticker, side, action), fills in buffered.items():
            qty, vwap = aggregate_fills(fills)
            if qty <= 0:
                continue
            fill_id = ""
            for f in fills:
                if f.get("fill_id"):
                    fill_id = f["fill_id"]
                    break
            await self._emit(ticker, side, action, qty, vwap, fill_id=fill_id)

    async def _emit(self, ticker: str, side: str, action: str, qty: int, entry_cents: int, fill_id: str = "") -> None:
        # SINGLE AUTHORITATIVE GATE: when the admin has Kraken Mode OFF, no chat
        # broadcast and no copy-trade fanout happen for this signal.
        if not is_kraken_mode_enabled():
            logger.info(
                "KRAKEN_MODE_OFF_SKIP ticker=%s side=%s action=%s", ticker, side, action
            )
            return
        tier, theo_wager = kraken_stake(ticker, side, self._now(), entry_cents)
        existing = await self.db.get_open_trade(ticker, side)
        if action == "sell":
            await self._handle_exit(ticker, side, qty, entry_cents, existing)
            return
        if existing is not None:
            total_qty, blended = scale_in_vwap(
                int(existing["real_qty"]), int(existing["entry_cents"]), qty, entry_cents,
            )
            theo_contracts = theo_contracts_for(theo_wager, blended)
            await self.db.update_trade(
                existing["id"], real_qty=total_qty, entry_cents=blended,
                theo_contracts=theo_contracts, theo_tier=tier, theo_wager=theo_wager,
            )
            card = format_entry_card(
                ticker=ticker, side=side, entry_cents=blended, tier=tier,
                theo_wager=theo_wager, theo_contracts=theo_contracts, scale_in=True,
            )
            await self._post(card, reply_to=existing["tg_message_id"])
            self._discord_kraken_call(
                f"kraken_scale:{existing['id']}:{total_qty}", ticker=ticker, side=side,
                entry_cents=blended, tier=tier, theo_wager=theo_wager,
                theo_contracts=theo_contracts, scale_in=True,
            )
            return
        theo_contracts = theo_contracts_for(theo_wager, entry_cents)
        # Idempotency guard: atomically claim this pick's broadcast (keyed on the
        # fill id + ticker + side) so a duplicate trigger — reconnect, concurrent
        # tick, or process restart — can never broadcast the same pick twice.
        mark = getattr(self.db, "mark_broadcast", None)
        if mark is not None and fill_id:
            trade_key = f"{fill_id}|{ticker}|{side}"
            if not await mark(trade_key):
                logger.info("kraken: suppressed duplicate broadcast (%s)", trade_key)
                return
        # SELL_AND_FLIP detection: an opposite-side re-entry within the flip
        # window after a recent exit on the same ticker is a flip, not a fresh
        # manual entry. Link the two legs via flip_group_id / parent_trade_id.
        flip_group_id = ""
        parent_trade_id = None
        flip_exit: dict[str, Any] | None = None
        last_exit = self._last_exit.get(ticker)
        if last_exit:
            exit_side = last_exit.get("side")
            exit_ts = float(last_exit.get("ts", 0.0))
            exit_trade_id = last_exit.get("trade_id")
            if exit_side != side and (self._now() - exit_ts) <= self.flip_window_seconds:
                flip_group_id = f"flip-{fill_id or ticker}"
                parent_trade_id = exit_trade_id
                flip_exit = last_exit
        trade_id = await self.db.insert_trade(
            ticker=ticker, side=side, action="buy", real_qty=qty, entry_cents=entry_cents,
            theo_tier=tier, theo_wager=theo_wager, theo_contracts=theo_contracts,
            status="OPEN", tg_chat_id=self.chat_id, tg_thread_id=self.thread_id,
            opened_at=self._now(), flip_group_id=flip_group_id,
            parent_trade_id=parent_trade_id,
        )
        card = format_entry_card(
            ticker=ticker, side=side, entry_cents=entry_cents, tier=tier,
            theo_wager=theo_wager, theo_contracts=theo_contracts,
        )
        await self._post(card, reply_to=None)
        await self._post_premium(card)
        # Non-blocking mirror to the 🐙 kraken-live-calls Discord channel.
        self._discord_kraken_call(
            f"kraken_entry:{trade_id}", ticker=ticker, side=side, entry_cents=entry_cents,
            tier=tier, theo_wager=theo_wager, theo_contracts=theo_contracts,
        )
        logger.info("kraken: new entry %s %s x%d @ %dc (trade %s)", ticker, side, qty, entry_cents, trade_id)
        kind = "flip" if flip_group_id else "manual entry"
        await self._ping_admin(
            f"🐙 Kraken {kind}: {ticker} {'YES' if side in ('yes', 'up') else 'NO'} "
            f"@ {entry_cents}¢ ({tier} ${int(theo_wager)})"
        )
        # Customer-facing PROFIT-LOCK FLIP warning (deduped on flip_group_id).
        if flip_group_id and flip_exit is not None:
            await self._broadcast_flip_warning(
                flip_group_id=flip_group_id,
                ticker=ticker,
                timeframe=kraken_timeframe(ticker),
                closed_side=flip_exit.get("side"),
                exit_cents=int(flip_exit.get("exit_cents", 0)),
                locked_pnl=float(flip_exit.get("pnl", 0.0)),
                new_side=side,
                entry_cents=entry_cents,
                contracts=int(qty),
            )
        await self._fanout_kraken({
            "ticker": ticker,
            "side": side,
            "price_cents": entry_cents,
            "fill_id": fill_id,
            "flip_group_id": flip_group_id,
            "intent": "sell_and_flip" if flip_group_id else "open",
        })
        # Feed the autonomous ROUGH_SEAS volatility detector: a SELL_AND_FLIP is a
        # whipsaw signal. Then fire the deduplicated paid-member pause warning if
        # the flag just activated.
        if flip_group_id:
            observe_rough_seas(ts=self._now(), flip_count=1, reversals=1)
        await self.maybe_warn_rough_seas()

    async def _handle_exit(self, ticker: str, side: str, qty: int, exit_cents: int,
                           existing: dict[str, Any] | None) -> None:
        if existing is None:
            return
        entry_cents = int(existing["entry_cents"])
        theo_contracts = int(existing["theo_contracts"])
        stake = int(existing["theo_wager"])
        pnl = grade_exit_pnl(entry_cents, exit_cents, theo_contracts)
        await self.db.update_trade(
            existing["id"], status="CLOSED", exit_cents=exit_cents, theo_pnl=pnl,
            closed_at=self._now(),
        )
        # Record this exit so a subsequent OPPOSITE-side re-entry on the same
        # ticker within the flip window is linked as a SELL_AND_FLIP. Store the
        # exit price + locked PnL so the flip warning can report the closed leg.
        self._last_exit[ticker] = {
            "side": side,
            "ts": self._now(),
            "trade_id": existing["id"],
            "exit_cents": exit_cents,
            "pnl": pnl,
        }
        card = format_exit_card(
            ticker=ticker, side=side, entry_cents=entry_cents, exit_cents=exit_cents,
            theo_pnl=pnl, stake=stake, contracts=theo_contracts,
            graded_at=self._now(),
        )
        await self._post(card, reply_to=existing["tg_message_id"])
        await self._post_premium(card)
        # Upgraded rich pirate ledger embed to the Black Pearl pnl_scorecards room
        # (deduped against the backfill so a live exit is never re-posted).
        self._mirror_ledger_embed(
            source="kraken", ticker=ticker, side=side, net_pnl=pnl,
            filled_contracts=theo_contracts, entry_cents=entry_cents,
            exit_cents=exit_cents, first_fill_ts=existing.get("opened_at"),
            close_ts=self._now(), settled_ts=self._now(), settled_early=True,
            dedup_key=ledger_dedup_key("kraken", existing["id"]),
        )
        await self._ping_admin(
            f"🐙 Kraken exit: {ticker} {'YES' if side in ('yes', 'up') else 'NO'} "
            f"{'WON' if pnl >= 0 else 'LOST'} {'+' if pnl >= 0 else '-'}${abs(pnl):.2f}"
        )
        # Feed the autonomous ROUGH_SEAS detector on a realized loss (drawdown
        # spike), then fire the deduplicated paid-member pause warning if the flag
        # just activated.
        if pnl < 0:
            observe_rough_seas(ts=self._now(), recent_loss_cents=abs(pnl) * 100.0)
        await self.maybe_warn_rough_seas()

    async def grade_open_trades(self, resolve_fn: Callable[[str, str], Any] | None = None) -> int:
        """Grade OPEN trades against settlement (returns number graded)."""
        if not is_kraken_mode_enabled():
            logger.info("KRAKEN_MODE_OFF_SKIP grade_open_trades")
            return 0
        graded = 0
        winning_by_ticker: dict[str, str] = {}
        for trade in await self.db.list_open_trades():
            ticker = trade["ticker"]
            side = trade["side"]
            won: bool | None = None
            if resolve_fn is not None:
                try:
                    won = resolve_fn(ticker, side)
                    if asyncio.iscoroutine(won):
                        won = await won
                except Exception as exc:  # noqa: BLE001
                    logger.warning("kraken: resolve failed for %s: %s", ticker, exc)
            if won is None:
                continue
            winning_by_ticker[ticker] = side if won else ("no" if side == "yes" else "yes")
            pnl = grade_settlement_pnl(int(trade["entry_cents"]), int(trade["theo_contracts"]), won)
            await self.db.update_trade(
                trade["id"], status="SETTLED", theo_pnl=pnl, closed_at=self._now(),
            )
            card = format_exit_card(
                ticker=ticker, side=side, entry_cents=int(trade["entry_cents"]),
                exit_cents=100 if won else 0, theo_pnl=pnl, close_type="settled",
                stake=int(trade["theo_wager"]), contracts=int(trade["theo_contracts"]),
                graded_at=self._now(),
            )
            await self._post(card, reply_to=trade["tg_message_id"])
            await self._post_premium(card)
            # Upgraded rich pirate ledger embed to the Black Pearl pnl_scorecards room.
            self._mirror_ledger_embed(
                source="kraken", ticker=ticker, side=side, net_pnl=pnl,
                filled_contracts=int(trade["theo_contracts"]),
                entry_cents=int(trade["entry_cents"]),
                exit_cents=100 if won else 0,
                first_fill_ts=trade.get("opened_at"),
                close_ts=self._now(), settled_ts=self._now(),
                dedup_key=ledger_dedup_key("kraken", trade["id"]),
            )
            await self._ping_admin(
                f"🐙 Kraken settled: {ticker} {'YES' if side in ('yes', 'up') else 'NO'} "
                f"{'WON' if won else 'LOST'} {'+' if pnl >= 0 else '-'}${abs(pnl):.2f}"
            )
            graded += 1
        # Settle the WhalePositionLedger for each graded ticker. The ledger skips
        # CLOSED_EARLY legs, so an already-exited leg never emits a phantom
        # settlement loss (e.g. the Dec-6 -$356.28 on GO DOWN).
        if self.ledger is not None:
            for ticker, winning in winning_by_ticker.items():
                try:
                    await self.ledger.on_settlement(ticker, winning)
                except Exception as exc:  # noqa: BLE001
                    logger.warning("kraken ledger on_settlement failed: %s", exc)
        return graded

    async def _post(self, text: str, reply_to: str = "") -> None:
        if self.send_telegram is None:
            logger.info("kraken: (no transport) %s", text.replace("\n", " | "))
            return
        try:
            await self.send_telegram(text, chat_id=self.chat_id, thread_id=self.thread_id,
                                     reply_to=reply_to or None)
        except Exception as exc:  # noqa: BLE001 - a post must never crash Kraken
            logger.warning("kraken: telegram post failed: %s", exc)

    async def _post_premium(self, text: str) -> None:
        """Post premium "Private Trading Desk" copy to @btcpearlblk (isolated)."""
        if self.premium_send is None:
            logger.info("kraken: (no premium transport) %s", text.replace("\n", " | "))
            return
        try:
            await self.premium_send(text)
        except Exception as exc:  # noqa: BLE001 - a premium post must never crash Kraken
            logger.warning("kraken: premium post failed: %s", exc)

    async def _ping_admin(self, text: str) -> None:
        """Send a concise confirmation DM to the Admin (isolated, never blocks)."""
        if self.admin_ping is None:
            logger.info("kraken: (no admin ping transport) %s", text.replace("\n", " | "))
            return
        try:
            await self.admin_ping(text)
        except Exception as exc:  # noqa: BLE001 - an admin DM must never crash Kraken
            logger.warning("kraken: admin ping failed: %s", exc)

    async def _fanout_kraken(self, play: dict[str, Any]) -> None:
        """Auto-wager paid users, then trial users — STRICT paid-before-trial.

        Paid wallets (PARTNER/SHIPMATE/KAIDONNO + subscribers) MUST complete
        dispatch before TrialKrakenExecutor fans out to guests.
        """
        if self.fanout_fn is not None:
            try:
                await self.fanout_fn(play)
            except Exception as exc:  # noqa: BLE001 - a fanout failure must never crash Kraken
                logger.warning("kraken fanout failed: %s", exc)
        # Trial Kraken runs strictly AFTER the paid fanout has completed.
        if self.trial_fanout_fn is not None:
            try:
                await self.trial_fanout_fn(play)
            except Exception as exc:  # noqa: BLE001 - trial fanout must never crash Kraken
                logger.warning("kraken trial fanout failed: %s", exc)

    async def _broadcast_flip_warning(
        self,
        *,
        flip_group_id: str,
        ticker: str,
        timeframe: str,
        closed_side: str,
        exit_cents: int,
        locked_pnl: float,
        new_side: str,
        entry_cents: int,
        contracts: int,
    ) -> None:
        """Broadcast the customer-facing PROFIT-LOCK FLIP warning (deduplicated).

        Idempotency key ``flip_alert:{flip_group_id}:{chat_id}`` — multi-worker
        relays, retries or a replayed listener event never send the warning twice.
        """
        mark = getattr(self.db, "mark_broadcast", None)
        if mark is not None:
            key = f"flip_alert:{flip_group_id}:{self.chat_id}"
            if not await mark(key):
                logger.info("kraken: suppressed duplicate flip warning (%s)", key)
                return
        text = format_flip_warning(
            ticker=ticker,
            timeframe=timeframe,
            closed_side=closed_side,
            exit_cents=exit_cents,
            locked_pnl=locked_pnl,
            new_side=new_side,
            entry_cents=entry_cents,
            contracts=contracts,
        )
        await self._post(text, reply_to=None)
        await self._post_premium(text)
        try:
            from btc_edge.discord_cards import kraken_flip_embed
            from btc_edge.discord_streams import STREAM_KRAKEN, publish

            publish(STREAM_KRAKEN, f"kraken_flip:{flip_group_id}", kraken_flip_embed(
                ticker=ticker, closed_side=closed_side, exit_cents=exit_cents,
                locked_pnl=locked_pnl, new_side=new_side, entry_cents=entry_cents,
                contracts=contracts,
            ))
        except Exception as exc:  # noqa: BLE001 - Discord must never break Kraken
            logger.debug("kraken: discord flip mirror failed: %s", exc)
        logger.info("kraken: flip warning broadcast for %s", flip_group_id)

    async def maybe_warn_rough_seas(self) -> None:
        """Broadcast the pirate pause-warning to paid members when ROUGH_SEAS activates.

        Deduplicated per episode (cooldown-gated) so it fires once, never per tick.
        """
        from btc_edge.squid.rough_seas import consume_rough_seas_warning

        text = consume_rough_seas_warning(now=self._now())
        if not text:
            return
        await self._post(text)
        await self._post_premium(text)
        # Non-blocking mirror to the VIP alerts Discord room (never delays Kraken).
        plain = text.replace("<b>", "**").replace("</b>", "**")
        plain = plain.replace("<i>", "*").replace("</i>", "*")
        self._mirror_discord(
            "DISCORD_WEBHOOK_VIP_ALERTS",
            title="🌊 Rough Seas — pause your wallets",
            description=plain,
            color=0xE67E22,
        )
        logger.info("kraken: rough-seas pause warning broadcast")

    def _mirror_ledger_embed(
        self, *, source: str, ticker: str, side: str, net_pnl: float,
        filled_contracts: int, entry_cents: int, dedup_key: str,
        exit_cents: Any = None, first_fill_ts: Any = None, close_ts: Any = None,
        settled_ts: Any = None, settled_early: bool = False,
    ) -> None:
        """Fire-and-forget: post the upgraded pirate ledger embed to the Black Pearl
        ``pnl_scorecards`` room, deduped against the backfill/mirror (shared namespace).

        Never blocks or raises; a phantom zero-contract fill is skipped.

        Delivery is via :mod:`btc_edge.discord_streams` (durable
        ``discord_delivery_log``): the row is marked sent only after Discord
        returns 2xx. The legacy path recorded the dedup at ENQUEUE time on a
        publisher whose worker was never started, so nothing was ever delivered.
        """
        try:
            from btc_edge.discord_cards import kraken_score_facts, scorecard_embed
            from btc_edge.discord_streams import STREAM_SCORECARDS, publish

            if int(filled_contracts) <= 0 or not dedup_key:
                return
            closed_early = exit_cents is not None and int(exit_cents) not in (0, 100)
            facts = kraken_score_facts({
                "ticker": ticker, "side": side, "theo_pnl": float(net_pnl),
                "entry_cents": int(entry_cents), "theo_contracts": int(filled_contracts),
                "exit_cents": exit_cents,
                "status": "CLOSED" if (closed_early or settled_early) else "SETTLED",
                "closed_at": _as_epoch(close_ts),
            })
            publish(STREAM_SCORECARDS, dedup_key, scorecard_embed(facts))
        except Exception as exc:  # noqa: BLE001 - a Discord mirror must never break Kraken
            logger.debug("kraken: ledger embed mirror failed: %s", exc)

    def _discord_kraken_call(self, key: str, **card: Any) -> None:
        """Fire-and-forget a 🐙 kraken-live-calls card (never blocks, never raises)."""
        try:
            from btc_edge.discord_cards import kraken_call_embed
            from btc_edge.discord_streams import STREAM_KRAKEN, publish

            publish(STREAM_KRAKEN, key, kraken_call_embed(**card))
        except Exception as exc:  # noqa: BLE001 - a Discord mirror must never break Kraken
            logger.debug("kraken: discord call mirror failed: %s", exc)

    def _mirror_discord(self, key: str, *, title: str, description: str, color: int) -> None:
        """Fire-and-forget mirror to a Discord webhook (never blocks, never raises)."""
        try:
            from btc_edge.discord_publisher import get_publisher

            pub = get_publisher()
            if pub.configured:
                pub.publish_embed(key, title=title, description=description, color=color)
        except Exception as exc:  # noqa: BLE001 - a Discord mirror must never break Kraken
            logger.debug("kraken: discord mirror failed: %s", exc)


__all__ = [
    "BOT_ORDER_PREFIXES",
    "BOT_ORDER_TABLES",
    "ORIGIN_BOT",
    "ORIGIN_MANUAL_KRAKEN",
    "ORIGIN_UNKNOWN",
    "SquidListener",
    "aggregate_fills",
    "classify_kraken_origin",
    "format_entry_card",
    "format_exit_card",
    "format_flip_warning",
    "grade_exit_pnl",
    "grade_settlement_pnl",
    "is_bot_order",
    "kraken_stake",
    "kraken_timeframe",
    "lookup_bot_order_source",
    "normalize_kalshi_fill",
    "scale_in_vwap",
    "theo_contracts_for",
    "theoretical_tier",
]

