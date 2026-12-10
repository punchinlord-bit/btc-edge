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
SQUID_DB = "data/squid_trades.db"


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
    squid: dict[str, Any] | None = None,
) -> str:
    """Build the structured Executive Pulse text from five stat dicts."""
    s = shark or {}
    q = quartermaster or {}
    w = whale or {}
    b = brain or {}
    sq = squid or {}

    def _reasons() -> str:
        hist = s.get("gate_rejects") or s.get("reject_reasons")
        top = top_reject_reasons(hist, 3)
        if not top:
            return "n/a"
        return ", ".join(f"{reason}={n}" for reason, n in top)

    lines = [
        "📊 EXECUTIVE PULSE",
        "",
        "🦈 SHARK",
        f"  fills: {s.get('live_fills', 'n/a')} | pnl {_fmt_dollars(s.get('pnl'))}",
        f"  candidates: {s.get('candidates_evaluated', 'n/a')}",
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
        "🐙 KRAKEN",
        f"  open plays: {sq.get('open', 'n/a')} | closed: {sq.get('closed', 'n/a')}",
        f"  theoretical pnl: {_fmt_dollars(sq.get('theo_pnl'))}",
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
    """Resolve a gate-reject reason to the config key an operator would tune."""
    if reason.startswith("calibrated_edge:"):
        reason = reason[len("calibrated_edge:"):]
    if reason.startswith("unified_entry_guard:"):
        inner = reason[len("unified_entry_guard:"):]
        return f"altcoin_guard.{inner}" if inner else "n/a"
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
        squid_db: str = SQUID_DB,
    ) -> None:
        self.loop = loop
        self.ledger = ledger
        self.advisor = advisor
        self.alerter = alerter
        self.qm_db = qm_db
        self.whale_db = whale_db
        self.brain_db = brain_db
        self.squid_db = squid_db
        self._last_pulse_ts = 0.0
        self._last_zero_fill_alert_ts = 0.0
        self._last_stall_alert_ts = 0.0
        self._last_hash: str | None = None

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
            "gate_rejects": dict(getattr(loop, "_gate_rejects", {}) or {}),
            "candidates_evaluated": int(getattr(loop, "_candidates_evaluated", 0)),
            "shark_core_health": health,
        }

    def quartermaster_stats(self) -> dict[str, Any]:
        if not os.path.exists(self.qm_db):
            return {}
        try:
            con = sqlite3.connect(f"file:{self.qm_db}?mode=ro", uri=True)
            n_pos = con.execute("SELECT COUNT(*) FROM qm_positions").fetchone()[0]
            take_profit = con.execute(
                "SELECT COUNT(*) FROM qm_orders WHERE action='sell' "
                "AND reason_code LIKE 'PROFIT_LOCK%'"
            ).fetchone()[0]
            # Stop-loss = sustained-fade bailouts + endgame sweeps (both protect
            # downside; an endgame coin-flip/danger sweep is a loss-cut, not a win).
            stop_loss = con.execute(
                "SELECT COUNT(*) FROM qm_orders WHERE action='sell' "
                "AND (reason_code LIKE 'BAILOUT%' OR reason_code LIKE 'ENDGAME%')"
            ).fetchone()[0]
            # net saved/locked = realized PnL of QM exits: (exit - entry) * qty.
            net_locked_cents = con.execute(
                "SELECT COALESCE(SUM((price_cents - entry_price_cents) * filled_qty), 0) "
                "FROM qm_orders WHERE action='sell' AND filled_qty > 0"
            ).fetchone()[0]
            con.close()
        except Exception:  # noqa: BLE001
            return {}
        return {
            "positions": n_pos,
            "take_profit": take_profit,
            "stop_loss": stop_loss,
            "net_locked": round(float(net_locked_cents) / 100.0, 2),
        }

    def whale_shark_stats(self) -> dict[str, Any]:
        if not os.path.exists(self.whale_db):
            return {}
        try:
            con = sqlite3.connect(f"file:{self.whale_db}?mode=ro", uri=True)
            n_fills = con.execute("SELECT COUNT(*) FROM whale_shark_fills").fetchone()[0]
            wins = con.execute(
                "SELECT COUNT(*) FROM whale_shark_fills WHERE settlement_status='WON'"
            ).fetchone()[0]
            losses = con.execute(
                "SELECT COUNT(*) FROM whale_shark_fills WHERE settlement_status='LOST'"
            ).fetchone()[0]
            pnl_cents = con.execute(
                "SELECT COALESCE(SUM(pnl_cents),0) FROM whale_shark_fills"
            ).fetchone()[0]
            con.close()
        except Exception:  # noqa: BLE001
            return {}
        settled = wins + losses
        win_rate = f"{wins / settled * 100:.0f}%" if settled else "n/a"
        return {
            "fills": n_fills,
            "win_rate": win_rate,
            "pnl": round(float(pnl_cents) / 100.0, 2),
        }

    def squid_stats(self) -> dict[str, Any]:
        if not os.path.exists(self.squid_db):
            return {}
        try:
            con = sqlite3.connect(f"file:{self.squid_db}?mode=ro", uri=True)
            open_n = con.execute(
                "SELECT COUNT(*) FROM squid_trades WHERE status='OPEN'"
            ).fetchone()[0]
            closed_n = con.execute(
                "SELECT COUNT(*) FROM squid_trades WHERE status IN ('CLOSED','SETTLED')"
            ).fetchone()[0]
            theo_pnl = con.execute(
                "SELECT COALESCE(SUM(theo_pnl),0) FROM squid_trades WHERE theo_pnl IS NOT NULL"
            ).fetchone()[0]
            con.close()
        except Exception:  # noqa: BLE001
            return {}
        return {"open": open_n, "closed": closed_n, "theo_pnl": round(float(theo_pnl), 2)}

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
            squid=self.squid_stats(),
            brain=self.brain_stats(),
        )

    def _activity_hash(self) -> str:
        s = self.shark_stats()
        q = self.quartermaster_stats()
        w = self.whale_shark_stats()
        sq = self.squid_stats()
        # A QM exit (take-profit or stop-loss) moves this key, so a new exit
        # triggers a delta-gated pulse.
        qm_activity = int(q.get("positions", 0))
        return f"{s.get('live_fills', 0)}:{qm_activity}:{w.get('fills', 0)}:{sq.get('closed', 0)}"

    async def send_pulse(self) -> bool:
        """Send an Executive Pulse, delta-gated so empty/zeroed noise is suppressed.

        A pulse is sent only when activity changed since the last pulse (a new
        Shark fill / QM exit / Whale-Shark fill / Squid close) OR the heartbeat
        window (``PULSE_INTERVAL_SEC``) elapsed. Otherwise it logs ``pulse
        skipped: no activity`` and does NOT post to Telegram.
        """
        h = self._activity_hash()
        heartbeat_due = time.time() - self._last_pulse_ts >= PULSE_INTERVAL_SEC
        if h == self._last_hash and not heartbeat_due:
            logger.info("pulse skipped: no activity")
            return False
        text = self.build_pulse()
        self._last_pulse_ts = time.time()
        self._last_hash = h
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
        candidates = int(getattr(loop, "_candidates_evaluated", 0))
        gate_rejects = dict(getattr(loop, "_gate_rejects", {}) or {})
        top = top_reject_reasons(gate_rejects, 1)
        if time.time() - self._last_zero_fill_alert_ts < ZERO_FILL_COOLDOWN_SEC:
            return None
        self._last_zero_fill_alert_ts = time.time()
        lines = [
            "🚨 SHARK ZERO-FILL ALERT",
            f"0 live fills over the last {ZERO_FILL_WINDOWS} BTC 15m windows (4h).",
            f"candidates evaluated: {candidates}",
        ]
        if candidates == 0:
            lines.append(
                "diagnosis: UPSTREAM STALL — no buy candidates reached the entry "
                "gates (feed/signal stall, not a gate threshold)."
            )
        elif not top:
            lines.append("diagnosis: no gate rejection recorded (check skip path).")
        else:
            reason, count = top[0]
            key = _reject_config_key(reason)
            if key == "n/a":
                key = reason
            lines.append(f"top blocking gate: {reason} (x{count})")
            lines.append(f"tune: {key}")
        return "\n".join(lines)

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
