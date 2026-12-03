"""Live Kalshi contract resolution + the 1-Click Strike Selector.

A THE BLACK PEARL whale call arrives as free text. Before the dual executor can place a
live order on BOTH wallets it needs one concrete Kalshi contract: a ticker plus
the real top-of-book ask. That is exactly what this module produces.

Resolution ladder (first hit wins, documented precedence):

``explicit_ticker``
    The whale named the contract (``KXBTCD-25NOV08T1200-...``). The ticker is
    authoritative; we only verify the market is still open and read its ask.

``strike_above`` / ``strike_below``
    The whale named a strike price but no ticker. We match it against the live
    market list with :func:`btc_edge.connectors.kalshi_client.resolve_btc_markets`
    using the WHALE'S STRIKE as the reference (not the spot), so the contract
    nearest the whale's own number wins. ``yes`` -> the "greater" market,
    ``no`` -> the "less" market.

``15m_window``
    No ticker and no strike: the whale called a plain up/down 15-minute binary.
    We use the open ``KXBTC15M`` window, which needs no strike at all.

``none``
    Nothing resolvable. The caller must not fire a live order.

Price resolution mirrors :meth:`KingsPicksExecutor._plan_order` exactly so the two
paths can never disagree about what "the ask" means:

1. the market object's own ``yes_ask``/``no_ask`` quote,
2. the raw orderbook top-of-book,
3. a re-fetched market object,
4. the whale's own stated entry cap as a single-sided reference.

AMBIGUITY IS EXPLICIT. When the whale's strike lands more than one tick away from
every live market — or two adjacent markets are both plausible — the resolution is
marked ``ambiguous`` with the nearest candidates attached. The caller then sends
the **1-Click Strike Selector** to the Admin DM and the whale group instead of
guessing with real money. A guessed contract is worse than a held call.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass
from typing import Any

from btc_edge.kings_picks.executor import _orderbook_top_of_book, _quote

logger = logging.getLogger(__name__)

# --- resolution sources ------------------------------------------------------
SOURCE_EXPLICIT_TICKER = "explicit_ticker"
SOURCE_STRIKE_ABOVE = "strike_above"
SOURCE_STRIKE_BELOW = "strike_below"
SOURCE_15M_WINDOW = "15m_window"
SOURCE_NONE = "none"
SOURCES: tuple[str, ...] = (
    SOURCE_EXPLICIT_TICKER,
    SOURCE_STRIKE_ABOVE,
    SOURCE_STRIKE_BELOW,
    SOURCE_15M_WINDOW,
    SOURCE_NONE,
)

# --- 1-Click Strike Selector -------------------------------------------------
#: ``callback_data`` prefix for a selector tap: ``strike_sel:<ticker>``.
STRIKE_SELECT_PREFIX = "strike_sel"
#: Telegram renders at most this many candidate buttons comfortably.
MAX_SELECTOR_CANDIDATES = 4
#: A strike within this band of a live market is considered "that market".
#:
#: HARD BOUND: the band must stay STRICTLY BELOW half the narrowest Kalshi strike
#: increment ($100 on the KXBTCD hourly and KXBTC15M ladders = half-step $50). The
#: old band was ``max($250, 0.5%)`` = **$327** at a $65.5k strike — over three rungs
#: wide, so a $65,500 whale call could snap to $65,600 and fire the WRONG contract.
#: Clamping the band to $25-$40 makes a neighbouring rung mathematically
#: unmatchable: |65000 - 65600| = 100 > 40.
AMBIGUITY_TOLERANCE_USD = 25.0
AMBIGUITY_TOLERANCE_PCT = 0.0005
#: Absolute ceiling for any strike match (< half of the $100 ladder step).
MAX_STRIKE_MATCH_USD = 40.0
#: How far a market's ``close_time`` may drift from the call's stated expiry and
#: still count as the SAME hourly window (settlement stamps jitter by seconds).
HOURLY_CLOSE_WINDOW_S = 120.0


@dataclass(slots=True)
class LiveContractResolution:
    """One concrete Kalshi contract plus its live ask -- or an explicit ambiguity.

    ``resolved`` is the only flag the executor should trust: when it is ``False``
    the caller must NOT submit, and should instead offer the selector buttons.
    """

    ticker: str | None = None
    side: str = "yes"
    price_cents: int | None = None
    contract_type: str = "15m"
    strike_label: str = ""
    strike_price: float | None = None
    source: str = SOURCE_NONE
    ambiguous: bool = False
    candidates: tuple[dict[str, Any], ...] = ()
    reason: str = ""

    @property
    def resolved(self) -> bool:
        """True when a live order may be fired without asking the operator."""
        return bool(self.ticker) and not self.ambiguous and self.price_cents is not None

    def summary(self) -> dict[str, Any]:
        """Compact, log-safe view (never carries the raw Discord payload)."""
        return {
            "ticker": self.ticker,
            "side": self.side,
            "price_cents": self.price_cents,
            "contract_type": self.contract_type,
            "strike_label": self.strike_label,
            "strike_price": self.strike_price,
            "source": self.source,
            "ambiguous": self.ambiguous,
            "candidates": len(self.candidates),
            "reason": self.reason,
        }


# --- signal field extraction -------------------------------------------------
def _signal_side(signal: Any) -> str:
    """``"yes"`` or ``"no"`` -- anything that is not an explicit YES is NO."""
    raw = str(getattr(signal, "side", "") or "").strip().lower()
    return "yes" if raw == "yes" else "no"


def _signal_ticker(signal: Any) -> str | None:
    raw = str(getattr(signal, "ticker", "") or "").strip().upper()
    return raw or None


def _signal_strike(signal: Any) -> float | None:
    raw = getattr(signal, "strike_price", None)
    try:
        strike = float(raw) if raw is not None else None
    except (TypeError, ValueError):
        return None
    if strike is None or strike <= 0:
        return None
    return strike


def _signal_contract_type(signal: Any) -> str:
    return str(getattr(signal, "contract_type", "") or "15m").strip() or "15m"


def _signal_cap_cents(signal: Any) -> int | None:
    """The whale's stated entry cap in cents (``Entry 63.6c`` -> ``64``)."""
    raw = getattr(signal, "max_entry_price", None)
    try:
        cap = float(raw) if raw is not None else None
    except (TypeError, ValueError):
        return None
    if cap is None or not 0.0 < cap < 1.0:
        return None
    return max(1, int(round(cap * 100)))


def _strike_label(signal: Any, strike: float | None) -> str:
    if strike is not None and strike > 0:
        return f"${strike:,.2f}"
    return _signal_contract_type(signal)


def _strike_of_market(market: Any) -> float | None:
    """The strike a market resolves against (``floor_strike`` / ``cap_strike``)."""
    if not isinstance(market, dict):
        return None
    for key in ("floor_strike", "cap_strike", "strike"):
        raw = market.get(key)
        if raw in (None, ""):
            continue
        try:
            value = float(raw)
        except (TypeError, ValueError):
            continue
        if value > 0:
            return value
    return None


def _ticker_of_market(market: Any) -> str | None:
    if not isinstance(market, dict):
        return None
    ticker = str(market.get("ticker") or "").strip().upper()
    return ticker or None


def _market_is_open(market: Any, now_ts: float | None = None) -> bool:
    """False for closed/finalized/settled/initialized or already-expired markets."""
    if not isinstance(market, dict):
        return False
    status = str(market.get("status") or "").strip().lower()
    if status in {"closed", "finalized", "settled", "initialized"}:
        return False
    close = market.get("close_time")
    if close:
        from datetime import datetime

        try:
            close_ts = datetime.fromisoformat(str(close).replace("Z", "+00:00")).timestamp()
        except (ValueError, TypeError):
            close_ts = None
        if close_ts is not None:
            import time as _time

            if close_ts < (now_ts if now_ts is not None else _time.time()):
                return False
    return True


# --- live price resolution (mirrors KingsPicksExecutor._plan_order) ----------
async def _fetch_market(client: Any, ticker: str) -> dict[str, Any]:
    """Fetch the market object for ``ticker`` (``{}`` on any error)."""
    try:
        if hasattr(client, "get_market"):
            market = await client.get_market(ticker)
            if isinstance(market, dict):
                inner = market.get("market")
                return inner if isinstance(inner, dict) else market
    except Exception as exc:  # noqa: BLE001 - a quote failure is never fatal here
        logger.debug("contract_resolver: get_market(%s) failed: %s", ticker, exc)
    try:
        data = await client.get_markets(ticker=ticker)
    except Exception as exc:  # noqa: BLE001
        logger.debug("contract_resolver: get_markets(%s) failed: %s", ticker, exc)
        return {}
    markets = data.get("markets", []) if isinstance(data, dict) else []
    return markets[0] if markets else {}


def _ask_cents_from_market(market: Any, side: str) -> int | None:
    """Buying YES pays ``yes_ask``; buying NO pays ``1 - yes_bid``."""
    if not isinstance(market, dict):
        return None
    key = "yes_ask" if side == "yes" else "no_ask"
    price = _quote(market, key)
    if price is not None and 0.0 < price < 1.0:
        return max(1, int(round(price * 100)))
    if side != "yes":
        yes_bid = _quote(market, "yes_bid")
        if yes_bid is not None and 0.0 < yes_bid < 1.0:
            return max(1, int(round((1.0 - yes_bid) * 100)))
    return None


async def _live_price_cents(
    client: Any,
    ticker: str,
    side: str,
    *,
    market: dict[str, Any] | None = None,
    signal: Any = None,
) -> tuple[int | None, str]:
    """Resolve the live executable ask for ``ticker`` on ``side``.

    Returns ``(price_cents, price_source)``. The four tiers mirror the executor's
    ``_plan_order`` exactly so the resolver and the submitter can never disagree
    about what "the ask" is.
    """
    # Tier 1: the market object's own quote.
    cents = _ask_cents_from_market(market, side)
    if cents is not None:
        return cents, "market_quote"

    # Tier 2: the raw orderbook top-of-book.
    try:
        book = await client.get_orderbook(ticker)
        yes_ask, yes_bid = _orderbook_top_of_book(book)
        if yes_ask is not None and yes_bid is not None:
            ask = yes_ask if side == "yes" else round(1.0 - yes_bid, 4)
            if 0.0 < ask < 1.0:
                return max(1, int(round(ask * 100))), "orderbook"
    except Exception as exc:  # noqa: BLE001
        logger.debug("contract_resolver: get_orderbook(%s) failed: %s", ticker, exc)

    # Tier 3: re-fetch the market object with a fresh REST call.
    fresh = await _fetch_market(client, ticker)
    cents = _ask_cents_from_market(fresh, side)
    if cents is not None:
        return cents, "market_refetch"

    # Tier 4: thin/empty book -- quote the whale's own stated cap.
    cap = _signal_cap_cents(signal)
    if cap is not None:
        return cap, "whale_cap_fallback"
    return None, "unavailable"


# --- candidate selection for an ambiguous strike ------------------------------
def _candidate_row(market: Any, side: str) -> dict[str, Any]:
    """Compact candidate descriptor for the selector buttons/message."""
    strike = _strike_of_market(market)
    return {
        "ticker": _ticker_of_market(market),
        "strike": strike,
        "strike_label": f"${strike:,.2f}" if strike else str(market.get("title") or ""),
        "side": side,
        "subtitle": str(market.get("subtitle") or market.get("yes_sub_title") or "")[:60],
    }


def _ambiguity_tolerance(strike: float | None) -> float:
    """Match band for a whale strike — always < half the $100 ladder increment.

    The band is $25-$40. Since the nearest other rung is $100 away, a match can
    never span two strikes: a $65,500 call cannot reach $65,400 or $65,600.
    """
    if strike is None or strike <= 0:
        return AMBIGUITY_TOLERANCE_USD
    band = max(AMBIGUITY_TOLERANCE_USD, float(strike) * AMBIGUITY_TOLERANCE_PCT)
    return min(band, MAX_STRIKE_MATCH_USD)


def _close_ts_of_market(market: Any) -> float | None:
    """A market's own expiry as epoch seconds, or ``None`` when it has none."""
    if not isinstance(market, dict):
        return None
    for key in ("close_time", "expiration_time", "latest_expiration_time", "expected_expiration_time"):
        raw = market.get(key)
        if not raw:
            continue
        try:
            from datetime import datetime

            return datetime.fromisoformat(
                str(raw).replace("Z", "+00:00")
            ).timestamp()
        except (TypeError, ValueError):
            continue
    return None


def _signal_close_ts(signal: Any, now_ts: float | None = None) -> float | None:
    """The call's stated close as epoch seconds, re-anchored to ``now_ts`` if needed."""
    try:
        explicit = getattr(signal, "target_close_ts", None)
        if explicit is not None:
            return float(explicit)
    except (TypeError, ValueError):
        pass
    hour = getattr(signal, "close_hour_est", None)
    if hour is None:
        return None
    try:
        from btc_edge.kings_picks.signal_parser import est_wall_clock_epoch

        return est_wall_clock_epoch(
            int(hour), int(getattr(signal, "close_minute_est", 0) or 0), now_ts
        )
    except Exception:  # noqa: BLE001 - a missing helper must never guess
        return None


def _filter_to_hourly_window(
    markets: list[dict[str, Any]], close_ts: float, now_ts: float | None = None
) -> list[dict[str, Any]]:
    """Only the OPEN markets whose expiry is the SAME hourly window as ``close_ts``.

    The KXBTCD list repeats an identical $100 strike ladder in every hourly window,
    so this filter — not the strike — is what makes a ticker-less hourly call
    identifiable at all. A market with no readable ``close_time`` is dropped rather
    than assumed to belong to the window. ``now_ts`` is threaded through so the
    caller's clock (not the wall clock) decides what counts as open.
    """
    windowed: list[dict[str, Any]] = []
    for market in markets:
        if not _market_is_open(market, now_ts):
            continue
        ts = _close_ts_of_market(market)
        if ts is None:
            continue
        if abs(ts - float(close_ts)) <= HOURLY_CLOSE_WINDOW_S:
            windowed.append(market)
    return windowed


def _nearest_candidates(
    markets: list[dict[str, Any]], target: float | None, side: str
) -> tuple[dict[str, Any], ...]:
    """The ``MAX_SELECTOR_CANDIDATES`` open markets nearest ``target``."""
    scored: list[tuple[float, dict[str, Any]]] = []
    for market in markets:
        if not _market_is_open(market):
            continue
        strike = _strike_of_market(market)
        if strike is None:
            continue
        distance = abs(strike - target) if target is not None else 0.0
        scored.append((distance, _candidate_row(market, side)))
    scored.sort(key=lambda item: item[0])
    return tuple(row for _dist, row in scored[:MAX_SELECTOR_CANDIDATES])


async def _btc_markets(client: Any) -> list[dict[str, Any]]:
    """Fetch the live BTC market list (``[]`` on any failure)."""
    try:
        markets = await client.get_btc_markets()
    except Exception as exc:  # noqa: BLE001 - resolution must never raise
        logger.debug("contract_resolver: get_btc_markets failed: %s", exc)
        return []
    if isinstance(markets, dict):
        inner = markets.get("markets")
        return list(inner) if isinstance(inner, list) else []
    return list(markets) if isinstance(markets, list) else []


# --- the resolver ------------------------------------------------------------
async def resolve_live_kalshi_contract(
    client: Any,
    signal: Any,
    *,
    spot: float | None = None,
    now_ts: float | None = None,
) -> LiveContractResolution:
    """Resolve ONE live Kalshi contract (ticker + real ask) for a whale call.

    ``client`` is a :class:`~btc_edge.connectors.kalshi_client.KalshiClient`. The
    function never raises: any transport failure degrades to an explicit
    ``SOURCE_NONE`` / ``ambiguous`` resolution so the caller can hold the call
    instead of firing a guessed contract.

    ``spot`` is accepted for callers that already hold a spot tick; it is not
    required because the strike matcher uses the WHALE'S strike as its reference.
    """
    side = _signal_side(signal)
    contract_type = _signal_contract_type(signal)
    strike = _signal_strike(signal)
    explicit = _signal_ticker(signal)
    label = _strike_label(signal, strike)

    # 1) Explicit ticker -- authoritative; only verify it is open and read the ask.
    if explicit:
        market = await _fetch_market(client, explicit)
        if not _market_is_open(market, now_ts):
            return LiveContractResolution(
                ticker=explicit,
                side=side,
                contract_type=contract_type,
                strike_label=label,
                strike_price=strike,
                source=SOURCE_EXPLICIT_TICKER,
                reason="whale ticker is not an open market",
            )
        cents, price_source = await _live_price_cents(
            client, explicit, side, market=market, signal=signal
        )
        if cents is None:
            return LiveContractResolution(
                ticker=explicit,
                side=side,
                contract_type=contract_type,
                strike_label=label,
                strike_price=strike,
                source=SOURCE_EXPLICIT_TICKER,
                reason="whale ticker has no live quote",
            )
        return LiveContractResolution(
            ticker=explicit,
            side=side,
            price_cents=cents,
            contract_type=contract_type,
            strike_label=label,
            strike_price=strike,
            source=SOURCE_EXPLICIT_TICKER,
            reason=f"explicit whale ticker ({price_source})",
        )

    markets = await _btc_markets(client)

    # 1b) HOURLY CLOSE-TIME FALLBACK — ticker-less hourly calls ONLY.
    #
    #     A "closes 2pm EST" call names its EXPIRY but not its contract, while the
    #     KXBTCD list repeats the same $100 strike ladder in EVERY hourly window. So
    #     the WINDOW is filtered first and the strike matched inside it. The fast
    #     path above (an explicit ``KXBTCD-…`` ticker) is never touched, and a 15m
    #     call keeps its existing behaviour.
    #
    #     HARD INVARIANT: after the window filter + the sub-half-step strike
    #     tolerance there must be EXACTLY ONE matching contract. Zero or several ->
    #     ``ambiguous`` + the 1-Click Strike Selector. This never guesses.
    if contract_type == "60m" and strike is not None:
        close_ts = _signal_close_ts(signal, now_ts)
        if close_ts is not None:
            windowed = _filter_to_hourly_window(markets, close_ts, now_ts)
            if not windowed:
                return LiveContractResolution(
                    side=side,
                    contract_type=contract_type,
                    strike_label=label,
                    strike_price=strike,
                    source=SOURCE_NONE,
                    ambiguous=True,
                    candidates=_nearest_candidates(markets, strike, side),
                    reason="no open KXBTCD contract closes at the stated time",
                )
            tolerance = _ambiguity_tolerance(strike)
            matches: list[dict[str, Any]] = []
            for candidate in windowed:
                cand_strike = _strike_of_market(candidate)
                if cand_strike is not None and abs(float(cand_strike) - strike) <= tolerance:
                    matches.append(candidate)
            if len(matches) != 1:
                return LiveContractResolution(
                    side=side,
                    contract_type=contract_type,
                    strike_label=label,
                    strike_price=strike,
                    source=SOURCE_NONE,
                    ambiguous=True,
                    candidates=_nearest_candidates(windowed, strike, side),
                    reason=(
                        f"{len(matches)} contracts match the ${strike:,.2f} strike "
                        "in that hourly window (need exactly 1)"
                    ),
                )
            chosen = matches[0]
            ticker = _ticker_of_market(chosen)
            source = SOURCE_STRIKE_ABOVE if side == "yes" else SOURCE_STRIKE_BELOW
            cents, price_source = await _live_price_cents(
                client, ticker, side, market=chosen, signal=signal
            )
            chosen_strike = _strike_of_market(chosen) or strike
            if cents is None:
                return LiveContractResolution(
                    ticker=ticker,
                    side=side,
                    contract_type=contract_type,
                    strike_label=label,
                    strike_price=strike,
                    source=source,
                    ambiguous=True,
                    candidates=_nearest_candidates(windowed, strike, side),
                    reason="hourly strike matched but the market has no live quote",
                )
            return LiveContractResolution(
                ticker=ticker,
                side=side,
                price_cents=cents,
                contract_type=contract_type,
                strike_label=label,
                strike_price=strike,
                source=source,
                reason=(
                    f"hourly window matched at ${chosen_strike:,.2f} ({price_source})"
                ),
            )

    # 2) Strike-based -- match the whale's OWN strike against the live market list.
    if strike is not None:
        if not markets:
            return LiveContractResolution(
                side=side,
                contract_type=contract_type,
                strike_label=label,
                strike_price=strike,
                source=SOURCE_NONE,
                reason="no live BTC markets available",
            )
        from btc_edge.connectors.kalshi_client import resolve_btc_markets

        above, below = resolve_btc_markets(markets, strike, now_ts)
        chosen = above if side == "yes" else below
        source = SOURCE_STRIKE_ABOVE if side == "yes" else SOURCE_STRIKE_BELOW
        tolerance = _ambiguity_tolerance(strike)
        chosen_strike = _strike_of_market(chosen)
        if (
            chosen is not None
            and chosen_strike is not None
            and abs(chosen_strike - strike) <= tolerance
        ):
            ticker = _ticker_of_market(chosen)
            cents, price_source = await _live_price_cents(
                client, ticker, side, market=chosen, signal=signal
            )
            if cents is not None:
                return LiveContractResolution(
                    ticker=ticker,
                    side=side,
                    price_cents=cents,
                    contract_type=contract_type,
                    strike_label=label,
                    strike_price=strike,
                    source=source,
                    reason=f"strike ${chosen_strike:,.2f} matched ({price_source})",
                )
            return LiveContractResolution(
                ticker=ticker,
                side=side,
                contract_type=contract_type,
                strike_label=label,
                strike_price=strike,
                source=source,
                ambiguous=True,
                candidates=_nearest_candidates(markets, strike, side),
                reason="strike matched but the market has no live quote",
            )
        return LiveContractResolution(
            side=side,
            contract_type=contract_type,
            strike_label=label,
            strike_price=strike,
            source=SOURCE_NONE,
            ambiguous=True,
            candidates=_nearest_candidates(markets, strike, side),
            reason=f"no market within ${tolerance:,.0f} of the ${strike:,.2f} whale strike",
        )

    # 3) 15m window -- no ticker and no strike: a plain up/down binary.
    if not markets:
        return LiveContractResolution(
            side=side,
            contract_type=contract_type,
            source=SOURCE_NONE,
            reason="no live BTC markets available",
        )
    from btc_edge.connectors.kalshi_client import resolve_btc_15m_market

    market = resolve_btc_15m_market(markets, now_ts)
    ticker = _ticker_of_market(market)
    if not ticker:
        return LiveContractResolution(
            side=side,
            contract_type=contract_type,
            source=SOURCE_NONE,
            reason="no open KXBTC15M window",
        )
    cents, price_source = await _live_price_cents(
        client, ticker, side, market=market, signal=signal
    )
    if cents is None:
        return LiveContractResolution(
            ticker=ticker,
            side=side,
            contract_type=contract_type,
            source=SOURCE_15M_WINDOW,
            reason="15m window has no live quote",
        )
    return LiveContractResolution(
        ticker=ticker,
        side=side,
        price_cents=cents,
        contract_type=contract_type,
        source=SOURCE_15M_WINDOW,
        reason=f"open 15m window ({price_source})",
    )


# --- the 1-Click Strike Selector ---------------------------------------------
def _selector_callback(call_id: Any, ticker: str) -> str:
    """Build a ``callback_data`` string that stays under Telegram's 64-byte cap.

    Telegram hard-rejects ``callback_data`` over 64 bytes. A naive slice would
    corrupt the TICKER -- the one field the tap cannot work without -- so the
    optional call id is dropped first. A Kalshi ticker is at most ~30 ASCII
    chars, so ``strike_sel:<ticker>`` always fits.
    """
    cid = str(call_id or "").strip()
    tick = str(ticker or "").strip()
    full = f"{STRIKE_SELECT_PREFIX}:{cid}:{tick}" if cid else f"{STRIKE_SELECT_PREFIX}:{tick}"
    if len(full.encode("utf-8")) <= 64:
        return full
    short = f"{STRIKE_SELECT_PREFIX}:{tick}"
    return short.encode("utf-8")[:64].decode("utf-8", "ignore")


def build_strike_selector_buttons(
    resolution: LiveContractResolution,
    call_id: Any = None,
) -> list[dict[str, str]]:
    """The inline keyboard for the 1-Click Strike Selector.

    One button per candidate contract. Each tap forces that exact ticker through
    the normal dual-wallet execution path. Returns ``[]`` when there is nothing
    to choose between -- the caller then simply holds the call.
    """
    buttons: list[dict[str, str]] = []
    for row in resolution.candidates:
        ticker = str(row.get("ticker") or "").strip()
        if not ticker:
            continue
        label = str(row.get("strike_label") or ticker).strip() or ticker
        side = str(row.get("side") or resolution.side or "yes").upper()
        buttons.append(
            {
                "text": f"{label} {side}",
                "callback_data": _selector_callback(call_id, ticker),
            }
        )
    return buttons


def format_strike_selector_message(
    resolution: LiveContractResolution,
    *,
    call_id: Any = None,
    title: str = "",
) -> str:
    """The 1-Click Strike Selector message body (plain text for Telegram HTML).

    Deliberately explicit that NO order was fired: the selector is a safety hold,
    not a partial fill. The operator picks the contract or lets the call lapse.
    """
    lines: list[str] = []
    if title:
        lines.append(str(title).strip())
    lines.append("⚠️ AMBIGUOUS STRIKE — ONE-TAP PICK REQUIRED")
    lines.append("━━━━━━━━━━━━━━━━━━━━━━")
    if resolution.strike_label:
        lines.append(f"🎯 Whale strike: {resolution.strike_label}")
    lines.append(f"🧭 Direction: {str(resolution.side or 'yes').upper()}")
    if resolution.contract_type:
        lines.append(f"🧱 Contract type: {resolution.contract_type}")
    if resolution.reason:
        lines.append(f"🧩 {resolution.reason}")
    if call_id:
        lines.append(f"🆔 Call: {call_id}")
    lines.append("")
    if resolution.candidates:
        lines.append("📋 Tap the exact contract below:")
        for index, row in enumerate(resolution.candidates, 1):
            label = row.get("strike_label") or row.get("ticker")
            lines.append(f"  {index}. {label} — {row.get('ticker')}")
    else:
        lines.append("🚫 No candidate contract matched — HOLD the call.")
    lines.append("━━━━━━━━━━━━━━━━━━━━━━")
    lines.append("✅ No order was fired. The strike is NOT guessed.")
    return "\n".join(lines)


def selector_payload(callback_data: Any) -> str | None:
    """Extract the ticker from a ``strike_sel:<call_id>:<ticker>`` callback.

    Returns ``None`` for any string that is not a selector tap so the Telegram
    router can safely fall through to its other handlers.
    """
    raw = str(callback_data or "").strip()
    prefix = f"{STRIKE_SELECT_PREFIX}:"
    if not raw.startswith(prefix):
        return None
    tail = raw[len(prefix) :]
    if not tail:
        return None
    ticker = tail.split(":")[-1].strip().upper()
    return ticker or None


def selector_call_id(callback_data: Any) -> str | None:
    """Extract the ``call_id`` from ``strike_sel:<call_id>:<ticker>``.

    ``None`` when the callback carries no call id -- ``_selector_callback`` drops
    it when the full payload would breach Telegram's 64-byte cap, in which case
    the held signal is looked up by ticker instead.
    """
    raw = str(callback_data or "").strip()
    prefix = f"{STRIKE_SELECT_PREFIX}:"
    if not raw.startswith(prefix):
        return None
    parts = raw[len(prefix) :].split(":")
    if len(parts) < 2:
        return None
    return parts[0].strip() or None


__all__ = [
    "AMBIGUITY_TOLERANCE_PCT",
    "AMBIGUITY_TOLERANCE_USD",
    "MAX_SELECTOR_CANDIDATES",
    "SOURCES",
    "SOURCE_15M_WINDOW",
    "SOURCE_EXPLICIT_TICKER",
    "SOURCE_NONE",
    "SOURCE_STRIKE_ABOVE",
    "SOURCE_STRIKE_BELOW",
    "STRIKE_SELECT_PREFIX",
    "LiveContractResolution",
    "build_strike_selector_buttons",
    "format_strike_selector_message",
    "resolve_live_kalshi_contract",
    "selector_call_id",
    "selector_payload",
]


