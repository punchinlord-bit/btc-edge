"""Winner-Only Model Calibration ? statistically-winning regimes only.

Segments the shadow/settled trade ledger by ``asset x entry_price_bucket x
time_remaining_bucket`` and computes fee-aware Net EV (per dollar risked), win
rate, profit factor, and average win/loss ratio per bucket. Buckets with enough
samples AND positive expectancy (profit factor >= 1.15) are ACTIVE; buckets with
enough samples but non-positive expectancy are QUARANTINED (blocked from live,
still shadow-logged); under-sampled buckets stay SHADOW_ONLY so 1-2 lucky hits
can never overfit the model.

Persistence: a SQLite ``winner_whitelist`` table (in ``data/btc_15m_brain.db``)
plus a JSON dump. The pre-trade gate reads this table via
``WinnerWhitelistGate.is_allowed(...)`` behind the ``SHARK_WINNER_ONLY_GATE``
env toggle (default OFF).

Pure offline ? zero API calls, zero LLM latency.
"""

from __future__ import annotations

import json
import math
import os
import sqlite3
import sys
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any

DEFAULT_BRAIN_DB = "data/btc_15m_brain.db"
DEFAULT_LEDGER = "data/brain_state.json"
DEFAULT_OUT_JSON = "data/winner_whitelist.json"

# Segmentation boundaries.
PRICE_BUCKETS: list[tuple[float, float, str]] = [
    (0.05, 0.15, "0.05-0.15"),
    (0.15, 0.30, "0.15-0.30"),
    (0.30, 0.55, "0.30-0.55"),
    (0.55, 0.80, "0.55-0.80"),
    (0.80, 0.95, "0.80-0.95"),
]
TIME_BUCKETS: list[tuple[float, float, str]] = [
    (600.0, math.inf, ">10m"),
    (300.0, 600.0, "5-10m"),
    (120.0, 300.0, "2-5m"),
    (0.0, 120.0, "<2m"),
]

MIN_SAMPLES = 25
MIN_PROFIT_FACTOR = 1.15

ASSET_BY_VENUE = {
    "kalshi": "BTC",
    "kalshi_eth": "ETH",
    "kalshi_sol": "SOL",
    "polymarket": "PM",
}


# --- env helpers --------------------------------------------------------------
def _env_bool(name: str, default: bool) -> bool:
    raw = os.getenv(name)
    if raw is None or raw.strip() == "":
        return default
    return raw.strip().lower() in {"true", "1", "yes", "on"}


def asset_from_venue(venue: str) -> str:
    return ASSET_BY_VENUE.get(str(venue).lower(), str(venue).upper())


def price_bucket(entry_price: float) -> str | None:
    for lo, hi, label in PRICE_BUCKETS:
        if lo <= entry_price < hi:
            return label
    return None


def time_bucket(time_remaining: float) -> str:
    for lo, hi, label in TIME_BUCKETS:
        if lo <= time_remaining < hi:
            return label
    return "<2m"


def _iso_to_epoch(iso: str) -> float:
    try:
        import datetime

        dt = datetime.datetime.strptime(iso, "%Y-%m-%dT%H:%M:%SZ")
        return dt.replace(tzinfo=datetime.timezone.utc).timestamp()
    except (ValueError, TypeError):
        return 0.0


def market_time_remaining(market_id: str, timestamp_iso: str) -> float | None:
    """Derive seconds-remaining from ``{venue}-{tf}-{window_ts}`` + decision time."""
    parts = str(market_id).split("-")
    if len(parts) < 3:
        return None
    try:
        tf = int(parts[-2])
        window_ts = int(parts[-1])
    except ValueError:
        return None
    decision_epoch = _iso_to_epoch(timestamp_iso)
    if decision_epoch <= 0:
        return None
    return float(window_ts + tf - decision_epoch)


def net_pnl_for(trade: dict[str, Any]) -> float | None:
    """Fee-aware net PnL per contract for one settled trade."""
    if trade.get("status") != "SETTLED":
        return None
    try:
        entry = float(trade.get("entry_price"))
    except (TypeError, ValueError):
        return None
    if not (0.0 < entry < 1.0):
        return None
    won = bool(trade.get("won"))
    try:
        from btc_edge.ml.shadow_brain_store import net_pnl_per_contract

        return float(net_pnl_per_contract(won, entry))
    except Exception:
        from btc_edge.backtest.fee_models import kalshi_taker_fee_per_contract

        payout = 1.0 if won else 0.0
        return payout - entry - kalshi_taker_fee_per_contract(entry)


@dataclass
class BucketStats:
    asset: str
    price: str
    time: str
    n: int = 0
    wins: int = 0
    net_ev: float = 0.0
    win_rate: float = 0.0
    profit_factor: float = 0.0
    avg_win: float = 0.0
    avg_loss: float = 0.0
    avg_win_loss_ratio: float = 0.0
    status: str = "SHADOW_ONLY"


def analyze_ledger(ledger: list[dict[str, Any]]) -> list[BucketStats]:
    """Segment the settled ledger into asset x price x time buckets + EV stats."""
    acc: dict[tuple[str, str, str], dict[str, Any]] = {}
    for t in ledger:
        if t.get("status") != "SETTLED":
            continue
        try:
            entry = float(t.get("entry_price"))
        except (TypeError, ValueError):
            continue
        if not (0.05 <= entry < 0.95):
            continue
        pb = price_bucket(entry)
        if pb is None:
            continue
        asset = asset_from_venue(t.get("venue") or "unknown")
        trem = market_time_remaining(t.get("market_id") or "", t.get("timestamp") or "")
        tb = time_bucket(trem) if trem is not None else "unknown"
        net = net_pnl_for(t)
        if net is None:
            continue
        won = bool(t.get("won"))
        key = (asset, pb, tb)
        a = acc.setdefault(key, {
            "n": 0, "wins": 0, "net_sum": 0.0, "net_per_dollar_sum": 0.0,
            "gross_win": 0.0, "gross_loss": 0.0, "win_sum": 0.0, "loss_sum": 0.0,
            "win_n": 0, "loss_n": 0,
        })
        a["n"] += 1
        a["net_sum"] += net
        a["net_per_dollar_sum"] += net / entry
        if won:
            a["wins"] += 1
            a["gross_win"] += net
            a["win_sum"] += net
            a["win_n"] += 1
        else:
            a["gross_loss"] += abs(net)
            a["loss_sum"] += net
            a["loss_n"] += 1

    out: list[BucketStats] = []
    for (asset, pb, tb), a in acc.items():
        n = a["n"]
        net_ev = a["net_per_dollar_sum"] / n
        win_rate = a["wins"] / n
        pf = (a["gross_win"] / a["gross_loss"]) if a["gross_loss"] > 0 else math.inf
        avg_win = (a["win_sum"] / a["win_n"]) if a["win_n"] else 0.0
        avg_loss = (a["loss_sum"] / a["loss_n"]) if a["loss_n"] else 0.0
        ratio = (avg_win / abs(avg_loss)) if avg_loss else math.inf
        out.append(BucketStats(
            asset=asset, price=pb, time=tb, n=n, wins=a["wins"],
            net_ev=round(net_ev, 4), win_rate=round(win_rate, 4),
            profit_factor=round(pf, 4) if pf != math.inf else 9999.0,
            avg_win=round(avg_win, 4), avg_loss=round(avg_loss, 4),
            avg_win_loss_ratio=round(ratio, 4) if ratio != math.inf else 9999.0,
            status=classify_bucket(n, net_ev, pf),
        ))
    out.sort(key=lambda b: (b.asset, b.price, b.time))
    return out


def classify_bucket(n: int, net_ev: float, profit_factor: float) -> str:
    """ACTIVE / QUARANTINED / SHADOW_ONLY per the winner-only policy."""
    if n < MIN_SAMPLES:
        return "SHADOW_ONLY"
    if net_ev > 0 and profit_factor >= MIN_PROFIT_FACTOR:
        return "ACTIVE"
    return "QUARANTINED"


_SCHEMA = (
    "PRAGMA journal_mode=WAL;",
    "PRAGMA busy_timeout=5000;",
    """
    CREATE TABLE IF NOT EXISTS winner_whitelist (
        asset TEXT NOT NULL,
        price_bucket TEXT NOT NULL,
        time_bucket TEXT NOT NULL,
        n INTEGER NOT NULL,
        wins INTEGER NOT NULL,
        net_ev REAL NOT NULL,
        win_rate REAL NOT NULL,
        profit_factor REAL NOT NULL,
        avg_win REAL NOT NULL,
        avg_loss REAL NOT NULL,
        avg_win_loss_ratio REAL NOT NULL,
        status TEXT NOT NULL,
        updated_at REAL NOT NULL,
        PRIMARY KEY (asset, price_bucket, time_bucket)
    );
    """,
)


class WinnerWhitelistStore:
    """WAL-mode writer for the ``winner_whitelist`` table (idempotent upserts)."""

    def __init__(self, path: str | Path = DEFAULT_BRAIN_DB) -> None:
        self._path = Path(path)
        self._path.parent.mkdir(parents=True, exist_ok=True)
        self._conn = sqlite3.connect(str(self._path), timeout=5.0)
        for stmt in _SCHEMA:
            self._conn.execute(stmt)
        self._conn.commit()

    def upsert_many(self, rows: list[BucketStats]) -> None:
        now = time.time()
        with self._conn:
            for b in rows:
                self._conn.execute(
                    """
                    INSERT INTO winner_whitelist
                        (asset, price_bucket, time_bucket, n, wins, net_ev, win_rate,
                         profit_factor, avg_win, avg_loss, avg_win_loss_ratio, status, updated_at)
                    VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)
                    ON CONFLICT(asset, price_bucket, time_bucket) DO UPDATE SET
                        n=excluded.n, wins=excluded.wins, net_ev=excluded.net_ev,
                        win_rate=excluded.win_rate, profit_factor=excluded.profit_factor,
                        avg_win=excluded.avg_win, avg_loss=excluded.avg_loss,
                        avg_win_loss_ratio=excluded.avg_win_loss_ratio,
                        status=excluded.status, updated_at=excluded.updated_at
                    """,
                    (b.asset, b.price, b.time, b.n, b.wins, b.net_ev, b.win_rate,
                     b.profit_factor, b.avg_win, b.avg_loss, b.avg_win_loss_ratio,
                     b.status, now),
                )

    def lookup(self, asset: str, price: str, time_label: str) -> str | None:
        row = self._conn.execute(
            "SELECT status FROM winner_whitelist WHERE asset=? AND price_bucket=? AND time_bucket=?",
            (asset, price, time_label),
        ).fetchone()
        return row[0] if row else None

    def close(self) -> None:
        self._conn.close()


class WinnerWhitelistGate:
    """Pre-trade gate: block only explicitly-QUARANTINED buckets (fail-open)."""

    def __init__(self, path: str | Path = DEFAULT_BRAIN_DB, enabled: bool | None = None) -> None:
        self._path = str(path)
        self.enabled = _env_bool("SHARK_WINNER_ONLY_GATE", False) if enabled is None else enabled

    def is_allowed(self, asset: str, entry_price: float, time_remaining: float | None = None) -> bool:
        """True = allowed to trade; False = QUARANTINED (blocked)."""
        if not self.enabled:
            return True
        pb = price_bucket(entry_price)
        if pb is None:
            return True
        tb = time_bucket(time_remaining) if time_remaining is not None else None
        try:
            conn = sqlite3.connect(self._path, timeout=3.0)
            try:
                if tb is not None:
                    row = conn.execute(
                        "SELECT status FROM winner_whitelist WHERE asset=? AND price_bucket=? AND time_bucket=?",
                        (asset, pb, tb),
                    ).fetchone()
                    if row:
                        return row[0] != "QUARANTINED"
                # Fall back to the asset x price aggregate (any time bucket).
                row = conn.execute(
                    "SELECT MIN(status) FROM winner_whitelist WHERE asset=? AND price_bucket=? AND status='QUARANTINED'",
                    (asset, pb),
                ).fetchone()
                return row is None or row[0] is None
            finally:
                conn.close()
        except Exception:
            return True  # fail-open on any persistence error


def winner_only_blocked(venue: str, entry_price: float) -> bool:
    """Convenience hook for the pre-trade gate (blocked = True)."""
    if not _env_bool("SHARK_WINNER_ONLY_GATE", False):
        return False
    return not WinnerWhitelistGate().is_allowed(asset_from_venue(venue), entry_price)


def verify_math() -> dict[str, bool]:
    """Five deterministic offline math sanity checks (no API, no LLM)."""
    import random

    from btc_edge.execution.cashout_engine import (
        CashoutConfig,
        evaluate_cashout,
        free_roll_sell_contracts,
    )
    from btc_edge.strategies.longshot_flip import LongshotFlipConfig, LongshotFlipEngine

    results: dict[str, bool] = {}

    # (a) longshot flip fair-value edge trigger: spot at strike, rising, cheap ask.
    random.seed(42)
    ticks = [(float(t), 100.0 + 0.02 * t + random.uniform(-0.5, 0.5)) for t in range(0, 46)]
    eng = LongshotFlipEngine(LongshotFlipConfig(mode="shadow"))
    dec = eng.evaluate(
        spot=100.5, strike=100.0, t_rem_seconds=300.0,
        yes_ask=0.10, yes_bid=0.09, ask_size=1000.0,
        recent_ticks=ticks, bankroll=1000.0,
    )
    results["a_flip_edge_trigger"] = dec is not None and dec.approved and dec.edge >= 0.12

    # (b) bad-spread rejection: 9c spread exceeds the 8c cap.
    dec2 = eng.evaluate(
        spot=100.5, strike=100.0, t_rem_seconds=300.0,
        yes_ask=0.10, yes_bid=0.01, ask_size=100.0,
        recent_ticks=ticks, bankroll=1000.0,
    )
    results["b_bad_spread_reject"] = dec2 is None

    # (c) 2.2x free-roll partial exit: 10 contracts @ 0.20, bid 0.50 -> sell ~50%.
    sell_n = free_roll_sell_contracts(10, 0.20, 0.02, 0.50, 0.5)
    results["c_free_roll_partial"] = 5 <= sell_n < 10

    # (d) 86c hard-TP flatten.
    d = evaluate_cashout(
        entry_price=0.20, entry_fee=0.02, contracts=5,
        best_bid=0.87, best_ask=0.88, time_remaining=200.0,
    )
    results["d_hard_tp_flatten"] = d.action == "hard_tp" and d.sell_contracts == 5

    # (e) 2-tick anti-ghost-stop: first below-threshold tick arms, second fires.
    d1 = evaluate_cashout(
        entry_price=0.20, entry_fee=0.02, contracts=5,
        best_bid=0.30, best_ask=0.31, time_remaining=300.0,
        high_water_bid=0.60, free_rolled=True, below_stop_ticks=0,
        config=CashoutConfig(),
    )
    d2 = evaluate_cashout(
        entry_price=0.20, entry_fee=0.02, contracts=5,
        best_bid=0.30, best_ask=0.31, time_remaining=300.0,
        high_water_bid=0.60, free_rolled=True, below_stop_ticks=d1.below_stop_ticks,
        config=CashoutConfig(),
    )
    results["e_antighost_2tick"] = d1.action == "none" and d2.action == "trailing_stop"

    return results


def run_analysis() -> list[BucketStats]:
    """Read the shadow ledger, segment, persist the whitelist, and return the rows."""
    ledger_path = Path(DEFAULT_LEDGER)
    rows: list[BucketStats] = []
    if not ledger_path.exists():
        return rows
    with open(ledger_path, encoding="utf-8") as fh:
        state = json.load(fh)
    rows = analyze_ledger(state.get("ledger", []))
    store = WinnerWhitelistStore()
    try:
        store.upsert_many(rows)
    finally:
        store.close()
    with open(DEFAULT_OUT_JSON, "w", encoding="utf-8") as fh:
        json.dump([b.__dict__ for b in rows], fh, indent=2)
    return rows


def main(argv: list[str] | None = None) -> int:
    args = sys.argv[1:] if argv is None else argv
    if "--verify-math" in args:
        results = verify_math()
        print("=== deterministic math sanity checks ===")
        ok = True
        for k, v in results.items():
            print(f"  [{'PASS' if v else 'FAIL'}] {k}")
            ok = ok and v
        return 0 if ok else 1

    rows = run_analysis()
    print("=== winner-only whitelist (segmented EV) ===")
    print(f"{'ASSET':<6} {'PRICE':<10} {'TIME':<7} {'N':>5} {'WIN%':>7} {'NET_EV':>9} {'PF':>7} {'STATUS':<12}")
    for b in rows:
        print(f"{b.asset:<6} {b.price:<10} {b.time:<7} {b.n:>5} {b.win_rate*100:>6.1f}% {b.net_ev:>9.4f} {b.profit_factor:>7.2f} {b.status:<12}")
    print(f"total buckets: {len(rows)}")
    return 0


__all__ = [
    "analyze_ledger",
    "classify_bucket",
    "asset_from_venue",
    "price_bucket",
    "time_bucket",
    "WinnerWhitelistStore",
    "WinnerWhitelistGate",
    "winner_only_blocked",
    "verify_math",
    "run_analysis",
]


if __name__ == "__main__":
    raise SystemExit(main())
