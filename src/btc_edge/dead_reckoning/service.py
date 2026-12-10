"""TerminalService — the single in-process state owner for the terminal.

All adapters run as tasks on the web server's event loop and call the
``on_*`` handlers; HTTP/WebSocket routes only read. There is no shared-memory
concurrency, so no locks are required.
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import logging
import os
import time
from collections import deque
from decimal import Decimal
from pathlib import Path
from typing import Any

from btc_edge.dead_reckoning.candles import INTERVALS, CandleBook
from btc_edge.dead_reckoning.contracts import BookSnapshot, ContractStateManager, KalshiContract
from btc_edge.dead_reckoning.feed_health import CONN_CONNECTED, FeedHealth
from btc_edge.dead_reckoning.lead_lag import LeadLagAnalyzer
from btc_edge.dead_reckoning.models import (
    QUALITY_LIVE,
    SOURCE_BRTI,
    SOURCE_COINBASE,
    Observation,
    ReferenceValue,
    dec_str,
    now_ms,
    to_decimal,
)

logger = logging.getLogger(__name__)

INSTRUMENT = "BTC-USD"
SOURCES = {"BRTI": SOURCE_BRTI, "COINBASE": SOURCE_COINBASE}
HALF_CENT = Decimal("0.005")


def _avg_obj(raw: Any) -> dict[str, Any] | None:
    """Validate a Kalshi averaging window object; keep the value as a string."""
    if not isinstance(raw, dict):
        return None
    v = to_decimal(raw.get("value"))
    if v is None or v <= 0:
        return None
    return {
        "value": dec_str(v),
        "windowSize": raw.get("window_size"),
        "windowStartTs": raw.get("window_start_ts_ms"),
        "windowEndExclusiveTs": raw.get("window_end_ts_exclusive"),
    }


class TerminalService:
    def __init__(
        self,
        *,
        signer: Any | None = None,
        kalshi_rest: str | None = None,
        kalshi_ws: str | None = None,
        max_candles: int = 1500,
    ) -> None:
        from btc_edge.dead_reckoning.adapters import KALSHI_REST_PROD, KALSHI_WS_PROD

        self.signer = signer
        self.kalshi_rest = kalshi_rest or KALSHI_REST_PROD
        self.kalshi_ws = kalshi_ws or KALSHI_WS_PROD
        self.book = CandleBook(INTERVALS, max_candles=max_candles)
        self.contracts = ContractStateManager()
        self.feeds: dict[str, FeedHealth] = {
            "kalshi": FeedHealth("kalshi", "KALSHI · KXBTC15M (REST 1 s)", 4.0, 15.0),
            "brti": FeedHealth("brti", "CF BENCHMARKS BRTI (via Kalshi)", 3.0, 10.0),
            "coinbase": FeedHealth("coinbase", "COINBASE BTC-USD (WS)", 4.0, 12.0),
        }
        self.brti: ReferenceValue | None = None
        self.brti_avg60: dict[str, Any] | None = None
        self.brti_final_avg: dict[str, Any] | None = None
        self.brti_final_avg_by_close: dict[int, dict[str, Any]] = {}
        self.cb_last: ReferenceValue | None = None
        self.cb_top: dict[str, Any] | None = None
        self.cb_recent: deque[tuple[int, Decimal, Decimal]] = deque(maxlen=4000)  # (t, price, size)
        self.lead_lag = LeadLagAnalyzer()
        self._ll_cache: dict[str, tuple[float, dict[str, Any]]] = {}
        self.clock_offsets: dict[str, deque[int]] = {}
        self.gap_events: deque[dict[str, Any]] = deque(maxlen=100)
        self.mode = "LIVE"
        self.started = False
        self._tasks: list[asyncio.Task[Any]] = []
        self._adapters: list[Any] = []
        self._needs_discovery = True
        self.started_ms = now_ms()

    # -- lifecycle ------------------------------------------------------------
    async def start(self) -> None:
        if self.started:
            return
        self.started = True
        from btc_edge.dead_reckoning.adapters import BenchmarkAdapter, CoinbaseAdapter, KalshiMarketAdapter

        self._adapters = [
            KalshiMarketAdapter(self, self.kalshi_rest),
            BenchmarkAdapter(self, self.signer, self.kalshi_ws, self.kalshi_rest),
            CoinbaseAdapter(self),
        ]
        for a in self._adapters:
            self._tasks.append(asyncio.create_task(a.run(), name=f"dead-reckoning:{type(a).__name__}"))
        logger.info("Dead Reckoning Terminal feeds started (BRTI signer: %s)", "yes" if self.signer else "no")

    async def stop(self) -> None:
        for a in self._adapters:
            with contextlib.suppress(Exception):
                await a.stop()
        for t in self._tasks:
            t.cancel()
        for t in self._tasks:
            with contextlib.suppress(asyncio.CancelledError, Exception):
                await t
        self._tasks.clear()
        self.started = False

    # -- handlers: BRTI -------------------------------------------------------
    def on_brti_tick(
        self,
        event_ms: int,
        receipt_ms: int,
        value: Decimal,
        *,
        quality: str = QUALITY_LIVE,
        kalshi_received_ms: Any = None,
        avg60: Any = None,
        final_avg: Any = None,
    ) -> int:
        obs = Observation(SOURCE_BRTI, INSTRUMENT, event_ms, receipt_ms, value, None, None, None, quality)
        applied = self.book.ingest(obs)
        if quality == QUALITY_LIVE:
            health = self.feeds["brti"]
            if applied:
                health.mark_valid(event_ms, receipt_ms)
                self.lead_lag.add_brti(event_ms, receipt_ms, float(value))
            if self.brti is None or event_ms >= self.brti.event_ts_ms:
                extra: dict[str, Any] = {}
                if isinstance(kalshi_received_ms, int):
                    extra["kalshiReceivedTs"] = kalshi_received_ms
                self.brti = ReferenceValue(SOURCE_BRTI, value, event_ms, receipt_ms, extra)
                a60 = _avg_obj(avg60)
                if a60 is not None:
                    self.brti_avg60 = a60
                fa = _avg_obj(final_avg)
                if fa is not None:
                    # Kalshi only sends this during the final minute before a
                    # quarter-hour close; key it by that close (ceil to :00/:15/:30/:45).
                    close_key = -(-event_ms // 900_000) * 900_000
                    fa["closeTs"] = close_key
                    self.brti_final_avg_by_close[close_key] = {**fa, "observedTs": receipt_ms}
                    while len(self.brti_final_avg_by_close) > 200:
                        self.brti_final_avg_by_close.pop(next(iter(self.brti_final_avg_by_close)))
                self.brti_final_avg = fa
        elif (
            applied
            and (self.brti is None or event_ms > self.brti.event_ts_ms)
            and receipt_ms - event_ms < 15_000
        ):
            # a backfill point that is genuinely recent can seed the reference
            self.brti = ReferenceValue(SOURCE_BRTI, value, event_ms, receipt_ms, {"backfill": True})
        return 1 if applied else 0

    # -- handlers: Coinbase ---------------------------------------------------
    def on_coinbase_trade(self, obs: Observation) -> int:
        applied = self.book.ingest(obs)
        if not applied:
            return 0
        if obs.quality == QUALITY_LIVE:
            self.feeds["coinbase"].mark_valid(obs.event_ts_ms, obs.receipt_ts_ms)
            self.lead_lag.add_coinbase(obs.event_ts_ms, obs.receipt_ts_ms, float(obs.price))
        if self.cb_last is None or obs.event_ts_ms >= self.cb_last.event_ts_ms:
            self.cb_last = ReferenceValue(
                SOURCE_COINBASE,
                obs.price,
                obs.event_ts_ms,
                obs.receipt_ts_ms,
                {"size": dec_str(obs.size), "tradeId": obs.trade_id},
            )
        if obs.size is not None:
            self.cb_recent.append((obs.event_ts_ms, obs.price, obs.size))
        return 1

    def on_coinbase_top(
        self,
        event_ms: int,
        receipt_ms: int,
        bid: Decimal,
        ask: Decimal,
        bid_size: Decimal | None,
        ask_size: Decimal | None,
    ) -> None:
        if self.cb_top is not None and event_ms < self.cb_top["eventTs"]:
            return
        self.cb_top = {
            "bid": bid,
            "ask": ask,
            "bidSize": bid_size,
            "askSize": ask_size,
            "eventTs": event_ms,
            "receiptTs": receipt_ms,
        }
        # A ticker is a valid, timestamped observation of the live book.
        self.feeds["coinbase"].mark_valid(event_ms, receipt_ms)

    def on_coinbase_heartbeat(self, event_ms: int, receipt_ms: int) -> None:
        # Heartbeats prove the socket is alive; they do not carry a price, so they
        # refresh connection liveness only — not price freshness.
        h = self.feeds["coinbase"]
        if h.connection != CONN_CONNECTED:
            h.mark_connected()

    def on_coinbase_seed(self, granularity: int, rows: list[dict[str, Any]]) -> None:
        self.book.seed_complete(SOURCE_COINBASE, INSTRUMENT, granularity, rows)

    # -- handlers: Kalshi -----------------------------------------------------
    def on_kalshi_markets(self, markets: list[dict[str, Any]], t_ms: int) -> None:
        event = self.contracts.update_markets(markets, t_ms)
        self.feeds["kalshi"].mark_message(t_ms)
        self.feeds["kalshi"].mark_valid(t_ms, t_ms)
        self._needs_discovery = False
        if event:
            self._on_rollover(event)

    def on_kalshi_market(self, market: dict[str, Any], t_ms: int, *, record_quote: bool) -> None:
        c = KalshiContract.from_api(market, t_ms)
        if c is None:
            self.feeds["kalshi"].rejected += 1
            return
        c = self.contracts.upsert(c)
        self.feeds["kalshi"].mark_message(t_ms)
        self.feeds["kalshi"].mark_valid(t_ms, t_ms)
        if record_quote and c.ticker == self.contracts.active_ticker and c.is_tradeable_window(t_ms):
            self.contracts.record_quote(c, t_ms)
        event = self.contracts.select_active(t_ms)
        if event:
            self._on_rollover(event)

    def on_kalshi_book(self, ticker: str, payload: dict[str, Any], t_ms: int) -> None:
        self.contracts.record_book(ticker, BookSnapshot.from_api(payload, t_ms))

    def _on_rollover(self, event: dict[str, Any]) -> None:
        logger.info("KXBTC15M rollover %s -> %s", event.get("from"), event.get("to"))
        self._needs_discovery = event.get("to") is None

    def needs_discovery(self, now: int | None = None) -> bool:
        now = now if now is not None else now_ms()
        if self._needs_discovery:
            return True
        active = self.contracts.active
        if active is None:
            return True
        if active.close_ms is not None and now >= active.close_ms:
            self.contracts.select_active(now)
            return True
        return False

    # -- misc -----------------------------------------------------------------
    def record_clock_offset(self, name: str, offset_ms: int) -> None:
        d = self.clock_offsets.setdefault(name, deque(maxlen=60))
        d.append(offset_ms)

    def note_gap(self, feed: str, last_seq: int, seq: int) -> None:
        self.gap_events.append({"feed": feed, "fromSeq": last_seq, "toSeq": seq, "t": now_ms()})
        logger.warning("%s sequence gap %s -> %s", feed, last_seq, seq)

    # -- reads ----------------------------------------------------------------
    def _distance(self, contract: KalshiContract | None, now: int) -> dict[str, Any] | None:
        if contract is None or contract.strike is None:
            return None
        brti_state = self.feeds["brti"].state(now)
        # The official value is used whenever we hold one and the feed has not been
        # declared unavailable; a STALE value is still official, flagged as stale.
        official = self.brti is not None and brti_state != "UNAVAILABLE"
        if official:
            ref, basis, label = self.brti.value, "OFFICIAL", "BRTI"
        elif self.cb_last is not None:
            ref, basis, label = self.cb_last.value, "PROXY", "COINBASE"
        else:
            return None
        diff = ref - contract.strike
        side = "AT STRIKE" if abs(diff) < HALF_CENT else ("ABOVE STRIKE" if diff > 0 else "BELOW STRIKE")
        out: dict[str, Any] = {
            "basis": basis,
            "label": "DISTANCE" if official else "PROXY DISTANCE",
            "referenceSource": label,
            "reference": dec_str(ref),
            "strike": dec_str(contract.strike),
            "value": dec_str(diff, 2),
            "side": side,
            "referenceState": brti_state if official else self.feeds["coinbase"].state(now),
        }
        if official and self.brti_avg60:
            a = Decimal(self.brti_avg60["value"]) - contract.strike
            out["avg60Distance"] = dec_str(a, 2)
        if official and self.brti_final_avg and self.brti_final_avg.get("closeTs") == contract.close_ms:
            f = Decimal(self.brti_final_avg["value"]) - contract.strike
            out["finalMinuteAvgDistance"] = dec_str(f, 2)
        return out

    def _clock(self) -> dict[str, Any]:
        out: dict[str, Any] = {}
        for name, d in self.clock_offsets.items():
            s = sorted(d)
            out[name] = {
                "offsetMs": s[len(s) // 2],
                "resolutionMs": 1000,
                "samples": len(s),
                "method": "HTTP Date header (server minus local)",
            }
        for name in ("brti", "coinbase"):
            m = self.feeds[name].median_transit_ms()
            if m is not None:
                out[f"{name}TransitMedianMs"] = m
        return out

    def lead_lag_result(self, basis: str = "event") -> dict[str, Any]:
        cached = self._ll_cache.get(basis)
        if cached and time.monotonic() - cached[0] < 5.0:
            return cached[1]
        res = self.lead_lag.analyze(basis=basis)
        self._ll_cache[basis] = (time.monotonic(), res)
        return res

    def _coinbase_json(self, now: int) -> dict[str, Any] | None:
        if self.cb_last is None and self.cb_top is None:
            return None
        out: dict[str, Any] = {"source": "COINBASE", "instrument": INSTRUMENT}
        if self.cb_last is not None:
            out["last"] = self.cb_last.to_json(now)
        if self.cb_top is not None:
            t = self.cb_top
            out["bid"], out["ask"] = dec_str(t["bid"]), dec_str(t["ask"])
            out["spread"] = dec_str(t["ask"] - t["bid"])
            out["bidSize"], out["askSize"] = dec_str(t["bidSize"]), dec_str(t["askSize"])
            out["topEventTs"], out["topReceiptTs"] = t["eventTs"], t["receiptTs"]
        cutoff = now - 60_000
        vol = sum((s for ts, _, s in self.cb_recent if ts >= cutoff), Decimal(0))
        out["volume60s"] = dec_str(vol)
        return out

    def snapshot(self, now: int | None = None) -> dict[str, Any]:
        now = now if now is not None else now_ms()
        c = self.contracts.active
        brti_health = self.feeds["brti"]
        official_ok = self.brti is not None and brti_health.state(now) in ("LIVE", "DELAYED", "STALE", "DEMO")
        comparison = None
        if self.cb_last is not None:
            comparison = {
                "coinbase": dec_str(self.cb_last.value),
                "coinbaseEventTs": self.cb_last.event_ts_ms,
                "coinbaseReceiptTs": self.cb_last.receipt_ts_ms,
                "official": None,
                "absDiff": None,
                "pctDiff": None,
            }
            if self.brti is not None:
                d = self.cb_last.value - self.brti.value
                comparison.update(
                    {
                        "official": dec_str(self.brti.value),
                        "officialEventTs": self.brti.event_ts_ms,
                        "officialReceiptTs": self.brti.receipt_ts_ms,
                        "absDiff": dec_str(d, 2),
                        "pctDiff": dec_str((d / self.brti.value) * 100, 5),
                        "eventTimeSkewMs": self.cb_last.event_ts_ms - self.brti.event_ts_ms,
                    }
                )
        book = self.contracts.books.get(c.ticker) if c else None
        return {
            "serverTime": now,
            "mode": self.mode,
            "product": "THE BLACK PEARL — DEAD RECKONING TERMINAL",
            "series": "KXBTC15M",
            "settlementRule": (
                "YES if the simple average of the 60 seconds of CF Benchmarks BRTI before close is at least "
                "the simple average of the 60 seconds of BRTI before open (Kalshi KXBTC15M contract terms)."
            ),
            "official": {
                "available": official_ok,
                "state": brti_health.state(now),
                "unavailableReason": brti_health.unavailable_reason,
                "spot": self.brti.to_json(now) if self.brti else None,
                "avg60": self.brti_avg60,
                "finalMinuteAvg": self.brti_final_avg,
            },
            "coinbase": self._coinbase_json(now),
            "comparison": comparison,
            "contract": c.to_json(now) if c else None,
            "book": book.to_json() if book else None,
            "distance": self._distance(c, now),
            "feeds": {k: v.to_json(now) for k, v in self.feeds.items()},
            "clock": self._clock(),
            "rollovers": list(self.contracts.rollovers)[-5:],
            "gaps": list(self.gap_events)[-10:],
            "candleSeq": self.book.seq,
            "stats": {"duplicates": self.book.duplicates, "rejected": self.book.rejected},
        }

    def candles(
        self, source: str, interval_s: int, since_s: int | None = None, after_seq: int | None = None
    ) -> dict[str, Any]:
        src = SOURCES.get(source.upper())
        if src is None:
            raise ValueError(f"unknown source {source!r}")
        if interval_s not in INTERVALS:
            raise ValueError(f"unsupported interval {interval_s}")
        s = self.book.series(src, INSTRUMENT, interval_s)
        return {
            "source": src,
            "instrument": INSTRUMENT,
            "interval": interval_s,
            "candles": s.candles(since_s=since_s, updated_after_seq=after_seq),
            "gaps": s.gaps(since_s) if after_seq is None else [],
            "hasVolume": s.has_volume(),
            "seq": self.book.seq,
            "droppedLate": s.dropped_late,
        }

    def contract_prices(self, ticker: str) -> dict[str, Any]:
        c = self.contracts.contracts.get(ticker)
        return {
            "ticker": ticker,
            "units": "dollars per contract (×100 = cents)",
            "contract": c.to_json() if c else None,
            "points": self.contracts.quote_history(ticker),
            "note": "Recorded live by this server from Kalshi REST polls (receipt timestamps).",
        }

    def ledger(self, limit: int = 48, now: int | None = None) -> dict[str, Any]:
        rows = self.contracts.ledger(now=now, limit=limit)
        for r in rows:
            close = r.get("closeTs")
            if isinstance(close, int) and close in self.brti_final_avg_by_close:
                r["observedFinalMinuteAvg"] = self.brti_final_avg_by_close[close]
        return {"contracts": rows}

    # -- demo / fixtures (explicitly labelled, never mixed with live) ----------
    def load_fixture(self, path: str | os.PathLike[str]) -> None:
        """Replay a deterministic fixture file. Marks EVERY feed as DEMO."""
        data = json.loads(Path(path).read_text(encoding="utf-8"))
        self.mode = "DEMO"
        for f in self.feeds.values():
            f.demo = True
        for m in data.get("markets", []):
            self.on_kalshi_market(m, data.get("fixtureNowMs", now_ms()), record_quote=False)
        for q in data.get("quotes", []):
            c = KalshiContract.from_api(q["market"], q["t"])
            if c:
                self.contracts.upsert(c)
                self.contracts.record_quote(c, q["t"])
        if data.get("book"):
            self.on_kalshi_book(data["book"]["ticker"], data["book"]["payload"], data["book"]["t"])
        for t in data.get("brti", []):
            self.on_brti_tick(
                int(t[0]),
                int(t[1]),
                Decimal(str(t[2])),
                quality=QUALITY_LIVE,
                avg60=t[3] if len(t) > 3 else None,
                final_avg=t[4] if len(t) > 4 else None,
            )
        for tr in data.get("coinbase", []):
            self.on_coinbase_trade(
                Observation(
                    SOURCE_COINBASE,
                    INSTRUMENT,
                    int(tr[0]),
                    int(tr[1]),
                    Decimal(str(tr[2])),
                    Decimal(str(tr[3])),
                    None,
                    str(tr[4]),
                )
            )
        if data.get("coinbaseTop"):
            t = data["coinbaseTop"]
            self.on_coinbase_top(
                t[0], t[1], Decimal(str(t[2])), Decimal(str(t[3])), Decimal(str(t[4])), Decimal(str(t[5]))
            )
        self.contracts.select_active(data.get("fixtureNowMs", now_ms()))


_SERVICE: TerminalService | None = None


def build_service_from_env() -> TerminalService:
    """Build the process-wide service. Credentials never leave the backend."""
    signer = None
    try:
        from btc_edge.connectors.kalshi_client import build_kalshi_signer_from_env

        signer = build_kalshi_signer_from_env()
    except Exception as exc:  # noqa: BLE001 - a bad key must not break the dashboard
        logger.warning("Dead Reckoning: Kalshi signer unavailable (%s)", type(exc).__name__)
    env = os.getenv("DEAD_RECKONING_KALSHI_ENV", "prod").strip().lower()
    if env == "demo":
        rest = "https://external-api.demo.kalshi.co/trade-api/v2"
        ws = "wss://external-api-ws.demo.kalshi.co/trade-api/ws/v2"
    else:
        rest = os.getenv("DEAD_RECKONING_KALSHI_REST", "") or None
        ws = os.getenv("DEAD_RECKONING_KALSHI_WS", "") or None
    svc = TerminalService(signer=signer, kalshi_rest=rest, kalshi_ws=ws)
    fixture = os.getenv("DEAD_RECKONING_DEMO_FIXTURE", "").strip()
    if fixture:
        svc.load_fixture(fixture)
    return svc


def get_service() -> TerminalService:
    global _SERVICE
    if _SERVICE is None:
        _SERVICE = build_service_from_env()
    return _SERVICE


def set_service(svc: TerminalService | None) -> None:
    """Test hook: inject a service (e.g. one loaded from a fixture)."""
    global _SERVICE
    _SERVICE = svc
