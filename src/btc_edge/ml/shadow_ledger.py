"""Shadow (paper-trading) ledger + Brier/Hedge model-weight updater.

Decouples *signal generation* from *execution routing*. When a venue has a $0 (or
below-minimum) balance, the router flips it into SHADOW mode: the exact orderbook
snapshot is recorded, the hypothetical entry is logged, the 15-minute settlement is
scored with the Brier score, sub-agent weights are updated via the exponential
(Hedge) algorithm, and telemetry is dispatched — all without touching the exchange.

Persists to a JSON file (atomic write) so weights survive restarts.
"""

from __future__ import annotations

import json
import logging
import os
import threading
import time
from dataclasses import asdict, dataclass
from typing import Any

logger = logging.getLogger(__name__)

# Max entries retained per strategy in the rolling history (>= the 50-window
# health window, with headroom).
_HISTORY_CAP = 200


@dataclass(slots=True)
class TradeRecord:
    id: str
    market_id: str
    venue: str
    timestamp: str
    mode: str  # LIVE | SHADOW | SHADOW_FILTERED
    approved: bool
    reason: str
    model_prob_yes: float
    agent_signals: dict[str, float]
    side: str
    entry_price: float
    contracts: int
    cost_dollars: float
    net_edge: float
    status: str = "OPEN"
    regime: str = "unknown"  # market regime at decision time (AMPLIFYING / CHOP / ...)
    strategy_id: str = "shark_core"  # which strategy produced this trade (attribution)
    calibrated_prob: float | None = None  # logit-shrunk probability (for Brier scoring)
    book_mid: float | None = None  # (bid + ask) / 2 at entry (for book-baseline Brier)


class ShadowLedger:
    """Atomic JSON persistence for model weights, trade ledger and venue metrics."""

    def __init__(self, storage_path: str = "data/brain_state.json") -> None:
        self.storage_path = storage_path
        # RLock serializes concurrent multi-asset lane loops so parallel
        # record_trade/settle calls can never interleave a read-modify-write.
        self._lock = threading.RLock()
        self.state = self._load()

    def _defaults(self) -> dict[str, Any]:
        return {
            "modelWeights": {
                "momentumAgent": 0.35,
                "orderflowAgent": 0.35,
                "volatilityAgent": 0.30,
            },
            "ledger": [],
            "metrics": {
                "polymarket": {"livePnL": 0.0, "shadowPnL": 0.0, "wins": 0, "losses": 0,
                               "brierSum": 0.0, "count": 0},
                "kalshi": {"livePnL": 0.0, "shadowPnL": 0.0, "wins": 0, "losses": 0,
                           "brierSum": 0.0, "count": 0},
            },
            # Per-strategy attribution: keyed by ``strategy_id``.
            "strategyMetrics": {},
            # Rolling per-strategy history (capped) for the 50-window Brier/drawdown
            # health check. Each entry is ``[brier, book_brier, r]``.
            "strategyHistory": {},
        }

    def _load(self) -> dict[str, Any]:
        state = self._defaults()
        if os.path.exists(self.storage_path):
            try:
                with open(self.storage_path, encoding="utf-8") as fh:
                    loaded = json.load(fh)
                if isinstance(loaded, dict):
                    # Merge: loaded values win, but any top-level key introduced in a
                    # later code version (e.g. ``strategyMetrics``) is backfilled from
                    # defaults so old persisted files never crash on load.
                    for key, default in self._defaults().items():
                        loaded.setdefault(key, default)
                    state = loaded
            except (json.JSONDecodeError, OSError):
                pass
        return state

    def save(self) -> None:
        tmp = f"{self.storage_path}.tmp"
        os.makedirs(os.path.dirname(self.storage_path) or ".", exist_ok=True)
        with self._lock:
            with open(tmp, "w", encoding="utf-8") as fh:
                json.dump(self.state, fh, indent=2)
            os.replace(tmp, self.storage_path)

    def record_trade(self, trade: TradeRecord) -> TradeRecord:
        with self._lock:
            self.state["ledger"].append(asdict(trade))
            self.save()
        return trade

    def get_unsettled(self, market_id: str | None = None) -> list[dict[str, Any]]:
        open_trades = [t for t in self.state["ledger"] if t.get("status") == "OPEN"]
        if market_id is not None:
            open_trades = [t for t in open_trades if t.get("market_id") == market_id]
        return open_trades

    def record_strategy_settlement(
        self, trade: dict[str, Any], outcome_yes: int, won: bool, pnl: float
    ) -> None:
        """Accumulate per-strategy telemetry for one settled trade.

        Tracks wins/losses, net fee-adjusted PnL, rolling Brier of
        ``calibrated_prob`` vs outcome, the book-mid baseline Brier, and the
        cumulative R (pnl / cost). ``trade`` is the settled ledger row.
        """
        sid = trade.get("strategy_id") or "shark_core"
        sm = self.state["strategyMetrics"].setdefault(sid, {
            "wins": 0, "losses": 0, "net_pnl": 0.0, "resolved": 0,
            "brier_sum": 0.0, "book_brier_sum": 0.0, "brier_count": 0,
            "book_brier_count": 0, "r_sum": 0.0,
        })
        sm["resolved"] = int(sm.get("resolved", 0)) + 1
        if won:
            sm["wins"] = int(sm.get("wins", 0)) + 1
        else:
            sm["losses"] = int(sm.get("losses", 0)) + 1
        sm["net_pnl"] = round(float(sm.get("net_pnl", 0.0)) + float(pnl), 2)

        p = trade.get("calibrated_prob")
        if p is None:
            p = trade.get("model_prob_yes", 0.5)
        brier = (float(p) - float(outcome_yes)) ** 2
        sm["brier_sum"] = round(float(sm.get("brier_sum", 0.0)) + brier, 6)
        sm["brier_count"] = int(sm.get("brier_count", 0)) + 1

        book_mid = trade.get("book_mid")
        book_brier = None
        if book_mid is not None:
            book_brier = (float(book_mid) - float(outcome_yes)) ** 2
            sm["book_brier_sum"] = round(float(sm.get("book_brier_sum", 0.0)) + book_brier, 6)
            sm["book_brier_count"] = int(sm.get("book_brier_count", 0)) + 1

        cost = float(trade.get("cost_dollars") or 0.0)
        r = (float(pnl) / cost) if cost > 0 else 0.0
        sm["r_sum"] = round(float(sm.get("r_sum", 0.0)) + r, 6)

        hist = self.state["strategyHistory"].setdefault(sid, [])
        hist.append([round(brier, 6), round(book_brier, 6) if book_brier is not None else None,
                     round(r, 6)])
        if len(hist) > _HISTORY_CAP:
            del hist[: len(hist) - _HISTORY_CAP]

    def check_strategy_health(
        self,
        strategy_id: str,
        *,
        min_resolved_windows: int = 50,
        max_drawdown_r: float = -3.0,
        max_brier_vs_book_delta: float = 0.0,
    ) -> tuple[bool, str]:
        """Return ``(healthy, reason)`` for a strategy's rolling 50-window record.

        A strategy is unhealthy (auto-demote to shadow) when, with at least
        ``min_resolved_windows`` settled windows, either:
        * its average Brier trails the book-mid baseline by more than
          ``max_brier_vs_book_delta`` (it predicts worse than the market), or
        * its cumulative R drawdown falls below ``max_drawdown_r``.
        """
        sm = self.state["strategyMetrics"].get(strategy_id)
        if sm is None:
            return True, "no data"
        resolved = int(sm.get("resolved", 0))
        if resolved < min_resolved_windows:
            return True, f"insufficient windows ({resolved}<{min_resolved_windows})"

        bc = int(sm.get("brier_count", 0))
        bbc = int(sm.get("book_brier_count", 0))
        if bc > 0 and bbc > 0:
            avg_brier = float(sm["brier_sum"]) / bc
            avg_book = float(sm["book_brier_sum"]) / bbc
            delta = avg_brier - avg_book
            if delta > max_brier_vs_book_delta:
                return False, f"brier trails book by {delta:+.4f}"

        r_sum = float(sm.get("r_sum", 0.0))
        if r_sum < max_drawdown_r:
            return False, f"drawdown R {r_sum:.2f} below {max_drawdown_r:.2f}"
        return True, "healthy"



class Brain:
    """Grades LIVE + SHADOW predictions, updates sub-agent weights via Brier/Hedge."""

    def __init__(self, ledger: ShadowLedger, send_telegram=None) -> None:
        self.ledger = ledger
        self.send_telegram = send_telegram or (lambda msg: None)

    def predict(self, agent_signals: dict[str, float]) -> float:
        weights = self.ledger.state["modelWeights"]
        weighted_sum = 0.0
        total_weight = 0.0
        for agent, prob_yes in agent_signals.items():
            w = weights.get(agent, 0.1)
            weighted_sum += prob_yes * w
            total_weight += w
        if total_weight <= 0:
            return 0.5
        return round(weighted_sum / total_weight, 4)

    def record_decision(self, market_id: str, venue: str, agent_signals: dict[str, float],
                        decision, model_prob_yes: float, regime: str = "unknown",
                        strategy_id: str = "shark_core",
                        calibrated_prob: float | None = None,
                        book_mid: float | None = None) -> dict[str, Any]:
        trade = TradeRecord(
            id=f"{venue}-{market_id}-{int(time.time() * 1000)}",
            market_id=market_id,
            venue=venue,
            timestamp=time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
            mode=decision.mode,
            approved=decision.approved,
            reason=decision.reason,
            model_prob_yes=model_prob_yes,
            agent_signals=agent_signals,
            side=decision.side,
            entry_price=decision.entry_price,
            contracts=decision.contracts or 0,
            cost_dollars=decision.cost_dollars or 0.0,
            net_edge=decision.net_edge or 0.0,
            regime=regime,
            strategy_id=strategy_id,
            calibrated_prob=calibrated_prob,
            book_mid=book_mid,
        )
        self.ledger.record_trade(trade)
        return asdict(trade)

    def settle(self, market_id: str, outcome_yes: int) -> list[dict[str, Any]]:
        """Resolve a 15m market; score Brier and update weights via Hedge."""
        with self.ledger._lock:
            return self._settle_locked(market_id, outcome_yes)

    def _settle_locked(self, market_id: str, outcome_yes: int) -> list[dict[str, Any]]:
        results: list[dict[str, Any]] = []
        for trade in self.ledger.get_unsettled(market_id):
            won = (trade["side"] == "up" and outcome_yes == 1) or (
                trade["side"] == "down" and outcome_yes == 0
            )
            payout = (trade["contracts"] * 1.0) if (trade["approved"] and won) else 0.0
            pnl = round(payout - trade["cost_dollars"], 2) if trade["approved"] else 0.0
            brier = round((trade["model_prob_yes"] - outcome_yes) ** 2, 4)

            trade["status"] = "SETTLED"
            trade["outcomeYes"] = outcome_yes
            trade["won"] = won
            trade["pnl"] = pnl
            trade["brierScore"] = brier
            # Fee-aware per-contract net PnL (payout - entry - taker fee - slippage),
            # stored per trade so the SQLite rollup is the TRUE mean edge — not the
            # (wins-losses)/samples proxy that only holds at a $0.50 entry.
            try:
                from btc_edge.ml.shadow_brain_store import net_pnl_per_contract

                trade["netPnlPerContract"] = round(
                    net_pnl_per_contract(won, float(trade["entry_price"])), 4
                )
            except (TypeError, ValueError):
                trade["netPnlPerContract"] = None

            m = self.ledger.state["metrics"].setdefault(
                trade["venue"],
                {"livePnL": 0.0, "shadowPnL": 0.0, "wins": 0, "losses": 0,
                 "brierSum": 0.0, "count": 0},
            )
            m["count"] += 1
            m["brierSum"] = round(m["brierSum"] + brier, 4)
            if trade["approved"]:
                if won:
                    m["wins"] += 1
                else:
                    m["losses"] += 1
                if trade["mode"] == "LIVE":
                    m["livePnL"] = round(m["livePnL"] + pnl, 2)
                elif trade["mode"] == "SHADOW":
                    m["shadowPnL"] = round(m["shadowPnL"] + pnl, 2)

            # Per-strategy attribution (wins/losses, net PnL, rolling Brier vs the
            # book-mid baseline, cumulative R). Runs for EVERY settled window so a
            # shadow/resurrected strategy accumulates health telemetry too.
            self.ledger.record_strategy_settlement(trade, outcome_yes, won, pnl)

            # Hedge (exponential multiplicative weights) update with learning rate
            # 0.20 and a hard per-agent clamp [0.05, 0.55] so an out-of-favor
            # mean-reversion agent is never permanently silenced.
            lr = 0.20
            weights = self.ledger.state["modelWeights"]
            for agent, agent_prob in trade["agent_signals"].items():
                loss = (agent_prob - outcome_yes) ** 2
                weights[agent] = weights.get(agent, 0.1) * (2.718281828459045 ** (-lr * loss))
            total = sum(weights.values()) or 1.0
            for agent in weights:
                weights[agent] = round(min(0.55, max(0.05, weights[agent] / total)), 4)

            results.append(trade)

        self.ledger.save()
        self._persist_regime_rollups()
        return results

    def _persist_regime_rollups(self) -> None:
        """Upsert fee-aware per-(venue, regime) rollups into SQLite (WAL).

        Runs after every window settlement. Persistence is best-effort: a SQLite
        failure is logged and never breaks grading or the Hedge weight update.
        """
        try:
            from btc_edge.ml.shadow_brain_store import (
                aggregate_regime_rollups,
                get_shadow_regime_store,
            )

            store = get_shadow_regime_store()
            for row in aggregate_regime_rollups(self.ledger.state["ledger"]):
                store.upsert(row)
        except Exception as exc:  # noqa: BLE001 - persistence must never break grading
            logger.warning("shadow regime rollup persistence failed: %s", exc)
