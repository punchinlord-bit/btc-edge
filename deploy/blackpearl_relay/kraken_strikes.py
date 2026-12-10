"""Live Coinbase spot + Kalshi active-strike ladder fetcher (stdlib-only).

Fetches the real BTC-USD spot from Coinbase and the active Kalshi window's strike
levels from the public trade API, then assembles the ``/api/kraken-strikes`` payload
for the "Black Pearl vs. the Kraken" visualization.

Rules: no hardcoded strikes (``strike_step`` is inferred from the sorted live strikes);
anti-stale (a failed fetch or timestamp mismatch marks ``stale: true`` with an explicit
``stale_reason``); stdlib-only HTTP so the headless relay needs no new dependency.
Both a sync entry point (standalone verifier) and an async wrapper (FastAPI endpoint).
"""

from __future__ import annotations

import json
import logging
import time
import urllib.parse
import urllib.request
from datetime import datetime
from typing import Any

logger = logging.getLogger(__name__)

COINBASE_SPOT_URL = "https://api.coinbase.com/v2/prices/BTC-USD/spot"
KALSHI_BASE_URL = "https://external-api.kalshi.com/trade-api/v2"
DEFAULT_SERIES = "KXBTC15M"
REQUEST_TIMEOUT_S = 5.0
_USER_AGENT = "blackpearl-kraken/1.0"


def _http_get_json(url: str, params: dict[str, Any] | None = None) -> Any:
    if params:
        url = f"{url}?{urllib.parse.urlencode(params)}"
    req = urllib.request.Request(url, headers={"User-Agent": _USER_AGENT, "Accept": "application/json"})
    with urllib.request.urlopen(req, timeout=REQUEST_TIMEOUT_S) as resp:
        raw = resp.read()
    return json.loads(raw.decode("utf-8")) if raw else {}


def parse_utc(value: Any) -> float | None:
    if value in (None, ""):
        return None
    if isinstance(value, (int, float)):
        return float(value)
    try:
        return datetime.fromisoformat(str(value).strip().replace("Z", "+00:00")).timestamp()
    except (ValueError, TypeError):
        return None


def _num(value: Any) -> float | None:
    if value in (None, ""):
        return None
    try:
        return float(value)
    except (TypeError, ValueError):
        return None


def fetch_coinbase_spot() -> dict[str, Any]:
    data = _http_get_json(COINBASE_SPOT_URL)
    amount = None
    if isinstance(data, dict) and isinstance(data.get("data"), dict):
        amount = data["data"].get("amount")
    price = _num(amount)
    if price is None or price <= 0:
        price = float("nan")
    return {"price": price, "source": "coinbase", "fetched_at_ts": time.time()}


def fetch_kalshi_markets(series: str = DEFAULT_SERIES) -> list[dict[str, Any]]:
    data = _http_get_json(
        f"{KALSHI_BASE_URL}/markets",
        params={"series_ticker": series, "status": "open", "limit": 200},
    )
    if not isinstance(data, dict):
        return []
    markets = data.get("markets")
    return [m for m in markets if isinstance(m, dict)] if isinstance(markets, list) else []


def active_window_markets(markets: list[dict[str, Any]], now: float) -> list[dict[str, Any]]:
    active = [
        m for m in markets
        if (parse_utc(m.get("open_time")) or 0) <= now < (parse_utc(m.get("close_time")) or float("inf"))
    ]
    if not active:
        return []
    close = min(parse_utc(m.get("close_time")) or float("inf") for m in active)
    return [m for m in active if (parse_utc(m.get("close_time")) or 0.0) <= close + 1.0]


def _ticker_strike(ticker: str) -> float | None:
    if not ticker:
        return None
    for part in reversed(str(ticker).split("-")):
        p = part.strip().upper()
        if p.startswith("T") and p[1:].replace(".", "", 1).isdigit():
            try:
                return float(p[1:])
            except ValueError:
                return None
    return None


def extract_strikes(markets: list[dict[str, Any]]) -> list[float]:
    values: set[float] = set()
    for m in markets:
        for key in ("floor_strike", "cap_strike"):
            v = _num(m.get(key))
            if v is not None and v > 0:
                values.add(v)
        tk = _ticker_strike(m.get("ticker"))
        if tk is not None and tk > 0:
            values.add(tk)
    return sorted(values)


def infer_step(strikes: list[float]) -> float | None:
    if len(strikes) < 2:
        return None
    gaps = sorted(round(b - a, 4) for a, b in zip(strikes, strikes[1:], strict=False) if b > a)
    if not gaps:
        return None
    return gaps[len(gaps) // 2]


def build_payload(
    *, series: str, spot: dict[str, Any], markets: list[dict[str, Any]], now: float
) -> dict[str, Any]:
    """Assemble the ``/api/kraken-strikes`` payload from live inputs."""
    spot_price = float(spot.get("price") or float("nan"))
    active = active_window_markets(markets, now)
    window_ticker = active[0].get("ticker") if active else None
    window_start = parse_utc(active[0].get("open_time")) if active else None
    window_close = parse_utc(active[0].get("close_time")) if active else None

    strikes = extract_strikes(active) if active else []
    step = infer_step(strikes)

    strike_rows: list[dict[str, Any]] = []
    for s in strikes:
        row: dict[str, Any] = {"strike": s, "yes_price": None, "no_price": None, "live_quotes": False}
        for m in active:
            if s not in extract_strikes([m]):
                continue
            yes_bid, yes_ask = _num(m.get("yes_bid")), _num(m.get("yes_ask"))
            if yes_bid is not None and yes_ask is not None:
                row["yes_price"] = round((yes_bid + yes_ask) / 2.0, 4)
                row["live_quotes"] = True
            no_bid, no_ask = _num(m.get("no_bid")), _num(m.get("no_ask"))
            if no_bid is not None and no_ask is not None:
                row["no_price"] = round((no_bid + no_ask) / 2.0, 4)
            elif row["yes_price"] is not None:
                row["no_price"] = round(1.0 - row["yes_price"], 4)
            break
        strike_rows.append(row)

    spot_ok = spot_price == spot_price and spot_price > 0
    stale = False
    stale_reason = ""
    if not spot_ok:
        stale, stale_reason = True, "coinbase_spot_unavailable"
    elif not active:
        stale, stale_reason = True, "no_active_kalshi_window"
    elif window_close is not None and (now > window_close or now < (window_start or 0)):
        stale, stale_reason = True, "window_timestamp_mismatch"

    return {
        "series_ticker": series,
        "window_ticker": window_ticker,
        "event_ticker": window_ticker.split("-")[0] if window_ticker else series,
        "window_start_ts": window_start,
        "window_close_ts": window_close,
        "fetched_at_ts": now,
        "spot_price": spot_price if spot_ok else None,
        "spot_source": spot.get("source") if spot_ok else None,
        "strike_step": step,
        "strikes": strike_rows,
        "live_quotes": any(r["live_quotes"] for r in strike_rows),
        "stale": stale,
        "stale_reason": stale_reason or None,
    }


def fetch_kraken_strikes(series: str = DEFAULT_SERIES) -> dict[str, Any]:
    """Sync top-level fetch (standalone verifier)."""
    now = time.time()
    try:
        spot = fetch_coinbase_spot()
    except Exception as exc:  # noqa: BLE001 - a dead feed is marked stale, not raised
        logger.warning("kraken-strikes: coinbase spot failed: %s", exc)
        spot = {"price": float("nan"), "source": None, "fetched_at_ts": now}
    try:
        markets = fetch_kalshi_markets(series)
    except Exception as exc:  # noqa: BLE001
        logger.warning("kraken-strikes: kalshi markets failed: %s", exc)
        markets = []
    return build_payload(series=series, spot=spot, markets=markets, now=now)


async def fetch_kraken_strikes_async(series: str = DEFAULT_SERIES) -> dict[str, Any]:
    """Async wrapper for the FastAPI endpoint (stdlib fetch on a worker thread)."""
    import asyncio

    return await asyncio.to_thread(fetch_kraken_strikes, series)


__all__ = [
    "DEFAULT_SERIES",
    "active_window_markets",
    "build_payload",
    "extract_strikes",
    "fetch_kraken_strikes",
    "fetch_kraken_strikes_async",
    "infer_step",
    "parse_utc",
]

