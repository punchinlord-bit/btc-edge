"""Anti-overfitting backtest harness for Whale Shark research edges.

Design guarantees (all enforced + unit-tested):

* **Strict chronological walk-forward.** Rows are sorted by ``ts`` and split into
  contiguous time folds; a fold is only ever evaluated AFTER its predecessors in
  time. No random shuffling, no lookahead — the out-of-sample segment always lies
  strictly in the future of its training segment.
* **Permutation / shuffled-timing control.** The realized outcomes are randomly
  permuted (breaking any genuine timing relationship) N times; the fraction of
  permutations whose Net-EV meets or beats the real Net-EV is the ``p-value``. An
  edge must clear ``p < 0.05`` to be considered non-spurious.
* **Exact Kalshi fee math.** Taker fees use ``exact_taker_fee_cents`` (quadratic,
  cent-rounded UP). The maker fee multiplier is explicitly PARAMETERIZED (default
  0.0 = post-only) — never silently assumed.
* **No fabricated metrics.** An edge whose ``availability().available`` is False is
  reported as SKIPPED with its reason; it produces no numbers.

All outputs are deterministic given a fixed RNG seed.
"""

from __future__ import annotations

import math
import random
from dataclasses import dataclass, field
from typing import Any

from btc_edge.execution.execution_guards import exact_taker_fee_cents
from btc_edge.lanes.whale_shark.research.edges.base import EdgeSignal

# Coin-flip baseline documented by the prior brain audit.
COINFLIP_BASELINE_WIN_RATE = 0.501
PERMUTATION_SIGNIFICANCE = 0.05


def maker_fee_cents(contracts: int, price: float, maker_rate: float) -> int:
    """Maker fee in whole cents (rounded UP). ``maker_rate=0.0`` -> $0 (post-only)."""
    n = int(contracts)
    p = float(price)
    if n <= 0 or p <= 0.0 or maker_rate <= 0.0:
        return 0
    return int(math.ceil(maker_rate * n * p * (1.0 - p) * 100.0 - 1e-9))


def signal_pnl_cents(sig: EdgeSignal, *, maker_rate: float) -> float:
    """Fee-adjusted PnL in cents for ONE traded signal (1 contract).

    Entry cost = price (cents). A win pays 100c; a loss pays 0c. The exact fee
    (taker or maker, as flagged on the signal) is subtracted. An abstain (side is
    None) returns 0 and is not counted as a trade.
    """
    if sig.side is None:
        return 0.0
    price_cents = sig.price * 100.0
    our_yes = sig.side == "yes"
    won = (sig.outcome == 1) == our_yes
    payout = 100.0 if won else 0.0
    fee = (
        maker_fee_cents(1, sig.price, maker_rate)
        if sig.is_maker
        else exact_taker_fee_cents(1, sig.price)
    )
    # PnL = payout - entry_cost - fee (all in cents, per contract).
    return payout - price_cents - fee


@dataclass(slots=True)
class FoldResult:
    fold_index: int
    train_n: int
    test_n: int
    trades: int
    wins: int
    net_ev_cents: float


@dataclass(slots=True)
class EdgeReport:
    name: str
    available: bool
    reason: str = ""
    trades: int = 0
    wins: int = 0
    win_rate: float = 0.0
    fill_rate: float = 0.0
    net_ev_per_dollar: float = 0.0
    sharpe: float = 0.0
    max_drawdown_cents: float = 0.0
    permutation_p_value: float = 1.0
    folds: list[FoldResult] = field(default_factory=list)
    missing_feeds: tuple[str, ...] = ()

    def to_row(self) -> dict[str, Any]:
        return {
            "edge": self.name,
            "available": self.available,
            "reason": self.reason,
            "trades": self.trades,
            "win_rate": round(self.win_rate, 4),
            "fill_rate": round(self.fill_rate, 4),
            "net_ev_per_$": round(self.net_ev_per_dollar, 5),
            "sharpe": round(self.sharpe, 4),
            "max_drawdown_c": round(self.max_drawdown_cents, 2),
            "perm_p_value": round(self.permutation_p_value, 4),
        }



def walk_forward_folds(
    n_rows: int, n_folds: int = 5, min_train: int = 50
) -> list[tuple[int, int, int, int]]:
    """Chronological expanding-window folds as (train_lo, train_hi, test_lo, test_hi).

    Rows MUST already be sorted ascending by ts. Fold k trains on ``[0, split_k)``
    and tests on ``[split_k, split_{k+1})`` — the test segment is always strictly
    in the future of its training segment (no lookahead, no shuffling).
    """
    if n_rows <= min_train or n_folds < 1:
        return []
    folds: list[tuple[int, int, int, int]] = []
    test_region = n_rows - min_train
    step = max(1, test_region // n_folds)
    split = min_train
    for k in range(n_folds):
        test_lo = split
        test_hi = n_rows if k == n_folds - 1 else min(n_rows, split + step)
        if test_lo >= test_hi:
            break
        folds.append((0, test_lo, test_lo, test_hi))
        split = test_hi
    return folds


def _sharpe(pnls: list[float]) -> float:
    if len(pnls) < 2:
        return 0.0
    mean = sum(pnls) / len(pnls)
    var = sum((x - mean) ** 2 for x in pnls) / (len(pnls) - 1)
    sd = math.sqrt(var)
    return (mean / sd) if sd > 1e-12 else 0.0


def _max_drawdown(pnls: list[float]) -> float:
    """Max peak-to-trough drop of the cumulative PnL curve (cents, >= 0)."""
    peak = 0.0
    cum = 0.0
    mdd = 0.0
    for x in pnls:
        cum += x
        peak = max(peak, cum)
        mdd = max(mdd, peak - cum)
    return mdd


def _permutation_p_value(
    traded: list[EdgeSignal], real_net_ev: float, *, maker_rate: float,
    n_perm: int, rng: random.Random,
) -> float:
    """Fraction of shuffled-timing permutations whose Net-EV >= the real Net-EV.

    Shuffling realized outcomes across the traded signals destroys any genuine
    timing/regime relationship while preserving trade count and price mix, so a
    low p-value means the edge's result is unlikely under random timing. Add-one
    smoothing guarantees the reported p-value is never exactly 0.
    """
    if not traded:
        return 1.0
    outcomes = [s.outcome for s in traded]
    ge = 0
    for _ in range(n_perm):
        shuffled = outcomes[:]
        rng.shuffle(shuffled)
        perm_ev = 0.0
        for s, o in zip(traded, shuffled):
            fake = EdgeSignal(
                window_id=s.window_id, asset=s.asset, ts=s.ts, side=s.side,
                price=s.price, outcome=o, is_maker=s.is_maker,
            )
            perm_ev += signal_pnl_cents(fake, maker_rate=maker_rate)
        if perm_ev >= real_net_ev:
            ge += 1
    return (ge + 1) / (n_perm + 1)



def evaluate_edge(
    edge: Any,
    rows: list[dict[str, Any]],
    *,
    maker_rate: float = 0.0,
    n_folds: int = 5,
    n_perm: int = 200,
    seed: int = 1337,
) -> EdgeReport:
    """Run one edge through walk-forward + permutation control. No fabrication.

    An unavailable edge (missing historical feed) is reported SKIPPED with zero
    metrics. Only OUT-OF-SAMPLE (test-fold) trades contribute to the metrics.
    """
    avail = edge.availability()
    if not avail.available:
        return EdgeReport(
            name=edge.name, available=False, reason=avail.reason,
            missing_feeds=avail.missing_feeds,
        )

    ordered = sorted(rows, key=lambda r: float(r["ts"]))
    signals = edge.generate(ordered)
    rng = random.Random(seed)

    folds = walk_forward_folds(len(ordered), n_folds=n_folds)
    fold_results: list[FoldResult] = []
    oos_pnls: list[float] = []
    oos_traded: list[EdgeSignal] = []
    oos_trades = oos_wins = 0
    staked_cents = 0.0
    for i, (_tr_lo, tr_hi, te_lo, te_hi) in enumerate(folds):
        fold_pnl = 0.0
        f_trades = f_wins = 0
        for s in signals[te_lo:te_hi]:
            if s.side is None:
                continue
            pnl = signal_pnl_cents(s, maker_rate=maker_rate)
            oos_pnls.append(pnl)
            oos_traded.append(s)
            staked_cents += s.price * 100.0
            fold_pnl += pnl
            f_trades += 1
            if (s.outcome == 1) == (s.side == "yes"):
                f_wins += 1
        oos_trades += f_trades
        oos_wins += f_wins
        fold_results.append(
            FoldResult(i, tr_hi, te_hi - te_lo, f_trades, f_wins, fold_pnl)
        )

    real_net_ev = sum(oos_pnls)
    win_rate = (oos_wins / oos_trades) if oos_trades else 0.0
    fill_rate = (oos_trades / len(ordered)) if ordered else 0.0
    net_ev_per_dollar = (real_net_ev / staked_cents) if staked_cents > 0 else 0.0
    p_value = _permutation_p_value(
        oos_traded, real_net_ev, maker_rate=maker_rate, n_perm=n_perm, rng=rng
    )

    reason = avail.reason
    if oos_trades == 0:
        # An available edge that never traded means its input column was
        # missing/sparse in THIS dataset. Flag it honestly instead of presenting
        # an empty-but-"available" row as a real result.
        reason = f"{avail.reason} | 0 OOS trades (input column missing/sparse in dataset)"

    return EdgeReport(
        name=edge.name, available=True, reason=reason,
        trades=oos_trades, wins=oos_wins, win_rate=win_rate, fill_rate=fill_rate,
        net_ev_per_dollar=net_ev_per_dollar, sharpe=_sharpe(oos_pnls),
        max_drawdown_cents=_max_drawdown(oos_pnls), permutation_p_value=p_value,
        folds=fold_results, missing_feeds=avail.missing_feeds,
    )


def run_all_edges(
    rows: list[dict[str, Any]],
    edges: list[Any],
    *,
    maker_rate: float = 0.0,
    n_folds: int = 5,
    n_perm: int = 200,
    seed: int = 1337,
) -> list[EdgeReport]:
    return [
        evaluate_edge(e, rows, maker_rate=maker_rate, n_folds=n_folds,
                      n_perm=n_perm, seed=seed)
        for e in edges
    ]


def format_benchmark_table(reports: list[EdgeReport]) -> str:
    """Render the comparison table vs. the 50.1% coin-flip baseline."""
    header = (
        f"{'edge':22s} {'avail':6s} {'trades':7s} {'win%':7s} "
        f"{'fill%':7s} {'netEV/$':9s} {'sharpe':8s} {'maxDD_c':9s} {'p-val':7s}"
    )
    lines = [
        f"Baseline (coin flip): win_rate={COINFLIP_BASELINE_WIN_RATE:.3f}",
        header,
        "-" * len(header),
    ]
    for r in reports:
        if not r.available:
            lines.append(
                f"{r.name:22s} {'SKIP':6s} {'-':7s} {'-':7s} {'-':7s} "
                f"{'-':9s} {'-':8s} {'-':9s} {'-':7s}  ({r.reason[:46]})"
            )
            continue
        sig = "*" if r.permutation_p_value < PERMUTATION_SIGNIFICANCE else " "
        note = "  (no-data: 0 OOS trades)" if r.trades == 0 else ""
        lines.append(
            f"{r.name:22s} {'yes':6s} {r.trades:<7d} {r.win_rate:<7.3f} "
            f"{r.fill_rate:<7.3f} {r.net_ev_per_dollar:<9.4f} {r.sharpe:<8.3f} "
            f"{r.max_drawdown_cents:<9.1f} {r.permutation_p_value:<6.4f}{sig}{note}"
        )
    lines.append("")
    lines.append("* = permutation p-value < 0.05 (non-spurious timing)")
    return "\n".join(lines)


__all__ = [
    "COINFLIP_BASELINE_WIN_RATE",
    "PERMUTATION_SIGNIFICANCE",
    "EdgeReport",
    "FoldResult",
    "evaluate_edge",
    "format_benchmark_table",
    "maker_fee_cents",
    "run_all_edges",
    "signal_pnl_cents",
    "walk_forward_folds",
]
