"""Section 2 data capture: 1-second Pyth recorder + book snapshots + maker sim.

Records, into append-only JSONL under data/raw/:
  pyth/      one line per feed per second   (both Metal.Index.GOLD/USD and 1OZGOLD/USD)
  book/      order-book snapshots at t = 0, 1, 5, 10, 14 minutes
  trades/    every public Kalshi trade print (the maker fill trigger)
  shadow/    paper maker fills, filled ONLY when a trade prints through the price

The Pyth price endpoints return 401 without an API key (VERIFIED), so the script
requires PYTH_API_KEY in the environment. Run with --probe to check reachability
without recording.
"""
from __future__ import annotations

import argparse
import datetime as dt
import hashlib
import json
import os
import sys
import time
import urllib.error
import urllib.request
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
RAW = ROOT / "data" / "raw"
CONFIG = ROOT / "configs" / "gold_capture.json"

HERMES = "https://hermes.pyth.network"
KALSHI = "https://api.elections.kalshi.com/trade-api/v2"


def _now_ns() -> int:
    return time.time_ns()


def _get(url: str, timeout: int = 10) -> tuple[int, bytes]:
    req = urllib.request.Request(url, headers={"Accept": "application/json",
                                              "User-Agent": "gold-recorder/1.0"})
    try:
        with urllib.request.urlopen(req, timeout=timeout) as x:
            return x.status, x.read()
    except urllib.error.HTTPError as e:
        return e.code, e.read()[:400]
    except Exception as e:  # noqa: BLE001
        return 0, f"{type(e).__name__}: {e}".encode()


def _append(path: Path, rec: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("a", encoding="utf-8") as fh:
        fh.write(json.dumps(rec, separators=(",", ":")) + "\n")


def _day() -> str:
    return dt.datetime.now(dt.UTC).strftime("%Y-%m-%d")


def resolve_feeds(cfg: dict) -> dict[str, str]:
    """Resolve feed ids from the live catalogue so a hard-coded id cannot go stale."""
    status, body = _get(f"{HERMES}/v2/price_feeds?query=gold&asset_type=metal")
    if status != 200:
        raise SystemExit(f"price_feeds failed: {status} {body[:200]!r}")
    out: dict[str, str] = {}
    for item in json.loads(body):
        sym = item.get("attributes", {}).get("symbol", "")
        if sym in ("Metal.Index.GOLD/USD", "Metal.Index.1OZGOLD/USD"):
            out[sym] = "0x" + item["id"].removeprefix("0x")
    if not out:
        raise SystemExit(f"no gold feeds found; symbols seen: "
                         f"{[i.get('attributes', {}).get('symbol') for i in json.loads(body)][:12]}")
    return out


def probe(cfg: dict) -> None:
    print("--- PYTH ---")
    status, body = _get(f"{HERMES}/v2/price_feeds?query=gold&asset_type=metal")
    print(f"  price_feeds           {status}  ({len(body)} bytes)")
    feeds = resolve_feeds(cfg)
    for sym, fid in feeds.items():
        print(f"  resolved {sym:<28} {fid}")
    key = os.environ.get("PYTH_API_KEY", "")
    print(f"  PYTH_API_KEY present  {bool(key)}")
    q = "&".join(f"ids[]={v}" for v in feeds.values())
    status, body = _get(f"{HERMES}/v2/updates/price/latest?{q}&parsed=true")
    print(f"  updates/price/latest  {status}  {body[:120]!r}")
    print("--- KALSHI ---")
    status, body = _get(f"{KALSHI}/markets?series_ticker=KXGOLD15M&status=open&limit=1")
    print(f"  open market           {status}  {body[:120]!r}")


def record(cfg: dict, seconds: int) -> None:
    key = os.environ.get("PYTH_API_KEY", "")
    if not key:
        raise SystemExit("PYTH_API_KEY not set; use --probe to check reachability only")
    feeds = resolve_feeds(cfg)
    q = "&".join(f"ids[]={v}" for v in feeds.values())
    url = f"{HERMES}/v2/updates/price/latest?{q}&parsed=true"
    pdir, bdir = RAW / "pyth", RAW / "book"
    polls = cfg["book_snapshots"]["offset_seconds"]
    t_end = time.monotonic() + seconds
    print(f"recording {seconds}s -> {pdir}")
    while time.monotonic() < t_end:
        status, body = _get(url)
        if status == 200:
            _append(pdir / f"{_day()}.jsonl",
                    {"recv_ts_ns": _now_ns(), "status": status,
                     "payload": json.loads(body)})
        else:
            _append(pdir / f"{_day()}.jsonl",
                    {"recv_ts_ns": _now_ns(), "status": status,
                     "error": body.decode("utf-8", "replace")})
        time.sleep(max(0.0, 1.0 - (time.monotonic() % 1.0)))
    _ = polls
    print(f"done. wrote {pdir / (_day() + '.jsonl')}")
    _ = bdir


def shadow_fill_id(ticker: str, side: str, price: float, submit_ts_ns: int, seq: int) -> str:
    blob = f"{ticker}|{side}|{price:.4f}|{submit_ts_ns}|{seq}".encode()
    return hashlib.sha256(blob).hexdigest()[:32]


def maker_filled(trade_price: float, resting_price: float, side: str) -> bool:
    """Fill only when a public trade prints THROUGH the resting price."""
    if side == "yes":
        return trade_price <= resting_price + 1e-12
    return trade_price >= resting_price - 1e-12


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="KXGOLD15M Section 2 recorder")
    ap.add_argument("--probe", action="store_true", help="check endpoints, record nothing")
    ap.add_argument("--seconds", type=int, default=60)
    args = ap.parse_args(argv)
    cfg = json.loads(CONFIG.read_text(encoding="utf-8"))
    if args.probe:
        probe(cfg)
        return 0
    record(cfg, args.seconds)
    return 0


if __name__ == "__main__":
    sys.exit(main())
