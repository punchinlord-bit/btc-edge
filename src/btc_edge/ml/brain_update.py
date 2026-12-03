"""Weekly walk-forward brain update: champion/challenger + atomic promotion.

Pure, deterministic, and testable. The "model" is a versioned logistic weight
config (``{feature: weight, 'bias': b}``) — the same representation the
``promotion_gate`` uses — so the champion/challenger evaluation needs no GPU or
heavy dependency. A ``v2`` candidate may add ``btc_velocity_15s_bps`` as a 12th
feature once >= 500 live rows exist.
"""

from __future__ import annotations

import json
import math
import os
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable

MODELS_DIR = Path("models")
CHAMPION_POINTER = MODELS_DIR / "CURRENT_CHAMPION"

#: Challenger must beat the Champion's OOS Brier Skill Score by at least this.
MIN_SKILL_DELTA = 0.01

#: A candidate must clear this many validation rows before it can be promoted.
MIN_VALIDATION_ROWS = 50


def predict_prob(config: dict[str, float], features: dict[str, float]) -> float:
    """Logistic probability from a weight config (absent feature -> 0.0)."""
    z = float(config.get("bias", 0.0))
    for key, weight in config.items():
        if key == "bias":
            continue
        z += float(weight) * float(features.get(key, 0.0))
    try:
        p = 1.0 / (1.0 + math.exp(-z))
    except OverflowError:
        return 0.0 if z < 0 else 1.0
    return float(min(0.999, max(0.001, p)))


def walk_forward_split(
    rows: list[dict[str, Any]], train_frac: float = 0.8
) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    """Strictly chronological train/validation split (never random K-fold).

    ``rows`` must carry a monotonic ``window_id``; the earliest 80% train, the
    latest 20% validate, so no future information leaks into training.
    """
    ordered = sorted(rows, key=lambda r: int(r["window_id"]))
    split = int(len(ordered) * train_frac)
    return ordered[:split], ordered[split:]


def _brier(prob_fn: Callable[[dict[str, float]], float], rows: list[dict[str, Any]]) -> float:
    if not rows:
        return 1.0
    sq = sum((prob_fn(r["features"]) - float(r["outcome"])) ** 2 for r in rows)
    return sq / len(rows)


def _brier_skill(
    prob_fn: Callable[[dict[str, float]], float], rows: list[dict[str, Any]]
) -> float:
    """``1 - model_brier/market_brier`` using ``market_mid`` as the reference."""
    if not rows:
        return 0.0
    model = _brier(prob_fn, rows)
    market = sum(
        (float(r.get("market_mid", 0.5)) - float(r["outcome"])) ** 2 for r in rows
    ) / len(rows)
    if market <= 1e-9:
        return 0.0
    return 1.0 - model / market


def _simulate_net_ev(
    prob_fn: Callable[[dict[str, float]], float],
    rows: list[dict[str, Any]],
    fee_rate: float = 0.015,
) -> float:
    """Simulated net-EV per contract: buy the model's side at market_mid, settle."""
    total = 0.0
    for r in rows:
        p = prob_fn(r["features"])
        mid = float(r.get("market_mid", 0.5))
        up = p >= 0.5
        # Buy the contract of the PREDICTED side: up -> market_mid, down -> 1-mid.
        entry = mid if up else (1.0 - mid)
        won = up == (int(r["outcome"]) == 1)
        total += (1.0 if won else 0.0) - entry - fee_rate
    return total / len(rows) if rows else 0.0


def _max_drawdown(pnl_stream: list[float]) -> float:
    peak = -1e18
    max_dd = 0.0
    for x in pnl_stream:
        peak = max(peak, x)
        max_dd = max(max_dd, peak - x)
    return max_dd


@dataclass
class Candidate:
    version: str
    feature_schema_version: int
    config: dict[str, float] = field(default_factory=dict)


@dataclass
class GateResult:
    passed: bool
    reasons: list[str] = field(default_factory=list)
    challenger_skill: float = 0.0
    champion_skill: float = 0.0
    challenger_net_ev: float = 0.0
    max_drawdown: float = 0.0


def evaluate_challenger(
    champion: Candidate | None,
    challenger: Candidate,
    validation_rows: list[dict[str, Any]],
) -> GateResult:
    """Compare a Challenger against the live Champion (or the market baseline).

    Gates: (1) min validation rows, (2) Brier skill must beat the Champion (or
    the market mid when ``champion is None``) by ``>= MIN_SKILL_DELTA``,
    (3) simulated net-EV strictly positive, (4) max drawdown must not regress.
    """
    if len(validation_rows) < MIN_VALIDATION_ROWS:
        return GateResult(
            passed=False,
            reasons=[f"insufficient validation rows ({len(validation_rows)} < {MIN_VALIDATION_ROWS})"],
        )

    chal_fn: Callable[[dict[str, float]], float] = lambda f: predict_prob(challenger.config, f)
    # Market baseline (champion=None) has Brier skill 0.0 BY DEFINITION: the
    # challenger must beat the market mid itself, not a degenerate 0.5 predictor.
    champ_fn: Callable[[dict[str, float]], float] | None = None
    c_skill = 0.0
    if champion is not None:
        champ_fn = lambda f: predict_prob(champion.config, f)
        c_skill = _brier_skill(champ_fn, validation_rows)

    n_skill = _brier_skill(chal_fn, validation_rows)
    reasons: list[str] = []
    if n_skill - c_skill < MIN_SKILL_DELTA:
        reasons.append(
            f"brier skill {n_skill:+.4f} does not beat {'champion' if champion else 'market'} "
            f"{c_skill:+.4f} by {MIN_SKILL_DELTA}"
        )

    n_ev = _simulate_net_ev(chal_fn, validation_rows)
    if n_ev <= 0.0:
        reasons.append(f"simulated net-EV {n_ev:+.4f} not strictly positive")

    chal_pnl = [_simulate_net_ev(chal_fn, validation_rows[: i + 1]) for i in range(len(validation_rows))]
    n_dd = _max_drawdown(chal_pnl)
    if champ_fn is not None:
        champ_pnl = [_simulate_net_ev(champ_fn, validation_rows[: i + 1]) for i in range(len(validation_rows))]
        c_dd = _max_drawdown(champ_pnl)
        if n_dd > c_dd + 1e-9:
            reasons.append(f"max drawdown regressed ({n_dd:.4f} > champion {c_dd:.4f})")

    return GateResult(
        passed=not reasons,
        reasons=reasons,
        challenger_skill=n_skill,
        champion_skill=c_skill,
        challenger_net_ev=n_ev,
        max_drawdown=n_dd,
    )


def promote_champion(
    challenger: Candidate,
    metrics: dict[str, Any],
    models_dir: Path = MODELS_DIR,
) -> Path:
    """Write a versioned artifact + atomically swap the CURRENT_CHAMPION pointer."""
    import pickle

    models_dir.mkdir(parents=True, exist_ok=True)
    artifact = models_dir / f"champion_{challenger.version}.pkl"
    with artifact.open("wb") as fh:
        pickle.dump(challenger, fh)
    meta = models_dir / f"champion_{challenger.version}.json"
    meta.write_text(
        json.dumps(
            {
                "version": challenger.version,
                "feature_schema_version": challenger.feature_schema_version,
                "promoted_at": time.time(),
                "metrics": metrics,
            },
            indent=2,
        ),
        encoding="utf-8",
    )
    tmp = models_dir / "CURRENT_CHAMPION.tmp"
    tmp.write_text(challenger.version, encoding="utf-8")
    os.replace(tmp, models_dir / "CURRENT_CHAMPION")
    return models_dir / "CURRENT_CHAMPION"


def compute_adverse_selection(db_path: Path | str = "data/brain_dataset.db") -> dict[str, Any]:
    """Mean +15s / +60s markout drift over filled orders with BOTH markouts present.

    Strictly filters ``markout_15s IS NOT NULL AND markout_60s IS NOT NULL`` (never
    coerces NULL to 0.0) and excludes open fills. A fill whose +15s/+60s captures
    were skipped by a restart-within-60s is therefore EXCLUDED from the metric
    rather than polluting it with a fake 0.0 drift.
    """
    import sqlite3

    uri = f"file:{Path(db_path).resolve().as_posix()}?mode=ro"
    if not Path(db_path).exists():
        return {"n": 0, "adverse_15s": 0.0, "adverse_60s": 0.0}
    conn = sqlite3.connect(uri, uri=True)
    conn.row_factory = sqlite3.Row
    rows = conn.execute(
        "SELECT post_only_maker_price, markout_15s, markout_60s FROM execution_ledger "
        "WHERE fill_status != 'open' "
        "AND markout_15s IS NOT NULL AND markout_60s IS NOT NULL"
    ).fetchall()
    conn.close()
    if not rows:
        return {"n": 0, "adverse_15s": 0.0, "adverse_60s": 0.0}
    a15 = sum((r["markout_15s"] - (r["post_only_maker_price"] or 0.0)) for r in rows) / len(rows)
    a60 = sum((r["markout_60s"] - (r["post_only_maker_price"] or 0.0)) for r in rows) / len(rows)
    return {"n": len(rows), "adverse_15s": a15, "adverse_60s": a60}


#: Sleeve B (King-Strike) needs this many settled tail events before ANY automated
#: weight tuning is allowed. Until then it is observation-only.
MIN_KING_TAIL_EVENTS = 100


def evaluate_king_strike(
    db_path: Path | str = "data/brain_dataset.db",
    slippage_cents: float = 2.0,
) -> dict[str, Any]:
    """Sleeve B gate: Profit Factor + slippage-adjusted tail net-EV.

    Evaluated INDEPENDENTLY of Sleeve A (``evaluate_challenger``) — Sleeve A uses
    Brier skill + net-EV on ``shark_core`` rows, Sleeve B uses Profit Factor and a
    slippage-adjusted tail net-EV on ``king_strike`` setups. Returns ``ready=False``
    until ``MIN_KING_TAIL_EVENTS`` settled tail events exist, so a ~70% longshot
    loss rate can never trigger automated weight tuning on too little data.
    """
    import sqlite3

    path = Path(db_path)
    if not path.exists():
        return {
            "n": 0, "ready": False, "profit_factor": None, "tail_net_ev": None,
            "slippage_adjusted_net_ev": None,
            "reason": f"no data ({MIN_KING_TAIL_EVENTS} tail events required)",
        }
    uri = f"file:{path.resolve().as_posix()}?mode=ro"
    conn = sqlite3.connect(uri, uri=True)
    conn.row_factory = sqlite3.Row
    rows = conn.execute(
        "SELECT entry_price, outcome FROM king_strike_setups "
        "WHERE status='settled' AND entry_price IS NOT NULL AND outcome IS NOT NULL"
    ).fetchall()
    conn.close()

    n = len(rows)
    if n == 0:
        return {
            "n": 0, "ready": False, "profit_factor": None, "tail_net_ev": None,
            "slippage_adjusted_net_ev": None,
            "reason": f"no settled tail events ({MIN_KING_TAIL_EVENTS} required)",
        }

    gross_profit = 0.0
    gross_loss = 0.0
    net_ev = 0.0
    slip_ev = 0.0
    for r in rows:
        entry = float(r["entry_price"])
        won = int(r["outcome"]) == 1
        payoff = 1.0 if won else 0.0
        net_ev += payoff - entry
        slip_ev += payoff - entry - slippage_cents / 100.0
        if won:
            gross_profit += 1.0 - entry
        else:
            gross_loss += entry

    profit_factor = gross_profit / gross_loss if gross_loss > 0 else float("inf")
    ready = n >= MIN_KING_TAIL_EVENTS
    return {
        "n": n,
        "ready": ready,
        "profit_factor": round(profit_factor, 4) if profit_factor != float("inf") else None,
        "tail_net_ev": round(net_ev / n, 4),
        "slippage_adjusted_net_ev": round(slip_ev / n, 4),
        "reason": "" if ready else f"insufficient tail events ({n} < {MIN_KING_TAIL_EVENTS})",
    }


