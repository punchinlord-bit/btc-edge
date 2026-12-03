"""Online Probability Calibration, Fill-Toxicity Discounting, & Autonomous Weight-Adaptation.

A bounded-autonomy layer that sits between the raw ensemble probability and the risk
gate. It:

* captures raw, undigested microstructure at the decision tick (``DecisionTickRecord``);
* recalibrates the model's probability (Platt scaling + PAVA isotonic fallback) so a
  raw ``0.60`` finally *means* ~60% win-rate, clamped to ``±0.12``;
* estimates the adverse-selection ("winner's curse") penalty on resting maker fills and
  discounts the effective probability by it;
* adapts sub-strategy weights online via the Hedge algorithm (floor 0.05) and rolls
  back to a static baseline automatically via a CUSUM circuit breaker.

All autonomous updates write strictly to an atomic, versioned state file
(``data/live_calibration.json`` + ``data/calibration_history/``) with clamped bounds and
CUSUM rollback — they never touch code files or unclamp risk limits.
"""

from __future__ import annotations

import contextlib
import json
import logging
import math
import os
import time
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Any

import numpy as np

logger = logging.getLogger(__name__)

MAX_CALIBRATION_SHIFT = 0.12
DECAY_HALF_LIFE = 250          # exponential sample-decay half-life, in windows
ISOTONIC_MIN_SAMPLES = 100     # PAVA fallback only once >= 100 resolved samples
TOXICITY_MIN_SAMPLES = 30      # Empirical-Bayes shrinkage threshold
TOXICITY_CLAMP = 0.08          # [0.00, 0.08] adverse-selection penalty cap
HEDGE_ETA = 0.05
HEDGE_FLOOR = 0.05
CUSUM_THRESHOLD_SIGMA = 2.0
CUSUM_MIN_TRADES = 15
MAX_HISTORY_VERSIONS = 10

CALIBRATION_PATH = "data/live_calibration.json"
CALIBRATION_HISTORY_DIR = "data/calibration_history"

# Feed-health guards: freeze learning when the book is stale or the feed is slow.
STALE_BOOK_MAX_AGE_SEC = 2.0
FEED_LATENCY_MAX_SEC = 2.0


def _logit(p: float) -> float:
    p = min(max(p, 1e-6), 1.0 - 1e-6)
    return math.log(p / (1.0 - p))


def _sigmoid(x: float) -> float:
    return 1.0 / (1.0 + math.exp(-x))


@dataclass(slots=True)
class DecisionTickRecord:
    """Raw, undigested microstructure at the exact decision tick ($t_0$)."""

    ts: float
    venue: str
    side: str
    raw_model_prob: float
    sub_agent_probs: dict[str, float]
    normalized_strike_dist: float
    book_imbalance: float
    kalshi_mid_price: float
    seconds_to_expiry: float
    entry_price: float
    execution_lifecycle: str  # maker_filled | maker_ttl_canceled | risk_blocked
    markout_1s: float | None = None
    markout_5s: float | None = None
    markout_30s: float | None = None
    fill_price: float | None = None
    y: int | None = None
    stale: bool = False

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


class LiveCalibrationState:
    """Atomic, versioned persistence of the calibration state (never code files)."""

    def __init__(self, path: str = CALIBRATION_PATH,
                 history_dir: str = CALIBRATION_HISTORY_DIR) -> None:
        self.path = path
        self.history_dir = history_dir
        self.state = self._load()

    @staticmethod
    def _baseline() -> dict[str, Any]:
        return {
            "version": 0,
            "weights": {"momentum": 0.35, "orderflow": 0.35, "volatility": 0.30},
            "platt_a": 0.0,
            "platt_b": 1.0,
            "maker_toxicity_penalty": 0.0,
            "cusum_stat": 0.0,
            "n_resolved": 0,
            "circuit_breaker_tripped": False,
            "updated_at": time.time(),
        }

    def _load(self) -> dict[str, Any]:
        p = Path(self.path)
        if not p.exists():
            return self._baseline()
        try:
            with p.open("r", encoding="utf-8") as fh:
                return json.load(fh)
        except (json.JSONDecodeError, OSError):
            return self._baseline()

    def save(self, state: dict[str, Any] | None = None) -> None:
        """Persist atomically, rotating the previous version into history (last 10)."""
        if state is None:
            state = self.state
        state = dict(state)
        state["version"] = int(state.get("version", 0)) + 1
        state["updated_at"] = time.time()
        # Rotate history.
        with contextlib.suppress(OSError, json.JSONDecodeError):
            prev = self._load()
            hdir = Path(self.history_dir)
            hdir.mkdir(parents=True, exist_ok=True)
            ts = int(time.time() * 1000)
            (hdir / f"calibration_v{prev.get('version', 0)}_{ts}.json").write_text(
                json.dumps(prev, indent=2), encoding="utf-8"
            )
            # Keep only the last MAX_HISTORY_VERSIONS files.
            files = sorted(hdir.glob("calibration_*.json"), key=lambda f: f.stat().st_mtime)
            for old in files[:-MAX_HISTORY_VERSIONS]:
                with contextlib.suppress(OSError):
                    old.unlink()
        self.state = state
        path = Path(self.path)
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp = path.with_suffix(".tmp")
        with tmp.open("w", encoding="utf-8") as fh:
            json.dump(state, fh, indent=2)
        os.replace(tmp, path)


class ProbabilityCalibrator:
    """Platt scaling (log-odds) with PAVA isotonic fallback; exponential decay."""

    def __init__(self, half_life: int = DECAY_HALF_LIFE) -> None:
        self.half_life = half_life
        self._raw: list[float] = []
        self._y: list[int] = []
        self._ages: list[int] = []
        self._a = 0.0
        self._b = 1.0
        self._isotonic: list[tuple[float, float]] = []

    @property
    def n(self) -> int:
        return len(self._raw)

    def update(self, raw_prob: float, y: int) -> None:
        """Add one resolved (raw_prob, outcome) pair and refit (decayed)."""
        self._raw.append(raw_prob)
        self._y.append(int(y))
        self._ages.append(0)
        for i in range(len(self._ages) - 1):
            self._ages[i] += 1
        self._refit()

    def _weights(self) -> np.ndarray:
        if not self._raw:
            return np.array([], dtype=float)
        return np.array([0.5 ** (a / self.half_life) for a in self._ages], dtype=float)

    def _refit(self) -> None:
        if len(self._raw) < 2:
            self._a, self._b = 0.0, 1.0
            return
        x = np.array([_logit(p) for p in self._raw], dtype=float)
        y = np.array(self._y, dtype=float)
        w = self._weights()
        self._a, self._b = self._fit_platt(x, y, w)
        if len(self._raw) >= ISOTONIC_MIN_SAMPLES:
            self._isotonic = self._fit_pava(self._raw, self._y, w)

    @staticmethod
    def _fit_platt(x: np.ndarray, y: np.ndarray, w: np.ndarray) -> tuple[float, float]:
        """Weighted 2-parameter logistic regression (a few Newton steps)."""
        a, b = 0.0, 1.0
        for _ in range(12):
            z = a + b * x
            p = 1.0 / (1.0 + np.exp(-z))
            g_a = float(np.sum(w * (p - y)))
            g_b = float(np.sum(w * (p - y) * x))
            q = p * (1.0 - p)
            h_aa = float(np.sum(w * q))
            h_ab = float(np.sum(w * q * x))
            h_bb = float(np.sum(w * q * x * x))
            det = h_aa * h_bb - h_ab * h_ab
            if abs(det) < 1e-12:
                # Degenerate (e.g. all raw probs identical): calibrated = base rate.
                wsum = float(np.sum(w))
                mean_y = float(np.sum(w * y) / wsum) if wsum > 0 else 0.5
                return _logit(mean_y), 0.0
            da = (-g_a * h_bb + g_b * h_ab) / det
            db = (g_a * h_ab - g_b * h_aa) / det
            a += da
            b += db
            if abs(da) < 1e-6 and abs(db) < 1e-6:
                break
        return a, b

    @staticmethod
    def _fit_pava(raw: list[float], y: list[int], w: np.ndarray) -> list[tuple[float, float]]:
        """Pool-Adjacent-Violators isotonic regression (weighted running means)."""
        order = sorted(range(len(raw)), key=lambda i: raw[i])
        groups: list[list[float]] = []
        for i in order:
            groups.append([1.0, y[i] * w[i], w[i], raw[i]])
        changed = True
        while changed:
            changed = False
            for gi in range(len(groups) - 1):
                g0, g1 = groups[gi], groups[gi + 1]
                m0 = g0[1] / g0[2] if g0[2] > 0 else 0.0
                m1 = g1[1] / g1[2] if g1[2] > 0 else 0.0
                if m0 > m1:
                    groups[gi] = [g0[0] + g1[0], g0[1] + g1[1], g0[2] + g1[2], g1[3]]
                    groups.pop(gi + 1)
                    changed = True
                    break
        return [(g[3], (g[1] / g[2]) if g[2] > 0 else 0.0) for g in groups]

    def _isotonic_lookup(self, p: float) -> float | None:
        if not self._isotonic:
            return None
        val: float | None = None
        for x, m in self._isotonic:
            if p >= x:
                val = m
            else:
                break
        return val

    def _platt_prob(self, raw_prob: float) -> float:
        z = self._a + self._b * _logit(raw_prob)
        return _sigmoid(z)

    def calibrate_probability(self, raw_prob: float, side: str = "up") -> float:
        """Return the calibrated win probability for the given side, clamped ±0.12."""
        del side
        if self.n < 2:
            return raw_prob
        cal = self._platt_prob(raw_prob)
        # Only fall back to isotonic when Platt is strictly INVERTED (b < 0). A b == 0
        # fit is the degenerate base-rate case and is already correct; the isotonic
        # step-function is meaningless on identical-x data and would corrupt it.
        if self._b < 0 and self._isotonic:
            iso = self._isotonic_lookup(raw_prob)
            if iso is not None:
                cal = iso
        shift = cal - raw_prob
        if shift > MAX_CALIBRATION_SHIFT:
            cal = raw_prob + MAX_CALIBRATION_SHIFT
        elif shift < -MAX_CALIBRATION_SHIFT:
            cal = raw_prob - MAX_CALIBRATION_SHIFT
        return round(min(0.99, max(0.01, cal)), 4)


class ToxicityEstimator:
    """Fill-conditioned adverse-selection ("winner's curse") penalty."""

    def __init__(self, min_samples: int = TOXICITY_MIN_SAMPLES,
                 clamp: float = TOXICITY_CLAMP) -> None:
        self.min_samples = min_samples
        self.clamp = clamp
        self._filled_y: list[int] = []
        self._canceled_y: list[int] = []

    def update(self, lifecycle: str, y: int) -> None:
        if lifecycle == "maker_filled":
            self._filled_y.append(int(y))
        elif lifecycle == "maker_ttl_canceled":
            self._canceled_y.append(int(y))

    def penalty(self) -> float:
        """``max(0, E[y|ttl_canceled] - E[y|maker_filled])``, EB-shrunk + clamped."""
        if len(self._filled_y) < self.min_samples or len(self._canceled_y) < self.min_samples:
            return 0.0
        e_filled = float(np.mean(self._filled_y))
        e_canceled = float(np.mean(self._canceled_y))
        raw = max(0.0, e_canceled - e_filled)
        n = min(len(self._filled_y), len(self._canceled_y))
        shrink = n / (n + self.min_samples)
        return round(min(self.clamp, raw * shrink), 4)


class HedgeWeightEngine:
    """Online multiplicative-weights (Hedge) adaptation over sub-strategy signals."""

    def __init__(self, weights: dict[str, float] | None = None,
                 eta: float = HEDGE_ETA, floor: float = HEDGE_FLOOR) -> None:
        self.eta = eta
        self.floor = floor
        self.weights = dict(weights or {"momentum": 0.35, "orderflow": 0.35, "volatility": 0.30})

    def update(self, agent_signals: dict[str, float], y: int) -> dict[str, float]:
        """Score each agent by Brier loss and multiplicatively re-weight."""
        for agent, prob in agent_signals.items():
            if agent not in self.weights:
                self.weights[agent] = 1.0 / max(1, len(self.weights) + 1)
            loss = (float(prob) - float(y)) ** 2
            self.weights[agent] *= math.exp(-self.eta * loss)
        total = sum(self.weights.values()) or 1.0
        for agent in self.weights:
            self.weights[agent] = self.weights[agent] / total
        self._apply_floor()
        return dict(self.weights)

    def _apply_floor(self) -> None:
        """Normalize to sum 1 while strictly respecting the uniform floor."""
        n = len(self.weights)
        if n == 0:
            return
        fixed = [a for a in self.weights if self.weights[a] <= self.floor + 1e-12]
        free = [a for a in self.weights if a not in fixed]
        if not free:
            for a in self.weights:
                self.weights[a] = 1.0 / n
            return
        for a in fixed:
            self.weights[a] = self.floor
        free_sum = sum(self.weights[a] for a in free)
        remaining = 1.0 - self.floor * len(fixed)
        for a in free:
            self.weights[a] = (
                self.weights[a] * remaining / free_sum if free_sum > 0
                else remaining / len(free)
            )
        for a in self.weights:
            self.weights[a] = round(self.weights[a], 6)


class CUSUMCircuitBreaker:
    """Tracks live-vs-baseline Brier degradation; auto-rolls back past a threshold."""

    def __init__(self, threshold_sigma: float = CUSUM_THRESHOLD_SIGMA,
                 min_trades: int = CUSUM_MIN_TRADES) -> None:
        self.threshold_sigma = threshold_sigma
        self.min_trades = min_trades
        self.cusum = 0.0
        self.n = 0
        self._residuals: list[float] = []
        self.tripped = False

    def update(self, live_brier: float, baseline_brier: float) -> bool:
        """Feed one residual; returns True when the breaker trips."""
        residual = live_brier - baseline_brier
        self._residuals.append(residual)
        self.n += 1
        self.cusum = max(0.0, self.cusum + residual)
        if self.n < self.min_trades:
            return False
        sigma = float(np.std(self._residuals)) if len(self._residuals) > 1 else 0.0
        if sigma > 0 and self.cusum > self.threshold_sigma * sigma:
            self.tripped = True
            return True
        return False

    def reset(self) -> None:
        self.cusum = 0.0
        self.n = 0
        self._residuals.clear()
        self.tripped = False


class CalibrationEngine:
    """Orchestrator tying the calibrator, toxicity estimator, hedge weights and CUSUM."""

    def __init__(self, path: str = CALIBRATION_PATH,
                 history_dir: str = CALIBRATION_HISTORY_DIR) -> None:
        self.persist = LiveCalibrationState(path, history_dir)
        s = self.persist.state
        self.calibrator = ProbabilityCalibrator()
        self.calibrator._a = float(s.get("platt_a", 0.0))
        self.calibrator._b = float(s.get("platt_b", 1.0))
        self.toxicity = ToxicityEstimator()
        self.hedge = HedgeWeightEngine(weights=s.get("weights"))
        self.breaker = CUSUMCircuitBreaker()
        self.breaker.cusum = float(s.get("cusum_stat", 0.0))
        self.breaker.tripped = bool(s.get("circuit_breaker_tripped", False))
        self._baseline_weights = dict(self.hedge.weights)
        self._ticks: list[DecisionTickRecord] = []

    @property
    def maker_toxicity_penalty(self) -> float:
        return self.toxicity.penalty()

    def calibrate_probability(self, raw_prob: float, side: str = "up") -> float:
        return self.calibrator.calibrate_probability(raw_prob, side)

    def effective_probability(self, raw_prob: float, side: str = "up") -> float:
        cal = self.calibrate_probability(raw_prob, side)
        return round(max(0.01, cal - self.maker_toxicity_penalty), 4)

    def record_tick(self, record: DecisionTickRecord) -> None:
        self._ticks.append(record)
        if len(self._ticks) > 5000:
            self._ticks = self._ticks[-5000:]

    def sample_mid(self, now: float, mid: float) -> None:
        """Update in-flight 1s/5s/30s markouts for maker-filled ticks (best-effort)."""
        for tick in self._ticks:
            if tick.fill_price is None or tick.markout_30s is not None:
                continue
            dt = now - tick.ts
            if tick.markout_1s is None and dt >= 1.0:
                tick.markout_1s = mid
            if tick.markout_5s is None and dt >= 5.0:
                tick.markout_5s = mid
            if dt >= 30.0:
                tick.markout_30s = mid

    def on_settlement(
        self,
        *,
        raw_prob: float,
        y: int,
        sub_agent_probs: dict[str, float] | None = None,
        lifecycle: str | None = None,
        baseline_brier: float | None = None,
        stale: bool = False,
    ) -> dict[str, Any]:
        """Update all online learners after a resolved window; freezes when stale."""
        if stale:
            return {"skip_update": True, "reason": "stale_book_or_slow_feed"}
        self.calibrator.update(raw_prob, int(y))
        cal = self.calibrator.calibrate_probability(raw_prob)
        if sub_agent_probs:
            self.hedge.update(sub_agent_probs, int(y))
        if lifecycle is not None:
            self.toxicity.update(lifecycle, int(y))
        live_brier = (cal - int(y)) ** 2
        base_brier = baseline_brier if baseline_brier is not None else (raw_prob - int(y)) ** 2
        tripped = self.breaker.update(live_brier, base_brier)
        if tripped:
            self._rollback_to_baseline()
        self._save()
        return {"skip_update": False, "circuit_breaker_tripped": tripped}

    def _rollback_to_baseline(self) -> None:
        self.hedge.weights = dict(self._baseline_weights)
        self.calibrator._a = 0.0
        self.calibrator._b = 1.0
        self.calibrator._isotonic = []
        self.breaker.reset()
        logger.warning("CUSUM circuit breaker tripped: rolled back to baseline")

    def _save(self) -> None:
        self.persist.save({
            "weights": self.hedge.weights,
            "platt_a": round(self.calibrator._a, 6),
            "platt_b": round(self.calibrator._b, 6),
            "maker_toxicity_penalty": self.toxicity.penalty(),
            "cusum_stat": round(self.breaker.cusum, 6),
            "n_resolved": self.calibrator.n,
            "circuit_breaker_tripped": self.breaker.tripped,
        })


# ---------------------------------------------------------------------------
# History backfill (populates the calibrator + tick log from resolved windows)
# ---------------------------------------------------------------------------
def backfill_from_trades_jsonl(engine: CalibrationEngine,
                               path: str = "data/trades.jsonl") -> int:
    """Feed resolved (raw_prob, outcome) pairs from ``trades.jsonl`` into the engine.

    Groups signal/settle records by 15m window, resolves each window's outcome, and
    updates the calibrator + tick log so ``--validate`` can score the historical logs.
    """
    p = Path(path)
    if not p.exists():
        return 0
    rows: list[dict[str, Any]] = []
    with p.open("r", encoding="utf-8") as fh:
        for line in fh:
            line = line.strip()
            if not line:
                continue
            try:
                rows.append(json.loads(line))
            except json.JSONDecodeError:
                continue

    # Group into windows: wid -> {signals: [...], settles: [...], tf, venue}.
    windows: dict[str, dict[str, Any]] = {}
    for r in rows:
        tf = int(r.get("tf") or 900)
        ts = float(r.get("ts") or 0.0)
        if ts <= 0:
            continue
        venue = str(r.get("venue") or "kalshi")
        window_ts = (int(ts) // tf) * tf
        wid = f"{venue}-{tf}-{window_ts}"
        w = windows.setdefault(wid, {"venue": venue, "tf": tf, "signals": [], "settles": []})
        if r.get("type") == "signal":
            w["signals"].append(r)
        elif r.get("type") == "settle":
            w["settles"].append(r)

    resolved = 0
    for w in windows.values():
        outcome = _outcome_from_settles(w["settles"])
        if outcome is None:
            continue
        y = 1 if outcome == "up" else 0
        for s in w["signals"]:
            raw_prob = float(s.get("prob") or 0.5)
            entry = float(s.get("price") or 0.0)
            side = str(s.get("side") or "up")
            lifecycle = str(s.get("entry_mode") or "risk_blocked")
            engine.calibrator.update(raw_prob, y)
            if lifecycle in ("maker_filled", "maker_ttl_canceled"):
                engine.toxicity.update(lifecycle, y)
            engine.record_tick(DecisionTickRecord(
                ts=float(s.get("ts") or 0.0), venue=w["venue"], side=side,
                raw_model_prob=raw_prob, sub_agent_probs={
                    "momentumAgent": raw_prob, "orderflowAgent": raw_prob,
                    "volatilityAgent": raw_prob,
                },
                normalized_strike_dist=0.0, book_imbalance=0.0,
                kalshi_mid_price=(entry if entry > 0 else 0.5),
                seconds_to_expiry=0.0, entry_price=(entry if entry > 0 else 0.5),
                execution_lifecycle=lifecycle,
                fill_price=(entry if lifecycle == "maker_filled" else None),
                y=y,
            ))
            resolved += 1
    return resolved


def _outcome_from_settles(settles: list[dict[str, Any]]) -> str | None:
    votes: dict[str, int] = {}
    for s in settles:
        pnl = float(s.get("pnl") or 0.0)
        side = str(s.get("side") or "up")
        won = side if pnl > 0 else ("down" if side == "up" else "up")
        votes[won] = votes.get(won, 0) + 1
    return max(votes, key=votes.get) if votes else None


# ---------------------------------------------------------------------------
# Validators (objective ground-truth metrics)
# ---------------------------------------------------------------------------
def brier_skill_score(calibrated_probs: list[float], ys: list[int],
                      market_mids: list[float]) -> float:
    """``1 - Brier_calibrated / Brier_market_mid`` (must be > 0 to prove edge)."""
    if not calibrated_probs:
        return 0.0
    b_cal = float(np.mean([(p - y) ** 2 for p, y in zip(calibrated_probs, ys, strict=False)]))
    b_mid = float(np.mean([(m - y) ** 2 for m, y in zip(market_mids, ys, strict=False)]))
    if b_mid <= 0:
        return 0.0
    return round(1.0 - b_cal / b_mid, 4)


def expected_calibration_error(probs: list[float], ys: list[int], n_bins: int = 10) -> float:
    """Expected Calibration Error across probability bins (target < 0.025)."""
    if not probs:
        return 0.0
    bins = np.linspace(0.0, 1.0, n_bins + 1)
    total = 0.0
    count = 0
    for i in range(n_bins):
        lo, hi = bins[i], bins[i + 1]
        idx = [j for j, p in enumerate(probs) if lo <= p < hi or (i == n_bins - 1 and p <= hi)]
        if not idx:
            continue
        conf = float(np.mean([probs[j] for j in idx]))
        acc = float(np.mean([ys[j] for j in idx]))
        total += abs(acc - conf) * len(idx)
        count += len(idx)
    return round(total / count, 4) if count else 0.0


def mean_markout_5s(ticks: list[DecisionTickRecord]) -> float:
    """Mean 5-second post-fill markout (mid_t5s - fill_price) on maker fills."""
    vals = [t.markout_5s - t.fill_price
            for t in ticks
            if t.fill_price is not None and t.markout_5s is not None]
    return round(float(np.mean(vals)), 6) if vals else 0.0


def edge_capture_ratio(realized_cents: list[float], predicted_edges: list[float]) -> float:
    """Actual cents won per contract / mean predicted net edge."""
    if not realized_cents or not predicted_edges:
        return 0.0
    mean_edge = float(np.mean(predicted_edges))
    if abs(mean_edge) < 1e-9:
        return 0.0
    return round(float(np.mean(realized_cents)) / mean_edge, 4)


def validate_engine(engine: CalibrationEngine) -> dict[str, float]:
    """Compute the 4 non-negotiable metrics from the engine's recorded ticks."""
    ticks = getattr(engine, "_ticks", [])
    resolved = [t for t in ticks if t.y is not None]
    cal_probs = [engine.calibrate_probability(t.raw_model_prob, t.side) for t in resolved]
    ys = [t.y for t in resolved]
    mids = [t.kalshi_mid_price for t in resolved]
    realized = [1.0 if t.y == 1 else -t.entry_price for t in resolved]
    edges = [t.raw_model_prob - t.entry_price for t in resolved]
    return {
        "brier_skill_score": brier_skill_score(cal_probs, ys, mids),
        "ece": expected_calibration_error(cal_probs, ys),
        "mean_markout_5s": mean_markout_5s(ticks),
        "edge_capture_ratio": edge_capture_ratio(realized, edges),
    }


# ---------------------------------------------------------------------------
# Singleton + CLI
# ---------------------------------------------------------------------------
_engine: CalibrationEngine | None = None


def get_calibration_engine() -> CalibrationEngine:
    """Process-wide singleton (initialized lazily, fail-safe to a fresh engine)."""
    global _engine
    if _engine is None:
        _engine = CalibrationEngine()
    return _engine


def reset_calibration_engine() -> None:
    """Reset the singleton to a fresh engine (used for test isolation)."""
    global _engine
    _engine = CalibrationEngine()


def main(argv: list[str] | None = None) -> int:
    import argparse

    parser = argparse.ArgumentParser(description="Autonomous calibration engine")
    parser.add_argument("--validate", action="store_true", help="print the 4 validators")
    args = parser.parse_args(argv)
    engine = get_calibration_engine()
    if args.validate:
        backfill_from_trades_jsonl(engine)
        for k, v in validate_engine(engine).items():
            print(f"{k}: {v}")
        return 0
    print(f"toxicity_penalty={engine.maker_toxicity_penalty}")
    print(f"weights={engine.hedge.weights}")
    print(f"cusum={engine.breaker.cusum} tripped={engine.breaker.tripped}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

