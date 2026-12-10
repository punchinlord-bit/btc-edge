"""Deterministic TEST fixtures for the Dead Reckoning Terminal.

Everything produced here is synthetic test data generated from a fixed seed.
It exists only for automated tests and for the clearly-labelled DEMO mode
(``DEAD_RECKONING_DEMO_FIXTURE``) used for layout screenshots. It is never
loaded in normal operation and every feed is marked DEMO when it is.

Usage (write a DEMO fixture anchored to the current time):
    python tests/dead_reckoning/fixture_builder.py data/dead_reckoning_demo.json
"""

from __future__ import annotations

import json
import random
import sys
import time
from datetime import UTC, datetime
from typing import Any

WINDOW_MS = 900_000


def iso(ms: int) -> str:
    return datetime.fromtimestamp(ms / 1000, tz=UTC).isoformat().replace("+00:00", "Z")


def ticker_for(close_ms: int) -> str:
    # Kalshi ticker times are US Eastern; tests only need a unique, well-formed id.
    dt = datetime.fromtimestamp(close_ms / 1000, tz=UTC)
    return f"KXBTC15M-{dt:%y%b%d%H%M}".upper() + f"-{dt:%M}"


def market(
    open_ms: int,
    close_ms: int,
    *,
    status: str,
    strike: float | None,
    yes_bid: str | None = None,
    yes_ask: str | None = None,
    last: str | None = None,
    volume: str = "0.00",
    result: str = "",
    expiration_value: str = "",
) -> dict[str, Any]:
    no_bid = None if yes_ask is None else f"{1 - float(yes_ask):.4f}"
    no_ask = None if yes_bid is None else f"{1 - float(yes_bid):.4f}"
    t = ticker_for(close_ms)
    return {
        "ticker": t,
        "event_ticker": t.rsplit("-", 1)[0],
        "title": "BTC price up in next 15 mins?",
        "status": status,
        "open_time": iso(open_ms),
        "close_time": iso(close_ms),
        "expected_expiration_time": iso(close_ms + 60_000),
        "latest_expiration_time": iso(close_ms + 7 * 86_400_000),
        "floor_strike": strike,
        "strike_type": "greater_or_equal",
        "yes_bid_dollars": yes_bid,
        "yes_ask_dollars": yes_ask,
        "no_bid_dollars": no_bid,
        "no_ask_dollars": no_ask,
        "last_price_dollars": last,
        "yes_bid_size_fp": "120.00" if yes_bid else None,
        "yes_ask_size_fp": "85.00" if yes_ask else None,
        "volume_fp": volume,
        "open_interest_fp": "1500.00",
        "result": result,
        "expiration_value": expiration_value,
        "rules_primary": "TEST FIXTURE — not a real market.",
        "updated_time": iso(open_ms),
    }


def build(now_ms: int, *, seed: int = 7, history_s: int = 3000) -> dict[str, Any]:
    rng = random.Random(seed)
    now_s = now_ms // 1000
    start_s = now_s - history_s
    # Random walk for a synthetic index (1 Hz) and a "coinbase" that leads by 2 s.
    price = 91_250.0
    path: list[float] = []
    for i in range(history_s + 5):
        price += rng.gauss(0, 6.0)
        if i == history_s - 40:  # one synthetic shock so surge markers/alerts are exercised
            price += 140.0
        path.append(round(price, 2))
    brti: list[list[Any]] = []
    for i in range(history_s):
        t = (start_s + i) * 1000 + 120
        v = path[i]
        window = path[max(0, i - 60) : i] or [v]
        avg60 = {
            "value": f"{sum(window) / len(window):.8f}",
            "window_size": len(window),
            "window_start_ts_ms": t - 60_000,
            "window_end_ts_exclusive": t,
        }
        brti.append([t, t + 180, f"{v:.2f}", avg60])
    coinbase: list[list[Any]] = []
    tid = 900_000_000
    for i in range(history_s):
        for k in range(3):
            tid += 1
            t = (start_s + i) * 1000 + 100 + k * 300
            lead = path[min(len(path) - 1, i + 2)]
            p = round(lead + rng.gauss(0, 1.5), 2)
            coinbase.append([t, t + 60, f"{p:.2f}", f"{rng.uniform(0.001, 0.4):.6f}", str(tid)])
    cur_open = (now_ms // WINDOW_MS) * WINDOW_MS
    markets = []
    quotes = []
    for back in range(3, 0, -1):
        o = cur_open - back * WINDOW_MS
        c = o + WINDOW_MS
        idx_o = max(0, (o // 1000) - 60 - start_s)
        idx_c = max(0, (c // 1000) - 60 - start_s)
        strike = round(sum(path[idx_o : idx_o + 60]) / 60, 2)
        final = round(sum(path[idx_c : idx_c + 60]) / 60, 2)
        res = "yes" if final >= strike else "no"
        markets.append(
            market(
                o,
                c,
                status="finalized",
                strike=strike,
                result=res,
                expiration_value=f"{final:.2f}",
                volume="48210.00",
                last="0.99" if res == "yes" else "0.01",
            )
        )
    idx = max(0, (cur_open // 1000) - 60 - start_s)
    strike = round(sum(path[idx : idx + 60]) / 60, 2)
    for i in range(0, int((now_ms - cur_open) / 1000), 2):
        t = cur_open + i * 1000
        j = (t // 1000) - start_s
        dist = path[min(len(path) - 1, j)] - strike
        p = max(0.02, min(0.98, 0.5 + dist / 400))
        quotes.append(
            {
                "t": t,
                "market": market(
                    cur_open,
                    cur_open + WINDOW_MS,
                    status="active",
                    strike=strike,
                    yes_bid=f"{p - 0.01:.2f}",
                    yes_ask=f"{p + 0.01:.2f}",
                    last=f"{p:.2f}",
                    volume=f"{1000 + i * 37}.00",
                ),
            }
        )
    active = (
        quotes[-1]["market"]
        if quotes
        else market(cur_open, cur_open + WINDOW_MS, status="active", strike=strike)
    )
    markets.append(active)
    markets.append(market(cur_open + WINDOW_MS, cur_open + 2 * WINDOW_MS, status="initialized", strike=None))
    book = {
        "ticker": active["ticker"],
        "t": now_ms,
        "payload": {
            "orderbook_fp": {
                "yes_dollars": [
                    ["0.4800", "120.00"],
                    ["0.4700", "300.00"],
                    ["0.4500", "900.00"],
                    ["0.4000", "50.00"],
                ],
                "no_dollars": [["0.5000", "12.00"], ["0.4900", "260.00"], ["0.4600", "410.00"]],
            }
        },
    }
    last_cb = coinbase[-1]
    return {
        "_comment": "SYNTHETIC TEST FIXTURE — deterministic seed; not market data.",
        "fixtureNowMs": now_ms,
        "markets": markets,
        "quotes": quotes,
        "book": book,
        "brti": brti,
        "coinbase": coinbase,
        "coinbaseTop": [
            int(last_cb[0]),
            int(last_cb[1]),
            f"{float(last_cb[2]) - 0.01:.2f}",
            f"{float(last_cb[2]) + 0.01:.2f}",
            "0.52",
            "0.31",
        ],
    }


if __name__ == "__main__":
    out = sys.argv[1] if len(sys.argv) > 1 else "dead_reckoning_demo.json"
    with open(out, "w", encoding="utf-8") as fh:
        json.dump(build(int(time.time() * 1000)), fh)
    print(out)
