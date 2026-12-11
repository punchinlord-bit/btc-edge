"""Active Auto-Tuning & Model-Improvement pipeline (empirical + DeepSeek).

Four stages, all idempotent and fault-isolated:

1. **Cross-database telemetry aggregation** — every settled record from the Whale
   lane (``kings_signals`` / ``kings_trades`` / ``whale_score_ledger``) AND the
   in-house Brain/Shadow lane (``btc_15m_window_evaluations`` /
   ``window_outcomes`` / ``bot_trades`` / ``hourly_rollup``), bucketed by entry
   price tier, time-to-expiry, EST hour and Whale↔Brain confluence. Every bucket
   is scored as **Fee-Adjusted Net Expectancy (EV per $1 risked)** using Kalshi's
   real taker fee ``ceil(0.07 * p * (1 - p))`` per contract.
2. **DeepSeek quant optimizer** — sends the empirical summary + the CURRENT
   active parameters to DeepSeek and asks for a strict JSON payload of parameter
   updates with reasoning. Any missing key / timeout / malformed reply degrades
   to a deterministic empirical optimizer, so a tuning run ALWAYS completes.
3. **Hard safety clamps + snapshot backup** — the current config is snapshotted
   to ``data/tuning_snapshots/snapshot_<ts>.json`` BEFORE anything is written,
   then every recommendation is clamped into survival bounds (``PARAM_BOUNDS``),
   capped at ``MAX_SHIFT_PCT`` per run, and refused when the deciding bucket has
   fewer than ``MIN_ROWS_FOR_TIGHTENING`` rows.
4. **Live application + Telegram digest** — the clamped values are written to
   ``config/config.yaml`` AND to ``data/tuned_params.json`` (the runtime file the
   guard hot-reloads via
   :func:`btc_edge.strategies.altcoin_gate.tuned_guard_params`), then a digest is
   posted to the whale group and the Admin DM.

Security/extraction note: the historical SQLite stores are opened
``mode=ro`` — this pipeline can never mutate history.
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import logging
import math
import os
import re
import shutil
import sqlite3
import time
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta, timezone
from pathlib import Path
from typing import Any

logger = logging.getLogger(__name__)

# --- paths -------------------------------------------------------------------
DATA_DIR = Path("data")
SNAPSHOT_DIR = DATA_DIR / "tuning_snapshots"
TUNED_PARAMS_PATH = DATA_DIR / "tuned_params.json"
TUNING_HISTORY_PATH = DATA_DIR / "tuning_history.jsonl"
CONFIG_PATH = Path("config/config.yaml")

# --- Kalshi V2 taker fee ------------------------------------------------------
KALSHI_FEE_RATE = 0.07

# --- hard survival bounds -----------------------------------------------------
# A hallucinated DeepSeek value can never leave these bands. They are wide enough
# to be useful and narrow enough that a bad run cannot brick the bot or blow up
# the bankroll.
PARAM_BOUNDS: dict[str, tuple[float, float]] = {
    "min_prob": (0.52, 0.68),
    "early_min_entry_price": (0.15, 0.40),  # "min_entry_price" in operator terms
    "max_entry_price": (0.65, 0.85),
    "min_edge": (0.03, 0.06),
    "late_window_sec": (45.0, 180.0),
    "late_min_prob": (0.60, 0.78),
    "max_edge": (0.20, 0.50),
    "confluence_boost": (1.00, 1.60),
    "confluence_penalty": (0.25, 1.00),
    "window_delta_weight": (1.0, 12.0),
    # 0/1 flag: enable the frozen-band fee firewall at FROZEN_PRICE_FLOOR. The
    # tuner switches it on only when the 70c+ tier is measured fee-negative.
    "block_negative_ev_above_frozen": (0.0, 1.0),
}

#: Operator-facing alias -> canonical guard/model key.
PARAM_ALIASES: dict[str, str] = {
    "min_entry_price": "early_min_entry_price",
    "max_price": "max_entry_price",
}

#: Max movement of a parameter in ONE run (±15% of the prior value).
MAX_SHIFT_PCT = 0.15
#: A bucket must carry at least this many rows before it may TIGHTEN a guard.
MIN_ROWS_FOR_TIGHTENING = 15
#: An asset must have at least this many settled REAL fills before the auto-tuner
#: may touch its parameters. A thin asset is NEVER tuned on noise (per-asset
#: isolation — one thin lane cannot poison another).
MIN_REAL_FILLS_PER_ASSET = 100
#: Hard per-asset cap on min_edge. The tuner may never auto-raise the edge floor
#: above this value — an unfillable floor is a zero-fill death spiral, not a guard.
MIN_EDGE_HARD_CAP = 0.06

#: The "frozen" (low-earning) band. Above this price the fee-adjusted EV is
#: usually negative, so the tuner may switch on the guard's frozen-EV block.
FROZEN_PRICE_FLOOR = 0.70

ENTRY_TIERS: tuple[tuple[str, float, float], ...] = (
    ("<40c_longshot", 0.0, 0.40),
    ("40-69c_high_earning", 0.40, 0.70),
    ("70c+_frozen", 0.70, 1.01),
)
TIME_BUCKETS: tuple[tuple[str, float, float], ...] = (
    ("gt_10m", 600.0, math.inf),
    ("5-10m", 300.0, 600.0),
    ("90s-5m", 90.0, 300.0),
    ("lt_90s", -math.inf, 90.0),
)


def fee_cents_per_contract(price: Any) -> float:
    """Kalshi V2 taker fee in CENTS for ONE contract at ``price`` (dollars).

    The exchange-billed centicent fee (shared ``backtest.fee_models``) x 100, so
    the expectancy below matches the account's real cash.
    """
    try:
        p = float(price)
    except (TypeError, ValueError):
        return 0.0
    from btc_edge.backtest.fee_models import kalshi_taker_fee

    p = max(0.0, min(1.0, p))
    return round(kalshi_taker_fee(1, p) * 100.0, 4)


def fee_adjusted_ev(wins: int, losses: int, avg_entry: float) -> float:
    """Fee-adjusted Net Expectancy per **$1 risked**.

    One contract at price ``p`` costs ``p + f`` (premium + taker fee). A win
    returns ``(1 - p) - f``; a loss costs ``p + f``. So::

        EV_contract = win_rate * (1 - p - f) + (1 - win_rate) * (-p - f)
                    = win_rate - p - f
        EV_per_$1   = (win_rate - p - f) / (p + f)

    Positive means the bucket is expected to MAKE money after fees; negative
    means it is expected to BLEED. ``avg_entry`` is in dollars.
    """
    n = int(wins) + int(losses)
    if n <= 0:
        return 0.0
    p = max(0.0, min(1.0, float(avg_entry)))
    f = fee_cents_per_contract(p) / 100.0
    cost = p + f
    if cost <= 0:
        return 0.0
    win_rate = wins / n
    return (win_rate - p - f) / cost


def _as_float(value: Any, default: float = 0.0) -> float:
    try:
        return float(value)
    except (TypeError, ValueError):
        return default


def _as_int(value: Any, default: int = 0) -> int:
    try:
        return int(value)
    except (TypeError, ValueError):
        return default


@dataclass
class Bucket:
    """One empirically-measured cohort with its fee-adjusted expectancy."""

    label: str
    n: int = 0
    wins: int = 0
    losses: int = 0
    avg_entry: float = 0.0
    fee_cents: float = 0.0
    ev_per_dollar: float = 0.0
    net_pnl_cents: float = 0.0
    source: str = ""

    @property
    def win_rate(self) -> float:
        total = self.wins + self.losses
        return (self.wins / total) if total else 0.0

    def as_dict(self) -> dict[str, Any]:
        return {
            "label": self.label,
            "n": self.n,
            "wins": self.wins,
            "losses": self.losses,
            "win_rate": round(self.win_rate, 4),
            "avg_entry": round(self.avg_entry, 4),
            "fee_cents": round(self.fee_cents, 3),
            "ev_per_dollar": round(self.ev_per_dollar, 4),
            "net_pnl_cents": round(self.net_pnl_cents, 2),
            "source": self.source,
        }


def _finalize(bucket: Bucket, entries: list[float], pnls: list[float]) -> Bucket:
    """Fill the expectancy fields from the raw samples collected for a bucket."""
    bucket.n = len(entries)
    total = bucket.wins + bucket.losses
    bucket.avg_entry = (sum(entries) / len(entries)) if entries else 0.0
    bucket.fee_cents = fee_cents_per_contract(bucket.avg_entry)
    bucket.ev_per_dollar = fee_adjusted_ev(bucket.wins, bucket.losses, bucket.avg_entry)
    bucket.net_pnl_cents = sum(pnls) if pnls else 0.0
    if total != bucket.n:
        # Entries without a settled W/L (skipped/unfilled) still count as samples
        # for the price tier, but never as a win or a loss.
        bucket.n = max(bucket.n, total)
    return bucket


@dataclass
class Telemetry:
    """The whole cross-database empirical picture (Stage 1 output)."""

    sources: dict[str, int] = field(default_factory=dict)
    entry_tiers: list[Bucket] = field(default_factory=list)
    whale_entry_tiers: list[Bucket] = field(default_factory=list)
    time_buckets: list[Bucket] = field(default_factory=list)
    hours_est: list[Bucket] = field(default_factory=list)
    prob_buckets: list[Bucket] = field(default_factory=list)
    confluence: list[Bucket] = field(default_factory=list)
    regimes: list[Bucket] = field(default_factory=list)
    totals: dict[str, Any] = field(default_factory=dict)
    generated_at: float = 0.0

    @property
    def settled_rows(self) -> int:
        return _as_int(self.totals.get("settled_rows"))

    def as_dict(self) -> dict[str, Any]:
        return {
            "sources": self.sources,
            "settled_rows": self.settled_rows,
            "entry_tiers": [b.as_dict() for b in self.entry_tiers],
            "whale_entry_tiers": [b.as_dict() for b in self.whale_entry_tiers],
            "time_buckets": [b.as_dict() for b in self.time_buckets],
            "hours_est": [b.as_dict() for b in self.hours_est],
            "prob_buckets": [b.as_dict() for b in self.prob_buckets],
            "confluence": [b.as_dict() for b in self.confluence],
            "regimes": [b.as_dict() for b in self.regimes],
            "totals": self.totals,
            "generated_at": self.generated_at,
        }


# =============================================================================
# STAGE 1 — cross-database telemetry aggregation
# =============================================================================
try:  # Windows ships no tzdata, so fall back to a fixed EST offset.
    from zoneinfo import ZoneInfo

    _EASTERN: Any = ZoneInfo("America/New_York")
except Exception:  # noqa: BLE001 - the fallback below is good enough for bucketing
    _EASTERN = None


def _connect(name: str) -> sqlite3.Connection | None:
    """Open one historical store READ-ONLY (this pipeline never writes history)."""
    path = DATA_DIR / name
    if not path.exists():
        return None
    try:
        con = sqlite3.connect(f"file:{path}?mode=ro", uri=True, timeout=5.0)
        con.row_factory = sqlite3.Row
        return con
    except sqlite3.Error as exc:
        logger.warning("auto-tuner: cannot open %s: %s", name, exc)
        return None


#: Non-entry ``kings_signals`` outcomes that must never feed whale statistics.
KINGS_NON_ENTRY_OUTCOMES: tuple[str, ...] = ("claimed", "unparseable", "exit", "shadow")

KINGS_ENTRY_SIGNALS_SQL = (
    "select ts, asset, contract_type, side, max_entry_price, outcome, filled "
    "from kings_signals "
    "where lower(trim(coalesce(side, ''))) in ('yes', 'no', 'up', 'down') "
    "and lower(coalesce(outcome, '')) not in ("
    + ", ".join(f"'{o}'" for o in KINGS_NON_ENTRY_OUTCOMES)
    + ") and lower(coalesce(error, '')) <> 'unparseable'"
)


def _rows(name: str, sql: str, params: tuple[Any, ...] = ()) -> list[dict[str, Any]]:
    """Run one read-only query, returning plain dicts (``[]`` on any failure)."""
    con = _connect(name)
    if con is None:
        return []
    try:
        return [dict(r) for r in con.execute(sql, params).fetchall()]
    except sqlite3.Error as exc:
        logger.warning("auto-tuner: query on %s failed: %s", name, exc)
        return []
    finally:
        con.close()


def _tier_of(entry: float) -> str:
    for label, lo, hi in ENTRY_TIERS:
        if lo <= entry < hi:
            return label
    return ENTRY_TIERS[-1][0]


def _time_bucket_of(seconds: float) -> str:
    for label, lo, hi in TIME_BUCKETS:
        if lo <= seconds < hi:
            return label
    return TIME_BUCKETS[-1][0]


def _est_hour(ts: Any) -> int | None:
    """Hour-of-day 0-23 in US/Eastern for an epoch timestamp."""
    value = _as_float(ts, -1.0)
    if value <= 0:
        return None
    moment = datetime.fromtimestamp(value, tz=UTC)
    moment = (
        moment.astimezone(_EASTERN)
        if _EASTERN is not None
        else moment - timedelta(hours=5)  # fixed EST fallback
    )
    return int(moment.hour)


def _bucket_map(labels: list[str], source: str) -> dict[str, dict[str, list[float]]]:
    """``{label: {"entries": [], "pnls": [], "wins": n, "losses": n}}``."""
    return {
        label: {"entries": [], "pnls": [], "wins": 0, "losses": 0} for label in labels
    } | {}


def _add_sample(
    store: dict[str, dict[str, list[float]]],
    label: str,
    *,
    entry: float,
    won: bool | None,
    pnl_cents: float = 0.0,
) -> None:
    cell = store.setdefault(label, {"entries": [], "pnls": [], "wins": 0, "losses": 0})
    cell["entries"].append(entry)
    cell["pnls"].append(pnl_cents)
    if won is True:
        cell["wins"] += 1
    elif won is False:
        cell["losses"] += 1


def _build_buckets(
    store: Mapping[str, Mapping[str, Any]], source: str
) -> list[Bucket]:
    out: list[Bucket] = []
    for label, cell in store.items():
        bucket = Bucket(
            label=label,
            wins=_as_int(cell.get("wins")),
            losses=_as_int(cell.get("losses")),
            source=source,
        )
        out.append(
            _finalize(
                bucket,
                list(cell.get("entries") or []),
                list(cell.get("pnls") or []),
            )
        )
    return out


def _features_of(row: Mapping[str, Any]) -> dict[str, Any]:
    """Parse a ``features_json`` blob (``{}`` on any failure)."""
    raw = row.get("features_json")
    if isinstance(raw, dict):
        return dict(raw)
    if not isinstance(raw, str) or not raw.strip():
        return {}
    try:
        parsed = json.loads(raw)
    except (ValueError, TypeError):
        return {}
    return parsed if isinstance(parsed, dict) else {}


def collect_telemetry() -> Telemetry:
    """Stage 1 — every settled record from BOTH lanes, bucketed with fee-adjusted EV.

    Two price-tier views are produced deliberately:

    * ``entry_tiers`` — the LARGE-N brain view. The historical
      ``btc_15m_window_evaluations`` / ``window_outcomes`` stores carry no usable
      book ask (``market_ask_up`` is a constant placeholder), so the model's own
      conviction is used as the **fair-price proxy** for what the lane paid. This
      answers "does a 70¢-conviction entry clear its fee?" at scale.
    * ``whale_entry_tiers`` — the SMALL-N real-money view from actual Whale fills
      (``kings_trades`` + ``whale_score_ledger``); corroboration only, since it
      sits far below the N>=15 tightening gate.
    """
    tier_store: dict[str, dict[str, Any]] = {}
    whale_store: dict[str, dict[str, Any]] = {}
    prob_store: dict[str, dict[str, Any]] = {}
    hour_store: dict[str, dict[str, Any]] = {}
    regime_store: dict[str, dict[str, Any]] = {}
    time_store: dict[str, dict[str, Any]] = {}
    confluence_store: dict[str, dict[str, Any]] = {}
    sources: dict[str, int] = {}
    wins = 0
    losses = 0

    def _record(
        prob_side: float, entry: float, won: bool, *, ts: Any, regime: Any
    ) -> None:
        nonlocal wins, losses
        _add_sample(tier_store, _tier_of(entry), entry=entry, won=won)
        _add_sample(
            prob_store, f"{math.floor(prob_side * 10) / 10:.1f}", entry=entry, won=won
        )
        _add_sample(
            regime_store,
            str(regime or "unknown").strip().lower() or "unknown",
            entry=entry,
            won=won,
        )
        hour = _est_hour(ts)
        if hour is not None:
            _add_sample(hour_store, f"{hour:02d}", entry=entry, won=won)
        if won:
            wins += 1
        else:
            losses += 1

    # ---- BRAIN lane A: btc_edge.db Kalshi window evaluations (big N) --------
    evals = _rows(
        "btc_edge.db",
        "select window_start_sec, outcome, regime, features_json, market_key "
        "from btc_15m_window_evaluations "
        "where outcome in (0, 1) and lower(market_key) like 'kalshi%'",
    )
    sources["brain_kalshi_window_evaluations"] = len(evals)
    for row in evals:
        prob_up = _as_float(_features_of(row).get("option_implied_prob"), -1.0)
        if not 0.0 <= prob_up <= 1.0:
            continue
        up = prob_up >= 0.5
        outcome = _as_int(row.get("outcome"), -1)
        _record(
            prob_up if up else 1.0 - prob_up,
            prob_up if up else 1.0 - prob_up,
            (outcome == 1) if up else (outcome == 0),
            ts=row.get("window_start_sec"),
            regime=row.get("regime"),
        )

    # ---- BRAIN lane B: btc_15m_brain.db window outcomes (model prob) --------
    outcomes = _rows(
        "btc_15m_brain.db",
        "select window_start_ts, kalshi_outcome, model_prob_up, regime "
        "from window_outcomes where kalshi_outcome in ('up', 'down')",
    )
    sources["brain_window_outcomes"] = len(outcomes)
    for row in outcomes:
        prob_up = _as_float(row.get("model_prob_up"), -1.0)
        if not 0.0 <= prob_up <= 1.0:
            continue
        up = prob_up >= 0.5
        truth_up = str(row.get("kalshi_outcome") or "").strip().lower() == "up"
        _record(
            prob_up if up else 1.0 - prob_up,
            prob_up if up else 1.0 - prob_up,
            truth_up == up,
            ts=row.get("window_start_ts"),
            regime=row.get("regime"),
        )

    # ---- BRAIN lane C: real brain fills (entry price + settlement) ----------
    fills = _rows(
        "btc_15m_brain.db",
        "select venue, dir, entry_cents, won, settled_pnl_usd from bot_trades "
        "where entry_cents is not null and entry_cents > 0",
    )
    sources["brain_bot_trades"] = len(fills)
    brain_settled = 0
    real_by_asset: dict[str, list[float]] = {}  # asset -> [wins, losses, sum_entry]
    for row in fills:
        won = row.get("won")
        entry = _as_float(row.get("entry_cents")) / 100.0
        if won is None or not 0.0 < entry < 1.0:
            continue
        brain_settled += 1
        asset = str(row.get("venue") or "kalshi").strip().lower()
        r = real_by_asset.setdefault(asset, [0.0, 0.0, 0.0])
        r[0] += 1.0 if bool(won) else 0.0
        r[1] += 0.0 if bool(won) else 1.0
        r[2] += entry
        _add_sample(
            whale_store,
            f"brain_{_tier_of(entry)}",
            entry=entry,
            won=bool(won),
            pnl_cents=_as_float(row.get("settled_pnl_usd")) * 100.0,
        )
    sources["brain_settled_fills"] = brain_settled

    # ---- WHALE lane A: real graded fills in kings_trades -------------------
    # The ticker encodes the window close, so the time-to-expiry bucket is
    # reconstructed from the fill timestamp — this is the ONLY lane where the
    # entry TIMING (not just the price) is recorded.
    trades = _rows(
        "kings_picks_grader.db",
        "select ts, ticker, side, entry_price, contracts, status, won, pnl "
        "from kings_trades where entry_price is not null and entry_price > 0",
    )
    sources["whale_kings_trades"] = len(trades)
    whale_filled = 0
    for row in trades:
        won = row.get("won")
        entry = _as_float(row.get("entry_price"))
        if won is None or not 0.0 < entry < 1.0:
            continue
        status = str(row.get("status") or "").strip().lower()
        if status in ("error", "skipped", "shadow", "unfilled"):
            # Graded-but-never-filled rows carry no real money: keep them out of
            # the real-money tier view entirely.
            continue
        whale_filled += 1
        pnl_cents = _as_float(row.get("pnl")) * 100.0
        _add_sample(
            whale_store,
            f"whale_{_tier_of(entry)}",
            entry=entry,
            won=bool(won),
            pnl_cents=pnl_cents,
        )
        close_ts = _ticker_close_ts(row.get("ticker"))
        filled_ts = _as_float(row.get("ts"), 0.0)
        if close_ts is not None and filled_ts > 0:
            _add_sample(
                time_store,
                _time_bucket_of(close_ts - filled_ts),
                entry=entry,
                won=bool(won),
                pnl_cents=pnl_cents,
            )
    sources["whale_settled_fills"] = whale_filled

    # ---- WHALE lane B: settled per-account ledger rows --------------------
    ledger = _rows(
        "wallet_configs.db",
        "select ticker, account_key, contracts, entry_price_cents, "
        "settlement_status, net_pnl_cents from whale_score_ledger",
    )
    sources["whale_score_ledger"] = len(ledger)
    ledger_settled = 0
    for row in ledger:
        if str(row.get("settlement_status") or "").strip().upper() == "OPEN":
            continue
        entry = _as_float(row.get("entry_price_cents")) / 100.0
        if not 0.0 < entry < 1.0:
            continue
        ledger_settled += 1
        _add_sample(
            whale_store,
            f"whale_{_tier_of(entry)}",
            entry=entry,
            won=_as_float(row.get("net_pnl_cents")) > 0,
            pnl_cents=_as_float(row.get("net_pnl_cents")),
        )
    sources["whale_ledger_settled"] = ledger_settled

    # ---- CONFLUENCE: Whale call vs in-house brain --------------------------
    # Only windows where BOTH lanes have an opinion are counted, so "agreement"
    # is a real measurement rather than an artefact of sparse data.
    brain_by_window: dict[int, tuple[str, float]] = {}
    for row in outcomes:
        truth = str(row.get("kalshi_outcome") or "").strip().lower()
        prob_up = _as_float(row.get("model_prob_up"), -1.0)
        if truth in ("up", "down") and 0.0 <= prob_up <= 1.0:
            window = int(math.floor(_as_float(row.get("window_start_ts")) / 900.0) * 900)
            brain_by_window[window] = (truth, prob_up)

    # ONLY valid directional ENTRY calls. Bridge ``claimed`` placeholders,
    # ``unparseable`` chat, ``exit`` instructions and ``shadow`` watch-only rows
    # are not whale directions. ``error='unparseable'`` also excludes the legacy
    # rows written before the fix as ``outcome='skipped'`` with a defaulted
    # ``side='yes'`` (history is never rewritten, so it is filtered here).
    signals = _rows(
        "kings_picks_audit.db",
        KINGS_ENTRY_SIGNALS_SQL,
    )
    sources["whale_kings_signals"] = len(signals)
    confluence_matched = 0
    for row in signals:
        side = str(row.get("side") or "").strip().lower()
        side = {"up": "yes", "down": "no"}.get(side, side)
        ts = _as_float(row.get("ts"), 0.0)
        if side not in ("yes", "no") or ts <= 0:
            continue
        brain = brain_by_window.get(int(math.floor(ts / 900.0) * 900))
        if brain is None:
            continue
        truth, prob_up = brain
        whale_dir = "up" if side == "yes" else "down"
        brain_dir = "up" if prob_up >= 0.5 else "down"
        entry = _as_float(row.get("max_entry_price"), 0.0)
        if not 0.0 < entry < 1.0:
            entry = 0.5
        confluence_matched += 1
        _add_sample(
            confluence_store,
            "whale_brain_agree" if whale_dir == brain_dir else "whale_brain_disagree",
            entry=entry,
            won=whale_dir == truth,
        )
    sources["confluence_matched"] = confluence_matched

    all_entries = [e for cell in tier_store.values() for e in cell.get("entries") or []]
    avg_entry = (sum(all_entries) / len(all_entries)) if all_entries else 0.0
    total = wins + losses
    # Real-fill EV: computed STRICTLY from actual settled fills (bot_trades
    # entry_cents), NEVER from the model-probability proxy. This is what must
    # drive any auto-tune decision (min_edge / sizing).
    real_wins = int(sum(r[0] for r in real_by_asset.values()))
    real_losses = int(sum(r[1] for r in real_by_asset.values()))
    real_sum_entry = sum(r[2] for r in real_by_asset.values())
    real_avg_entry = (real_sum_entry / (real_wins + real_losses)) if (real_wins + real_losses) else 0.0
    real_ev = fee_adjusted_ev(real_wins, real_losses, real_avg_entry)
    real_fills_by_asset = {
        a: {
            "wins": int(r[0]), "losses": int(r[1]), "n": int(r[0] + r[1]),
            "avg_entry": round(r[2] / (r[0] + r[1]), 4) if (r[0] + r[1]) else 0.0,
            "ev_per_dollar": round(fee_adjusted_ev(int(r[0]), int(r[1]), r[2] / (r[0] + r[1])), 4) if (r[0] + r[1]) else 0.0,
        }
        for a, r in real_by_asset.items()
    }
    return Telemetry(
        sources=sources,
        entry_tiers=_build_buckets(tier_store, "brain_calibration(price=conviction)"),
        whale_entry_tiers=_build_buckets(whale_store, "real_money_fills"),
        time_buckets=_build_buckets(time_store, "whale_fill_timing"),
        hours_est=_build_buckets(hour_store, "brain_est_hour"),
        prob_buckets=_build_buckets(prob_store, "brain_conviction"),
        confluence=_build_buckets(confluence_store, "whale_vs_brain"),
        regimes=_build_buckets(regime_store, "brain_regime"),
        totals={
            "settled_rows": total,
            "wins": wins,
            "losses": losses,
            "win_rate": round(wins / total, 4) if total else 0.0,
            "avg_entry": round(avg_entry, 4),
            "overall_ev_per_dollar": round(real_ev, 4),
            "real_fill_ev_per_dollar": round(real_ev, 4),
            "real_fills": real_wins + real_losses,
            "real_fills_by_asset": real_fills_by_asset,
            "fee_rate": KALSHI_FEE_RATE,
        },
        generated_at=time.time(),
    )


_MONTHS: dict[str, int] = {
    "JAN": 1, "FEB": 2, "MAR": 3, "APR": 4, "MAY": 5, "JUN": 6,
    "JUL": 7, "AUG": 8, "SEP": 9, "OCT": 10, "NOV": 11, "DEC": 12,
}
_TICKER_CLOSE_RE = re.compile(r"^[A-Z0-9]+-(\d{2})([A-Z]{3})(\d{2})(\d{2})(\d{2})?")


def _ticker_close_ts(ticker: Any) -> float | None:
    """Epoch seconds of a window close, parsed from a Kalshi ticker.

    ``KXBTC15M-26NOV131630-30`` -> 2026-11-13 16:30 and
    ``KXBTCD-26NOV1323-T66899.99`` -> 2026-11-13 23:00. Kalshi's crypto tickers
    carry the LOCAL Eastern close clock, so the close is rebuilt in Eastern time
    (fixed EST offset when ``tzdata`` is unavailable) and converted to epoch.
    Returns ``None`` when the ticker does not carry a parseable window.
    """
    match = _TICKER_CLOSE_RE.match(str(ticker or "").strip().upper())
    if match is None:
        return None
    day, mon, yy, hh, mm = match.groups()
    month = _MONTHS.get(mon)
    if month is None:
        return None
    try:
        naive = datetime(
            2000 + int(yy), month, int(day), int(hh), int(mm or 0)
        )
    except (TypeError, ValueError):
        return None
    tzinfo = _EASTERN if _EASTERN is not None else timezone(timedelta(hours=-5))
    return naive.replace(tzinfo=tzinfo).timestamp()


# =============================================================================
# STAGE 2 — DeepSeek quant optimizer (+ deterministic empirical fallback)
# =============================================================================
DEEPSEEK_BASE_URL = "https://api.deepseek.com/v1"
DEEPSEEK_MODEL = "deepseek-chat"
DEEPSEEK_REASONER_MODEL = "deepseek-reasoner"
DEEPSEEK_TIMEOUT_S = 60.0

# PRIMARY optimizer provider. OpenRouter is what this deployment actually holds a
# key for (``OPENROUTER_API_KEY`` in ``.env``); a direct DeepSeek key is optional
# and only used when no OpenRouter key exists.
OPENROUTER_BASE_URL = "https://openrouter.ai/api/v1"
OPENROUTER_MODEL = "deepseek/deepseek-chat"
#: Explicit per-call timeout. A slow or rate-limited gateway must never delay live
#: order execution, so this is deliberately much shorter than the DeepSeek leg.
OPENROUTER_TIMEOUT_S = 15.0


def _openrouter_timeout_s() -> float:
    """Per-call timeout in seconds — never below the 15s tuning budget.

    ``OPENROUTER_TIMEOUT_MS`` in ``.env`` is calibrated for the 1-token Y/N/H
    execution gate (2.2s), which is nowhere near enough for an 1800-token JSON
    tuning proposal, so it is honoured ONLY when it is at least as generous as
    :data:`OPENROUTER_TIMEOUT_S`. Anything tighter (or absurd) falls back to 15s.
    """
    try:
        ms = float(str(os.getenv("OPENROUTER_TIMEOUT_MS", "") or "").strip() or 0.0)
    except (TypeError, ValueError):
        return OPENROUTER_TIMEOUT_S
    candidate = ms / 1000.0
    if candidate < OPENROUTER_TIMEOUT_S or candidate > 120.0:
        return OPENROUTER_TIMEOUT_S
    return candidate


def _openrouter_model() -> str:
    """Model slug: ``OPENROUTER_MODEL`` if set, else ``deepseek/deepseek-chat``."""
    override = str(os.getenv("OPENROUTER_MODEL", "") or "").strip()
    return override or OPENROUTER_MODEL

OPTIMIZER_SYSTEM = (
    "You are a senior quantitative execution optimizer for 15-minute and 1-hour "
    "Kalshi BTC/ETH/SOL binary contracts. You tune a live trading guard using "
    "ONLY the empirical statistics supplied. Every contract pays $1.00 on a win "
    "and $0.00 on a loss, and Kalshi charges a taker fee of "
    "ceil(0.07 * p * (1 - p)) per contract, so a high-priced favourite is often "
    "NEGATIVE expectancy after fees. Optimize for risk-adjusted net expectancy, "
    "not win rate. Reply with STRICT JSON only - no prose, no markdown."
)


@dataclass
class TuningProposal:
    """A parameter proposal plus its justification."""

    params: dict[str, float] = field(default_factory=dict)
    reasoning: dict[str, str] = field(default_factory=dict)
    findings: list[str] = field(default_factory=list)
    provider: str = "none"
    ok: bool = False
    raw: str = ""
    clamps: list[str] = field(default_factory=list)


def _extract_json(text: Any) -> dict[str, Any] | None:
    """Pull the first balanced JSON object out of an LLM reply."""
    raw = str(text or "").strip()
    if not raw:
        return None
    fenced = re.search(r"```(?:json)?\s*(.+?)```", raw, re.DOTALL | re.IGNORECASE)
    if fenced:
        raw = fenced.group(1).strip()
    start = raw.find("{")
    if start < 0:
        return None
    depth = 0
    in_string = False
    escaped = False
    for idx in range(start, len(raw)):
        char = raw[idx]
        if in_string:
            if escaped:
                escaped = False
            elif char == "\\":
                escaped = True
            elif char == '"':
                in_string = False
            continue
        if char == '"':
            in_string = True
        elif char == "{":
            depth += 1
        elif char == "}":
            depth -= 1
            if depth == 0:
                try:
                    return json.loads(raw[start : idx + 1])
                except ValueError:
                    return None
    return None


def _current_params() -> dict[str, float]:
    """The LIVE guard parameters (config.yaml -> typed Settings)."""
    params: dict[str, float] = {}
    try:
        from btc_edge.config import get_settings

        guard = get_settings().altcoin_guard
        for key in PARAM_BOUNDS:
            value = getattr(guard, key, None)
            if value is None:
                continue
            params[key] = _as_float(value)
        features = get_settings().features
        params["window_delta_weight"] = _as_float(
            getattr(features, "window_delta_weight", 6.0), 6.0
        )
    except Exception as exc:  # noqa: BLE001 - fall back to the module defaults
        logger.warning("auto-tuner: could not read live settings: %s", exc)
    # Any bound key the config does not carry falls back to its safe midpoint.
    for key, (low, high) in PARAM_BOUNDS.items():
        params.setdefault(key, round((low + high) / 2, 4))
    return params


def _compact_buckets(buckets: list[Bucket], *, min_rows: int = 1) -> list[dict[str, Any]]:
    """Only buckets with enough rows to be evidence (keeps the prompt small)."""
    return [b.as_dict() for b in buckets if b.n >= min_rows]


def build_optimizer_prompt(
    telemetry: Telemetry, current: Mapping[str, float]
) -> str:
    """The full empirical dossier + the current parameters + the reply schema."""
    schema = {
        "params": {
            key: "number" for key in PARAM_BOUNDS
        },
        "reasoning": {key: "one sentence citing the empirical bucket" for key in PARAM_BOUNDS},
        "findings": ["top 3 mathematical findings from the supplied data"],
    }
    dossier = {
        "empirical_summary": telemetry.as_dict(),
        "current_active_params": dict(current),
        "hard_bounds_you_must_respect": {k: list(v) for k, v in PARAM_BOUNDS.items()},
        "max_shift_per_run_pct": MAX_SHIFT_PCT * 100,
    }
    return (
        "EMPIRICAL DOSSIER (all figures are fee-adjusted, per $1 risked):\n"
        f"{json.dumps(dossier, indent=1, default=str)}\n\n"
        "TASK: return the OPTIMAL guard parameters for the next session.\n"
        "- `entry_tiers` uses the model conviction as the fair-price proxy "
        "(source=brain_calibration); `whale_entry_tiers` is real money at small N.\n"
        "- A bucket with negative `ev_per_dollar` is BLEEDING money after fees.\n"
        "- If the 70c+ tier is negative, raise the guard so those entries are "
        "blocked (raise `early_min_entry_price` toward 0.40 and/or `min_edge`).\n"
        "- Use `prob_buckets` to set `min_prob` where expectancy turns positive.\n"
        "- Use `confluence` to set `confluence_boost` (agree) / `confluence_penalty` "
        "(disagree): reward agreement, punish disagreement.\n"
        "- Use `late_window_sec` / `late_min_prob` from the `time_buckets` and the "
        "late-window conviction evidence.\n"
        "- Every value MUST stay inside hard_bounds_you_must_respect.\n\n"
        "REPLY WITH STRICT JSON MATCHING THIS SHAPE EXACTLY:\n"
        f"{json.dumps(schema, indent=1)}"
    )


async def _call_deepseek(prompt: str, api_key: str, model: str) -> tuple[str, str]:
    """One DeepSeek chat completion. Returns ``(text, provider_label)``.

    ``text`` is empty on any failure so the caller can degrade gracefully.
    """
    try:
        import httpx
    except Exception as exc:  # noqa: BLE001 - httpx is a hard dependency in practice
        return "", f"httpx_missing:{exc}"

    payload: dict[str, Any] = {
        "model": model,
        "messages": [
            {"role": "system", "content": OPTIMIZER_SYSTEM},
            {"role": "user", "content": prompt},
        ],
        "temperature": 0.2,
        "max_tokens": 1800,
        "stream": False,
    }
    headers = {
        "Authorization": f"Bearer {api_key}",
        "Content-Type": "application/json",
    }
    for attempt, body in enumerate((dict(payload, response_format={"type": "json_object"}), payload)):
        try:
            async with httpx.AsyncClient(timeout=DEEPSEEK_TIMEOUT_S) as client:
                resp = await client.post(
                    f"{DEEPSEEK_BASE_URL}/chat/completions", headers=headers, json=body
                )
        except Exception as exc:  # noqa: BLE001 - network faults are expected
            logger.warning("auto-tuner: DeepSeek call failed (%s): %s", model, exc)
            return "", f"deepseek_error:{type(exc).__name__}"
        if resp.status_code == 200:
            try:
                data = resp.json()
            except ValueError:
                return "", "deepseek_bad_json"
            choices = data.get("choices") or []
            if choices:
                message = choices[0].get("message") or {}
                text = str(message.get("content") or "").strip()
                if text:
                    return text, f"deepseek:{model}"
            return "", "deepseek_empty"
        logger.warning(
            "auto-tuner: DeepSeek HTTP %s (attempt %s, model %s)",
            resp.status_code,
            attempt + 1,
            model,
        )
        if resp.status_code in (401, 402, 403):
            return "", f"deepseek_http_{resp.status_code}"
    return "", "deepseek_failed"


async def _call_openrouter(prompt: str, api_key: str, model: str) -> tuple[str, str]:
    """One OpenRouter chat completion. Returns ``(text, provider_label)``.

    OpenRouter is the PRIMARY optimizer provider. ``text`` is empty on ANY failure
    so the caller degrades to the deterministic empirical tuner:

    * an explicit ``_openrouter_timeout_s()`` cap (15s by default),
    * a timeout / DNS / TLS fault returns IMMEDIATELY — never retried, because a
      slow gateway must not hold up live order execution,
    * HTTP 429 (rate limit), 502/503/504 (gateway) and 401/402/403 (auth/quota)
      also return immediately for the same reason,
    * only a 400 (a slug rejecting ``response_format``) retries once without it.
    """
    try:
        import httpx
    except Exception as exc:  # noqa: BLE001 - httpx is a hard dependency in practice
        return "", f"httpx_missing:{exc}"

    base = str(os.getenv("OPENROUTER_BASE_URL", "") or "").strip() or OPENROUTER_BASE_URL
    url = f"{base.rstrip('/')}/chat/completions"
    timeout_s = _openrouter_timeout_s()
    payload: dict[str, Any] = {
        "model": model,
        "messages": [
            {"role": "system", "content": OPTIMIZER_SYSTEM},
            {"role": "user", "content": prompt},
        ],
        "temperature": 0.2,
        "max_tokens": 1800,
        "stream": False,
    }
    headers = {
        "Authorization": f"Bearer {api_key}",
        "Content-Type": "application/json",
        "X-Title": str(os.getenv("OPENROUTER_APP_NAME", "") or "BTC-Edge").strip(),
    }
    site_url = str(os.getenv("OPENROUTER_SITE_URL", "") or "").strip()
    if site_url:
        # OpenRouter uses these purely for attribution; harmless when blank.
        headers["HTTP-Referer"] = site_url

    for attempt, body in enumerate(
        (dict(payload, response_format={"type": "json_object"}), payload)
    ):
        try:
            async with httpx.AsyncClient(timeout=timeout_s) as client:
                resp = await client.post(url, headers=headers, json=body)
        except Exception as exc:  # noqa: BLE001 - timeout/DNS/TLS are expected faults
            logger.warning(
                "auto-tuner: OpenRouter call failed (%s, %.1fs): %s",
                model,
                timeout_s,
                exc,
            )
            return "", f"openrouter_error:{type(exc).__name__}"
        if resp.status_code == 200:
            try:
                data = resp.json()
            except ValueError:
                return "", "openrouter_bad_json"
            choices = data.get("choices") or []
            if choices:
                message = choices[0].get("message") or {}
                text = str(message.get("content") or "").strip()
                if text:
                    return text, f"openrouter:{model}"
            return "", "openrouter_empty"
        logger.warning(
            "auto-tuner: OpenRouter HTTP %s (attempt %s, model %s)",
            resp.status_code,
            attempt + 1,
            model,
        )
        if resp.status_code != 400:
            return "", f"openrouter_http_{resp.status_code}"
    return "", "openrouter_failed"


async def _call_via_llm_provider(prompt: str) -> tuple[str, str]:
    """Fall back to the repo's own LLM client (OpenRouter -> local Ollama)."""
    try:
        from btc_edge.ml.llm_provider import get_llm_client

        client = get_llm_client()
        if not client.configured:
            return "", "llm_provider_unconfigured"
        result = await client.chat(
            [
                {"role": "system", "content": OPTIMIZER_SYSTEM},
                {"role": "user", "content": prompt},
            ],
            temperature=0.2,
            max_tokens=1800,
            json_mode=True,
            timeout=DEEPSEEK_TIMEOUT_S,
        )
        if result.ok and result.text:
            return str(result.text), f"llm_provider:{result.provider}"
        return "", f"llm_provider:{result.reason or 'failed'}"
    except Exception as exc:  # noqa: BLE001 - the fallback must never raise
        logger.warning("auto-tuner: llm_provider fallback failed: %s", exc)
        return "", f"llm_provider_error:{type(exc).__name__}"


def _bucket_of(buckets: Sequence[Bucket], label: str) -> Bucket | None:
    return next((b for b in buckets if b.label == label), None)


def _ev_of(buckets: Sequence[Bucket], label: str) -> tuple[float, int]:
    """``(ev_per_dollar, n)`` for one bucket label."""
    bucket = _bucket_of(buckets, label)
    if bucket is None:
        return 0.0, 0
    return bucket.ev_per_dollar, bucket.n


def _findings_of(telemetry: Telemetry) -> list[str]:
    """The strongest mathematical statements the real data supports."""
    findings: list[str] = []
    overall_ev = _as_float(telemetry.totals.get("overall_ev_per_dollar"))
    findings.append(
        f"Whole-book fee-adjusted expectancy {overall_ev:+.3f} per $1 risked over "
        f"{telemetry.settled_rows} settled windows "
        f"(win rate {_as_float(telemetry.totals.get('win_rate')):.1%}, "
        f"avg entry {_as_float(telemetry.totals.get('avg_entry')):.1%})."
    )
    tiers = [b for b in telemetry.entry_tiers if b.n > 0]
    bleeding = sorted(
        [b for b in tiers if b.ev_per_dollar < 0], key=lambda b: b.ev_per_dollar
    )
    if bleeding:
        worst = bleeding[0]
        findings.append(
            f"Entry tier {worst.label} is fee-NEGATIVE: {worst.ev_per_dollar:+.3f} per $1 "
            f"over n={worst.n} (win rate {worst.win_rate:.1%} vs "
            f"{worst.avg_entry:.1%} priced, fee {worst.fee_cents:.0f}c/contract)."
        )
    profitable = sorted(tiers, key=lambda b: -b.ev_per_dollar)
    if profitable and profitable[0].ev_per_dollar > 0:
        best = profitable[0]
        findings.append(
            f"Best-paying tier {best.label}: {best.ev_per_dollar:+.3f} per $1 over "
            f"n={best.n} (win rate {best.win_rate:.1%} vs {best.avg_entry:.1%} priced)."
        )
    agree_ev, agree_n = _ev_of(telemetry.confluence, "whale_brain_agree")
    disagree_ev, disagree_n = _ev_of(telemetry.confluence, "whale_brain_disagree")
    if agree_n or disagree_n:
        findings.append(
            f"Whale/Brain confluence: agreement {agree_ev:+.3f}/$1 (n={agree_n}) vs "
            f"disagreement {disagree_ev:+.3f}/$1 (n={disagree_n})."
        )
    return findings[:3] or ["No settled history found - nothing to optimise yet."]


def deterministic_proposal(
    telemetry: Telemetry, current: Mapping[str, float]
) -> TuningProposal:
    """Empirical optimizer - always available, never hallucinated.

    Each parameter is derived from the ONE bucket that measures it. A bucket
    below :data:`MIN_ROWS_FOR_TIGHTENING` is treated as NO EVIDENCE, so the
    parameter is left untouched rather than tightened on noise.
    """
    params: dict[str, float] = {}
    reasoning: dict[str, str] = {}

    def keep(key: str, why: str) -> None:
        params[key] = _as_float(current.get(key))
        reasoning[key] = why

    # --- min_prob: the lowest conviction bucket that pays after fees ---------
    viable = [
        b
        for b in telemetry.prob_buckets
        if b.n >= MIN_ROWS_FOR_TIGHTENING and b.ev_per_dollar > 0
    ]
    if viable:
        floor = min(_as_float(b.label) for b in viable)
        params["min_prob"] = floor
        reasoning["min_prob"] = (
            f"lowest conviction bucket with positive fee-adjusted EV "
            f"({floor:.1f}, n={sum(b.n for b in viable)})"
        )
    elif telemetry.prob_buckets:
        params["min_prob"] = PARAM_BOUNDS["min_prob"][1]
        reasoning["min_prob"] = (
            "NO conviction bucket cleared its taker fee - tighten to the upper bound"
        )
    else:
        keep("min_prob", "no conviction history yet")

    # --- price band from the entry tiers -----------------------------------
    tiers = {b.label: b for b in telemetry.entry_tiers}
    frozen = tiers.get("70c+_frozen")
    if (
        frozen is not None
        and frozen.n >= MIN_ROWS_FOR_TIGHTENING
        and frozen.ev_per_dollar < 0
    ):
        params["max_entry_price"] = min(
            _as_float(current.get("max_entry_price"), 0.80), FROZEN_PRICE_FLOOR - 0.01
        )
        reasoning["max_entry_price"] = (
            f"70c+ tier EV {frozen.ev_per_dollar:+.3f}/$1 over n={frozen.n} "
            f"(win {frozen.win_rate:.0%} vs {frozen.avg_entry:.0%} priced) - block the frozen band"
        )
    else:
        keep("max_entry_price", "frozen band not proven negative at n>=15")

    # --- the frozen-band fee firewall (0/1 flag) ---------------------------
    if (
        frozen is not None
        and frozen.n >= MIN_ROWS_FOR_TIGHTENING
        and frozen.ev_per_dollar < 0
    ):
        params["block_negative_ev_above_frozen"] = 1.0
        reasoning["block_negative_ev_above_frozen"] = (
            f"70c+ tier EV {frozen.ev_per_dollar:+.3f}/$1 over n={frozen.n} "
            f"(win {frozen.win_rate:.0%} vs {frozen.avg_entry:.0%} priced) - "
            "enable the frozen-band fee firewall"
        )
    else:
        keep(
            "block_negative_ev_above_frozen",
            "frozen band not proven negative at n>=15",
        )

    floor_tiers = [
        b
        for b in telemetry.entry_tiers
        if b.n >= MIN_ROWS_FOR_TIGHTENING and b.ev_per_dollar > 0
    ]
    if floor_tiers:
        best = min(floor_tiers, key=lambda b: b.avg_entry)
        params["early_min_entry_price"] = best.avg_entry
        reasoning["early_min_entry_price"] = (
            f"cheapest profitable tier {best.label} "
            f"(EV {best.ev_per_dollar:+.3f}, n={best.n})"
        )
    else:
        keep("early_min_entry_price", "no tier proved profitable at n>=15")

    # --- min_edge: NEVER a death-spiral -------------------------------------
    # A fee-negative book must NOT raise min_edge to an unfillable number (that
    # is exactly what strangled BTC via the old 0.03 + abs(ev)*0.5 formula).
    # Instead: leave min_edge at its current value, hard-capped at
    # MIN_EDGE_HARD_CAP, and flag sizing/Kelly throttling when REAL fills prove
    # negative EV. Thin assets (< MIN_REAL_FILLS_PER_ASSET) are left untouched.
    real_ev = _as_float(telemetry.totals.get("real_fill_ev_per_dollar"))
    real_fills = _as_int(telemetry.totals.get("real_fills"))
    current_min_edge = _as_float(current.get("min_edge", 0.03))
    if real_fills < MIN_REAL_FILLS_PER_ASSET:
        keep(
            "min_edge",
            f"insufficient real fills ({real_fills} < {MIN_REAL_FILLS_PER_ASSET}) — abstain",
        )
    else:
        capped = min(current_min_edge, MIN_EDGE_HARD_CAP)
        params["min_edge"] = round(capped, 4)
        if real_ev < 0:
            reasoning["min_edge"] = (
                f"real-fill EV {real_ev:+.3f}/$1 over n={real_fills} is fee-negative: "
                f"kept min_edge at {capped:.4f} (never auto-raised) — throttle "
                f"position sizing/Kelly instead of raising the edge floor"
            )
        else:
            reasoning["min_edge"] = (
                f"real-fill EV {real_ev:+.3f}/$1 over n={real_fills}: "
                f"min_edge {capped:.4f} unchanged"
            )

    # --- late window from the <90s bucket ---------------------------------
    late = _bucket_of(telemetry.time_buckets, "lt_90s")
    if late is not None and late.n >= MIN_ROWS_FOR_TIGHTENING:
        if late.ev_per_dollar < 0:
            params["late_window_sec"] = min(
                PARAM_BOUNDS["late_window_sec"][1],
                _as_float(current.get("late_window_sec"), 90.0) * 1.5,
            )
            reasoning["late_window_sec"] = (
                f"late entries bleed ({late.ev_per_dollar:+.3f}/$1, n={late.n}) "
                "- widen the strict window"
            )
        else:
            keep("late_window_sec", "late entries are not proven negative")
        params["late_min_prob"] = max(
            PARAM_BOUNDS["late_min_prob"][0], round(late.win_rate + 0.05, 4)
        )
        reasoning["late_min_prob"] = (
            f"late-window realised win rate {late.win_rate:.0%} (n={late.n}) + 5pt margin"
        )
    else:
        keep("late_window_sec", "no late-window history at n>=15")
        keep("late_min_prob", "no late-window history at n>=15")

    # --- confluence from the Whale-vs-Brain join --------------------------
    agree_ev, agree_n = _ev_of(telemetry.confluence, "whale_brain_agree")
    disagree_ev, disagree_n = _ev_of(telemetry.confluence, "whale_brain_disagree")
    if agree_n >= MIN_ROWS_FOR_TIGHTENING and agree_ev > 0:
        params["confluence_boost"] = 1.25
        reasoning["confluence_boost"] = (
            f"agreement is profitable (EV {agree_ev:+.3f}/$1, n={agree_n}) - reward it"
        )
    else:
        keep("confluence_boost", "agreement not proven profitable at n>=15")
    if disagree_n >= MIN_ROWS_FOR_TIGHTENING and disagree_ev < 0:
        params["confluence_penalty"] = 0.50
        reasoning["confluence_penalty"] = (
            f"disagreement bleeds (EV {disagree_ev:+.3f}/$1, n={disagree_n}) - halve its size"
        )
    else:
        keep("confluence_penalty", "disagreement not proven negative at n>=15")

    keep("max_edge", "divergence cap has no direct bucket evidence")
    keep("window_delta_weight", "feature weight has no direct bucket evidence")

    return TuningProposal(
        params=params,
        reasoning=reasoning,
        findings=_findings_of(telemetry),
        provider="deterministic_empirical",
        ok=True,
    )


def _proposal_from_payload(
    payload: Any, *, provider: str, raw: str
) -> TuningProposal:
    """Coerce an LLM payload into a TuningProposal (tolerant of shape drift)."""
    params: dict[str, float] = {}
    reasoning: dict[str, str] = {}
    findings: list[str] = []
    if isinstance(payload, Mapping):
        raw_params = payload.get("params")
        if isinstance(raw_params, Mapping):
            for key, value in raw_params.items():
                canonical = PARAM_ALIASES.get(
                    str(key).strip().lower(), str(key).strip().lower()
                )
                if canonical not in PARAM_BOUNDS:
                    continue
                number = _as_float(value, float("nan"))
                if number == number:  # NaN guard
                    params[canonical] = number
        raw_reasoning = payload.get("reasoning")
        if isinstance(raw_reasoning, Mapping):
            reasoning = {str(k): str(v) for k, v in raw_reasoning.items()}
        raw_findings = payload.get("findings")
        if isinstance(raw_findings, list):
            findings = [str(item) for item in raw_findings if str(item).strip()]
    return TuningProposal(
        params=params,
        reasoning=reasoning,
        findings=findings[:3],
        provider=provider,
        ok=bool(params),
        raw=raw,
    )


async def optimize(telemetry: Telemetry, current: Mapping[str, float]) -> TuningProposal:
    """Stage 2 - OpenRouter, then direct DeepSeek, then the repo LLM, then empirics.

    OpenRouter is PRIMARY because that is the key this deployment actually holds
    (``OPENROUTER_API_KEY``); a direct DeepSeek key is now an OPTIONAL branch that
    only runs when no OpenRouter key is configured.

    The LLM's numbers win for every key it speaks to, but the **deterministic
    empirical proposal is used as the baseline** for any key it omits. A tuning
    run therefore always produces a complete, evidence-backed payload: a partial
    LLM reply can never silently drop a decisive finding, and a missing key, an
    HTTP 429/502, a timeout or an unparseable reply degrades to pure empirics
    rather than aborting the pipeline or blocking live order execution.
    """
    prompt = build_optimizer_prompt(telemetry, current)
    openrouter_key = str(os.getenv("OPENROUTER_API_KEY", "") or "").strip()
    deepseek_key = str(os.getenv("DEEPSEEK_API_KEY", "") or "").strip()
    last_reason = "no_llm_key"
    llm: TuningProposal | None = None

    if openrouter_key:
        # PRIMARY — OpenRouter (``deepseek/deepseek-chat`` by default).
        text, label = await _call_openrouter(prompt, openrouter_key, _openrouter_model())
        last_reason = label
        if text:
            parsed = _extract_json(text)
            if parsed is None:
                last_reason = "openrouter_unparseable_json"
            else:
                candidate = _proposal_from_payload(parsed, provider=label, raw=text)
                if candidate.ok:
                    llm = candidate
                else:
                    last_reason = "openrouter_unusable_params"
    elif deepseek_key:
        # OPTIONAL — direct DeepSeek, only when no OpenRouter key is configured.
        text, label = await _call_deepseek(prompt, deepseek_key, DEEPSEEK_MODEL)
        last_reason = label
        if not text:
            text, label = await _call_deepseek(prompt, deepseek_key, DEEPSEEK_REASONER_MODEL)
            last_reason = label
        if text:
            parsed = _extract_json(text)
            if parsed is None:
                last_reason = "deepseek_unparseable_json"
            else:
                candidate = _proposal_from_payload(parsed, provider=label, raw=text)
                if candidate.ok:
                    llm = candidate
                else:
                    last_reason = "deepseek_unusable_params"
    else:
        logger.info(
            "auto-tuner: neither OPENROUTER_API_KEY nor DEEPSEEK_API_KEY set "
            "-> trying the repo LLM provider"
        )

    if llm is None:
        text, label = await _call_via_llm_provider(prompt)
        last_reason = label
        if text:
            parsed = _extract_json(text)
            if parsed is None:
                last_reason = "llm_unparseable_json"
            else:
                candidate = _proposal_from_payload(parsed, provider=label, raw=text)
                if candidate.ok:
                    llm = candidate
                else:
                    last_reason = "llm_unusable_params"

    baseline = deterministic_proposal(telemetry, current)
    if llm is None:
        logger.warning(
            "auto-tuner: no LLM verdict (%s) -> deterministic empirical optimizer",
            last_reason,
        )
        baseline.raw = f"fallback_reason={last_reason}"
        return baseline

    merged_params = {**baseline.params, **llm.params}
    merged_reasoning = {**baseline.reasoning, **llm.reasoning}
    # Evidence-locked keys: a decisive empirical finding outranks the LLM.
    for key in _EVIDENCE_LOCKED:
        if key not in baseline.params:
            continue
        if _evidence_rows(telemetry, key) < MIN_ROWS_FOR_TIGHTENING:
            continue
        # Only lock when the EMPIRICAL optimizer itself moved the value on
        # evidence. If it simply carried the current value forward it had no
        # opinion, so the LLM is free to decide.
        if abs(_as_float(baseline.params[key]) - _as_float(current.get(key))) < 1e-9:
            continue
        if abs(_as_float(merged_params.get(key)) - _as_float(baseline.params.get(key))) < 1e-9:
            continue
        logger.info(
            "auto-tuner: evidence-locked %s -> %s (LLM proposed %s)",
            key,
            baseline.params[key],
            merged_params.get(key),
        )
        merged_params[key] = baseline.params[key]
        merged_reasoning[key] = (
            f"{baseline.reasoning.get(key, 'empirical')} "
            "[EVIDENCE-LOCKED: the measured bucket outranks the model's opinion]"
        )

    return TuningProposal(
        params=merged_params,
        reasoning=merged_reasoning,
        findings=llm.findings or baseline.findings,
        provider=llm.provider,
        ok=True,
        raw=llm.raw,
    )


# =============================================================================
# STAGE 3 - hard production safety clamps + snapshot backup
# =============================================================================
#: ``+1`` = a HIGHER value is stricter (tightening), ``-1`` = LOWER is stricter.
_TIGHTENING_DIRECTION: dict[str, int] = {
    "min_prob": +1,
    "early_min_entry_price": +1,
    "min_edge": +1,
    "late_min_prob": +1,
    "max_entry_price": -1,
    "confluence_penalty": -1,
    "late_window_sec": -1,
    "block_negative_ev_above_frozen": +1,
}

#: Keys whose value is EVIDENCE-LOCKED: when the deciding bucket carries enough
#: settled rows, the EMPIRICAL value wins over the LLM's opinion. These encode
#: the rules that must never be talked out of by a model — e.g. "block a price
#: band that is measurably fee-negative" is a fact about the data, not a judgment.
_EVIDENCE_LOCKED: frozenset[str] = frozenset(
    {
        "block_negative_ev_above_frozen",
        # The price CEILING is also a fact about the data: if the 70c+ band is
        # measurably fee-negative, the ceiling must come down to exclude it. A
        # model cannot argue a bucket out of existence.
        "max_entry_price",
    }
)


def _evidence_rows(telemetry: Telemetry | None, key: str) -> int:
    """How many settled rows back a change to ``key`` (0 = no evidence)."""
    if telemetry is None:
        return 0
    if key == "max_entry_price":
        bucket = _bucket_of(telemetry.entry_tiers, "70c+_frozen")
        return bucket.n if bucket else 0
    if key == "early_min_entry_price":
        return max((b.n for b in telemetry.entry_tiers), default=0)
    if key == "min_prob":
        return max((b.n for b in telemetry.prob_buckets), default=0)
    if key in ("late_window_sec", "late_min_prob"):
        return max((b.n for b in telemetry.time_buckets), default=0)
    if key.startswith("confluence"):
        return max((b.n for b in telemetry.confluence), default=0)
    return telemetry.settled_rows


def clamp_params(
    proposed: Mapping[str, Any],
    current: Mapping[str, float],
    *,
    telemetry: Telemetry | None = None,
) -> tuple[dict[str, float], list[str]]:
    """Clamp a proposal into survival bounds. Returns ``(safe_params, events)``.

    Four independent gates, applied in order:

    1. **Unknown keys** are dropped (only :data:`PARAM_BOUNDS` is tunable).
    2. **Absolute bounds** - the value is snapped into its ``(low, high)`` band.
    3. **Per-run shift cap** - at most :data:`MAX_SHIFT_PCT` (+/-15%) from prior.
    4. **Evidence gate** - a TIGHTENING change is reverted unless the bucket that
       measures it carries at least :data:`MIN_ROWS_FOR_TIGHTENING` settled rows,
       so a hallucinated or noise-driven tightening cannot reach production.
    """
    safe: dict[str, float] = {}
    events: list[str] = []
    for key, raw in (proposed or {}).items():
        if key not in PARAM_BOUNDS:
            events.append(f"{key}: not tunable -> ignored")
            continue
        try:
            value = float(raw)
        except (TypeError, ValueError):
            events.append(f"{key}: non-numeric {raw!r} -> ignored")
            continue
        if value != value:  # NaN
            events.append(f"{key}: NaN -> ignored")
            continue
        low, high = PARAM_BOUNDS[key]
        prior = _as_float(current.get(key), value)
        if value < low:
            events.append(f"{key}: {value:g} raised to the {low:g} floor")
            value = low
        elif value > high:
            events.append(f"{key}: {value:g} lowered to the {high:g} ceiling")
            value = high
        limit = abs(prior) * MAX_SHIFT_PCT
        if limit > 0:
            if value > prior + limit:
                events.append(
                    f"{key}: +shift capped at {MAX_SHIFT_PCT:.0%} -> {prior + limit:.4g}"
                )
                value = prior + limit
            elif value < prior - limit:
                events.append(
                    f"{key}: -shift capped at {MAX_SHIFT_PCT:.0%} -> {prior - limit:.4g}"
                )
                value = prior - limit
        direction = _TIGHTENING_DIRECTION.get(key, 0)
        tightens = (direction > 0 and value > prior) or (
            direction < 0 and value < prior
        )
        if tightens:
            rows = _evidence_rows(telemetry, key)
            if rows < MIN_ROWS_FOR_TIGHTENING:
                events.append(
                    f"{key}: tightening refused - only {rows} settled rows "
                    f"(needs {MIN_ROWS_FOR_TIGHTENING}); kept {prior:.4g}"
                )
                value = prior
        safe[key] = round(value, 4)
    return safe, events


def snapshot_current(*, params: Mapping[str, float], note: str = "") -> Path:
    """Persist the LIVE config + params. Returns the snapshot path.

    The full ``config.yaml`` text is embedded so :func:`rollback` can restore the
    file byte-for-byte, not just the tuned keys.
    """
    SNAPSHOT_DIR.mkdir(parents=True, exist_ok=True)
    stamp = datetime.now(tz=UTC).strftime("%Y%m%dT%H%M%SZ")
    path = SNAPSHOT_DIR / f"snapshot_{stamp}.json"
    config_text = ""
    if CONFIG_PATH.exists():
        config_text = CONFIG_PATH.read_text(encoding="utf-8", errors="replace")
    payload = {
        "created_at": datetime.now(tz=UTC).isoformat(),
        "note": note,
        "config_path": str(CONFIG_PATH),
        "params": {k: _as_float(v) for k, v in (params or {}).items()},
        "config_yaml": config_text,
    }
    path.write_text(json.dumps(payload, indent=2), encoding="utf-8")
    logger.info("auto-tuner: snapshot saved -> %s", path)
    return path


def list_snapshots() -> list[Path]:
    """Every snapshot, oldest first."""
    if not SNAPSHOT_DIR.exists():
        return []
    return sorted(SNAPSHOT_DIR.glob("snapshot_*.json"))


def rollback(snapshot: str | Path | None = None) -> dict[str, Any]:
    """Restore ``config/config.yaml`` from a snapshot (newest when unspecified).

    Also rewrites ``data/tuned_params.json`` so the hot-reloading guard snaps
    back to the snapshotted values on its next call - no restart required.
    """
    candidates = list_snapshots()
    if not candidates:
        return {"ok": False, "reason": "no_snapshots"}
    target = Path(snapshot) if snapshot else candidates[-1]
    if not target.exists():
        return {"ok": False, "reason": f"missing:{target}"}
    try:
        payload = json.loads(target.read_text(encoding="utf-8"))
    except (ValueError, OSError) as exc:
        return {"ok": False, "reason": f"unreadable:{exc}"}
    config_text = str(payload.get("config_yaml") or "")
    if config_text and CONFIG_PATH.exists():
        with contextlib.suppress(OSError):
            shutil.copy2(CONFIG_PATH, CONFIG_PATH.with_name("config.yaml.pre_rollback"))
        CONFIG_PATH.write_text(config_text, encoding="utf-8")
    params = payload.get("params") or {}
    restored = {str(k): _as_float(v) for k, v in params.items()} if isinstance(params, Mapping) else {}
    if restored:
        write_tuned_params(restored, provider="rollback", note=f"restored {target.name}")
    return {"ok": True, "snapshot": str(target), "params": restored}


# =============================================================================
# STAGE 4 - live application + Telegram digest
# =============================================================================
WHALE_GROUP_CHAT_ID = "-1004487238478"
ADMIN_CHAT_ID = "8462870321"

#: Which YAML section each tunable key lives in.
_CONFIG_SECTIONS: dict[str, str] = {
    "min_prob": "altcoin_guard",
    "early_min_entry_price": "altcoin_guard",
    "max_entry_price": "altcoin_guard",
    "min_edge": "altcoin_guard",
    "max_edge": "altcoin_guard",
    "late_window_sec": "altcoin_guard",
    "late_min_prob": "altcoin_guard",
    "confluence_boost": "altcoin_guard",
    "confluence_penalty": "altcoin_guard",
    "block_negative_ev_above_frozen": "altcoin_guard",
    "window_delta_weight": "features",
}

#: Keys that must be written to YAML as a boolean, not a float.
_BOOL_KEYS: frozenset[str] = frozenset({"block_negative_ev_above_frozen"})


def _fmt_value(value: Any) -> str:
    """Render a float the way the hand-written config does (``6.0`` / ``0.55``)."""
    number = _as_float(value)
    if float(number).is_integer():
        return f"{number:.1f}"
    return f"{number:g}"


def _config_value(key: str, value: Any) -> str:
    """The YAML literal for one tuned key (``true``/``false`` for flags)."""
    if key in _BOOL_KEYS:
        return "true" if _as_float(value) > 0.5 else "false"
    return _fmt_value(value)


def write_tuned_params(
    params: Mapping[str, float],
    *,
    provider: str = "unknown",
    note: str = "",
    telemetry: Telemetry | None = None,
) -> Path:
    """Write the RUNTIME tuned file the guard hot-reloads.

    This is the file :func:`btc_edge.strategies.altcoin_gate.tuned_guard_params`
    reads on every guard call, which is what makes a tuned run take effect on the
    NEXT entry instead of after a 6-minute cold reboot.
    """
    TUNED_PARAMS_PATH.parent.mkdir(parents=True, exist_ok=True)
    payload: dict[str, Any] = {
        "generated_at": datetime.now(tz=UTC).isoformat(),
        "generated_at_epoch": time.time(),
        "provider": provider,
        "note": note,
        "params": {k: _as_float(v) for k, v in (params or {}).items()},
    }
    if telemetry is not None:
        payload["sample"] = {
            "settled_rows": telemetry.settled_rows,
            "win_rate": telemetry.totals.get("win_rate"),
            "overall_ev_per_dollar": telemetry.totals.get("overall_ev_per_dollar"),
            "real_fill_ev_per_dollar": telemetry.totals.get("real_fill_ev_per_dollar"),
            "real_fills": telemetry.totals.get("real_fills"),
            "real_fills_by_asset": telemetry.totals.get("real_fills_by_asset"),
            "sources": telemetry.sources,
        }
    TUNED_PARAMS_PATH.write_text(json.dumps(payload, indent=2), encoding="utf-8")
    logger.info("auto-tuner: tuned params written -> %s", TUNED_PARAMS_PATH)
    return TUNED_PARAMS_PATH


def apply_to_config_yaml(
    params: Mapping[str, float], *, path: Path = CONFIG_PATH
) -> list[str]:
    """Patch tuned values into ``config/config.yaml`` IN PLACE.

    Only the scalar values of known keys inside the ``altcoin_guard:`` /
    ``features:`` blocks are rewritten. Every comment, blank line and unrelated
    key is preserved verbatim, and a tuned key the file does not already carry is
    appended to the END of its own section (never as a duplicate section, which
    would silently drop the original's other keys). Returns the change list.
    """
    if not path.exists():
        return []
    lines = path.read_text(encoding="utf-8").splitlines()
    section_of: list[str] = []
    current = ""
    for line in lines:
        stripped = line.strip()
        if (
            line
            and not line[0].isspace()
            and stripped.endswith(":")
            and not stripped.startswith("#")
        ):
            current = stripped[:-1]
        section_of.append(current)

    changes: list[str] = []
    insert_after: dict[int, list[tuple[str, Any]]] = {}
    for key, value in (params or {}).items():
        target = _CONFIG_SECTIONS.get(key)
        if target is None:
            continue
        pattern = re.compile(rf"^(\s+){re.escape(key)}\s*:\s*([^#]*?)(\s*#.*)?$")
        hit: tuple[int, re.Match[str]] | None = None
        for idx, line in enumerate(lines):
            if section_of[idx] != target:
                continue
            match = pattern.match(line)
            if match is not None:
                hit = (idx, match)
                break
        if hit is not None:
            idx, match = hit
            old_text = (match.group(2) or "").strip()
            new_text = _config_value(key, value)
            if old_text != new_text:
                lines[idx] = f"{match.group(1)}{key}: {new_text}{match.group(3) or ''}"
                changes.append(f"{key}: {old_text} -> {new_text}")
            continue
        last = max(
            (i for i, name in enumerate(section_of) if name == target), default=None
        )
        if last is None:
            continue
        insert_after.setdefault(last, []).append((key, value))
        changes.append(f"{key}: (absent) -> {_config_value(key, value)}")

    for idx in sorted(insert_after, reverse=True):
        block = [
            f"  {key}: {_config_value(key, value)}" for key, value in insert_after[idx]
        ]
        lines[idx + 1 : idx + 1] = block

    path.write_text("\n".join(lines) + "\n", encoding="utf-8")
    logger.info("auto-tuner: config.yaml patched (%d change(s))", len(changes))
    return changes


def reload_runtime_config() -> bool:
    """Clear the cached Settings so the next ``get_settings()`` re-reads the YAML."""
    try:
        from btc_edge.config import get_settings

        get_settings.cache_clear()
        get_settings()
        return True
    except Exception as exc:  # noqa: BLE001 - a reload fault must not kill the run
        logger.warning("auto-tuner: settings reload failed: %s", exc)
        return False


def format_digest(
    *,
    telemetry: Telemetry,
    proposal: TuningProposal,
    changes: Sequence[str],
    clamps: Sequence[str],
    snapshot: Path | None,
) -> str:
    """The Telegram digest: the sample, every Old -> New change, top findings."""
    totals = telemetry.totals
    brain_rows = _as_int(telemetry.sources.get("brain_kalshi_window_evaluations")) + _as_int(
        telemetry.sources.get("brain_window_outcomes")
    )
    whale_rows = (
        _as_int(telemetry.sources.get("whale_settled_fills"))
        + _as_int(telemetry.sources.get("whale_ledger_settled"))
        + _as_int(telemetry.sources.get("brain_settled_fills"))
    )
    lines = [
        "🧠 AUTO-TUNER — MODEL IMPROVEMENT RUN",
        "━━━━━━━━━━━━━━━━━━━━━━",
        f"📊 Sample: {telemetry.settled_rows} settled windows "
        f"(Brain {brain_rows} + Whale {whale_rows})",
        f"   Win rate {_as_float(totals.get('win_rate')):.1%} | fee-adj EV "
        f"{_as_float(totals.get('overall_ev_per_dollar')):+.3f} per $1 risked",
        f"🤖 Optimizer: {proposal.provider}",
        f"💾 Snapshot: {snapshot.name if snapshot else 'not taken (dry run)'}",
        "",
        "📈 PARAMETER CHANGES (Old -> New):",
    ]
    if changes:
        lines.extend(f"  • {change}" for change in changes)
    else:
        lines.append("  • no value changed (every candidate clamped to the prior level)")
    lines.append("")
    lines.append("🛡️ SAFETY CLAMPS APPLIED:")
    if clamps:
        lines.extend(f"  • {event}" for event in list(clamps)[:6])
        if len(clamps) > 6:
            lines.append(f"  • ... +{len(clamps) - 6} more")
    else:
        lines.append("  • none needed")
    lines.append("")
    lines.append("🧮 TOP FINDINGS FROM OUR DATA:")
    findings = proposal.findings or ["(no findings produced)"]
    lines.extend(
        f"  {idx}. {finding}" for idx, finding in enumerate(findings[:3], start=1)
    )
    lines.append("")
    lines.append("✅ Applied live: config.yaml + data/tuned_params.json (guard hot-reloads)")
    return "\n".join(lines)


async def send_digest(text: str) -> dict[str, bool]:
    """Post the digest to the Admin DM ONLY (best-effort).

    The whale group is the SUBSCRIBER FLOOR and must carry only live calls — a
    routine tuning digest would bury whale calls under chatter. The digest
    therefore routes to the Admin DM alone, never the group.
    """
    sent: dict[str, bool] = {"admin": False}
    try:
        from btc_edge.kings_picks.personal_dm_console import send_message
    except Exception as exc:  # noqa: BLE001 - a missing transport must not raise
        logger.warning("auto-tuner: telegram transport unavailable: %s", exc)
        return sent
    try:
        result = await send_message(ADMIN_CHAT_ID, text, parse_mode=None)
        sent["admin"] = bool(result)
    except Exception as exc:  # noqa: BLE001 - one channel must not block the other
        logger.warning("auto-tuner: digest send (admin) failed: %s", exc)
    return sent


def _append_history(record: Mapping[str, Any]) -> None:
    """Append one run to the JSONL audit trail (never raises)."""
    try:
        TUNING_HISTORY_PATH.parent.mkdir(parents=True, exist_ok=True)
        with TUNING_HISTORY_PATH.open("a", encoding="utf-8") as handle:
            handle.write(json.dumps(record, default=str) + "\n")
    except OSError as exc:
        logger.debug("auto-tuner: history append failed: %s", exc)


async def run_pipeline(
    *, apply: bool = False, note: str = "", send: bool = True
) -> dict[str, Any]:
    """Execute the full 4-stage pipeline. Never raises.

    ``apply=False`` is a pure DRY RUN: it computes everything and writes nothing
    (not even a snapshot). ``apply=True`` snapshots FIRST, then clamps, then
    writes the config + runtime file, then posts the digest.
    """
    telemetry = collect_telemetry()
    current = _current_params()
    proposal = await optimize(telemetry, current)
    safe, clamp_events = clamp_params(proposal.params, current, telemetry=telemetry)

    snapshot: Path | None = None
    changes: list[str] = []
    sent: dict[str, bool] = {}
    if apply:
        # SNAPSHOT FIRST - the operator can always --rollback to this exact state.
        snapshot = snapshot_current(params=current, note=note or proposal.provider)
        # Do NOT mutate git-tracked config/config.yaml at runtime. Tuned overrides
        # live ONLY in data/tuned_params.json (hot-reloaded by the guard). This
        # keeps config.yaml clean and reproducible from git.
        changes = []
        write_tuned_params(
            safe, provider=proposal.provider, note=note, telemetry=telemetry
        )
        reload_runtime_config()

    digest = format_digest(
        telemetry=telemetry,
        proposal=proposal,
        changes=changes,
        clamps=clamp_events,
        snapshot=snapshot,
    )
    if apply and send:
        sent = await send_digest(digest)

    _append_history(
        {
            "ran_at": datetime.now(tz=UTC).isoformat(),
            "mode": "apply" if apply else "dry_run",
            "provider": proposal.provider,
            "settled_rows": telemetry.settled_rows,
            "overall_ev_per_dollar": telemetry.totals.get("overall_ev_per_dollar"),
            "current": current,
            "proposed": proposal.params,
            "applied": safe,
            "changes": changes,
            "clamps": clamp_events,
            "snapshot": str(snapshot) if snapshot else None,
            "sent": sent,
        }
    )
    return {
        "status": "applied" if apply else "dry_run",
        "telemetry": telemetry,
        "current": current,
        "proposal": proposal,
        "applied_params": safe,
        "changes": changes,
        "clamps": clamp_events,
        "snapshot": str(snapshot) if snapshot else None,
        "digest": digest,
        "sent": sent,
    }


def _quick_settled_count() -> int:
    """Cheap settled-row counter used by the 24h / 50-wager scheduler."""
    total = 0
    for name, sql in (
        (
            "btc_edge.db",
            "select count(*) from btc_15m_window_evaluations where outcome in (0, 1)",
        ),
        (
            "btc_15m_brain.db",
            "select count(*) from window_outcomes where kalshi_outcome in ('up', 'down')",
        ),
    ):
        rows = _rows(name, sql)
        if rows:
            total += _as_int(next(iter(rows[0].values()), 0))
    return total


def _eastern_now() -> datetime:
    """Current time in US/Eastern (fixed EST-5 fallback when tzdata is absent)."""
    moment = datetime.now(UTC)
    if _EASTERN is not None:
        return moment.astimezone(_EASTERN)
    return moment - timedelta(hours=5)


async def auto_tuner_loop(*, run_hour_est: int = 3, poll_seconds: float = 300.0) -> None:
    """Run the tuner ONCE per calendar day at ``run_hour_est`` US/Eastern.

    The daily run lands at 3am EST by default — inside the 2-4am quiet window when
    live wagering is inactive. The old "every N settlements" trigger is removed so
    the tuner never fires more than once a day, and the digest goes to the Admin
    DM only (the whale-group floor carries calls alone). Every failure is
    contained: a bad run logs and waits for the next day.
    """
    last_day: str | None = None
    logger.info(
        "auto-tuner: daily loop armed (%02d:00 US/Eastern; admin-DM digest only)",
        run_hour_est,
    )
    while True:
        try:
            await asyncio.sleep(poll_seconds)
            now_dt = _eastern_now()
            day_key = now_dt.strftime("%Y-%m-%d")
            # Fire only during the run hour (3am EST) and at most once per day. A
            # restart at, say, 2pm must NOT trigger an immediate re-run — it waits
            # for the next 3am slot so a re-fit never competes with live wagering.
            if now_dt.hour != run_hour_est or day_key == last_day:
                continue
            result = await run_pipeline(apply=True, note="scheduled:daily")
            last_day = day_key
            logger.info(
                "auto-tuner: daily run -> %s, %d change(s)",
                result.get("status"),
                len(result.get("changes") or []),
            )
        except asyncio.CancelledError:
            raise
        except Exception as exc:  # noqa: BLE001 - the loop must outlive any bad run
            logger.warning("auto-tuner: loop iteration failed: %s", exc)
            await asyncio.sleep(60.0)


__all__ = [
    "ADMIN_CHAT_ID",
    "Bucket",
    "CONFIG_PATH",
    "DATA_DIR",
    "DEEPSEEK_BASE_URL",
    "DEEPSEEK_MODEL",
    "ENTRY_TIERS",
    "FROZEN_PRICE_FLOOR",
    "MAX_SHIFT_PCT",
    "MIN_ROWS_FOR_TIGHTENING",
    "OPENROUTER_BASE_URL",
    "OPENROUTER_MODEL",
    "PARAM_ALIASES",
    "PARAM_BOUNDS",
    "SNAPSHOT_DIR",
    "TIME_BUCKETS",
    "TUNED_PARAMS_PATH",
    "Telemetry",
    "TuningProposal",
    "WHALE_GROUP_CHAT_ID",
    "apply_to_config_yaml",
    "auto_tuner_loop",
    "build_optimizer_prompt",
    "clamp_params",
    "collect_telemetry",
    "deterministic_proposal",
    "fee_adjusted_ev",
    "fee_cents_per_contract",
    "format_digest",
    "list_snapshots",
    "optimize",
    "reload_runtime_config",
    "rollback",
    "run_pipeline",
    "send_digest",
    "snapshot_current",
    "write_tuned_params",
]













