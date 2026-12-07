#!/usr/bin/env python
"""Verify Kalshi V2 client signing + read-only endpoints (+ safe demo order round-trip).

READ-ONLY by default: ``GET /portfolio/balance`` and ``GET /markets?limit=1``.
``--allow-demo-order`` additionally places a 1-contract limit order at 1¢ on an
open demo market, verifies creation, and immediately cancels it — gated behind a
HARD demo-host check so a test order can never hit production.

Credentials come from ``KALSHI_ACCESS_KEY_ID`` + ``KALSHI_PRIVATE_KEY`` (never
printed). Signature headers and full key material are redacted from all output.
"""

from __future__ import annotations

import argparse
import os
import sys
from urllib.parse import urlparse

PROD_URL = "https://external-api.kalshi.com/trade-api/v2"
DEMO_URL = "https://demo-api.kalshi.co/trade-api/v2"


def is_demo_host(base_url: str) -> bool:
    """True only when the target host is Kalshi's demo environment."""
    host = (urlparse(base_url).hostname or "").lower()
    return "demo" in host and "kalshi" in host


def _redact(text: str, limit: int = 120) -> str:
    """Strip any private key / signature / full key-id material from a body."""
    text = str(text or "")
    for marker in ("-----BEGIN", "KALSHI-ACCESS-SIGNATURE", "KALSHI-ACCESS-KEY"):
        if marker in text:
            return "<redacted>"
    return text[:limit]


async def _signed_request(signer, method: str, full_path: str, url: str, *, json_body=None):
    import httpx

    # Sign the canonical path (query-stripped); the URL retains any query string.
    signed_path = full_path.split("?", 1)[0]
    headers = signer.sign(method, signed_path).headers
    if json_body is not None:
        headers["Content-Type"] = "application/json"
    async with httpx.AsyncClient(timeout=20) as cli:
        resp = await cli.request(method, url, headers=headers, json=json_body)
    return resp.status_code, resp.text


async def verify_read_only(base_url: str, signer) -> int:
    from btc_edge.connectors.kalshi_client import KalshiSigner  # noqa: F401

    checks = 0
    for path in ("/portfolio/balance", "/markets?limit=1"):
        full = "/trade-api/v2" + path
        status, text = await _signed_request(signer, "GET", full, f"{base_url}{path}")
        print(f"GET {path} -> {status}  {_redact(text)}")
        checks += 1 if status == 200 else 0
    return checks


async def demo_order_round_trip(base_url: str, signer) -> bool:
    """Place a 1-contract 1¢ limit order, verify, then cancel it. Demo ONLY."""
    from btc_edge.connectors.kalshi_client import build_kalshi_order_body

    # Find an open demo market.
    status, text = await _signed_request(
        signer, "GET", "/trade-api/v2/markets", f"{base_url}/markets?limit=1"
    )
    if status != 200:
        print(f"[demo-order] market lookup failed: HTTP {status}")
        return False
    import json

    markets = (json.loads(text) or {}).get("markets", [])
    if not markets:
        print("[demo-order] no open demo markets found")
        return False
    ticker = markets[0].get("ticker")
    if not ticker:
        print("[demo-order] no ticker on first market")
        return False

    import time

    cid = f"tk-verify-{int(time.time() * 1000)}"
    body = build_kalshi_order_body(
        ticker=ticker, side="yes", action="buy", count=1, price=0.01,
        order_type="limit", post_only=True, client_order_id=cid,
    )
    status, text = await _signed_request(
        signer, "POST", "/trade-api/v2/portfolio/events/orders",
        f"{base_url}/portfolio/events/orders", json_body=body,
    )
    print(f"[demo-order] POST order {ticker} -> {status}")
    if status not in (200, 201):
        print(f"[demo-order] create failed: {_redact(text)}")
        return False

    order = (json.loads(text) or {}).get("order") or (json.loads(text) or {})
    order_id = order.get("order_id")
    if not order_id:
        print("[demo-order] no order_id in ack; skipping cancel")
        return False

    status, text = await _signed_request(
        signer, "DELETE", f"/trade-api/v2/portfolio/orders/{order_id}",
        f"{base_url}/portfolio/orders/{order_id}",
    )
    print(f"[demo-order] DELETE {order_id} -> {status}")
    return status in (200, 204)


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--base-url", default=DEMO_URL,
                        help="Kalshi V2 base URL (default: demo)")
    parser.add_argument("--allow-demo-order", action="store_true",
                        help="place + cancel a 1-contract 1¢ demo order (demo host only)")
    args = parser.parse_args()

    key_id = os.getenv("KALSHI_ACCESS_KEY_ID", "").strip()
    pem = os.getenv("KALSHI_PRIVATE_KEY", "").strip()
    if not key_id or not pem:
        print("ERROR: set KALSHI_ACCESS_KEY_ID + KALSHI_PRIVATE_KEY", file=sys.stderr)
        return 2

    if args.allow_demo_order and not is_demo_host(args.base_url):
        print(
            f"ERROR: --allow-demo-order requires a Kalshi DEMO host; "
            f"refusing to place an order against {args.base_url}",
            file=sys.stderr,
        )
        return 3

    import asyncio

    from btc_edge.connectors.kalshi_client import KalshiSigner

    signer = KalshiSigner(key_id, pem)

    async def run() -> int:
        ok = await verify_read_only(args.base_url, signer)
        if args.allow_demo_order:
            trip = await demo_order_round_trip(args.base_url, signer)
            print(f"[demo-order] round-trip {'OK' if trip else 'FAILED'}")
            return 0 if (ok >= 2 and trip) else 1
        return 0 if ok >= 2 else 1

    return asyncio.run(run())


if __name__ == "__main__":
    sys.exit(main())
