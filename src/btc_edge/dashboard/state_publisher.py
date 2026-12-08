"""Async state publisher — mirrors Black Pearl engine state to a remote relay.

A single background task serializes the shared ``EngineState`` into a compact
"glance" payload (live BTC price, strike/line-to-beat, seconds remaining in the
15m window, Engine P(up), recent candles + a forecast cone, signal strength, key
levels and feed health) and POSTs it to ``PEARL_REMOTE_PUSH_URL`` every second.

The push is deliberately fire-and-forget and non-blocking: it runs under a 1.5s
timeout on its own task and a network hiccup is logged + silently dropped, so a
slow relay can NEVER block or delay local Kalshi/Polymarket trade execution.
"""

from __future__ import annotations

import asyncio
import logging
import math
import os
import time
from typing import Any

import httpx

logger = logging.getLogger(__name__)

DEFAULT_PUSH_INTERVAL_SEC = 1.0
DEFAULT_PUSH_TIMEOUT_SEC = 1.5
STALE_AFTER_SEC = 3.0


def push_config() -> tuple[str, str]:
    """Return ``(url, secret)`` resolved from env (both blank -> publisher disabled)."""
    return os.getenv("PEARL_REMOTE_PUSH_URL", "").strip(), os.getenv("PEARL_PUSH_SECRET", "").strip()


def _realized_vol_annualized(closes: list[float]) -> float | None:
    if len(closes) < 3:
        return None
    rets = [math.log(closes[i] / closes[i - 1]) for i in range(1, len(closes))]
    if len(rets) < 2:
        return None
    mean = sum(rets) / len(rets)
    var = sum((r - mean) ** 2 for r in rets) / (len(rets) - 1)
    return math.sqrt(var * 525600.0)


def _forecast_fan(candles, p_up, now, window_end):
    if not candles:
        return None
    closes = [c["p"] for c in candles]
    last = closes[-1]
    rv = _realized_vol_annualized(closes)
    if rv is None:
        return None
    horizon = max(60.0, window_end - now)
    sigma_t = rv * math.sqrt(horizon / 31536000.0)
    drift = (p_up - 0.5) * 2.0 * sigma_t if p_up is not None else 0.0
    mid = last * (1.0 + drift)
    band = last * sigma_t
    return {
        # NOTE: this is the *forecast origin* (the latest close at render time), NOT
        # the window strike. It is deliberately named ``origin_price`` so it can
        # never be mistaken for the strike anchor — that lives in ``strike_anchor``.
        "anchor_kind": "forecast_origin",
        "origin_ts": int(now), "origin_price": round(last, 2),
        # Deprecated aliases retained for older clients; always == origin_*.
        "anchor_time": int(now), "anchor_price": round(last, 2),
        "horizon_seconds": int(horizon), "mid": round(mid, 2),
        "upper_1s": round(mid + band, 2), "lower_1s": round(mid - band, 2),
        "upper_2s": round(mid + 2 * band, 2), "lower_2s": round(mid - 2 * band, 2),
        "model_prob_up": p_up,
    }


def _key_levels(candles, price):
    if not candles:
        return {"support": None, "resistance": None, "pivot": None, "last": None}
    prices = [c["p"] for c in candles]
    support = min(prices)
    resistance = max(prices)
    return {
        "support": round(support, 2), "resistance": round(resistance, 2),
        "pivot": round((support + resistance) / 2.0, 2),
        "last": round(price, 2) if price is not None else None,
    }



def build_payload(state: Any) -> dict[str, Any]:
    """Serialize the compact glance payload from the shared ``EngineState``."""
    now = time.time()
    kalshi = getattr(state, "kalshi_market", None) or {}

    # Strike: prefer Kalshi's own window-open BRTI reference (``floor_strike``,
    # how the series actually settles), else the engine's LOCKED, t0-exact anchor
    # (``open_strike_anchor``), else the legacy ``open_strike`` value. The anchor is
    # locked per window, so this value can no longer drift on a late tick, a
    # reconnect or a restart.
    anchor_raw = getattr(state, "open_strike_anchor", None)
    anchor = anchor_raw if isinstance(anchor_raw, dict) else None
    floor = kalshi.get("floor_strike")
    anchor_price = (anchor or {}).get("anchor_price")
    anchor_usable = bool((anchor or {}).get("usable")) and anchor_price is not None
    strike = floor or (anchor_price if anchor_usable else None)
    if strike is None:
        strike = getattr(state, "open_strike", None)
    if strike is None:
        strike = kalshi.get("strike")

    # Authoritative 15m window: prefer Kalshi's own ``[open_time, close_time)`` so
    # the countdown/strike lock to the ACTIVE contract rather than a local-clock
    # guess. Fall back to the UTC :00/:15 boundary ONLY when the contract metadata
    # is missing. ``window_status`` is ``pending`` whenever the window is not open
    # or the strike is absent — the relay/radar must never treat a pending/handed-
    # over window as the live strike.
    open_ts = kalshi.get("open_time")
    close_ts = kalshi.get("close_time")
    try:
        window_start = float(open_ts) if open_ts else float(int(now) // 900 * 900)
    except (TypeError, ValueError):
        window_start = float(int(now) // 900 * 900)
    try:
        window_end = float(close_ts) if close_ts else (window_start + 900.0)
    except (TypeError, ValueError):
        window_end = window_start + 900.0
    if window_end <= window_start:
        window_end = window_start + 900.0
    seconds_remaining = max(0.0, window_end - now)
    in_window = bool(open_ts and close_ts and window_start <= now < window_end)
    strike_ok = strike is not None and float(strike) > 0
    window_status = "active" if (in_window and strike_ok) else "pending"
    market_ticker = kalshi.get("ticker")
    if floor:
        strike_source = "kalshi_floor"
    elif anchor_usable:
        strike_source = "engine_anchor"        # locked, t0-exact (new)
    elif strike_ok:
        strike_source = "engine_twap"          # legacy: no locked anchor available
    else:
        strike_source = "none"

    model_prob = getattr(state, "model_prob", None) or {}
    p_up = model_prob.get("kalshi") if isinstance(model_prob, dict) else None
    if p_up is None:
        p_up = getattr(state, "deepseek_prob", None)

    history = getattr(state, "price_history", None) or []
    candles = [{"t": float(ts), "p": float(p)} for ts, p in history[-120:]]

    swarm = getattr(state, "swarm", None) or {}
    k_swarm = swarm.get("kalshi", {}) if isinstance(swarm, dict) else {}

    btc_price = getattr(state, "btc_price", None)
    feed_updated_at = float(getattr(state, "feed_updated_at", 0.0) or 0.0)

    return {
        "ts": now,
        "btc_price": btc_price,
        "strike": strike,
        "strike_source": strike_source,
        # Full provenance (window_id / anchor_ts / source / resolution_mode / locked)
        # so the chart can prove which window's open it is drawing.
        "strike_anchor": anchor,
        "floor_strike": kalshi.get("floor_strike"),
        "market_ticker": market_ticker,
        "window_start": window_start,
        "window_end": window_end,
        "close_time_ms": int(window_end * 1000),
        "window_status": window_status,
        "seconds_remaining": round(seconds_remaining, 1),
        "p_up": p_up,
        "candles": candles,
        "forecast_fan": _forecast_fan(candles, p_up, now, window_end),
        "signal": {
            "verdict": k_swarm.get("verdict") or ("UP" if (p_up or 0.5) >= 0.5 else "DOWN"),
            "quorum": k_swarm.get("quorum"),
            "net_edge": k_swarm.get("net_edge"),
            "dispersion": k_swarm.get("dispersion"),
            "regime": getattr(state, "regime", "UNKNOWN"),
            "confidence": getattr(state, "news_sentiment", 0.0),
        },
        "key_levels": _key_levels(candles, btc_price),
        "feed_updated_at": feed_updated_at,
        "feed_healthy": (now - feed_updated_at) < STALE_AFTER_SEC if feed_updated_at else False,
        "mode": getattr(state, "mode", "live"),
    }


def _engine_state() -> Any:
    from btc_edge.web.app import engine_state

    return engine_state


async def build_full_payload(state: Any) -> dict[str, Any]:
    """Serialize the FULL data the dashboard endpoints need so the cloud relay can
    serve the complete Black Pearl dashboard without touching the local engine.

    Returns ``{glance, snapshot, candles, summary, signal, personalities}``. The
    market-data fetches are TTL-cached single-flight calls that never block trade
    execution (the publisher awaits them on its own task).
    """
    glance = build_payload(state)
    now = time.time()
    window_end = (int(now) // 900 + 1) * 900

    candles = []
    cd: dict[str, Any] = {"ema9": [], "ema21": [], "realized_vol_60m": None}
    try:
        from btc_edge.web import market_data

        cd = await market_data.get_candles(60, 120)
        candles = cd.get("candles") or []
    except Exception:  # noqa: BLE001 - market data is advisory
        pass
    fan = glance.get("forecast_fan")
    if candles and fan is None:
        fan = _forecast_fan(
            [{"t": c.get("t"), "p": c.get("c")} for c in candles],
            glance.get("p_up"), now, window_end,
        )

    summary: dict[str, Any] = {}
    try:
        from btc_edge.web import market_data as _md

        stats = await _md.get_24h_stats()
        fng = await _md.get_fear_greed()
        last = stats.get("last")
        open_ = stats.get("open")
        change = ((last - open_) / open_ * 100.0) if (last is not None and open_) else None
        vol_btc = stats.get("volume")
        summary = {
            "spot": last,
            "high_24h": stats.get("high"),
            "low_24h": stats.get("low"),
            "volume_24h_btc": vol_btc,
            "volume_24h_usd": (vol_btc * last) if (vol_btc is not None and last is not None) else None,
            "change_24h_pct": change,
            "sentiment_value": fng.get("value"),
            "sentiment_label": fng.get("label"),
        }
    except Exception:  # noqa: BLE001
        pass

    signal: dict[str, Any] = {}
    try:
        from btc_edge.web.app import _telemetry_signal

        signal = _telemetry_signal(state, "kalshi", getattr(state, "btc_price", None))
    except Exception:  # noqa: BLE001
        pass

    personalities: dict[str, Any] = {"personalities": [], "scorecard": {}}
    try:
        from btc_edge.kings_picks.shark_personalities import PERSONALITIES
        from btc_edge.kings_picks.wallet_store import get_wallet_config_store

        members: dict[str, int] = {}
        for c in get_wallet_config_store().list_all():
            if bool(getattr(c, "shark_bot_enabled", False)):
                p = str(getattr(c, "shark_personality", "deckhand") or "deckhand")
                members[p] = members.get(p, 0) + 1
        cards = []
        for p in PERSONALITIES.values():
            cards.append({
                "key": p.key, "emoji": p.emoji, "name": p.name, "description": p.description,
                "min_net_edge": p.min_net_edge, "min_contract_price": p.min_contract_price,
                "kelly_fraction": p.kelly_fraction, "max_bankroll_pct": p.max_bankroll_pct,
                "max_positions_per_window": p.max_positions_per_window,
                "cooldown_seconds": p.cooldown_seconds,
                "active_members": members.get(p.key, 0),
            })
        personalities = {"personalities": cards, "scorecard": {}}
    except Exception:  # noqa: BLE001
        pass

    try:
        snapshot = state.snapshot()
    except Exception:  # noqa: BLE001
        snapshot = {}

    return {
        "glance": glance,
        "snapshot": snapshot,
        "candles": {
            "granularity": 60,
            "candles": candles,
            "ema9": cd.get("ema9", []),
            "ema21": cd.get("ema21", []),
            "realized_vol_60m": cd.get("realized_vol_60m"),
            "forecast_fan": fan,
        },
        "summary": summary,
        "signal": signal,
        "personalities": personalities,
    }


async def publish_once(url: str, secret: str) -> bool:
    """Serialize the current state and POST it to ``url`` (returns success)."""
    payload = await build_full_payload(_engine_state())
    headers = {"Content-Type": "application/json", "X-Pearl-Secret": secret}
    try:
        async with httpx.AsyncClient(timeout=DEFAULT_PUSH_TIMEOUT_SEC) as client:
            resp = await client.post(url, json=payload, headers=headers)
            resp.raise_for_status()
            return True
    except Exception as exc:  # noqa: BLE001 - silent drop on any network hiccup
        logger.debug("state publish dropped (%s): %s", url, exc)
        return False


async def _publish_loop(url: str, secret: str, interval: float) -> None:
    consecutive_failures = 0
    while True:
        try:
            ok = await publish_once(url, secret)
        except Exception as exc:  # noqa: BLE001 - the loop must never die
            ok = False
            logger.warning("state publish loop error: %s", exc)
        if ok:
            consecutive_failures = 0
        else:
            consecutive_failures += 1
            # A silently-broken relay feed (wrong PEARL_PUSH_SECRET / network / DNS)
            # used to fail at DEBUG only, so the dashboard went stale with no trace.
            # Surface it loudly once it is clearly not a one-off blip.
            if consecutive_failures in (5, 15) or consecutive_failures % 60 == 0:
                logger.warning(
                    "state publisher: %d consecutive pushes to %s failed "
                    "(check PEARL_PUSH_SECRET / network)",
                    consecutive_failures, url,
                )
        await asyncio.sleep(interval)


#: The single live publisher task. A second ``start_publisher`` call (e.g. from a
#: duplicated engine boot) must NOT spawn a competing loop — two loops would
#: double-publish to ``/api/push`` and jitter the relay's freshness/window clock.
_PUBLISHER_TASK: asyncio.Task | None = None


def start_publisher(url=None, secret=None, *, interval=DEFAULT_PUSH_INTERVAL_SEC, loop=None):
    """Spawn the background publisher task (non-blocking). Returns None if disabled.

    Idempotent: if a publisher is already live this returns the existing task
    instead of starting a duplicate loop.

    The engine drives its own ``asyncio`` loop via ``new_event_loop()`` /
    ``set_event_loop()`` rather than ``asyncio.run()``, so ``get_running_loop()``
    raises here. Pass ``loop`` explicitly (or fall back to ``get_event_loop()``).
    """
    global _PUBLISHER_TASK
    if _PUBLISHER_TASK is not None and not _PUBLISHER_TASK.done():
        logger.warning("state publisher already running; ignoring duplicate start_publisher()")
        return _PUBLISHER_TASK
    resolved_url = (url or "").strip() or os.getenv("PEARL_REMOTE_PUSH_URL", "").strip()
    resolved_secret = (secret or "").strip() or os.getenv("PEARL_PUSH_SECRET", "").strip()
    if not resolved_url:
        logger.info("state publisher disabled (PEARL_REMOTE_PUSH_URL unset)")
        return None
    if loop is None:
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            try:
                loop = asyncio.get_event_loop()
            except RuntimeError:
                logger.warning("state publisher: no event loop available")
                return None
    logger.info("state publisher started -> %s", resolved_url)
    _PUBLISHER_TASK = loop.create_task(_publish_loop(resolved_url, resolved_secret, interval))
    return _PUBLISHER_TASK


__all__ = ["build_full_payload", "build_payload", "publish_once", "push_config", "start_publisher"]
