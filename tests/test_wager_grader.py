"""Tests for the wager-grader balance display + coercion helpers.

Covers the skipped-wallet balance bug: ``build_wager_leg`` / ``_build_legs`` must
pass ``live_balance_usd`` through, and None/missing/non-numeric balances must fall
back to the ``$—`` sentinel instead of raising ``TypeError`` or printing a
misleading ``$0.00``.
"""

from __future__ import annotations

import pytest

from btc_edge.kings_picks import wager_grader as wg


# --- _coerce_balance_usd -----------------------------------------------------


def test_coerce_balance_usd_valid_float():
    assert wg._coerce_balance_usd(49.0) == 49.0
    assert wg._coerce_balance_usd("49.00") == 49.0
    assert wg._coerce_balance_usd(0) == 0.0  # a genuine $0 is NOT a sentinel


def test_coerce_balance_usd_none_and_non_numeric():
    assert wg._coerce_balance_usd(None) is None
    assert wg._coerce_balance_usd("abc") is None
    assert wg._coerce_balance_usd({}) is None
    assert wg._coerce_balance_usd([]) is None
    assert wg._coerce_balance_usd(True) is None
    assert wg._coerce_balance_usd(False) is None
    assert wg._coerce_balance_usd(float("nan")) is None
    assert wg._coerce_balance_usd(float("inf")) is None


# --- build_wager_leg ---------------------------------------------------------


def _leg(**kw):
    return wg.build_wager_leg(
        account="USER_9192720975",
        contracts=0,
        entry_price_cents=55,
        close_type=wg.CLOSE_SETTLED,
        market_won=False,
        **kw,
    )


def test_build_wager_leg_valid_balance():
    assert _leg(live_balance_usd=49.0).live_balance_usd == 49.0


def test_build_wager_leg_none_balance():
    assert _leg(live_balance_usd=None).live_balance_usd is None


def test_build_wager_leg_non_numeric_balance_falls_back():
    assert _leg(live_balance_usd="not-a-number").live_balance_usd is None


# --- _balance_text -----------------------------------------------------------


def test_balance_text_valid():
    assert wg._balance_text(49.0) == "Bal:$49.00"


def test_balance_text_none_and_non_numeric():
    assert wg._balance_text(None) == "Bal:$—"
    assert wg._balance_text("abc") == "Bal:$—"


# --- _build_legs passes balances through -------------------------------------


def _grader():
    return wg.WagerGrader(store=wg.WagerGradeStore(":memory:"))


def test_build_legs_passes_balance_for_skipped_wallet(monkeypatch):
    monkeypatch.setattr(
        wg,
        "all_account_labels",
        lambda: (("ADMIN", "👑 ADMIN"), ("USER_9192720975", "🦈 QUACK97")),
    )
    legs = _grader()._build_legs(
        ticker="KXBTC15M-26DEC011315-15",
        side="yes",
        close_type=wg.CLOSE_SETTLED,
        entries=[],  # nobody entered -> both wallets skip
        market_result="yes",
        entry_price_cents=55,
        balances={"ADMIN": 500.0, "USER_9192720975": 49.0},
    )
    by_account = {leg.account: leg for leg in legs}
    assert by_account["USER_9192720975"].contracts == 0  # skipped
    assert by_account["USER_9192720975"].live_balance_usd == 49.0
    assert by_account["ADMIN"].live_balance_usd == 500.0


def test_build_legs_missing_balance_falls_back_to_none(monkeypatch):
    monkeypatch.setattr(
        wg,
        "all_account_labels",
        lambda: (("USER_9192720975", "🦈 QUACK97"),),
    )
    legs = _grader()._build_legs(
        ticker="KXBTC15M-26DEC011315-15",
        side="yes",
        close_type=wg.CLOSE_SETTLED,
        entries=[],
        market_result="yes",
        entry_price_cents=55,
        balances={},  # balance missing entirely
    )
    assert legs[0].live_balance_usd is None


def test_build_legs_balances_none_is_safe(monkeypatch):
    """A ``None`` balances mapping (older callers) must not raise."""
    monkeypatch.setattr(
        wg,
        "all_account_labels",
        lambda: (("USER_9192720975", "🦈 QUACK97"),),
    )
    legs = _grader()._build_legs(
        ticker="KXBTC15M-26DEC011315-15",
        side="yes",
        close_type=wg.CLOSE_SETTLED,
        entries=[],
        market_result="yes",
        entry_price_cents=55,
        balances=None,
    )
    assert legs[0].live_balance_usd is None
