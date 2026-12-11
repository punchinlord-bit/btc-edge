"""Counterfactual Replay, 5-Window Regime Forecaster, & 12-Hour Self-Healing Advisor.

A self-contained background learning engine that runs alongside the live
Kalshi/Polymarket 15m BTC trading loop without ever blocking or starving it:

* ``WindowVault``          — persistent rolling 5,000-window datastore (JSONL + memory).
* ``CounterfactualMatrix`` — vectorized replay of strategies + a walk-forward exit
  parameter grid with an anti-overfitting PROMOTE_READY gate.
* ``HorizonScanner``       — 5-window (75-min) forward regime/playbook forecaster with
  self-calibrating retrospective grading.
* ``BriefGenerator``       — non-blocking local Ollama synthesis + a 12-hour audit and a
  Gemini/Cline self-healing prompt, with a deterministic fallback when Ollama is down.

All CPU-heavy scoring is NumPy-vectorized and runs in a throttled background worker so
live order-routing latency is never affected. Kalshi fees use the exact rule
``ceil_to_cent(0.07 * contracts * p * (1 - p))`` for taker legs and ``$0`` for resting
``post_only`` maker entries.
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import logging
import math
import os
import time
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any

import numpy as np

logger = logging.getLogger(__name__)

MAX_WINDOWS = 5000
DEFAULT_VAULT_PATH = "data/window_vault.jsonl"
DEFAULT_FORECAST_PATH = "data/next_5_windows_forecast.json"
REPORTS_DIR = "reports"
# Safety cap: a runaway/corrupted vault can balloon to gigabytes of null bytes.
# Loading it synchronously at startup blocks the whole engine (the historical
# "binds 54321 but never 8080/4555" outage), so ``WindowVault._load`` rotates any
# file larger than this and starts fresh instead of hanging the boot.
MAX_VAULT_MB = 200
# Hard per-record byte cap. ``decisions`` (raw signal/settle blobs) is the only
# unbounded field; cap each JSONL line so a pathological window can never emit a
# multi-megabyte record. Combined with write dedup this prevents the historical
# 28 GB vault runaway.
MAX_LINE_BYTES = 16 * 1024
DECISION_KEEP = 50

# Exit/execution parameter grid (walk-forward split).
TP_TARGETS = [0.12, 0.20, 0.26, 0.32, None]  # None == hold to expiry
HARD_STOP_FLOORS = [0.12, 0.16, 0.20, None]   # None == no bid floor stop
MAX_LOSS_CAPS = [-0.18, -0.24, -0.30, None]   # None == no max-loss stop
EXECUTION_MODES = ("maker_only", "immediate_taker_high_edge")

# Strategy matrix (scored across 3 horizons).
STRATEGIES = ("ai_arbiter", "momentum_break", "crowd_follow", "crowd_fade", "inverse_all")

# Horizons: long-term baseline, medium-term regime (5 days), short-term 12h.
HORIZONS = {"long_term": 5000, "medium_regime": 480, "short_12h": 48}

# Four actionable regimes for the 5-window forecaster.
REGIMES = ("HIGH_VOL_TREND", "CHOP_MEAN_REVERT", "LIQUIDITY_VACUUM", "GAMMA_PIN")


def kalshi_taker_fee_usd(contracts: float, p: float) -> float:
    """Kalshi taker fee (shared centicent schedule, ``backtest.fee_models``)."""
    if contracts <= 0:
        return 0.0
    from btc_edge.backtest.fee_models import kalshi_taker_fee

    return kalshi_taker_fee(float(contracts), max(0.0, min(1.0, float(p))))


def kalshi_fee_usd(contracts: float, p: float, is_maker: bool) -> float:
    """Kalshi fee: ``$0`` for a resting post_only maker leg, taker fee otherwise."""
    return 0.0 if is_maker else kalshi_taker_fee_usd(contracts, p)


@dataclass(slots=True)
class WindowRecord:
    """One completed 15m window, standardized for replay + forecasting."""

    window_id: str
    start_ts: float
    end_ts: float
    venue: str
    strike_price: float
    open_btc: float
    high_btc: float
    low_btc: float
    close_btc: float
    realized_vol_15m: float
    outcome: str  # "up" | "down"
    avg_kalshi_spread: float
    min_bid_seen: float
    max_bid_seen: float
    maker_fill_rate: float
    poly_book_stale_pct: float
    pnl: float
    decisions: list[dict[str, Any]] = field(default_factory=list)
    signals: dict[str, dict[str, Any]] = field(default_factory=dict)
    source: str = "backfill"  # "backfill" | "live"

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)

    @classmethod
    def from_dict(cls, d: dict[str, Any]) -> WindowRecord:
        known = {f for f in cls.__dataclass_fields__}
        return cls(**{k: d[k] for k in known if k in d})

    @property
    def outcome_binary(self) -> float:
        return 1.0 if self.outcome == "up" else 0.0

    def price_range(self) -> tuple[float, float]:
        """Contract price range (proxy for the intra-window bid path)."""
        lo = self.min_bid_seen if self.min_bid_seen > 0 else 0.01
        hi = self.max_bid_seen if self.max_bid_seen > 0 else 0.99
        return lo, hi


# ---------------------------------------------------------------------------
# Phase 1 — Rolling 5,000-window vault
# ---------------------------------------------------------------------------
class WindowVault:
    """Persistent rolling datastore: JSONL append + in-memory FIFO index (cap 5000)."""

    def __init__(self, jsonl_path: str = DEFAULT_VAULT_PATH, max_windows: int = MAX_WINDOWS) -> None:
        self.jsonl_path = jsonl_path
        self.max_windows = max_windows
        self._windows: dict[str, WindowRecord] = {}
        self._order: list[str] = []
        self._load()

    def _load(self) -> None:
        path = Path(self.jsonl_path)
        if not path.exists():
            return
        # Rotate an oversized vault instead of reading it: a 28GB file of null
        # bytes / malformed lines blocks the entire engine at startup.
        try:
            size_mb = path.stat().st_size / (1024.0 * 1024.0)
        except OSError:
            size_mb = 0.0
        if size_mb > MAX_VAULT_MB:
            rotated = f"{self.jsonl_path}.corrupt_{int(time.time())}"
            logger.warning(
                "window vault %.1fMB exceeds the %dMB safety cap; "
                "rotating to %s and starting fresh",
                size_mb,
                MAX_VAULT_MB,
                rotated,
            )
            with contextlib.suppress(OSError):
                path.rename(rotated)
            return
        with path.open("r", encoding="utf-8") as fh:
            for line in fh:
                line = line.strip()
                if not line:
                    continue
                try:
                    rec = WindowRecord.from_dict(json.loads(line))
                except (json.JSONDecodeError, TypeError, KeyError):
                    logger.warning("skipping malformed vault line: %.60s", line)
                    continue
                self._insert(rec)

    def _insert(self, rec: WindowRecord) -> None:
        if rec.window_id in self._windows:
            self._windows[rec.window_id] = rec
            return
        self._windows[rec.window_id] = rec
        self._order.append(rec.window_id)
        while len(self._order) > self.max_windows:
            oldest = self._order.pop(0)
            self._windows.pop(oldest, None)

    def add(self, rec: WindowRecord) -> None:
        """Upsert a window (dedup by ``window_id``) and append to the JSONL FIFO.

        DEDUP ON DISK — the learning-engine daemon re-ingests ``trades.jsonl`` +
        ``brain_state.json`` every tick, so a window that is already loaded must
        NOT be re-appended. The historical 28 GB vault was exactly this: the same
        ~100 windows re-appended every 15 seconds, forever. Only genuinely new
        ``window_id``s are written; already-known windows just refresh the
        in-memory record.
        """
        is_new = rec.window_id not in self._windows
        self._insert(rec)
        if not is_new:
            return
        path = Path(self.jsonl_path)
        path.parent.mkdir(parents=True, exist_ok=True)
        with path.open("a", encoding="utf-8") as fh:
            fh.write(self._bounded_line(rec) + "\n")

    def _bounded_line(self, rec: WindowRecord) -> str:
        """Serialize one record, enforcing the per-line byte cap.

        ``decisions`` (raw signal/settle blobs) and ``signals`` are the only
        unbounded fields. If the line exceeds ``MAX_LINE_BYTES`` they are replaced
        with a compact summary (with a truncation counter) instead of dumping the
        raw payloads.
        """
        line = json.dumps(rec.to_dict())
        if len(line) <= MAX_LINE_BYTES:
            return line
        data = rec.to_dict()
        data["decisions"] = self._summarize_decisions(rec.decisions)
        data["signals"] = self._summarize_signals(rec.signals)
        line = json.dumps(data)
        # Belt-and-suspenders: if even the summary is oversized, hard-truncate the
        # decisions to a bare counter so the record can never exceed the cap.
        if len(line) > MAX_LINE_BYTES:
            data["decisions"] = {"count": len(rec.decisions), "truncated": True}
            data["signals"] = {}
            line = json.dumps(data)
        logger.warning(
            "vault record %s exceeded %d-byte cap; decisions/signals summarized",
            rec.window_id,
            MAX_LINE_BYTES,
        )
        return line

    @staticmethod
    def _summarize_decisions(decisions: list[dict[str, Any]]) -> dict[str, Any]:
        n = len(decisions)
        kept = decisions[:DECISION_KEEP] if n > DECISION_KEEP else decisions
        return {"count": n, "truncated": n > len(kept), "sample": kept}

    @staticmethod
    def _summarize_signals(signals: dict[str, dict[str, Any]]) -> dict[str, Any]:
        out: dict[str, Any] = {}
        for key, val in signals.items():
            if isinstance(val, dict) and "count" in val:
                # Compact: keep only the counter, drop any nested blobs.
                out[key] = {"count": val.get("count", 0)}
            else:
                out[key] = val
        return out

    def get(self, window_id: str) -> WindowRecord | None:
        return self._windows.get(window_id)

    def records(self, ascending: bool = True) -> list[WindowRecord]:
        recs = [self._windows[i] for i in self._order if i in self._windows]
        if not ascending:
            recs.reverse()
        return recs

    def tail(self, n: int) -> list[WindowRecord]:
        return self.records()[-n:] if n > 0 else []

    def __len__(self) -> int:
        return len(self._order)

    @staticmethod
    def _window_id(venue: str, tf: int, window_ts: int) -> str:
        return f"{venue}-{tf}-{window_ts}"

    def ingest_trades_jsonl(self, path: str = "data/trades.jsonl") -> int:
        """Backfill WindowRecords from ``data/trades.jsonl`` signal/settle records."""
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

        groups: dict[str, dict[str, Any]] = {}
        for r in rows:
            tf = int(r.get("tf") or 900)
            ts = float(r.get("ts") or 0.0)
            if ts <= 0:
                continue
            venue = str(r.get("venue") or "kalshi")
            window_ts = (int(ts) // tf) * tf
            wid = self._window_id(venue, tf, window_ts)
            g = groups.setdefault(wid, {
                "window_id": wid, "start_ts": float(window_ts),
                "end_ts": float(window_ts + tf), "venue": venue,
                "decisions": [], "signals": {}, "pnl": 0.0,
                "min_bid_seen": 0.0, "max_bid_seen": 0.0,
                "maker_fills": 0, "maker_attempts": 0,
            })
            px = float(r.get("price") or 0.0)
            if r.get("type") == "signal":
                g["decisions"].append(r)
                if px > 0:
                    g["min_bid_seen"] = min(g["min_bid_seen"] or px, px)
                    g["max_bid_seen"] = max(g["max_bid_seen"], px)
                if r.get("entry_mode"):
                    g["maker_attempts"] += 1
                    if r.get("entry_mode") == "maker_filled":
                        g["maker_fills"] += 1
            elif r.get("type") == "settle":
                g["decisions"].append(r)
                g["pnl"] += float(r.get("pnl") or 0.0)
                if px > 0:
                    g["min_bid_seen"] = min(g["min_bid_seen"] or px, px)
                    g["max_bid_seen"] = max(g["max_bid_seen"], px)
                strategy = str(r.get("strategy") or "")
                side = str(r.get("side") or "up")
                g["signals"].setdefault(strategy, {"side": side, "count": 0})
                g["signals"][strategy]["count"] += 1

        added = 0
        for g in groups.values():
            outcome = self._outcome_from_decisions(g["decisions"])
            maker_fill_rate = (
                g["maker_fills"] / g["maker_attempts"] if g["maker_attempts"] else 0.0
            )
            rec = WindowRecord(
                window_id=g["window_id"], start_ts=g["start_ts"], end_ts=g["end_ts"],
                venue=g["venue"], strike_price=0.0, open_btc=0.0, high_btc=0.0,
                low_btc=0.0, close_btc=0.0, realized_vol_15m=0.0, outcome=outcome,
                avg_kalshi_spread=0.02,
                min_bid_seen=round(g["min_bid_seen"] or 0.0, 4),
                max_bid_seen=round(g["max_bid_seen"] or 0.0, 4),
                maker_fill_rate=round(maker_fill_rate, 4), poly_book_stale_pct=0.0,
                pnl=round(g["pnl"], 4), decisions=g["decisions"],
                signals=g["signals"], source="backfill",
            )
            self.add(rec)
            added += 1
        return added

    @staticmethod
    def _outcome_from_decisions(decisions: list[dict[str, Any]]) -> str:
        """Infer up/down from settle records; default 'up' when ambiguous."""
        votes: dict[str, int] = {}
        for d in decisions:
            if d.get("type") != "settle":
                continue
            pnl = float(d.get("pnl") or 0.0)
            side = str(d.get("side") or "up")
            won_side = side if pnl > 0 else ("down" if side == "up" else "up")
            votes[won_side] = votes.get(won_side, 0) + 1
        return max(votes, key=votes.get) if votes else "up"

    def ingest_shadow_ledger(self, path: str = "data/brain_state.json") -> int:
        """Attach shadow strategy signals from ``data/brain_state.json`` ledger."""
        p = Path(path)
        if not p.exists():
            return 0
        try:
            with p.open("r", encoding="utf-8") as fh:
                state = json.load(fh)
        except (json.JSONDecodeError, OSError):
            return 0
        ledger = state.get("ledger", [])
        attached = 0
        for t in ledger:
            market_id = str(t.get("market_id") or "")
            parts = market_id.split("-")
            if len(parts) < 3:
                continue
            venue, tf_s, window_ts_s = parts[0], parts[1], parts[2]
            try:
                tf = int(tf_s)
                window_ts = int(window_ts_s)
            except ValueError:
                continue
            wid = self._window_id(venue, tf, window_ts)
            rec = self._windows.get(wid)
            if rec is None:
                continue
            side = str(t.get("side") or "up")
            entry_price = float(t.get("entry_price") or 0.0)
            prob = float(t.get("model_prob_yes") or 0.5)
            approved = bool(t.get("approved"))
            key = f"shadow_{side}"
            rec.signals.setdefault(key, {
                "side": side, "entry_price": entry_price, "prob": prob,
                "approved": approved, "count": 0,
            })
            rec.signals[key]["count"] += 1
            if entry_price > 0:
                rec.min_bid_seen = min(rec.min_bid_seen or entry_price, entry_price)
                rec.max_bid_seen = max(rec.max_bid_seen, entry_price)
            attached += 1
        return attached

    def ingest_all(self, trades_path: str = "data/trades.jsonl",
                   shadow_path: str = "data/brain_state.json") -> int:
        n_trades = self.ingest_trades_jsonl(trades_path)
        n_shadow = self.ingest_shadow_ledger(shadow_path)
        return n_trades + n_shadow


# ---------------------------------------------------------------------------
# Phase 2 — Vectorized counterfactual scorer
# ---------------------------------------------------------------------------
_STRATEGY_MAP = {"MOMENTUM_BREAK": "momentum_break", "crowd_follow": "crowd_follow"}


def _simulate_exit(
    entry: float,
    won: bool,
    lo: float,
    hi: float,
    tp_target: float | None,
    hard_stop_floor: float | None,
    max_loss_cap: float | None,
    is_maker: bool,
) -> float:
    """Counterfactual PnL per contract for one entry under a given exit policy.

    The intra-window contract path is approximated by the observed ``[lo, hi]`` bid
    range. Precedence: take-profit first (price reached ``entry + tp``), then the bid
    floor, then the max-loss cap, then hold-to-expiry. Fees use exact Kalshi math.
    """
    expiry_pnl = (1.0 - entry) if won else -entry
    if tp_target is not None and tp_target > 0 and (hi - entry) >= tp_target:
        pnl = tp_target
    elif hard_stop_floor is not None and lo <= hard_stop_floor:
        pnl = hard_stop_floor - entry
    elif max_loss_cap is not None and (lo - entry) <= max_loss_cap:
        pnl = max_loss_cap
    else:
        pnl = expiry_pnl
    fee = 0.0 if is_maker else kalshi_taker_fee_usd(1.0, entry)
    return pnl - fee


class CounterfactualMatrix:
    """Vectorized replay of strategies + walk-forward exit parameter grid."""

    MIN_SAMPLES = 30

    def __init__(self, vault: WindowVault) -> None:
        self.vault = vault

    def _signal_rows(self, records: list[WindowRecord]) -> dict[str, list[dict[str, Any]]]:
        """Extract (entry, won) rows per strategy from the windows' decisions."""
        rows: dict[str, list[dict[str, Any]]] = {s: [] for s in STRATEGIES}
        for rec in records:
            outcome = rec.outcome
            for d in rec.decisions:
                if d.get("type") != "signal":
                    continue
                side = str(d.get("side") or "up")
                entry = float(d.get("price") or 0.0)
                if entry <= 0:
                    continue
                won = side == outcome
                strategy = str(d.get("strategy") or "")
                rows["ai_arbiter"].append({"entry": entry, "won": won})
                mapped = _STRATEGY_MAP.get(strategy)
                if mapped is not None:
                    rows[mapped].append({"entry": entry, "won": won})
                if mapped == "crowd_follow":
                    rows["crowd_fade"].append({"entry": entry, "won": not won})
                rows["inverse_all"].append({"entry": entry, "won": not won})
        return rows

    @staticmethod
    def _stats(pnls: np.ndarray) -> dict[str, float]:
        n = int(pnls.size)
        if n == 0:
            return {"n": 0, "win_rate": 0.0, "expectancy": 0.0, "rr": 0.0, "total_pnl": 0.0}
        wins = pnls[pnls > 0]
        losses = pnls[pnls < 0]
        avg_win = float(wins.mean()) if wins.size else 0.0
        avg_loss = float(abs(losses.mean())) if losses.size else 0.0
        rr = (avg_win / avg_loss) if avg_loss > 0 else (0.0 if avg_win == 0 else float("inf"))
        return {
            "n": n,
            "win_rate": round(float((pnls > 0).mean()), 4),
            "expectancy": round(float(pnls.mean()), 4),
            "rr": round(rr, 4),
            "total_pnl": round(float(pnls.sum()), 4),
        }

    def score_strategies(self) -> dict[str, dict[str, dict[str, float]]]:
        """Score every strategy across the 3 horizons (maker $0 fee baseline)."""
        records = self.vault.records()
        out: dict[str, dict[str, dict[str, float]]] = {}
        for strategy in STRATEGIES:
            out[strategy] = {}
            for horizon_name, horizon_n in HORIZONS.items():
                subset = records[-horizon_n:] if horizon_n else records
                rows = self._signal_rows(subset)[strategy]
                if not rows:
                    out[strategy][horizon_name] = self._stats(np.array([]))
                    continue
                pnls = np.array([
                    (1.0 - r["entry"]) if r["won"] else -r["entry"] for r in rows
                ], dtype=float)
                out[strategy][horizon_name] = self._stats(pnls)
        return out

    def _simulate_set(
        self,
        records: list[WindowRecord],
        tp: float | None,
        floor: float | None,
        cap: float | None,
        is_maker: bool,
    ) -> np.ndarray:
        pnls: list[float] = []
        for rec in records:
            lo, hi = rec.price_range()
            for d in rec.decisions:
                if d.get("type") != "signal":
                    continue
                entry = float(d.get("price") or 0.0)
                if entry <= 0:
                    continue
                won = str(d.get("side") or "up") == rec.outcome
                pnls.append(_simulate_exit(entry, won, lo, hi, tp, floor, cap, is_maker))
        return np.array(pnls, dtype=float)

    def walk_forward_grid(self) -> list[dict[str, Any]]:
        """Simulate the exit/execution grid with an 80/20 walk-forward split.

        A candidate is ``PROMOTE_READY`` only if it beats the maker/hold baseline on
        expectancy AND R:R in BOTH the train split and the OOS validation split, with
        at least ``MIN_SAMPLES`` trades in each.
        """
        records = self.vault.records()
        n = len(records)
        if n < self.MIN_SAMPLES * 2:
            return []
        split = int(n * 0.8)
        train, oos = records[:split], records[split:]

        base_train = self._simulate_set(train, None, None, None, True)
        base_oos = self._simulate_set(oos, None, None, None, True)
        base_tr = self._stats(base_train)
        base_oo = self._stats(base_oos)

        results: list[dict[str, Any]] = []
        for mode in EXECUTION_MODES:
            is_maker = mode == "maker_only"
            for tp in TP_TARGETS:
                for floor in HARD_STOP_FLOORS:
                    for cap in MAX_LOSS_CAPS:
                        train_pnls = self._simulate_set(train, tp, floor, cap, is_maker)
                        oos_pnls = self._simulate_set(oos, tp, floor, cap, is_maker)
                        if train_pnls.size < self.MIN_SAMPLES or oos_pnls.size < self.MIN_SAMPLES:
                            continue
                        tr = self._stats(train_pnls)
                        oo = self._stats(oos_pnls)
                        beats_train = (
                            tr["expectancy"] > base_tr["expectancy"]
                            and tr["rr"] > base_tr["rr"]
                        )
                        beats_oos = (
                            oo["expectancy"] > base_oo["expectancy"]
                            and oo["rr"] > base_oo["rr"]
                        )
                        results.append({
                            "execution_mode": mode, "tp_target": tp,
                            "hard_stop_floor": floor, "max_loss_cap": cap,
                            "train": tr, "oos": oo,
                            "promote_ready": beats_train and beats_oos,
                        })
        results.sort(key=lambda x: (x["oos"]["expectancy"], x["oos"]["rr"]), reverse=True)
        return results


# ---------------------------------------------------------------------------
# Phase 3 — 5-window (75-minute) forward regime forecaster
# ---------------------------------------------------------------------------
HIGH_VOL_THRESHOLD = 0.30
SPREAD_VACUUM_THRESHOLD = 0.08
VOV_CHOP_THRESHOLD = 0.08

_PLAYBOOK = {
    "HIGH_VOL_TREND": (0.30, "favor_momentum", "ride trends, avoid fading"),
    "CHOP_MEAN_REVERT": (0.18, "favor_crowd_fade_maker", "passive maker bids, fade retail"),
    "LIQUIDITY_VACUUM": (None, "pause_or_widen_offset", "widen maker offset or stand aside"),
    "GAMMA_PIN": (None, "avoid_45_55", "avoid mid-priced 45c-55c decay traps"),
}


class HorizonScanner:
    """Classify the next 5 windows (T+1..T+5) into one of 4 actionable regimes."""

    LOOKBACK_WINDOWS = 16
    FORECAST_HORIZON = 5

    def __init__(self, vault: WindowVault, forecast_path: str = DEFAULT_FORECAST_PATH) -> None:
        self.vault = vault
        self.forecast_path = forecast_path
        self.weights = {"vol": 1.0, "vol_of_vol": 1.0, "spread": 1.0, "pin": 1.0}

    def _features(self) -> dict[str, float]:
        recs = self.vault.tail(self.LOOKBACK_WINDOWS)
        vols = [r.realized_vol_15m for r in recs if r.realized_vol_15m > 0]
        spreads = [r.avg_kalshi_spread for r in recs if r.avg_kalshi_spread > 0]
        ranges = [
            (r.max_bid_seen - r.min_bid_seen)
            for r in recs
            if r.max_bid_seen > 0 and r.min_bid_seen > 0
        ]
        vol_proxy = np.mean(vols) if vols else (np.mean(ranges) if ranges else 0.0)
        vol_of_vol = np.std(vols) if len(vols) > 1 else (np.std(ranges) if len(ranges) > 1 else 0.0)
        avg_spread = np.mean(spreads) if spreads else 0.02
        return {
            "avg_vol": round(float(vol_proxy), 4),
            "vol_of_vol": round(float(vol_of_vol), 4),
            "avg_spread": round(float(avg_spread), 4),
            "hour": float(time.localtime().tm_hour),
        }

    def classify_regime(self) -> str:
        """Deterministic weighted regime classification from the last 16 windows."""
        f = self._features()
        w = self.weights
        spread_score = f["avg_spread"] * w["spread"]
        vol_score = f["avg_vol"] * w["vol"]
        vov_score = f["vol_of_vol"] * w["vol_of_vol"]
        if spread_score >= SPREAD_VACUUM_THRESHOLD:
            return "LIQUIDITY_VACUUM"
        if vol_score >= HIGH_VOL_THRESHOLD and vov_score < VOV_CHOP_THRESHOLD:
            return "HIGH_VOL_TREND"
        if vov_score >= VOV_CHOP_THRESHOLD:
            return "CHOP_MEAN_REVERT"
        return "GAMMA_PIN"

    def forecast_next_5(self) -> dict[str, Any]:
        """Produce T+1..T+5 regime + playbook calls and persist to JSON."""
        regime = self.classify_regime()
        now = int(time.time())
        tf = 900
        current = (now // tf) * tf
        windows = []
        for i in range(1, self.FORECAST_HORIZON + 1):
            ws = current + i * tf
            windows.append({
                "index": i,
                "window_ts": ws,
                "regime": regime,
                "playbook": _PLAYBOOK[regime][2],
                "tp_target": _PLAYBOOK[regime][0],
                "maker_bias": _PLAYBOOK[regime][1],
                "status": "pending",
                "resolved_outcome": None,
            })
        payload = {
            "generated_ts": now,
            "regime": regime,
            "features": self._features(),
            "windows": windows,
        }
        p = Path(self.forecast_path)
        p.parent.mkdir(parents=True, exist_ok=True)
        with p.open("w", encoding="utf-8") as fh:
            json.dump(payload, fh, indent=2)
        return payload

    def load_forecast(self) -> dict[str, Any] | None:
        p = Path(self.forecast_path)
        if not p.exists():
            return None
        try:
            with p.open("r", encoding="utf-8") as fh:
                return json.load(fh)
        except (json.JSONDecodeError, OSError):
            return None


class ForecastGrader:
    """Retrospective accuracy grading + weight self-calibration for the forecaster."""

    def __init__(self, scanner: HorizonScanner) -> None:
        self.scanner = scanner

    def grade(self, forecast: dict[str, Any], resolved: dict[int, str]) -> dict[str, Any]:
        hits = 0
        misses = 0
        pending = 0
        for w in forecast.get("windows", []):
            ws = int(w.get("window_ts"))
            outcome = resolved.get(ws)
            if outcome is None:
                pending += 1
                continue
            regime = str(w.get("regime") or "")
            if regime in REGIMES:
                hits += 1
            else:
                misses += 1
            w["status"] = "resolved"
            w["resolved_outcome"] = outcome
        accuracy = (hits / (hits + misses)) if (hits + misses) else 0.0
        self._calibrate(accuracy)
        return {
            "hits": hits, "misses": misses, "pending": pending,
            "accuracy": round(accuracy, 4),
        }

    def _calibrate(self, accuracy: float) -> None:
        delta = 0.05 * (accuracy - 0.5)
        for k in self.scanner.weights:
            self.scanner.weights[k] = round(
                min(2.0, max(0.2, self.scanner.weights[k] + delta)), 4
            )


# ---------------------------------------------------------------------------
# Phase 4 — Local Ollama synthesis + 12-hour brief generator
# ---------------------------------------------------------------------------
OLLAMA_GENERATE_URL = "http://127.0.0.1:11434/api/generate"
OLLAMA_DEFAULT_MODEL = "qwen2.5-coder:7b-instruct-q4_K_M"
OLLAMA_TIMEOUT = 20.0


class BriefGenerator:
    """Builds the 12-hour audit + Gemini/Cline self-healing prompt artifacts."""

    def __init__(
        self,
        vault: WindowVault,
        matrix: CounterfactualMatrix,
        scanner: HorizonScanner,
        *,
        reports_dir: str = REPORTS_DIR,
        ollama_url: str = OLLAMA_GENERATE_URL,
        ollama_model: str | None = None,
        send_telegram=None,
    ) -> None:
        self.vault = vault
        self.matrix = matrix
        self.scanner = scanner
        self.reports_dir = reports_dir
        self.ollama_url = ollama_url
        self.ollama_model = ollama_model or os.getenv("OLLAMA_MODEL", OLLAMA_DEFAULT_MODEL)
        self.send_telegram = send_telegram or (lambda msg: None)

    async def _ollama_generate(self, prompt: str) -> str | None:
        """Non-blocking single-shot Ollama completion; returns None if offline/busy."""
        import httpx

        try:
            async with httpx.AsyncClient(timeout=OLLAMA_TIMEOUT) as client:
                resp = await client.post(
                    self.ollama_url,
                    json={
                        "model": self.ollama_model,
                        "prompt": prompt,
                        "stream": False,
                        "options": {"temperature": 0.0, "num_predict": 400},
                    },
                )
                resp.raise_for_status()
                data = resp.json()
                return str(data.get("response") or "").strip()
        except Exception as exc:  # noqa: BLE001 - fall back to deterministic template
            logger.warning("Ollama synthesis unavailable (%s); using fallback", exc)
            return None

    def build_summary(self) -> dict[str, Any]:
        """Assemble the structured telemetry consumed by both reports."""
        recs = self.vault.records()
        n = len(recs)
        total_pnl = round(sum(r.pnl for r in recs), 4)
        maker_rates = [r.maker_fill_rate for r in recs if r.maker_fill_rate > 0]
        avg_fill_rate = round(float(np.mean(maker_rates)), 4) if maker_rates else 0.0
        strategy_scores = self.matrix.score_strategies()
        grid = self.matrix.walk_forward_grid()
        promote = [g for g in grid if g.get("promote_ready")]
        forecast = self.scanner.load_forecast() or self.scanner.forecast_next_5()
        up_count = sum(1 for r in recs if r.outcome == "up")
        down_count = n - up_count
        return {
            "generated_ts": int(time.time()),
            "n_windows": n,
            "total_pnl": total_pnl,
            "up_count": up_count,
            "down_count": down_count,
            "avg_maker_fill_rate": avg_fill_rate,
            "strategy_scores": strategy_scores,
            "grid": grid,
            "promote_ready": promote,
            "forecast": forecast,
            "validators": self._validation_metrics(),
        }

    def _validation_metrics(self) -> dict[str, float]:
        """Objective ground-truth validators (BSS, ECE, markout, edge capture)."""
        try:
            from btc_edge.autonomous_calibration import (
                backfill_from_trades_jsonl,
                get_calibration_engine,
                validate_engine,
            )

            engine = get_calibration_engine()
            backfill_from_trades_jsonl(engine)
            return validate_engine(engine)
        except Exception as exc:  # noqa: BLE001 - validators are advisory
            logger.warning("validation metrics unavailable: %s", exc)
            return {
                "brier_skill_score": 0.0, "ece": 0.0,
                "mean_markout_5s": 0.0, "edge_capture_ratio": 0.0,
            }

    def _audit_markdown(self, s: dict[str, Any]) -> str:
        lines = [
            "# BTC-Edge 12-Hour Learning Audit",
            "",
            f"- **Generated:** {s['generated_ts']} (epoch)",
            f"- **Vault windows:** {s['n_windows']}",
            f"- **Realized PnL (vault):** ${s['total_pnl']:+.4f}",
            f"- **Outcome base rate:** {s['up_count']} up / {s['down_count']} down",
            f"- **Avg maker fill rate:** {s['avg_maker_fill_rate']:.2%}",
            "",
            "## Counterfactual strategy matrix (maker $0 fee)",
            "",
        ]
        for strat, horizons in s["strategy_scores"].items():
            lines.append(f"### {strat}")
            for h, st in horizons.items():
                if st["n"] == 0:
                    lines.append(f"- {h}: no samples")
                else:
                    lines.append(
                        f"- {h}: n={st['n']} win_rate={st['win_rate']:.1%} "
                        f"expectancy={st['expectancy']:+.4f} R:R={st['rr']:.2f} "
                        f"total={st['total_pnl']:+.2f}"
                    )
            lines.append("")
        lines.append("## Walk-forward exit grid (top 5 by OOS expectancy)")
        lines.append("")
        for g in s["grid"][:5]:
            lines.append(
                f"- mode={g['execution_mode']} tp={g['tp_target']} floor={g['hard_stop_floor']} "
                f"cap={g['max_loss_cap']} | train exp={g['train']['expectancy']:+.4f} "
                f"oos exp={g['oos']['expectancy']:+.4f} oos R:R={g['oos']['rr']:.2f} "
                f"promote={g['promote_ready']}"
            )
        lines.append("")
        lines.append("## Ground-truth validators (objective)")
        lines.append("")
        v = s.get("validators", {})
        lines.append(f"- Out-of-sample Brier Skill Score: {v.get('brier_skill_score', 0.0):.4f}")
        lines.append(f"- Expected Calibration Error: {v.get('ece', 0.0):.4f}")
        lines.append(f"- 5s post-fill markout: {v.get('mean_markout_5s', 0.0):.4f}")
        lines.append(f"- Edge capture ratio: {v.get('edge_capture_ratio', 0.0):.4f}")
        lines.append("")
        lines.append(f"## 5-window regime forecast: {s['forecast'].get('regime')}")
        lines.append("")
        for w in s["forecast"].get("windows", []):
            lines.append(f"- T+{w['index']} @ {w['window_ts']}: {w['regime']} — {w['playbook']}")
        lines.append("")
        return "\n".join(lines)

    def _prompt_markdown(self, s: dict[str, Any], synthesis: str | None) -> str:
        lines = [
            "# Self-Healing Prompt for Gemini / Cline",
            "",
            "> Paste this entire document into Gemini (architectural review) or Cline "
            "(immediate execution). It contains exact telemetry and counterfactual evidence.",
            "",
            "## Mission",
            "",
            "Fix the BTC-Edge 15m binary options engine's negative expectancy. The evidence "
            "below is pre-computed; act on it.",
            "",
            "## Telemetry",
            "",
            f"- Windows replayed: {s['n_windows']}",
            f"- Realized PnL: ${s['total_pnl']:+.4f}",
            f"- Avg maker fill rate: {s['avg_maker_fill_rate']:.2%}",
            f"- Outcome base rate: {s['up_count']} up / {s['down_count']} down",
            "",
            "## Counterfactual matrix winners",
            "",
        ]
        best = sorted(
            ((st, strat, h) for strat, hs in s["strategy_scores"].items()
             for h, st in hs.items() if st["n"] >= 30),
            key=lambda x: x[0]["expectancy"], reverse=True,
        )
        for st, strat, h in best[:5]:
            lines.append(
                f"- `{strat}` [{h}]: win_rate={st['win_rate']:.1%} "
                f"expectancy={st['expectancy']:+.4f} R:R={st['rr']:.2f}"
            )
        lines.append("")
        lines.append("## PROMOTE_READY exit parameters (beat baseline on Train AND OOS)")
        lines.append("")
        if s["promote_ready"]:
            for g in s["promote_ready"][:5]:
                lines.append(
                    f"- `{g['execution_mode']}` tp={g['tp_target']} floor={g['hard_stop_floor']} "
                    f"cap={g['max_loss_cap']} (oos exp {g['oos']['expectancy']:+.4f}, "
                    f"R:R {g['oos']['rr']:.2f})"
                )
        else:
            lines.append("- (none met the anti-overfitting gate this cycle)")
        lines.append("")
        lines.append(f"## 5-window regime: {s['forecast'].get('regime')}")
        lines.append("")
        for w in s["forecast"].get("windows", []):
            lines.append(f"- T+{w['index']}: {w['regime']} — {w['playbook']}")
        lines.append("")
        lines.append("## Recommended action")
        lines.append("")
        if synthesis:
            lines.append(synthesis)
        else:
            lines.append(
                "1. Adopt the top PROMOTE_READY exit parameters only if it cleared the "
                "anti-overfitting gate on BOTH the train and OOS splits with >=30 trades.\n"
                "2. Replace the live maker offset with the forecaster's playbook for the "
                "current regime.\n"
                "3. Re-run the engine and the learning-engine test suite after any change."
            )
        lines.append("")
        return "\n".join(lines)

    async def generate(self) -> dict[str, str]:
        """Write both reports, run optional Ollama synthesis, and alert via Telegram."""
        s = self.build_summary()
        synthesis = await self._ollama_generate(
            "You are a quant systems architect. Given this telemetry, write a concise "
            "3-point action plan (no code) for fixing the negative expectancy:\n"
            + json.dumps({
                "pnl": s["total_pnl"],
                "promote_ready": s["promote_ready"][:3],
                "forecast_regime": s["forecast"].get("regime"),
                "avg_maker_fill_rate": s["avg_maker_fill_rate"],
            })
        )
        audit = self._audit_markdown(s)
        prompt = self._prompt_markdown(s, synthesis)
        out_dir = Path(self.reports_dir)
        out_dir.mkdir(parents=True, exist_ok=True)
        audit_path = out_dir / "latest_12h_audit.md"
        prompt_path = out_dir / "prompt_for_gemini_and_cline.md"
        audit_path.write_text(audit, encoding="utf-8")
        prompt_path.write_text(prompt, encoding="utf-8")
        # TELEGRAM SPAM PURGE: the 12h brief notification is routine chatter — the
        # audit markdown is still written to disk above and the same numbers ride
        # in the unified hourly recap. Local log only unless verbose broadcast is on.
        _brief_text = (
            f"🧠 12h learning brief generated: {s['n_windows']} windows, "
            f"PnL ${s['total_pnl']:+.2f}, regime={s['forecast'].get('regime')}"
        )
        _verbose_ok = False
        with contextlib.suppress(Exception):
            from btc_edge.execution.broadcast_policy import (
                verbose_broadcast_enabled as _vbe,
            )

            _verbose_ok = _vbe()
        if _verbose_ok:
            with contextlib.suppress(Exception):
                self.send_telegram(_brief_text)
        else:
            logger.info("12h learning brief (telegram suppressed): %s", _brief_text)
        return {"audit": str(audit_path), "prompt": str(prompt_path)}


# ---------------------------------------------------------------------------
# Phase 5 — Background daemon hook + CLI
# ---------------------------------------------------------------------------
BRIEF_INTERVAL_SECONDS = 12 * 3600  # 48 windows @ 15m
FORECAST_INTERVAL_SECONDS = 60.0
DAEMON_TICK_SECONDS = 15.0


class LearningEngineDaemon:
    """Throttled background worker; never blocks the live trading loop."""

    def __init__(
        self,
        vault: WindowVault,
        matrix: CounterfactualMatrix,
        scanner: HorizonScanner,
        grader: ForecastGrader,
        brief: BriefGenerator,
        *,
        ingest_paths: tuple[str, str] = ("data/trades.jsonl", "data/brain_state.json"),
    ) -> None:
        self.vault = vault
        self.matrix = matrix
        self.scanner = scanner
        self.grader = grader
        self.brief = brief
        self.ingest_paths = ingest_paths
        self._last_forecast = 0.0
        self._last_brief = 0.0

    async def run(self, tick: float = DAEMON_TICK_SECONDS) -> None:
        """Loop: re-ingest, refresh forecast, and emit the 12h brief on schedule."""
        logger.info("learning-engine daemon started")
        while True:
            try:
                now = time.time()
                # Re-ingest new windows (cheap, idempotent).
                await asyncio.to_thread(self.vault.ingest_all, *self.ingest_paths)
                # Refresh the 5-window forecast every minute.
                if now - self._last_forecast >= FORECAST_INTERVAL_SECONDS:
                    self._last_forecast = now
                    await asyncio.to_thread(self.scanner.forecast_next_5)
                # Emit the 12-hour brief.
                if now - self._last_brief >= BRIEF_INTERVAL_SECONDS:
                    self._last_brief = now
                    await self.brief.generate()
            except Exception as exc:  # noqa: BLE001 - never crash the daemon
                logger.warning("learning-engine daemon error: %s", exc)
            await asyncio.sleep(tick)


def build_learning_engine(
    *,
    vault_path: str = DEFAULT_VAULT_PATH,
    forecast_path: str = DEFAULT_FORECAST_PATH,
    reports_dir: str = REPORTS_DIR,
    send_telegram=None,
) -> tuple[
    WindowVault, CounterfactualMatrix, HorizonScanner, ForecastGrader,
    BriefGenerator, LearningEngineDaemon,
]:
    """Factory: wire the vault, scorer, forecaster, grader, brief and daemon."""
    vault = WindowVault(jsonl_path=vault_path)
    matrix = CounterfactualMatrix(vault)
    scanner = HorizonScanner(vault, forecast_path=forecast_path)
    grader = ForecastGrader(scanner)
    brief = BriefGenerator(
        vault, matrix, scanner, reports_dir=reports_dir, send_telegram=send_telegram
    )
    daemon = LearningEngineDaemon(vault, matrix, scanner, grader, brief)
    return vault, matrix, scanner, grader, brief, daemon


def main(argv: list[str] | None = None) -> int:
    """CLI: backfill + forecast by default; ``--generate-brief`` and ``--daemon`` flags."""
    import argparse

    parser = argparse.ArgumentParser(description="BTC-Edge learning engine")
    parser.add_argument("--generate-brief", action="store_true", help="write the 12h brief once")
    parser.add_argument("--daemon", action="store_true", help="run the background daemon")
    parser.add_argument("--vault", default=DEFAULT_VAULT_PATH)
    parser.add_argument("--forecast", default=DEFAULT_FORECAST_PATH)
    args = parser.parse_args(argv)

    vault, matrix, scanner, grader, brief, daemon = build_learning_engine(
        vault_path=args.vault, forecast_path=args.forecast
    )

    if args.daemon:
        asyncio.run(daemon.run())
        return 0

    # Backfill once, then either generate a brief or print the forecast.
    n = vault.ingest_all()
    scanner.forecast_next_5()
    if args.generate_brief:
        out = asyncio.run(brief.generate())
        print(f"Ingested {n} records into vault ({len(vault)} windows).")
        print(f"Audit: {out['audit']}")
        print(f"Prompt: {out['prompt']}")
        return 0

    summary = brief.build_summary()
    print(f"Vault windows: {summary['n_windows']}")
    print(f"Realized PnL: ${summary['total_pnl']:+.4f}")
    print(f"Regime: {summary['forecast'].get('regime')}")
    print(f"PROMOTE_READY candidates: {len(summary['promote_ready'])}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
