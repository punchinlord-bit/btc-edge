"""Verify the Kalshi V2 order-placement migration (HTTP 410 fix).

Run:  python test_kalshi_v2_order.py          # safe: offline mapping + signed GET
      python test_kalshi_v2_order.py --live   # additionally places a $0.01 real order

The legacy ``POST /portfolio/orders`` endpoint is deprecated (HTTP 410). This script
proves the client now targets the V2 ``POST /portfolio/events/orders`` endpoint with
the single-book bid/ask + fixed-point string schema, and (optionally) places a real
minimum-size order to confirm a 201 (not 410).
"""

from __future__ import annotations

import asyncio
import sys

from dotenv import load_dotenv

load_dotenv()  # load .env into os.environ before importing btc_edge

from btc_edge.config import load_settings  # noqa: E402
from btc_edge.connectors.kalshi_client import (  # noqa: E402
    KalshiClient,
    build_kalshi_order_body,
    build_kalshi_signer_from_env,
)


def test_1_v2_payload_mapping() -> None:
    """The V2 schema: side in {bid, ask}, count/price as fixed-point STRINGS."""
    # yes + buy -> bid @ YES price
    b = build_kalshi_order_body("KXBTC15M", "yes", "buy", 2, 0.58)
    assert b["side"] == "bid", b
    assert b["count"] == "2.00", b
    assert b["price"] == "0.5800", b
    assert "yes_price" not in b and "no_price" not in b and "action" not in b, b

    # no + buy -> ask @ (1 - NO price)
    b = build_kalshi_order_body("KXBTC15M", "no", "buy", 1, 0.44)
    assert b["side"] == "ask", b
    assert b["price"] == "0.5600", b

    # no + sell -> bid @ (1 - NO price)
    b = build_kalshi_order_body("KXBTC15M", "no", "sell", 1, 0.44)
    assert b["side"] == "bid", b
    assert b["price"] == "0.5600", b
    print("  V2 payload mapping OK (bid/ask + string count/price)")


async def test_2_endpoint_path() -> None:
    """``place_order`` targets ``POST /portfolio/events/orders`` (V2), not the legacy path."""
    captured: dict[str, str] = {}

    class _Capture(KalshiClient):
        async def _request(self, method, path, *, params=None, json_body=None):
            captured["method"] = method
            captured["path"] = path
            return {"order": {"order_id": "x", "filled_count": 1, "status": "executed"}}

    client = _Capture(signer=None, base_url="https://external-api.kalshi.com/trade-api/v2")
    await client.place_order("KXBTC15M", "yes", "buy", 1, 0.50)
    assert captured["method"] == "POST", captured
    assert captured["path"] == "/portfolio/events/orders", captured
    print(f"  endpoint path OK: {captured['method']} {captured['path']}")


async def test_3_signed_get() -> None:
    """A signed GET proves credentials work and returns 200 (no 410)."""
    settings = load_settings()
    signer = build_kalshi_signer_from_env()
    if signer is None:
        print("  SKIP signed GET: no KALSHI credentials in env")
        return
    client = KalshiClient(signer=signer, base_url=settings.kalshi.active_base_url)
    markets = await client.get_series_markets("KXBTC15M")
    n = len(markets)
    assert n > 0, "expected KXBTC15M markets"
    print(f"  signed GET /markets OK ({n} KXBTC15M markets, HTTP 200)")


async def test_4_live_min_order() -> None:
    """Place a real $0.01 order on the current KXBTC15M market (requires --live)."""
    settings = load_settings()
    signer = build_kalshi_signer_from_env()
    if signer is None:
        raise SystemExit("no KALSHI credentials")
    client = KalshiClient(signer=signer, base_url=settings.kalshi.active_base_url)
    markets = await client.get_series_markets("KXBTC15M")
    active = [m for m in markets if m.get("ticker")]
    if not active:
        raise SystemExit("no active KXBTC15M market to test against")
    ticker = active[0]["ticker"]
    resp = await client.place_order(ticker, "yes", "buy", 1, 0.01, order_type="limit", post_only=True)
    order = resp.get("order") or resp
    oid = order.get("order_id")
    print(f"  LIVE order placed: ticker={ticker} order_id={oid} resp_keys={sorted(resp.keys())}")
    if oid:
        await client.cancel_order(oid)
        print(f"  canceled test order {oid}")


async def _run(live: bool) -> int:
    failures = 0
    tests = [("test_1_v2_payload_mapping", test_1_v2_payload_mapping)]
    async_tests = [("test_2_endpoint_path", test_2_endpoint_path), ("test_3_signed_get", test_3_signed_get)]
    if live:
        async_tests.append(("test_4_live_min_order", test_4_live_min_order))

    for name, fn in tests:
        try:
            print(f"\n== {name} ==")
            fn()
            print(f"PASS {name}")
        except Exception as exc:  # noqa: BLE001
            failures += 1
            print(f"FAIL {name}: {exc!r}")
    for name, fn in async_tests:
        try:
            print(f"\n== {name} ==")
            await fn()
            print(f"PASS {name}")
        except Exception as exc:  # noqa: BLE001
            failures += 1
            print(f"FAIL {name}: {exc!r}")
    print(f"\n{len(tests) + len(async_tests) - failures} passed, {failures} failed")
    return 1 if failures else 0


if __name__ == "__main__":
    sys.exit(asyncio.run(_run("--live" in sys.argv)))
