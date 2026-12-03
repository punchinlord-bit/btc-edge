"""Zero-bloat microstructure lead-lag & unabsorbed-impulse edge engine.

A lightweight, sub-millisecond quantitative estimator that measures the predictive
lead of the primary ``BTC`` feed over a set of configurable *targets* (``SOL``,
``XRP``, ``KXBTCD_STRIKE``, ``POLY_15M``) and turns an *unabsorbed* BTC impulse into a
signed, fee-aware edge (``net_actionable_edge_bps``).

Constraints:

* **Zero bloat** — only ``numpy`` + the Python standard library.
* **Fail-open** — every public method is defensively guarded; sparse / warming data
  returns a neutral ``NEUTRAL_WARMUP``-style result and never raises.
* **O(1) ingestion** — ``on_tick`` is pure index arithmetic over pre-allocated NumPy
  circular ring buffers (600 slots @ 100ms = 60s), with lazy forward-fill.
"""

from __future__ import annotations

import math
import time
from dataclasses import dataclass

import numpy as np

# --- Tunables ---------------------------------------------------------------
BUCKET_MS = 100            # 100ms slot resolution
N_BUCKETS = 600            # 60 seconds of history
MIN_LAG = -15              # -1500ms (target leads BTC)
MAX_LAG = 30               # +3000ms (BTC leads target)
SWEEP_INTERVAL_MS = 200    # full cross-correlation sweep throttle per target
MIN_SAMPLES = 30           # min return samples before a valid sweep
STRONG_Z = 2.0             # strong BTC impulse (sigma) -> actionable catch-up
VETO_Z = 2.2               # stronger impulse where following is dangerous
CAUSALITY_MARGIN = 0.05    # positive-lag corr must beat negative-lag by this much
MIN_ABS_CORR = 0.15        # below this the lead-lag is treated as NOISE

SIGNAL_STRONG_LONG = "STRONG_LONG_LAG"
SIGNAL_STRONG_SHORT = "STRONG_SHORT_LAG"
SIGNAL_DEFENSIVE_VETO = "DEFENSIVE_VETO"
SIGNAL_NEUTRAL = "NEUTRAL"

REGIME_BTC_LEADING = "BTC_LEADING"
REGIME_TARGET_LEADING = "TARGET_LEADING"
REGIME_SYNCHRONOUS = "SYNCHRONOUS"
REGIME_NOISE = "NOISE"


def _clamp(v: float, lo: float, hi: float) -> float:
    return max(lo, min(hi, v))


@dataclass(slots=True)
class _StructuralParams:
    """Cached cross-correlation sweep result for one target (recomputed ≤200ms)."""

    optimal_lag: int = 0
    beta: float = 0.0
    r_squared: float = 0.0
    correlation_r: float = 0.0
    regime: str = REGIME_NOISE
    best_pos_corr: float = 0.0
    best_neg_corr: float = 0.0


class MicrostructureLeadLagEngine:
    """Fixed-memory lead-lag estimator keyed off ``time.perf_counter_ns()``."""

    def __init__(
        self,
        leader: str = "BTC",
        targets: tuple[str, ...] = ("SOL", "XRP", "KXBTCD_STRIKE", "POLY_15M"),
        *,
        bucket_ms: int = BUCKET_MS,
        n_buckets: int = N_BUCKETS,
        min_lag: int = MIN_LAG,
        max_lag: int = MAX_LAG,
        sweep_interval_ms: int = SWEEP_INTERVAL_MS,
        min_samples: int = MIN_SAMPLES,
        leader_symbol: str | None = None,
        window_seconds: float | None = None,
    ) -> None:
        # Friendly aliases so the integration can spell the leader + window either way.
        if leader_symbol is not None:
            leader = leader_symbol
        if window_seconds is not None:
            n_buckets = int(round(float(window_seconds) * 1000.0 / bucket_ms))
        self.leader = leader
        self.targets = list(targets)
        self.bucket_ms = bucket_ms
        self.n_buckets = n_buckets
        self.min_lag = min_lag
        self.max_lag = max_lag
        self.sweep_interval_ms = sweep_interval_ms
        self.min_samples = min_samples

        symbols = [leader] + self.targets
        self._log_price: dict[str, np.ndarray] = {s: np.full(n_buckets, np.nan) for s in symbols}
        self._ofi: dict[str, np.ndarray] = {s: np.zeros(n_buckets) for s in symbols}
        self._tick_count: dict[str, np.ndarray] = {s: np.zeros(n_buckets) for s in symbols}
        self._head: dict[str, int] = {s: -1 for s in symbols}
        self._last_log_price: dict[str, float] = {s: 0.0 for s in symbols}
        self._has_data: dict[str, bool] = {s: False for s in symbols}

        self._struct: dict[str, _StructuralParams] = {t: _StructuralParams() for t in self.targets}
        self._last_sweep_ns: dict[str, int] = {t: 0 for t in self.targets}

    # -- O(1) tick ingestion ---------------------------------------------------

    def on_tick(
        self,
        symbol: str,
        price: float,
        volume: float = 0.0,
        is_buyer_maker: bool | None = None,
        recv_ts_ns: int | None = None,
    ) -> None:
        """Ingest one tick into the symbol's 100ms bucket (O(1), never raises)."""
        if symbol not in self._log_price:
            return
        try:
            px = float(price)
        except (TypeError, ValueError):
            return
        if not (px > 0) or math.isnan(px):
            return

        ts_ns = int(recv_ts_ns) if recv_ts_ns is not None else time.perf_counter_ns()
        slot = ts_ns // (self.bucket_ms * 1_000_000)
        lp = math.log(px)
        head = self._head[symbol]

        if not self._has_data[symbol]:
            self._head[symbol] = slot
            self._log_price[symbol][slot % self.n_buckets] = lp
            self._last_log_price[symbol] = lp
            self._has_data[symbol] = True
            self._apply_flow(symbol, slot, volume, is_buyer_maker)
            return

        if slot == head:
            self._log_price[symbol][slot % self.n_buckets] = lp
            self._last_log_price[symbol] = lp
            self._apply_flow(symbol, slot, volume, is_buyer_maker)
            return

        gap = slot - head
        if gap >= self.n_buckets:
            # >60s gap: reset the buffer (stale data is worthless).
            self._log_price[symbol][:] = np.nan
            self._ofi[symbol][:] = 0.0
            self._tick_count[symbol][:] = 0
            self._log_price[symbol][slot % self.n_buckets] = lp
        else:
            for g in range(1, gap):
                self._log_price[symbol][(head + g) % self.n_buckets] = self._last_log_price[symbol]
            self._log_price[symbol][slot % self.n_buckets] = lp
        self._head[symbol] = slot
        self._last_log_price[symbol] = lp
        self._apply_flow(symbol, slot, volume, is_buyer_maker)

    def _apply_flow(self, symbol: str, slot: int, volume: float, is_buyer_maker: bool | None) -> None:
        idx = slot % self.n_buckets
        self._tick_count[symbol][idx] += 1.0
        vol = float(volume or 0.0)
        if is_buyer_maker is not None:
            self._ofi[symbol][idx] += vol if is_buyer_maker else -vol

    # -- helpers ---------------------------------------------------------------

    def _log_returns(self, symbol: str) -> np.ndarray:
        """Chronological log-return series (oldest→newest) for a symbol."""
        if not self._has_data[symbol]:
            return np.zeros(0)
        head = self._head[symbol]
        n = min(head + 1, self.n_buckets)
        idx = (np.arange(n) + (head - n + 1)) % self.n_buckets
        series = self._log_price[symbol][idx]
        series = series[~np.isnan(series)]
        if series.size < 2:
            return np.zeros(0)
        return np.diff(series)

    # -- cross-correlation sweep ----------------------------------------------

    def _sweep(self, target: str) -> _StructuralParams:
        """Bidirectional cross-correlation sweep over lag buckets [min_lag, max_lag].

        For lag ``k`` the correlation is ``corr(r_btc[t], r_target[t+k])``: ``k > 0``
        means BTC leads the target; ``k < 0`` means the target leads BTC.
        """
        r_btc = self._log_returns(self.leader)
        r_tgt = self._log_returns(target)
        m = min(len(r_btc), len(r_tgt))
        if m < self.min_samples:
            return _StructuralParams()

        best_pos_corr: float | None = None
        best_pos_lag = 0
        best_pos_beta = 0.0
        best_neg_corr: float | None = None
        best_neg_lag = 0

        for k in range(self.min_lag, self.max_lag + 1):
            if k >= 0:
                x = r_btc[0:m - k]
                y = r_tgt[k:m]
            else:
                x = r_btc[-k:m]
                y = r_tgt[0:m + k]
            length = m - abs(k)
            if length < self.min_samples:
                continue
            x = x[:length]
            y = y[:length]
            xv = float(np.var(x))
            if xv <= 0.0 or float(np.var(y)) <= 0.0:
                continue
            corr = float(np.corrcoef(x, y)[0, 1])
            if math.isnan(corr):
                continue
            beta = float(np.cov(x, y)[0, 1]) / xv
            if k > 0:
                if best_pos_corr is None or abs(corr) > abs(best_pos_corr):
                    best_pos_corr, best_pos_lag, best_pos_beta = corr, k, beta
            else:
                if best_neg_corr is None or abs(corr) > abs(best_neg_corr):
                    best_neg_corr, best_neg_lag = corr, k

        pc = best_pos_corr if best_pos_corr is not None else 0.0
        nc = best_neg_corr if best_neg_corr is not None else 0.0
        if abs(pc) < MIN_ABS_CORR and abs(nc) < MIN_ABS_CORR:
            return _StructuralParams(regime=REGIME_NOISE)

        if pc - nc > CAUSALITY_MARGIN:
            return _StructuralParams(
                optimal_lag=best_pos_lag, beta=best_pos_beta, r_squared=pc * pc,
                correlation_r=pc, regime=REGIME_BTC_LEADING,
                best_pos_corr=pc, best_neg_corr=nc,
            )
        if nc - pc > CAUSALITY_MARGIN:
            return _StructuralParams(
                optimal_lag=best_neg_lag, beta=0.0, r_squared=nc * nc,
                correlation_r=nc, regime=REGIME_TARGET_LEADING,
                best_pos_corr=pc, best_neg_corr=nc,
            )
        return _StructuralParams(
            optimal_lag=best_pos_lag if abs(pc) >= abs(nc) else best_neg_lag,
            beta=best_pos_beta if abs(pc) >= abs(nc) else 0.0,
            r_squared=max(pc, nc) ** 2, correlation_r=max(pc, nc),
            regime=REGIME_SYNCHRONOUS, best_pos_corr=pc, best_neg_corr=nc,
        )

    # -- edge evaluation -------------------------------------------------------

    def evaluate_edge(
        self,
        target_symbol: str,
        current_target_spread_bps: float = 0.0,
        fee_bps: float = 0.0,
    ) -> dict:
        """Compute the live unabsorbed-impulse edge for a target (fail-open).

        Returns a compact dict for the risk gate / narrator. The full sweep is
        throttled to ``sweep_interval_ms``; the live impulse gap is recomputed every
        call. Never raises — sparse data returns a neutral ``WARMUP`` result.
        """
        start_ns = time.perf_counter_ns()
        try:
            out = self._evaluate_impl(
                target_symbol,
                float(current_target_spread_bps or 0.0),
                float(fee_bps or 0.0),
            )
        except Exception:  # noqa: BLE001 - fail-open safety
            out = self._neutral(target_symbol, "WARMUP")
        out["compute_latency_us"] = (time.perf_counter_ns() - start_ns) / 1000.0
        return out

    def _neutral(self, target: str, status: str) -> dict:
        del target
        return {
            "status": status,
            "regime": REGIME_NOISE,
            "optimal_lag_ms": 0,
            "remaining_window_ms": 0,
            "correlation_r": 0.0,
            "dynamic_beta": 0.0,
            "btc_impulse_z": 0.0,
            "unabsorbed_edge_bps": 0.0,
            "net_actionable_edge_bps": 0.0,
            "signal": SIGNAL_NEUTRAL,
            "confidence_multiplier": 1.0,
            "compute_latency_us": 0.0,
        }

    def _evaluate_impl(self, target: str, spread_bps: float, fee_bps: float) -> dict:
        if target not in self._struct:
            return self._neutral(target, "WARMUP")

        now_ns = time.perf_counter_ns()
        if now_ns - self._last_sweep_ns[target] >= self.sweep_interval_ms * 1_000_000:
            self._struct[target] = self._sweep(target)
            self._last_sweep_ns[target] = now_ns
        sp = self._struct[target]

        r_btc = self._log_returns(self.leader)
        r_tgt = self._log_returns(target)
        m = min(len(r_btc), len(r_tgt))
        if m < self.min_samples:
            return self._neutral(target, "WARMUP")

        if sp.regime == REGIME_NOISE or abs(sp.correlation_r) < MIN_ABS_CORR:
            return self._build(target, "DECOUPLED", sp, 0.0, 0.0, 0.0, SIGNAL_NEUTRAL, 1.0)

        tau = max(1, abs(sp.optimal_lag))
        sigma_btc = float(np.std(r_btc))
        btc_impulse = float(np.sum(r_btc[-tau:]))
        btc_impulse_bps = btc_impulse * 1e4
        btc_impulse_z = btc_impulse / (sigma_btc * math.sqrt(tau)) if sigma_btc > 0 else 0.0

        expected_bps = btc_impulse_bps * sp.beta
        realized_bps = float(np.sum(r_tgt[-tau:])) * 1e4
        unabsorbed_bps = expected_bps - realized_bps
        net_bps = abs(unabsorbed_bps) - (spread_bps + fee_bps)

        signal = SIGNAL_NEUTRAL
        conf = 1.0
        if sp.regime == REGIME_BTC_LEADING:
            z = btc_impulse_z
            if z >= STRONG_Z and unabsorbed_bps > 0 and net_bps > 0:
                signal = SIGNAL_STRONG_LONG
                conf = _clamp(1.0 + 0.15 * (z - STRONG_Z) + 0.1 * abs(sp.correlation_r), 1.15, 1.35)
            elif z <= -STRONG_Z and unabsorbed_bps < 0 and net_bps > 0:
                signal = SIGNAL_STRONG_SHORT
                conf = _clamp(1.0 + 0.15 * (-z - STRONG_Z) + 0.1 * abs(sp.correlation_r), 1.15, 1.35)
            elif abs(z) >= VETO_Z:
                signal = SIGNAL_DEFENSIVE_VETO
                conf = 0.5
        # TARGET_LEADING / SYNCHRONOUS -> NEUTRAL (reverse-causality safety).

        return self._build(target, "ACTIVE", sp, btc_impulse_z, unabsorbed_bps, net_bps, signal, conf)

    def _build(
        self,
        target: str,
        status: str,
        sp: _StructuralParams,
        z: float,
        unabsorbed_bps: float,
        net_bps: float,
        signal: str,
        conf: float,
    ) -> dict:
        del target
        optimal_lag_ms = sp.optimal_lag * self.bucket_ms
        remaining = max(0, (self.max_lag - abs(sp.optimal_lag)) * self.bucket_ms)
        return {
            "status": status,
            "regime": sp.regime,
            "optimal_lag_ms": int(optimal_lag_ms),
            "remaining_window_ms": int(remaining),
            "correlation_r": round(sp.correlation_r, 4),
            "dynamic_beta": round(sp.beta, 4),
            "btc_impulse_z": round(z, 4),
            "unabsorbed_edge_bps": round(unabsorbed_bps, 2),
            "net_actionable_edge_bps": round(net_bps, 2),
            "signal": signal,
            "confidence_multiplier": round(conf, 4),
            "compute_latency_us": 0.0,
        }



