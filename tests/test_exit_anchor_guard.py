"""Member chat must NEVER parse as an exit (an exit sells every whale wallet).

Real lines from kings_signals (Dec 5 chat burst) — row 5495 was logged as a
FULL EXIT. Real whale exit cards must still classify exactly as before.
"""

from __future__ import annotations

import pytest

from btc_edge.kings_picks.signal_parser import (
    ACTION_EXIT,
    ACTION_OPEN,
    EXIT_FULL,
    EXIT_PARTIAL,
    classify_exit_action,
    parse_kings_signal,
)

CHAT = [
    "Oof started down, sold lost 17, got on up, lost $20 selling. Back on down and hoping it evens me back out lmao",
    "Ooo cashed out. Now I am only -$5 after this round lmao",
    "cut it", "sell now", "Closed", "I'm out", "im in", "go down now k15", "Up or down",
    "i lost 3$ there goes my ramen", "LMFAOO", "K15 fight me",
]


@pytest.mark.parametrize("text", CHAT)
def test_chat_never_classifies_as_exit(text):
    assert classify_exit_action(text) == (ACTION_OPEN, None)
    sig = parse_kings_signal(text)
    assert sig is None or str(getattr(sig, "action", ACTION_OPEN)).upper() != ACTION_EXIT


def test_real_whale_exit_cards_still_exit():
    full = "@Knight | Closed ·  DOWN · BTC 15-Minute, | Exit: 25-30¢ | Entry: 70-75¢ | Closed: 4:27 AM"
    part = "@Knight | Partly closed ·  UP · BTC 15-Minute,🎯 Longshot, | Exit: 65-70¢ | Entry: 10-15¢"
    assert classify_exit_action(full) == (ACTION_EXIT, EXIT_FULL)
    assert classify_exit_action(part) == (ACTION_EXIT, EXIT_PARTIAL)
    sig = parse_kings_signal(full)
    assert sig is not None and sig.action == ACTION_EXIT and sig.side == "no"


def test_explicit_market_reference_still_counts():
    assert classify_exit_action("Closed BTC 15m")[0] == ACTION_EXIT
    assert classify_exit_action("cash out the hourly")[0] == ACTION_EXIT
    assert classify_exit_action("Exit: 75-80¢")[0] == ACTION_EXIT
