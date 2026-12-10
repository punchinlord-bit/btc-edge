"""FastAPI routes for the Dead Reckoning Terminal (read-only).

REST (all behind the dashboard's existing ``require_auth`` / X-API-Key):
  GET /api/dead-reckoning/snapshot
  GET /api/dead-reckoning/candles?source=BRTI|COINBASE&interval=15&since=<epoch s>
  GET /api/dead-reckoning/contract-prices?ticker=KXBTC15M-...
  GET /api/dead-reckoning/ledger
  GET /api/dead-reckoning/lead-lag?basis=event|receipt
WebSocket (``?key=`` must match DASHBOARD_API_KEY when set, like /ws/telemetry):
  /ws/dead-reckoning
Page:
  GET /terminal

There is deliberately no POST/PUT/DELETE route: the terminal cannot trade.
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import os
from collections.abc import Callable
from pathlib import Path
from typing import Annotated, Any

from fastapi import APIRouter, Depends, HTTPException, Query, WebSocket, WebSocketDisconnect
from fastapi.responses import HTMLResponse, JSONResponse

from btc_edge.dead_reckoning.candles import INTERVALS
from btc_edge.dead_reckoning.service import TerminalService, get_service

TEMPLATE = Path(__file__).resolve().parent.parent / "web" / "templates" / "terminal.html"
CHART_TEMPLATE = TEMPLATE.with_name("terminal_chart.html")


async def _service() -> TerminalService:
    svc = get_service()
    if not svc.started and svc.mode != "DEMO":
        await svc.start()
    return svc


Svc = Annotated[TerminalService, Depends(_service)]


def create_dead_reckoning_router(
    require_auth: Callable[..., Any], expected_key: Callable[[], str]
) -> APIRouter:
    router = APIRouter()
    auth = [Depends(require_auth)]

    @router.get("/terminal", response_class=HTMLResponse, include_in_schema=False)
    def terminal_page() -> HTMLResponse:
        return HTMLResponse(TEMPLATE.read_text(encoding="utf-8"), headers={"Cache-Control": "no-store"})

    @router.get("/terminal/chart", response_class=HTMLResponse, include_in_schema=False)
    def terminal_chart_page() -> HTMLResponse:
        """Chart-only view of the active contract, for embedding (iframe / OBS browser source)."""
        return HTMLResponse(CHART_TEMPLATE.read_text(encoding="utf-8"), headers={"Cache-Control": "no-store"})

    @router.get("/api/dead-reckoning/snapshot", dependencies=auth)
    async def snapshot(svc: Svc) -> JSONResponse:
        return JSONResponse(svc.snapshot())

    @router.get("/api/dead-reckoning/candles", dependencies=auth)
    async def candles(
        svc: Svc,
        source: str = Query("BRTI"),
        interval: int = Query(15),
        since: int | None = Query(None),
    ) -> JSONResponse:
        if interval not in INTERVALS:
            raise HTTPException(400, f"interval must be one of {list(INTERVALS)}")
        try:
            return JSONResponse(svc.candles(source, interval, since_s=since))
        except ValueError as exc:
            raise HTTPException(400, str(exc)) from exc

    @router.get("/api/dead-reckoning/contract-prices", dependencies=auth)
    async def contract_prices(
        svc: Svc, ticker: str = Query(..., min_length=3, max_length=64)
    ) -> JSONResponse:
        if not ticker.startswith("KXBTC15M"):
            raise HTTPException(400, "only KXBTC15M contracts are supported")
        return JSONResponse(svc.contract_prices(ticker))

    @router.get("/api/dead-reckoning/ledger", dependencies=auth)
    async def ledger(svc: Svc) -> JSONResponse:
        return JSONResponse(svc.ledger())

    @router.get("/api/dead-reckoning/lead-lag", dependencies=auth)
    async def lead_lag(svc: Svc, basis: str = Query("event")) -> JSONResponse:
        if basis not in ("event", "receipt"):
            raise HTTPException(400, "basis must be event or receipt")
        return JSONResponse(svc.lead_lag_result(basis))

    @router.websocket("/ws/dead-reckoning")
    async def ws_terminal(ws: WebSocket, key: str | None = None) -> None:
        expected = expected_key()
        if expected and key != expected:
            await ws.close(code=1008)
            return
        await ws.accept()
        svc = await _service()
        sub: dict[str, Any] = {"source": "BRTI", "interval": 15, "overlay": True, "ticker": None}
        sent_seq: dict[tuple[str, int], int] = {}
        sent_quote_t: dict[str, int] = {}

        async def reader() -> None:
            while True:
                raw = await ws.receive_text()
                try:
                    msg = json.loads(raw)
                except ValueError:
                    continue
                if msg.get("op") == "subscribe":
                    src = str(msg.get("source", "BRTI")).upper()
                    iv = int(msg.get("interval", 15))
                    if src in ("BRTI", "COINBASE") and iv in INTERVALS:
                        sub.update(source=src, interval=iv, overlay=bool(msg.get("overlay", True)))
                    t = msg.get("ticker")
                    sub["ticker"] = t if isinstance(t, str) and t.startswith("KXBTC15M") else None
                    sent_seq.clear()
                    sent_quote_t.clear()
                    # Resume from the seq the client's REST history load returned,
                    # so nothing updated in between is missed.
                    seqs = msg.get("seqs") if isinstance(msg.get("seqs"), dict) else {}
                    for s_name, s_val in seqs.items():
                        if str(s_name).upper() in ("BRTI", "COINBASE") and isinstance(s_val, int):
                            sent_seq[(str(s_name).upper(), sub["interval"])] = s_val
                    q_t = msg.get("quotesAfter")
                    if isinstance(q_t, int) and sub["ticker"]:
                        sent_quote_t[sub["ticker"]] = q_t

        reader_task = asyncio.create_task(reader())
        tick = 0
        try:
            while True:
                if reader_task.done():
                    break
                sources = [sub["source"]]
                if sub["overlay"] and "COINBASE" not in sources:
                    sources.append("COINBASE")
                for src in sources:
                    k = (src, sub["interval"])
                    after = sent_seq.get(k)
                    if after is None:
                        sent_seq[k] = svc.book.seq
                        continue  # client loads history over REST, then streams deltas
                    if svc.book.seq > after:
                        data = svc.candles(src, sub["interval"], after_seq=after)
                        sent_seq[k] = data["seq"]
                        if data["candles"]:
                            await ws.send_json(
                                {
                                    "type": "candles",
                                    "source": data["source"],
                                    "interval": data["interval"],
                                    "candles": data["candles"],
                                }
                            )
                ticker = sub["ticker"] or svc.contracts.active_ticker
                if ticker:
                    pts = svc.contracts.quote_history(ticker)
                    last_t = sent_quote_t.get(ticker)
                    if last_t is None:
                        sent_quote_t[ticker] = pts[-1]["t"] if pts else 0
                    else:
                        new = [p for p in pts if p["t"] > last_t]
                        if new:
                            sent_quote_t[ticker] = new[-1]["t"]
                            await ws.send_json({"type": "quotes", "ticker": ticker, "points": new})
                if tick % 2 == 0:
                    await ws.send_json({"type": "snapshot", "data": svc.snapshot()})
                tick += 1
                await asyncio.sleep(0.25)
        except (WebSocketDisconnect, RuntimeError):
            pass
        finally:
            reader_task.cancel()
            with contextlib.suppress(asyncio.CancelledError, Exception):
                await reader_task

    return router


def default_expected_key(settings_key: str = "") -> Callable[[], str]:
    return lambda: os.getenv("DASHBOARD_API_KEY", "") or settings_key
