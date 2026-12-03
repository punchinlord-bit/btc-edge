"""Run the whale-prompt test for the Ollama desk narrator.

The Ollama desk narrator is PERSONAL-ONLY: it must never post to the whale
section (the ``btc15`` group). This script builds the ACTUAL whale prompt (a
``TRADE_ENTRY`` event while ``KINGS_PREEMPTION`` is active), captures it, prints
it, and proves the narrator's message lands in the admin DM — never in the group.

Run:  python scripts/test_desk_narrator_whale_prompt.py
"""

from __future__ import annotations

import asyncio
import json
import sys
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

# The message body carries the 🤖 emoji; a Windows cp1252 console cannot encode
# it. Reconfigure stdout to UTF-8 so the script never crashes on a plain console.
for _stream in (sys.stdout, sys.stderr):
    if hasattr(_stream, "reconfigure"):
        try:
            _stream.reconfigure(encoding="utf-8", errors="replace")
        except Exception:  # noqa: BLE001 - best effort only
            pass

import httpx  # noqa: E402

from btc_edge.kings_picks.state import KINGS_PREEMPTION  # noqa: E402
from btc_edge.ml.ollama_telegram_agent import AutonomousDeskAgent  # noqa: E402
from btc_edge.telegram_routing import (  # noqa: E402
    DEFAULT_ADMIN_USER_ID,
    DEFAULT_GROUP_CHAT_ID,
)

WHALE_GROUP = str(DEFAULT_GROUP_CHAT_ID)  # -1004487238478  (the whale section)
ADMIN_DM = str(DEFAULT_ADMIN_USER_ID)     # 8462870321   (the personal section)
WHALE_TICKER = "KXBTCD-26NOV0523-T95000"


class _FakeResponse:
    status_code = 200
    headers: dict = {}

    def json(self) -> dict:
        return {}

    def raise_for_status(self) -> None:
        return None


def _whale_event() -> dict:
    """A whale event == a TRADE_ENTRY fired while KINGS_PREEMPTION is active."""
    return {
        "event_type": "TRADE_ENTRY",
        "asset": "BTC",
        "ticker": WHALE_TICKER,
        "direction": "YES",
        "stake_usd": 1250.0,
        "contract_price": 0.52,
        "prob_pct": 61.0,
        "implied_pct": 52.0,
        "edge_pct": 9.0,
        "regime": "TREND_UP",
        "sizing_rationale": "whale preemption; 60% royal wager",
    }


def main() -> int:  # noqa: C901 - sequential checks are clearer inline
    agent = AutonomousDeskAgent(
        telegram_bot_token="test-token",
        telegram_chat_id=WHALE_GROUP,
    )
    agent.admin_user_id = ADMIN_DM

    prompts: list[str] = []
    sends: list[dict] = []

    async def _fake_chat(user_content: str, fallback: str):
        prompts.append(user_content)
        return "[ENTRY]|Bulls running the block, we loadin the Yes bag on this edge.", False

    async def _fake_post(self, url, json=None, **kwargs):  # noqa: A002
        sends.append({"url": url, "json": dict(json or {})})
        return _FakeResponse()

    agent._chat = _fake_chat  # type: ignore[assignment]

    KINGS_PREEMPTION.preempt(WHALE_TICKER)
    try:
        with patch.object(httpx.AsyncClient, "post", _fake_post):
            asyncio.run(agent._process_event(_whale_event()))
    finally:
        KINGS_PREEMPTION.clear()

    failures = 0

    print("=" * 72)
    print("WHALE PROMPT TEST  —  Ollama desk narrator (personal-only)")
    print("=" * 72)
    print(f"Whale group (must NOT receive): {WHALE_GROUP}")
    print(f"Admin DM   (must receive):      {ADMIN_DM}")
    print()

    # --- 1. The whale prompt is built for the whale event --------------------
    if len(prompts) != 1:
        failures += 1
        print(f"FAIL  expected exactly 1 Ollama prompt, got {len(prompts)}")
    else:
        payload = json.loads(prompts[0])
        print("OLLAMA PROMPT (the whale prompt):")
        print("-" * 72)
        print(json.dumps(payload, indent=2, sort_keys=True))
        print("-" * 72)
        for key, want in (
            ("event_type", "TRADE_ENTRY"),
            ("emit_prefix", "[ENTRY]"),
            ("ticker", WHALE_TICKER),
            ("asset", "BTC"),
            ("direction", "YES"),
            ("stake_usd", 1250.0),
            ("contract_price", 0.52),
        ):
            got = payload.get(key)
            if got == want:
                print(f"PASS  prompt[{key!r}] == {want!r}")
            else:
                failures += 1
                print(f"FAIL  prompt[{key!r}] == {want!r}, got {got!r}")
    print()

    # --- 2. Exactly one send, to the admin DM, never the group --------------
    if len(sends) != 1:
        failures += 1
        print(f"FAIL  expected exactly 1 send, got {len(sends)}")
    else:
        chat_id = sends[0]["json"].get("chat_id")
        if chat_id == ADMIN_DM:
            print(f"PASS  narrator message -> admin DM ({chat_id})")
        else:
            failures += 1
            print(f"FAIL  narrator message -> {chat_id!r}, expected admin DM {ADMIN_DM!r}")
        if chat_id == WHALE_GROUP:
            failures += 1
            print("FAIL  narrator message LEAKED into the WHALE GROUP")
        else:
            print("PASS  narrator message NOT in the whale group")
        text = sends[0]["json"].get("text", "")
        if "OLLAMA DESK NARRATOR" in text:
            print("PASS  message carries the OLLAMA DESK NARRATOR brand")
        else:
            failures += 1
            print("FAIL  message missing the OLLAMA DESK NARRATOR brand")
        print()
        print("MESSAGE SENT:")
        print("-" * 72)
        print(text)
        print("-" * 72)
    print()

    # --- 3. The resolver never returns the group, for any event type --------
    resolver_ok = True
    for ev in (
        None,
        _whale_event(),
        {"event_type": "ROUND_PASS"},
        {"event_type": "ROUND_OUTCOME"},
        {"event_type": "REGIME_SHIFT"},
    ):
        resolved = agent._resolve_chat_id_for_event(ev)
        if resolved != ADMIN_DM or resolved == WHALE_GROUP:
            resolver_ok = False
            failures += 1
            print(f"FAIL  _resolve_chat_id_for_event({ev!r}) -> {resolved!r}")
    if resolver_ok:
        print("PASS  _resolve_chat_id_for_event -> admin DM for every event type")

    print()
    if failures:
        print(f"RESULT: {failures} FAILURE(S)")
        return 1
    print("RESULT: ALL WHALE PROMPT CHECKS PASSED")
    return 0


if __name__ == "__main__":
    sys.exit(main())
