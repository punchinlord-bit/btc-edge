"""Weekly brain update pipeline (Part 3) — idempotent, Sunday-night cron job.

Turns the unified ``brain_dataset.db`` into a better model without risking live
capital: strict walk-forward split, champion-vs-challenger gates, atomic
promotion + rollback, and a Markdown digest.

Usage:
    python scripts/weekly_brain_update.py            # evaluate + promote if passed
    python scripts/weekly_brain_update.py --dry-run  # report only, never write
"""

from __future__ import annotations

import argparse
import json
import sqlite3
from pathlib import Path

from btc_edge.ml.brain_update import (
    Candidate,
    MIN_SKILL_DELTA,
    evaluate_challenger,
    promote_champion,
    walk_forward_split,
)

DEFAULT_DB = Path("data/brain_dataset.db")
DEFAULT_MODELS = Path("models")


def _load_rows(db: Path) -> list[dict]:
    if not db.exists():
        return []
    uri = f"file:{db.resolve().as_posix()}?mode=ro"
    conn = sqlite3.connect(uri, uri=True)
    conn.row_factory = sqlite3.Row
    rows = []
    try:
        for r in conn.execute(
            "SELECT s.window_id, s.asset, s.venue, s.features_json, s.market_mid, o.outcome "
            "FROM window_snapshots s JOIN window_outcomes o "
            "ON s.window_id=o.window_id AND s.asset=o.asset AND s.venue=o.venue"
        ):
            rows.append(
                {
                    "window_id": int(r["window_id"]),
                    "features": json.loads(r["features_json"] or "{}"),
                    "market_mid": float(r["market_mid"] or 0.5),
                    "outcome": int(r["outcome"]),
                }
            )
    finally:
        conn.close()
    return rows


def _feature_union(rows: list[dict]) -> list[str]:
    keys: set[str] = set()
    for r in rows:
        keys.update(r["features"].keys())
    return sorted(keys)


def _train_logistic(rows: list[dict]) -> dict[str, float]:
    """Fit a small L2 logistic on the train slice (sklearn, deterministic)."""
    from sklearn.linear_model import LogisticRegression

    keys = _feature_union(rows)
    if not keys or len(rows) < 10:
        return {"bias": 0.0}
    X = [[float(r["features"].get(k, 0.0)) for k in keys] for r in rows]
    y = [int(r["outcome"]) for r in rows]
    clf = LogisticRegression(max_iter=1000, C=1.0, random_state=0)
    clf.fit(X, y)
    weights = {"bias": float(clf.intercept_[0])}
    for k, w in zip(keys, clf.coef_[0]):
        weights[k] = float(w)
    return weights


def _digest(result, rows, challenger_version, decision: str) -> str:
    promotion = {
        "PROMOTED": f"✅ PROMOTED {challenger_version}",
        "WOULD_PROMOTE": f"✅ PASSED (dry-run — would promote {challenger_version})",
        "REJECTED": "❌ rejected",
    }[decision]
    lines = [
        "# 🦈 Shark Bot — Weekly Brain Update",
        "",
        f"- Settled rows: **{len(rows)}**",
        f"- Champion Brier skill: {result.champion_skill:+.4f}",
        f"- Challenger Brier skill: {result.challenger_skill:+.4f}",
        f"- Challenger net-EV: {result.challenger_net_ev:+.4f}/contract",
        f"- Max drawdown: {result.max_drawdown:.4f}",
        f"- Promotion: **{promotion}**",
    ]
    if result.reasons:
        lines.append("- Rejection reasons:")
        lines += [f"  - {r}" for r in result.reasons]
    return "\n".join(lines)


def main(argv: list[str] | None = None) -> int:
    import sys

    try:
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    except Exception:  # noqa: BLE001 - non-tty stdout may not support reconfigure
        pass
    parser = argparse.ArgumentParser(description="Weekly Shark Bot brain update")
    parser.add_argument("--dry-run", action="store_true", help="report only, never promote")
    parser.add_argument("--db", default=str(DEFAULT_DB), help="brain dataset path")
    parser.add_argument("--models", default=str(DEFAULT_MODELS), help="models dir")
    args = parser.parse_args(argv)

    rows = _load_rows(Path(args.db))
    if not rows:
        print("No settled rows — nothing to evaluate.")
        return 0

    train, val = walk_forward_split(rows)
    print(f"walk-forward: {len(train)} train / {len(val)} validation rows")

    challenger = Candidate(
        version=f"v{int(__import__('time').time())}",
        feature_schema_version=1,
        config=_train_logistic(train),
    )
    # Baseline = the MARKET MID (champion=None). The challenger must beat the
    # market's own probability, not a degenerate 0.5 coin-flip.
    result = evaluate_challenger(None, challenger, val)
    promoted = result.passed and not args.dry_run
    if promoted:
        promote_champion(challenger, {"brier_skill": result.challenger_skill}, Path(args.models))
    decision = "PROMOTED" if promoted else ("WOULD_PROMOTE" if result.passed else "REJECTED")
    print(_digest(result, rows, challenger.version, decision))
    if result.passed and not args.dry_run:
        print(f"✅ promoted {challenger.version}")
    elif result.passed:
        print("DRY-RUN: would promote (no write)")
    else:
        print("❌ challenger rejected — Champion unchanged")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
