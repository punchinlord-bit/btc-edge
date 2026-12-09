#!/usr/bin/env python
"""Whale Shark out-of-sample, event-driven PAPER replay through the real order engine.

Replays ``data/whale_shark_clean_dataset.db`` (read-only) chronologically through
``WhaleSharkOrderEngine`` -- the same sizing, circuit breakers, idempotency, state
machine, fee math and paper-fill simulator the bot uses. PAPER ONLY: the config is
``paper_mode=True`` with no Kalshi client, so no network order is reachable.

Point-in-time rules (each one removes a leak found in the dataset):

* Only rows stamped AT window open are used (``ts == window_id``). Later in-window
  rows carry a settlement-proximate ``market_mid`` (97.5% directional agreement with
  the outcome) and would leak the answer.
* One venue (Kalshi) per window; the table holds every window once per venue.
* The edge's win probability is estimated WALK-FORWARD: only whale windows whose
  settlement time (``window_id + 900``) is <= the decision time are used.
* ``outcome`` is read only at settlement, never at decision time.

Known limits (printed in the report): the dataset's open-time ``market_mid`` is a
constant 0.50 placeholder, so entry price is an ASSUMPTION (50c + 1c taker
slippage); there is no strike data, so the strike-anchor breaker is bypassed with a
synthetic LOCKED anchor; feeds are assumed fresh.

Usage:
  python scripts/whale_shark_replay.py
  python scripts/whale_shark_replay.py --train-frac 0.6 --json data/whale_shark_replay.json
"""

from __future__ import annotations

import argparse
import asyncio
import contextlib
import json
import sys
import tempfile
from collections import Counter
from pathlib import Path
from typing import Any

REPO = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO / "src"))

with contextlib.suppress(Exception):  # cp1252 consoles must not crash the report
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")  # type: ignore[union-attr]

from btc_edge.features.strike_anchor import (  # noqa: E402
    AnchorSource,
    ResolutionMode,
    StrikeAnchor,
)
from btc_edge.lanes.whale_shark.audit_jsonl import AuditLog  # noqa: E402
from btc_edge.lanes.whale_shark.circuit_breakers import WhaleSharkCircuitBreakers  # noqa: E402
from btc_edge.lanes.whale_shark.config import WhaleSharkConfig  # noqa: E402
from btc_edge.lanes.whale_shark.execution_adapter import WhaleSharkExecutionAdapter  # noqa: E402
from btc_edge.lanes.whale_shark.guards import WhaleSharkGuards  # noqa: E402
from btc_edge.lanes.whale_shark.idempotency import IdempotencyStore  # noqa: E402
from btc_edge.lanes.whale_shark.ledger import WhaleSharkLedger  # noqa: E402
from btc_edge.lanes.whale_shark.order_engine import WhaleSharkOrderEngine  # noqa: E402
from btc_edge.lanes.whale_shark.reconciliation import reconcile  # noqa: E402
from btc_edge.lanes.whale_shark.research.dataset import load_clean_rows  # noqa: E402
from btc_edge.lanes.whale_shark.research.edges import LateWindowConfluenceEdge  # noqa: E402
from btc_edge.lanes.whale_shark.research.edges.base import normalize_side  # noqa: E402
from btc_edge.lanes.whale_shark.state_machine import PositionStateStore  # noqa: E402

WINDOW_SEC = 900
ASSUMED_ENTRY_MID = 0.50


class _Fresh:
    """Replay clock drives time; live feeds are not part of an offline replay."""

    def feeds_fresh(self, now: float | None = None) -> bool:
        return True


def load_entry_rows(asset: str = "BTC", venue: str = "kalshi") -> list[dict[str, Any]]:
    """Open-time, single-venue, de-duplicated rows in chronological order."""
    seen: set[int] = set()
    out: list[dict[str, Any]] = []
    for r in load_clean_rows():
        if str(r["asset"]).upper() != asset or str(r["venue"]) != venue:
            continue
        if abs(float(r["ts"]) - float(r["window_id"])) > 1e-6:
            continue
        wid = int(r["window_id"])
        if wid in seen:
            continue
        seen.add(wid)
        out.append(r)
    out.sort(key=lambda r: float(r["ts"]))
    return out


class WalkForwardEstimator:
    """Whale-side accuracy using ONLY windows already settled at decision time."""

    def __init__(self, prior_n: int = 20) -> None:
        self.prior_n = int(prior_n)
        self._pending: list[tuple[float, bool]] = []
        self.n = 0
        self.wins = 0

    def add_pending(self, settle_ts: float, correct: bool) -> None:
        self._pending.append((settle_ts, correct))

    def observe(self, now: float) -> None:
        keep: list[tuple[float, bool]] = []
        for settle_ts, correct in self._pending:
            if settle_ts <= now:
                self.n += 1
                self.wins += int(correct)
            else:
                keep.append((settle_ts, correct))
        self._pending = keep

    def p_hat(self) -> float:
        """Beta(prior_n/2, prior_n/2)-shrunk accuracy (centred on 0.5)."""
        return (self.wins + self.prior_n / 2) / (self.n + self.prior_n)


def _anchor(wid: int) -> StrikeAnchor:
    """Synthetic LOCKED anchor: the dataset has no strike (documented limit)."""
    return StrikeAnchor(
        window_id=f"KXBTC15M:{wid}", t0=float(wid), anchor_price=1.0, anchor_ts=float(wid),
        source=AnchorSource.EXACT_TICK, resolution_mode=ResolutionMode.LOCKED,
        resolved_at=float(wid), is_locked=True,
    )


def _max_drawdown(pnls: list[int]) -> int:
    peak = cur = worst = 0
    for p in pnls:
        cur += p
        peak = max(peak, cur)
        worst = max(worst, peak - cur)
    return worst


def _whale_correct(r: dict[str, Any]) -> bool | None:
    """Was the whale right? ``None`` when the row carries no whale signal."""
    side = normalize_side(r.get("whale_side"))
    if not r.get("whale_n") or side is None:
        return None
    return (side == "yes") == (int(r["outcome"]) == 1)


def build_engine(tmp: Path, cfg: WhaleSharkConfig):
    ledger = WhaleSharkLedger(tmp / "ledger.db")
    idem = IdempotencyStore(tmp / "idem.db")
    state = PositionStateStore(tmp / "state.db")
    audit = AuditLog(tmp / "audit.jsonl", fsync=False)
    guards = WhaleSharkGuards(cfg)
    breakers = WhaleSharkCircuitBreakers(cfg, guards, state_store=state)
    adapter = WhaleSharkExecutionAdapter(cfg, ledger=ledger)  # no kalshi client: paper only
    engine = WhaleSharkOrderEngine(
        cfg, adapter=adapter, guards=guards, edge=LateWindowConfluenceEdge(), breakers=breakers,
        idempotency=idem, state_store=state, audit=audit, live_feeds=_Fresh(),
    )
    return engine, ledger, state, audit, idem


async def replay(
    rows: list[dict[str, Any]], *, train_frac: float, start_balance: float,
    fixed_gross_cents: float | None,
) -> dict[str, Any]:
    from btc_edge.execution.execution_guards import exact_taker_fee_cents

    cfg = WhaleSharkConfig(paper_mode=True, wallet_risk_pct=2.0, max_open_exposure_pct=10.0)
    if cfg.live_execution_allowed:
        raise RuntimeError("replay must be paper-only")
    split = int(len(rows) * train_frac)
    train, test = rows[:split], rows[split:]
    if not test:
        raise SystemExit("no test rows; lower --train-frac")
    est = WalkForwardEstimator()
    for r in train:
        ok = _whale_correct(r)
        if ok is not None:
            est.add_pending(float(r["window_id"]) + WINDOW_SEC, ok)
    test_start = float(test[0]["ts"])
    est.observe(test_start)
    warm_n, warm_wins = est.n, est.wins
    outcomes = {int(r["window_id"]): int(r["outcome"]) for r in test}

    with tempfile.TemporaryDirectory(prefix="ws_replay_") as td:
        engine, ledger, state, audit, idem = build_engine(Path(td), cfg)
        wallet = float(start_balance)
        open_trades: dict[int, dict[str, Any]] = {}
        done: list[dict[str, Any]] = []
        blocked: Counter[str] = Counter()

        def settle_due(now: float) -> None:
            nonlocal wallet
            for wid in sorted(w for w in open_trades if w + WINDOW_SEC <= now):
                trade = open_trades.pop(wid)
                side = "yes" if outcomes[wid] == 1 else "no"
                closed = engine.settle_window(wid, side, ticker=f"KXBTC15M-{wid}",
                                              now=wid + WINDOW_SEC)
                for c in closed:
                    trade["pnl_cents"], trade["won"] = c["pnl_cents"], c["won"]
                    if c["won"]:
                        wallet += trade["qty"]  # $1 per winning contract
                done.append(trade)

        for r in test:
            now = float(r["ts"])
            settle_due(now)
            est.observe(now)
            row = {k: v for k, v in r.items() if k != "outcome"}
            row["outcome"] = 0  # the answer is never visible at decision time
            gross = (fixed_gross_cents if fixed_gross_cents is not None
                     else (est.p_hat() - ASSUMED_ENTRY_MID) * 100.0)
            res = await engine.handle_window(
                row, wallet_balance=wallet, gross_edge_cents=gross,
                anchor=_anchor(int(r["window_id"])), now=now,
            )
            if res["action"] == "submitted":
                qty, px = int(res["filled_contracts"]), int(res["fill_price_cents"])
                fee = int(res["result"].get("fee_cents") or 0)
                wallet -= (qty * px + fee) / 100.0
                open_trades[int(r["window_id"])] = {
                    "window_id": int(r["window_id"]), "qty": qty, "price": px,
                    "fee_cents": fee, "pnl_cents": None, "won": None, "gross_cents": round(gross, 2),
                }
            elif res["action"] != "abstain":
                blocked[f"{res['action']}:{res.get('reason', '')}"] += 1
            ok = _whale_correct(r)
            if ok is not None:  # learn each whale window once, only after it settles
                est.add_pending(float(r["window_id"]) + WINDOW_SEC, ok)
        settle_due(float("inf"))

        rec = reconcile(ledger=ledger, state_store=state, start_balance_usd=start_balance,
                        current_balance_usd=wallet)
        pnls = [int(t["pnl_cents"]) for t in done]
        wins = sum(1 for t in done if t["won"])
        whale_test = [r for r in test if _whale_correct(r) is not None]
        base = [(100 if _whale_correct(r) else 0) - 51 - exact_taker_fee_cents(1, 0.51)
                for r in whale_test]
        report = {
            "rows_total": len(rows), "train_windows": len(train), "test_windows": len(test),
            "test_days": round((float(test[-1]["ts"]) - test_start) / 86400, 2),
            "warmup_whale_samples": warm_n, "warmup_whale_wins": warm_wins,
            "whale_signal_windows_in_test": len(whale_test),
            "trades": len(done), "wins": wins,
            "win_rate": round(wins / len(done), 4) if done else None,
            "net_pnl_cents": sum(pnls),
            "net_expectancy_cents_per_trade": round(sum(pnls) / len(pnls), 2) if pnls else None,
            "max_drawdown_cents": _max_drawdown(pnls),
            "blocked_risk_events": dict(blocked),
            "engine_counters": dict(engine.counters),
            "baseline_always_trade_whale_1c_net_ev_cents": (
                round(sum(base) / len(base), 2) if base else None),
            "baseline_n": len(base),
            "final_wallet_usd": round(wallet, 2), "start_wallet_usd": start_balance,
            "reconciliation": rec.to_dict(),
            "audit_receipts": len(audit.read_all()),
        }
        for store in (ledger, idem, state):
            store.close()
    return report


def _print(rep: dict[str, Any]) -> None:
    rec = rep["reconciliation"]
    print("=" * 66)
    print("WHALE SHARK OUT-OF-SAMPLE PAPER REPLAY (chronological split, PAPER ONLY)")
    print("=" * 66)
    print(f"entry rows (BTC/kalshi, open-time, de-duplicated): {rep['rows_total']}")
    print(f"train windows: {rep['train_windows']}   test windows: {rep['test_windows']} "
          f"({rep['test_days']} days)")
    print(f"walk-forward warm-up whale samples: {rep['warmup_whale_samples']} "
          f"(wins {rep['warmup_whale_wins']})")
    print(f"whale-signal windows in test: {rep['whale_signal_windows_in_test']}")
    print("-" * 66)
    print(f"trades: {rep['trades']}   wins: {rep['wins']}   win rate: {rep['win_rate']}")
    print(f"net PnL after fees+slippage: {rep['net_pnl_cents']}c "
          f"({rep['net_pnl_cents'] / 100:.2f} USD)")
    print(f"net expectancy / trade: {rep['net_expectancy_cents_per_trade']}c   "
          f"max drawdown: {rep['max_drawdown_cents']}c")
    print(f"blocked risk events: {rep['blocked_risk_events']}")
    print(f"engine counters: {rep['engine_counters']}")
    print(f"baseline (always trade whale, 1 contract, fee+1c slip) EV: "
          f"{rep['baseline_always_trade_whale_1c_net_ev_cents']}c over n={rep['baseline_n']}")
    print(f"wallet {rep['start_wallet_usd']} -> {rep['final_wallet_usd']}")
    print(f"reconciliation ok={rec['ok']} problems={rec['problems']} "
          f"wallet_delta={rec['wallet_delta_cents']}c "
          f"ledger_vs_state={rec['ledger_vs_state_delta_cents']}c")
    print(f"audit receipts written: {rep['audit_receipts']}")
    print("-" * 66)
    exp = rep["net_expectancy_cents_per_trade"]
    n = rep["trades"]
    if exp is None or n == 0:
        verdict = "NO TRADES - nothing to conclude"
    elif n < 30:
        verdict = f"INCONCLUSIVE - only {n} OOS trades (need >=30 for any claim); expectancy {exp}c"
    elif exp <= 0:
        verdict = f"NEGATIVE expectancy {exp}c after fees - do NOT go live"
    else:
        verdict = f"POSITIVE expectancy {exp}c on {n} trades - still paper-only until forward-validated"
    print("VERDICT:", verdict)
    print("LIMITS: open-time market_mid is a constant 0.50 placeholder (entry price is assumed);")
    print("        no strike/time axis (anchor breaker uses a synthetic LOCKED anchor);")
    print("        feeds assumed fresh; fills use the 1c-slippage paper simulator, no queue/depth.")


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--train-frac", type=float, default=0.6)
    ap.add_argument("--start-balance", type=float, default=1000.0)
    ap.add_argument("--gross-cents", type=float, default=None,
                    help="override the walk-forward gross edge (cents/contract)")
    ap.add_argument("--json", type=str, default=None)
    args = ap.parse_args()
    rows = load_entry_rows()
    rep = asyncio.run(replay(rows, train_frac=args.train_frac, start_balance=args.start_balance,
                             fixed_gross_cents=args.gross_cents))
    _print(rep)
    if args.json:
        Path(args.json).parent.mkdir(parents=True, exist_ok=True)
        Path(args.json).write_text(json.dumps(rep, indent=2, default=str), encoding="utf-8")
    return 0 if rep["reconciliation"]["ok"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
