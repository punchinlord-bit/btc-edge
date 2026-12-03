"""Verification script for DUNECALLS alert formatting and partner execution workflow.

This script simulates incoming whale signals and prints the exact formatted DUNECALLS
messages with Kalshi deep-links and UI blocks to verify everything fires correctly.
"""

import sys

# Windows consoles default to cp1252 and raise on the emoji in DUNECALLS
# formatting; force UTF-8 so the verification output can never fail spuriously.
if hasattr(sys.stdout, "reconfigure"):
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    sys.stderr.reconfigure(encoding="utf-8", errors="replace")

sys.path.insert(0, "src")

from btc_edge.kings_picks.signal_parser import KingsSignal, parse_kings_signal, classify_call_tier
from btc_edge.kings_picks.links import (
    royal_whale_alert,
    signal_summary,
    kalshi_buttons,
    kalshi_market_link,
)
from btc_edge.kings_picks.bomb import (
    experimental_bomb_banner,
    standard_conviction_banner,
)


def test_standard_whale_call():
    """Test a STANDARD conviction whale call alert."""
    print("\n" + "=" * 60)
    print("TEST 1: STANDARD CONVICTION WHALE CALL")
    print("=" * 60)
    
    # Simulate a parsed signal
    signal = KingsSignal(
        asset="BTC",
        contract_type="15m",
        side="yes",
        strike_price=95000.0,
        max_entry_price=0.55,
        ticker="KXBTCD-26NOV0523-T95000",
        url="https://kalshi.com/markets/kxbtc15m/kxbtcd-26nov0523-t95000",
        raw_text="BTC 15m YES above $95,000 max 55c",
        call_tier="STANDARD",
    )
    
    ticker = "KXBTCD-26NOV0523-T95000"
    wager_usd = 1250.00
    contracts = 2500
    fill_price = 0.52
    order_status = "filled"
    order_id = "abc123xyz"
    
    # Generate the alert
    alert_text = royal_whale_alert(
        signal, ticker, wager_usd, contracts, fill_price, order_status, order_id
    )
    
    print("\n TELEGRAM ALERT MESSAGE:")
    print("-" * 60)
    print(alert_text)
    print("-" * 60)
    
    # Generate buttons
    buttons = kalshi_buttons(ticker, signal)
    print("\n🔘 INLINE BUTTONS:")
    print("-" * 60)
    for row in buttons.get("inline_keyboard", []):
        for btn in row:
            print(f"  [{btn['text']}] -> {btn.get('url', btn.get('callback_data', 'N/A'))[:80]}...")
    print("-" * 60)
    
    # Verify key elements
    assert "DUNECALLS" in alert_text, "Missing DUNECALLS branding"
    assert "WIZARDS AUTO WAGER POSTED" in alert_text, "Missing auto wager message"
    assert " STANDARD" in alert_text, "Missing tier badge"
    assert "Click Here to Match Rate on Kalshi" in str(buttons), "Missing Kalshi link button"
    assert "95,000" in alert_text, "Missing strike price"
    
    print("OK STANDARD whale call test PASSED!")
    return True


def test_experimental_whale_call():
    """Test an EXPERIMENTAL whale call alert."""
    print("\n" + "=" * 60)
    print("TEST 2: EXPERIMENTAL WHALE CALL (DROPPED BOMB)")
    print("=" * 60)
    
    # Simulate a parsed experimental signal
    signal = KingsSignal(
        asset="BTC",
        contract_type="15m",
        side="no",
        strike_price=92000.0,
        max_entry_price=0.35,
        ticker="KXBTCD-26NOV0523-T92000",
        url="https://kalshi.com/markets/kxbtc15m/kxbtcd-26nov0523-t92000",
        raw_text=" BTC 15m NO below $92,000 max 35c - experimental degen play",
        call_tier="EXPERIMENTAL",
    )
    
    ticker = "KXBTCD-26NOV0523-T92000"
    entry_cents = 32
    window = "15m"
    mode = "micro"
    alloc_pct = 30.0
    kalshi_deep_link = "https://kalshi.com/markets/kxbtc15m/kxbtcd-26nov0523-t92000"
    
    # Generate the experimental banner
    banner_text = experimental_bomb_banner(
        signal, ticker, entry_cents, window, mode, alloc_pct, kalshi_deep_link
    )
    
    print("\n TELEGRAM ALERT MESSAGE (EXPERIMENTAL):")
    print("-" * 60)
    print(banner_text)
    print("-" * 60)
    
    # Verify key elements
    assert "DUNECALLS" in banner_text, "Missing DUNECALLS branding"
    assert "EXPERIMENTAL" in banner_text, "Missing experimental tier"
    assert "Click Here to Match Rate on Kalshi" in banner_text, "Missing Kalshi link"
    assert "32¢" in banner_text, "Missing entry price"
    
    print("OK EXPERIMENTAL whale call test PASSED!")
    return True


def test_signal_summary():
    """Test the signal summary format."""
    print("\n" + "=" * 60)
    print("TEST 3: SIGNAL SUMMARY FORMAT")
    print("=" * 60)
    
    signal = KingsSignal(
        asset="BTC",
        contract_type="15m",
        side="yes",
        strike_price=96000.0,
        max_entry_price=0.48,
        ticker="KXBTCD-26NOV0523-T96000",
        raw_text="BTC 15m YES above $96,000 max 48c",
        call_tier="STANDARD",
    )
    
    ticker = "KXBTCD-26NOV0523-T96000"
    spot = 95500.0
    
    summary = signal_summary(signal, ticker, spot)
    
    print("\n📝 SIGNAL SUMMARY:")
    print("-" * 60)
    print(summary)
    print("-" * 60)
    
    # Verify key elements
    assert "DUNECALLS" in summary, "Missing DUNECALLS branding"
    assert "YES" in summary, "Missing direction"
    assert "96,000" in summary, "Missing strike"
    assert "48¢" in summary, "Missing max entry (cents)"
    assert "95,500" in summary, "Missing BTC spot price"
    
    print("OK Signal summary test PASSED!")
    return True


def test_kalshi_deep_link():
    """Test Kalshi deep-link generation."""
    print("\n" + "=" * 60)
    print("TEST 4: KALSHI DEEP-LINK GENERATION")
    print("=" * 60)
    
    ticker = "KXBTCD-26NOV0523-T95000"
    link = kalshi_market_link(ticker)
    
    print(f"\nLINK Generated Link for {ticker}:")
    print("-" * 60)
    print(link)
    print("-" * 60)
    
    # Verify link format
    # The series segment is DERIVED from the ticker: a KXBTCD hourly contract
    # lives under /markets/kxbtcd/, NOT the old hardcoded /markets/kxbtc15m/.
    assert link.startswith("https://kalshi.com/markets/kxbtcd/"), "Invalid Kalshi link format"
    assert ticker.lower() in link, "Ticker not in link"
    
    print("OK Kalshi deep-link test PASSED!")
    return True


def test_call_tier_classification():
    """Test call tier classification."""
    print("\n" + "=" * 60)
    print("TEST 5: CALL TIER CLASSIFICATION")
    print("=" * 60)
    
    test_cases = [
        ("BTC 15m YES above $95,000 max 55c", "STANDARD"),
        (" BTC 15m NO - experimental degen play", "EXPERIMENTAL"),
        ("BTC 15m YES - high risk feeler", "EXPERIMENTAL"),
        ("BTC 15m YES above $90,000", "STANDARD"),
        ("BTC 15m NO - test small size", "EXPERIMENTAL"),
    ]
    
    for text, expected_tier in test_cases:
        tier = classify_call_tier(text)
        status = "V" if tier == expected_tier else "✗"
        print(f"  {status} '{text[:50]}...' -> {tier} (expected: {expected_tier})")
        assert tier == expected_tier, f"Expected {expected_tier}, got {tier}"
    
    print("OK Call tier classification test PASSED!")
    return True


def main():
    """Run all verification tests."""
    print("\n" + "*" * 30)
    print("DUNECALLS ALERT FORMATTING & PARTNER EXECUTION WORKFLOW VERIFICATION")
    print("*" * 30)
    
    tests = [
        ("Standard Whale Call", test_standard_whale_call),
        ("Experimental Whale Call", test_experimental_whale_call),
        ("Signal Summary", test_signal_summary),
        ("Kalshi Deep-Link", test_kalshi_deep_link),
        ("Call Tier Classification", test_call_tier_classification),
    ]
    
    passed = 0
    failed = 0
    
    for name, test_fn in tests:
        try:
            if test_fn():
                passed += 1
        except Exception as e:
            failed += 1
            print(f"\nFAIL {name} test FAILED: {e}")
    
    print("\n" + "=" * 60)
    print("VERIFICATION SUMMARY")
    print("=" * 60)
    print(f"OK Passed: {passed}/{len(tests)}")
    print(f"FAIL Failed: {failed}/{len(tests)}")
    
    if failed == 0:
        print("\n ALL TESTS PASSED! DUNECALLS pipeline is ready for deployment.")
        return 0
    else:
        print(f"\nWARNING {failed} test(s) failed. Please review and fix.")
        return 1


if __name__ == "__main__":
    sys.exit(main())