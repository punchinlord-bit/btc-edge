#!/usr/bin/env python3
"""Brain Analyzer: inspect model state, resolved history, and learning deltas."""

from __future__ import annotations

import argparse
import json
import sqlite3
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

PROJ_ROOT = Path(__file__).parent.parent
sys.path.insert(0, str(PROJ_ROOT / "src"))

from btc_edge.db.brain import BrainStore


def analyze_brain(brain: BrainStore) -> dict[str, Any]:
    """Full brain analysis."""
    result = {
        "timestamp": datetime.now(timezone.utc).isoformat(),
        "venue_rollups": {},
        "calibration_by_bucket": {},
        "stall_diagnostics": {},
        "kings_picks_summary": {},
        "kings_picks_errors": [],
    }

    # 1. Venue rollups
    for venue in ["kalshi", "polymarket", "kalshi_eth", "kalshi_sol"]:
        rollup = brain.get_rollup(venue)
        result["venue_rollups"][venue] = rollup

    # 2. Calibration by bucket
    conn = sqlite3.connect(str(PROJ_ROOT / "data" / "btc_15m_brain.db"))
    buckets = {
        "0.50-0.55": {"count": 0, "wins": 0, "total_prob": 0.0},
        "0.55-0.60": {"count": 0, "wins": 0, "total_prob": 0.0},
        "0.60-0.65": {"count": 0, "wins": 0, "total_prob": 0.0},
        "0.65-0.75": {"count": 0, "wins": 0, "total_prob": 0.0},
        "0.75+": {"count": 0, "wins": 0, "total_prob": 0.0},
    }
    try:
        # Query ALL outcomes - use kalshi_outcome OR eth_outcome OR sol_outcome OR poly_outcome
        rows = conn.execute("""
            SELECT model_prob_up, kalshi_outcome, eth_outcome, sol_outcome, poly_outcome, brier_score
            FROM window_outcomes WHERE model_prob_up IS NOT NULL
            ORDER BY window_start_ts DESC LIMIT 500
        """).fetchall()
        for prob, k_outcome, e_outcome, s_outcome, p_outcome, brier in rows:
            if prob is None:
                continue
            # Use any available outcome
            outcome = k_outcome or e_outcome or s_outcome or p_outcome
            if outcome is None:
                continue
            won = outcome == "up"
            if 0.50 <= prob < 0.55:
                buckets["0.50-0.55"]["count"] += 1
                buckets["0.50-0.55"]["wins"] += won
                buckets["0.50-0.55"]["total_prob"] += prob
            elif 0.55 <= prob < 0.60:
                buckets["0.55-0.60"]["count"] += 1
                buckets["0.55-0.60"]["wins"] += won
                buckets["0.55-0.60"]["total_prob"] += prob
            elif 0.60 <= prob < 0.65:
                buckets["0.60-0.65"]["count"] += 1
                buckets["0.60-0.65"]["wins"] += won
                buckets["0.60-0.65"]["total_prob"] += prob
            elif 0.65 <= prob < 0.75:
                buckets["0.65-0.75"]["count"] += 1
                buckets["0.65-0.75"]["wins"] += won
                buckets["0.65-0.75"]["total_prob"] += prob
            elif prob >= 0.75:
                buckets["0.75+"]["count"] += 1
                buckets["0.75+"]["wins"] += won
                buckets["0.75+"]["total_prob"] += prob
    except Exception as e:
        result["calibration_error"] = str(e)
    
    # Process bucket stats
    for bucket, stats in buckets.items():
        if stats["count"] > 0:
            wr = stats["wins"] / stats["count"]
            avg_prob = stats["total_prob"] / stats["count"]
            result["calibration_by_bucket"][bucket] = {
                "count": stats["count"],
                "win_rate": round(wr, 3),
                "avg_prob": round(avg_prob, 3),
                "calibration_error": round(wr - avg_prob, 3),
                "wins": stats["wins"],
                "losses": stats["count"] - stats["wins"],
            }

    # 3. Stall diagnostics (since 8PM yesterday)
    cutoff = datetime.now(timezone.utc).replace(hour=20, minute=0, second=0, microsecond=0)
    if datetime.now(timezone.utc).hour < 20:
        cutoff -= timedelta(days=1)
    cutoff_ts = cutoff.timestamp()

    try:
        rows = conn.execute("""
            SELECT COUNT(*) FROM window_outcomes WHERE window_start_ts >= ?
        """, (cutoff_ts,)).fetchone()
        result["stall_diagnostics"]["windows_since_8pm"] = rows[0] if rows else 0
        
        # Count outcomes by direction
        rows = conn.execute("""
            SELECT 
                SUM(CASE WHEN kalshi_outcome = 'down' OR eth_outcome = 'down' OR sol_outcome = 'down' OR poly_outcome = 'down' THEN 1 ELSE 0 END) as down_count,
                SUM(CASE WHEN kalshi_outcome = 'up' OR eth_outcome = 'up' OR sol_outcome = 'up' OR poly_outcome = 'up' THEN 1 ELSE 0 END) as up_count
            FROM window_outcomes WHERE window_start_ts >= ?
        """, (cutoff_ts,)).fetchone()
        result["stall_diagnostics"]["outcome_down"] = rows[0] if rows and rows[0] else 0
        result["stall_diagnostics"]["outcome_up"] = rows[1] if rows and rows[1] else 0
        
        # Count by regime
        rows = conn.execute("""
            SELECT regime, COUNT(*) as cnt 
            FROM window_outcomes WHERE window_start_ts >= ? AND regime IS NOT NULL
            GROUP BY regime ORDER BY cnt DESC
        """, (cutoff_ts,)).fetchall()
        for regime, cnt in rows:
            result["stall_diagnostics"][f"regime_{regime}"] = cnt
        
        # Check trades table to see if any real trades were placed
        rows = conn.execute("""
            SELECT COUNT(*) as trade_count, 
                   SUM(CASE WHEN won = 1 THEN 1 ELSE 0 END) as wins,
                   SUM(CASE WHEN won = 0 THEN 1 ELSE 0 END) as losses,
                   SUM(COALESCE(settled_pnl_usd, 0)) as total_pnl
            FROM bot_trades WHERE placed_at >= ?
        """, (cutoff_ts,)).fetchone()
        result["stall_diagnostics"]["trades_since_8pm"] = rows[0] if rows else 0
        result["stall_diagnostics"]["trade_wins"] = rows[1] if rows and rows[1] else 0
        result["stall_diagnostics"]["trade_losses"] = rows[2] if rows and rows[2] else 0
        result["stall_diagnostics"]["trade_pnl"] = rows[3] if rows and rows[3] else 0.0
        
        # Stall rejection reasons - check logs for common rejection patterns
        # Read from trading logs if available
        log_path = PROJ_ROOT / "logs" / "trading_loop.log"
        rejection_reasons = {}
        if log_path.exists():
            try:
                with open(log_path, "r", encoding="utf-8") as f:
                    content = f.read(-500000)  # Last 500KB
                    # Common rejection patterns
                    patterns = [
                        ("risk-gate block", "risk_gate"),
                        ("wallet scaler veto", "wallet_scaler"),
                        ("swarm consensus too weak", "swarm_quorum"),
                        ("altcoin gate block", "altcoin_gate"),
                        ("altcoin entry block", "altcoin_longshot"),
                        ("grader veto", "grader_rejection"),
                        ("spread .* > cap", "spread_cap"),
                    ]
                    import re
                    for pattern, key in patterns:
                        matches = re.findall(pattern, content, re.IGNORECASE)
                        if matches:
                            rejection_reasons[key] = len(matches)
            except Exception:
                pass
        
        for key, count in rejection_reasons.items():
            result["stall_diagnostics"][f"rejection_{key}"] = count
        
        # Count by outcome
        rows = conn.execute("""
            SELECT kalshi_outcome, COUNT(*) FROM window_outcomes
            WHERE window_start_ts >= ? GROUP BY kalshi_outcome
        """, (cutoff_ts,)).fetchall()
        for outcome, count in rows:
            key = f"outcome_{outcome}" if outcome else "outcome_none"
            result["stall_diagnostics"][key] = count
    except Exception:
        pass

    conn.close()

    # 4. KingsPicks audit
    try:
        audit_db = sqlite3.connect(str(PROJ_ROOT / "data" / "kings_picks_audit.db"))
        rows = audit_db.execute("""
            SELECT call_tier, outcome, error, COUNT(*)
            FROM kings_signals GROUP BY call_tier, outcome, error
        """).fetchall()
        for tier, status, error, count in rows:
            key = f"{tier}_{status}"
            result["kings_picks_summary"][key] = count
            if error and "error" in status.lower():
                result["kings_picks_errors"].append({
                    "tier": tier,
                    "error": error[:100] if error else "unknown",
                    "count": count
                })
        audit_db.close()
    except Exception as e:
        result["kings_audit_error"] = str(e)

    return result


def format_report(data: dict[str, Any]) -> str:
    """Format analysis as human-readable text."""
    lines = ["🧠 BRAIN ANALYSIS REPORT", "=" * 50]

    # Venue rollups
    lines.append("\n📊 VENUE SCORECARDS:")
    for venue, rollup in data.get("venue_rollups", {}).items():
        if rollup:
            wr = rollup.get("win_rate", 0)
            pnl = rollup.get("total_pnl_usd", 0)
            lines.append(f"  {venue}: {rollup.get('wins', 0)}W/{rollup.get('losses', 0)}L ({wr:.0%}) PnL=${pnl:+.2f}")

    # Calibration
    lines.append("\n🎯 CALIBRATION BY PROBABILITY BUCKET:")
    for bucket in ["0.50-0.55", "0.55-0.60", "0.60-0.65", "0.65-0.75", "0.75+"]:
        stats = data.get("calibration_by_bucket", {}).get(bucket, {})
        if stats.get("count", 0) > 0:
            wr = stats.get("win_rate", 0)
            avg_prob = stats.get("avg_prob", 0)
            cal_err = stats.get("calibration_error", 0)
            lines.append(f"  {bucket}: {stats['count']} trades, {wr:.0%} WR, avg_prob={avg_prob:.2f}, cal_err={cal_err:+.2f}")
        else:
            lines.append(f"  {bucket}: no data")

    # Stall diagnostics
    lines.append("\n🕐 STALL DIAGNOSTICS (since 8PM):")
    diag = data.get("stall_diagnostics", {})
    lines.append(f"  Windows since 8PM: {diag.get('windows_since_8pm', 'N/A')}")
    lines.append(f"  outcome_down: {diag.get('outcome_down', 0)}")
    lines.append(f"  outcome_up: {diag.get('outcome_up', 0)}")
    lines.append(f"  Trades placed: {diag.get('trades_since_8pm', 0)}")
    lines.append(f"  Trade W/L: {diag.get('trade_wins', 0)}/{diag.get('trade_losses', 0)}")
    lines.append(f"  Trade PnL: ${diag.get('trade_pnl', 0.0):+.2f}")
    # Show rejection reasons
    rejections = {k: v for k, v in diag.items() if k.startswith("rejection_") and v > 0}
    if rejections:
        lines.append("  Rejection reasons:")
        for key, count in sorted(rejections.items(), key=lambda x: -x[1]):
            lines.append(f"    {key.replace('rejection_', '')}: {count}")
    # Show regime breakdown
    regimes = {k: v for k, v in diag.items() if k.startswith("regime_")}
    if regimes:
        lines.append("  Regime breakdown:")
        for key, count in sorted(regimes.items(), key=lambda x: -x[1]):
            lines.append(f"    {key.replace('regime_', '')}: {count}")

    # KingsPicks summary
    lines.append("\n👑 KINGSPICKS SUMMARY:")
    for key, count in data.get("kings_picks_summary", {}).items():
        lines.append(f"  {key}: {count}")
    
    if data.get("kings_picks_errors"):
        lines.append("\n📋 STANDARD ERROR BREAKDOWN:")
        for err in data["kings_picks_errors"]:
            lines.append(f"  {err['tier']}: {err['error'][:80]} - {err['count']} occurrences")

    return "\n".join(lines)


def main() -> int:
    parser = argparse.ArgumentParser(description="Brain Analyzer")
    parser.add_argument("--json", action="store_true", help="Output JSON")
    args = parser.parse_args()

    brain = BrainStore()
    data = analyze_brain(brain)

    if args.json:
        print(json.dumps(data, indent=2, default=str))
    else:
        print(format_report(data))

    return 0


if __name__ == "__main__":
    sys.exit(main())

    for bucket, stats in buckets.items():
        if stats["count"] > 0:
            wr = stats["wins"] / stats["count"]
            avg_prob = stats["total_prob"] / stats["count"]
            result["calibration_by_bucket"][bucket] = {
                "count": stats["count"],
                "win_rate": round(wr, 3),
                "avg_prob": round(avg_prob, 3),
                "calibration_error": round(wr - avg_prob, 3),
                "wins": stats["wins"],
                "losses": stats["count"] - stats["wins"],
            }