#!/usr/bin/env python
"""Read-only Kalshi WebSocket smoke-check for Squid (auth + user-fills subscription).

Verifies, BEFORE restarting ``run_engine.py``, that the Kalshi API credentials in
``.env`` can authenticate a WebSocket session and subscribe to the user-fills
(private ``fill``) channel that ``SquidListener`` will consume.

Safety: places ZERO orders and writes ZERO rows to any database — it only opens a
WebSocket, subscribes, waits for the confirmation, and cleanly closes the socket.

Usage:
    python scripts/check_squid_ws.py
"""

from __future__ import annotations

import asyncio
import json
import os
import sys
import time

# Kalshi WebSocket v2 endpoints (see docs.kalshi.com -> Quick Start: WebSockets).
WS_URL_PROD = "wss://external-api-ws.kalshi.com/trade-api/ws/v2"
WS_URL_DEMO = "wss://external-api-ws.demo.kalshi.co/trade-api/ws/v2"
# The signing path (REST + WS share the same signature scheme).
WS_SIGN_PATH = "/trade-api/ws/v2"
# Kalshi's private channel that streams the account's OWN fills (user fills).
FILL_CHANNEL = "fill"
# Max seconds to wait for the ``subscribed`` confirmation.
SUBSCRIBE_TIMEOUT_SEC = 5.0


def _ws_url() -> str:
    override = os.getenv("KALSHI_WS_URL", "").strip()
    if override:
        return override
    demo = os.getenv("KALSHI_USE_DEMO", "").strip().lower() in ("1", "true", "yes", "on")
    return WS_URL_DEMO if demo else WS_URL_PROD


async def _run() -> int:
    from btc_edge.connectors.kalshi_client import build_kalshi_signer_from_env

    signer = build_kalshi_signer_from_env()
    if signer is None:
        print(
            "FAIL: missing Kalshi credentials "
            "(KALSHI_ACCESS_KEY_ID / KALSHI_PRIVATE_KEY in .env)"
        )
        return 1

    # Same auth headers the REST client uses; the WS handshake authenticates via
    # these KALSHI-ACCESS-* headers (signature over `ts + "GET" + path`).
    signed = signer.sign("GET", WS_SIGN_PATH)
    headers = dict(signed.headers)

    try:
        import websockets
    except ImportError:
        print("FAIL: 'websockets' package is not installed")
        return 1

    ws_url = _ws_url()
    print(f"Connecting to {ws_url} ...")

    try:
        async with websockets.connect(ws_url, additional_headers=headers, open_timeout=10) as ws:
            await ws.send(json.dumps({
                "id": 1,
                "cmd": "subscribe",
                "params": {"channels": [FILL_CHANNEL]},
            }))
            deadline = time.time() + SUBSCRIBE_TIMEOUT_SEC
            while time.time() < deadline:
                remaining = deadline - time.time()
                if remaining <= 0:
                    break
                try:
                    raw = await asyncio.wait_for(ws.recv(), timeout=remaining)
                except asyncio.TimeoutError:
                    break
                try:
                    data = json.loads(raw)
                except (ValueError, TypeError):
                    continue
                mtype = data.get("type") or data.get("cmd")
                if mtype == "subscribed":
                    print(
                        f"PASS: Squid Kalshi WS authenticated and subscribed to "
                        f"user_fills ({FILL_CHANNEL})"
                    )
                    return 0
                if mtype == "error":
                    print(f"FAIL: WS error: {json.dumps(data)}")
                    return 1
            print(f"FAIL: no 'subscribed' confirmation within {SUBSCRIBE_TIMEOUT_SEC:.0f}s")
            return 1
    except Exception as exc:  # noqa: BLE001 - report the exact transport error
        print(f"FAIL: {type(exc).__name__}: {exc}")
        return 1


if __name__ == "__main__":
    sys.exit(asyncio.run(_run()))
