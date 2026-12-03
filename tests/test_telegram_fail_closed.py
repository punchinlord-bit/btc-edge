"""Regression: outbound Telegram broadcast must FAIL-CLOSED by default.

A standalone process (outside pytest, no ``PYTEST_CURRENT_TEST``) must still
refuse to POST unless ``ALLOW_LIVE_TELEGRAM=true`` is explicitly set. The
``is_test_env`` / ``is_synthetic_ticker`` checks are defense-in-depth on top of
that primary gate.
"""

from __future__ import annotations

from btc_edge.test_env import broadcast_blocked, live_telegram_allowed


def test_telegram_fail_closed_without_allow_live(monkeypatch):
    # Simulate a standalone (non-pytest) process: no pytest marker, no TESTING.
    monkeypatch.delenv("PYTEST_CURRENT_TEST", raising=False)
    monkeypatch.delenv("TESTING", raising=False)
    monkeypatch.delenv("ALLOW_LIVE_TELEGRAM", raising=False)

    assert live_telegram_allowed() is False
    assert broadcast_blocked() == "live_telegram_disabled"
    # Even a real-looking ticker is blocked (the flag, not the ticker, is the gate).
    assert broadcast_blocked(ticker="KXBTC15M-26NOV021500-00") == "live_telegram_disabled"


def test_telegram_allowed_when_flag_explicitly_set(monkeypatch):
    monkeypatch.delenv("PYTEST_CURRENT_TEST", raising=False)
    monkeypatch.delenv("TESTING", raising=False)
    monkeypatch.setenv("ALLOW_LIVE_TELEGRAM", "true")

    assert live_telegram_allowed() is True
    # No test env + no synthetic ticker -> allowed.
    assert broadcast_blocked() is None
    assert broadcast_blocked(ticker="KXBTC15M-26NOV021500-00") is None
    # Synthetic ticker is still blocked even with the flag on (defense-in-depth).
    assert broadcast_blocked(ticker="KXBTC15M-FRESH") == "synthetic_ticker"


def test_telegram_still_blocked_under_pytest_even_with_flag(monkeypatch):
    # Even with ALLOW_LIVE_TELEGRAM=true, pytest (PYTEST_CURRENT_TEST) is blocked.
    monkeypatch.setenv("ALLOW_LIVE_TELEGRAM", "true")
    assert broadcast_blocked() == "test_env"
