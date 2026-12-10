"""Lead/lag measurement between Coinbase BTC-USD and the official BRTI.

Method (defensible, simple, and explicit about its limits):

1. Both series are sampled onto a common 1-second UTC grid using the last
   genuine observation at or before each grid second. A grid point is valid for
   a series only if that observation is no older than ``max_staleness_s``
   (otherwise the point is treated as MISSING, not carried forward).
2. Log returns are taken over consecutive valid grid seconds.
3. For each lag k (seconds), the Pearson correlation between Coinbase returns
   at t and BRTI returns at t+k is computed on pairwise-complete samples.
   k > 0 means Coinbase moves FIRST (BRTI follows k seconds later).
4. Uncertainty: a Fisher-z 95% confidence interval for each correlation. The
   peak lag is reported only when its CI does not overlap the lag-0 CI and the
   sample is large enough; otherwise the verdict is INSUFFICIENT DATA or
   NO MEASURABLE LEAD.

Two time bases are supported: ``event`` (each source's own timestamps — CF
calculation time vs Coinbase match time; independent clocks) and ``receipt``
(our local arrival time — includes network paths). They answer different
questions and are reported separately.

BRTI is published ~1 Hz on this channel, so resolution is 1 s. BRTI is itself
computed from constituent exchanges (Coinbase among them), so a strong lag-0
correlation is expected and is not evidence of an exploitable edge. Historical
correlation is not a guaranteed predictive edge.
"""

from __future__ import annotations

import math
from bisect import bisect_right
from collections import deque
from dataclasses import dataclass
from typing import Any

import numpy as np

LAGS_REPORTED = (1, 3, 5, 10, 15, 30)
MIN_SAMPLES = 300  # five minutes of paired 1 s returns


@dataclass(slots=True)
class _Point:
    event_ms: int
    receipt_ms: int
    price: float


class LeadLagAnalyzer:
    def __init__(self, window_s: int = 1800, max_staleness_s: float = 2.0) -> None:
        self.window_s = window_s
        self.max_staleness_s = max_staleness_s
        cap = window_s * 40
        self._brti: deque[_Point] = deque(maxlen=cap)
        self._cb: deque[_Point] = deque(maxlen=cap)

    def add_brti(self, event_ms: int, receipt_ms: int, price: float) -> None:
        self._brti.append(_Point(event_ms, receipt_ms, price))

    def add_coinbase(self, event_ms: int, receipt_ms: int, price: float) -> None:
        self._cb.append(_Point(event_ms, receipt_ms, price))

    @staticmethod
    def _grid(points: list[_Point], basis: str, start_s: int, end_s: int, staleness_ms: float) -> np.ndarray:
        """Last-observation price at each grid second, NaN where stale/missing."""
        if not points:
            return np.full(end_s - start_s + 1, np.nan)
        key = (lambda p: p.event_ms) if basis == "event" else (lambda p: p.receipt_ms)
        pts = sorted(points, key=key)
        ts = [key(p) for p in pts]
        out = np.full(end_s - start_s + 1, np.nan)
        for i, sec in enumerate(range(start_s, end_s + 1)):
            t = sec * 1000
            j = bisect_right(ts, t) - 1
            if j >= 0 and t - ts[j] <= staleness_ms:
                out[i] = pts[j].price
        return out

    @staticmethod
    def _corr(x: np.ndarray, y: np.ndarray) -> tuple[float | None, int]:
        mask = np.isfinite(x) & np.isfinite(y)
        n = int(mask.sum())
        if n < 30:
            return None, n
        xv, yv = x[mask], y[mask]
        sx, sy = xv.std(), yv.std()
        if sx == 0 or sy == 0:
            return None, n
        r = float(((xv - xv.mean()) * (yv - yv.mean())).mean() / (sx * sy))
        return max(-1.0, min(1.0, r)), n

    @staticmethod
    def _ci(r: float, n: int) -> tuple[float, float]:
        if n <= 3:
            return (-1.0, 1.0)
        rc = max(-0.999999, min(0.999999, r))
        z = math.atanh(rc)
        se = 1.0 / math.sqrt(n - 3)
        return (math.tanh(z - 1.96 * se), math.tanh(z + 1.96 * se))

    def analyze(self, basis: str = "event", now_ms: int | None = None, max_lag: int = 30) -> dict[str, Any]:
        brti = list(self._brti)
        cb = list(self._cb)
        result: dict[str, Any] = {
            "basis": basis,
            "windowS": self.window_s,
            "resolutionS": 1,
            "maxStalenessS": self.max_staleness_s,
            "verdict": "INSUFFICIENT DATA",
            "leadSeconds": None,
            "leader": None,
            "peakCorrelation": None,
            "peakCi95": None,
            "lag0Correlation": None,
            "lag0Ci95": None,
            "samples": 0,
            "coverage": None,
            "byLag": [],
            "notes": [
                "1 s resolution (BRTI channel ≈ 1 Hz).",
                "BRTI includes Coinbase as a constituent; lag-0 correlation is expected.",
                "Historical correlation is not a guaranteed predictive edge.",
            ],
        }
        if not brti or not cb:
            result["reason"] = "need both BRTI and Coinbase observations"
            return result
        key = (lambda p: p.event_ms) if basis == "event" else (lambda p: p.receipt_ms)
        end_ms = min(max(key(p) for p in brti), max(key(p) for p in cb))
        if now_ms is not None:
            end_ms = min(end_ms, now_ms)
        start_ms = max(min(key(p) for p in brti), min(key(p) for p in cb), end_ms - self.window_s * 1000)
        start_s, end_s = start_ms // 1000 + 1, end_ms // 1000
        if end_s - start_s < 60:
            result["reason"] = "less than one minute of overlapping data"
            return result
        stale = self.max_staleness_s * 1000
        gb = self._grid(brti, basis, start_s, end_s, stale)
        gc = self._grid(cb, basis, start_s, end_s, max(stale, 5000.0))
        with np.errstate(divide="ignore", invalid="ignore"):
            rb = np.diff(np.log(gb))
            rc = np.diff(np.log(gc))
        both = np.isfinite(rb) & np.isfinite(rc)
        result["coverage"] = round(float(both.mean()), 4) if len(both) else None
        rows = []
        for k in range(-max_lag, max_lag + 1):
            if k >= 0:
                x, y = rc[: len(rc) - k] if k else rc, rb[k:]
            else:
                x, y = rc[-k:], rb[: len(rb) + k]
            r, n = self._corr(x, y)
            rows.append({"lag": k, "r": r, "n": n, "ci95": list(self._ci(r, n)) if r is not None else None})
        by = {row["lag"]: row for row in rows}
        lag0 = by[0]
        result["samples"] = lag0["n"]
        result["lag0Correlation"] = lag0["r"]
        result["lag0Ci95"] = lag0["ci95"]
        result["byLag"] = [
            {"lag": k, "coinbaseLeads": by[k], "brtiLeads": by[-k]} for k in LAGS_REPORTED if k <= max_lag
        ]
        valid = [row for row in rows if row["r"] is not None]
        if lag0["n"] < MIN_SAMPLES or not valid:
            result["reason"] = f"need ≥{MIN_SAMPLES} paired 1 s returns (have {lag0['n']})"
            return result
        peak = max(valid, key=lambda row: row["r"])
        result["peakCorrelation"] = peak["r"]
        result["peakCi95"] = peak["ci95"]
        if peak["lag"] == 0:
            result["verdict"] = "NO MEASURABLE LEAD"
            result["leadSeconds"] = 0
            return result
        if lag0["r"] is not None and lag0["ci95"] is not None and peak["ci95"][0] <= lag0["ci95"][1]:
            result["verdict"] = "NO MEASURABLE LEAD"
            result["reason"] = f"peak at {peak['lag']:+d}s not distinguishable from lag 0 (95% CIs overlap)"
            result["leadSeconds"] = 0
            return result
        result["leadSeconds"] = abs(peak["lag"])
        result["leader"] = "COINBASE" if peak["lag"] > 0 else "BRTI"
        result["verdict"] = "MEASURED"
        return result
