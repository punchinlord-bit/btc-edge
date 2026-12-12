"""Sub-second spot freshness anchor for the Whale Shark runner.

Root cause of the post-burn-in "runner alive but starved" finding: the runner's
anchor was ``EngineState.feed_updated_at``, which the dashboard ``LiveFeed``
stamps with the START time of a REST refresh cycle (BTC price + Polymarket +
three Kalshi books). One slow cycle pushes its age past the lane's 3000 ms
``max_spot_staleness_ms`` kill-switch, so every tick halted on ``stale_feed_halt``
(no fresh coinbase tick row after 2026-12-12 00:45:58).

This anchor reads the freshest of the engine's real-time sources instead:

1. the ``ConstituentQuorumFeed`` venues (Coinbase / Kraken / Bitstamp WebSockets,
   stamped on every message);
2. ``state.spot_ts`` written by the ``DualSpotFeed`` WebSockets;
3. ``state.feed_updated_at`` (the old REST anchor) as the last resort.

It never invents freshness: no source -> ``age_ms() is None`` (the lane abstains).
"""

from __future__ import annotations

import time
from typing import Any, Callable

from btc_edge.connectors.kraken_ws import KrakenTick


class QuorumSpotAnchor:
    """Duck-types the Kraken buffer surface the lane's live feeds read."""

    def __init__(self, state: Any, quorum_feed_fn: Callable[[], Any] | None = None) -> None:
        self._state = state
        self._quorum_feed_fn = quorum_feed_fn or _default_quorum_feed

    def _sources(self) -> list[tuple[float, float | None]]:
        """``[(timestamp, price)]`` for every real-time source that has data."""
        out: list[tuple[float, float | None]] = []
        feed = None
        try:
            feed = self._quorum_feed_fn()
        except Exception:  # noqa: BLE001 - a missing feed is just "no source"
            feed = None
        venues = getattr(feed, "_venues", None) or {}
        for v in venues.values():
            ts = getattr(v, "local_recv_ts", None)
            px = getattr(v, "mid_price", None)
            if ts and px:
                out.append((float(ts), float(px)))
        spot_ts = getattr(self._state, "spot_ts", None) or {}
        spot_px = getattr(self._state, "spot_prices", None) or {}
        for venue, ts in spot_ts.items():
            if ts:
                px = spot_px.get(venue) if isinstance(spot_px, dict) else None
                out.append((float(ts), float(px) if px else None))
        rest_ts = float(getattr(self._state, "feed_updated_at", 0.0) or 0.0)
        if rest_ts > 0:
            out.append((rest_ts, getattr(self._state, "btc_price", None)))
        return out

    def _freshest_ts(self) -> float | None:
        src = self._sources()
        return max(ts for ts, _ in src) if src else None

    def age_ms(self, now: float | None = None) -> float | None:
        ts = self._freshest_ts()
        if ts is None:
            return None
        now = time.time() if now is None else now
        return max(0.0, (now - ts) * 1000.0)

    def last_price(self) -> float | None:
        # The quorum's synthetic BRTI when available, else the shared state price.
        try:
            feed = self._quorum_feed_fn()
            px = getattr(feed, "synthetic_brti", None)
            if px:
                return float(px)
        except Exception:  # noqa: BLE001
            pass
        return getattr(self._state, "btc_price", None)

    @property
    def last(self) -> KrakenTick | None:
        px = self.last_price()
        ts = self._freshest_ts()
        if px is None or ts is None:
            return None
        return KrakenTick(ts=ts, price=float(px))


def _default_quorum_feed() -> Any:
    from btc_edge.fast_quorum_feed import get_quorum_feed

    return get_quorum_feed()


__all__ = ["QuorumSpotAnchor"]
