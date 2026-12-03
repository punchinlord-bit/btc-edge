"""Forensic grading + signal discovery for the King-Strike longshot/reversal sleeve.

Read-only: evaluates the fused 2-month dataset and prints a Markdown report. No
write path exists in this module — it grades the Knights Ledger picks and the
historical reversal (exhaustion) setups bucketed by entry price.

Usage:
    python scripts/grade_king_strike.py [--dataset data/brain_dataset.db]
"""

from __future__ import annotations

import argparse
import json
import sqlite3
import sys
from pathlib import Path
from typing import Any

DEFAULT_DATASET = Path("data/brain_dataset.db")


def _bucket(entry_cents: float) -> str:
    if entry_cents < 15:
        return "<15¢"
    if entry_cents < 25:
        return "15–25¢"
    if entry_cents < 35:
        return "25–35¢"
    return "35¢+"


def _load_picks(db: Path) -> list[dict[str, Any]]:
    """Settled Knights Ledger picks with an entry price + official result."""
    if not db.exists():
        return []
    uri = f"file:{db.resolve().as_posix()}?mode=ro"
    conn = sqlite3.connect(uri, uri=True)
    conn.row_factory = sqlite3.Row
    rows = conn.execute(
        "SELECT window_id, signal_ts, side, entry_cents, result, features_json "
        "FROM knights_ledger_signals "
        "WHERE result IN ('yes','no') AND entry_cents IS NOT NULL"
    ).fetchall()
    conn.close()
    picks = []
    for r in rows:
        side = str(r["side"] or "").strip().lower()
        result = str(r["result"]).strip().lower()
        won = (side == "up" and result == "yes") or (side == "down" and result == "no")
        feats = json.loads(r["features_json"]) if r["features_json"] else {}
        picks.append(
            {
                "side": side,
                "entry_cents": float(r["entry_cents"]),
                "won": won,
                "features": feats,
                "signal_ts": float(r["signal_ts"]),
                "window_id": int(r["window_id"]),
            }
        )
    return picks


def _per_contract_pnl(pick: dict[str, Any], slip_cents: float = 0.0) -> float:
    entry = pick["entry_cents"] / 100.0
    return (1.0 if pick["won"] else 0.0) - entry - slip_cents / 100.0


def _bucket_stats(picks: list[dict[str, Any]], slip_cents: float = 0.0) -> dict[str, dict[str, float]]:
    buckets: dict[str, list[dict[str, Any]]] = {}
    for p in picks:
        buckets.setdefault(_bucket(p["entry_cents"]), []).append(p)
    out: dict[str, dict[str, float]] = {}
    for b in ["<15¢", "15–25¢", "25–35¢", "35¢+"]:
        group = buckets.get(b, [])
        if not group:
            continue
        wins = sum(1 for p in group if p["won"])
        gross_profit = sum(1.0 - p["entry_cents"] / 100.0 for p in group if p["won"])
        gross_loss = sum(p["entry_cents"] / 100.0 for p in group if not p["won"])
        pnl = sum(_per_contract_pnl(p, slip_cents) for p in group)
        out[b] = {
            "n": float(len(group)),
            "win_rate": wins / len(group),
            "avg_entry": sum(p["entry_cents"] for p in group) / len(group),
            "profit_factor": gross_profit / gross_loss if gross_loss > 0 else float("inf"),
            "net_ev": pnl / len(group),
        }
    return out

def _fingerprint(picks: list[dict[str, Any]]) -> dict[str, dict[str, float]]:
    def agg(group: list[dict[str, Any]]) -> dict[str, float]:
        def mean(key: str) -> float:
            vals = [g["features"][key] for g in group if key in g["features"]]
            return sum(vals) / len(vals) if vals else 0.0
        secs = [(g["window_id"] + 900) - g["signal_ts"] for g in group]
        return {
            "n": float(len(group)),
            "distance_to_strike_pct": mean("distance_from_strike_pct"),
            "stretch_velocity_bps": mean("btc_velocity_15s_bps"),
            "reversal_tick_bps": mean("1m_return_bps"),
            "realized_vol_15m": mean("realized_vol_15m"),
            "seconds_remaining": sum(secs) / len(secs) if secs else 0.0,
        }
    winners = [p for p in picks if p["won"]]
    losers = [p for p in picks if not p["won"]]
    return {"winners": agg(winners), "losers": agg(losers)}


def _report(picks: list[dict[str, Any]]) -> str:
    lines = ["# 👑 King-Strike — Forensic Grade (2-month fused dataset)", ""]
    if not picks:
        lines.append("No settled Knights Ledger picks with an entry price — nothing to grade.")
        return "\n".join(lines)

    total_win = sum(1 for p in picks if p["won"])
    lines.append(f"- Total settled picks: **{len(picks)}**")
    lines.append(f"- Overall win rate: **{total_win / len(picks):.1%}**")
    lines.append("")

    for slip, label in ((0.0, "base"), (2.0, "-2¢ slippage"), (3.0, "-3¢ slippage")):
        lines.append(f"## Entry-price buckets ({label})")
        lines.append("| Bucket | n | Win rate | Avg entry | Profit Factor | Net-EV |")
        lines.append("|---|---|---|---|---|---|")
        for b, s in _bucket_stats(picks, slip).items():
            pf = s["profit_factor"]
            pf_s = f"{pf:.2f}" if pf != float("inf") else "∞"
            lines.append(
                f"| {b} | {int(s['n'])} | {s['win_rate']:.1%} | "
                f"{s['avg_entry']:.1f}¢ | {pf_s} | {s['net_ev']:+.3f} |"
            )
        lines.append("")

    fp = _fingerprint(picks)
    lines.append("## Winner vs. Loser fingerprint")
    lines.append("| Metric | Winners | Losers |")
    lines.append("|---|---|---|")
    for key, label in (
        ("n", "n"),
        ("distance_to_strike_pct", "distance-to-strike (%)"),
        ("stretch_velocity_bps", "prior stretch velocity (bps/15s)"),
        ("reversal_tick_bps", "reversal tick (bps/1m)"),
        ("realized_vol_15m", "realized vol (15m)"),
        ("seconds_remaining", "seconds remaining"),
    ):
        w, l = fp["winners"][key], fp["losers"][key]
        fmt = f"{w:.1f}" if key == "n" else f"{w:.4f}"
        fmt_l = f"{l:.1f}" if key == "n" else f"{l:.4f}"
        lines.append(f"| {label} | {fmt} | {fmt_l} |")
    return "\n".join(lines)


def main(argv: list[str] | None = None) -> int:
    try:
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    except Exception:  # noqa: BLE001
        pass
    parser = argparse.ArgumentParser(description="Grade King-Strike longshots")
    parser.add_argument("--dataset", default=str(DEFAULT_DATASET))
    args = parser.parse_args(argv)
    picks = _load_picks(Path(args.dataset))
    print(_report(picks))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
