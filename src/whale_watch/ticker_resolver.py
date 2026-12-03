"""Kalshi market ticker resolution for whale signals.

Turns a whale call (``Hourly NO`` / ``15m YES``, optionally with an explicit
strike price or a deep-link URL) into a concrete, active, unexpired Kalshi
``MarketTarget`` for the BTC series:

* ``KXBTC15M`` — the 15-minute "BTC up in next 15m?" binary (no strike).
* ``KXBTCD``   — the hourly above/below strike ladder (a strike is matched when
  present, else the nearest strike to live spot is selected).

The core resolver is a *pure* function that searches an already-fetched list of
market dicts (so it is unit-testable offline); an async wrapper
``resolve_kalshi_market_async`` interrogates Kalshi's live ``GET /markets``
endpoint and delegates to the same pure logic.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import Any

from whale_watch.link_resolver import normalize_side

# Kalshi BTC series tickers.
SERIES_15M = "KXBTC15M"
SERIES_HOURLY = "KXBTCD"

# Market statuses that are NOT tradeable.
_CLOSED_STATUSES = {"closed", "finalized", "settled", "initialized", "paused"}

_TIMEFRAME_ALIASES = {
    "15m": "15m",
    "15min": "15m",
    "15": "15m",
    "hourly": "hourly",
    "1h": "hourly",
    "60m": "hourly",
    "60min": "hourly",
    "hour": "hourly",
}


def _normalize_timeframe(timeframe: str) -> str:
    key = (timeframe or "").strip().lower().replace(" ", "")
    if key in _TIMEFRAME_ALIASES:
        return _TIMEFRAME_ALIASES[key]
    raise ValueError(f"unsupported timeframe {timeframe!r} (expected 15m or hourly)")


def _normalize_side_yes_no(side: str) -> str:
    n = normalize_side(side)
    if n == "YES":
        return "yes"
    if n == "NO":
        return "no"
    return (side or "yes").strip().lower()


def _parse_ts(value: Any) -> float | None:
    if not value:
        return None
    if isinstance(value, (int, float)):
        return float(value)
    try:
        return datetime.fromisoformat(str(value).replace("Z", "+00:00")).timestamp()
    except (ValueError, TypeError):
        return None


def _format_date(dt: datetime) -> str:
    """Kalshi ticker date component: ``26NOV05`` (``%y%m%d`` upper-cased)."""
    return f"{dt:%y}{dt:%b}{dt:%d}".upper()


def _ticker_from_url(url: str) -> str | None:
    """Extract a ``KXBTCD-...`` / ``KXBTC15M-...`` ticker from a deep-link URL."""
    import re

    m = re.search(r"(KXBTCD-|KXBTC15M-)[A-Z0-9.\-]+", (url or "").upper())
    return m.group(0).rstrip(".") if m else None


def _strike_from_market(m: dict[str, Any]) -> float | None:
    stype = (m.get("strike_type") or "").lower()
    if stype == "greater":
        v = m.get("floor_strike")
    elif stype == "less":
        v = m.get("cap_strike")
    else:
        v = m.get("floor_strike") if m.get("floor_strike") is not None else m.get("cap_strike")
    try:
        return float(v) if v is not None else None
    except (TypeError, ValueError):
        return None


def _build_fallback_ticker(timeframe: str, ref: datetime, strike: float | None) -> str:
    """Deterministic ticker fallback when no live markets are available.

    Follows the observed Kalshi ticker shape: ``KXBTC15M-26NOV051500`` for 15m
    and ``KXBTCD-26NOV0523`` (plus ``-T<strike>`` when a strike is given).
    """
    date = _format_date(ref)
    if timeframe == "15m":
        # Floor to the nearest 15-minute boundary.
        floored = ref.replace(second=0, microsecond=0, minute=ref.minute // 15 * 15)
        return f"{SERIES_15M}-{date}{floored:%H%M}"
    ticker = f"{SERIES_HOURLY}-{date}{ref:%H}"
    if strike is not None:
        ticker += f"-T{strike:.2f}"
    return ticker


@dataclass(slots=True)
class MarketTarget:
    """A concrete, resolved Kalshi market for a whale signal."""

    ticker: str
    timeframe: str  # "15m" | "hourly"
    side: str  # "yes" | "no"
    series_ticker: str = SERIES_15M
    close_time_ts: float | None = None
    open_time_ts: float | None = None
    close_time: datetime | None = None
    strike: float | None = None
    status: str = "open"
    url: str = ""
    market: dict[str, Any] = field(default_factory=dict)

    @property
    def is_15m(self) -> bool:
        return self.timeframe == "15m"

    @property
    def is_hourly(self) -> bool:
        return self.timeframe == "hourly"

    @property
    def is_open(self) -> bool:
        return self.status not in _CLOSED_STATUSES

    @property
    def kalshi_url(self) -> str:
        """Canonical Kalshi market deep-link for monitoring."""
        if self.url:
            return self.url
        return f"https://kalshi.com/markets/{self.series_ticker.lower()}/{self.ticker.lower()}"

    def as_dict(self) -> dict[str, Any]:
        return {
            "ticker": self.ticker,
            "timeframe": self.timeframe,
            "side": self.side,
            "series_ticker": self.series_ticker,
            "close_time_ts": self.close_time_ts,
            "open_time_ts": self.open_time_ts,
            "close_time": self.close_time.isoformat() if self.close_time else None,
            "strike": self.strike,
            "status": self.status,
            "url": self.kalshi_url,
        }

def _eligible_markets(
    markets: list[dict[str, Any]],
    series_ticker: str,
    ref_ts: float,
    timeframe: str,
    strike: float | None,
    spot: float | None,
) -> list[dict[str, Any]]:
    """Filter markets to the active, unexpired windows of the target series."""
    out: list[dict[str, Any]] = []
    for m in markets or []:
        series = (m.get("series_ticker") or "").upper()
        if series and series != series_ticker:
            continue
        if (m.get("status") or "").lower() in _CLOSED_STATUSES:
            continue
        close_ts = _parse_ts(m.get("close_time"))
        if close_ts is not None and close_ts < ref_ts:
            continue
        # Hourly: match an explicit strike when one is requested.
        if timeframe == "hourly" and strike is not None:
            s = _strike_from_market(m)
            if s is None or abs(s - strike) > 1e-6:
                continue
        out.append(m)
    return out


def _pick_market(
    eligible: list[dict[str, Any]],
    ref_ts: float,
    timeframe: str,
    strike: float | None,
    spot: float | None,
) -> dict[str, Any]:
    """Choose the active window (open..close containing now), else nearest future.

    For an hourly ladder without an explicit strike, prefer the strike nearest to
    the live spot price; otherwise fall back to the nearest future window.
    """
    active: dict[str, Any] | None = None
    future: dict[str, Any] | None = None
    for m in eligible:
        open_ts = _parse_ts(m.get("open_time"))
        close_ts = _parse_ts(m.get("close_time"))
        if open_ts is not None and close_ts is not None and open_ts <= ref_ts < close_ts:
            active = m
            break
        if (
            open_ts is not None
            and open_ts > ref_ts
            and (future is None or open_ts < (_parse_ts(future.get("open_time")) or float("inf")))
        ):
            future = m
    if active is not None:
        return active
    if future is not None:
        return future

    # No time-bounded window matched (e.g. an hourly ladder keyed only by strike).
    if timeframe == "hourly" and strike is None and spot is not None and eligible:
        def _dist(m: dict[str, Any]) -> float:
            s = _strike_from_market(m)
            return abs(s - spot) if s is not None else float("inf")

        return min(eligible, key=_dist)
    return eligible[0]


def _target_from_market(
    m: dict[str, Any],
    timeframe: str,
    side: str,
    strike: float | None,
    url: str | None,
    series_ticker: str,
) -> MarketTarget:
    close_ts = _parse_ts(m.get("close_time"))
    open_ts = _parse_ts(m.get("open_time"))
    close_dt = datetime.fromtimestamp(close_ts, tz=UTC) if close_ts is not None else None
    resolved_strike = strike if strike is not None else _strike_from_market(m)
    return MarketTarget(
        ticker=str(m.get("ticker") or ""),
        timeframe=timeframe,
        side=side,
        series_ticker=m.get("series_ticker") or series_ticker,
        close_time_ts=close_ts,
        open_time_ts=open_ts,
        close_time=close_dt,
        strike=resolved_strike,
        status=(m.get("status") or "open").lower(),
        url=url or "",
        market=m,
    )


def resolve_kalshi_market(
    timeframe: str,
    side: str,
    reference_time: datetime | None = None,
    *,
    strike: float | None = None,
    url: str | None = None,
    markets: list[dict[str, Any]] | None = None,
    spot: float | None = None,
) -> MarketTarget:
    """Resolve a whale signal into a concrete ``MarketTarget``.

    Parameters
    ----------
    timeframe: ``"15m"`` or ``"hourly"`` (aliases accepted).
    side: ``"yes"`` / ``"no"`` (or up/down/long/short synonyms).
    reference_time: the reference instant (defaults to now, UTC).
    strike: optional explicit strike price (hourly above/below ladder).
    url: optional Kalshi deep-link whose embedded ticker takes precedence.
    markets: optional pre-fetched market list (pure path); when omitted a
        deterministic fallback ticker is built.
    spot: optional live BTC spot used to pick the nearest hourly strike.
    """
    tf = _normalize_timeframe(timeframe)
    side_n = _normalize_side_yes_no(side)
    ref = reference_time if reference_time is not None else datetime.now(UTC)
    ref_ts = ref.timestamp()
    series = SERIES_15M if tf == "15m" else SERIES_HOURLY

    url_ticker = _ticker_from_url(url) if url else None

    if markets:
        eligible = _eligible_markets(markets, series, ref_ts, tf, strike, spot)
        if eligible:
            market = _pick_market(eligible, ref_ts, tf, strike, spot)
            return _target_from_market(market, tf, side_n, strike, url, series)

    ticker = url_ticker or _build_fallback_ticker(tf, ref, strike)
    return MarketTarget(
        ticker=ticker,
        timeframe=tf,
        side=side_n,
        series_ticker=series,
        strike=strike,
        url=url or "",
    )


async def resolve_kalshi_market_async(
    client: Any,
    timeframe: str,
    side: str,
    reference_time: datetime | None = None,
    *,
    strike: float | None = None,
    url: str | None = None,
    spot: float | None = None,
) -> MarketTarget:
    """Interrogate Kalshi's live ``GET /markets`` and resolve via the pure path."""
    tf = _normalize_timeframe(timeframe)
    series = SERIES_15M if tf == "15m" else SERIES_HOURLY
    markets: list[dict[str, Any]] = []
    try:
        markets = await client.get_series_markets(series)
    except Exception:  # noqa: BLE001 - fall through to deterministic ticker
        markets = []
    return resolve_kalshi_market(
        timeframe,
        side,
        reference_time,
        strike=strike,
        url=url,
        markets=markets,
        spot=spot,
    )

