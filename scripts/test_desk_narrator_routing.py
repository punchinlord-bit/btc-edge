"""Verify the Ollama desk narrator is PERSONAL-ONLY (never the whale section).

The narrator must NEVER post to the whale section (the ``btc15`` group,
``-1004487238478``) — that space belongs to the deterministic DUNECALLS alerts.
Every narration event, including a whale call (``TRADE_ENTRY`` while
``KINGS_PREEMPTION`` is active), resolves to the admin DM.

This script exercises the REAL ``_resolve_chat_id_for_event`` method (not a
local re-implementation) so it can never drift from production. All output is
ASCII so it runs cleanly on a Windows cp1252 console.

Run:  python scripts/test_desk_narrator_routing.py
"""

from __future__ import annotations

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

# Windows cp1252 consoles cannot encode the em dash; force UTF-8 for clean output.
for _stream in (sys.stdout, sys.stderr):
    if hasattr(_stream, "reconfigure"):
        try:
            _stream.reconfigure(encoding="utf-8", errors="replace")
        except Exception:  # noqa: BLE001 - best effort only
            pass

from btc_edge.kings_picks.state import KINGS_PREEMPTION  # noqa: E402
from btc_edge.ml.ollama_telegram_agent import AutonomousDeskAgent  # noqa: E402
from btc_edge.telegram_routing import (  # noqa: E402
    DEFAULT_ADMIN_USER_ID,
    DEFAULT_GROUP_CHAT_ID,
)

WHALE_GROUP = str(DEFAULT_GROUP_CHAT_ID)  # -1004487238478
ADMIN_DM = str(DEFAULT_ADMIN_USER_ID)     # 8462870321


def _agent() -> AutonomousDeskAgent:
    """Telegram-enabled narrator with no real network calls."""
    agent = AutonomousDeskAgent(telegram_bot_token="test-token", telegram_chat_id=WHALE_GROUP)
    agent.admin_user_id = ADMIN_DM
    return agent


def _check(label: str, event, expected: str) -> bool:
    agent = _agent()
    got = agent._resolve_chat_id_for_event(event)
    ok = got == expected
    status = "PASS" if ok else "FAIL"
    print(f"  [{status}] {label} -> {got!r}" + ("" if ok else f" (expected {expected!r})"))
    return ok


def main() -> int:
    print("=" * 72)
    print("DESK NARRATOR ROUTING  —  personal-only (whale section excluded)")
    print("=" * 72)
    print(f"Whale section / group: {WHALE_GROUP}")
    print(f"Personal admin DM:     {ADMIN_DM}")
    print()

    failures = 0

    # 1-3: routine narration -> admin DM
    print("Routine narration:")
    failures += not _check("ROUND_PASS", {"event_type": "ROUND_PASS", "asset": "BTC"}, ADMIN_DM)
    failures += not _check("ROUND_OUTCOME", {"event_type": "ROUND_OUTCOME", "asset": "BTC"}, ADMIN_DM)
    failures += not _check("REGIME_SHIFT", {"event_type": "REGIME_SHIFT", "asset": "ETH"}, ADMIN_DM)
    failures += not _check("TRADE_ENTRY (no preemption)", {"event_type": "TRADE_ENTRY", "asset": "BTC"}, ADMIN_DM)
    failures += not _check("None event", None, ADMIN_DM)
    print()

    # 4: THE whale call — must NOT leak to the group
    print("Whale call (KINGS_PREEMPTION active):")
    KINGS_PREEMPTION.preempt("KXBTCD-26NOV0523-T95000")
    try:
        failures += not _check(
            "TRADE_ENTRY (whale preemption active)",
            {
                "event_type": "TRADE_ENTRY",
                "asset": "BTC",
                "ticker": "KXBTCD-26NOV0523-T95000",
                "direction": "YES",
                "stake_usd": 1250.0,
            },
            ADMIN_DM,
        )
    finally:
        KINGS_PREEMPTION.clear()
    print()

    print("=" * 72)
    if failures:
        print(f"RESULT: {failures} FAILURE(S)")
        return 1
    print("RESULT: ALL ROUTING CHECKS PASSED  (narrator -> admin DM only)")
    return 0


if __name__ == "__main__":
    sys.exit(main())
