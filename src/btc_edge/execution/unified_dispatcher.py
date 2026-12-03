"""Unified multi-lane Telegram status dispatcher.

Combines every active asset lane — the 15-minute BTC feed, the hourly BTC/ETH
markets (``KXBTCD``/``KXETHD``), and the SOL/XRP Phantom/DEX learning lanes — into a
single consolidated status message instead of firing one Telegram API call per tick.

Design guarantees:

* **Windowed batching** — signals and settled outcomes accumulate in an
  ``asyncio.Queue``-backed buffer and are flushed as ONE message every
  ``flush_interval`` seconds (30-60s), never per tick.
* **Consolidated layout** — an "Active Lanes Summary" block (price / model prob /
  spread / strike / DEX sizing) plus a "Settled Outcomes" ledger block at the bottom.
* **Dynamic action buttons** — inline BUY YES/NO buttons are attached per lane with
  callback data carrying the exact lane tag + contract ticker / DEX pair + side.
* **Non-blocking timeouts** — every external poll runs under a hard 4.0s
  ``asyncio.wait_for`` timeout; a dropped RPC / REST endpoint can never freeze the
  scanner loop or silence Telegram updates (the failure is logged and skipped).
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
import time
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from typing import Any, TypeVar

from btc_edge.execution.gating import AntiSpamLatch, asset_tag, win_banner
from btc_edge.lanes.lane_registry import build_order_callback, sizing_bounds, spec_for

logger = logging.getLogger(__name__)

DEFAULT_FLUSH_INTERVAL = 45.0
DEFAULT_TIMEOUT = 4.0

T = TypeVar("T")
SendFn = Callable[[str, dict | None], Awaitable[Any]]
PollFn = Callable[[], Awaitable["LaneStatus"]]


@dataclass(slots=True)
class LaneStatus:
    """A single lane's standardized snapshot for the consolidated summary."""

    lane: str  # "[BTC-15M]" | "[BTC-1H]" | "[ETH-1H]" | "[SOL-DEX]" | "[XRP-DEX]"
    asset: str  # BTC | ETH | SOL | XRP
    price: float | None = None
    model_prob: float | None = None
    bid: float | None = None
    ask: float | None = None
    spread: float | None = None
    strike: float | None = None
    ticker: str | None = None
    rpc_status: str = "unknown"  # "ok" | "error" | "unknown"
    error: str = ""
    edge: float = 0.0
    ofi: float = 0.0
    mode: str = "live"  # "live" | "shadow"
    skip_reason: str = ""

    @property
    def sizing(self) -> str:
        lo, hi = sizing_bounds(self.lane)
        return "standard" if hi == float("inf") else f"${lo:.2f}-${hi:.2f}"


@dataclass(slots=True)
class SettledOutcome:
    """A recently settled win/loss, grouped into the bottom ledger block."""

    lane: str
    asset: str
    result: str  # "WIN" | "LOSS"
    pnl: float
    roi_pct: float = 0.0
    ts: float = field(default_factory=time.time)


async def with_timeout(awaitable: Awaitable[T], timeout: float = DEFAULT_TIMEOUT) -> T | None:
    """Await ``awaitable`` under a hard timeout; log + return None on any failure.

    This is the single non-blocking wrapper every external REST/WebSocket poll
    (DEX liquidity, Kalshi hourly endpoints) goes through so a dropped RPC can
    never freeze the scanner loop.
    """
    try:
        return await asyncio.wait_for(awaitable, timeout=timeout)
    except TimeoutError:
        logger.warning("lane poll timed out after %.1fs", timeout)
        return None
    except Exception as exc:  # noqa: BLE001 - log and skip, never halt the loop
        logger.warning("lane poll failed: %s", exc)
        return None


def _lane_line(s: LaneStatus) -> str:
    """One Active-Lanes-Summary line for a lane (asset stands out via emoji)."""
    tag = asset_tag(s.asset)
    if s.skip_reason:
        return f"⏸️ {tag}: SKIPPED ({s.skip_reason})"
    parts = [f"{tag} {s.lane}"]
    if s.price is not None:
        parts.append(f"${s.price:,.2f}")
    if s.model_prob is not None:
        parts.append(f"model {s.model_prob:.2f}")
    if s.bid is not None and s.ask is not None:
        parts.append(f"{s.bid:.2f}/{s.ask:.2f}")
    elif s.spread is not None:
        parts.append(f"spread {s.spread:.0f}c")
    if s.strike is not None:
        parts.append(f"strike {s.strike:,.0f}")
    if s.ticker:
        parts.append(s.ticker)
    if spec_for(s.lane).venue == "dex":
        parts.append(f"stake {s.sizing}")
        parts.append(f"rpc {s.rpc_status}")
    if s.error:
        parts.append(f"ERR: {s.error}")
    return " | ".join(parts)


def _settled_line(o: SettledOutcome) -> str:
    sign = "+" if o.pnl >= 0 else ""
    label = "WIN" if str(o.result).upper() == "WIN" else "LOSS"
    base = f"{o.lane} {label} {sign}{o.pnl:.2f}"
    if label == "WIN" and o.pnl > 0:
        return f"{win_banner(o.pnl, o.roi_pct)}\n{base}"
    return base


def _build_action_buttons(active: list[LaneStatus]) -> dict[str, Any] | None:
    """Attach one BUY YES / BUY NO button pair per lane that has a ticker/pair."""
    rows: list[list[dict[str, str]]] = []
    for s in active:
        if not s.ticker:
            continue
        rows.append([
            {"text": f"{s.lane} YES", "callback_data": build_order_callback(s.lane, s.ticker, "YES")},
            {"text": f"{s.lane} NO", "callback_data": build_order_callback(s.lane, s.ticker, "NO")},
        ])
    if not rows:
        return None
    return {"inline_keyboard": rows}


def build_consolidated_message(
    active: list[LaneStatus], settled: list[SettledOutcome]
) -> tuple[str, dict[str, Any] | None]:
    """Build ONE batched Telegram message (text + inline keyboard) from all lanes.

    ``active`` is the current per-lane snapshot; ``settled`` is the recent win/loss
    ledger. Returns ``(text, reply_markup)`` where ``reply_markup`` is None when no
    lane has an actionable ticker.
    """
    lines: list[str] = ["BTC-EDGE STATUS (consolidated)"]
    lines.append("--- ACTIVE LANES ---")
    if active:
        lines.extend(_lane_line(s) for s in active)
    else:
        lines.append("(no active lanes)")
    lines.append("--- SETTLED ---")
    if settled:
        lines.extend(_settled_line(o) for o in settled)
    else:
        lines.append("(no recent settlements)")
    return "\n".join(lines), _build_action_buttons(active)


async def _noop_send(_text: str, _reply_markup: dict | None = None) -> None:
    return None


class UnifiedDispatcher:
    """Consolidated multi-lane scanner + batched Telegram status dispatcher.

    Signals from every lane are aggregated in memory and flushed as ONE message every
    ``flush_interval`` seconds (no per-tick API calls). External lane pollers run
    concurrently under a hard ``timeout`` so a dropped RPC can never freeze the loop.
    """

    def __init__(
        self,
        *,
        send: SendFn | None = None,
        flush_interval: float = DEFAULT_FLUSH_INTERVAL,
        timeout: float = DEFAULT_TIMEOUT,
        pollers: list[PollFn] | None = None,
    ) -> None:
        self.send: SendFn = send or _noop_send
        self.flush_interval = flush_interval
        self.timeout = timeout
        self.pollers: list[PollFn] = list(pollers or [])
        self._active: list[LaneStatus] = []
        self._settled: list[SettledOutcome] = []
        self._last_flush = 0.0
        self._task: asyncio.Task[Any] | None = None
        # Anti-spam latch: one warm-up/pick + one settlement per 15m window_id.
        self._latch = AntiSpamLatch()

    def should_notify(self, event: str, ts: float | None = None) -> bool:
        """True only on the first ``event`` for the current 15m window (anti-spam)."""
        return self._latch.mark(AntiSpamLatch.window_id(ts), event)

    # -- ingestion --------------------------------------------------------------

    def submit_active(self, status: LaneStatus) -> None:
        """Upsert a lane's current snapshot into the Active Lanes Summary."""
        self._upsert_active(status)

    def submit_settled(self, outcome: SettledOutcome) -> None:
        """Append a settled win/loss to the bottom ledger block."""
        self._settled.append(outcome)

    def _upsert_active(self, status: LaneStatus) -> None:
        for i, s in enumerate(self._active):
            if s.lane == status.lane:
                self._active[i] = status
                return
        self._active.append(status)

    # -- scanning ---------------------------------------------------------------

    async def _scan_once(self) -> list[LaneStatus]:
        """Poll every lane poller concurrently, each under its own 4s timeout."""
        if not self.pollers:
            return []
        results = await asyncio.gather(
            *(with_timeout(p(), self.timeout) for p in self.pollers),
            return_exceptions=True,
        )
        return [r for r in results if isinstance(r, LaneStatus)]

    # -- flush ------------------------------------------------------------------

    async def _flush(self) -> int:
        """Send ONE consolidated message; clear the settled buffer (active persists)."""
        text, reply_markup = build_consolidated_message(self._active, self._settled)
        try:
            await self.send(text, reply_markup)
        except Exception as exc:  # noqa: BLE001 - dispatch failure never halts the loop
            logger.warning("unified dispatch failed: %s", exc)
            return 0
        sent = len(self._settled)
        self._settled.clear()
        self._last_flush = time.monotonic()
        return sent

    # -- lifecycle --------------------------------------------------------------

    async def run(self) -> None:
        """Scanner + aggregator loop: scan lanes, flush a batched message on interval."""
        while True:
            try:
                for s in await self._scan_once():
                    self._upsert_active(s)
                if time.monotonic() - self._last_flush >= self.flush_interval:
                    await self._flush()
            except asyncio.CancelledError:
                raise
            except Exception as exc:  # noqa: BLE001 - the loop must never die
                logger.warning("unified dispatcher loop error: %s", exc)
            await asyncio.sleep(1.0)

    def start(self) -> None:
        if self._task is None or self._task.done():
            self._task = asyncio.create_task(self.run(), name="unified-dispatcher")

    async def stop(self) -> None:
        if self._task is not None:
            self._task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await self._task
            self._task = None

    def status(self) -> dict[str, Any]:
        return {
            "active_lanes": len(self._active),
            "pending_settled": len(self._settled),
            "pollers": len(self.pollers),
            "flush_interval": self.flush_interval,
            "timeout": self.timeout,
        }


def _spread_cents(market: dict[str, Any]) -> float | None:
    """Normalize a Kalshi yes_bid/yes_ask pair (cents or dollars) to spread in cents."""
    bid = market.get("yes_bid", market.get("yes_bid_dollars"))
    ask = market.get("yes_ask", market.get("yes_ask_dollars"))
    if bid is None or ask is None:
        return None
    try:
        b, a = float(bid), float(ask)
    except (TypeError, ValueError):
        return None
    if b > 1:
        b /= 100.0
    if a > 1:
        a /= 100.0
    return round((a - b) * 100.0, 1)


def build_lane_pollers(
    state: Any,
    kalshi_client: Any = None,
    dex_lanes: dict[str, Any] | None = None,
) -> list[PollFn]:
    """Build the standard per-lane pollers for the unified scanner.

    Returns async pollers for ``[BTC-15M]``, ``[BTC-1H]``, ``[ETH-1H]``,
    ``[SOL-DEX]`` and ``[XRP-DEX]``. Each reads the shared desk state (prices/markets
    already maintained by the live feeds) and only does external I/O (Kalshi hourly
    discovery / DEX pair snapshot) when a client is present — always under the 4s
    timeout applied by :class:`UnifiedDispatcher`.
    """
    from btc_edge.lanes.lane import LaneTag

    pollers: list[PollFn] = []

    async def poll_btc_15m() -> LaneStatus:
        m = getattr(state, "kalshi_market", {}) or {}
        return LaneStatus(
            LaneTag.BTC_15M, "BTC",
            price=getattr(state, "btc_price", None),
            model_prob=(getattr(state, "model_prob", {}) or {}).get("kalshi"),
            bid=m.get("bid") or None,
            ask=m.get("ask") or None,
            ticker="KXBTC15M",
        )
    pollers.append(poll_btc_15m)

    def _hourly_poller(series: str, tag: str, asset: str, price_attr: str) -> PollFn:
        async def poll() -> LaneStatus:
            markets = (getattr(state, "hourly_markets", {}) or {}).get(series, [])
            top = markets[0] if markets else {}
            if not top and kalshi_client is not None:
                try:
                    discovered = await kalshi_client.discover_hourly_series([series])
                    top = discovered[0] if discovered else {}
                except Exception:  # noqa: BLE001 - the timeout wrapper will also catch this
                    top = {}
            strike = top.get("floor_strike") or top.get("cap_strike")
            return LaneStatus(
                tag, asset,
                price=getattr(state, price_attr, None),
                spread=_spread_cents(top),
                strike=float(strike) if strike is not None else None,
                ticker=top.get("ticker") or None,
            )
        return poll

    pollers.append(_hourly_poller("KXBTCD", LaneTag.BTC_1H, "BTC", "btc_price"))
    pollers.append(_hourly_poller("KXETHD", LaneTag.ETH_1H, "ETH", "eth_price"))

    def _dex_poller(lane_id: str, tag: str, asset: str) -> PollFn:
        async def poll() -> LaneStatus:
            info = (dex_lanes or {}).get(lane_id, {}) or {}
            return LaneStatus(
                tag, asset,
                price=info.get("price") or None,
                ticker=info.get("pair") or info.get("ticker") or None,
                rpc_status="ok" if info.get("enabled") else "error",
                error=str(info.get("error", "")) or "",
            )
        return poll

    pollers.append(_dex_poller("sol-dex", LaneTag.SOL_DEX, "SOL"))
    pollers.append(_dex_poller("xrp-dex", LaneTag.XRP_DEX, "XRP"))
    return pollers
