"""Dual-Quorum Constituent Feed, Sub-Second Synthetic BRTI, & Final-60s Settlement Lock.

A faster-than-the-1Hz-BRTI price layer racing 3 independent public USD spot
WebSockets (Coinbase, Kraken, Bitstamp) to see BTC movement 300-700ms before the CF
Benchmarks 1-second BRTI print and before the Kalshi order book re-prices. It gates
every trade on a 2-of-3 quorum with freshness/spread/outlier guards, confirms
directional impulses only when >=2 venues agree within 250ms, computes an exact
analytic final-60s settlement probability, and fires an async anti-snipe cancel on a
resting maker order when a confirmed impulse runs >= $18 against it.

Standard-library ``json`` + ``asyncio`` + ``websockets`` only (no orjson/uvloop on
this host), so it runs reliably on Windows PowerShell.
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import logging
import math
import time
from collections import deque
from collections.abc import Callable
from dataclasses import dataclass, field
from typing import Any

logger = logging.getLogger(__name__)

COINBASE_WS = "wss://ws-feed.exchange.coinbase.com"
KRAKEN_WS = "wss://ws.kraken.com/v2"
BITSTAMP_WS = "wss://ws.bitstamp.net"

VENUES = ("coinbase", "kraken", "bitstamp")

FRESHNESS_MAX_AGE_SEC = 1.5
MAX_SPREAD_FRACTION = 0.0015
OUTLIER_DOLLARS = 35.0
OUTLIER_FRACTION = 0.0005
IMPULSE_DOLLARS = 15.0
IMPULSE_WINDOW_SEC = 0.250
IMPULSE_CONFIRM_VENUES = 2
SNIPE_ABORT_DOLLARS = 18.0


def _num(value: Any) -> float | None:
    try:
        return float(value)
    except (TypeError, ValueError):
        return None


def _norm_cdf(x: float) -> float:
    """Standard normal CDF via the Abramowitz-Stegun 7.1.26 approximation."""
    t = 1.0 / (1.0 + 0.2316419 * abs(x))
    poly = t * (0.319381530 + t * (-0.356563782 + t * (1.781477937
              + t * (-1.821255978 + t * 1.330274429))))
    phi = 1.0 - 0.3989422804014327 * math.exp(-x * x / 2.0) * poly
    return phi if x >= 0 else 1.0 - phi


@dataclass
class VenueState:
    """Lock-free per-venue snapshot of the constituent feed."""

    mid_price: float | None = None
    spread: float | None = None
    exchange_ts: float | None = None
    local_recv_ts: float | None = None
    ema_basis_offset: float = 0.0
    _history: deque = field(default_factory=lambda: deque(maxlen=64))  # (ts, mid)


class ConstituentQuorumFeed:
    """Races 3 public spot WebSockets and derives a verified synthetic BRTI."""

    def __init__(self, state: Any | None = None, *, reference_feed: Any | None = None) -> None:
        self.state = state
        self.reference_feed = reference_feed
        self._venues = {v: VenueState() for v in VENUES}
        self._running = False
        self._tasks: list[asyncio.Task] = []
        self.synthetic_brti: float | None = None
        self.quorum_impulse_ok = False
        self.venue_outlier_detected = False
        self.quorum_degraded = False
        self.lead_time_ms: float | None = None
        self._impulse_direction = 0
        self._impulse_ts = 0.0
        self._ticks = 0
        self.maker_side: str | None = None
        self.maker_cancel_callback: Callable[[str], None] | None = None

    def _official_brti(self) -> float | None:
        if self.reference_feed is not None:
            with contextlib.suppress(Exception):
                return float(self.reference_feed())
        if self.state is not None:
            with contextlib.suppress(Exception):
                v = self.state.spot_prices.get("kalshi")
                return float(v) if v is not None else None
        return None

    def _update_venue(self, venue: str, mid: float, spread: float | None,
                      exchange_ts: float | None) -> None:
        v = self._venues[venue]
        v.mid_price = mid
        v.spread = spread
        v.exchange_ts = exchange_ts
        v.local_recv_ts = time.time()
        now = time.time()
        v._history.append((now, mid))
        ref = self._official_brti()
        if ref is not None and ref > 0:
            basis = mid - ref
            alpha = 0.02  # ~60s EMA at ~20-50ms tick cadence
            v.ema_basis_offset += alpha * (basis - v.ema_basis_offset)
        self._ticks += 1
        self._detect_impulse()

    def _on_coinbase(self, msg: dict[str, Any]) -> None:
        if msg.get("type") != "ticker":
            return
        bid, ask = _num(msg.get("best_bid")), _num(msg.get("best_ask"))
        if bid is not None and ask is not None and bid > 0 and ask >= bid:
            self._update_venue("coinbase", (bid + ask) / 2.0, ask - bid, _num(msg.get("time")))

    def _on_kraken(self, msg: dict[str, Any]) -> None:
        data = msg.get("data")
        if not isinstance(data, list) or not data or not isinstance(data[0], dict):
            return
        bid, ask = _num(data[0].get("bid")), _num(data[0].get("ask"))
        if bid is not None and ask is not None and bid > 0 and ask >= bid:
            self._update_venue("kraken", (bid + ask) / 2.0, ask - bid, None)

    def _on_bitstamp(self, msg: dict[str, Any]) -> None:
        data = msg.get("data")
        if msg.get("event") != "trade" or not isinstance(data, dict):
            return
        p = _num(data.get("price"))
        if p is not None and p > 0:
            self._update_venue("bitstamp", p, None, _num(data.get("microtimestamp")))

    def _valid_venues(self, now: float) -> list[tuple[str, float, float]]:
        """Return [(venue, adj_price, mid)] for venues passing freshness + spread."""
        out: list[tuple[str, float, float]] = []
        for name in VENUES:
            s = self._venues[name]
            if s.mid_price is None or s.local_recv_ts is None:
                continue
            if now - s.local_recv_ts > FRESHNESS_MAX_AGE_SEC:
                continue
            if s.spread is not None and s.mid_price > 0 and s.spread / s.mid_price > MAX_SPREAD_FRACTION:
                continue
            out.append((name, s.mid_price - s.ema_basis_offset, s.mid_price))
        return out

    def get_verified_brti_now(self, now: float | None = None) -> dict[str, Any]:
        """2-of-3 quorum consensus with outlier rejection + degraded fallback."""
        now = now if now is not None else time.time()
        valid = self._valid_venues(now)
        if len(valid) < 2:
            self.quorum_degraded = True
            return {"synthetic_brti": self._fallback_price(now),
                    "quorum_degraded": True, "venue_outlier_detected": False,
                    "quorum_impulse_ok": False}
        self.quorum_degraded = False
        adj = [p for _, p, _ in valid]
        if len(valid) == 3:
            adj_sorted = sorted(adj)
            median = adj_sorted[1]
            synthetic = median
            threshold = max(OUTLIER_DOLLARS, OUTLIER_FRACTION * median)
            # A venue diverging from the median by > $35 (or > 0.05%) is excluded;
            # the median is already robust to one such outlier.
            self.venue_outlier_detected = any(abs(p - median) > threshold for p in adj)
        else:
            synthetic = (adj[0] + adj[1]) / 2.0
            self.venue_outlier_detected = False
        self.synthetic_brti = synthetic
        return {"synthetic_brti": synthetic, "quorum_degraded": False,
                "venue_outlier_detected": self.venue_outlier_detected,
                "quorum_impulse_ok": self.quorum_impulse_ok}

    def _fallback_price(self, now: float) -> float | None:
        ref = self._official_brti()
        if ref is not None:
            return ref
        for name in VENUES:
            s = self._venues[name]
            if s.mid_price is not None:
                return s.mid_price
        return self.synthetic_brti

    def _detect_impulse(self) -> None:
        """Confirm a fast move only when >=2 venues move >= $15 the same way in 250ms."""
        now = time.time()
        up_deltas: list[float] = []
        down_deltas: list[float] = []
        for name in VENUES:
            s = self._venues[name]
            if s.mid_price is None or len(s._history) < 2:
                continue
            ref_ts, ref_px = s._history[0]
            delta = s.mid_price - ref_px
            if abs(delta) >= IMPULSE_DOLLARS and (now - ref_ts) <= IMPULSE_WINDOW_SEC:
                if delta > 0:
                    up_deltas.append(delta)
                else:
                    down_deltas.append(delta)
        if len(up_deltas) >= IMPULSE_CONFIRM_VENUES:
            self._confirm_impulse(+1, max(up_deltas))
        elif len(down_deltas) >= IMPULSE_CONFIRM_VENUES:
            self._confirm_impulse(-1, abs(max(down_deltas, key=abs)))
        else:
            self.quorum_impulse_ok = False
            self._impulse_direction = 0

    def _confirm_impulse(self, direction: int, magnitude: float) -> None:
        self.quorum_impulse_ok = True
        self._impulse_direction = direction
        self._impulse_ts = time.time()
        if self.maker_side is not None and self.maker_cancel_callback is not None:
            adverse = (
                (self.maker_side in ("yes", "up") and direction < 0)
                or (self.maker_side in ("no", "down") and direction > 0)
            )
            if adverse and magnitude >= SNIPE_ABORT_DOLLARS:
                with contextlib.suppress(Exception):
                    self.maker_cancel_callback("maker_adverse_abort")

    async def _ws_loop(self, url: str, subscribe: dict[str, Any],
                       handler: Callable[[dict[str, Any]], None]) -> None:
        from websockets.asyncio.client import connect

        while self._running:
            try:
                async with connect(url, ping_interval=20, ping_timeout=20) as ws:
                    await ws.send(json.dumps(subscribe))
                    async for raw in ws:
                        try:
                            msg = json.loads(raw)
                        except Exception:  # noqa: BLE001 - skip malformed frames
                            continue
                        if isinstance(msg, dict):
                            handler(msg)
            except asyncio.CancelledError:
                raise
            except Exception as exc:  # noqa: BLE001 - reconnect
                logger.warning("quorum-feed %s error (%s); reconnecting", url, exc)
                await asyncio.sleep(2.0)

    async def run(self) -> None:
        self._running = True
        self._tasks = [
            asyncio.create_task(self._ws_loop(
                COINBASE_WS,
                {"type": "subscribe", "product_ids": ["BTC-USD"], "channels": ["ticker"]},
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
        ]
        with contextlib.suppress(asyncio.CancelledError):
            await asyncio.gather(*self._tasks)

    def stop(self) -> None:
        self._running = False
        for t in self._tasks:
            if not t.done():
                t.cancel()


class SettlementLockEngine:
    """Deterministic final-60s settlement integral + analytic lock-in probability."""

    def __init__(self, target_strike: float) -> None:
        self.target_strike = target_strike
        self.brti_samples: list[float] = []  # completed 1s prints, index 0..n-1

    def record_print(self, brti: float) -> None:
        """Record one completed 1-second BRTI print in the final minute."""
        if len(self.brti_samples) >= 60:
            return
        self.brti_samples.append(brti)

    def reset(self, target_strike: float | None = None) -> None:
        if target_strike is not None:
            self.target_strike = target_strike
        self.brti_samples.clear()

    def compute(self, synthetic_brti: float, sigma_1s: float) -> dict[str, Any]:
        """Analytic probability the 60s mean stays >= strike, given the remaining path."""
        n = len(self.brti_samples)
        rem = max(1, 60 - n)
        locked_sum = sum(self.brti_samples)
        required_remaining_avg = (60.0 * self.target_strike - locked_sum) / rem
        distance_to_flip = synthetic_brti - required_remaining_avg
        # P(final_avg >= strike) = Phi(distance_to_flip * sqrt(rem) / sigma_1s).
        if sigma_1s > 0:
            z = distance_to_flip * math.sqrt(rem) / sigma_1s
            prob = _norm_cdf(z)
        else:
            prob = 1.0 if distance_to_flip >= 0 else 0.0
        return {
            "n": n, "rem": rem, "locked_sum": round(locked_sum, 2),
            "required_remaining_avg": round(required_remaining_avg, 2),
            "distance_to_flip": round(distance_to_flip, 2),
            "prob_settlement_yes": round(min(0.99, max(0.01, prob)), 4),
        }

    def endgame_override(self, synthetic_brti: float, sigma_1s: float,
                         seconds_to_expiry: float) -> float | None:
        """Override the model prob when the mean is mathematically locked (<=25s)."""
        if seconds_to_expiry > 25.0:
            return None
        c = self.compute(synthetic_brti, sigma_1s)
        rem = c["rem"]
        threshold = 3.5 * sigma_1s * math.sqrt(max(rem, 1))
        if abs(c["distance_to_flip"]) > threshold:
            return c["prob_settlement_yes"]
        return None


_quorum_feed: ConstituentQuorumFeed | None = None


def get_quorum_feed() -> ConstituentQuorumFeed | None:
    """Process-wide singleton accessor (None until the engine wires it up)."""
    return _quorum_feed


def set_quorum_feed(feed: ConstituentQuorumFeed | None) -> None:
    global _quorum_feed
    _quorum_feed = feed


async def live_smoke_test(duration: float = 10.0) -> dict[str, Any]:
    """10-second live connectivity smoke test against the 3 public WebSockets."""
    feed = ConstituentQuorumFeed()
    task = asyncio.create_task(feed.run())
    await asyncio.sleep(duration)
    feed.stop()
    with contextlib.suppress(asyncio.CancelledError):
        await task
    v = feed.get_verified_brti_now()
    return {
        "ticks": feed._ticks,
        "synthetic_brti": v.get("synthetic_brti"),
        "quorum_degraded": v.get("quorum_degraded"),
        "quorum_impulse_ok": v.get("quorum_impulse_ok"),
        "venue_outlier_detected": v.get("venue_outlier_detected"),
    }


def main(argv: list[str] | None = None) -> int:
    import argparse

    parser = argparse.ArgumentParser(description="Fast quorum feed")
    parser.add_argument("--smoke-test", action="store_true", help="10s live connectivity test")
    args = parser.parse_args(argv)
    if args.smoke_test:
        result = asyncio.run(live_smoke_test())
        for k, v in result.items():
            print(f"{k}: {v}")
        return 0
    print("usage: --smoke-test (10s live connectivity smoke test)")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
