"""Kalshi trade-api v2 client.

Implements official REST + WebSocket access with Ed25519 or RSA-PSS request
signing, ``yes_bid_size_fp`` / ``yes_ask_size_fp`` top-of-book parsing, and a
1 req/sec async token bucket for the portfolio/balance endpoint.

Signing rules (2026 spec):
  * Signature payload is ``f"{timestamp_ms}{http_method}{path}"`` where ``path``
    has all query parameters stripped (``?`` and everything after removed).
  * Headers: ``KALSHI-ACCESS-KEY``, ``KALSHI-ACCESS-SIGNATURE``,
    ``KALSHI-ACCESS-TIMESTAMP``.
"""

from __future__ import annotations

import asyncio
import base64
import json
import logging
import math
import re
import threading
import time
from dataclasses import dataclass
from decimal import Decimal, InvalidOperation, ROUND_CEILING
from typing import Any

logger = logging.getLogger(__name__)

# Retry attempts for HTTP 429 (rate limit) with exponential backoff on every Kalshi
# request. Order placement is the hot path; a burst of BTC/ETH/SOL orders can trip the
# write budget, so a short bounded retry prevents a transient 429 from dropping a fill.
KALSHI_MAX_RETRIES = 3


class KalshiUnfilledError(RuntimeError):
    """Raised when an order was accepted but never filled within the slippage cap.

    Distinct from an HTTP 4xx/5xx rejection: the caller maps this to
    ``🚫 ORDER CANCELED/UNFILLED`` (no liquidity) rather than ``🚨 KALSHI API
    REJECTED`` (a transport/server error).
    """


# Maker orders rest on the book for at most this long before they are cancelled and
# reconciled. 25s is long enough for a resting quote to get lifted on a live 15m book
# and short enough that a dead quote never blocks the taker fallback for long.
MAKER_TTL_S = 25.0

# Terminal states that prove an order can no longer fill (safe to retry the remainder).
CANCELLED_ORDER_STATUSES = frozenset({"canceled", "cancelled", "expired", "rejected"})

# Terminal states that prove the order actually TRADED. A cancel that races a fill
# must be reported as a FILLED success — never as an execution failure and never as
# a reason to retry (a retry would duplicate an order that already filled).
FILLED_ORDER_STATUSES = frozenset({"executed", "filled"})

# ---------------------------------------------------------------------------
# HARD 40% TOTAL-ACCOUNT EXPOSURE FIREWALL (last line of defence)
# ---------------------------------------------------------------------------
# Every order path in the system (Hourly Sniper, 15m Sniper, dual executor, whale
# bot) funnels through ``KalshiClient.place_order``. ``create_order`` is a thin
# alias that delegates to it, so the gate is enforced at the ONE choke point that
# no engine can bypass. A mis-sized engine can no longer push the account past
# 40% of real equity — not per order, and not across stacked orders.
MAX_TOTAL_ACCOUNT_EXPOSURE_PCT = 0.40
# A single order may never consume more than this fraction of equity. It defaults
# to the same 40% ceiling so one order can never eat 90% of the bankroll, while a
# legitimate 30% entry (the hourly lane's normal size) still fits without being
# silently shrunk. Operators can tighten it per-client via
# ``KalshiClient(max_single_order_pct=0.15)``.
MAX_SINGLE_ORDER_PCT = 0.40
# WHALE-CALL LANE CEILING (100% REBUILD MODE).
# The Official Whale Calls lane (THE BLACK PEARL -> ``dual_executor`` -> ``kings_picks``)
# is a HUMAN-DRIVEN lane: every order is triggered by a whale signal an operator
# chose to follow, and in REBUILD MODE it is allowed to compound up to 100% of the
# REAL uninvested cash so a tiny bankroll can be rebuilt. The automated Hourly /
# 15m Sniper lanes stay hard-capped at ``MAX_TOTAL_ACCOUNT_EXPOSURE_PCT`` (40%) —
# the bypass is opt-in per call site via ``place_order(lane="whale")`` and is
# NEVER the default. The taker fee is still charged INSIDE the clamp, so the
# reserved cents can never exceed the cash Kalshi can settle.
MAX_WHALE_ACCOUNT_EXPOSURE_PCT = 1.00
# Kalshi taker fee schedule: 0.07 * count * p * (1 - p), expressed in cents.
KALSHI_TAKER_FEE_RATE = 0.07


class ExposureCapExceededError(RuntimeError):
    """Raised when an order would breach the 40% total-account exposure cap.

    ``count`` is always 0 in this failure mode: nothing was transmitted to
    Kalshi. The caller may shrink the order and retry — the exchange never saw
    the oversized request.
    """

    def __init__(
        self,
        message: str,
        *,
        committed_cents: int = 0,
        max_allowed_cents: int = 0,
        total_equity_cents: int = 0,
        requested_count: int = 0,
        price_cents: int = 0,
    ) -> None:
        super().__init__(message)
        self.committed_cents = committed_cents
        self.max_allowed_cents = max_allowed_cents
        self.total_equity_cents = total_equity_cents
        self.requested_count = requested_count
        self.price_cents = price_cents


@dataclass(frozen=True, slots=True)
class OrderReconciliation:
    """Exact, exchange-verified state of one order after a cancel attempt.

    ``filled_count`` is what actually traded; ``remaining_unfilled_count`` is what is
    still exposed (never a re-guess of the original count). ``cancel_confirmed`` is
    True only when the exchange proves the order can no longer fill, so a replacement
    retry can never duplicate an order that is still live.
    """

    order_id: str
    ticker: str | None
    status: str
    filled_count: int
    remaining_unfilled_count: int
    avg_fill_price: float | None
    cancel_confirmed: bool
    cancel_error: str | None = None
    # True when the exchange proves the order TRADED IN FULL while we were trying to
    # cancel it. Callers must return this as a FILLED success immediately: retrying
    # would duplicate an order that already filled, and reporting it as a failure
    # would hide a real position (the exact bug behind "cancel ... not confirmed").
    filled_complete: bool = False
    # The status the CANCEL call itself reported (``resp["status"]`` or
    # ``resp["order"]["status"]``). Kept separate from ``status`` so an ambiguous
    # cancel body never masks the authoritative follow-up GET.
    cancel_status: str = ""

    @property
    def terminal(self) -> bool:
        return self.status in CANCELLED_ORDER_STATUSES

    @property
    def is_filled(self) -> bool:
        """True when the order traded in full — a SUCCESS, never a retry trigger."""
        return self.filled_complete or self.status in FILLED_ORDER_STATUSES


def _order_count(order: dict[str, Any]) -> int:
    """Best-effort filled contract count from any Kalshi order payload shape.

    The V2 ``POST /portfolio/events/orders`` payload reports counts as
    fixed-point STRINGS under ``*_fp`` (``"fill_count_fp": "3.00"``) and carries
    no legacy ``filled_count`` key at all. Reading only the legacy names made a
    FULLY FILLED order look like 0 contracts — so a filled order could be
    reported as "unfilled" and its remainder retried into a duplicate position.
    """
    for key in (
        "filled_count",
        "fill_count_fp",
        "fill_count",
        "yes_fill_count",
        "no_fill_count",
    ):
        raw = order.get(key)
        if raw is None:
            continue
        try:
            return max(0, int(float(raw)))
        except (TypeError, ValueError):
            continue
    # Only per-leg counts: the order's fill is taker + maker (a resting order can
    # fill partly as taker on entry and the rest as maker), never just one leg.
    legs = 0
    seen = False
    for leg in ("taker", "maker"):
        for key in (f"{leg}_fill_count", f"{leg}_fill_count_fp"):
            raw = order.get(key)
            if raw is None:
                continue
            try:
                legs += max(0, int(float(raw)))
                seen = True
                break  # one reading per leg (int OR fixed-point, never both)
            except (TypeError, ValueError):
                continue
    return legs if seen else 0


def _order_remaining(order: dict[str, Any]) -> int | None:
    """Contracts still resting from any Kalshi order payload shape, or ``None``.

    ``None`` means "the payload never said" and must NEVER be coerced to 0: a
    cancel is only confirmed when the exchange PROVES nothing is left. The V2
    payload uses ``remaining_count_fp`` (a string such as ``"0.00"``); reading
    only the legacy ``remaining_count`` made every reconcile report ``None``,
    which is exactly why a successful cancel was never recognised.
    """
    for key in ("remaining_count", "remaining_count_fp", "remaining"):
        raw = order.get(key)
        if raw is None:
            continue
        try:
            return max(0, int(float(raw)))
        except (TypeError, ValueError):
            continue
    return None


def _order_initial(order: dict[str, Any]) -> int | None:
    """Originally requested contracts (V2 ``initial_count_fp``), or ``None``."""
    for key in ("initial_count", "initial_count_fp", "count", "count_fp"):
        raw = order.get(key)
        if raw is None:
            continue
        try:
            return max(0, int(float(raw)))
        except (TypeError, ValueError):
            continue
    return None


def _order_fill_cost_dollars(order: dict[str, Any]) -> float | None:
    """Total traded notional in dollars (taker + maker legs), or ``None``.

    V2 reports ``taker_fill_cost_dollars`` / ``maker_fill_cost_dollars`` as
    fixed-point dollar STRINGS; legacy payloads carry integer CENTS under
    ``taker_fill_cost`` / ``maker_fill_cost``. ``None`` means no leg was reported.
    """
    total = 0.0
    seen = False
    for leg in ("taker", "maker"):
        raw = order.get(f"{leg}_fill_cost_dollars")
        scale = 1.0
        if raw in (None, ""):
            raw = order.get(f"{leg}_fill_cost")
            scale = 0.01
        if raw in (None, ""):
            continue
        try:
            total += float(raw) * scale
            seen = True
        except (TypeError, ValueError):
            continue
    return round(total, 6) if seen else None


def _order_avg_fill_price(order: dict[str, Any]) -> float | None:
    """Volume-weighted fill price in dollars from the V2 fill-cost fields."""
    filled = _order_count(order)
    cost = _order_fill_cost_dollars(order)
    if filled <= 0 or cost is None or cost <= 0:
        return None
    px = cost / filled
    return round(px, 4) if 0.0 < px < 1.0 else None


def order_fill_snapshot(resp: Any) -> dict[str, Any]:
    """ONE V2-aware read of any order payload: the shared entry point for lanes.

    ``filled``/``remaining``/``initial`` accept both the V2 fixed-point strings
    (``fill_count_fp`` / ``remaining_count_fp`` / ``initial_count_fp``) and the
    legacy ints. ``avg_price`` prefers a normalized ``avg_price`` and falls back
    to ``(taker+maker)_fill_cost_dollars / filled``.
    """
    order = _order_envelope(resp)
    top = resp if isinstance(resp, dict) else {}
    filled = _order_count(order) if order else 0
    if not filled and order is not top:
        filled = _order_count(top)
    remaining = _order_remaining(order) if order else None
    if remaining is None and order is not top:
        remaining = _order_remaining(top)
    avg = None
    for raw in (order.get("avg_price") if order else None, top.get("avg_price")):
        try:
            value = float(raw)
        except (TypeError, ValueError):
            continue
        if 0.0 < value < 1.0:
            avg = value
            break
    if avg is None and order:
        avg = _order_avg_fill_price(order)
    oid = (order.get("order_id") or order.get("id")) if order else None
    return {
        "order_id": str(oid).strip() if oid else None,
        "status": str((order or {}).get("status") or "").strip().lower(),
        "filled": int(filled),
        "remaining": remaining,
        "initial": _order_initial(order) if order else None,
        "avg_price": avg,
        "fill_cost_dollars": _order_fill_cost_dollars(order) if order else None,
    }


class OrderAckUnresolvedError(RuntimeError):
    """The create-order acknowledgement carried no ``order_id`` AND the
    ``client_order_id`` lookup could not be completed.

    The order's existence is therefore INDETERMINATE — retrying would risk a
    duplicate fill. Callers must surface this to the operator (admin DM) instead
    of spamming a "missing order_id" error on every tick.
    """


def _order_envelope(resp: Any) -> dict[str, Any]:
    """Normalize ANY Kalshi V2 order response into a single order dict.

    Kalshi V2 wraps create-order acknowledgements in several shapes depending on
    the endpoint/version:

    * ``{"order": {...}}``              — ``POST /portfolio/events/orders`` (V2)
    * ``{"orders": [{...}, ...]}``      — ``POST /portfolio/orders`` (list envelope)
    * ``{"order": {"orders": [...]}}``  — nested event envelope
    * flat ``{...}``                    — reconciliation / older payloads
    * ``[{...}]``                       — a bare list body

    A ``post_only`` rejection or a ``canceled``/``rejected`` acknowledgement is a
    perfectly valid response that legitimately carries NO order id, so callers
    must never assume ``order_id`` exists — they read the status and fall back to
    the ``client_order_id`` reconciliation path instead of raising.
    """
    if isinstance(resp, dict):
        order = resp.get("order")
        if isinstance(order, dict):
            nested = order.get("orders")
            if isinstance(nested, list) and nested and isinstance(nested[0], dict):
                return nested[0]
            return order
        orders = resp.get("orders")
        if isinstance(orders, list) and orders and isinstance(orders[0], dict):
            return orders[0]
        return resp
    if isinstance(resp, list) and resp and isinstance(resp[0], dict):
        return resp[0]
    return {}


def _order_meta(resp: Any) -> dict[str, Any]:
    """Extract ``order_id``/``client_order_id``/``status``/fill counts from ANY envelope.

    ``order_id`` is ``None`` when the payload is a rejection/ack without an id —
    never an exception. ``remaining_count`` is ``None`` when the payload omits it.
    """
    order = _order_envelope(resp)
    if not order:
        return {
            "order_id": None,
            "client_order_id": None,
            "status": "",
            "filled_count": 0,
            "remaining_count": None,
        }
    order_id = order.get("order_id") or order.get("id") or order.get("orderId")
    client_id = order.get("client_order_id") or order.get("clientOrderId")
    status = str(order.get("status") or "").strip().lower()
    remaining = _order_remaining(order)
    return {
        "order_id": str(order_id).strip() if order_id else None,
        "client_order_id": str(client_id).strip() if client_id else None,
        "status": status,
        "filled_count": _order_count(order),
        "remaining_count": remaining,
    }


def _order_status_of(resp: Any) -> str:
    """Status string from a Kalshi order payload — BOTH ``status`` and ``order.status``.

    The V2 cancel endpoint returns ``{"order": {"status": "canceled"}}`` while other
    payloads return a flat ``{"status": "canceled"}``; some return both and some nest
    the order under ``{"orders": [...]}``. Reading only ONE shape is what produced the
    un-diagnosable ``cancel of order ... not confirmed ()`` message: the status was
    present in the response but every lookup missed it, so the parser reported ``""``.

    Returns the lower-cased status, or ``""`` when the payload genuinely carries none.
    """
    if not isinstance(resp, dict):
        return ""
    candidates: list[Any] = []
    nested = resp.get("order")
    if isinstance(nested, dict):
        inner = nested.get("orders")
        if isinstance(inner, list) and inner:
            candidates.append(inner[0])
        candidates.append(nested)
    orders = resp.get("orders")
    if isinstance(orders, list) and orders:
        candidates.append(orders[0])
    candidates.append(resp)
    for candidate in candidates:
        if not isinstance(candidate, dict):
            continue
        status = str(candidate.get("status") or "").strip().lower()
        if status:
            return status
    return ""


def _is_route_missing(exc: BaseException) -> bool:
    """True when ``exc`` means the HTTP ROUTE does not exist (not a business error).

    Only a 404/405/410 whose body is NOT an order-state error qualifies. An order that
    is already filled/expired/canceled also 404s on some routes, but its body carries an
    ``order``/``status`` payload — that must NOT be treated as "route missing", because
    the follow-up GET is what resolves the true state.
    """
    response = getattr(exc, "response", None)
    code = getattr(response, "status_code", None)
    if code not in (404, 405, 410):
        return False
    try:
        text = str(getattr(response, "text", "") or "").lower()
    except Exception:  # noqa: BLE001
        text = ""
    return not ("order" in text and "status" in text)


def _http_status_of(exc: BaseException) -> int | None:
    """HTTP status code carried by an ``httpx`` error, or ``None``.

    Distinct from ``_is_route_missing``: an order-state 404 (the by-id route
    simply not knowing the order yet) is a real 404 that callers must act on,
    not a "this route does not exist" signal.
    """
    response = getattr(exc, "response", None)
    code = getattr(response, "status_code", None)
    return code if isinstance(code, int) else None


def _fill_price_dollars(fill: dict[str, Any]) -> float | None:
    """Contract fill price in dollars from a ``/portfolio/fills`` row."""
    for key in ("yes_price_dollars", "no_price_dollars", "price_dollars", "price",
                "yes_price", "no_price"):
        raw = fill.get(key)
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


def _strip_query(path: str) -> str:
    """Remove ``?...`` from a URL path before signing (CRITICAL per spec)."""
    return path.split("?", 1)[0]


def _is_threshold_market(market: dict[str, Any]) -> bool:
    """True when ``market`` is an Above/Below THRESHOLD contract, not a bracket.

    Kalshi lists both Above/Below Threshold (``-T<strike>`` / ``strike_type`` in
    ``{greater, less}``) and Range/Bracket (``-B``/``-R`` / ``between``) markets
    per hour. A bracket's NO leg always trades near ``$0.98``, so it must never be
    surfaced as the active directional contract.

    The single source of truth lives in ``hourly_sniper_engine``; the import is
    deferred so this connector module has no import-time dependency on the
    execution layer (and no cycle).
    """
    from btc_edge.execution.hourly_sniper_engine import is_threshold_contract

    return bool(is_threshold_contract(market))


def _market_close_ts(market: dict[str, Any]) -> float | None:
    """Trading close of ``market`` in epoch seconds (DUAL HORIZON LOCK).

    ALWAYS prefers ``close_time`` and only falls back to ``expiration_time``
    when ``close_time`` is absent — Kalshi's ``expiration_time`` can describe a
    delayed settlement window long after trading stopped. The single source of
    truth lives in ``hourly_sniper_engine``; the import is deferred so this
    connector has no import-time dependency on the execution layer (no cycle).
    """
    from btc_edge.execution.hourly_sniper_engine import market_close_ts

    return market_close_ts(market)


def _ticker_window_ok(
    ticker: str, now: float, max_horizon_sec: float = 3600.0
) -> bool:
    """Deterministic next-day / distant-expiry hard block (deferred import).

    Parses the ``YYMMMDDHH`` token embedded in the ticker and rejects any
    contract whose settlement is further out than ``max_horizon_sec`` or belongs
    to tomorrow's calendar date. A ticker with no date token fails open.
    """
    from btc_edge.execution.hourly_sniper_engine import validate_same_window_ticker

    ok, _reason = validate_same_window_ticker(str(ticker or ""), now, max_horizon_sec)
    return bool(ok)


def _fee_per_contract(price: float) -> float:
    """Kalshi V2 taker fee per contract in dollars: 0.07 * p * (1 - p).

    Matches ``brain_lane.estimated_fee`` for the non-maker schedule so the EV gate in
    ``submit_guaranteed_order`` and the Brain lane agree on fee drag.
    """
    p = max(0.0, min(1.0, float(price)))
    return 0.07 * p * (1.0 - p)


#: Kalshi taker fee rate (see ``KALSHI_TAKER_FEE_RATE``).
_KALSHI_FEE = Decimal("0.07")


def _to_decimal(value: Any) -> Decimal:
    """Parse a Kalshi fixed-point STRING/number into an exact ``Decimal``."""
    try:
        return Decimal(str(value).strip())
    except (InvalidOperation, ValueError):
        return Decimal("0")


def fp_dollars(value: Any) -> Decimal:
    """Parse a Kalshi ``*_dollars`` string (e.g. ``"0.5350"``) exactly.

    Returns the dollar value as a ``Decimal`` with no float-rounding loss. A
    legacy integer-cent value (>1.0) is returned as-is — callers decide scaling.
    """
    return _to_decimal(value)


def fp_count(value: Any) -> Decimal:
    """Parse a Kalshi ``*_fp`` contract-count string (e.g. ``"10.00"``) exactly."""
    return _to_decimal(value)


def kalshi_taker_fee_cents(count: Any, price: Any, *, multiplier: Any = 1) -> int:
    """Exact Kalshi taker fee in WHOLE CENTS: ``ceil(M * 0.07 * C * P * (1-P))``.

    ``M`` is the series multiplier (default 1), ``C`` the contract count, ``P``
    the dollar price. Computed with ``decimal.Decimal`` + ``ROUND_CEILING`` so a
    4-decimal ``*_dollars`` price can never lose a cent to float rounding. The
    result is rounded UP to the nearest whole cent — matching Kalshi's billing
    (``ceil(0.07 * C * P * (1-P) * 100) / 100`` dollars).
    """
    m = _to_decimal(multiplier)
    c = _to_decimal(count)
    p = min(Decimal("1"), max(Decimal("0"), _to_decimal(price)))
    fee_dollars = m * _KALSHI_FEE * c * p * (Decimal("1") - p)
    cents = (fee_dollars * Decimal("100")).to_integral_value(rounding=ROUND_CEILING)
    return int(cents)


def _rate_limit_backoff(resp: Any, attempt: int) -> float:
    """Backoff for a Kalshi HTTP 429 using ``X-RateLimit-Reset`` (jittered).

    Kalshi does NOT send ``Retry-After``; it reports ``X-RateLimit-Remaining`` and
    ``X-RateLimit-Reset``. ``X-RateLimit-Reset`` is read as seconds-until-reset
    when small, or as an epoch timestamp when large. The wait is exponential
    (``2**attempt``) with uniform jitter so retry storms across accounts don't
    resynchronise into another 429 burst.
    """
    import random

    headers = getattr(resp, "headers", {}) or {}
    reset_raw = str(headers.get("X-RateLimit-Reset", "") or "").strip()
    wait = 1.0
    if reset_raw:
        try:
            value = float(reset_raw)
            if value > 100_000:  # epoch seconds -> seconds until reset
                value = value - time.time()
            wait = max(0.0, value)
        except (TypeError, ValueError):
            wait = 1.0
    exp = wait * (2 ** attempt)
    jitter = random.uniform(0.0, 0.5)
    return min(60.0, exp + jitter)


def parse_orderbook_fp(payload: Any) -> dict[str, Any]:
    """Parse a Kalshi V2 ``orderbook_fp`` payload with Decimal-exact math.

    Returns ``{"best_bid", "best_ask", "best_bid_size", "best_ask_size"}`` as
    ``Decimal``. Handles ``yes_dollars`` / ``no_dollars`` ``[price_str,
    count_str]`` levels with 4-decimal dollar prices and 2-decimal ``_fp``
    counts, so sub-cent prices never suffer float rounding.
    """
    book = payload.get("orderbook_fp") or payload.get("orderbook") or payload
    yes = book.get("yes_dollars") or book.get("yes_bid") or []
    no = book.get("no_dollars") or []

    def _levels(levels: Any) -> list[tuple[Decimal, Decimal]]:
        out: list[tuple[Decimal, Decimal]] = []
        for lvl in levels or []:
            if isinstance(lvl, (list, tuple)) and len(lvl) >= 2:
                out.append((fp_dollars(lvl[0]), fp_count(lvl[1])))
            elif isinstance(lvl, dict):
                out.append(
                    (fp_dollars(lvl.get("price", 0)), fp_count(lvl.get("size", 0)))
                )
        return out

    yes_levels = _levels(yes)
    no_levels = _levels(no)
    best_bid = max((p for p, _ in yes_levels), default=Decimal("0"))
    best_ask = min((Decimal("1") - p for p, _ in no_levels), default=Decimal("1"))
    best_bid_size = Decimal("0")
    best_ask_size = Decimal("0")
    for p, s in yes_levels:
        if p == best_bid and s > best_bid_size:
            best_bid_size = s
    for p, s in no_levels:
        ask = Decimal("1") - p
        if ask == best_ask and s > best_ask_size:
            best_ask_size = s
    return {
        "best_bid": best_bid,
        "best_ask": best_ask,
        "best_bid_size": best_bid_size,
        "best_ask_size": best_ask_size,
    }


def _client_order_id(ticker: str, side: str, action: str, count: int, price: float) -> str:
    """Unique client order id for idempotency (timestamp-based, 32 hex chars).

    Prefixed with ``AI_v3_`` so the reconciler can cleanly separate the bot's
    orders from human/manual trades on the same Kalshi account.
    """
    import hashlib

    raw = f"{ticker}|{side}|{action}|{count}|{price}|{time.time()}"
    digest = hashlib.sha256(raw.encode("utf-8")).hexdigest()[:32]
    return f"AI_v3_{digest}"


def idempotent_client_order_id(
    account_id: str, ticker: str, window_epoch: Any, side: str, price_cents: Any
) -> str:
    """Deterministic, idempotent ``client_order_id`` for one order.

    A network timeout + retry must NEVER mint a different id (which would
    double-fill the account). This id is a PURE function of the order's stable
    identity — account, ticker, settlement window, side and price — with NO
    timestamp, so retrying the same logical order reuses the SAME id and Kalshi
    de-duplicates it. Contrast with :func:`_client_order_id`, which salts in
    ``time.time()`` and is therefore only unique-per-call, not idempotent.
    """
    import hashlib

    raw = f"{account_id}|{ticker}|{window_epoch}|{side}|{price_cents}"
    digest = hashlib.sha256(raw.encode("utf-8")).hexdigest()[:24]
    return f"AI_v3_{digest}"


#: Kalshi V2 ``client_order_id`` contract: 1-64 chars from ``[A-Za-z0-9_-:+=/]``.
#: Anything else is rejected with a bare ``400 invalid_parameters`` (no details),
#: which is exactly how 157/157 Sentinel exits died (66-86 char ids with ``.``).
KALSHI_CLIENT_ORDER_ID_MAX_LEN = 64
#: House budget for ids we mint ourselves: leaves headroom for ``-iocN`` suffixes.
HOUSE_CLIENT_ORDER_ID_MAX_LEN = 40
_CLIENT_ORDER_ID_RE = re.compile(r"[A-Za-z0-9_\-:+=/]{1,64}")


def is_valid_client_order_id(client_order_id: Any) -> bool:
    """True when ``client_order_id`` satisfies the Kalshi V2 charset/length rules."""
    return isinstance(client_order_id, str) and bool(
        _CLIENT_ORDER_ID_RE.fullmatch(client_order_id)
    )


def validate_client_order_id(client_order_id: Any) -> str:
    """Return ``client_order_id`` or raise ``ValueError`` (fail closed, pre-send)."""
    if not is_valid_client_order_id(client_order_id):
        shown = str(client_order_id)
        raise ValueError(
            "invalid Kalshi client_order_id (len=%d, must match [A-Za-z0-9_-:+=/]{1,64}): %r"
            % (len(shown), shown[:80])
        )
    return client_order_id


def compact_client_order_id(prefix: str, *parts: Any, max_len: int = HOUSE_CLIENT_ORDER_ID_MAX_LEN) -> str:
    """Deterministic, Kalshi-valid id: ``<prefix>:<sha256(parts)>`` within ``max_len``.

    ``prefix`` keeps a recognizable bot tag (``qm-``/``ws-``...) for the manual-vs-bot
    classifiers; every variable part (tickers with ``.``, long tenant ids) is hashed.
    """
    import hashlib

    clean = re.sub(r"[^A-Za-z0-9_\-:+=/]", "", str(prefix))[: max(1, max_len - 13)]
    raw = "|".join(str(p) for p in parts)
    room = max(12, max_len - len(clean) - 1)
    digest = hashlib.sha256(raw.encode("utf-8")).hexdigest()[:room]
    return validate_client_order_id(f"{clean}:{digest}"[:max_len])


def build_kalshi_order_body(
    ticker: str,
    side: str,  # yes | no
    action: str,  # buy | sell
    count: int,
    price: float,  # dollars (0..1)
    order_type: str = "limit",
    post_only: bool = False,
    client_order_id: str | None = None,
    reduce_only: bool = False,
    maker_only: bool = False,
) -> dict[str, Any]:
    """Build a Kalshi V2 order body (single-book bid/ask + fixed-point dollars_fp).

    Kalshi deprecated the legacy ``POST /portfolio/orders`` (integer-cent
    ``yes_price``/``no_price``) in favor of the V2 ``POST /portfolio/events/orders``
    single-book shape. V2 fields:
      * ``side``      — "bid" (buy) or "ask" (sell), replacing ``yes``/``no`` + ``action``.
      * ``count``     — fixed-point STRING (e.g. "10.00"), not an integer.
      * ``price``     — the YES contract's price as a fixed-point STRING (e.g. "0.5600"),
                        replacing integer-cent ``yes_price``/``no_price``.

    Legacy -> V2 mapping (buying NO == selling YES at 1 - NO price):
      * yes + buy  -> bid @ YES price
      * yes + sell -> ask @ YES price
      * no  + buy  -> ask @ (1 - NO price)
      * no  + sell -> bid @ (1 - NO price)
    """
    if side == "yes":
        v2_side = "bid" if action == "buy" else "ask"
        yes_price = float(price)
    else:  # side == "no"
        v2_side = "ask" if action == "buy" else "bid"
        yes_price = 1.0 - float(price)

    # Kalshi only accepts 1..99 cents. A NaN/Inf (empty book / stale quote) or a
    # value that clamps to 0.0/1.0 previously POSTed as an "invalid price" and
    # spammed Telegram with API-rejected-order alerts. Guard + snap into range.
    if math.isnan(yes_price) or math.isinf(yes_price):
        raise ValueError(f"invalid Kalshi order price: {price!r} (side={side})")
    yes_price = max(0.01, min(0.99, yes_price))
    # Kalshi contracts trade in whole cents: the current ``*_dollars`` book fields
    # carry sub-cent precision (e.g. 0.5350 == 53.5¢), and Kalshi rejects such
    # half-cent prices with ``invalid_price``. Snap to the nearest whole cent.
    yes_price = round(yes_price, 2)
    count_val = max(1, int(math.floor(float(count))))
    return {
        "ticker": ticker,
        "side": v2_side,
        "count": f"{count_val:.2f}",
        "price": f"{yes_price:.4f}",
        "time_in_force": "good_till_canceled" if order_type == "limit" else "immediate_or_cancel",
        "post_only": bool(post_only or maker_only),
        "self_trade_prevention_type": "taker_at_cross",
        "cancel_order_on_pause": False,
        # Position-REDUCING exits (the Whale/Knight exit lane) set this so Kalshi
        # can never flip the wallet short if the position closed between our
        # positions read and the POST.
        "reduce_only": bool(reduce_only),
        "subaccount": 0,
        "exchange_index": 2,  # crypto shard (KXBTC15M/KXETH15M/KXSOL15M settle on shard 2)
        # ``client_order_id`` is the idempotency key we own. It is echoed back on
        # the order, so a missing ``order_id`` in the acknowledgement can ALWAYS be
        # resolved by looking the order up by this id instead of raising.
        # Fail closed BEFORE the POST: a malformed id is a guaranteed 400.
        "client_order_id": validate_client_order_id(
            client_order_id or _client_order_id(ticker, side, action, count_val, price)
        ),
    }


def _normalize_pem_text(material: str) -> str:
    """Rebuild a pasted Kalshi private key into valid, loadable PEM.

    ``.env`` files (and Windows environment variables) routinely carry a PEM as
    ONE line with literal ``\\n`` escapes, or with the newlines collapsed to
    spaces. This detects the ``BEGIN``/``END`` banner, strips the base64 body,
    removes EVERY whitespace character, re-chunks it into strict 64-character
    lines and re-wraps the banner so ``load_pem_private_key`` never fails on
    formatting alone.

    A non-PEM string is returned unchanged so the raw-base64 path still works.
    """
    text = str(material or "")
    # ``.env`` loaders may hand us a literal backslash-n sequence, and CRLF from
    # Windows editors may survive. Normalise both to real LF newlines first.
    text = text.replace("\\r\\n", "\n").replace("\\n", "\n").replace("\r\n", "\n")
    text = text.replace("\r", "\n")
    if "-----BEGIN" not in text:
        return text

    lines = [ln.strip() for ln in text.split("\n") if ln.strip()]
    if not lines:
        return text
    begin = next((ln for ln in lines if ln.startswith("-----BEGIN")), "")
    end = next((ln for ln in lines if ln.startswith("-----END")), "")
    if not begin or not end:
        return text
    label = begin.replace("-----BEGIN", "", 1).replace("-----", "", 1).strip()
    # Everything between the banners is base64; any whitespace/space-collapsed
    # junk is discarded before re-chunking.
    body = "".join(
        ch
        for ch in "".join(lines)
        .split(begin, 1)[-1]
        .rsplit(end, 1)[0]
        if not ch.isspace()
    )
    if not body:
        return text
    chunks = [body[i : i + 64] for i in range(0, len(body), 64)]
    rebuilt = f"-----BEGIN {label}-----\n" + "\n".join(chunks) + f"\n-----END {label}-----\n"
    return rebuilt


def _load_private_key(pem_or_b64: str):
    """Load an Ed25519 or RSA private key from PEM or raw base64.

    Returns a ``cryptography`` private key object. Raises ``ValueError`` with a
    descriptive message if the material is unrecognized.

    Handles single-line PEMs with escaped ``\\n`` sequences and space-collapsed
    PEMs — both of which are what ``.env`` and Telegram pastes actually produce.
    """
    from cryptography.hazmat.primitives import serialization

    material = pem_or_b64.strip()
    if not material:
        raise ValueError("empty private key material")

    # PEM path. Normalise formatting first so a one-line .env value loads.
    if "-----BEGIN" in material or "-----BEGIN" in material.replace("\\n", "\n"):
        material = _normalize_pem_text(material)
        try:
            return serialization.load_pem_private_key(
                material.encode(), password=None
            )
        except Exception as exc:  # noqa: BLE001
            raise ValueError(f"failed to load PEM private key: {exc}") from exc

    # Raw base64 path (Ed25519 32-byte seed or PKCS8 DER).
    try:
        raw = base64.b64decode(material, validate=True)
    except Exception as exc:  # noqa: BLE001
        raise ValueError("private key is neither PEM nor valid base64") from exc

    from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

    if len(raw) == 32:
        try:
            return Ed25519PrivateKey.from_private_bytes(raw)
        except Exception as exc:  # noqa: BLE001
            raise ValueError(f"invalid Ed25519 seed: {exc}") from exc

    try:
        return serialization.load_der_private_key(raw, password=None)
    except Exception as exc:  # noqa: BLE001
        raise ValueError(f"failed to load DER private key: {exc}") from exc


@dataclass(slots=True)
class SignedRequest:
    headers: dict[str, str]
    timestamp_ms: int


class KalshiSigner:
    """Signs Kalshi requests with Ed25519 or RSA-PSS.

    ``access_key_id`` is the public ``KALSHI-ACCESS-KEY``. ``private_key`` is
    either PEM or base64 material. Key type is auto-detected.
    """

    def __init__(self, access_key_id: str, private_key: str) -> None:
        self.access_key_id = access_key_id
        self._key = _load_private_key(private_key)

    @property
    def key_type(self) -> str:
        from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

        if isinstance(self._key, Ed25519PrivateKey):
            return "ed25519"
        return "rsa"

    def sign(self, method: str, path: str) -> SignedRequest:
        """Produce signed headers for ``method`` + ``path`` (query-stripped)."""
        from cryptography.hazmat.primitives import hashes
        from cryptography.hazmat.primitives.asymmetric import padding
        from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

        clean_path = _strip_query(path)
        timestamp_ms = int(time.time() * 1000)
        message = f"{timestamp_ms}{method.upper()}{clean_path}".encode()

        if isinstance(self._key, Ed25519PrivateKey):
            signature = self._key.sign(message)
        else:
            signature = self._key.sign(
                message,
                padding.PSS(
                    mgf=padding.MGF1(hashes.SHA256()),
                    salt_length=padding.PSS.DIGEST_LENGTH,
                ),
                hashes.SHA256(),
            )

        headers = {
            "KALSHI-ACCESS-KEY": self.access_key_id,
            "KALSHI-ACCESS-SIGNATURE": base64.b64encode(signature).decode(),
            "KALSHI-ACCESS-TIMESTAMP": str(timestamp_ms),
        }
        return SignedRequest(headers=headers, timestamp_ms=timestamp_ms)


#: Minimum spacing between ``GET /portfolio/balance`` calls PER API KEY, across every
#: KalshiClient instance in the process. Kalshi meters the balance endpoint per key
#: (1 req/s, no burst); the old per-INSTANCE bucket let ~10 instances on one key each
#: spend their own 1/s budget -> 366 balance 429s in 24h.
BALANCE_MIN_SPACING_S = 1.2
#: 401 circuit breaker: after this many consecutive auth failures on one key, stop
#: calling Kalshi with it (exponential cool-off) and flag it ``auth_failed``.
AUTH_FAIL_THRESHOLD = 3
AUTH_BACKOFF_BASE_S = 60.0
AUTH_BACKOFF_MAX_S = 1800.0


class KalshiAuthCircuitOpen(RuntimeError):
    """Raised instead of calling Kalshi while a key's 401 breaker is open."""


def key_fingerprint(key_id: Any) -> str:
    """Anonymized, stable label for an API key id (never the id itself)."""
    import hashlib

    return "key:" + hashlib.sha256(str(key_id or "anon").encode("utf-8")).hexdigest()[:10]


class SharedBalanceLimiter:
    """Per-API-key balance pacing, shared cache and 401 breaker (loop-agnostic).

    A ``threading.Lock`` (not ``asyncio.Lock``) reserves the next send slot, so
    clients living on different event loops/threads still share one budget.
    """

    def __init__(self, key: str, spacing_s: float | None = None) -> None:
        self.key = key
        self.spacing_s = float(BALANCE_MIN_SPACING_S if spacing_s is None else spacing_s)
        self.label: str | None = None
        self._lock = threading.Lock()
        self._next_slot = 0.0
        self.payload: dict[str, Any] | None = None
        self.payload_ts = 0.0
        self.auth_failures = 0
        self.auth_blocked_until = 0.0
        self.auth_failed = False
        self.auth_failed_at: float | None = None

    def reserve(self, now: float | None = None) -> float:
        """Reserve the next slot; return how long the caller must wait first."""
        now = time.monotonic() if now is None else now
        with self._lock:
            slot = max(now, self._next_slot)
            self._next_slot = slot + self.spacing_s
        return max(0.0, slot - now)

    async def acquire(self) -> None:
        wait = self.reserve()
        if wait > 0:
            await asyncio.sleep(wait)

    def publish(self, payload: dict[str, Any], ts: float) -> None:
        with self._lock:
            self.payload, self.payload_ts = payload, ts

    def fresh_payload(self, now: float, max_age_s: float) -> dict[str, Any] | None:
        with self._lock:
            if self.payload is not None and (now - self.payload_ts) < max_age_s:
                return self.payload
        return None

    def auth_open(self, now: float | None = None) -> bool:
        now = time.monotonic() if now is None else now
        return self.auth_failed and now < self.auth_blocked_until

    def record_auth_failure(self, now: float | None = None) -> None:
        now = time.monotonic() if now is None else now
        with self._lock:
            self.auth_failures += 1
            if self.auth_failures >= AUTH_FAIL_THRESHOLD:
                n = self.auth_failures - AUTH_FAIL_THRESHOLD
                backoff = min(AUTH_BACKOFF_MAX_S, AUTH_BACKOFF_BASE_S * (2 ** n))
                self.auth_blocked_until = now + backoff
                if not self.auth_failed:
                    self.auth_failed_at = time.time()
                    logger.error(
                        "Kalshi auth breaker OPEN for %s (%s): %d consecutive 401s; "
                        "pausing calls %.0fs, flagged auth_failed for /unsynced",
                        self.label or "unlabelled", self.key, self.auth_failures, backoff,
                    )
                self.auth_failed = True

    def record_success(self) -> None:
        with self._lock:
            if self.auth_failed:
                logger.info("Kalshi auth breaker CLOSED for %s (%s)", self.label or "unlabelled", self.key)
            self.auth_failures = 0
            self.auth_failed = False
            self.auth_blocked_until = 0.0
            self.auth_failed_at = None


_BALANCE_LIMITERS: dict[str, SharedBalanceLimiter] = {}
_BALANCE_LIMITERS_LOCK = threading.Lock()


def shared_balance_limiter(key_id: Any) -> SharedBalanceLimiter:
    """The process-wide limiter for one API key (created on first use)."""
    key = key_fingerprint(key_id)
    with _BALANCE_LIMITERS_LOCK:
        lim = _BALANCE_LIMITERS.get(key)
        if lim is None:
            lim = _BALANCE_LIMITERS[key] = SharedBalanceLimiter(key)
        return lim


def auth_failed_keys() -> list[dict[str, Any]]:
    """Keys whose 401 breaker tripped: ``[{key, label, failures, since}]`` (no secrets)."""
    with _BALANCE_LIMITERS_LOCK:
        lims = list(_BALANCE_LIMITERS.values())
    return [
        {"key": l.key, "label": l.label, "failures": l.auth_failures, "since": l.auth_failed_at}
        for l in lims if l.auth_failed
    ]


def reset_shared_balance_limiters() -> None:
    """Test hook: forget every per-key limiter."""
    with _BALANCE_LIMITERS_LOCK:
        _BALANCE_LIMITERS.clear()


class TokenBucket:
    """Async token bucket rate limiter (used for the balance endpoint)."""

    def __init__(self, rate_per_sec: float, capacity: float | None = None) -> None:
        self.rate = float(rate_per_sec)
        self.capacity = float(capacity if capacity is not None else rate_per_sec)
        self._tokens = self.capacity
        self._last = time.monotonic()
        self._lock = asyncio.Lock()

    async def acquire(self, tokens: float = 1.0) -> None:
        async with self._lock:
            while True:
                now = time.monotonic()
                elapsed = now - self._last
                self._tokens = min(self.capacity, self._tokens + elapsed * self.rate)
                self._last = now
                if self._tokens >= tokens:
                    self._tokens -= tokens
                    return
                deficit = tokens - self._tokens
                await asyncio.sleep(deficit / self.rate)


@dataclass(slots=True)
class OrderBookLevel:
    price: float
    size: float


@dataclass(slots=True)
class KalshiOrderBook:
    market_ticker: str
    best_bid: float
    best_ask: float
    best_bid_size: float
    best_ask_size: float
    bids: list[OrderBookLevel]
    asks: list[OrderBookLevel]

    @property
    def mid(self) -> float:
        return (self.best_bid + self.best_ask) / 2.0

    def imbalance(self, levels: int = 3) -> float:
        bid_depth = sum(lvl.size for lvl in self.bids[:levels])
        ask_depth = sum(lvl.size for lvl in self.asks[:levels])
        total = bid_depth + ask_depth
        if total <= 0:
            return 0.0
        return (bid_depth - ask_depth) / total


class KalshiClient:
    """Async REST client for the Kalshi trade-api v2."""

    def __init__(
        self,
        signer: KalshiSigner | None,
        base_url: str,
        rate_limit_balance_per_sec: float = 1.0,
        max_single_order_pct: float = MAX_SINGLE_ORDER_PCT,
        account_label: str | None = None,
    ) -> None:
        self.signer = signer
        self.base_url = base_url.rstrip("/")
        # Shared per-API-key balance limiter / cache / 401 breaker (see
        # SharedBalanceLimiter). Keyed by the signer's key id + environment.
        self._shared_balance = shared_balance_limiter(
            f"{getattr(signer, 'access_key_id', None) or 'anon'}@{self.base_url}"
        )
        if account_label:
            self._shared_balance.label = str(account_label)
        # The base URL already contains "/trade-api/v2"; extract that path prefix
        # so the signature covers the FULL path (Kalshi signs the whole path).
        from urllib.parse import urlparse

        self._base_path = urlparse(base_url).path.rstrip("/") or ""
        self._bucket = TokenBucket(rate_limit_balance_per_sec)
        # /portfolio/balance has its own metered bucket with *no burst* (1 req/sec
        # for Basic/Advanced). The portfolio poller and ensure_crypto_balance() can
        # collide within the same tick and both get 429, so cache the last result
        # for a short TTL and invalidate on any transfer that changes the balance.
        self._balance_cache: dict[str, Any] | None = None
        self._balance_cache_ts: float = 0.0
        self._balance_cache_ttl: float = 30.0
        # --- 2.0s FAST BALANCE CACHE (429-proof) ---------------------------
        # /portfolio/balance is metered at 1 req/sec with NO burst allowance. The
        # exposure firewall calls get_balance(force=True) on every order, and a
        # whale call plus its retry plus a verify read all land inside the same
        # second -> HTTP 429 -> _account_exposure() fails closed -> a live Whale
        # Call is blocked for no reason. These two fields hold the balance in
        # INTEGER CENTS plus the monotonic stamp of the last successful read, so
        # every call within 2s reuses it and never touches the endpoint twice in
        # one second. ``_cached_balance_cents`` also backs the 429 last-known-good
        # fallback (see ``get_balance``).
        self._cached_balance_cents: int | None = None
        self._cached_balance_ts: float = 0.0
        self._balance_cache_ttl_fast: float = 2.0
        # How long a cached figure may be used as a 429 fail-open fallback.
        # 600s (10 min) so a transient 429 burst can never force a false $0 read.
        self._balance_stale_fallback_s: float = 600.0
        # P2-5: NEW ENTRIES (the buy-side exposure firewall) may only size against
        # a cached figure this fresh during a 429 storm; older -> fail closed. The
        # 600s window above remains for display/general reads, and reduce-only
        # exits never depend on the balance at all.
        self._balance_entry_fallback_s: float = 60.0
        # Persist the last-known-good balance so a cold start + 429 storm still
        # sizes against the real figure instead of reading $0.
        # Per-account disk cache: the primary/partner/shipmate clients must never
        # share ONE balance file (a $0 partner would overwrite the admin's real
        # figure and vice-versa). Keyed by a short tag of the signer's key id.
        _key_tag = "default"
        if signer is not None:
            _ak = str(getattr(signer, "access_key_id", "") or "").strip()
            if _ak:
                _key_tag = _ak[:8]
        self._balance_cache_path: str = f"data/kalshi_balance_cache_{_key_tag}.json"
        self._load_balance_cache_from_disk()
        # Shadow / DRY_RUN mode. When True, ``place_order`` and
        # ``submit_guaranteed_order`` synthesize a clean, fully-acknowledged fill
        # WITHOUT transmitting anything to the exchange — so the "missing order_id"
        # error can never fire in shadow mode. Default False = live behaviour.
        self.dry_run: bool = False
        # Persistent HTTP/2 connection pool. Re-creating an AsyncClient per request
        # cost a TLS handshake on every single call, which pushed whale-call
        # placement past the 50ms budget. One pooled client keeps the sockets warm
        # so ingestion -> dual order placement -> Telegram finishes in <50ms.
        self._http: Any = None
        self._http_lock = asyncio.Lock()
        # -- HARD 40% EXPOSURE FIREWALL ------------------------------------
        # A single asyncio.Lock serializes the "read balance -> size -> submit"
        # critical section so two concurrent ``asyncio.gather`` tasks (or rapid
        # loop ticks) can NEVER read the same cash figure and double-fire two
        # 40% orders. ``_in_flight_order_cents`` counts orders this client has
        # already committed but whose fills/resting state the exchange has not
        # yet reported, so back-to-back submissions see each other.
        self._order_gate_lock = asyncio.Lock()
        self._in_flight_order_cents: int = 0
        # Optional Admin-DM hook. ``run_engine`` registers a coroutine so a hard
        # block is surfaced to Telegram; the client never imports Telegram itself.
        self.exposure_alert_hook: Any = None
        # Cached exposure snapshot. ``get_balance`` already caches for 30s, so a
        # rapid engine would otherwise size against stale cash. The snapshot is
        # therefore re-fetched on every gate check (no additional cache layer).
        self._last_exposure: dict[str, Any] | None = None
        # Per-order fraction ceiling (defaults to the 40% total ceiling).
        self.max_single_order_pct: float = max(
            0.0, min(1.0, float(max_single_order_pct))
        )

    async def _http_client(self) -> Any:
        """Lazily build the persistent ``httpx.AsyncClient(http2=True)`` pool."""
        if self._http is not None:
            return self._http
        async with self._http_lock:
            if self._http is None:
                import httpx

                limits = httpx.Limits(
                    max_connections=40, max_keepalive_connections=20, keepalive_expiry=60.0
                )
                self._http = httpx.AsyncClient(
                    base_url=self.base_url,
                    timeout=15.0,
                    limits=limits,
                    http2=True,
                )
        return self._http

    async def aclose(self) -> None:
        """Close the persistent HTTP pool (safe to call more than once)."""
        client = self._http
        self._http = None
        if client is not None:
            try:
                await client.aclose()
            except Exception as exc:  # noqa: BLE001 - shutdown must never raise
                logger.debug("kalshi client close failed: %s", exc)

    def _signed_headers(self, method: str, path: str) -> dict[str, str]:
        if self.signer is None:
            return {}
        return self.signer.sign(method, self._base_path + path).headers

    async def _request(
        self,
        method: str,
        path: str,
        *,
        params: dict[str, Any] | None = None,
        json_body: dict[str, Any] | None = None,
        allow_empty: bool = False,
    ) -> dict[str, Any]:
        """Signed request returning the decoded JSON body.

        ``allow_empty`` makes a 200/204 with a genuinely empty body return ``{}``
        instead of raising ``JSONDecodeError``. The V2 cancel endpoint legitimately
        answers ``204 No Content`` (or ``200`` with an empty body) once the order is
        gone, and treating that as a hard error is what turned a successful cancel
        into ``cancel of order ... not confirmed ()``.
        """
        import httpx

        client = await self._http_client()
        if True:  # keep the retry block indentation stable across both pools
            resp: httpx.Response | None = None
            for attempt in range(KALSHI_MAX_RETRIES):
                # Re-sign on EVERY attempt so ``KALSHI-ACCESS-TIMESTAMP`` is generated
                # right before dispatch. Reusing a signature across a 429 backoff can
                # exceed Kalshi's timestamp skew window and surface as a bogus 401.
                headers = self._signed_headers(method, path)
                headers.setdefault("Content-Type", "application/json")
                resp = await client.request(
                    method, path, params=params, json=json_body, headers=headers
                )
                if resp.status_code != 429:
                    break
                # Rate-limited: Kalshi sends X-RateLimit-Reset (NOT Retry-After).
                backoff = _rate_limit_backoff(resp, attempt)
                logger.warning(
                    "Kalshi 429 (attempt %d/%d) on %s %s — backing off %.1fs",
                    attempt + 1, KALSHI_MAX_RETRIES, method, path, backoff,
                )
                await asyncio.sleep(backoff)

            if resp is None:  # pragma: no cover - defensive
                raise RuntimeError(f"Kalshi {method} {path}: no response")

            if resp.status_code >= 400:
                body_text = resp.text[:2000]
                if resp.status_code == 410:
                    logger.error(
                        "Kalshi HTTP 410 Gone (deprecated endpoint) on %s %s: %s",
                        method, path, body_text,
                    )
                elif resp.status_code == 400:
                    logger.error(
                        "Kalshi HTTP 400 Bad Request (schema mismatch) on %s %s: %s",
                        method, path, body_text,
                    )
                else:
                    logger.error(
                        "Kalshi HTTP %d on %s %s: %s",
                        resp.status_code, method, path, body_text,
                    )
                resp.raise_for_status()
            if allow_empty and not (resp.text or "").strip():
                # 204 No Content / empty 200: a valid "the thing is gone" answer.
                return {}
            if allow_empty:
                try:
                    return resp.json()
                except ValueError:
                    return {}
            return resp.json()

    @staticmethod
    def _balance_cents_from(payload: Any) -> int | None:
        """Extract the available-cash figure from a balance payload in integer cents."""
        if not isinstance(payload, dict):
            return None
        try:
            raw = payload.get("balance")
            if raw is not None:
                return max(0, int(round(float(str(raw).strip()))))
            dollars = payload.get("balance_dollars")
            if dollars is not None:
                return max(0, int(round(float(dollars) * 100)))
        except (TypeError, ValueError):
            return None
        return None

    @staticmethod
    def _is_rate_limited(exc: BaseException) -> bool:
        """True when ``exc`` represents an HTTP 429 from the exchange."""
        for attr in ("status_code", "code"):
            try:
                if int(getattr(exc, attr, 0) or 0) == 429:
                    return True
            except (TypeError, ValueError):
                pass
        response = getattr(exc, "response", None)
        try:
            if int(getattr(response, "status_code", 0) or 0) == 429:
                return True
        except (TypeError, ValueError):
            pass
        text = str(exc).lower()
        return "429" in text or "too many requests" in text

    def _fast_cached_balance(self, now: float) -> dict[str, Any] | None:
        """Return the payload when a read succeeded within the 2.0s fast TTL."""
        if (
            self._balance_cache is not None
            and self._cached_balance_cents is not None
            and (now - self._cached_balance_ts) < self._balance_cache_ttl_fast
        ):
            return self._balance_cache
        return None

    def _stale_fallback_balance(
        self, now: float, max_age_s: float | None = None
    ) -> dict[str, Any] | None:
        """Last-known-good payload for a 429 fail-open, or None when too old.

        A 429 on /portfolio/balance must NEVER block a live Whale Call. Inside the
        60s stale window we synthesise a payload from the cached cents, NETTED of
        ``_in_flight_order_cents`` — so the exposure firewall sizes against real,
        recent cash minus whatever this client has already committed, instead of
        failing closed and dropping the call.
        """
        if self._cached_balance_cents is None:
            return None
        age = now - self._cached_balance_ts
        limit = self._balance_stale_fallback_s if max_age_s is None else float(max_age_s)
        if age >= limit:
            return None
        net_cents = max(
            0, int(self._cached_balance_cents) - int(self._in_flight_order_cents)
        )
        payload: dict[str, Any] = dict(self._balance_cache or {})
        payload["balance"] = net_cents
        payload["balance_dollars"] = round(net_cents / 100.0, 2)
        payload["cached_fallback"] = True
        payload["cached_age_s"] = round(age, 2)
        return payload

    def _load_balance_cache_from_disk(self) -> None:
        """Restore the last-known-good balance from disk (cold-start 429 shield).

        ``_cached_balance_ts`` is a monotonic clock and meaningless across
        processes, so on load we re-anchor it to ``time.monotonic()`` NOW and
        only keep the figure if the persisted wall-clock stamp is under 24h old.
        """
        try:
            import json
            from pathlib import Path

            p = Path(self._balance_cache_path)
            if not p.exists():
                return
            raw = json.loads(p.read_text(encoding="utf-8"))
            wall_ts = float(raw.get("wall_ts") or 0.0)
            if time.time() - wall_ts > 86_400:
                return  # stale persisted figure — discard
            if isinstance(raw.get("payload"), dict):
                self._balance_cache = raw["payload"]
            cents = raw.get("cents")
            if cents is not None:
                self._cached_balance_cents = int(cents)
                # Re-anchor OLD (not NOW) so the 2s fast cache / 30s TTL never return
                # the persisted figure as if it were a live read — it must only ever
                # serve as the 429 last-known-good fallback (600s window).
                self._cached_balance_ts = time.monotonic() - 120.0
        except Exception:  # noqa: BLE001 - a broken cache must never break startup
            logger.debug("kalshi balance disk-cache load failed")

    def _save_balance_cache_to_disk(self) -> None:
        """Persist the last-known-good balance (best-effort, never raises)."""
        try:
            import json
            from pathlib import Path

            p = Path(self._balance_cache_path)
            p.parent.mkdir(parents=True, exist_ok=True)
            p.write_text(
                json.dumps({
                    "payload": self._balance_cache,
                    "cents": self._cached_balance_cents,
                    "wall_ts": time.time(),
                }),
                encoding="utf-8",
            )
        except Exception:  # noqa: BLE001
            logger.debug("kalshi balance disk-cache save failed")

    async def get_balance(
        self, force: bool = False, strict: bool = False, max_stale_s: float | None = None
    ) -> dict[str, Any]:
        """Get portfolio balance, rate-limited to <= 1 req/sec.

        Returns a cached snapshot when one was fetched within the TTL, so the
        portfolio poller and ``ensure_crypto_balance`` don't both hammer the
        no-burst balance bucket and trip 429s.

        ``force=True`` skips the 30s TTL cache — the exposure firewall MUST size
        against live cash, because a 30s-old balance is exactly what lets a rapid
        loop read the same figure twice and double-fire. It does NOT skip the 2.0s
        fast cache: /portfolio/balance allows one request per second with no burst,
        so a second read inside the same second is guaranteed to 429 and would
        fail the firewall closed for no reason.

        429 handling: one 350ms retry, then the last-known-good cached figure when
        it is younger than ``max_stale_s`` (default: the 600s general window; the
        entry firewall passes 60s). Older/absent -> raise (fail closed).
        """
        now = time.monotonic()
        # 2.0s fast path: absorbs the order + retry + verify burst in one second.
        fast = self._fast_cached_balance(now)
        if fast is not None:
            return fast
        shared = self._shared_balance
        # Sibling instance on the SAME key read it within the fast window: reuse.
        sibling = shared.fresh_payload(now, self._balance_cache_ttl_fast)
        if sibling is not None:
            self._adopt_balance(sibling, shared.payload_ts)
            return sibling
        # 401 breaker open: never hammer Kalshi with a dead key.
        if shared.auth_open(now):
            raise KalshiAuthCircuitOpen(
                f"balance auth breaker open for {shared.label or shared.key}"
            )
        if (
            not force
            and self._balance_cache is not None
            and (now - self._balance_cache_ts) < self._balance_cache_ttl
        ):
            return self._balance_cache

        await self._bucket.acquire(1.0)
        await shared.acquire()
        try:
            data = await self._request("GET", "/portfolio/balance")
        except Exception as exc:
            if self._is_auth_failure(exc):
                shared.record_auth_failure()
            # --- 429: retry ONCE on the next shared per-key slot (>=1.2s) ----
            if self._is_rate_limited(exc):
                logger.warning(
                    "Kalshi 429 on GET /portfolio/balance — retrying once on next per-key slot"
                )
                await shared.acquire()
                try:
                    data = await self._request("GET", "/portfolio/balance")
                except Exception as retry_exc:
                    fallback = self._stale_fallback_balance(
                        time.monotonic(), max_age_s=max_stale_s
                    )
                    if fallback is not None:
                        logger.warning(
                            "Kalshi 429 persisted (%s) — using last-known-good "
                            "balance %dc (age %.1fs) so the Whale Call is NOT blocked",
                            retry_exc, self._cached_balance_cents,
                            time.monotonic() - self._cached_balance_ts,
                        )
                        return fallback
                    logger.error(
                        "Kalshi 429 persisted and no cached balance — propagating"
                    )
                    raise
            else:
                # Non-429 transient failure: same last-known-good contract, but only
                # when the caller did not demand strict freshness.
                fallback = self._stale_fallback_balance(
                    time.monotonic(), max_age_s=max_stale_s
                )
                if not strict and fallback is not None:
                    return fallback
                raise

        self._balance_cache = data
        self._balance_cache_ts = time.monotonic()
        cents = self._balance_cents_from(data)
        if cents is not None:
            self._cached_balance_cents = cents
            self._cached_balance_ts = self._balance_cache_ts
            shared.publish(data, self._balance_cache_ts)
        shared.record_success()
        self._save_balance_cache_to_disk()
        return data

    def _adopt_balance(self, data: dict[str, Any], ts: float) -> None:
        """Take a sibling instance's (same key) fresh balance as our own cache."""
        cents = self._balance_cents_from(data)
        self._balance_cache = data
        self._balance_cache_ts = ts
        if cents is not None:
            self._cached_balance_cents = cents
            self._cached_balance_ts = ts

    @staticmethod
    def _is_auth_failure(exc: Exception) -> bool:
        resp = getattr(exc, "response", None)
        code = getattr(resp, "status_code", None)
        if code == 401:
            return True
        return "401" in str(exc) and "unauthorized" in str(exc).lower()

    def _apply_buy_to_balance_cache(self, count: float, price: float, filled: float) -> None:
        """Fill-driven cache update for a BUY, mirroring how Kalshi books it.

        Cash drops by the WHOLE order's collateral (filled + resting: Kalshi holds
        resting collateral out of ``balance``) plus the taker-fee ceiling, and the
        FILLED part moves into ``portfolio_value`` at fully-loaded cost, so the
        exposure firewall's ``committed = positions + resting`` never under-counts.
        Resting collateral is still summed from the live resting-order list. Sells
        never credit. The adjusted figure only lives for the 2.0s fast window; after
        that a live (per-key paced) read takes over.
        """
        if self._cached_balance_cents is None or self._balance_cache is None:
            self._balance_cache = None
            return
        try:
            p, n, f = float(price), float(count), max(0.0, float(filled))
        except (TypeError, ValueError):
            self._balance_cache = None
            return
        # Same fully-loaded unit cost as the firewall's clamp (ceil fee per contract).
        price_cents = int(round(p * 100.0))
        unit = price_cents + int(math.ceil(
            KALSHI_TAKER_FEE_RATE * (price_cents / 100.0) * (1 - price_cents / 100.0) * 100
        ))
        cash_debit = int(math.ceil(n)) * unit
        filled_cost = int(math.ceil(f)) * unit
        cents = max(0, int(self._cached_balance_cents) - cash_debit)
        payload = dict(self._balance_cache)
        try:
            pv = int(round(float(str(payload.get("portfolio_value") or 0))))
        except (TypeError, ValueError):
            self._balance_cache = None
            return
        payload["balance"] = cents
        payload.pop("balance_dollars", None)
        payload["portfolio_value"] = pv + filled_cost
        payload["fill_adjusted"] = True
        now = time.monotonic()
        self._balance_cache = payload
        self._balance_cache_ts = now
        self._cached_balance_cents = cents
        self._cached_balance_ts = now
        self._shared_balance.publish(payload, now)

    async def get_verified_liquid_cash(self) -> float:
        """Settled cash in dollars MINUS collateral already committed to resting orders.

        ``/portfolio/balance`` reports ``balance`` (available cash in cents) plus
        ``portfolio_value``. ``balance`` already excludes collateral on resting orders
        on Kalshi, but the value is cached for 30s, so an order placed inside that TTL
        window can leave us over-stating free cash. We therefore recompute from the
        *live* order list: every resting buy order still holds ``remaining_count *
        price`` of collateral until it fills or is cancelled.

        Fails closed: if either the balance or the open-order list cannot be read, this
        raises so callers size against zero rather than guessing.
        """
        balance = await self.get_balance()
        if not isinstance(balance, dict):
            raise RuntimeError("balance payload unavailable")
        raw_balance = balance.get("balance")
        if raw_balance is not None:
            cash = float(raw_balance) / 100.0
        else:
            raw_dollars = balance.get("balance_dollars")
            if raw_dollars is None:
                raise RuntimeError("balance payload missing balance")
            cash = float(raw_dollars)

        collateral = 0.0
        orders = await self.get_orders()
        rows = orders.get("orders", []) if isinstance(orders, dict) else []
        for order in rows or []:
            if not isinstance(order, dict):
                continue
            if str(order.get("action") or "buy").lower() != "buy":
                continue
            status = str(order.get("status") or "").lower()
            if status in CANCELLED_ORDER_STATUSES or status in {"executed", "filled"}:
                continue
            remaining_n = _order_remaining(order) or 0
            if remaining_n <= 0:
                continue
            price = _fill_price_dollars(order)
            if price is None:
                continue
            collateral += remaining_n * price

        liquid = round(max(0.0, cash - collateral), 2)
        logger.info(
            "verified liquid cash: cash=$%.2f collateral=$%.2f -> liquid=$%.2f",
            cash, collateral, liquid,
        )
        return liquid

    async def intra_account_transfer(
        self,
        amount_centicents: int,
        source_exchange_shard: int = 0,
        destination_exchange_shard: int = 2,
    ) -> dict[str, Any]:
        """Move balance between exchange shards within the same account.

        KXBTC15M settles on exchange shard 2 (the crypto/BTC exchange). The API
        does NOT auto-convert USD the way the web app does, so we explicitly move
        USD (shard 0) -> crypto (shard 2) before placing orders. ``amount`` is an
        integer number of centicents (10_000 == $1.00; 100 == $0.01).
        """
        import uuid

        body = {
            "source": "event_contract",
            "destination": "event_contract",
            "amount": int(amount_centicents),
            "client_transfer_id": str(uuid.uuid4()),
            "source_exchange_shard": int(source_exchange_shard),
            "destination_exchange_shard": int(destination_exchange_shard),
            "source_subaccount": 0,
            "destination_subaccount": 0,
        }
        result = await self._request(
            "POST", "/portfolio/intra_exchange_instance_transfer", json_body=body
        )
        # The transfer moves money between shards, so any cached balance is stale.
        self._balance_cache = None
        return result

    async def ensure_crypto_balance(self, min_dollars: float = 5.0) -> bool:
        """Top up the crypto (shard 2) balance from USD (shard 0) if it is low.

        Returns True when a USD -> crypto conversion was submitted, False when the
        crypto balance was already sufficient (or there was no USD to move).
        """
        bal = await self.get_balance()
        usd = 0.0
        crypto = 0.0
        for b in bal.get("balance_breakdown", []) or []:
            idx = b.get("exchange_index")
            amt = float(b.get("balance") or 0.0)
            if idx == 0:
                usd = amt
            elif idx == 2:
                crypto = amt
        if crypto >= min_dollars:
            return False
        need = min_dollars - crypto
        move = min(need, max(0.0, usd - 0.10))
        if move <= 0.0:
            return False
        # ``amount`` is centicents: dollars * 10_000.
        await self.intra_account_transfer(amount_centicents=int(round(move * 10_000.0)))
        return True

    async def get_markets(
        self,
        ticker: str | None = None,
        status: str | None = None,
        series_ticker: str | None = None,
        limit: int | None = None,
    ) -> dict[str, Any]:
        params: dict[str, Any] = {}
        if ticker:
            params["tickers"] = ticker
        if series_ticker:
            params["series_ticker"] = series_ticker
        if status:
            params["status"] = status
        if limit:
            params["limit"] = limit
        return await self._request("GET", "/markets", params=params)

    async def get_settled_btc_markets(self, limit: int = 200) -> list[dict[str, Any]]:
        """Fetch settled KXBTC15M markets (real resolved BTC up/down windows)."""
        data = await self.get_markets(series_ticker="KXBTC15M", status="settled", limit=limit)
        return data.get("markets", []) if isinstance(data, dict) else []

    async def get_btc_markets(self) -> list[dict[str, Any]]:
        """Fetch the KXBTC15M series (15-minute BTC up/down markets)."""
        data = await self._request(
            "GET", "/markets", params={"series_ticker": "KXBTC15M", "limit": 200}
        )
        return data.get("markets", []) if isinstance(data, dict) else []

    async def get_series_markets(self, series_ticker: str) -> list[dict[str, Any]]:
        """Fetch any 15m up/down series (KXBTC15M / KXETH15M / KXSOL15M)."""
        data = await self._request(
            "GET", "/markets", params={"series_ticker": series_ticker, "limit": 200}
        )
        return data.get("markets", []) if isinstance(data, dict) else []

    async def get_series_markets_paged(
        self,
        series_ticker: str,
        *,
        status: str | None = "open",
        limit: int = 200,
        max_pages: int = 6,
    ) -> list[dict[str, Any]]:
        """Fetch a full series ladder, following ``cursor`` pages.

        ``status="open"`` is essential for strike ladders: Kalshi's ``/markets``
        default filter returns only ``initialized`` (not-yet-tradable) markets,
        and a single 200-row page omits the at-the-money strikes on large ladders
        such as ``KXBTCD``.
        """
        out: list[dict[str, Any]] = []
        params: dict[str, Any] = {"series_ticker": series_ticker, "limit": limit}
        if status:
            params["status"] = status
        for _ in range(max(1, max_pages)):
            data = await self._request("GET", "/markets", params=params)
            markets = data.get("markets", []) if isinstance(data, dict) else []
            out.extend(markets)
            cursor = data.get("cursor") if isinstance(data, dict) else None
            if not cursor or not markets:
                break
            params = {**params, "cursor": cursor}
        return out

    async def discover_hourly_markets(
        self,
        series_ticker: str = "KXBTCD",
        target_hours_est: list[int] | None = None,
        horizon_seconds: float = 2 * 3600.0,
    ) -> list[dict[str, Any]]:
        """Discover the active hourly BTC markets for the next 1–2 hours.

        Fetches the hourly series (``KXBTCD`` — the hourly above/below strike
        ladder), keeps only markets whose ``close_time`` falls within
        ``horizon_seconds`` of now and that are still open, and annotates each with
        its Eastern (EST/EDT, DST-aware) settlement hour plus an
        ``in_target_window`` flag. Returns a list of annotated market dicts.
        """
        from datetime import UTC, datetime
        from zoneinfo import ZoneInfo

        tz = ZoneInfo("America/New_York")
        target = set(target_hours_est if target_hours_est is not None else [15, 17])
        now = time.time()
        markets = await self.get_series_markets(series_ticker)
        out: list[dict[str, Any]] = []
        for m in markets:
            # DUAL HORIZON LOCK: ``t_rem`` is always measured from the trading
            # ``close_time`` (falling back to ``expiration_time`` only when it is
            # absent), never from a delayed settlement window.
            close_ts = _market_close_ts(m)
            if close_ts is None:
                continue
            if close_ts < now or close_ts - now > horizon_seconds:
                continue
            status = (m.get("status") or "").lower()
            if status in {"closed", "finalized", "settled", "initialized"}:
                continue
            # Directional hourly contracts ONLY: a Range/Bracket (``-B``/``-R`` /
            # ``between``) market's NO leg trades near $0.98 and must never be
            # surfaced as the active hourly contract.
            if not _is_threshold_market(m):
                continue
            # Hard next-day / distant-expiry block on the ticker's own date token.
            # Never allow more than 60 minutes out, even when the lookahead is 2h.
            if not _ticker_window_ok(
                str(m.get("ticker") or ""), now, min(float(horizon_seconds), 3600.0)
            ):
                logger.info("hourly discovery rejected distant ticker: %s", m.get("ticker"))
                continue
            close_est = datetime.fromtimestamp(close_ts, tz=UTC).astimezone(tz)
            entry = dict(m)
            entry["close_ts"] = close_ts
            entry["close_hour_est"] = close_est.hour
            entry["in_target_window"] = close_est.hour in target
            out.append(entry)
        return out

    async def discover_hourly_series(
        self,
        series_tickers: list[str],
        target_hours_est: list[int] | None = None,
        horizon_seconds: float = 2 * 3600.0,
    ) -> list[dict[str, Any]]:
        """Discover active hourly markets across multiple series (KXBTCD + KXETHD).

        Fetches each series, keeps markets closing within ``horizon_seconds`` that
        are still open, and annotates each with ``series_ticker``, ``close_ts``,
        ``close_hour_est`` (DST-aware) and ``in_target_window``. A failure on one
        series is logged precisely and never aborts the scan of the others.
        """
        from datetime import UTC, datetime
        from zoneinfo import ZoneInfo

        tz = ZoneInfo("America/New_York")
        target = set(target_hours_est if target_hours_est is not None else [15, 17])
        now = time.time()
        out: list[dict[str, Any]] = []
        for series in series_tickers:
            try:
                markets = await self.get_series_markets(series)
            except Exception as exc:  # noqa: BLE001 - one series failure must not kill the scan
                logger.warning("hourly discovery failed for %s: %s", series, exc)
                continue
            for m in markets:
                # DUAL HORIZON LOCK: measure ``t_rem`` from the trading close.
                close_ts = _market_close_ts(m)
                if close_ts is None:
                    continue
                if close_ts < now or close_ts - now > horizon_seconds:
                    continue
                status = (m.get("status") or "").lower()
                if status in {"closed", "finalized", "settled", "initialized"}:
                    continue
                # Directional hourly contracts ONLY — never a Range/Bracket market.
                if not _is_threshold_market(m):
                    continue
                # Hard next-day / distant-expiry block on the ticker's date token.
                # Never allow more than 60 minutes out, even when the lookahead is 2h.
                if not _ticker_window_ok(
                    str(m.get("ticker") or ""), now, min(float(horizon_seconds), 3600.0)
                ):
                    logger.info(
                        "hourly series rejected distant ticker: %s", m.get("ticker")
                    )
                    continue
                close_est = datetime.fromtimestamp(close_ts, tz=UTC).astimezone(tz)
                entry = dict(m)
                entry["series_ticker"] = series
                entry["close_ts"] = close_ts
                entry["close_hour_est"] = close_est.hour
                entry["in_target_window"] = close_est.hour in target
                out.append(entry)
        return out

    async def get_orderbook(self, ticker: str) -> dict[str, Any]:
        return await self._request("GET", f"/markets/{ticker}/orderbook")

    async def _pretrade_book(
        self, ticker: str, side: str, ceiling: float
    ) -> dict[str, Any] | None:
        """``pretrade_ioc_book_check`` on the live book, or ``None`` (no data).

        ``None`` — a fetch failure or a payload with no orderbook — lets the IOC
        proceed exactly as before: the guard only acts on book data it HAS.
        """
        try:
            payload = await self.get_orderbook(ticker)
        except Exception as exc:  # noqa: BLE001 - the guard must never block on I/O
            logger.warning("IOC pre-trade book fetch failed for %s: %s", ticker, exc)
            return None
        if not isinstance(payload, dict) or not (
            isinstance(payload.get("orderbook_fp"), dict)
            or isinstance(payload.get("orderbook"), dict)
        ):
            return None
        return pretrade_ioc_book_check(parse_orderbook(payload, ticker), side, ceiling)

    async def _log_slippage_miss(
        self,
        ticker: str,
        price: float,
        max_slippage_cents: int,
        lane: str = "default",
    ) -> None:
        """Read-only diagnostic for a slippage-cap miss (never alters execution).

        Fetches the CURRENT book and logs the spread width, the best bid/ask (with
        sizes) and the ask depth at/below the chase ceiling, then schedules a
        fire-and-forget re-check so the operator can see where the book moved a few
        seconds AFTER the miss. Every step is best-effort — it must never mask the
        original ``KalshiUnfilledError`` or raise into the order path.
        """
        try:
            payload = await self.get_orderbook(ticker)
            book = parse_orderbook(payload, ticker)
        except Exception as exc:  # noqa: BLE001 - diagnostics must never mask the miss
            logger.info("slippage diagnostic: book read failed (%s): %s", ticker, exc)
            return
        logger.info(
            "%s", format_slippage_miss_diagnostic(book, price, max_slippage_cents, lane)
        )
        try:
            asyncio.ensure_future(
                self._log_post_skip_book(ticker, price, max_slippage_cents, lane)
            )
        except Exception:  # noqa: BLE001 - a closed loop must never raise
            pass

    async def _log_post_skip_book(
        self,
        ticker: str,
        price: float,
        max_slippage_cents: int,
        lane: str = "default",
    ) -> None:
        """Log the book a few seconds after a miss (post-skip price movement)."""
        del max_slippage_cents  # reserved for future use; not needed for the movement
        try:
            await asyncio.sleep(3.0)
            payload = await self.get_orderbook(ticker)
            book = parse_orderbook(payload, ticker)
        except Exception:  # noqa: BLE001 - best-effort, never raises into the loop
            return
        try:
            moved_cents = round((book.best_ask - float(price)) * 100, 2)
        except (TypeError, ValueError):
            moved_cents = 0.0
        logger.info(
            "post-skip book [%s] lane=%s ask=%.2f bid=%.2f move_from_start=%+.2fc",
            ticker, lane, book.best_ask, book.best_bid, moved_cents,
        )

    async def get_market(self, ticker: str) -> dict[str, Any]:
        """Fetch ONE market by ticker (``GET /markets/{ticker}``).

        Returns the market object itself (not the ``{"market": ...}`` envelope) so
        settlement grading can read ``status`` / ``result`` / ``settlement_value``
        directly. An empty dict is returned when the payload is unexpected.
        """
        if not ticker:
            return {}
        payload = await self._request("GET", f"/markets/{ticker}")
        if not isinstance(payload, dict):
            return {}
        market = payload.get("market")
        if isinstance(market, dict):
            return market
        return payload

    async def _account_exposure(self) -> dict[str, Any]:
        """Live account exposure snapshot in integer cents.

        ``balance`` from Kalshi is *available cash* (already excludes collateral
        on resting orders) and ``portfolio_value`` is the marked value of open
        positions. Resting buy orders still hold collateral until they fill or
        cancel, so they are summed from the live order list.

        Fails closed: an unreadable balance/order payload raises so callers size
        against zero rather than guessing.
        """
        # ``force`` bypasses the 30s TTL cache and ``strict`` refuses the stale
        # fallback: the firewall must size against LIVE cash or fail closed.
        balance = await self.get_balance(
            force=True, strict=True, max_stale_s=self._balance_entry_fallback_s
        )
        if not isinstance(balance, dict):
            raise RuntimeError("balance payload unavailable")

        def _cents(v: Any) -> int:
            try:
                return max(0, int(round(float(str(v).strip()))))
            except (TypeError, ValueError):
                return 0

        raw_cash = balance.get("balance")
        if raw_cash is not None:
            cash_cents = _cents(raw_cash)
        else:
            # ``balance_dollars`` is a dollar string; convert to cents.
            try:
                cash_cents = max(
                    0, int(round(float(balance.get("balance_dollars") or 0.0) * 100))
                )
            except (TypeError, ValueError):
                raise RuntimeError("balance payload missing balance") from None
        open_positions_cents = _cents(balance.get("portfolio_value"))

        resting_cents = 0
        orders = await self.get_orders(status="resting")
        rows = orders.get("orders", []) if isinstance(orders, dict) else []
        for row in rows or []:
            if not isinstance(row, dict):
                continue
            if str(row.get("action") or "buy").lower() != "buy":
                continue
            status = str(row.get("status") or "").lower()
            if status in CANCELLED_ORDER_STATUSES or status in {"executed", "filled"}:
                continue
            try:
                remaining = int(
                    float(row.get("remaining_count_fp") or row.get("remaining_count") or 0)
                )
            except (TypeError, ValueError):
                continue
            if remaining <= 0:
                continue
            px = _fill_price_dollars(row)
            if not px or px <= 0:
                continue
            resting_cents += int(round(remaining * px * 100))

        total_equity_cents = cash_cents + open_positions_cents + resting_cents
        committed_cents = (
            open_positions_cents + resting_cents + int(self._in_flight_order_cents)
        )
        snapshot = {
            "cash_cents": cash_cents,
            "open_positions_cents": open_positions_cents,
            "resting_order_cost_cents": resting_cents,
            "in_flight_cents": int(self._in_flight_order_cents),
            "total_equity_cents": total_equity_cents,
            "current_committed_cents": committed_cents,
            "max_allowed_total_exposure_cents": int(
                total_equity_cents * MAX_TOTAL_ACCOUNT_EXPOSURE_PCT
            ),
            "max_single_order_cents": int(total_equity_cents * self.max_single_order_pct),
            "remaining_allowance_cents": max(
                0,
                int(total_equity_cents * MAX_TOTAL_ACCOUNT_EXPOSURE_PCT) - committed_cents,
            ),
        }
        self._last_exposure = snapshot
        return snapshot

    async def _enforce_exposure_cap(
        self,
        *,
        ticker: str,
        side: str,
        action: str,
        count: int,
        price: float,
        lane: str = "default",
        bypass_cap: bool = False,
    ) -> tuple[int, dict[str, Any]]:
        """Clamp ``count`` so total committed exposure can never exceed the cap.

        Returns ``(allowed_count, snapshot)``. Raises
        :class:`ExposureCapExceededError` when even ONE contract would breach the
        ceiling — in that case nothing is transmitted to Kalshi.

        Two ceilings exist and the lane selects which one binds:

        * ``lane="default"`` (Hourly Sniper, 15m Sniper, everything else) -> the
          HARD 40% of total equity rule in
          :data:`MAX_TOTAL_ACCOUNT_EXPOSURE_PCT`.
        * ``lane="whale"`` (or ``bypass_cap=True``) -> 100% of the REAL
          uninvested cash (:data:`MAX_WHALE_ACCOUNT_EXPOSURE_PCT`), so the
          Official Whale Calls lane can compound a small rebuild bankroll.
          ``cash_cents`` already excludes collateral tied up on resting orders,
          so only in-flight reservations are netted out here — subtracting the
          resting collateral a second time would double-count it.

        Sell orders reduce exposure and are never capped.
        """
        if str(action).lower() != "buy":
            # Sells / reduce-only exits are NEVER capped and must NEVER be blocked
            # by a balance outage. They also no longer READ the balance at all: the
            # old telemetry snapshot spent a /portfolio/balance call (and its 429
            # retry) on every exit, during exactly the storms exits must survive.
            return count, {"balance_skipped": "reduce_exposure", "allowed_count": int(count)}

        snap = await self._account_exposure()

        price_cents = max(0, int(round(float(price) * 100)))
        if price_cents <= 0:
            snap["allowed_count"] = int(count)
            return count, snap

        whale_lane = bool(bypass_cap) or str(lane or "").strip().lower() == "whale"
        total_equity = snap["total_equity_cents"]
        if whale_lane:
            cash_cents = snap["cash_cents"]
            max_allowed = int(cash_cents * MAX_WHALE_ACCOUNT_EXPOSURE_PCT)
            max_single = max_allowed
            committed = int(snap["in_flight_cents"])
            remaining = max(0, max_allowed - committed)
            snap["lane"] = "whale"
            snap["cap_pct"] = MAX_WHALE_ACCOUNT_EXPOSURE_PCT
            snap["max_allowed_total_exposure_cents"] = max_allowed
            snap["max_single_order_cents"] = max_single
            snap["remaining_allowance_cents"] = remaining
        else:
            committed = snap["current_committed_cents"]
            max_allowed = snap["max_allowed_total_exposure_cents"]
            max_single = snap["max_single_order_cents"]
            remaining = snap["remaining_allowance_cents"]

        # One contract's fully-loaded cost (contract + estimated taker fee).
        fee_per = math.ceil(
            KALSHI_TAKER_FEE_RATE * (price_cents / 100.0) * (1 - price_cents / 100.0) * 100
        )
        unit_cost_cents = price_cents + int(fee_per)

        cap_label = "100% WHALE" if whale_lane else "40%"

        def _block(reason: str) -> ExposureCapExceededError:
            msg = (
                f"HARD {cap_label} GUARD BLOCKED ORDER: Committed={committed}c / "
                f"Max{cap_label}={max_allowed}c (equity={total_equity}c) - {reason} "
                f"ticker={ticker} {side} {action} requested={count}x@{price_cents}c"
            )
            logger.critical(msg)
            return ExposureCapExceededError(
                msg,
                committed_cents=committed,
                max_allowed_cents=max_allowed,
                total_equity_cents=total_equity,
                requested_count=int(count),
                price_cents=price_cents,
            )

        # A zero/unknown equity means we cannot prove headroom -> fail closed.
        if total_equity <= 0:
            raise _block("equity unreadable or zero (fail-closed)")
        if remaining < unit_cost_cents:
            raise _block(
                f"remaining allowance {remaining}c < one contract ({unit_cost_cents}c)"
            )

        # Never let a SINGLE order eat more than ``max_single_order_pct`` of
        # equity (40% by default) — so a 90% request is physically clamped.
        allowance = min(remaining, max_single)
        if allowance < unit_cost_cents:
            raise _block(
                f"single-order cap {max_single}c < one contract ({unit_cost_cents}c)"
            )

        max_count = allowance // unit_cost_cents
        if max_count < 1:
            raise _block("clamped to zero contracts")

        allowed = min(int(count), int(max_count))
        if allowed < int(count):
            logger.warning(
                "HARD %s GUARD CLAMPED ORDER: %dx -> %dx @ %dc "
                "(committed=%dc cap=%dc single=%dc remaining=%dc) ticker=%s",
                cap_label, count, allowed, price_cents, committed,
                max_allowed, max_single, remaining, ticker,
            )
            snap["clamped_from"] = int(count)
        snap["allowed_count"] = allowed
        snap["unit_cost_cents"] = unit_cost_cents
        return allowed, snap

    async def _notify_exposure_block(self, exc: ExposureCapExceededError) -> None:
        """Best-effort Admin DM when the hard guard blocks an order."""
        hook = self.exposure_alert_hook
        if hook is None:
            return
        try:
            result = hook(f"🛑 {exc}")
            if asyncio.iscoroutine(result):
                await result
        except Exception as err:  # noqa: BLE001 - alerting must never block trading
            logger.debug("exposure alert hook failed: %s", err)

    async def create_order(
        self,
        ticker: str,
        side: str,
        action: str,
        count: int,
        price: float,
        **kwargs: Any,
    ) -> dict[str, Any]:
        """Canonical order entry point used by the dual executor.

        Thin alias over :meth:`place_order` so every caller (whale executor,
        partner executor, longshot force-override) goes through ONE name. Any
        extra keyword arguments are forwarded to ``place_order``.
        """
        return await self.place_order(
            ticker=ticker,
            side=side,
            action=action,
            count=count,
            price=price,
            **kwargs,
        )

    async def place_order(
        self,
        ticker: str,
        side: str,  # yes | no (the contract the caller wants to be long)
        action: str,  # buy | sell
        count: int,
        price: float,  # dollars (0..1) — the CONTRACT's own price (YES price for yes, NO price for no)
        order_type: str = "limit",
        post_only: bool = False,
        client_order_id: str | None = None,
        lane: str = "default",
        bypass_exposure_cap: bool = False,
        reduce_only: bool = False,
        maker_only: bool = False,
    ) -> dict[str, Any]:
        """Submit one order through the exposure gate.

        ``lane`` selects the exposure ceiling. ``"default"`` (the safe default
        for EVERY automated lane — Hourly Sniper, 15m Sniper, executor) enforces
        the HARD 40% total-account rule. ``"whale"`` — or ``bypass_exposure_cap=True``
        — lets the Official Whale Calls lane compound up to 100% of REAL
        uninvested cash in REBUILD MODE. The fee is always charged inside the
        clamp, so Kalshi can always settle the order.
        """
        # Shadow / DRY_RUN: synthesize a fully-acknowledged fill with NO request.
        # No real money is at risk, so the exposure firewall is skipped. The ack
        # always carries both order_id and client_order_id, so the "missing
        # order_id" failure can never occur in shadow mode.
        if getattr(self, "dry_run", False):
            shadow_body = build_kalshi_order_body(
                ticker, side, action, count, price, order_type, post_only,
                client_order_id=client_order_id,
                reduce_only=reduce_only,
            )
            return {
                "order": {
                    "order_id": shadow_body["client_order_id"],
                    "client_order_id": shadow_body["client_order_id"],
                    "ticker": ticker,
                    "status": "executed",
                    "filled_count": int(math.floor(float(shadow_body["count"]))),
                    "remaining_count": 0,
                    "price": float(shadow_body["price"]),
                    "shadow": True,
                }
            }

        # --- HARD 40% TOTAL-ACCOUNT EXPOSURE FIREWALL ----------------------
        # LAST LINE OF DEFENCE. Runs before ANY network call. The asyncio.Lock
        # serializes "read balance -> size -> reserve" so two concurrent
        # ``asyncio.gather`` tasks can never read the same cash figure and
        # double-fire two 40% orders. The lock is released BEFORE the POST so
        # the exchange round-trip is not serialized; the in-flight reservation
        # keeps the next task honest about what is already committed.
        requested_count = int(count)
        # The in-flight reservation must use the SAME fully-loaded basis as the
        # clamp (price + taker fee). Reserving only ``count * price`` while the
        # clamp divides by ``price + fee`` under-counts by the fee and lets the
        # next submission over-allocate — measured live at 41,184c against a
        # 40,000c ceiling on a $1,000 account.
        reserve_cents = 0
        try:
            async with self._order_gate_lock:
                allowed_count, snap = await self._enforce_exposure_cap(
                    ticker=ticker,
                    side=side,
                    action=action,
                    count=requested_count,
                    price=price,
                    lane=lane,
                    bypass_cap=bypass_exposure_cap,
                )
                unit_cents = int(snap.get("unit_cost_cents") or 0)
                if unit_cents <= 0:
                    unit_cents = int(round(float(price) * 100))
                reserve_cents = int(allowed_count) * unit_cents
                self._in_flight_order_cents += reserve_cents
        except ExposureCapExceededError as exc:
            # Nothing was transmitted. Surface to Admin DM and abort.
            await self._notify_exposure_block(exc)
            raise
        count = allowed_count

        try:
            body = build_kalshi_order_body(
                ticker, side, action, count, price, order_type, post_only,
                client_order_id=client_order_id,
                reduce_only=reduce_only,
                maker_only=maker_only,
            )
            logger.info(
                "kalshi order map: side=%s action=%s price=%.4f -> count=%s %s_price=%s",
                side, action, price, body["count"], side,
                body.get("yes_price", body.get("no_price")),
            )
            # CRITICAL: order placement MUST hit the V2 endpoint
            # (``POST /portfolio/events/orders``). The legacy ``/portfolio/orders``
            # endpoint is deprecated and now returns HTTP 410
            # (deprecated_v1_order_endpoint) — see Kalshi's "Create Order (V2)" docs.
            resp = await self._request("POST", "/portfolio/events/orders", json_body=body)
            # A taker (IOC) order must fill immediately or Kalshi cancels it. If the
            # book moved between our decision and this call, the IOC sits unfilled
            # and Kalshi reports status="canceled" — we must NOT treat that as a
            # fill (it was producing Telegram "bought" pings with no real position).
            # ``_order_meta`` normalizes EVERY envelope ({"order":...} /
            # {"orders":[...]} / flat) so a nested ack is read correctly and a
            # rejection without an id is a status we handle — not a crash.
            meta = _order_meta(resp)
            status = meta["status"]
            filled = meta["filled_count"]
            if order_type != "limit" and status in ("canceled", "rejected", "expired"):
                raise RuntimeError(f"Kalshi order not filled (status={status})")
            if order_type != "limit" and status == "executed" and filled <= 0:
                raise RuntimeError("Kalshi order executed with 0 fills")
            # The balance moved. BUY: debit the cached figure (collateral + fee
            # ceiling) for the 2s fast window so the next gate check neither reads a
            # stale pre-order figure NOR burns another per-key balance call. SELL:
            # drop the cache (proceeds land on the next live read).
            if str(action).lower() == "buy":
                self._apply_buy_to_balance_cache(
                    float(body.get("count") or count), float(price), float(filled or 0)
                )
            else:
                self._balance_cache = None
            return resp
        finally:
            async with self._order_gate_lock:
                self._in_flight_order_cents = max(
                    0, self._in_flight_order_cents - reserve_cents
                )

    async def submit_guaranteed_order(
        self,
        ticker: str,
        side: str,
        action: str,
        count: int,
        price: float,
        max_slippage_cents: int = 6,
        maker_first: bool = True,
        hard_max_price_cents: int | None = None,
        ttl_s: float = MAKER_TTL_S,
        min_edge: float | None = None,
        p_win: float | None = None,
        lane: str = "default",
        bypass_exposure_cap: bool = False,
        retry_step_cents: int = 0,
        retry_floor_cents: int = 0,
        client_order_id: str | None = None,
        maker_only: bool = False,
    ) -> dict[str, Any]:
        """Maker-first submission with a hard price cap and exact reconciliation.

        Stage 1 (maker limit ``post_only=True``) rests on the book for ``ttl_s``
        (default ``MAKER_TTL_S`` = 25.0s). If it is still unfilled, the order is
        cancelled and the exchange is queried for its EXACT state: ``filled_count``,
        the verified ``remaining_unfilled_count`` and the weighted average fill price.

        ``retry_step_cents`` / ``retry_floor_cents`` control how aggressively the
        taker retry chases the book. A confirmed cancel proves the book moved away
        from our limit, so re-posting at the SAME price just rests again — the
        classic "sat unfilled at 60c while the ask was 61-63c" failure. When a
        cancel is confirmed the retry floor rises to ``retry_step_cents`` cents
        above the original limit (clamped to ``max_slippage_cents``), so the retry
        actually crosses the new ask. ``retry_floor_cents`` seeds that floor.

        Rules that can never be violated:

        * ``hard_max_price_cents`` is enforced on the initial price, on every slippage
          bump, and on every retry. The submitter can never raise a price above the
          caller's cap.
        * A retry is transmitted ONLY when the exchange confirmed the prior order can
          no longer fill. A failed or indeterminate cancel raises instead of retrying.
        * A retry is always sized to the VERIFIED remainder (``count - filled_count``),
          never the original count, so a partial fill can never be duplicated.
        * When ``min_edge`` and ``p_win`` are supplied, the after-fee EV
          (``p_win - price - fee_per_contract``) must still clear ``min_edge`` or the
          retry is refused.

        ``maker_first=False`` skips Stage 1 and goes straight to the aggressive taker.
        """
        if hard_max_price_cents is not None:
            if action != "buy" or not isinstance(hard_max_price_cents, int):
                raise ValueError("hard_max_price_cents requires a buy and integer cents")
            if not 1 <= hard_max_price_cents <= 99 or price * 100 > hard_max_price_cents + 1e-9:
                raise ValueError("initial price exceeds hard maximum")
        if isinstance(count, bool) or not isinstance(count, int) or count < 1:
            raise ValueError("count must be a positive integer")

        # --- Stage 0: shadow / DRY_RUN -------------------------------------------
        # No exchange request at all. The synthesized acknowledgement carries a
        # real order_id + client_order_id so "missing order_id" can never fire.
        if getattr(self, "dry_run", False):
            shadow_id = client_order_id or _client_order_id(ticker, side, action, count, float(price))
            return self._verified_fill(
                {
                    "order": {
                        "order_id": shadow_id,
                        "client_order_id": shadow_id,
                        "ticker": ticker,
                        "status": "shadow_filled",
                        "filled_count": count,
                        "remaining_count": 0,
                        "shadow": True,
                    }
                },
                shadow_id,
                count,
                remaining=0,
                avg_price=float(price),
                status="shadow_filled",
            )

        def _ev_ok(price_now: float) -> bool:
            """After-fee edge gate for a retry (disabled unless both inputs are given)."""
            if min_edge is None or p_win is None:
                return True
            fee = _fee_per_contract(price_now)
            return (float(p_win) - float(price_now) - fee) >= float(min_edge)

        started = time.time()
        remaining = int(count)
        filled_total = 0
        last_order_id: str | None = None
        last_avg_price: float | None = None
        # Slippage floor for the taker retry, in cents above the original limit.
        # Raised when a cancel is CONFIRMED (proof the book moved away from us).
        retry_floor_cents = max(0, min(int(retry_floor_cents or 0), max_slippage_cents))

        # --- Stage 1: maker limit (post_only=True) -------------------------------
        if maker_first:
            maker_cid = client_order_id or _client_order_id(ticker, side, action, remaining, float(price))
            try:
                resp = await self.place_order(
                    ticker=ticker, side=side, action=action,
                    count=remaining, price=price,
                    order_type="limit", post_only=True,
                    client_order_id=maker_cid,
                    lane=lane,
                    bypass_exposure_cap=bypass_exposure_cap,
                )
            except Exception as exc:  # noqa: BLE001
                status = getattr(getattr(exc, "response", None), "status_code", None)
                if status not in (400, 409, 422):
                    raise  # non-retryable HTTP error -> caller emits KALSHI API REJECTED
                # Pre-flight post_only rejection -> skip straight to the taker fallback.
                logger.info(
                    "maker post_only rejected at %.4f (HTTP %s); falling back to taker",
                    price, status,
                )
            else:
                # A maker acknowledgement may legitimately carry NO order_id (a
                # post_only order rejected at the cross, or a truncated body).
                # Reconcile by OUR client_order_id before declaring anything —
                # this is the fix for "order acknowledgement missing order_id".
                order_id, resolved = await self._reconcile_missing_order_id(
                    resp, ticker, maker_cid
                )
                if not order_id and not resolved:
                    raise OrderAckUnresolvedError(
                        "maker order acknowledgement missing order_id and the "
                        "client_order_id lookup failed; order state indeterminate, "
                        "refusing to retry"
                    )
                if not order_id:
                    meta = _order_meta(resp)
                    logger.info(
                        "maker order cleanly rejected at %.4f (status=%s, no order_id); "
                        "falling back to taker for %d",
                        price, meta["status"] or "unknown", count,
                    )
                    remaining = count
                    filled_total = 0
                    last_order_id = None
                else:
                    last_order_id = order_id
                    filled = _order_meta(resp)["filled_count"]
                    if filled >= count:
                        return self._verified_fill(resp, order_id, filled, remaining=0)
                    # Resting maker order: poll for the full TTL before falling back.
                    filled = await self._poll_fill(order_id, timeout=ttl_s, interval=0.4)
                    if filled >= count:
                        return self._verified_fill(None, order_id, filled, remaining=0)
                    # Reconcile exactly: cancel, verify, count the REAL remainder.
                    try:
                        recon = await self.reconcile_order(
                            order_id, ticker, requested_count=count
                        )
                    except Exception as exc:  # noqa: BLE001
                        # Cancel failed / exchange indeterminate -> never retry.
                        rescued = await self._reconcile_fill_tape(ticker, started, order_id)
                        if rescued is not None:
                            return rescued
                        raise RuntimeError(
                            f"cancel of order {order_id} not safely reconciled; "
                            "refusing to retry"
                        ) from exc
                    if recon.filled_complete:
                        # The order TRADED while we were cancelling it. This is a
                        # FILLED success — never a failure and never a retry (a retry
                        # would duplicate an order that already filled).
                        logger.info(
                            "maker order %s FILLED during cancel (%d contracts @ %s) "
                            "— returning as filled",
                            order_id, recon.filled_count, recon.avg_fill_price,
                        )
                        return self._verified_fill(
                            {"order": {"order_id": order_id, "status": "executed"}},
                            order_id, recon.filled_count, remaining=0,
                            avg_price=recon.avg_fill_price,
                        )
                    if not recon.cancel_confirmed:
                        rescued = await self._reconcile_fill_tape(ticker, started, order_id)
                        if rescued is not None:
                            return rescued
                        raise RuntimeError(
                            f"cancel of order {order_id} not confirmed "
                            f"(status={recon.status or 'unknown'}, "
                            f"cancel_status={recon.cancel_status or 'none'}); "
                            "refusing to retry"
                        )
                    filled_total = recon.filled_count
                    last_avg_price = recon.avg_fill_price
                    remaining = count - filled_total
                    if remaining <= 0:
                        return self._verified_fill(
                            {"order": {"order_id": order_id}},
                            order_id, filled_total, remaining=0,
                            avg_price=last_avg_price,
                        )
                    # A confirmed cancel means the book moved away from our price —
                    # re-posting at the SAME price just rests again. Start the retry
                    # at least ``retry_step_cents`` above the cancelled limit so it
                    # crosses the new ask instead of parking behind it.
                    retry_floor_cents = max(
                        retry_floor_cents, min(retry_step_cents, max_slippage_cents)
                    )
                    logger.info(
                        "maker order %s canceled after %.1fs: %d filled, %d remaining "
                        "(retry floor now +%dc)",
                        order_id, time.time() - started, filled_total, remaining,
                        retry_floor_cents,
                    )

        # --- MAKER-ONLY MODE: never cross the book ---------------------------------
        # ``maker_only=True`` means $0-fee post-only maker orders ONLY. A resting
        # order is returned as ``resting`` (so the caller can register it with the
        # RestingMakerTracker); a post_only order rejected for crossing the book is
        # a clean non-fill — never a taker fallback.
        if maker_only:
            if last_order_id:
                return self._verified_fill(
                    {"order": {"order_id": last_order_id, "status": "resting"}},
                    last_order_id,
                    filled_total,
                    remaining=remaining,
                    status="resting",
                )
            return {
                "status": "unfilled",
                "reason": "maker_only_no_cross",
                "ticker": ticker,
            }

        # --- Stage 2: taker retry for the VERIFIED remainder only -----------------
        first_offset = 0 if not maker_first else 1
        first_offset = max(first_offset, retry_floor_cents)
        for offset in range(first_offset, max_slippage_cents + 1):
            if remaining <= 0:
                break
            target = float(price) + (offset / 100.0)
            if hard_max_price_cents is not None and target * 100 > hard_max_price_cents + 1e-9:
                break
            if not _ev_ok(target):
                logger.info("retry refused: after-fee edge does not clear the floor at %.4f", target)
                break
            taker_cid = _client_order_id(ticker, side, action, remaining, float(target))
            try:
                resp = await self.place_order(
                    ticker=ticker, side=side, action=action,
                    count=remaining, price=target,
                    order_type="limit", post_only=False,
                    client_order_id=taker_cid,
                    lane=lane,
                    bypass_exposure_cap=bypass_exposure_cap,
                )
            except Exception as exc:  # noqa: BLE001
                status = getattr(getattr(exc, "response", None), "status_code", None)
                if status in (400, 409, 422):
                    continue
                raise
            # Same normalization as Stage 1: a taker ack that arrives without an
            # ``order_id`` is resolved via the ``client_order_id`` lookup — we never
            # halt-and-spam "order acknowledgement missing order_id".
            order_id, resolved = await self._reconcile_missing_order_id(
                resp, ticker, taker_cid
            )
            if not order_id and not resolved:
                raise OrderAckUnresolvedError(
                    "taker order acknowledgement missing order_id and the "
                    "client_order_id lookup failed; order state indeterminate, "
                    "refusing to retry"
                )
            if not order_id:
                logger.info(
                    "taker order cleanly rejected at %.4f (status=%s, no order_id); "
                    "trying next price tier",
                    target, _order_meta(resp)["status"] or "unknown",
                )
                continue
            last_order_id = order_id
            filled = self._resp_filled(resp)
            if filled >= remaining:
                return self._verified_fill(
                    resp, order_id, filled_total + filled, remaining=0,
                    avg_price=last_avg_price,
                )
            filled = await self._poll_fill(order_id, timeout=1.5, interval=0.4)
            if filled >= remaining:
                return self._verified_fill(
                    None, order_id, filled_total + filled, remaining=0,
                    avg_price=last_avg_price,
                )
            try:
                recon = await self.reconcile_order(order_id, ticker, requested_count=remaining)
            except Exception as exc:  # noqa: BLE001
                rescued = await self._reconcile_fill_tape(ticker, started, order_id)
                if rescued is not None:
                    return rescued
                raise RuntimeError(
                    f"cancel of order {order_id} not safely reconciled; refusing to retry"
                ) from exc
            if recon.filled_complete:
                # Taker order FILLED while we were cancelling -> success, not failure.
                logger.info(
                    "taker order %s FILLED during cancel (%d contracts) — returning as filled",
                    order_id, recon.filled_count,
                )
                return self._verified_fill(
                    {"order": {"order_id": order_id, "status": "executed"}},
                    order_id, filled_total + recon.filled_count, remaining=0,
                    avg_price=recon.avg_fill_price or last_avg_price,
                )
            if not recon.cancel_confirmed:
                rescued = await self._reconcile_fill_tape(ticker, started, order_id)
                if rescued is not None:
                    return rescued
                raise RuntimeError(
                    f"cancel of order {order_id} not confirmed "
                    f"(status={recon.status or 'unknown'}, "
                    f"cancel_status={recon.cancel_status or 'none'}); refusing to retry"
                )
            filled_total += recon.filled_count
            if recon.avg_fill_price is not None:
                last_avg_price = recon.avg_fill_price
            remaining -= recon.filled_count

        # Final reconciliation: an order can fill on Kalshi a beat after we gave up on
        # the poll (cancel race on thin ETH/SOL books). Re-check the fill tape so we
        # NEVER falsely report "canceled/unfilled" for an order that actually DID fill.
        rescued = await self._reconcile_fill_tape(ticker, started, last_order_id)
        if rescued is not None:
            return rescued

        if filled_total > 0:
            # Verified partial fill; the remainder could not be safely retried.
            return self._verified_fill(
                {"order": {"order_id": last_order_id or ""}},
                last_order_id or "", filled_total,
                remaining=remaining, avg_price=last_avg_price, status="partially_filled",
            )

        # Read-only diagnostic: log the book's spread / depth at the chase ceiling and
        # schedule a post-skip re-check so a thin book is never a silent mystery. This
        # only LOGS — it does not retry or alter the outcome.
        await self._log_slippage_miss(ticker, float(price), max_slippage_cents, lane)
        raise KalshiUnfilledError(
            f"{ticker}: no liquidity within {max_slippage_cents} cents slippage cap"
        )

    async def submit_instant_ioc_entry(
        self,
        ticker: str,
        side: str,
        action: str,
        count: int,
        price: float,
        *,
        max_dynamic_cents: int,
        max_attempts: int = 3,
        close_ts: float | None = None,
        cutoff_sec: float = 35.0,
        lane: str = "whale",
        client_order_id: str | None = None,
        jitter_ms: int = 0,
        base_delay_s: float = 0.12,
        pretrade_book_check: bool = True,
    ) -> dict[str, Any]:
        """Instant IMMEDIATE-OR-CANCEL reentry for whale entries.

        Attempt 1 submits an IOC order at the initial ``price``; an IOC never rests
        (the matching engine cancels any unfilled remainder automatically), so the
        ``status=resting, cancel_status=none`` trap can never fire. If it is
        partially filled or unfilled, the method immediately re-sweeps ONLY the
        remaining contracts at ``max_dynamic_cents`` (also IOC), up to
        ``max_attempts``, with a short jittered delay so a burst of lanes never
        hammers Kalshi's rate limiter.

        ``filled_total`` and the weighted average fill price are tracked EXACTLY
        across attempts, so a partial fill can never over-buy or double-fill. A
        cutoff guard aborts reentry when the contract has < ``cutoff_sec`` left.
        """
        if not 1 <= int(max_dynamic_cents) <= 99:
            raise ValueError("max_dynamic_cents must be 1..99 cents")
        if not 1 <= int(max_attempts) <= 10:
            raise ValueError("max_attempts must be 1..10")

        def _remaining_s() -> float | None:
            return None if close_ts is None else float(close_ts) - time.time()

        # Cutoff guard — abort immediately when the contract is about to close.
        remain = _remaining_s()
        if remain is not None and remain < float(cutoff_sec):
            return self._verified_fill(
                {"order": {"order_id": None, "status": "unfilled"}},
                "", 0, remaining=int(count),
                status="unfilled",
                reason=f"cutoff guard: {remain:.0f}s to close (< {cutoff_sec:.0f}s)",
            )

        # Pre-trade book guard (BUY only, when book data is present): never fire a
        # blind IOC sweep into an empty, crossed, or out-of-reach book.
        if pretrade_book_check and str(action).lower() == "buy":
            check = await self._pretrade_book(ticker, side, int(max_dynamic_cents) / 100.0)
            if check is not None:
                logger.info(
                    "IOC pre-trade %s %s lane=%s: best_ask=%s depth<=%.2f=%s spread=%sc",
                    ticker, side, lane, check["best_ask"], check["ceiling"],
                    check["depth"], check["spread_cents"],
                )
                if not check["ok"]:
                    return self._verified_fill(
                        {"order": {"order_id": None, "status": "unfilled"}},
                        "", 0, remaining=int(count), status="unfilled",
                        reason=check["reason"],
                    )

        remaining = int(count)
        filled_total = 0
        price_sum = 0.0
        last_order_id: str | None = None

        for attempt in range(max_attempts):
            remain = _remaining_s()
            if remain is not None and remain < float(cutoff_sec):
                break
            target = float(price) if attempt == 0 else (int(max_dynamic_cents) / 100.0)
            cid = client_order_id or _client_order_id(
                ticker, side, action, remaining, target
            )
            if attempt:
                cid = f"{cid}-ioc{attempt}"
            try:
                resp = await self.place_order(
                    ticker=ticker, side=side, action=action,
                    count=remaining, price=target,
                    order_type="ioc", post_only=False,
                    client_order_id=cid,
                    lane=lane,
                    bypass_exposure_cap=(lane in ("whale", "default")),
                )
            except Exception as exc:  # noqa: BLE001 - a rejected attempt is not a crash
                status = getattr(getattr(exc, "response", None), "status_code", None)
                if status not in (400, 409, 422):
                    raise
                await asyncio.sleep(base_delay_s + (jitter_ms / 1000.0))
                continue

            meta = _order_meta(resp)
            filled = int(meta["filled_count"] or 0)
            rem = meta["remaining_count"]
            remaining = max(0, int(rem)) if rem is not None else max(0, remaining - filled)
            filled_total += filled
            # An IOC fills at the RESTING price (<= limit): use the exchange's V2
            # fill cost when reported, never assume every contract paid the limit.
            actual = order_fill_snapshot(resp)["avg_price"]
            price_sum += filled * (actual if actual is not None else target)
            if meta["order_id"]:
                last_order_id = meta["order_id"]
            if remaining <= 0:
                break
            await asyncio.sleep(base_delay_s + (jitter_ms / 1000.0))

        avg_price = round(price_sum / filled_total, 4) if filled_total > 0 else None
        reason = ""
        if filled_total <= 0:
            reason = (
                f"no fill after {max_attempts} IOC attempts "
                f"(ceiling {int(max_dynamic_cents)}c)"
            )
        return self._verified_fill(
            {"order": {"order_id": last_order_id or "", "status": "executed"}},
            last_order_id or "",
            filled_total,
            remaining=remaining,
            avg_price=avg_price,
            status=(
                "filled"
                if filled_total > 0 and remaining <= 0
                else "partially_filled"
                if filled_total > 0
                else "unfilled"
            ),
            reason=reason,
        )

    @staticmethod
    def _resp_order_id(resp: Any) -> str | None:
        """Extract ``order_id`` from ANY Kalshi V2 response envelope.

        Handles ``{"order": {...}}``, ``{"orders": [...]}``, a nested
        ``{"order": {"orders": [...]}}`` and flat dicts. Returns ``None`` (never
        raises) when the acknowledgement legitimately carries no id — a
        ``post_only`` rejection or a ``canceled``/``rejected`` ack.
        """
        return _order_meta(resp)["order_id"]

    @staticmethod
    def _resp_client_order_id(resp: Any) -> str | None:
        """Extract our ``client_order_id`` from any envelope (reconciliation key)."""
        return _order_meta(resp)["client_order_id"]

    @staticmethod
    def _resp_status(resp: Any) -> str:
        """Extract the order ``status`` string (lower-cased) from any envelope."""
        return _order_meta(resp)["status"]

    @staticmethod
    def _resp_filled(resp: Any) -> int:
        """Extract the filled contract count from any envelope."""
        return _order_meta(resp)["filled_count"]

    async def get_order_by_client_id(
        self, client_order_id: str, ticker: str | None = None
    ) -> dict[str, Any] | None:
        """Look an order up by ``client_order_id`` (idempotent reconciliation).

        ``GET /portfolio/orders?client_order_id=...&ticker=...``. The
        ``client_order_id`` is generated by us and echoed back on the order, so
        this is the authoritative way to find out whether an order exists after a
        create-order acknowledgement arrived without an ``order_id``.

        Raises on a transport/HTTP failure so the caller can distinguish "the
        order genuinely does not exist" (safe to fall through to a retry) from
        "we could not check" (indeterminate — never retry).
        """
        if not client_order_id:
            return None
        params: dict[str, Any] = {"client_order_id": client_order_id}
        if ticker:
            params["ticker"] = ticker
        data = await self._request("GET", "/portfolio/orders", params=params)
        rows = data.get("orders") if isinstance(data, dict) else data
        if isinstance(rows, list):
            for row in rows:
                if not isinstance(row, dict):
                    continue
                if str(row.get("client_order_id") or "") == client_order_id:
                    return row
        meta = _order_meta(data)
        if meta["order_id"] and meta["client_order_id"] == client_order_id:
            return _order_envelope(data)
        return None

    async def _reconcile_missing_order_id(
        self, resp: Any, ticker: str | None, client_order_id: str | None
    ) -> tuple[str | None, bool]:
        """Resolve a create-order acknowledgement that carries no ``order_id``.

        Returns ``(order_id, resolved)``:

        * ``(id, True)``    — the order exists and its id was recovered from the
          ``client_order_id`` lookup.
        * ``(None, True)``  — the order was NEVER created (a clean ``post_only``
          rejection at the cross); safe to fall through to the taker retry.
        * ``(None, False)`` — the lookup itself failed, so the order's existence is
          INDETERMINATE; the caller must NOT retry.
        """
        meta = _order_meta(resp)
        order_id = meta["order_id"]
        if order_id:
            return order_id, True
        lookup_key = meta["client_order_id"] or client_order_id
        if not lookup_key:
            # Nothing to reconcile against and no id -> a clean rejection.
            return None, True
        try:
            found = await self.get_order_by_client_id(lookup_key, ticker)
        except Exception as exc:  # noqa: BLE001
            logger.warning(
                "client_order_id reconcile failed for %s: %s", lookup_key, exc
            )
            return None, False
        if found is None:
            return None, True
        return _order_meta(found)["order_id"], True

    @staticmethod
    def _verified_fill(
        resp: Any,
        order_id: str,
        filled: int,
        *,
        remaining: int = 0,
        avg_price: float | None = None,
        status: str | None = None,
        reason: str = "",
    ) -> dict[str, Any]:
        """Normalize a verified fill so callers read the EXACT traded quantity."""
        order = (resp.get("order") if isinstance(resp, dict) else resp) or {}
        if not isinstance(order, dict):
            order = {}
        order = dict(order)
        order.setdefault("order_id", order_id)
        order["filled_count"] = int(filled)
        order["remaining_count"] = max(0, int(remaining))
        if avg_price is not None:
            order["avg_price"] = round(float(avg_price), 4)
        if status:
            order["status"] = status
        return {
            "order": order,
            "order_id": order_id,
            "filled_count": int(filled),
            "remaining_count": max(0, int(remaining)),
            "avg_price": avg_price,
            "reason": reason,
        }

    async def _poll_fill(self, order_id: str, timeout: float, interval: float) -> int:
        """Poll ``GET /portfolio/orders/{order_id}`` until it fills or times out."""
        deadline = time.monotonic() + timeout
        while True:
            try:
                data = await self.get_order(order_id)
            except Exception as exc:  # noqa: BLE001
                logger.warning("poll order %s failed: %s", order_id, exc)
                return 0
            order = data.get("order") if isinstance(data, dict) else data
            filled = self._resp_filled(order)
            if filled > 0:
                return filled
            if time.monotonic() >= deadline:
                return 0
            await asyncio.sleep(interval)

    def _cancel_accepts_ticker(self) -> bool:
        """True when ``cancel_order`` (possibly a test stub) accepts a ticker arg."""
        import inspect

        try:
            params = inspect.signature(self.cancel_order).parameters
        except (TypeError, ValueError):
            return False
        if any(p.kind is inspect.Parameter.VAR_KEYWORD for p in params.values()):
            return True
        return "ticker" in params or len(params) >= 2

    async def _cancel_order_for(self, order_id: str, ticker: str | None) -> dict[str, Any]:
        """Cancel with the V2 ``market_ticker`` query parameter when supported."""
        if ticker and self._cancel_accepts_ticker():
            return await self.cancel_order(order_id, ticker=ticker)
        return await self.cancel_order(order_id)

    async def _resting_order_ids(self) -> set[str] | None:
        """Order ids currently RESTING on the book, or ``None`` when unreadable.

        ``None`` (never an empty set) means the lookup itself failed, so callers
        must treat it as "unknown" rather than "nothing is resting" — otherwise a
        transient list failure would look like proof that an order is gone.
        """
        try:
            data = await self.get_orders(status="resting")
        except Exception as exc:  # noqa: BLE001
            logger.warning("resting-order lookup failed: %s", exc)
            return None
        orders = data.get("orders") if isinstance(data, dict) else None
        if not isinstance(orders, list):
            return None
        ids: set[str] = set()
        for row in orders:
            if not isinstance(row, dict):
                continue
            oid = row.get("order_id") or row.get("id")
            if oid:
                ids.add(str(oid))
        return ids

    async def _safe_cancel(self, order_id: str, ticker: str | None = None) -> OrderReconciliation:
        """Cancel + verify; raises unless the order is provably terminal.

        A FILLED order is not an error — it is a completed fill. ``filled_complete`` is
        returned as-is so callers report it as a success instead of an execution
        failure (the "cancel ... not confirmed ()" bug hid real positions this way).
        """
        recon = await self.reconcile_order(order_id, ticker)
        if recon.filled_complete:
            logger.info(
                "order %s FILLED during cancel (status=%s, filled=%d) — "
                "reporting as filled, NOT a cancel failure",
                order_id, recon.status or "unknown", recon.filled_count,
            )
            return recon
        if not recon.cancel_confirmed:
            raise RuntimeError(
                f"cancel of order {order_id} not safely reconciled "
                f"(status={recon.status or 'unknown'}, "
                f"cancel_status={recon.cancel_status or 'none'}, "
                f"error={recon.cancel_error or 'none'})"
            )
        if recon.filled_count != 0:
            raise RuntimeError(
                f"order {order_id} has a nonzero fill ({recon.filled_count}); reconcile first"
            )
        return recon

    async def _avg_fill_price(self, order_id: str, ticker: str | None) -> float | None:
        """Weighted average fill price for one order, from the personal fill tape."""
        try:
            data = await self.get_fills(ticker=ticker, limit=200)
        except Exception as exc:  # noqa: BLE001
            logger.warning("fill tape lookup failed for %s: %s", order_id, exc)
            return None
        fills = data.get("fills", []) if isinstance(data, dict) else []
        total = 0
        notional = 0.0
        for fill in fills or []:
            if not isinstance(fill, dict):
                continue
            if str(fill.get("order_id") or "") != str(order_id):
                continue
            try:
                count = int(float(fill.get("count") or 0))
            except (TypeError, ValueError):
                continue
            price = _fill_price_dollars(fill)
            if count <= 0 or price is None:
                continue
            total += count
            notional += count * price
        if total <= 0:
            return None
        return round(notional / total, 4)

    async def reconcile_order(
        self,
        order_id: str,
        ticker: str | None = None,
        requested_count: int | None = None,
    ) -> OrderReconciliation:
        """Cancel ``order_id`` and read its EXACT exchange state.

        Flow: ``DELETE /portfolio/events/orders/{id}?market_ticker={ticker}`` (with the
        documented ``DELETE /portfolio/orders/{id}`` as the fallback when that route is
        absent), then a ``GET /portfolio/orders/{id}`` for the authoritative state.

        The resulting status is read from BOTH the cancel body (``resp["status"]`` and
        ``resp["order"]["status"]``) and the follow-up GET. A cancel body that is empty
        (204 / empty 200) or ambiguous is therefore no longer fatal — the GET decides.

        Three mutually exclusive outcomes are reported:

        * ``filled_complete`` — the order TRADED (``executed``/``filled``, or the fill
          count reached the requested count). Callers must return this as a FILLED
          success: no retry, and never as an execution failure.
        * ``cancel_confirmed`` — the order is provably no longer resting on the book
          (terminal status, or ``remaining_count == 0``), so the unfilled remainder may
          be retried safely.
        * neither — the exchange state is genuinely indeterminate and the caller must
          refuse to retry rather than risk a duplicate order.
        """
        cancel_error: str | None = None
        cancel_response: dict[str, Any] = {}
        # ``cancel_ok`` records that the exchange ACCEPTED the cancel (HTTP 2xx).
        # ``_request`` raises on any non-2xx, so reaching the ``else`` proves the
        # exchange processed a cancel for a RESTING order — the single most
        # valuable signal in this reconciliation, because it means the order was
        # genuinely on the book and is now canceled rather than filled.
        cancel_ok = False
        try:
            raw_cancel = await self._cancel_order_for(order_id, ticker)
            if isinstance(raw_cancel, dict):
                cancel_response = raw_cancel
            cancel_ok = True
        except Exception as exc:  # noqa: BLE001
            # A cancel that raises because the order ALREADY filled/expired is not a
            # failure — the follow-up GET below is the authority on the true state.
            # Swallowing this into ``cancel_error`` without ever reading the GET is
            # what produced the opaque "not confirmed ()" message.
            cancel_error = str(exc)[:160]

        # The cancel body carries the resulting status in ``resp["status"]`` on some
        # endpoints and in ``resp["order"]["status"]`` on the V2 event endpoint.
        # Read BOTH — reading only one shape reported "" for a real "canceled".
        cancel_status = _order_status_of(cancel_response)
        cancel_meta = _order_meta(cancel_response) if cancel_response else {}

        order: dict[str, Any] = {}
        order_status = ""
        order_missing = False
        # A just-created order can 404 on the by-id route for a beat
        # (read-after-write propagation lag) — reading it 21ms after the 201 is
        # what turned every recent successful cancel into "indeterminate".
        # Retry briefly before concluding anything.
        for attempt in range(3):
            try:
                data = await self.get_order(order_id)
                if isinstance(data, dict):
                    candidate = data.get("order", data)
                    if isinstance(candidate, dict):
                        order = candidate
                order_status = _order_status_of(data) or str(
                    order.get("status") or ""
                ).strip().lower()
                order_missing = False
                break
            except Exception as exc:  # noqa: BLE001
                cancel_error = cancel_error or f"order lookup failed: {str(exc)[:120]}"
                order_missing = _http_status_of(exc) == 404
                if not order_missing or attempt == 2:
                    break
                await asyncio.sleep(0.25)

        # The follow-up GET is authoritative; the cancel body is the fallback when the
        # GET carried no status (404 after the order left the book, empty body, etc.).
        status = order_status or cancel_status

        try:
            requested = max(0, int(requested_count)) if requested_count is not None else 0
        except (TypeError, ValueError):
            requested = 0

        filled = _order_count(order)
        if not filled:
            try:
                filled = int(cancel_meta.get("filled_count") or 0)
            except (TypeError, ValueError):
                filled = 0

        # ``remaining_count`` as reported by the EXCHANGE (GET first, cancel body
        # second). ``None`` means "the payload never said" — never treat that as 0.
        raw_exchange_remaining = _order_remaining(order) if order else None
        if raw_exchange_remaining is None:
            raw_exchange_remaining = cancel_meta.get("remaining_count")
        exchange_remaining: int | None = None
        if raw_exchange_remaining is not None:
            try:
                exchange_remaining = max(0, int(float(raw_exchange_remaining)))
            except (TypeError, ValueError):
                exchange_remaining = None

        # FILLED: the exchange proves the order TRADED. ``executed``/``filled`` is
        # unambiguous; so is a fill count that reached the requested count. A cancel
        # that raced this fill is a SUCCESS — never a failure, never a retry trigger.
        filled_complete = status in FILLED_ORDER_STATUSES or (
            filled > 0 and requested > 0 and filled >= requested
        )
        if filled_complete and filled <= 0 and requested > 0:
            # "executed" with no fill count in the payload: the whole order traded.
            filled = requested

        if requested > 0:
            remaining = max(0, requested - filled)
        elif exchange_remaining is not None:
            remaining = exchange_remaining
        else:
            remaining = 0

        avg = await self._avg_fill_price(order_id, ticker)

        # CONFIRMED: the order is verifiably no longer resting on the book, so the
        # unfilled remainder can be retried without ever duplicating a live order.
        # ``remaining_count == 0`` from the exchange proves exactly that, and so does
        # any terminal status. ``cancel_error`` no longer vetoes a confirmed state —
        # a 404/409 on DELETE just means the order was already gone.
        off_book = (
            filled_complete
            or status in CANCELLED_ORDER_STATUSES
            or exchange_remaining == 0
        )
        if cancel_ok and not filled_complete and not off_book:
            # The exchange ACCEPTED our cancel (2xx) but the by-id read was
            # inconclusive. Confirm against the RESTING LIST — the same route the
            # exposure firewall already trusts. An accepted cancel PLUS an order
            # that is provably absent from the book means the unfilled remainder
            # can be retried with no risk of duplicating a live order.
            resting_ids = await self._resting_order_ids()
            if resting_ids is not None and str(order_id) not in resting_ids:
                off_book = True
                logger.info(
                    "cancel of %s confirmed via resting list: not on the book "
                    "(by-id GET %s, cancel HTTP 2xx)",
                    order_id, "404" if order_missing else "inconclusive",
                )
        cancel_confirmed = off_book
        recon = OrderReconciliation(
            order_id=order_id,
            ticker=ticker,
            status=status,
            filled_count=filled,
            remaining_unfilled_count=remaining,
            avg_fill_price=avg,
            cancel_confirmed=cancel_confirmed,
            cancel_error=cancel_error,
            filled_complete=filled_complete,
            cancel_status=cancel_status,
        )
        logger.info(
            "reconciled order %s: status=%s cancel_status=%s filled=%d "
            "exchange_remaining=%s remaining=%d avg=%s confirmed=%s filled_complete=%s",
            order_id, status or "unknown", cancel_status or "none", filled,
            exchange_remaining, remaining, avg, cancel_confirmed, filled_complete,
        )
        return recon

    async def _reconcile_fill_tape(
        self, ticker: str, started: float, order_id: str | None
    ) -> dict[str, Any] | None:
        """Look for a fill on the personal tape that the poll missed.

        Returns a normalized verified fill when a real fill is found for ``order_id``
        (or for any order created after ``started`` when ``order_id`` is None), else
        ``None``. Never raises: this is a safety net, not a source of truth.
        """
        try:
            data = await self.get_fills(ticker=ticker, limit=20)
        except Exception as exc:  # noqa: BLE001
            logger.warning("fill tape reconciliation failed for %s: %s", ticker, exc)
            return None
        fills = data.get("fills", []) if isinstance(data, dict) else []
        for fill in fills or []:
            if not isinstance(fill, dict):
                continue
            created_ts = _parse_ts(fill.get("created_time"))
            if created_ts is not None and created_ts < started - 0.5:
                continue
            found_id = str(fill.get("order_id") or "") or None
            if order_id and found_id and found_id != str(order_id):
                continue
            try:
                count = int(float(fill.get("count") or 0))
            except (TypeError, ValueError):
                count = 0
            if count <= 0:
                continue
            logger.info("reconciled fill %s (%d contracts) after poll timeout", found_id, count)
            norm = dict(fill)
            norm["filled_count"] = count
            return self._verified_fill(
                {"order": norm}, found_id or (order_id or ""), count,
                remaining=0, avg_price=_fill_price_dollars(fill),
            )
        return None

    async def cancel_order(self, order_id: str, ticker: str | None = None) -> dict[str, Any]:
        """Cancel a single order via the V2 event endpoint.

        ``ticker`` is forwarded as ``market_ticker`` so the V2 cancel can locate the
        order inside its event without a full scan.

        Two behaviours matter for reconciliation:

        * A successful cancel legitimately answers ``204 No Content`` (or ``200`` with
          an empty body) once the order is gone, so ``allow_empty=True`` returns ``{}``
          instead of raising a JSON decode error. An empty body is NOT a failure.
        * The V2 event route is tried first; when it is absent (404 route-not-found)
          the documented ``DELETE /portfolio/orders/{id}`` is used as the fallback.
        """
        params = {"market_ticker": ticker} if ticker else None
        try:
            return await self._request(
                "DELETE", f"/portfolio/events/orders/{order_id}",
                params=params, allow_empty=True,
            )
        except Exception as exc:  # noqa: BLE001
            if not _is_route_missing(exc):
                raise
            logger.info(
                "V2 event cancel route unavailable for %s (%s); using portfolio/orders",
                order_id, exc,
            )
            return await self._request(
                "DELETE", f"/portfolio/orders/{order_id}", allow_empty=True
            )

    async def get_order(self, order_id: str) -> dict[str, Any]:
        """Fetch a single order by id (used to poll a resting maker order's status)."""
        return await self._request("GET", f"/portfolio/orders/{order_id}")


    async def cancel_all_orders(self) -> dict[str, Any]:
        return await self._request("DELETE", "/portfolio/events/orders")

    async def get_orders(
        self, ticker: str | None = None, status: str | None = None
    ) -> dict[str, Any]:
        """List portfolio orders, optionally filtered by ``ticker``/``status``.

        ``status="resting"`` returns only unfilled orders. Their collateral is
        still committed, so the exposure firewall must count it; an unfiltered
        listing also returns cancelled/filled rows whose cost is already gone and
        would double-count the committed total.
        """
        params: dict[str, Any] = {}
        if ticker:
            params["ticker"] = ticker
        if status:
            params["status"] = status
        return await self._request("GET", "/portfolio/orders", params=params or None)

    async def get_fills(
        self,
        ticker: str | None = None,
        limit: int = 100,
        cursor: str | None = None,
        min_ts: int | None = None,
        max_ts: int | None = None,
    ) -> dict[str, Any]:
        """Fetch personal filled-order history (trade history).

        Used to review past trades for patterns/bias and to build a validated
        record for the model. Paginate with ``cursor`` from a prior response.
        """
        params: dict[str, Any] = {"limit": limit}
        if ticker:
            params["ticker"] = ticker
        if cursor:
            params["cursor"] = cursor
        if min_ts is not None:
            params["min_ts"] = min_ts
        if max_ts is not None:
            params["max_ts"] = max_ts
        return await self._request("GET", "/portfolio/fills", params=params)

    async def get_settlements(self, ticker: str | None = None, limit: int = 100) -> dict[str, Any]:
        """Fetch settled positions with realized PnL (how past trades actually did)."""
        params: dict[str, Any] = {"limit": limit}
        if ticker:
            params["ticker"] = ticker
        return await self._request("GET", "/portfolio/settlements", params=params)

    async def get_positions(self, limit: int = 100) -> dict[str, Any]:
        """Fetch open positions (unsettled contracts currently held)."""
        return await self._request("GET", "/portfolio/positions", params={"limit": limit})

    async def get_historical_cutoff(self, ticker: str | None = None) -> dict[str, Any]:
        """Fetch the cutoff timestamp past which live records age into history."""
        params = {"ticker": ticker} if ticker else None
        return await self._request("GET", "/historical/cutoff", params=params)

    async def get_historical_orders(
        self, ticker: str | None = None, limit: int = 100, cursor: str | None = None
    ) -> dict[str, Any]:
        """Fetch historical (pre-cutoff) orders that have aged out of /portfolio/orders."""
        params: dict[str, Any] = {"limit": limit}
        if ticker:
            params["ticker"] = ticker
        if cursor:
            params["cursor"] = cursor
        return await self._request("GET", "/historical/orders", params=params)

    async def get_historical_fills(
        self, ticker: str | None = None, limit: int = 100, cursor: str | None = None
    ) -> dict[str, Any]:
        """Fetch historical (pre-cutoff) fills that have aged out of /portfolio/fills."""
        params: dict[str, Any] = {"limit": limit}
        if ticker:
            params["ticker"] = ticker
        if cursor:
            params["cursor"] = cursor
        return await self._request("GET", "/historical/fills", params=params)


def parse_orderbook(payload: dict[str, Any], ticker: str) -> KalshiOrderBook:
    """Parse a Kalshi orderbook payload into a normalized structure.

    The CURRENT v2 endpoint returns ``{"orderbook_fp": {"yes_dollars": [...],
    "no_dollars": [...]}}`` where each level is ``[price_string, count_string]``
    in DOLLARS (0..1). The previous implementation read ``yes_bid`` / ``yes_ask``
    from a ``{"orderbook": {...}}`` wrapper, which the live API no longer sends —
    so every parsed book came back EMPTY (``bids=0 asks=0``) and callers aborted
    with "orderbook has no quotes". Both shapes are accepted here so cached or
    legacy payloads still parse.

    A NO bid resting at ``p`` is economically a YES ask at ``1 - p``, so the ask
    ladder is derived from the NO side and re-sorted ascending.
    """
    book = payload.get("orderbook_fp") or payload.get("orderbook") or payload

    # Units come from the payload SHAPE, never from the price values alone: the
    # v2 ``*_dollars`` keys are always dollars; legacy keys are integer cents.
    yes_is_dollars = bool(book.get("yes_dollars"))
    no_is_dollars = bool(book.get("no_dollars"))
    yes_levels = (
        book.get("yes_dollars") or book.get("yes_bid") or book.get("yes") or []
    )
    no_levels = book.get("no_dollars") or book.get("no") or []
    # Legacy payloads publish the YES ask ladder explicitly; the v2 dollar feed
    # only ships YES bids + NO bids (a NO bid at p IS a YES ask at 1 - p).
    ask_levels = book.get("yes_ask") or book.get("ask") or []

    def _raw(levels: Any) -> list[tuple[float, float]]:
        """Collect ``(price, size)`` pairs without unit conversion or filtering."""
        out: list[tuple[float, float]] = []
        for lvl in levels or []:
            try:
                if isinstance(lvl, (list, tuple)):
                    if len(lvl) < 2:
                        continue
                    price, size = float(fp_dollars(lvl[0])), float(fp_count(lvl[1]))
                elif isinstance(lvl, dict):
                    price = float(fp_dollars(lvl.get("price", 0)))
                    size = float(fp_count(lvl.get("size", 0)))
                else:
                    continue
            except (TypeError, ValueError):
                continue
            out.append((price, size))
        return out

    def _normalize(
        raw: list[tuple[float, float]], dollars: bool = False
    ) -> list[OrderBookLevel]:
        """Normalize a ladder to DOLLARS (0..1).

        ``dollars=True`` (the v2 ``*_dollars`` feed) is never rescaled. A LEGACY
        ladder quotes integer CENTS (1..99): it is scaled down by 100 whenever
        every price is integer-valued or any price exceeds 1.0. The old
        "any price > 1.0" heuristic alone misparsed a cents ladder whose prices
        were all <= 1 (a lone 1c bid) as $1.00 (P2-4). Only a legacy ladder with
        fractional sub-dollar prices (e.g. ``0.45``) is treated as dollars.
        """
        if not raw:
            return []
        if dollars:
            scale = 1.0
        elif any(price > 1.0 for price, _ in raw) or all(
            float(price).is_integer() for price, _ in raw
        ):
            scale = 0.01
        else:
            scale = 1.0
        out: list[OrderBookLevel] = []
        for price, size in raw:
            price *= scale
            if 0.0 <= price <= 1.0:
                out.append(OrderBookLevel(price=price, size=size))
        return out

    yes_bids = _normalize(_raw(yes_levels), dollars=yes_is_dollars)
    no_bids = _normalize(_raw(no_levels), dollars=no_is_dollars)
    explicit_asks = _normalize(_raw(ask_levels))

    # YES bids: best (highest) price first.
    bids = sorted(yes_bids, key=lambda lvl: lvl.price, reverse=True)
    if explicit_asks:
        # Legacy shape: the YES ask ladder is authoritative — use it directly.
        asks = sorted(explicit_asks, key=lambda lvl: lvl.price)
    else:
        # YES asks: each NO bid at p becomes a YES ask at 1 - p, cheapest first.
        asks = sorted(
            (
                OrderBookLevel(price=round(1.0 - lvl.price, 6), size=lvl.size)
                for lvl in no_bids
            ),
            key=lambda lvl: lvl.price,
        )

    best_bid = bids[0].price if bids else 0.0
    best_ask = asks[0].price if asks else 1.0
    # The flat ``*_size_fp`` fields are AUTHORITATIVE when the payload carries
    # them (legacy/market snapshots quote fractional sizes there); otherwise the
    # best level's own size is used.
    best_bid_size = float(book.get("yes_bid_size_fp") or 0.0) or (
        bids[0].size if bids else 0.0
    )
    best_ask_size = float(book.get("yes_ask_size_fp") or 0.0) or (
        asks[0].size if asks else 0.0
    )

    return KalshiOrderBook(
        market_ticker=ticker,
        best_bid=best_bid,
        best_ask=best_ask,
        best_bid_size=best_bid_size,
        best_ask_size=best_ask_size,
        bids=bids,
        asks=asks,
    )


def pretrade_ioc_book_check(
    book: KalshiOrderBook, side: str, ceiling: float
) -> dict[str, Any]:
    """Pre-trade guard for an IOC BUY sweep (pure, deterministic).

    Blocks ONLY a sweep that cannot legitimately fill: no resting asks on the
    side being bought (``thin_book``), a crossed YES book (``invalid_book``), or
    zero contracts offered at/below ``ceiling`` (``thin_book``). Always returns
    the pre-trade best ask, depth-to-ceiling and spread for the audit log.
    """
    side_l = str(side or "").strip().lower()
    if side_l == "no":
        # A YES bid at p is a NO ask at 1 - p.
        levels = sorted(
            ((round(1.0 - lvl.price, 6), lvl.size) for lvl in book.bids),
            key=lambda x: x[0],
        )
        opp_best = (1.0 - book.best_ask) if book.asks else None  # best NO bid
    else:
        levels = [(lvl.price, lvl.size) for lvl in book.asks]
        opp_best = book.best_bid if book.bids else None
    best_ask = levels[0][0] if levels else None
    depth = round(sum(size for px, size in levels if px <= float(ceiling) + 1e-9), 2)
    spread_cents = (
        round((best_ask - opp_best) * 100, 1)
        if best_ask is not None and opp_best is not None else None
    )
    out = {"ok": True, "reason": "", "best_ask": best_ask, "depth": depth,
           "spread_cents": spread_cents, "ceiling": round(float(ceiling), 4)}
    if book.bids and book.asks and book.best_bid > book.best_ask + 1e-9:
        out.update(ok=False, reason=(
            f"invalid_book: crossed (bid {book.best_bid:.2f} > ask {book.best_ask:.2f})"))
    elif best_ask is None:
        out.update(ok=False, reason=f"thin_book: no {side_l or 'yes'} asks resting")
    elif depth <= 0:
        out.update(ok=False, reason=(
            f"thin_book: best {side_l or 'yes'} ask {best_ask:.2f} > ceiling {float(ceiling):.2f}"))
    return out


def format_slippage_miss_diagnostic(
    book: KalshiOrderBook,
    price: float,
    max_slippage_cents: int,
    lane: str = "default",
) -> str:
    """One-line, read-only book summary for a slippage-cap miss.

    Reports the spread width, the best bid/ask (with sizes) and the total ask size
    resting at or below the chase ceiling (``price + max_slippage_cents``). Pure and
    deterministic so it can be unit-tested without any network I/O. It never alters
    order execution — it is only ever used to LOG a miss that already happened.
    """
    try:
        start = float(price)
    except (TypeError, ValueError):
        start = 0.0
    cap_cents = int(max_slippage_cents or 0)
    ceiling = start + (cap_cents / 100.0)
    spread_cents = round((book.best_ask - book.best_bid) * 100, 2)
    ask_depth_upto_ceiling = round(
        sum(lvl.size for lvl in book.asks if lvl.price <= ceiling + 1e-9), 2
    )
    return (
        f"slippage-cap miss: start={start:.2f} cap={ceiling:.2f} "
        f"lane={lane} spread={spread_cents:.2f}c "
        f"bid={book.best_bid:.2f}({book.best_bid_size:.2f}) "
        f"ask={book.best_ask:.2f}({book.best_ask_size:.2f}) "
        f"ask_depth<={ceiling:.2f}={ask_depth_upto_ceiling:.2f}"
    )


class KalshiWSClient:
    """WebSocket client for Kalshi orderbook feeds.

    Subscribes to the ``orderbook_delta`` channel for a ticker and yields
    parsed ``KalshiOrderBook`` snapshots. Authentication is optional for public
    market data; pass a signer to subscribe to authenticated channels.
    """

    def __init__(self, ws_url: str, ticker: str) -> None:
        self.ws_url = ws_url
        self.ticker = ticker
        self._running = False
        self.last_message_ts: float = 0.0

    async def subscribe(self, on_book) -> None:
        """Subscribe and invoke ``on_book(book: KalshiOrderBook)`` on updates."""
        import websockets

        self._running = True
        while self._running:
            try:
                async with websockets.connect(self.ws_url) as ws:
                    sub = {
                        "id": 1,
                        "cmd": "subscribe",
                        "params": {"channels": ["orderbook_delta"], "market_tickers": [self.ticker]},
                    }
                    await ws.send(json.dumps(sub))
                    async for raw in ws:
                        self.last_message_ts = time.time()
                        msg = json.loads(raw)
                        if msg.get("type") == "orderbook_snapshot":
                            book = parse_orderbook(msg.get("msg", msg), self.ticker)
                            on_book(book)
                        elif msg.get("type") == "orderbook_delta":
                            # Delta messages contain incremental updates; the
                            # client re-fetches the full book via REST when a
                            # delta arrives (kept simple + reliable).
                            on_book(msg.get("msg", msg))
            except Exception as exc:  # noqa: BLE001
                logger.warning("Kalshi WS error: %s; reconnecting", exc)
                await asyncio.sleep(1.0)

    async def stop(self) -> None:
        self._running = False


def build_kalshi_signer_from_env() -> KalshiSigner | None:
    """Build a signer from ``KALSHI_ACCESS_KEY_ID`` / ``KALSHI_PRIVATE_KEY`` env.

    Reads the OS environment first, then falls back to the ``Settings`` object
    (which loads ``.env`` via pydantic-settings, since ``os.getenv`` does not
    see ``.env``).
    """
    import os

    key_id = os.getenv("KALSHI_ACCESS_KEY_ID") or os.getenv("KALSHI_API_KEY_ID")
    private = os.getenv("KALSHI_PRIVATE_KEY")
    if not key_id or not private:
        from btc_edge.config import get_settings

        s = get_settings()
        key_id = key_id or s.kalshi_access_key_id or s.kalshi_api_key_id
        private = private or s.kalshi_private_key
    if not key_id or not private:
        return None
    return KalshiSigner(key_id, private)


def resolve_btc_markets(
    markets: list[dict[str, Any]], current_price: float, now_ts: float | None = None
) -> tuple[dict[str, Any] | None, dict[str, Any] | None]:
    """Pick the nearest "above" (``strike_type == "greater"``) and "below"
    (``strike_type == "less"``) BTC price-range markets to ``current_price``,
    skipping any market whose ``close_time`` has already passed.

    Returns ``(above_market, below_market)`` — either may be ``None``.
    """
    from datetime import datetime

    now = now_ts if now_ts is not None else time.time()
    above: dict[str, Any] | None = None
    below: dict[str, Any] | None = None
    for m in markets:
        stype = m.get("strike_type")
        strike = m.get("floor_strike") if stype == "greater" else m.get("cap_strike")
        if strike is None:
            continue
        strike = float(strike)

        # Skip markets that have already closed/settled or aren't open yet.
        status = (m.get("status") or "").lower()
        if status in {"closed", "finalized", "settled", "initialized"}:
            continue

        close = m.get("close_time")
        if close:
            try:
                close_ts = datetime.fromisoformat(str(close).replace("Z", "+00:00")).timestamp()
                if close_ts < now:
                    continue
            except (ValueError, TypeError):
                pass

        if stype == "greater":
            ref = float(above.get("floor_strike") or 0) if above else None
            if above is None or (ref is not None and abs(strike - current_price) < abs(ref - current_price)):
                above = m
        elif stype == "less":
            ref = float(below.get("cap_strike") or 0) if below else None
            if below is None or (ref is not None and abs(strike - current_price) < abs(ref - current_price)):
                below = m
    return above, below


def _parse_ts(value: Any) -> float | None:
    from datetime import datetime

    if not value:
        return None
    try:
        return datetime.fromisoformat(str(value).replace("Z", "+00:00")).timestamp()
    except (ValueError, TypeError):
        return None


def resolve_btc_15m_market(
    markets: list[dict[str, Any]], now_ts: float | None = None
) -> dict[str, Any] | None:
    """Pick the current (open) KXBTC15M 15-minute window, else the nearest future one.

    ``KXBTC15M`` markets are "BTC price up in next 15 mins?" — a pure up/down
    binary (no strike). Return the market whose ``[open_time, close_time)``
    contains now; if none is open yet, return the soonest-to-open window.
    """
    now = now_ts if now_ts is not None else time.time()
    active: dict[str, Any] | None = None
    future: dict[str, Any] | None = None
    for m in markets:
        open_ts = _parse_ts(m.get("open_time"))
        close_ts = _parse_ts(m.get("close_time"))
        if open_ts is not None and close_ts is not None and open_ts <= now < close_ts:
            active = m
            break
        if open_ts is not None and open_ts > now and (
            future is None or open_ts < (_parse_ts(future.get("open_time")) or float("inf"))
        ):
            future = m
    return active or future


