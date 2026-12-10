"""Read-only market data adapters for the Dead Reckoning Terminal.

* :class:`KalshiMarketAdapter` — public Kalshi REST: KXBTC15M discovery, the
  active market (quotes, strike, lifecycle), its order book, settlement polling
  for recently closed windows, and the recently settled ledger.
* :class:`BenchmarkAdapter` — the official CF Benchmarks BRTI, via Kalshi's
  authenticated passthrough: WebSocket channel ``cfbenchmarks_value`` (live, with
  trailing 60 s and quarter-hour final-minute averages) and REST
  ``/cfbenchmarks/history/values`` (backfill after start/reconnect).
* :class:`CoinbaseAdapter` — Coinbase Exchange public WebSocket (``matches``,
  ``ticker``, ``heartbeat``) plus REST trade backfill and REST OHLCV seeding.

No adapter places, amends or cancels orders, and none exposes credentials.
Every network failure is surfaced through :class:`FeedHealth`; nothing is
fabricated to fill a gap.
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import logging
import random
import time
from datetime import UTC
from email.utils import parsedate_to_datetime
from typing import TYPE_CHECKING, Any

from btc_edge.dead_reckoning.models import (
    QUALITY_BACKFILL,
    QUALITY_LIVE,
    SOURCE_COINBASE,
    Observation,
    now_ms,
    parse_iso_ms,
    to_decimal,
    validate_btc_price,
)

if TYPE_CHECKING:  # pragma: no cover
    from btc_edge.dead_reckoning.service import TerminalService

logger = logging.getLogger(__name__)

KALSHI_REST_PROD = "https://external-api.kalshi.com/trade-api/v2"
KALSHI_WS_PROD = "wss://external-api-ws.kalshi.com/trade-api/ws/v2"
KALSHI_WS_SIGN_PATH = "/trade-api/ws/v2"
COINBASE_WS = "wss://ws-feed.exchange.coinbase.com"
COINBASE_REST = "https://api.exchange.coinbase.com"
INSTRUMENT_BTCUSD = "BTC-USD"


def backoff_delay(attempt: int, base: float = 1.0, cap: float = 60.0) -> float:
    """Exponential backoff with full jitter: U(0, min(cap, base·2^attempt))."""
    return random.uniform(0.0, min(cap, base * (2 ** max(0, attempt))))


def _http_date_offset_ms(resp: Any, sent_ms: int, recv_ms: int) -> int | None:
    """Server-minus-local clock offset from an HTTP ``Date`` header (±1 s resolution)."""
    raw = getattr(resp, "headers", {}).get("date") if resp is not None else None
    if not raw:
        return None
    try:
        server_ms = int(parsedate_to_datetime(raw).timestamp() * 1000)
    except (TypeError, ValueError):
        return None
    return server_ms + 500 - (sent_ms + recv_ms) // 2


# ---------------------------------------------------------------------------
# Kalshi market (public REST)
# ---------------------------------------------------------------------------
class KalshiMarketAdapter:
    def __init__(
        self,
        svc: TerminalService,
        base_url: str = KALSHI_REST_PROD,
        quote_interval_s: float = 1.0,
        discovery_interval_s: float = 10.0,
        ledger_interval_s: float = 120.0,
    ) -> None:
        self.svc = svc
        self.base_url = base_url.rstrip("/")
        self.quote_interval_s = quote_interval_s
        self.discovery_interval_s = discovery_interval_s
        self.ledger_interval_s = ledger_interval_s
        self._client: Any = None
        self._stop = asyncio.Event()
        self._attempt = 0

    async def _get(self, path: str, params: dict[str, Any] | None = None) -> dict[str, Any]:
        import httpx

        if self._client is None:
            self._client = httpx.AsyncClient(
                base_url=self.base_url, timeout=8.0, headers={"Accept": "application/json"}
            )
        sent = now_ms()
        resp = await self._client.get(path, params=params)
        recv = now_ms()
        off = _http_date_offset_ms(resp, sent, recv)
        if off is not None:
            self.svc.record_clock_offset("kalshi", off)
        if resp.status_code == 429:
            raise RateLimited(resp.headers.get("X-RateLimit-Reset"))
        resp.raise_for_status()
        data = resp.json()
        return data if isinstance(data, dict) else {}

    async def discover(self) -> None:
        now = int(time.time())
        data = await self._get(
            "/markets",
            {
                "series_ticker": "KXBTC15M",
                "min_close_ts": now - 3600,
                "max_close_ts": now + 3600,
                "limit": 100,
            },
        )
        markets = data.get("markets") or []
        self.svc.on_kalshi_markets(markets, now_ms())

    async def refresh_active(self) -> None:
        ticker = self.svc.contracts.active_ticker
        if not ticker:
            return
        data = await self._get(f"/markets/{ticker}")
        market = data.get("market") if isinstance(data.get("market"), dict) else data
        self.svc.on_kalshi_market(market, now_ms(), record_quote=True)
        book = await self._get(f"/markets/{ticker}/orderbook")
        self.svc.on_kalshi_book(ticker, book, now_ms())

    async def refresh_pending(self) -> None:
        for ticker in self.svc.contracts.pending_settlement()[-3:]:
            if ticker == self.svc.contracts.active_ticker:
                continue
            data = await self._get(f"/markets/{ticker}")
            market = data.get("market") if isinstance(data.get("market"), dict) else data
            self.svc.on_kalshi_market(market, now_ms(), record_quote=False)

    async def refresh_ledger(self) -> None:
        data = await self._get("/markets", {"series_ticker": "KXBTC15M", "status": "settled", "limit": 48})
        for m in data.get("markets") or []:
            self.svc.on_kalshi_market(m, now_ms(), record_quote=False)

    async def run(self) -> None:
        health = self.svc.feeds["kalshi"]
        health.mark_connecting()
        last_disc = last_ledger = last_pending = 0.0
        while not self._stop.is_set():
            t0 = time.monotonic()
            try:
                if t0 - last_disc >= self.discovery_interval_s or self.svc.needs_discovery():
                    await self.discover()
                    last_disc = t0
                await self.refresh_active()
                if t0 - last_pending >= 5.0:
                    await self.refresh_pending()
                    last_pending = t0
                if t0 - last_ledger >= self.ledger_interval_s:
                    await self.refresh_ledger()
                    last_ledger = t0
                health.mark_connected()
                self._attempt = 0
            except RateLimited:
                health.mark_error("Kalshi rate limit (429); backing off")
                self._attempt += 1
                await self._sleep(backoff_delay(self._attempt, 2.0, 60.0))
                continue
            except Exception as exc:  # noqa: BLE001 - surfaced via health, loop continues
                health.mark_error(f"{type(exc).__name__}: {exc}")
                self._attempt += 1
                await self._sleep(backoff_delay(self._attempt, 1.0, 30.0))
                continue
            elapsed = time.monotonic() - t0
            await self._sleep(max(0.05, self.quote_interval_s - elapsed))

    async def _sleep(self, s: float) -> None:
        with contextlib.suppress(asyncio.TimeoutError):
            await asyncio.wait_for(self._stop.wait(), timeout=s)

    async def stop(self) -> None:
        self._stop.set()
        if self._client is not None:
            with contextlib.suppress(Exception):
                await self._client.aclose()
            self._client = None


class RateLimited(RuntimeError):
    pass


# ---------------------------------------------------------------------------
# Official benchmark: CF Benchmarks BRTI through Kalshi's passthrough
# ---------------------------------------------------------------------------
def parse_cf_frame(raw: Any) -> tuple[int, Any] | None:
    """Parse a raw CF Benchmarks value frame → (calc_time_ms, Decimal value)."""
    try:
        frame = json.loads(raw) if isinstance(raw, str) else raw
    except (TypeError, ValueError):
        return None
    if not isinstance(frame, dict):
        return None
    t = frame.get("time")
    v = to_decimal(frame.get("value"))
    try:
        t_ms = int(t)
    except (TypeError, ValueError):
        return None
    if t_ms < 10_000_000_000:  # seconds → ms (defensive; CF documents ms)
        t_ms *= 1000
    if not validate_btc_price(v):
        return None
    return t_ms, v


def parse_cf_history(payload: Any) -> list[tuple[int, Any]]:
    """Extract (time_ms, value) points from a CF history response (any nesting)."""
    out: list[tuple[int, Any]] = []

    def walk(node: Any) -> None:
        if isinstance(node, list):
            for item in node:
                walk(item)
        elif isinstance(node, dict):
            if "value" in node and "time" in node:
                p = parse_cf_frame(node)
                if p:
                    out.append(p)
                return
            for key in ("data", "payload", "values"):
                if key in node:
                    walk(node[key])

    walk(payload)
    out.sort(key=lambda x: x[0])
    return out


class BenchmarkAdapter:
    def __init__(
        self,
        svc: TerminalService,
        signer: Any | None,
        ws_url: str = KALSHI_WS_PROD,
        rest_base: str = KALSHI_REST_PROD,
        index_id: str = "BRTI",
    ) -> None:
        self.svc = svc
        self.signer = signer
        self.ws_url = ws_url
        self.rest_base = rest_base.rstrip("/")
        self.index_id = index_id
        self._stop = asyncio.Event()
        self._last_seq: int | None = None

    async def backfill(self) -> int:
        """Pull the last hour of tick-level BRTI values through the REST passthrough."""
        from datetime import datetime

        import httpx

        if self.signer is None:
            return 0
        path = "/cfbenchmarks/history/values"
        sign_path = "/trade-api/v2" + path
        stamp = datetime.now(UTC).replace(microsecond=0).isoformat().replace("+00:00", ".000Z")
        headers = self.signer.sign("GET", sign_path).headers
        async with httpx.AsyncClient(timeout=15.0) as c:
            resp = await c.get(
                self.rest_base + path,
                headers=headers,
                params={"id": self.index_id, "timespan": "HOUR", "timestamp": stamp},
            )
            if resp.status_code in (401, 403):
                raise PermissionError(f"BRTI history not entitled (HTTP {resp.status_code})")
            resp.raise_for_status()
            points = parse_cf_history(resp.json())
        recv = now_ms()
        n = 0
        for t_ms, v in points:
            if t_ms > recv + 5000:
                continue
            n += self.svc.on_brti_tick(t_ms, recv, v, quality=QUALITY_BACKFILL)
        return n

    def handle_message(self, msg: dict[str, Any], receipt_ms: int) -> None:
        mtype = msg.get("type")
        health = self.svc.feeds["brti"]
        if mtype == "error":
            err = msg.get("msg") or {}
            raise BenchmarkError(f"Kalshi WS error {err.get('code')}: {err.get('msg')}")
        if mtype != "cfbenchmarks_value":
            return
        health.mark_message(receipt_ms)
        seq = msg.get("seq")
        if isinstance(seq, int):
            if self._last_seq is not None and seq > self._last_seq + 1:
                self.svc.note_gap("brti", self._last_seq, seq)
            if self._last_seq is not None and seq <= self._last_seq:
                return  # duplicate / replay
            self._last_seq = seq
        body = msg.get("msg") or {}
        if body.get("index_id") != self.index_id:
            return
        parsed = parse_cf_frame(body.get("data"))
        if parsed is None:
            health.rejected += 1
            return
        t_ms, value = parsed
        self.svc.on_brti_tick(
            t_ms,
            receipt_ms,
            value,
            quality=QUALITY_LIVE,
            kalshi_received_ms=body.get("received_at"),
            avg60=body.get("avg_60s_data"),
            final_avg=body.get("last_60s_windowed_average_15min"),
        )

    async def run(self) -> None:
        health = self.svc.feeds["brti"]
        if self.signer is None:
            health.mark_unavailable(
                "OFFICIAL BENCHMARK UNAVAILABLE — Kalshi API credentials are not configured on the server "
                "(KALSHI_ACCESS_KEY_ID / KALSHI_PRIVATE_KEY)."
            )
            return
        try:
            from websockets.asyncio.client import connect
        except ImportError:  # pragma: no cover - websockets>=13 is a project dependency
            health.mark_unavailable("websockets>=13 not installed")
            return
        attempt = 0
        while not self._stop.is_set():
            health.mark_connecting(reconnect=attempt > 0)
            try:
                with contextlib.suppress(Exception):
                    await self.backfill()
                headers = self.signer.sign("GET", KALSHI_WS_SIGN_PATH).headers
                async with connect(
                    self.ws_url,
                    additional_headers=headers,
                    open_timeout=10,
                    ping_interval=20,
                    ping_timeout=20,
                    max_size=2**22,
                ) as ws:
                    await ws.send(
                        json.dumps(
                            {
                                "id": 1,
                                "cmd": "subscribe",
                                "params": {"channels": ["cfbenchmarks_value"], "index_ids": [self.index_id]},
                            }
                        )
                    )
                    health.mark_connected()
                    self._last_seq = None
                    async for raw in ws:
                        if self._stop.is_set():
                            break
                        try:
                            msg = json.loads(raw)
                        except (TypeError, ValueError):
                            health.rejected += 1
                            continue
                        self.handle_message(msg, now_ms())
                        attempt = 0
            except Exception as exc:  # noqa: BLE001
                text = f"{type(exc).__name__}: {exc}"
                if any(code in text for code in ("401", "403")):
                    health.mark_unavailable(
                        "OFFICIAL BENCHMARK UNAVAILABLE — Kalshi rejected the CF Benchmarks subscription "
                        f"({text[:120]}). The account may not be entitled to the passthrough."
                    )
                    await self._sleep(300)
                    attempt = 0
                    continue
                health.mark_error(text)
                attempt += 1
                await self._sleep(backoff_delay(attempt, 1.0, 60.0))

    async def _sleep(self, s: float) -> None:
        with contextlib.suppress(asyncio.TimeoutError):
            await asyncio.wait_for(self._stop.wait(), timeout=s)

    async def stop(self) -> None:
        self._stop.set()


class BenchmarkError(RuntimeError):
    pass


# ---------------------------------------------------------------------------
# Coinbase (secondary intelligence)
# ---------------------------------------------------------------------------
def parse_coinbase_match(
    msg: dict[str, Any], receipt_ms: int, quality: str = QUALITY_LIVE
) -> Observation | None:
    if msg.get("product_id", INSTRUMENT_BTCUSD) != INSTRUMENT_BTCUSD:
        return None
    price = to_decimal(msg.get("price"))
    size = to_decimal(msg.get("size"))
    t = parse_iso_ms(msg.get("time"))
    tid = msg.get("trade_id")
    if not validate_btc_price(price) or size is None or size <= 0 or t is None or tid is None:
        return None
    seq = msg.get("sequence")
    return Observation(
        SOURCE_COINBASE,
        INSTRUMENT_BTCUSD,
        t,
        receipt_ms,
        price,
        size,
        seq if isinstance(seq, int) else None,
        str(tid),
        quality,
    )


class CoinbaseAdapter:
    def __init__(
        self, svc: TerminalService, ws_url: str = COINBASE_WS, rest_base: str = COINBASE_REST
    ) -> None:
        self.svc = svc
        self.ws_url = ws_url
        self.rest_base = rest_base.rstrip("/")
        self._stop = asyncio.Event()

    async def seed_candles(self) -> None:
        """Seed complete 1m/5m/15m OHLCV candles from Coinbase's official REST endpoint."""
        import httpx

        async with httpx.AsyncClient(timeout=12.0, base_url=self.rest_base) as c:
            for gran in (60, 300, 900):
                resp = await c.get(f"/products/{INSTRUMENT_BTCUSD}/candles", params={"granularity": gran})
                resp.raise_for_status()
                rows = []
                for row in resp.json():
                    # [time, low, high, open, close, volume]
                    if not isinstance(row, list) or len(row) < 6:
                        continue
                    t, low, high, o, cl, vol = row[:6]
                    vals = [to_decimal(x) for x in (o, high, low, cl)]
                    if not all(validate_btc_price(v) for v in vals):
                        continue
                    rows.append(
                        {
                            "time": int(t),
                            "open": vals[0],
                            "high": vals[1],
                            "low": vals[2],
                            "close": vals[3],
                            "volume": to_decimal(vol),
                        }
                    )
                self.svc.on_coinbase_seed(gran, rows)

    async def backfill_trades(self) -> int:
        """Recent trades (REST) to cover a reconnect gap; de-duplicated by trade_id."""
        import httpx

        async with httpx.AsyncClient(timeout=12.0, base_url=self.rest_base) as c:
            resp = await c.get(f"/products/{INSTRUMENT_BTCUSD}/trades", params={"limit": 1000})
            resp.raise_for_status()
            trades = resp.json()
        recv = now_ms()
        n = 0
        for tr in reversed(trades if isinstance(trades, list) else []):
            obs = parse_coinbase_match({**tr, "product_id": INSTRUMENT_BTCUSD}, recv, QUALITY_BACKFILL)
            if obs is not None:
                n += self.svc.on_coinbase_trade(obs)
        return n

    def handle_message(self, msg: dict[str, Any], receipt_ms: int) -> None:
        health = self.svc.feeds["coinbase"]
        mtype = msg.get("type")
        if mtype == "error":
            raise RuntimeError(f"Coinbase WS error: {msg.get('message')} {msg.get('reason', '')}")
        if mtype in ("match", "last_match"):
            health.mark_message(receipt_ms)
            obs = parse_coinbase_match(msg, receipt_ms)
            if obs is None:
                health.rejected += 1
                return
            self.svc.on_coinbase_trade(obs)
        elif mtype == "ticker":
            health.mark_message(receipt_ms)
            bid, ask = to_decimal(msg.get("best_bid")), to_decimal(msg.get("best_ask"))
            t = parse_iso_ms(msg.get("time"))
            if validate_btc_price(bid) and validate_btc_price(ask) and t is not None and ask >= bid:
                self.svc.on_coinbase_top(
                    t,
                    receipt_ms,
                    bid,
                    ask,
                    to_decimal(msg.get("best_bid_size")),
                    to_decimal(msg.get("best_ask_size")),
                )
        elif mtype == "heartbeat":
            health.mark_message(receipt_ms)
            t = parse_iso_ms(msg.get("time"))
            if t is not None:
                self.svc.on_coinbase_heartbeat(t, receipt_ms)

    async def run(self) -> None:
        health = self.svc.feeds["coinbase"]
        try:
            from websockets.asyncio.client import connect
        except ImportError:  # pragma: no cover
            health.mark_unavailable("websockets>=13 not installed")
            return
        with contextlib.suppress(Exception):
            await self.seed_candles()
        attempt = 0
        while not self._stop.is_set():
            health.mark_connecting(reconnect=attempt > 0)
            try:
                async with connect(
                    self.ws_url, open_timeout=10, ping_interval=20, ping_timeout=20, max_size=2**22
                ) as ws:
                    await ws.send(
                        json.dumps(
                            {
                                "type": "subscribe",
                                "product_ids": [INSTRUMENT_BTCUSD],
                                "channels": ["matches", "ticker", "heartbeat"],
                            }
                        )
                    )
                    health.mark_connected()
                    with contextlib.suppress(Exception):
                        await self.backfill_trades()
                    async for raw in ws:
                        if self._stop.is_set():
                            break
                        try:
                            msg = json.loads(raw)
                        except (TypeError, ValueError):
                            health.rejected += 1
                            continue
                        self.handle_message(msg, now_ms())
                        attempt = 0
            except Exception as exc:  # noqa: BLE001
                health.mark_error(f"{type(exc).__name__}: {exc}")
                attempt += 1
                with contextlib.suppress(asyncio.TimeoutError):
                    await asyncio.wait_for(self._stop.wait(), timeout=backoff_delay(attempt, 1.0, 60.0))

    async def stop(self) -> None:
        self._stop.set()
