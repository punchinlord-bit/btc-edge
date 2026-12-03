"""Read-only shadow-readiness audit for 🦈 Shark Bot (Phase 1A).

Mines the existing shadow DBs (``data/btc_15m_brain.db`` + ``data/btc_edge.db``)
and prints a summary table WITHOUT modifying any weights, rows, or live state:

* settled windows per asset (BTC / ETH / SOL / XRP / GLD),
* model vs. Kalshi order-book mid Brier + Brier Skill Score,
* fill-adjusted net EV by entry-price bucket,
* ``book_imbalance`` historical coverage (non-zero vs all-zero).

Opens both DBs in read-only mode (``mode=ro``) so it can never mutate the ledger.
"""

from __future__ import annotations

import json
import sqlite3
from pathlib import Path
from typing import Any

BRAIN_DB = Path("data/btc_15m_brain.db")
MAIN_DB = Path("data/btc_edge.db")

ASSETS = ("BTC", "ETH", "SOL", "XRP", "GLD")

# Entry-price buckets (cents) for the net-EV breakdown.
BUCKETS = (
    ("30-45¢", 30, 45),
    ("45-60¢", 45, 60),
    ("60-70¢", 60, 70),
    (">70¢", 70, 1_000_000),
)


def _ro(path: Path) -> sqlite3.Connection:
    uri = f"file:{path.resolve().as_posix()}?mode=ro"
    conn = sqlite3.connect(uri, uri=True)
    conn.row_factory = sqlite3.Row
    return conn


def _asset_counts(conn: sqlite3.Connection) -> dict[str, int]:
    col = {"BTC": "kalshi_outcome", "ETH": "eth_outcome", "SOL": "sol_outcome"}
    counts = {a: 0 for a in ASSETS}
    try:
        for asset, c in col.items():
            counts[asset] = conn.execute(
                f"SELECT COUNT(*) FROM window_outcomes WHERE {c} IS NOT NULL"
            ).fetchone()[0]
    except sqlite3.OperationalError:
        pass
    return counts


def _brier_skill(conn: sqlite3.Connection) -> dict[str, Any]:
    """Model-vs-market Brier over the OOS evaluation ledger (BTC)."""
    out: dict[str, Any] = {"n": 0, "model_brier": None, "market_brier": None, "skill": None}
    try:
        rows = conn.execute(
            "SELECT outcome, features_json, champion_prob_up FROM btc_15m_window_evaluations"
        ).fetchall()
    except sqlite3.OperationalError:
        return out

    model_sq = market_sq = 0.0
    n = 0
    for r in rows:
        try:
            feats = json.loads(r["features_json"] or "{}")
        except json.JSONDecodeError:
            feats = {}
        market = float(feats.get("contract_price", 0.5) or 0.5)
        market = max(0.01, min(0.99, market))
        model = r["champion_prob_up"]
        if model is None:
            model = float(feats.get("option_implied_prob", 0.5) or 0.5)
        y = float(r["outcome"])
        model_sq += (float(model) - y) ** 2
        market_sq += (market - y) ** 2
        n += 1
    if n == 0:
        return out
    model_brier = model_sq / n
    market_brier = market_sq / n
    skill = 1.0 - model_brier / market_brier if market_brier > 1e-9 else 0.0
    return {"n": n, "model_brier": model_brier, "market_brier": market_brier, "skill": skill}


def _book_imbalance_coverage(conn: sqlite3.Connection) -> dict[str, Any]:
    out = {"total": 0, "nonzero": 0, "nonzero_frac": 0.0}
    try:
        rows = conn.execute(
            "SELECT features_json FROM btc_15m_window_evaluations"
        ).fetchall()
    except sqlite3.OperationalError:
        return out
    for r in rows:
        try:
            feats = json.loads(r["features_json"] or "{}")
        except json.JSONDecodeError:
            continue
        out["total"] += 1
        if abs(float(feats.get("book_imbalance", 0.0) or 0.0)) > 1e-9:
            out["nonzero"] += 1
    if out["total"]:
        out["nonzero_frac"] = out["nonzero"] / out["total"]
    return out


def _net_ev_buckets(conn: sqlite3.Connection) -> dict[str, Any]:
    buckets = {label: {"n": 0, "pnl": 0.0} for label, _, _ in BUCKETS}
    try:
        rows = conn.execute(
            "SELECT entry_cents, settled_pnl_usd FROM bot_trades WHERE settled_pnl_usd IS NOT NULL"
        ).fetchall()
    except sqlite3.OperationalError:
        return {"buckets": buckets, "total": 0}
    for r in rows:
        cents = float(r["entry_cents"] or 0)
        pnl = float(r["settled_pnl_usd"] or 0.0)
        for label, lo, hi in BUCKETS:
            if lo <= cents < hi:
                buckets[label]["n"] += 1
                buckets[label]["pnl"] += pnl
                break
    total = sum(b["n"] for b in buckets.values())
    return {"buckets": buckets, "total": total}


def main() -> int:
    brain = _ro(BRAIN_DB)
    main_db = _ro(MAIN_DB)

    counts = _asset_counts(brain)
    brier = _brier_skill(main_db)
    imb = _book_imbalance_coverage(main_db)
    ev = _net_ev_buckets(brain)

    print("=" * 72)
    print("🦈 SHARK BOT — SHADOW READINESS AUDIT (read-only)")
    print("=" * 72)

    print("\n[1] Settled windows per asset")
    for a in ASSETS:
        print(f"    {a:>4}: {counts[a]:>6} windows")

    print("\n[2] Model vs Kalshi mid — Brier Skill (BTC OOS ledger)")
    if brier["n"]:
        print(f"    samples      : {brier['n']}")
        print(f"    model brier  : {brier['model_brier']:.4f}")
        print(f"    market brier : {brier['market_brier']:.4f}")
        print(f"    BRIER SKILL  : {brier['skill']:+.4f}  (positive = model beats the mid)")
    else:
        print("    (no OOS evaluation data)")

    print("\n[3] book_imbalance historical coverage")
    print(f"    total rows   : {imb['total']}")
    print(f"    non-zero     : {imb['nonzero']}")
    print(f"    coverage     : {imb['nonzero_frac']:.1%}")
    if imb["nonzero"] == 0:
        print("    ⚠️  ALL-ZERO -> time-proxy leakage risk; warmup gate REQUIRED")

    print("\n[4] Fill-adjusted net EV by entry-price bucket (bot_trades)")
    for label, _, _ in BUCKETS:
        b = ev["buckets"][label]
        avg = b["pnl"] / b["n"] if b["n"] else 0.0
        print(f"    {label:>6}: n={b['n']:>3}  Σpnl=${b['pnl']:>8.2f}  avg=${avg:>7.2f}")
    print(f"    total settled trades: {ev['total']}")

    brain.close()
    main_db.close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
