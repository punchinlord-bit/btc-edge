#!/usr/bin/env python
"""Deterministic historical replay of the brain's resolved windows.

Reads the months of data already on disk (``data/brain_dataset.db``) and replays
the Shark entry pipeline over every resolved window to answer, with REAL numbers:

* per-asset historical win rate, Brier score, and net fee-adjusted EV;
* the realized win-rate and EV as a function of the raw edge
  (``raw_prob - market_mid``), so ``min_calibrated_edge`` / ``w_base`` can be
  tuned from data instead of guessed.

Entry is approximated with ``ask = market_mid`` (the half-spread is not persisted
in ``window_snapshots``); the Kalshi parabolic taker fee is charged on top, so the
reported EV is a (slightly optimistic) upper bound of the real net edge.
"""

from __future__ import annotations

import math
import sqlite3
import sys
from collections import defaultdict

DB = "data/brain_dataset.db"

# Kalshi V2 taker fee (parabolic, capped) — mirrors calibration.estimate_taker_fee.
KALSHI_FEE_COEFF = 0.07
KALSHI_FEE_CAP = 0.02


def taker_fee(price: float) -> float:
    return min(KALSHI_FEE_COEFF * price * (1.0 - price), KALSHI_FEE_CAP)


def load_rows() -> list[tuple[str, str, float, float, int]]:
    con = sqlite3.connect(f"file:{DB}?mode=ro", uri=True)
    rows = con.execute(
        """
        SELECT s.asset, s.venue, s.raw_prob, s.market_mid, o.outcome
        FROM window_snapshots s
        JOIN window_outcomes o
          ON o.window_id = s.window_id AND o.asset = s.asset AND o.venue = s.venue
        WHERE s.raw_prob IS NOT NULL AND s.market_mid IS NOT NULL
        """
    ).fetchall()
    con.close()
    return rows


def clamp(p: float) -> float:
    return min(1.0 - 1e-4, max(1e-4, p))


def main() -> int:
    rows = load_rows()
    print(f"loaded {len(rows)} resolved windows with raw_prob + market_mid\n")

    # --- per-asset headline ---------------------------------------------------
    by_asset: dict[str, list[tuple[float, float, int]]] = defaultdict(list)
    for asset, venue, raw, mid, outcome in rows:
        by_asset[asset].append((raw, mid, outcome))

    print("== per-asset headline ==")
    print(f"{'asset':<6}{'n':>6}{'win%':>8}{'brier':>8}{'avg|edge|':>11}{'avg_ev':>9}")
    for asset in sorted(by_asset):
        rs = by_asset[asset]
        n = len(rs)
        win = sum(o for _, _, o in rs) / n
        brier = sum((r - o) ** 2 for r, _, o in rs) / n
        edge = sum(abs(r - m) for r, m, _ in rs) / n
        ev = sum(r - (m + taker_fee(m)) for r, m, o in rs) / n
        print(f"{asset:<6}{n:>6}{win*100:>7.2f}%{brier:>8.4f}{edge:>11.4f}{ev:>+9.4f}")

    # --- EV vs raw edge buckets (buy "up" when raw_prob - mid > threshold) ----
    print("\n== EV vs raw edge (buy up when raw_prob - market_mid > bucket) ==")
    print(f"{'bucket':>9}{'n':>6}{'win%':>8}{'net_ev/contract':>17}")
    edges = [(raw - mid, mid, outcome) for _a, _v, raw, mid, outcome in rows]
    for lo in (-0.05, 0.0, 0.02, 0.04, 0.06, 0.08, 0.10, 0.15, 0.20):
        bucket = [e for e in edges if e[0] > lo]
        if not bucket:
            print(f"{lo:>+8.2f}{0:>6}{'-':>8}{'-':>17}")
            continue
        n = len(bucket)
        win = sum(o for _, _, o in bucket) / n
        # EV per contract: win -> 1 - (mid+fee); lose -> -(mid+fee)
        ev = sum((o - (mid + taker_fee(mid))) for _, mid, o in bucket) / n
        print(f"{lo:>+8.2f}{n:>6}{win*100:>7.2f}%{ev:>+17.5f}")

    # --- mid-book only (20c-80c) ----------------------------------------------
    print("\n== mid-book only (0.20 <= mid <= 0.80): EV vs raw edge ==")
    mid_edges = [e for e in edges if 0.20 <= e[1] <= 0.80]
    print(f"mid-book windows: {len(mid_edges)}")
    for lo in (0.0, 0.02, 0.04, 0.06, 0.08, 0.10):
        bucket = [e for e in mid_edges if e[0] > lo]
        if not bucket:
            continue
        n = len(bucket)
        win = sum(o for _, _, o in bucket) / n
        ev = sum((o - (mid + taker_fee(mid))) for _, mid, o in bucket) / n
        print(f"  edge>{lo:+.2f}: n={n:>5} win={win*100:5.2f}% net_ev={ev:+.5f}")

    # --- what min_calibrated_edge would fire? ---------------------------------
    print("\n== calibrated-edge (logit shrink) sweep: w_base=0.5 tail=0.85 ==")
    from btc_edge.ml.calibration import evaluate_calibrated_edge, logit, sigmoid

    for min_ce in (0.0, 0.01, 0.02, 0.03, 0.04, 0.05):
        fires = []
        for _a, _v, raw, mid, outcome in rows:
            # synthesize a 1c-wide book around mid (nominal spread).
            bid = max(0.0, mid - 0.005)
            ask = min(1.0, mid + 0.005)
            d = evaluate_calibrated_edge(
                raw, bid, ask, venue="kalshi",
                w_base=0.5, tail_book_weight=0.85,
                longshot_floor=0.10, max_entry_price=0.85, max_spread=0.06,
                min_calibrated_edge=min_ce, min_logit_edge=0.0,
            )
            if d.should_trade:
                fires.append((ask, outcome))
        if not fires:
            print(f"  min_calibrated_edge={min_ce:.2f}: 0 trades")
            continue
        n = len(fires)
        win = sum(o for _, o in fires) / n
        ev = sum((o - (ask + taker_fee(ask))) for ask, o in fires) / n
        print(f"  min_calibrated_edge={min_ce:.2f}: n={n:>5} win={win*100:5.2f}% net_ev={ev:+.5f}")

    return 0


if __name__ == "__main__":
    sys.exit(main())
