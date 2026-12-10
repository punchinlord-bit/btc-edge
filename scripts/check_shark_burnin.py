#!/usr/bin/env python
"""Burn-in readiness health check (Phase 2B CHECK 5). READ-ONLY.

Run once a day during the 48h burn-in:
    python scripts/check_shark_burnin.py

Prints:
  1. Effective boot min_edge per asset (config.yaml -> tuned_params.json -> per_asset_edge)
  2. Last 24h evaluated windows + % with non-NULL real market_ask_up
  3. Paper/live fill count, avg entry, fee-adjusted EV, realized win rate by bucket
  4. (Top gate reject reasons are in-memory — surfaced via the zero-fill alert / pulse.)
"""
from __future__ import annotations

import json
import math
import sqlite3
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]

ASSETS = ["BTC", "ETH", "SOL", "XRP"]
BUCKETS = [("0.30-0.45", 0.30, 0.45), ("0.45-0.55", 0.45, 0.55), ("0.55-0.69", 0.55, 0.69)]


def fee_cents(p: float) -> float:
    p = max(0.0, min(1.0, p))
    return math.ceil(0.07 * p * (1 - p) * 100)


def fee_adj_ev(wins: int, losses: int, avg_entry: float) -> float:
    n = wins + losses
    if n <= 0:
        return 0.0
    p = max(0.0, min(1.0, avg_entry))
    f = fee_cents(p) / 100.0
    cost = p + f
    return (wins / n - p - f) / cost if cost > 0 else 0.0


def ro(db: str) -> sqlite3.Connection | None:
    p = ROOT / db
    if not p.exists():
        return None
    return sqlite3.connect(f"file:{p}?mode=ro", uri=True)


def section(t: str) -> None:
    print("\n" + "=" * 70)
    print(t)
    print("=" * 70)


def main() -> None:
    # 1. Effective min_edge resolution
    section("1. Effective boot min_edge per asset")
    try:
        import sys
        sys.path.insert(0, str(ROOT / "src"))
        from btc_edge.config import get_settings

        s = get_settings()
        baseline = getattr(s.altcoin_guard, "min_edge", None)
        print(f"  altcoin_guard.min_edge (baseline): {baseline}")
        for a in ASSETS:
            cfg = s.asset_edge(a)
            print(f"  {a:<4} per_asset_edge.min_edge: {getattr(cfg, 'min_edge', None)}")
        print("  (per_asset_edge.<ASSET>.min_edge wins over altcoin_guard + tuned_params)")
    except Exception as e:
        print(f"  [config resolution failed] {e}")

    # 2. Last 24h evaluated windows + % non-NULL ask
    section("2. Last 24h evaluated windows (market_ask_up non-NULL %, spread)")
    con = ro("data/btc_edge.db")
    if con:
        cutoff = time.time() - 86400
        try:
            tot = con.execute(
                "select count(*) from btc_15m_window_evaluations where window_start_sec >= ?",
                (cutoff,),
            ).fetchone()[0]
            nn = con.execute(
                "select count(*) from btc_15m_window_evaluations "
                "where window_start_sec >= ? and market_ask_up is not null",
                (cutoff,),
            ).fetchone()[0]
            distinct = con.execute(
                "select count(distinct market_ask_up) from btc_15m_window_evaluations "
                "where window_start_sec >= ?",
                (cutoff,),
            ).fetchone()[0]
            avg_spread = con.execute(
                "select avg(spread_cents) from btc_15m_window_evaluations "
                "where window_start_sec >= ? and spread_cents is not null",
                (cutoff,),
            ).fetchone()[0]
            if tot:
                print(f"  last 24h rows: {tot}")
                print(f"  non-NULL market_ask_up: {nn} ({nn / tot * 100:.1f}%)  "
                      f"[NULL = stale_or_missing_orderbook / fail-closed]")
                print(f"  distinct market_ask_up values: {distinct}  "
                      f"[1 = constant placeholder REGRESSION]")
                print(f"  avg spread_cents: {round(avg_spread, 2) if avg_spread else 'n/a'}")
            else:
                print("  (no rows in last 24h)")
        except Exception as e:
            print(f"  [query failed] {e}")
        con.close()

    # 3. Real (live) fills from bot_trades
    section("3. REAL fills (btc_15m_brain.bot_trades) by entry-price bucket")
    con = ro("data/btc_15m_brain.db")
    if con:
        rows = con.execute(
            "select entry_cents, won, settled_pnl_usd from bot_trades "
            "where entry_cents is not null and entry_cents > 0 and won is not null"
        ).fetchall()
        con.close()
        print(f"  total real fills: {len(rows)}")
        for label, lo, hi in BUCKETS:
            sub = [(r[0] / 100.0, bool(r[1]), r[2] or 0.0) for r in rows if lo <= r[0] / 100.0 < hi]
            n = len(sub)
            if n == 0:
                continue
            w = sum(1 for _, won, _ in sub if won)
            avg = sum(e for e, _, _ in sub) / n
            pnl = sum(p for _, _, p in sub)
            print(f"    {label:<10} n={n:<3} win={w / n * 100:>5.1f}%  avg={avg:.3f}  "
                  f"pnl={pnl:+.2f}  ev/$1={fee_adj_ev(w, n - w, avg):+.4f}")

    # 4. Paper fills (separate ledger — must NOT contaminate bot_trades)
    section("4. PAPER fills (data/shark_paper_ledger.sqlite)")
    pcon = ro("data/shark_paper_ledger.sqlite")
    if pcon:
        tables = [r[0] for r in pcon.execute("select name from sqlite_master where type='table'")]
        print(f"  tables: {tables}")
        for t in tables:
            try:
                n = pcon.execute(f"select count(*) from {t}").fetchone()[0]
                cols = [r[1] for r in pcon.execute(f"PRAGMA table_info({t})")]
                print(f"    {t}: rows={n} cols={cols}")
            except Exception:
                pass
        pcon.close()
    else:
        print("  (no paper ledger file)")

    print("\n[done] Burn-in readiness check complete.")


if __name__ == "__main__":
    main()
