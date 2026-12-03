"""Whale-prompt test for the Ollama desk narrator.

The user requirement: the Ollama desk narrator must be REMOVED from the whale
section (it was spamming the ``btc15`` group) and must live ONLY in the personal
(admin DM) section. This test proves:

1. ``_resolve_chat_id_for_event`` NEVER routes the narrator to the group — not
   even for a whale call (``TRADE_ENTRY`` while ``KINGS_PREEMPTION`` is active).
2. The whale prompt (the exact Ollama prompt built for a whale event) is still
   generated correctly — i.e. removing the group route did not break narration.
3. Running a whale event end-to-end through ``_process_event`` delivers exactly
   one message to the admin DM and ZERO messages to the whale group.
"""

from __future__ import annotations

import asyncio
import json
from unittest.mock import patch

import httpx

from btc_edge.kings_picks.state import KINGS_PREEMPTION
from btc_edge.ml.ollama_telegram_agent import AutonomousDeskAgent
from btc_edge.telegram_routing import DEFAULT_ADMIN_USER_ID, DEFAULT_GROUP_CHAT_ID

WHALE_GROUP = str(DEFAULT_GROUP_CHAT_ID)  # -1004487238478  (the whale section)
ADMIN_DM = str(DEFAULT_ADMIN_USER_ID)     # 8462870321   (the personal section)

WHALE_TICKER = "KXBTCD-26NOV0523-T95000"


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


def _agent() -> AutonomousDeskAgent:
    """A narrator with Telegram enabled but no real network calls."""
    agent = AutonomousDeskAgent(
        telegram_bot_token="test-token",
        telegram_chat_id=WHALE_GROUP,
    )
    agent.admin_user_id = ADMIN_DM
    return agent


class _FakeResponse:
    status_code = 200
    headers: dict = {}

    def json(self) -> dict:
        return {}

    def raise_for_status(self) -> None:  # noqa: D401 - test stub
        return None


def _run_whale_event(agent: AutonomousDeskAgent, event: dict):
    """Run ``_process_event`` while capturing the Ollama prompt + Telegram send."""
    prompts: list[str] = []
    sends: list[dict] = []

    async def _fake_chat(user_content: str, fallback: str):
        prompts.append(user_content)
        # A real street-talk reply so the message body mirrors production.
        return "[ENTRY]|Bulls running the block, we loadin the Yes bag on this edge.", False

    async def _fake_post(self, url, json=None, **kwargs):  # noqa: A002 - match httpx sig
        sends.append({"url": url, "json": dict(json or {})})
        return _FakeResponse()

    agent._chat = _fake_chat  # type: ignore[assignment]

    KINGS_PREEMPTION.preempt(WHALE_TICKER)
    try:
        with patch.object(httpx.AsyncClient, "post", _fake_post):
            asyncio.run(agent._process_event(event))
    finally:
        KINGS_PREEMPTION.clear()

    return prompts, sends


def test_resolve_chat_id_never_returns_group() -> None:
    """Every event type — including an active whale call — resolves to the DM."""
    agent = _agent()

    # Whale call active: this is exactly the case that used to leak to the group.
    KINGS_PREEMPTION.preempt(WHALE_TICKER)
    try:
        for event in (
            None,
            _whale_event(),
            {"event_type": "ROUND_PASS", "asset": "BTC"},
            {"event_type": "ROUND_OUTCOME", "asset": "BTC"},
            {"event_type": "REGIME_SHIFT", "asset": "ETH"},
        ):
            resolved = agent._resolve_chat_id_for_event(event)
            assert resolved == ADMIN_DM, f"{event} resolved to {resolved}"
            assert resolved != WHALE_GROUP, "narrator must never target the whale group"
    finally:
        KINGS_PREEMPTION.clear()


def test_whale_prompt_is_built_for_the_whale_event() -> None:
    """The whale prompt still contains the event + the [ENTRY] street prefix."""
    agent = _agent()
    prompts, sends = _run_whale_event(agent, _whale_event())

    assert len(prompts) == 1, f"expected exactly one Ollama prompt, got {len(prompts)}"
    payload = json.loads(prompts[0])
    assert payload["event_type"] == "TRADE_ENTRY"
    assert payload["emit_prefix"] == "[ENTRY]"
    assert payload["ticker"] == WHALE_TICKER
    assert payload["asset"] == "BTC"
    assert payload["direction"] == "YES"
    assert payload["stake_usd"] == 1250.0
    assert payload["contract_price"] == 0.52

    # The narration still fires: one send, admin DM only.
    assert len(sends) == 1, f"expected exactly one send, got {len(sends)}"
    assert sends[0]["json"]["chat_id"] == ADMIN_DM
    assert sends[0]["json"]["chat_id"] != WHALE_GROUP
    # Brand marker proves the desk narrator produced the message.
    assert "DEEPSEEK DESK NARRATOR" in sends[0]["json"]["text"]
    # The whale ticker is present in the deterministic header.
    assert WHALE_TICKER in sends[0]["json"]["text"] or "BTC" in sends[0]["json"]["text"]


def test_whale_event_never_reaches_group_even_with_group_recipient() -> None:
    """Hard firewall: passing the group as recipient still lands in the DM."""
    agent = _agent()
    sends: list[dict] = []

    async def _fake_post(self, url, json=None, **kwargs):  # noqa: A002
        sends.append({"url": url, "json": dict(json or {})})
        return _FakeResponse()

    KINGS_PREEMPTION.preempt(WHALE_TICKER)
    try:
        with patch.object(httpx.AsyncClient, "post", _fake_post):
            asyncio.run(
                agent._dispatch_telegram(
                    "🤖 DEEPSEEK DESK NARRATOR 🤖\n[BTC] ENTRY YES | stake $1250.00",
                    recipient_chat_id=WHALE_GROUP,  # caller explicitly targets group
                    event=_whale_event(),
                )
            )
    finally:
        KINGS_PREEMPTION.clear()

    assert len(sends) == 1, sends
    assert sends[0]["json"]["chat_id"] == ADMIN_DM
    assert sends[0]["json"]["chat_id"] != WHALE_GROUP


def test_round_outcome_goes_to_dm_but_pass_is_silenced() -> None:
    """Telegram spam purge: PASS/SKIP narration is log-only, real outcomes DM.

    Production requirement: the ``🤖 DEEPSEEK DESK NARRATOR`` must stay silent on
    ``PASS`` / ``[SKIP]`` decisions and on zero-PnL shadow settlements. A settled
    round with real money PnL still narrates to the admin DM.
    """
    agent = _agent()

    # 1) A skipped round must NOT produce an Ollama prompt or a Telegram send.
    prompts, sends = _run_whale_event(
        agent,
        {"event_type": "ROUND_PASS", "asset": "BTC", "edge_pct": 1.2,
         "required_edge_pct": 4.5, "reason": "edge too thin", "regime": "CHOP"},
    )
    assert prompts == [], f"ROUND_PASS still built a prompt: {prompts}"
    assert sends == [], f"ROUND_PASS still hit Telegram: {sends}"

    # 2) A zero-PnL shadow settlement must NOT narrate either.
    prompts, sends = _run_whale_event(
        agent,
        {"event_type": "ROUND_OUTCOME", "asset": "BTC", "result": "WIN",
         "net_pnl_usd": 0.0, "regime": "TREND_UP"},
    )
    assert prompts == [], f"zero-PnL ROUND_OUTCOME still built a prompt: {prompts}"
    assert sends == [], f"zero-PnL ROUND_OUTCOME still hit Telegram: {sends}"

    # 3) A real (non-zero PnL) settlement still narrates — to the DM only.
    prompts, sends = _run_whale_event(
        agent,
        {"event_type": "ROUND_OUTCOME", "asset": "BTC", "result": "WIN",
         "net_pnl_usd": 12.34, "regime": "TREND_UP"},
    )
    assert len(prompts) == 1
    assert len(sends) == 1, sends
    assert sends[0]["json"]["chat_id"] == ADMIN_DM
    assert sends[0]["json"]["chat_id"] != WHALE_GROUP
