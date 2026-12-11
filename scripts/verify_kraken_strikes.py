#!/usr/bin/env python
"""Standalone verifier for the Black Pearl vs. Kraken strike fetcher.

Runs the LIVE fetcher (Coinbase spot + Kalshi active strikes), prints the payload,
and asserts the anti-stale invariants so it can be used as a deployment gate:

  1. spot_price is a real positive number (or ``stale: true`` with a reason).
  2. window timestamps are consistent with the current clock when live.
  3. strikes are present and sorted, with ``strike_step`` inferred (when >1 strike).
  4. the ``stale`` flag is set correctly (never a silent previous-window strike).

Usage:
  python scripts/verify_kraken_strikes.py
  python scripts/verify_kraken_strikes.py --series KXBTCD
  python scripts/verify_kraken_strikes.py --json data/kraken_verify.json
"""

from __future__ import annotations

import argparse
import json
import sys
import time
from pathlib import Path

REPO = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO / "deploy" / "blackpearl_relay"))

from kraken_strikes import DEFAULT_SERIES, fetch_kraken_strikes  # noqa: E402


def _fail(reason: str) -> int:
    print(f"FAIL: {reason}")
    return 1


def main() -> int:
    ap = argparse.ArgumentParser(description="Verify the Kraken strike fetcher.")
    ap.add_argument("--series", default=DEFAULT_SERIES)
    ap.add_argument("--json", default=None, help="write the payload to this file")
    args = ap.parse_args()

    payload = fetch_kraken_strikes(args.series)
    print(json.dumps(payload, indent=2, default=str))

    now = time.time()
    spot = payload.get("spot_price")
    strikes = payload.get("strikes") or []
    stale = bool(payload.get("stale"))

    problems: list[str] = []

    # 1) spot
    if stale:
        print(f"STALE ({payload.get('stale_reason')}) — checks limited to structure.")
    else:
        if spot is None or float(spot) <= 0:
            problems.append("live payload missing a positive spot_price")
        close_ts = payload.get("window_close_ts")
        start_ts = payload.get("window_start_ts")
        if close_ts is None or start_ts is None:
            problems.append("live payload missing window timestamps")
        elif not (start_ts <= now < close_ts + 60):
            problems.append(
                f"window timestamps do not contain now (start={start_ts}, close={close_ts}, now={now})"
            )
        if not strikes:
            problems.append("live payload has no strikes")

    # 2) strikes sorted + step inferred
    vals = [float(r["strike"]) for r in strikes if r.get("strike") is not None]
    if vals != sorted(vals):
        problems.append("strikes are not sorted")
    if len(vals) >= 2 and payload.get("strike_step") is None:
        problems.append("strike_step not inferred from >=2 strikes")

    # 3) explicit stale_reason whenever stale
    if stale and not payload.get("stale_reason"):
        problems.append("stale=true without a stale_reason")

    if args.json:
        Path(args.json).parent.mkdir(parents=True, exist_ok=True)
        Path(args.json).write_text(json.dumps(payload, indent=2, default=str), encoding="utf-8")
        print(f"wrote {args.json}")

    if problems:
        for p in problems:
            print(f"  - {p}")
        return _fail("; ".join(problems))

    print(
        f"OK: spot={spot} strikes={len(strikes)} step={payload.get('strike_step')} "
        f"stale={stale} window={payload.get('window_ticker')}"
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
