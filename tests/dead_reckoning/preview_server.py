"""DEV-ONLY layout preview: serves the terminal against the deterministic DEMO fixture.

Uses plain Starlette (FastAPI's foundation) so the page can be rendered for
screenshots on a machine without the full engine. Every feed shows DEMO and the
page displays the DEMO banner. Never used in production.

    python tests/dead_reckoning/preview_server.py --port 8765
"""

from __future__ import annotations

import argparse
import asyncio
import json
import sys
import tempfile
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "src"))
sys.path.insert(0, str(Path(__file__).resolve().parent))

from fixture_builder import build  # noqa: E402
from starlette.applications import Starlette  # noqa: E402
from starlette.responses import HTMLResponse, JSONResponse  # noqa: E402
from starlette.routing import Mount, Route, WebSocketRoute  # noqa: E402
from starlette.staticfiles import StaticFiles  # noqa: E402

from btc_edge.dead_reckoning.service import TerminalService  # noqa: E402

WEB = ROOT / "src" / "btc_edge" / "web"


def make_app(offset_s: int = 0) -> Starlette:
    now = int(time.time() * 1000) + offset_s * 1000
    fx = Path(tempfile.gettempdir()) / "dead_reckoning_preview_fixture.json"
    fx.write_text(json.dumps(build(now)), encoding="utf-8")
    svc = TerminalService()
    svc.load_fixture(fx)

    async def page(_):
        return HTMLResponse((WEB / "templates" / "terminal.html").read_text(encoding="utf-8"))

    async def chart_page(_):
        return HTMLResponse((WEB / "templates" / "terminal_chart.html").read_text(encoding="utf-8"))

    async def snapshot(_):
        return JSONResponse(svc.snapshot())

    async def candles(req):
        q = req.query_params
        since = q.get("since")
        return JSONResponse(
            svc.candles(
                q.get("source", "BRTI"), int(q.get("interval", 15)), since_s=int(since) if since else None
            )
        )

    async def prices(req):
        return JSONResponse(svc.contract_prices(req.query_params["ticker"]))

    async def ledger(_):
        return JSONResponse(svc.ledger())

    async def leadlag(req):
        return JSONResponse(svc.lead_lag_result(req.query_params.get("basis", "event")))

    async def ws(sock):
        await sock.accept()
        try:
            while True:
                await sock.send_json({"type": "snapshot", "data": svc.snapshot()})
                await asyncio.sleep(0.5)
        except Exception:  # noqa: BLE001
            return

    return Starlette(
        routes=[
            Route("/terminal", page),
            Route("/terminal/chart", chart_page),
            Route("/api/dead-reckoning/snapshot", snapshot),
            Route("/api/dead-reckoning/candles", candles),
            Route("/api/dead-reckoning/contract-prices", prices),
            Route("/api/dead-reckoning/ledger", ledger),
            Route("/api/dead-reckoning/lead-lag", leadlag),
            WebSocketRoute("/ws/dead-reckoning", ws),
            Mount("/static", StaticFiles(directory=str(WEB / "static")), name="static"),
        ]
    )


if __name__ == "__main__":
    import uvicorn

    ap = argparse.ArgumentParser()
    ap.add_argument("--port", type=int, default=8765)
    args = ap.parse_args()
    uvicorn.run(make_app(), host="127.0.0.1", port=args.port, log_level="warning")
