"""Autonomous Kalshi V2 execution pipeline for high-conviction whale signals.

Turns a parsed whale call (``KingsSignal``) into a live, signed Kalshi V2 order
with zero manual intervention:

    resolve ticker -> risk/kill-switch -> size -> submit (IOC taker) ->
    record fill -> broadcast Telegram receipt.

A strict preemption gate only fires live orders for high-conviction sources
(``#knigts-calls`` / KnightsPicks channels, or verified whales with
``reputation_score`` above the configured threshold). In ``SHADOW`` mode the same
pipeline runs end-to-end but records a theoretical fill to ``shadow_settlements``
instead of transmitting an order; in ``OFF`` mode it is a no-op.

The V2 order body maps the logical ``outcome_side`` (``yes``/``no``) onto Kalshi's
single-YES-book representation (``side`` = ``bid`` for a long YES, ``ask`` for a
long NO, with ``price`` always the YES price), matching the existing
``btc_edge.connectors.kalshi_client.build_kalshi_order_body`` mapping.
"""

from __future__ import annotations

import logging
import math
import os
import re
import uuid
from dataclasses import dataclass, field
from typing import Any

from btc_edge.kings_picks.signal_parser import KingsSignal
from whale_watch.arbiter_sync import parse_arbiter_mode
from whale_watch.database import WhaleWatchDatabase
from whale_watch.ticker_resolver import (
    SERIES_15M,
    SERIES_HOURLY,
    MarketTarget,
    resolve_kalshi_market,
    resolve_kalshi_market_async,
)

logger = logging.getLogger(__name__)

KALSHI_V2_ORDER_PATH = "/portfolio/events/orders"

# Known high-conviction channel names (case-insensitive substring match).
HIGH_CONVICTION_CHANNELS = ("knigts-calls", "knight", "knightsbets", "whale", "kingspicks", "kings")


def _clamp01(v: float) -> float:
    return max(0.0, min(1.0, float(v)))


def _reputation_as_fraction(score: float) -> float:
    """Normalize a reputation score to a 0..1 fraction (accepts 0..100 too)."""
    s = float(score)
    return s / 100.0 if s > 1.0 else s


def compute_edge(win_rate: float, entry_price: float) -> float:
    """Expected edge of buying the chosen side at ``entry_price``.

    ``win_rate`` is the whale's (or the channel's) expected win probability; the
    market charges ``entry_price`` for a $1 payout, so the edge is ``win_rate -
    entry_price``. The IOC-unfilled retry is gated on ``edge >= min_edge``.
    """
    return float(win_rate) - _clamp01(entry_price)


@dataclass(slots=True)
class AutoExecConfig:
    """Sizing + risk guardrails for the autonomous executor."""

    min_alloc_pct: float = 0.10          # baseline floor (% of equity)
    max_alloc_pct: float = 0.20          # baseline ceiling (% of equity)
    max_dollar: float = 0.0              # 0 = unlimited dollar cap
    max_contracts: int = 0               # 0 = unlimited contract cap
    max_no_price: float = 0.75           # never buy NO above this
    max_yes_price: float = 0.90          # never buy YES above this
    min_edge: float = 0.045              # 4.5% edge floor for the IOC retry
    max_slippage_cents: int = 3          # taker retry slippage cap
    reputation_threshold: float = 0.85   # verified-whale preemption threshold
    default_confidence: float = 0.60     # assumed win prob for channel-only signals
    dry_run: bool = False

    def price_ceiling(self, side: str) -> float:
        return self.max_no_price if (side or "").strip().lower() == "no" else self.max_yes_price


def load_auto_exec_config() -> AutoExecConfig:
    """Build ``AutoExecConfig`` from ``WHALE_WATCH_*`` environment variables."""

    def _f(name: str, default: float) -> float:
        try:
            return float(os.getenv(name, default))
        except (TypeError, ValueError):
            return default

    def _i(name: str, default: int) -> int:
        try:
            return int(os.getenv(name, default))
        except (TypeError, ValueError):
            return default

    return AutoExecConfig(
        min_alloc_pct=_f("WHALE_WATCH_MIN_ALLOC_PCT", 0.10),
        max_alloc_pct=_f("WHALE_WATCH_MAX_ALLOC_PCT", 0.20),
        max_dollar=_f("WHALE_WATCH_MAX_DOLLAR", 0.0),
        max_contracts=_i("WHALE_WATCH_MAX_CONTRACTS", 0),
        max_no_price=_f("WHALE_WATCH_MAX_NO_PRICE", 0.75),
        max_yes_price=_f("WHALE_WATCH_MAX_YES_PRICE", 0.90),
        min_edge=_f("WHALE_WATCH_MIN_EDGE", 0.045),
        max_slippage_cents=_i("WHALE_WATCH_MAX_SLIPPAGE_CENTS", 3),
        reputation_threshold=_f("WHALE_WATCH_REPUTATION_THRESHOLD", 0.85),
        default_confidence=_f("WHALE_WATCH_DEFAULT_CONFIDENCE", 0.60),
        dry_run=os.getenv("WHALE_WATCH_DRY_RUN", "").strip().lower() in {"1", "true", "yes", "on"},
    )

@dataclass(slots=True)
class AutoOrder:
    """A logical long order on a resolved Kalshi market."""

    ticker: str
    outcome_side: str  # "yes" | "no"
    count: int
    price: float  # the contract's OWN price for ``outcome_side`` (0..1)
    order_type: str = "limit"
    time_in_force: str = "immediate_or_cancel"
    self_trade_prevention_type: str = "taker_at_cross"
    client_order_id: str = field(default_factory=lambda: str(uuid.uuid4()))
    post_only: bool = False

    def __post_init__(self) -> None:
        self.outcome_side = (self.outcome_side or "yes").strip().lower()
        if self.outcome_side not in ("yes", "no"):
            raise ValueError(f"outcome_side must be 'yes' or 'no', got {self.outcome_side!r}")
        self.count = max(1, int(self.count))

    @property
    def book_side(self) -> str:
        """Kalshi V2 wire side: ``bid`` (long yes) or ``ask`` (long no)."""
        return "bid" if self.outcome_side == "yes" else "ask"

    def to_v2_body(self) -> dict[str, Any]:
        """Build the exact Kalshi V2 ``POST /portfolio/events/orders`` payload.

        ``price`` is converted to the YES price (``1 - price`` for a NO contract)
        and rendered as a fixed-point string, ``count`` as a fixed-point string,
        ``client_order_id`` as a UUIDv4 string.
        """
        yes_price = self.price if self.outcome_side == "yes" else 1.0 - self.price
        if math.isnan(yes_price) or math.isinf(yes_price):
            raise ValueError(f"invalid order price: {self.price!r} (side={self.outcome_side})")
        yes_price = max(0.01, min(0.99, yes_price))
        return {
            "ticker": self.ticker,
            "side": self.book_side,
            "count": f"{self.count:.2f}",
            "price": f"{yes_price:.4f}",
            "type": self.order_type,
            "time_in_force": self.time_in_force,
            "self_trade_prevention_type": self.self_trade_prevention_type,
            "client_order_id": self.client_order_id,
            "post_only": bool(self.post_only),
            "cancel_order_on_pause": False,
            "reduce_only": False,
            "subaccount": 0,
            "exchange_index": 2,
        }


@dataclass(slots=True)
class ExecutionReceipt:
    """The outcome of one autonomous execution attempt."""

    status: str = "UNKNOWN"  # FILLED | PLACED | REJECTED | SHADOW | OFF | ERROR | UNFILLED
    ticker: str = ""
    timeframe: str = ""
    side: str = "yes"
    count: int = 0
    price: float = 0.0
    order_id: str | None = None
    whale_username: str = ""
    channel: str = ""
    url: str = ""
    reason: str = ""
    filled: int = 0
    wager_usd: float = 0.0
    equity_usd: float = 0.0
    notional_usd: float = 0.0

    @property
    def succeeded(self) -> bool:
        return self.status == "FILLED"

    def as_dict(self) -> dict[str, Any]:
        return {
            "status": self.status,
            "ticker": self.ticker,
            "timeframe": self.timeframe,
            "side": self.side,
            "count": self.count,
            "price": self.price,
            "order_id": self.order_id,
            "whale_username": self.whale_username,
            "channel": self.channel,
            "url": self.url,
            "reason": self.reason,
            "filled": self.filled,
            "wager_usd": self.wager_usd,
            "equity_usd": self.equity_usd,
            "notional_usd": self.notional_usd,
        }

def _quote(book: dict[str, Any], key: str) -> float | None:
    """Pull a top-of-book price in dollars (0..1) from a Kalshi payload.

    Kalshi renamed its top-of-book fields: the endpoints now return dollar
    fractions (``yes_ask_dollars`` / ``no_ask_dollars`` ...) instead of integer
    cents (``yes_ask`` / ``no_ask``). This accepts BOTH, plus the wrapped
    ``{"market": {...}}`` shape.
    """
    for src in (book, book.get("market") or {}):
        for k in (key, f"{key}_dollars"):
            raw = src.get(k)
            if raw in (None, ""):
                continue
            try:
                v = float(raw)
            except (TypeError, ValueError):
                continue
            return v / 100.0 if v > 1.0 else v
    return None


class AutoExecutor:
    """Autonomous whale-signal execution engine (Kalshi V2)."""

    def __init__(
        self,
        db: WhaleWatchDatabase,
        client: Any = None,
        *,
        mode: str | None = None,
        notifier: Any = None,
        config: AutoExecConfig | None = None,
    ) -> None:
        self.db = db
        self.client = client
        self.mode = parse_arbiter_mode(mode)
        self.notifier = notifier
        self.config = config or load_auto_exec_config()

    # -- client plumbing ------------------------------------------------------

    def _ensure_client(self) -> Any | None:
        if self.client is not None:
            return self.client
        from btc_edge.connectors.kalshi_client import KalshiClient, build_kalshi_signer_from_env

        signer = build_kalshi_signer_from_env()
        if signer is None:
            return None
        try:
            from btc_edge.config import get_settings

            base_url = get_settings().kalshi.active_base_url
        except Exception:  # noqa: BLE001
            base_url = "https://external-api.kalshi.com/trade-api/v2"
        self.client = KalshiClient(signer=signer, base_url=base_url)
        return self.client

    # -- preemption / confidence ---------------------------------------------

    def _channel_is_high_conviction(self, channel: str, source: str) -> bool:
        text = f"{channel} {source}".lower()
        return any(c in text for c in HIGH_CONVICTION_CHANNELS)

    def _preemption_eligible(self, channel: str, source: str, user_id: str | None) -> tuple[bool, str]:
        if self._channel_is_high_conviction(channel, source):
            return True, "high_conviction_channel"
        if user_id:
            whale = self.db.get_whale(user_id)
            if whale and _reputation_as_fraction(whale.reputation_score) >= self.config.reputation_threshold:
                return True, "verified_whale"
        return False, ""

    def _confidence(self, user_id: str | None) -> float:
        whale = self.db.get_whale(user_id) if user_id else None
        if whale and whale.win_rate and 0.0 < whale.win_rate <= 1.0:
            return whale.win_rate
        return self.config.default_confidence

    # -- market data ----------------------------------------------------------

    @staticmethod
    def _is_full_ticker(value: str) -> bool:
        return bool(re.match(r"^(KXBTC15M|KXBTCD)-\d", (value or "").upper()))

    async def _resolve_target(self, signal: KingsSignal, spot: float | None) -> MarketTarget:
        timeframe = "hourly" if signal.contract_type in ("60m", "hourly") else "15m"
        series = SERIES_HOURLY if timeframe == "hourly" else SERIES_15M

        # An exact full market ticker on the signal wins immediately.
        if signal.ticker and self._is_full_ticker(signal.ticker):
            return MarketTarget(
                ticker=signal.ticker.upper(),
                timeframe=timeframe,
                side=signal.side,
                series_ticker=series,
                strike=signal.strike_price,
                url=signal.url or "",
            )

        client = self._ensure_client()
        if client is not None:
            return await resolve_kalshi_market_async(
                client, timeframe, signal.side,
                strike=signal.strike_price, url=signal.url, spot=spot,
            )
        return resolve_kalshi_market(
            timeframe, signal.side,
            strike=signal.strike_price, url=signal.url, spot=spot,
        )

    async def _fetch_equity(self) -> tuple[float, float]:
        client = self._ensure_client()
        if client is None:
            return 0.0, 0.0
        try:
            data = await client.get_balance()
        except Exception as exc:  # noqa: BLE001
            logger.warning("balance fetch failed: %s", exc)
            return 0.0, 0.0
        cash_cents = data.get("balance") if isinstance(data, dict) else None
        if cash_cents is not None:
            cash = float(cash_cents) / 100.0
            equity = cash + (float(data.get("portfolio_value") or 0) / 100.0)
            return equity, cash
        dollars = data.get("balance_dollars") if isinstance(data, dict) else None
        if dollars is not None:
            cash = float(dollars)
            return cash, cash
        return 0.0, 0.0

    async def _top_of_book_price(self, target: MarketTarget, side: str) -> float | None:
        client = self._ensure_client()
        if client is None:
            return None
        # Prefer the market object (``yes_ask_dollars`` / ``no_ask_dollars``),
        # falling back to the raw orderbook only when the market lookup fails.
        key = "yes_ask" if side == "yes" else "no_ask"
        try:
            data = await client.get_markets(ticker=target.ticker)
            markets = data.get("markets", []) if isinstance(data, dict) else []
            if markets:
                price = _quote(markets[0], key)
                if price is not None:
                    return price
        except Exception as exc:  # noqa: BLE001
            logger.debug("market fetch failed for %s: %s", target.ticker, exc)
        try:
            book = await client.get_orderbook(target.ticker)
        except Exception as exc:  # noqa: BLE001
            logger.debug("orderbook fetch failed for %s: %s", target.ticker, exc)
            return None
        return _quote(book, key)

    def _size(self, equity: float, cash: float, entry_price: float, confidence: float) -> tuple[int, float]:
        """Return ``(contracts, wager_usd)`` from the dynamic 10-20% allocation."""
        pct = self.config.min_alloc_pct + (
            self.config.max_alloc_pct - self.config.min_alloc_pct
        ) * _clamp01(confidence)
        wager = equity * pct
        wager = min(wager, cash * 0.98)  # leave a fee buffer
        if self.config.max_dollar > 0:
            wager = min(wager, self.config.max_dollar)
        contracts = max(1, int(wager // entry_price)) if entry_price > 0 else 1
        if self.config.max_contracts > 0:
            contracts = min(contracts, self.config.max_contracts)
        return contracts, round(wager, 2)

    # -- order submission -----------------------------------------------------

    async def _post_order(self, client: Any, body: dict[str, Any]) -> dict[str, Any]:
        """POST the V2 body through the client's signed request path."""
        if hasattr(client, "_request"):
            return await client._request("POST", KALSHI_V2_ORDER_PATH, json_body=body)
        return await client.place_order_v2(body)

    @staticmethod
    def _parse_fill(resp: Any) -> tuple[str | None, int]:
        if not isinstance(resp, dict):
            return None, 0
        order = resp.get("order") if isinstance(resp.get("order"), dict) else resp
        if not isinstance(order, dict):
            return None, 0
        oid = str(order.get("order_id") or "") or None
        filled = int(
            order.get("filled_count")
            or order.get("yes_fill_count")
            or order.get("no_fill_count")
            or 0
        )
        return oid, filled

    async def _record_shadow(self, receipt: ExecutionReceipt, target: MarketTarget) -> None:
        self.db.insert_shadow_settlement(
            target.ticker, receipt.side, receipt.price, receipt.count, "NONE", 0.0
        )

    async def _record_fill(self, receipt: ExecutionReceipt) -> None:
        self.db.record_execution(receipt.as_dict())

    async def _broadcast(self, receipt: ExecutionReceipt) -> None:
        if self.notifier is not None:
            await self.notifier.send_execution_receipt(receipt.as_dict())

    # -- main pipeline --------------------------------------------------------

    async def execute_signal(
        self,
        signal: KingsSignal,
        *,
        spot: float | None = None,
        user_id: str | None = None,
        whale_username: str | None = None,
        channel: str = "discord",
    ) -> ExecutionReceipt:
        """Run the full autonomous pipeline for one parsed whale signal.

        Resolves the ticker, checks the quarantine kill-switch, applies the
        preemption gate, sizes the trade, then — in ``ACTIVE`` mode — submits a
        Kalshi V2 order (IOC taker, with a single top-of-book retry gated on the
        edge floor) and records + broadcasts the fill. In ``SHADOW`` / dry-run it
        records a theoretical fill instead; in ``OFF`` it is a no-op.
        """
        side = signal.side
        timeframe = "hourly" if signal.contract_type in ("60m", "hourly") else "15m"
        source = signal.source or "discord"

        target = await self._resolve_target(signal, spot)
        whale = self.db.get_whale(user_id) if user_id else None
        username = whale_username or (whale.username if whale else "") or user_id or "whale"

        receipt = ExecutionReceipt(
            ticker=target.ticker,
            timeframe=timeframe,
            side=side,
            whale_username=username,
            channel=channel or source,
            url=target.kalshi_url,
        )

        # Kill-switch: a quarantined whale's weight is zero — reject outright.
        if user_id:
            q = self.db.get_quarantine(user_id)
            if q and q["quarantined"]:
                receipt.status = "REJECTED"
                receipt.reason = f"quarantined: {q['reason']}"
                return receipt

        if self.mode == "OFF":
            receipt.status = "OFF"
            return receipt

        # Entry price + slippage ceiling.
        entry_price = await self._top_of_book_price(target, side)
        if entry_price is None:
            entry_price = signal.max_entry_price
        ceiling = self.config.price_ceiling(side)
        if entry_price is None or entry_price <= 0.0:
            receipt.status = "REJECTED"
            receipt.reason = "no_liquidity"
            return receipt
        if entry_price > ceiling:
            receipt.status = "REJECTED"
            receipt.reason = f"price {entry_price:.4f} exceeds ceiling {ceiling}"
            return receipt

        # Dynamic sizing.
        confidence = self._confidence(user_id)
        equity, cash = await self._fetch_equity()
        contracts, wager = self._size(equity, cash, entry_price, confidence)
        receipt.count = contracts
        receipt.price = entry_price
        receipt.wager_usd = wager
        receipt.equity_usd = round(equity, 2)
        receipt.notional_usd = round(entry_price * contracts, 2)

        # SHADOW / dry-run: log theoretical fill, never transmit.
        if self.mode == "SHADOW" or self.config.dry_run:
            receipt.status = "SHADOW"
            receipt.reason = "dry_run" if self.config.dry_run else "shadow_mode"
            await self._record_shadow(receipt, target)
            await self._broadcast(receipt)
            return receipt

        # Preemption gate: only high-conviction sources fire live in ACTIVE mode.
        preempt, _reason = self._preemption_eligible(channel, source, user_id)
        if not preempt:
            receipt.status = "SHADOW"
            receipt.reason = "not_preempting"
            await self._record_shadow(receipt, target)
            return receipt

        receipt.status = "PREEMPTION_FIRED"
        return await self._submit_and_record(
            receipt, target, entry_price, contracts, side, confidence, ceiling
        )

    async def _submit_and_record(
        self,
        receipt: ExecutionReceipt,
        target: MarketTarget,
        entry_price: float,
        contracts: int,
        side: str,
        confidence: float,
        ceiling: float,
    ) -> ExecutionReceipt:
        client = self._ensure_client()
        if client is None:
            receipt.status = "REJECTED"
            receipt.reason = "no_kalshi_credentials"
            return receipt

        order = AutoOrder(
            ticker=target.ticker,
            outcome_side=side,
            count=contracts,
            price=entry_price,
            time_in_force="immediate_or_cancel",
        )
        resp = await self._post_order(client, order.to_v2_body())
        order_id, filled = self._parse_fill(resp)
        if filled > 0:
            receipt.status = "FILLED"
            receipt.order_id = order_id
            receipt.filled = filled
            receipt.price = entry_price
            await self._record_fill(receipt)
            await self._broadcast(receipt)
            return receipt

        # IOC unfilled -> retry once at top-of-book if the edge floor still holds.
        new_price = await self._top_of_book_price(target, side)
        if new_price is None or new_price <= 0.0:
            receipt.status = "UNFILLED"
            receipt.reason = "ioc_unfilled_no_book"
            await self._record_fill(receipt)
            return receipt
        edge = compute_edge(confidence, new_price)
        if edge < self.config.min_edge:
            receipt.status = "UNFILLED"
            receipt.reason = f"edge {edge:.4f} < floor {self.config.min_edge}"
            await self._record_fill(receipt)
            return receipt
        if new_price > ceiling:
            receipt.status = "UNFILLED"
            receipt.reason = f"retry price {new_price:.4f} exceeds ceiling {ceiling}"
            await self._record_fill(receipt)
            return receipt

        retry = AutoOrder(
            ticker=target.ticker,
            outcome_side=side,
            count=contracts,
            price=new_price,
            time_in_force="immediate_or_cancel",
        )
        resp2 = await self._post_order(client, retry.to_v2_body())
        order_id2, filled2 = self._parse_fill(resp2)
        if filled2 > 0:
            receipt.status = "FILLED"
            receipt.order_id = order_id2
            receipt.filled = filled2
            receipt.price = new_price
        else:
            receipt.status = "UNFILLED"
            receipt.reason = "ioc_unfilled_after_retry"

        await self._record_fill(receipt)
        await self._broadcast(receipt)
        return receipt





