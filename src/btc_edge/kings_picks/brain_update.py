"""Daily brain update — Whale Shark vs Shark Bot side-by-side.

Compares the isolated Whale Shark paper lane against the Shark Bot's paper
ledger so the operator sees at a glance what the experimental model "found"
versus the production Shark engine: wins, losses, and net PnL. Read-only — it
never mutates either ledger.
"""

from __future__ import annotations

import logging
from typing import Any

logger = logging.getLogger(__name__)


def _whale_stats() -> dict[str, Any]:
    try:
        from btc_edge.lanes.whale_shark.ledger import WhaleSharkLedger

        return WhaleSharkLedger().paper_stats()
    except Exception as exc:  # noqa: BLE001
        logger.debug("brain_update: whale ledger unavailable: %s", exc)
        return {"n": 0, "wins": 0, "losses": 0, "pnl_cents": 0}


def _shark_stats() -> dict[str, Any]:
    try:
        from btc_edge.kings_picks.shark_paper_mode import get_shark_paper_ledger

        return get_shark_paper_ledger().summary()
    except Exception as exc:  # noqa: BLE001
        logger.debug("brain_update: shark ledger unavailable: %s", exc)
        return {"wins": 0, "losses": 0, "net_pnl_usd": 0.0, "win_rate_pct": 0.0}


def format_brain_update() -> str:
    """The side-by-side brain-update card (Whale Shark vs Shark Bot)."""
    w = _whale_stats()
    s = _shark_stats()
    w_n = int(w.get("n", 0))
    w_wins = int(w.get("wins", 0))
    w_losses = int(w.get("losses", 0))
    w_pnl = int(w.get("pnl_cents", 0)) / 100.0
    s_wins = int(s.get("wins", 0))
    s_losses = int(s.get("losses", 0))
    s_pnl = float(s.get("net_pnl_usd", 0.0))

    def _sig(v: float) -> str:
        return f"+{v:.2f}" if v >= 0 else f"{v:.2f}"

    lines = [
        "🧠 <b><u>DAILY BRAIN UPDATE — WHALE SHARK vs SHARK BOT</u></b> 🧠",
        "━━━━━━━━━━━━━━━━━━━━━━",
        "🦈 <b>WHALE SHARK (experimental)</b>",
        f"   Record: {w_wins}W / {w_losses}L over {w_n} paper trades",
        f"   Paper PnL: <b>{_sig(w_pnl)}</b>",
        "━━━━━━━━━━━━━━━━━━━━━━",
        "🦈 <b>SHARK BOT (production)</b>",
        f"   Record: {s_wins}W / {s_losses}L",
        f"   Paper PnL: <b>{_sig(s_pnl)}</b>",
        "━━━━━━━━━━━━━━━━━━━━━━",
        "Whale Shark is PAPER ONLY and under development — never live.",
    ]
    return "\n".join(lines)


__all__ = ["format_brain_update"]
