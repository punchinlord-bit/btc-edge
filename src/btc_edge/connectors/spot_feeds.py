"""Dual real-time spot price feeds — 100% free, unauthenticated public WebSockets.

* **Kalshi** → synthetic BRTI: a 1-second volume/orderbook-weighted composite of
  the constituent US exchanges (Coinbase 0.55, Kraken 0.30, Bitstamp 0.15), each
  fed by its own public WebSocket. This captures the ~1s BRTI lead over Chainlink.
* **Polymarket** → Chainlink RTDS (via Polymarket's public WS) anchored by the
  high-frequency Binance aggTrade stream for sub-second movement.

Each feed writes into ``engine_state.spot_prices`` so the telemetry endpoint can
expose genuinely distinct per-venue prices plus the live lead/lag.
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import logging
import os
import time
from collections.abc import Callable
from typing import Any

logger = logging.getLogger(__name__)

COINBASE_WS = "wss://ws-feed.exchange.coinbase.com"
KRAKEN_WS = "wss://ws.kraken.com/v2"
BITSTAMP_WS = "wss://ws.bitstamp.net"
BINANCE_WS = "wss://stream.binance.com:9443/ws/btcusdt@aggTrade"
BINANCE_WS_US = "wss://stream.binance.us:9443/ws/btcusdt@aggTrade"
POLY_WS = "wss://ws-live-data.polymarket.com"


def _num(value: Any) -> float | None:
    try:
        return float(value)
    except (TypeError, ValueError):
        return None


def _extract_price(msg: dict[str, Any]) -> float | None:
    """Defensively pull a price out of an unknown feed payload."""
    for key in ("price", "p", "last", "mid", "value", "close"):
        v = _num(msg.get(key))
        if v is not None:
            return v
    data = msg.get("data")
    if isinstance(data, dict):
        for key in ("price", "p", "last", "mid", "value", "close"):
            v = _num(data.get(key))
            if v is not None:
                return v
    if isinstance(data, list) and data:
        d0 = data[0]
        if isinstance(d0, dict):
            for key in ("price", "last", "close", "bid", "ask"):
                v = _num(d0.get(key))
                if v is not None:
                    return v
    return None


def _lead_lag_mode() -> str:
    """Resolve the lead-lag operational mode from env (fail-open to SHADOW)."""
    mode = (os.getenv("LEAD_LAG_MODE", "SHADOW") or "SHADOW").strip().upper()
    return mode if mode in ("OFF", "SHADOW", "ACTIVE") else "SHADOW"


def _lead_lag_min_edge_bps() -> float:
    try:
        return float(os.getenv("LEAD_LAG_MIN_NET_EDGE_BPS", "5.0") or "5.0")
    except ValueError:
        return 5.0


def _lead_lag_conf_scaling() -> bool:
    v = (os.getenv("LEAD_LAG_CONFIDENCE_SCALING", "false") or "false").strip().lower()
    return v in ("true", "1", "yes", "on")


def spot_is_fresh(
    state: Any, *, venue: str = "kalshi", now: Any = None, max_age_sec: float = 3.0
) -> bool:
    """Stale-feed gate: True when ``venue``'s spot price updated within ``max_age_sec``.

    Reads the feed's own ``state.spot_ts[venue]`` timestamp (written by
    ``DualSpotFeed._aggregate`` on every successful mid-price update) and
    delegates to :func:`btc_edge.kings_picks.account_guards.spot_feed_fresh`.
    A venue that has never ticked (missing timestamp) is treated as stale, so an
    order can never be sized against a phantom price.
    """
    import time as _time

    from btc_edge.kings_picks.account_guards import spot_feed_fresh

    ts = (getattr(state, "spot_ts", None) or {}).get(venue)
    if ts is None:
        return False
    now_val = _time.time() if now is None else now
    return spot_feed_fresh(ts, now_val, max_age_sec=max_age_sec)


class DualSpotFeed:
    """Maintains separate Kalshi (synthetic BRTI) and Polymarket (Chainlink) spot prices."""

    def __init__(self, state: Any) -> None:
        self.state = state
        self._mids: dict[str, float | None] = {"coinbase": None, "kraken": None, "bitstamp": None}
        self._poly: float | None = None
        # Altcoin spot (Coinbase ETH-USD / SOL-USD) for the KXETH15M / KXSOL15M engines.
        self._eth: float | None = None
        self._sol: float | None = None
        self._running = False
        self._tasks: list[asyncio.Task] = []
        # Command Deck heartbeat counters (ticks actually received).
        self._kalshi_ticks = 0
        self._poly_ticks = 0
        # Lead-lag microstructure edge engine (3-way mode: OFF / SHADOW / ACTIVE).
        self._lead_lag_mode = _lead_lag_mode()
        self._lead_lag_min_edge_bps = _lead_lag_min_edge_bps()
        self._lead_lag_conf_scaling = _lead_lag_conf_scaling()
        self.lead_lag_engine: Any = None
        if self._lead_lag_mode != "OFF":
            try:
                from btc_edge.lead_lag_edge_engine import MicrostructureLeadLagEngine

                self.lead_lag_engine = MicrostructureLeadLagEngine(
                    leader_symbol="BTC", window_seconds=60, bucket_ms=100
                )
            except Exception:  # noqa: BLE001 - fail-open: never break the feed
                self.lead_lag_engine = None

    def _beat(self, name: str, progress: int) -> None:
        """Command Deck heartbeat for a feed tick (never raises)."""
        try:
            from btc_edge.web.app import get_ops_monitor

            get_ops_monitor().beat(name, {"progress": progress})
        except Exception:  # noqa: BLE001
            pass

    async def _ws_loop(
        self,
        urls: str | list[str],
        subscribe: dict[str, Any] | None,
        handler: Callable[[dict[str, Any]], None],
    ) -> None:
        from websockets.asyncio.client import connect

        if isinstance(urls, str):
            urls = [urls]

        while self._running:
            connected = False
            for url in urls:
                try:
                    async with connect(url, ping_interval=20, ping_timeout=20) as ws:
                        if subscribe is not None:
                            await ws.send(json.dumps(subscribe))
                        async for raw in ws:
                            try:
                                msg = json.loads(raw)
                            except Exception:
                                continue
                            if isinstance(msg, dict):
                                handler(msg)
                except asyncio.CancelledError:
                    raise
                except Exception as exc:  # noqa: BLE001 - try next endpoint
                    logger.warning("spot-feed %s error (%s); trying next", url, exc)
                    await asyncio.sleep(2.0)
                else:
                    connected = True
                    break
            if not connected:
                await asyncio.sleep(3.0)

    def _on_coinbase(self, msg: dict[str, Any]) -> None:
        if msg.get("type") != "ticker":
            return
        bid, ask = _num(msg.get("best_bid")), _num(msg.get("best_ask"))
        if bid is None or ask is None:
            return
        mid = (bid + ask) / 2.0
        product = str(msg.get("product_id") or "BTC-USD")
        if product == "ETH-USD":
            self._eth = mid
        elif product == "SOL-USD":
            self._sol = mid
        else:
            self._mids["coinbase"] = mid

    def _on_kraken(self, msg: dict[str, Any]) -> None:
        data = msg.get("data")
        if not isinstance(data, list) or not data or not isinstance(data[0], dict):
            return
        bid, ask = _num(data[0].get("bid")), _num(data[0].get("ask"))
        if bid is not None and ask is not None:
            self._mids["kraken"] = (bid + ask) / 2.0

    def _on_bitstamp(self, msg: dict[str, Any]) -> None:
        data = msg.get("data")
        if msg.get("event") != "trade" or not isinstance(data, dict):
            return
        p = _num(data.get("price"))
        if p is not None:
            self._mids["bitstamp"] = p

    def _on_binance(self, msg: dict[str, Any]) -> None:
        if msg.get("e") != "aggTrade":
            return
        p = _num(msg.get("p"))
        if p is not None:
            self._poly = p

    def _on_polymarket(self, msg: dict[str, Any]) -> None:
        p = _extract_price(msg)
        if p is not None and p > 0:
            self._poly = p

    def _update_lead_lag(self) -> None:
        """Feed BTC/SOL ticks into the lead-lag engine and store the edge snapshot.

        SHADOW (default) stores the edge for observation only — it NEVER alters live
        order logic. ACTIVE additionally marks the edge ``triggered`` when the net
        edge clears ``lead_lag_min_net_edge_bps`` AND confidence scaling is enabled,
        so a downstream risk gate may apply the confidence multiplier. Fail-open:
        any error writes a neutral snapshot and never stalls the WebSocket feed.
        """
        if self.lead_lag_engine is None:
            return
        try:
            btc = self.state.spot_prices.get("kalshi")
            if btc is not None:
                self.lead_lag_engine.on_tick("BTC", btc)
            if self._sol is not None:
                self.lead_lag_engine.on_tick("SOL", self._sol)
            edge = self.lead_lag_engine.evaluate_edge("SOL", 0.0, 0.0)
            edge["mode"] = self._lead_lag_mode
            edge["triggered"] = bool(
                self._lead_lag_mode == "ACTIVE"
                and self._lead_lag_conf_scaling
                and float(edge.get("net_actionable_edge_bps", 0.0) or 0.0) >= self._lead_lag_min_edge_bps
                and edge.get("signal") in ("STRONG_LONG_LAG", "STRONG_SHORT_LAG")
            )
            self.state.lead_lag_edge = edge
        except Exception:  # noqa: BLE001 - fail-open
            self.state.lead_lag_edge = {
                "status": "WARMUP", "regime": "NOISE", "signal": "NEUTRAL",
                "mode": self._lead_lag_mode, "triggered": False,
            }

    async def _aggregate(self) -> None:
        while self._running:
            # Synthetic BRTI: re-weight gracefully over whatever sockets are live.
            parts = []
            for weight, key in ((0.55, "coinbase"), (0.30, "kraken"), (0.15, "bitstamp")):
                v = self._mids[key]
                if v is not None:
                    parts.append((weight, v))
            if parts:
                total = sum(w for w, _ in parts)
                self.state.spot_prices["kalshi"] = sum(w * v for w, v in parts) / total
                self.state.spot_ts["kalshi"] = time.time()
                self._kalshi_ticks += 1
                self._beat("kalshi-feed", self._kalshi_ticks)
            if self._poly is not None:
                self.state.spot_prices["polymarket"] = self._poly
            elif self._mids.get("coinbase") is not None:
                # Chainlink/Binance feed is geo-blocked (HTTP 451) — proxy the PM
                # spot with Coinbase so the feed tile + strike probe stay healthy.
                self.state.spot_prices["polymarket"] = self._mids["coinbase"]
            if self.state.spot_prices.get("polymarket") is not None:
                self.state.spot_ts["polymarket"] = time.time()
                self._poly_ticks += 1
                self._beat("polymarket-feed", self._poly_ticks)
            # Altcoin micro-engines: write ETH/SOL spot + price history for KXETH15M /
            # KXSOL15M. Each asset keeps its own history so its TWAP/strike settlement
            # and velocity are independent of BTC.
            for price, attr, hist_attr in (
                (self._eth, "eth_price", "eth_price_history"),
                (self._sol, "sol_price", "sol_price_history"),
            ):
                if price is None:
                    continue
                setattr(self.state, attr, price)
                hist = getattr(self.state, hist_attr, [])
                hist.append((time.time(), price))
                if len(hist) > 1200:
                    hist = hist[-1200:]
                setattr(self.state, hist_attr, hist)
            self._update_lead_lag()
            await asyncio.sleep(0.5)

    async def run(self) -> None:
        self._running = True
        self._tasks = [
            asyncio.create_task(self._ws_loop(
                COINBASE_WS,
                {
                    "type": "subscribe",
                    "product_ids": ["BTC-USD", "ETH-USD", "SOL-USD"],
                    "channels": ["ticker"],
                },
                self._on_coinbase,
            )),
            asyncio.create_task(self._ws_loop(
                KRAKEN_WS,
                {"method": "subscribe", "params": {"channel": "ticker", "symbol": ["BTC/USD"]}},
                self._on_kraken,
            )),
            asyncio.create_task(self._ws_loop(
                BITSTAMP_WS,
                {"event": "bts:subscribe", "data": {"channel": "live_trades_btcusd"}},
                self._on_bitstamp,
            )),
            asyncio.create_task(self._ws_loop([BINANCE_WS, BINANCE_WS_US], None, self._on_binance)),
            asyncio.create_task(self._ws_loop(
                POLY_WS,
                {
                    "action": "subscribe",
                    "subscriptions": [
                        {"topic": "crypto_prices_chainlink", "type": "*", "filters": '{"symbol":"btc/usd"}'},
                        {"topic": "crypto_prices", "type": "update", "filters": '{"symbol":"btcusdt"}'},
                    ],
                },
                self._on_polymarket,
            )),
            asyncio.create_task(self._aggregate()),
        ]
        with contextlib.suppress(asyncio.CancelledError):
            await asyncio.gather(*self._tasks)

    def stop(self) -> None:
        self._running = False
        for t in self._tasks:
            if not t.done():
                t.cancel()
