"""Whale Shark control panel — the ADMIN's Cleansebot card for the isolated lane.

Bridges the ``whale_shark`` lane into the personal DM console as an ADMIN-ONLY
status card. It reads the lane's OWN config + ledger (never mutates its math and
never shares state with the Shark/Whale bots), and renders its badge, lane
status, paper mode, wallet-risk %, paper PnL, and armed edges.
"""

from __future__ import annotations

import logging
from typing import Any

logger = logging.getLogger(__name__)


def load_lane_status() -> dict[str, Any]:
    """Read the Whale Shark lane status (config + paper PnL). Fail-closed."""
    from btc_edge.lanes.whale_shark import load_config
    from btc_edge.lanes.whale_shark.alerts import api_status_block

    config = load_config()
    block = api_status_block(config)
    try:
        from btc_edge.lanes.whale_shark.ledger import WhaleSharkLedger

        paper = WhaleSharkLedger().paper_stats()
    except Exception as exc:  # noqa: BLE001 - a missing ledger must not break the card
        logger.debug("whale_shark console: ledger unavailable: %s", exc)
        paper = {"n": 0, "wins": 0, "losses": 0, "pnl_cents": 0}
    block["paper_stats"] = paper
    block["wallet_risk_pct"] = config.wallet_risk_pct
    block["max_wallet_risk_pct"] = config.max_wallet_risk_pct
    block["armed_edges"] = [k for k, v in config.edges.items() if v]
    return block


def format_whale_shark_card() -> str:
    """The ADMIN's Whale Shark status card (pirate-ship themed, ADMIN-only)."""
    s = load_lane_status()
    paper = s.get("paper_stats", {})
    pnl = int(paper.get("pnl_cents", 0))
    sign = "+" if pnl >= 0 else ""
    edges = ", ".join(s.get("armed_edges", [])) or "none (research)"
    return "\n".join(
        [
            "🦈 <b><u>WHALE SHARK — EXPERIMENTAL MODEL LANE</u></b> 🦈",
            "━━━━━━━━━━━━━━━━━━━━━━",
            f"🏷️ {s.get('badge', '')}",
            f"📡 Lane status: <b>{s.get('lane_status', '?')}</b>",
            f"🧪 Paper mode: <b>{s.get('paper_mode', True)}</b>",
            f"💰 Wallet risk: {s.get('wallet_risk_pct', 0):.1f}% "
            f"(max {s.get('max_wallet_risk_pct', 0):.1f}%)",
            f"📊 Paper PnL: {sign}{pnl / 100:.2f} — "
            f"{paper.get('wins', 0)}W / {paper.get('losses', 0)}L over {paper.get('n', 0)} trades",
            f"🧭 Edges armed: {edges}",
            "━━━━━━━━━━━━━━━━━━━━━━",
            "🛡️ PAPER ONLY — no live orders. This lane is under development.",
        ]
    )


def is_admin(user_id: Any) -> bool:
    from btc_edge.kings_picks import rbac

    return rbac.is_admin_user(user_id)


async def handle_whale_shark_command(user_id: Any, chat_id: Any, send: Any) -> bool:
    """Handle ``/whale_shark`` — ADMIN-only status card. Returns True always."""
    if not is_admin(user_id):
        await send(str(chat_id or ""), "⛔ Whale Shark is ADMIN-only for now.", parse_mode=None)
        return True
    await send(str(chat_id or ""), format_whale_shark_card(), parse_mode="HTML")
    return True


__all__ = [
    "format_whale_shark_card",
    "handle_whale_shark_command",
    "is_admin",
    "load_lane_status",
]
