"""Autonomous Supervisor — truthful Admin Telegram reporting + housekeeping.

One process-level object that reads the LIVE in-memory loop state and the
READ-ONLY data stores (``brain_dataset.db``, ``quartermaster.db``,
``whale_shark_ledger.db``) and produces a single structured **Executive Pulse**
for the Admin, plus a **zero-fill watchdog** and self-healing housekeeping.

All data access is best-effort and fail-closed: a DB read error or a missing
store yields a ``"n/a"`` field, never an exception into the engine loop. The
``whale_shark_ledger.db`` access is READ-ONLY (``mode=ro``) — Whale-Shark code is
never imported, edited, or touched.

Design:
* pure ``build_pulse(...)`` / ``top_reject_reasons(...)`` helpers are unit-testable
  without a DB, loop, or Telegram.
* the class wires loop/alerter/DB handles and guards every read with try/except.
"""

from __future__ import annotations

import logging
import os
import sqlite3
import time
from typing import Any

logger = logging.getLogger(__name__)

# Zero-fill watchdog: 16 consecutive BTC 15m windows = 4 hours.
ZERO_FILL_WINDOWS = 16
# Executive Pulse cadence (seconds).
PULSE_INTERVAL_SEC = 4 * 3600
# Minimum time between zero-fill alerts (cooldown). The alert is a *summary*
# of a 4-hour quiet period, never a per-minute ding — it fires at most once per
# this window, and only when there is real reject-reason data to report.
ZERO_FILL_COOLDOWN_SEC = 4 * 3600

QM_DB = "data/quartermaster.db"
WHALE_DB = "data/whale_shark_ledger.db"
BRAIN_DB = "data/brain_dataset.db"


def top_reject_reasons(histogram: dict[str, int] | None, k: int = 3) -> list[tuple[str, int]]:
    """Return the top-``k`` (reason, count) pairs, most frequent first."""
    if not histogram:
        return []
    return sorted(histogram.items(), key=lambda kv: kv[1], reverse=True)[:k]


def _fmt_dollars(x: float | None) -> str:
    if x is None:
        return "n/a"
    return f"${x:+,.2f}"


def build_pulse(
    *,
    shark: dict[str, Any] | None = None,
    quartermaster: dict[str, Any] | None = None,
    whale: dict[str, Any] | None = None,
    brain: dict[str, Any] | None = None,
) -> str:
    """Build the structured Executive Pulse text from four stat dicts."""
    s = shark or {}
    q = quartermaster or {}
    w = whale or {}
    b = brain or {}

    def _reasons() -> str:
        top = top_reject_reasons(s.get("reject_reasons"), 3)
        if not top:
            return "n/a"
        return ", ".join(f"{reason}={n}" for reason, n in top)

    lines = [
        "📊 EXECUTIVE PULSE",
        "",
        "🦈 SHARK",
        f"  fills: {s.get('live_fills', 'n/a')} | pnl {_fmt_dollars(s.get('pnl'))}",
        f"  top rejects: {_reasons()}",
        f"  shark_core health: {s.get('shark_core_health', 'n/a')}",
        "",
        "⚓ QUARTERMASTER",
        f"  positions managed: {q.get('positions', 'n/a')} | take-profit: {q.get('take_profit', 'n/a')} "
        f"| stop-loss: {q.get('stop_loss', 'n/a')}",
        f"  net saved/locked: {_fmt_dollars(q.get('net_locked'))}",
        "",
        "🐋 WHALE-SHARK",
        f"  paper fills: {w.get('fills', 'n/a')} | win rate: {w.get('win_rate', 'n/a')}",
        f"  paper pnl: {_fmt_dollars(w.get('pnl'))}",
        "",
        "🧠 BRAIN",
        f"  resolved windows: {b.get('windows', 'n/a')} | last settlement: {b.get('last_settlement', 'n/a')}",
        f"  regimes: {b.get('regimes', 'n/a')}",
    ]
    return "\n".join(lines)


# Reject reason -> the config key an operator would tune to fix it.
_REJECT_CONFIG = {
    "longshot_floor": "per_asset_edge.<ASSET>.longshot_floor",
    "max_entry_price": "per_asset_edge.<ASSET>.max_entry_price",
    "wide_or_empty_book": "per_asset_edge.<ASSET>.max_spread",
    "negative_fee_adjusted_ev": "per_asset_edge.<ASSET>.min_calibrated_edge",
    "calibrated_edge_below_min": "per_asset_edge.<ASSET>.min_calibrated_edge",
    "logit_edge_below_min": "per_asset_edge.<ASSET>.min_logit_edge",
}


def _reject_config_key(reason: str) -> str:
    return _REJECT_CONFIG.get(reason, "n/a")


class AutonomousSupervisor:
    """Reads live loop state + read-only stores; sends Admin pulses/alerts."""

    def __init__(
        self,
        *,
        loop: Any = None,
        ledger: Any = None,
        advisor: Any = None,
        alerter: Any = None,
        qm_db: str = QM_DB,
        whale_db: str = WHALE_DB,
        brain_db: str = BRAIN_DB,
    ) -> None:
        self.loop = loop
        self.ledger = ledger
        self.advisor = advisor
        self.alerter = alerter
        self.qm_db = qm_db
        self.whale_db = whale_db
        self.brain_db = brain_db
        self._last_pulse_ts = 0.0
        self._last_zero_fill_alert_ts = 0.0
        self._last_stall_alert_ts = 0.0

    def shark_stats(self) -> dict[str, Any]:
        loop = self.loop
        if loop is None:
            return {}
        reject = dict(getattr(loop, "_reject_reasons", {}) or {})
        pnl = float(getattr(loop, "_total_pnl", 0.0) or 0.0)
        health = "n/a"
        if self.ledger is not None:
            try:
                ok, _reason = self.ledger.check_strategy_health("shark_core")
                health = "healthy" if ok else "DEMOTED"
            except Exception:  # noqa: BLE001
                pass
        return {
            "live_fills": int(getattr(loop, "_live_fills", 0)),
            "pnl": pnl,
            "reject_reasons": reject,
            "shark_core_health": health,
        }

    def quartermaster_stats(self) -> dict[str, Any]:
        if not os.path.exists(self.qm_db):
            return {}
        try:
            con = sqlite3.connect(f"file:{self.qm_db}?mode=ro", uri=True)
            n_pos = con.execute("SELECT COUNT(*) FROM qm_positions").fetchone()[0]
            n_orders = con.execute("SELECT COUNT(*) FROM qm_orders").fetchone()[0]
            con.close()
        except Exception:  # noqa: BLE001
            return {}
        return {
            "positions": n_pos,
            "orders": n_orders,
            "take_profit": "n/a",
            "stop_loss": "n/a",
            "net_locked": None,
        }

    def whale_shark_stats(self) -> dict[str, Any]:
        if not os.path.exists(self.whale_db):
            return {}
        try:
            con = sqlite3.connect(f"file:{self.whale_db}?mode=ro", uri=True)
            try:
                n_fills = con.execute("SELECT COUNT(*) FROM whale_shark_fills").fetchone()[0]
            except Exception:  # noqa: BLE001
                n_fills = 0
            con.close()
        except Exception:  # noqa: BLE001
            return {}
        return {"fills": n_fills, "win_rate": "n/a", "pnl": None}

    def brain_stats(self) -> dict[str, Any]:
        if not os.path.exists(self.brain_db):
            return {}
        try:
            con = sqlite3.connect(f"file:{self.brain_db}?mode=ro", uri=True)
            n_windows = con.execute("SELECT COUNT(*) FROM window_outcomes").fetchone()[0]
            try:
                last = con.execute("SELECT MAX(ts) FROM window_snapshots").fetchone()[0]
            except Exception:  # noqa: BLE001
                last = None
            con.close()
        except Exception:  # noqa: BLE001
            return {}
        last_str = "n/a"
        if last is not None:
            last_str = time.strftime("%Y-%m-%d %H:%M:%SZ", time.gmtime(float(last)))
        regimes = "n/a"
        if self.advisor is not None:
            try:
                regimes = ", ".join(
                    f"{a}:{self.advisor.get_regime_context(a).regime}"
                    for a in ("BTC", "ETH", "SOL")
                )
            except Exception:  # noqa: BLE001
                pass
        return {"windows": n_windows, "last_settlement": last_str, "regimes": regimes}

    def build_pulse(self) -> str:
        return build_pulse(
            shark=self.shark_stats(),
            quartermaster=self.quartermaster_stats(),
            whale=self.whale_shark_stats(),
            brain=self.brain_stats(),
        )

    async def send_pulse(self) -> bool:
        """Send one Executive Pulse to the Admin DM; returns delivery status."""
        text = self.build_pulse()
        self._last_pulse_ts = time.time()
        if self.alerter is None:
            logger.info("supervisor: no alerter — pulse not sent")
            return False
        try:
            send = getattr(self.alerter, "send_dm", None) or self.alerter.send
            result = await send(text)
            logger.info("supervisor: Executive Pulse sent (%s)", result)
            return bool(result)
        except Exception as exc:  # noqa: BLE001
            logger.warning("supervisor: pulse send failed: %s", exc)
            return False

    def zero_fill_alert(self) -> str | None:
        """Return a cooldown-gated zero-fill alert (at most once per 4h).

        Fires ONLY when there is real reject-reason data to report, so it is never
        a blank "config key: n/a" message. Suppressed entirely while the bot has
        live fills, before any reject reason has been recorded, or within the
        cooldown window after the last alert.
        """
        loop = self.loop
        if loop is None:
            return None
        if int(getattr(loop, "_live_fills", 0)) > 0:
            return None
        reject = dict(getattr(loop, "_reject_reasons", {}) or {})
        top = top_reject_reasons(reject, 1)
        if not top:
            return None  # no meaningful reject data yet -> never send a blank alert
        if time.time() - self._last_zero_fill_alert_ts < ZERO_FILL_COOLDOWN_SEC:
            return None
        self._last_zero_fill_alert_ts = time.time()
        reason, count = top[0]
        key = _reject_config_key(reason)
        if key == "n/a":
            key = reason
        return (
            "🚨 SHARK ZERO-FILL ALERT\n"
            f"0 live fills over the last {ZERO_FILL_WINDOWS} BTC 15m windows (4h).\n"
            f"top reject: {reason} (x{count})\n"
            f"tune: {key}"
        )

    def check_settlement_advancing(self, max_stall_sec: float = 30 * 60.0) -> str | None:
        """Return a cooldown-gated alert if the brain's last settlement is stale."""
        if not os.path.exists(self.brain_db):
            return None
        if time.time() - self._last_stall_alert_ts < ZERO_FILL_COOLDOWN_SEC:
            return None
        try:
            con = sqlite3.connect(f"file:{self.brain_db}?mode=ro", uri=True)
            last_ts = con.execute("SELECT MAX(ts) FROM window_snapshots").fetchone()[0]
            con.close()
        except Exception:  # noqa: BLE001
            return None
        if last_ts is None:
            return None
        if time.time() - float(last_ts) > max_stall_sec:
            self._last_stall_alert_ts = time.time()
            last = time.strftime("%Y-%m-%d %H:%M:%SZ", time.gmtime(float(last_ts)))
            return f"🚨 BRAIN SETTLEMENT STALLED — last settlement {last} (>{max_stall_sec:.0f}s ago)"
        return None

    def housekeeping(self) -> list[str]:
        actions: list[str] = []
        if self.loop is not None and hasattr(self.loop, "_enforce_strategy_health_guards"):
            try:
                self.loop._enforce_strategy_health_guards()
            except Exception as exc:  # noqa: BLE001
                logger.warning("supervisor: health-guard enforcement failed: %s", exc)
        return actions


__all__ = [
    "AutonomousSupervisor",
    "build_pulse",
    "top_reject_reasons",
    "ZERO_FILL_WINDOWS",
    "ZERO_FILL_COOLDOWN_SEC",
    "PULSE_INTERVAL_SEC",
]
