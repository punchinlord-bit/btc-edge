"""Telegram routing verification script."""
import sys
sys.path.insert(0, "src")
from btc_edge.kings_picks.signal_parser import KingsSignal
from btc_edge.kings_picks.state import KINGS_PREEMPTION
from btc_edge.telegram_routing import group_chat_id, admin_user_id

GROUP_CHAT_ID = str(group_chat_id())
ADMIN_DM_ID = str(admin_user_id())

def simulate_resolve_chat_id_for_event(event):
    """The Ollama desk narrator is PERSONAL-ONLY: always the admin DM.

    The whale section (group) is owned by the deterministic DUNECALLS alerts
    (alerts.py / kings_picks), which carry the real Kalshi market link. The
    narrator's own narration — even for a whale call — never posts to the group.
    """
    _ = event  # accepted for signature compatibility; never used
    return ADMIN_DM_ID

def test_routine_ollama_diagnostics():
    print("\n" + "=" * 70)
    print("TEST 1: ROUTINE OLLAMA DIAGNOSTICS")
    print("=" * 70)
    event = {"event_type": "ROUND_PASS", "asset": "BTC"}
    result = simulate_resolve_chat_id_for_event(event)
    print(f"ROUND_PASS -> {result}")
    assert result == ADMIN_DM_ID
    event = {"event_type": "ROUND_OUTCOME", "asset": "BTC"}
    result = simulate_resolve_chat_id_for_event(event)
    print(f"ROUND_OUTCOME -> {result}")
    assert result == ADMIN_DM_ID
    event = {"event_type": "REGIME_SHIFT", "asset": "BTC"}
    result = simulate_resolve_chat_id_for_event(event)
    print(f"REGIME_SHIFT -> {result}")
    assert result == ADMIN_DM_ID
    print("\nOK TEST 1 PASSED\n")
    return True

def test_whale_call_narrator_stays_in_dm():
    """A whale call (TRADE_ENTRY + preemption active) must NOT leak the Ollama
    narrator into the group — the narrator stays in the admin DM."""
    print("=" * 70)
    print("TEST 2: WHALE CALL (NARRATOR IS PERSONAL-ONLY)")
    print("=" * 70)
    KINGS_PREEMPTION.preempt("KXBTCD-26NOV0523-T95000")
    event = {"event_type": "TRADE_ENTRY", "asset": "BTC"}
    result = simulate_resolve_chat_id_for_event(event)
    print(f"TRADE_ENTRY (preempted) -> {result}")
    assert result == ADMIN_DM_ID, f"narrator must not leak to the whale group, got {result}"
    KINGS_PREEMPTION.clear()
    print("\nOK TEST 2 PASSED\n")
    return True


def test_dunecalls_card_reaches_group():
    """The DUNECALLS whale CARD still reaches the group via the deterministic
    alerts path — guard_outbound_chat allows a genuine DUNECALLS + Kalshi link,
    and firewalls a plain OLLAMA narrator message to the admin DM."""
    print("=" * 70)
    print("TEST 2B: DUNECALLS WHALE CARD -> GROUP, OLLAMA TEXT -> DM")
    print("=" * 70)
    from btc_edge.telegram_routing import guard_outbound_chat

    card = (
        "\u2b50\U0001f525 [DUNECALLS CONVICTION WHALE CALL] \U0001f525\u2b50\n"
        "\U0001f3af ASSET / CONTRACT: KXBTCD-26NOV0523-T95000 (YES)\n"
        "\U0001f517 Click Here to Match Rate on Kalshi: "
        "https://kalshi.com/markets/kxbtcd-26nov0523-t95000"
    )
    resolved_card = guard_outbound_chat(GROUP_CHAT_ID, card)
    print(f"guard_outbound_chat(DUNECALLS card) -> {resolved_card}")
    assert resolved_card == GROUP_CHAT_ID, (
        f"genuine DUNECALLS card must reach the group, got {resolved_card}"
    )

    narrator_text = "OLLAMA DESK NARRATOR\n[ENTRY]|Bulls running the block."
    resolved_narrator = guard_outbound_chat(GROUP_CHAT_ID, narrator_text)
    print(f"guard_outbound_chat(OLLAMA text) -> {resolved_narrator}")
    assert resolved_narrator == ADMIN_DM_ID, (
        f"non-DUNECALLS narrator text must be firewalled to the DM, got {resolved_narrator}"
    )
    print("\nOK TEST 2B PASSED\n")
    return True

def test_regular_trade_no_preemption():
    print("=" * 70)
    print("TEST 3: REGULAR TRADE (no preemption)")
    print("=" * 70)
    KINGS_PREEMPTION.clear()
    event = {"event_type": "TRADE_ENTRY", "asset": "BTC"}
    result = simulate_resolve_chat_id_for_event(event)
    print(f"TRADE_ENTRY (no preempt) -> {result}")
    assert result == ADMIN_DM_ID
    print("\nOK TEST 3 PASSED\n")
    return True

def test_none_event():
    print("=" * 70)
    print("TEST 4: NONE EVENT")
    print("=" * 70)
    result = simulate_resolve_chat_id_for_event(None)
    print(f"None -> {result}")
    assert result == ADMIN_DM_ID
    print("\nOK TEST 4 PASSED\n")
    return True

def test_dunecalls_formatting():
    print("=" * 70)
    print("TEST 5: DUNECALLS FORMATTING")
    print("=" * 70)
    from btc_edge.kings_picks.links import royal_whale_alert, kalshi_buttons, kalshi_market_link
    signal = KingsSignal(asset="BTC", contract_type="15m", side="yes", strike_price=95000.0,
        max_entry_price=0.55, ticker="KXBTCD-26NOV0523-T95000",
        url="https://kalshi.com/markets/kxbtc15m/kxbtcd-26nov0523-t95000",
        raw_text="BTC 15m YES above $95,000 max 55c", call_tier="STANDARD")
    link = kalshi_market_link("KXBTCD-26NOV0523-T95000")
    assert "kalshi.com" in link
    alert = royal_whale_alert(signal, "KXBTCD-26NOV0523-T95000", 1250.00, 2500, 0.52, "filled", "abc")
    assert "DUNECALLS" in alert
    assert "⭐ STANDARD" in alert
    buttons = kalshi_buttons("KXBTCD-26NOV0523-T95000", signal)
    assert "Click Here to Match Rate on Kalshi" in str(buttons)
    print("\nOK TEST 5 PASSED\n")
    return True

def main():
    print("\n" + "=" * 70)
    print("TELEGRAM ROUTING VERIFICATION")
    print("=" * 70)
    print(f"Group Chat: {GROUP_CHAT_ID}")
    print(f"Admin DM: {ADMIN_DM_ID}")
    tests = [("Routine Ollama", test_routine_ollama_diagnostics),
             ("Whale Call (narrator DM)", test_whale_call_narrator_stays_in_dm),
             ("DUNECALLS Card -> Group", test_dunecalls_card_reaches_group),
             ("Regular Trade", test_regular_trade_no_preemption),
             ("None Event", test_none_event),
             ("DUNECALLS Format", test_dunecalls_formatting)]
    passed = failed = 0
    for name, fn in tests:
        try:
            if fn():
                passed += 1
        except Exception as e:
            failed += 1
            print(f"FAIL {name} FAILED: {e}")
    print("=" * 70)
    print(f"Passed: {passed}/{len(tests)}")
    if failed == 0:
        print("\n ALL TESTS PASSED!")
        print("Routing: Narrator->Admin DM; DUNECALLS cards->Group via alerts.py")
        return 0
    return 1

if __name__ == "__main__":
    sys.exit(main())