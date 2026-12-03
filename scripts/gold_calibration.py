"""Task 4: price calibration of settled KXGOLD15M windows.

For each sampled window, fetch the market's own 1-minute YES-price candles and
read the price at t ~ 1, 5, 10 and 14 minutes after the open, plus the settled
outcome. Then test whether the price is CALIBRATED (does a 0.30 market resolve
YES 30% of the time?) and compute net EV per contract at the exact taker fee and
at the maker fee ($0).

The Bachelier FAIR VALUE needs the intra-window UNDERLYING (Pyth) path, which is
not reachable without an API key, so this script reports calibration instead of a
price-vs-fair-value series and says so explicitly in its output.
"""
from __future__ import annotations

import datetime as dt
import json
import sys
import time
import urllib.request
from collections import defaultdict
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from btc_edge.gold.gold_quant import (  # noqa: E402
    kalshi_fee_exact,
    wilson_interval,
    wilson_lower_bound,
)

BASE = "https://api.elections.kalshi.com/trade-api/v2"
BUCKETS = [(0.0, 0.1), (0.1, 0.2), (0.2, 0.3), (0.3, 0.4), (0.4, 0.5),
           (0.5, 0.6), (0.6, 0.7), (0.7, 0.8), (0.8, 0.9), (0.9, 1.01)]
TIMES = (1, 5, 10, 14)


def _get(url: str, tries: int = 4) -> dict:
    last: Exception | None = None
    for _ in range(tries):
        req = urllib.request.Request(url, headers={"Accept": "application/json",
                                                   "User-Agent": "audit/1.0"})
        try:
            with urllib.request.urlopen(req, timeout=45) as x:
                return json.loads(x.read().decode())
        except Exception as ex:  # noqa: BLE001
            last = ex
            if "429" in str(ex):
                time.sleep(3.0)
            else:
                break
    raise last if last else RuntimeError("no attempt")


def load_markets() -> list[dict]:
    raw = json.loads((ROOT / "data" / "gold_settled_markets.json").read_text(encoding="utf-8"))
    out = []
    for m in raw:
        if m.get("expiration_value") in (None, "") or m.get("floor_strike") in (None, ""):
            continue
        out.append({
            "ticker": m["ticker"],
            "open": dt.datetime.fromisoformat(m["open_time"].replace("Z", "+00:00")),
            "close": dt.datetime.fromisoformat(m["close_time"].replace("Z", "+00:00")),
            "result": m.get("result"),
            "ev": float(m["expiration_value"]),
            "fs": float(m["floor_strike"]),
        })
    out.sort(key=lambda r: r["close"])
    return out


def _chunks(markets: list[dict], batch: int = 5) -> list[list[dict]]:
    """Group consecutive markets, never spanning a time gap (400s come from wide ranges)."""
    out: list[list[dict]] = []
    cur: list[dict] = []
    for m in markets:
        if cur and ((m["open"] - cur[-1]["close"]).total_seconds() > 900 or len(cur) >= batch):
            out.append(cur)
            cur = []
        cur.append(m)
    if cur:
        out.append(cur)
    return out


def fetch_prices(markets: list[dict], batch: int = 5) -> dict[str, dict[int, float]]:
    prices: dict[str, dict[int, float]] = {}
    groups = _chunks(markets, batch)
    for gi, chunk in enumerate(groups):
        tickers = ",".join(m["ticker"] for m in chunk)
        start = int(chunk[0]["open"].timestamp())
        end = int(chunk[-1]["close"].timestamp()) + 120
        url = (f"{BASE}/markets/candlesticks?market_tickers={tickers}"
               f"&start_ts={start}&end_ts={end}&period_interval=1")
        try:
            data = _get(url)
        except Exception as ex:  # noqa: BLE001
            print(f"  group {gi}/{len(groups)} failed: {type(ex).__name__} {str(ex)[:80]}")
            continue
        for mk in data.get("markets", []):
            tk = mk["market_ticker"]
            meta = next((m for m in chunk if m["ticker"] == tk), None)
            if meta is None:
                continue
            series: dict[int, float] = {}
            for c in mk.get("candlesticks", []):
                ts = dt.datetime.fromtimestamp(c["end_period_ts"], dt.UTC)
                off = int((ts - meta["open"]).total_seconds() // 60)
                px = c.get("price", {}).get("close_dollars")
                if off in TIMES and px is not None:
                    series[off] = float(px)
            if series:
                prices[tk] = series
        time.sleep(0.15)
        if gi % 40 == 0:
            print(f"  group {gi}/{len(groups)}  series={len(prices)}")
    return prices


def bucket_of(p: float) -> tuple[float, float] | None:
    for lo, hi in BUCKETS:
        if lo <= p < hi:
            return (lo, hi)
    return None


def main() -> None:
    markets = load_markets()[::5]  # every 5th window -> ~870 windows
    print(f"sampled {len(markets)} settled windows")
    prices = fetch_prices(markets)
    print(f"got candle series for {len(prices)} windows\n")
    by_ticker = {m["ticker"]: m for m in markets}

    for t in TIMES:
        cells: dict[tuple[float, float], list[tuple[float, int]]] = defaultdict(list)
        for tk, series in prices.items():
            if t not in series:
                continue
            b = bucket_of(series[t])
            if b is None:
                continue
            cells[b].append((series[t], 1 if by_ticker[tk]["result"] == "yes" else 0))
        print("=" * 92)
        print(f"PRICE CALIBRATION at t = {t} min")
        print(f"{'bucket':>12} {'n':>6} {'mean px':>9} {'realised':>9} {'gap':>8}"
              f" {'EV taker':>10} {'EV maker':>10}")
        for b in BUCKETS:
            rows = cells.get(b, [])
            if len(rows) < 20:
                continue
            n = len(rows)
            mean_px = sum(p for p, _ in rows) / n
            wins = sum(y for _, y in rows)
            freq = wins / n
            lo, hi = wilson_interval(wins, n)
            lb = wilson_lower_bound(wins, n)
            fee = kalshi_fee_exact(mean_px, 1.0)
            ev_t = freq - mean_px - fee
            ev_m = freq - mean_px
            ev_m_ci = (lo - mean_px, hi - mean_px)
            lb_maker = lb - mean_px
            flag = "EDGE" if lb_maker > 0 else ""
            print(f"  [{b[0]:.1f},{b[1]:.1f}) {n:>5} {mean_px:>8.4f} {freq:>8.4f}"
                  f" {freq - mean_px:>+8.4f} {ev_t:>+9.4f} {ev_m:>+9.4f}"
                  f"  makerCI=[{ev_m_ci[0]:+.3f},{ev_m_ci[1]:+.3f}]"
                  f"  lb95={lb_maker:+.4f} {flag}")
    print("\nNOTE: a 'gap' column near 0 means the market is calibrated. The Bachelier")
    print("      fair value cannot be computed without the intra-window Pyth path;")
    print("      the recorder in Task 6 is the fix, and until it runs the fair value")
    print("      is only known to be exactly 0.50 at t=0 (spot == strike == prior close).")


if __name__ == "__main__":
    main()
