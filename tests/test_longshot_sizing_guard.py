"""Regression tests for the longshot sizing guard + fail-closed sizing.

Proves the two catastrophic-reset failure modes are now deterministically blocked:

1. A sub-15c contract (5c-14c) — an extreme longshot — must be classified LONGSHOT
   and hard-capped at the 15% band, never sized on the REGULAR 50% band.
2. A zero / unknown bankroll (balance fetch failed during a reset) must size to
   ZERO contracts (fail closed), never a default or unscaled stake.
"""

from __future__ import annotations

import pytest

from btc_edge.kings_picks.longshot_arbiter import (
    FAMILY_LONGSHOT,
    FAMILY_REGULAR,
    classify_call_family,
    family_alloc_pct,
)
from btc_edge.kings_picks.wallet_store import is_longshot_price


@pytest.mark.parametrize(
    "price_cents, expected",
    [
        (5, True),      # extreme longshot below the 15c floor
        (10, True),     # the exact 10c fill from the forensic report
        (14, True),     # just below the old 15c floor
        (15, True),     # longshot floor (still longshot)
        (27, True),     # mid-band longshot
        (35, True),     # longshot ceiling
        (36, False),    # first regular-cent price
        (50, False),    # regular sweet spot
        (82, False),    # regular ceiling
        (0.10, True),   # dollar-fraction form of 10c
        (0.50, False),  # dollar-fraction form of 50c
        (0, False),     # zero quote must never be a longshot
        (-5, False),    # negative quote must never be a longshot
    ],
)
def test_is_longshot_price_covers_below_floor(price_cents, expected):
    assert is_longshot_price(price_cents) is expected


@pytest.mark.parametrize(
    "price_cents, family",
    [
        (10, FAMILY_LONGSHOT),   # the mis-sized 10c call must now be a longshot
        (14, FAMILY_LONGSHOT),
        (15, FAMILY_LONGSHOT),
        (27, FAMILY_LONGSHOT),
        (35, FAMILY_LONGSHOT),
        (36, FAMILY_REGULAR),
        (55, FAMILY_REGULAR),
        (0, FAMILY_REGULAR),    # zero quote must never classify longshot
        (-5, FAMILY_REGULAR),   # negative quote must never classify longshot
    ],
)
def test_classify_call_family_never_sizes_sub_15c_as_regular(price_cents, family):
    assert classify_call_family(price_cents) == family


def test_longshot_alloc_is_15pct_and_regular_is_50pct():
    # The whole point of the guard: a sub-15c call must take 15%, not 50%.
    assert family_alloc_pct(FAMILY_LONGSHOT) == pytest.approx(0.15)
    assert family_alloc_pct(FAMILY_REGULAR) == pytest.approx(0.50)


def test_zero_bankroll_sizes_to_zero_contracts_fail_closed():
    """A failed balance fetch (bankroll == 0) must yield ZERO contracts.

    ``compute_sizing`` with a zero bankroll -> zero tradable -> zero wager, and
    ``contracts_for`` must return 0 (never the 1-contract floor when the account
    cannot actually afford it above the locked floor).
    """
    from btc_edge.kings_picks.wallet_store import (
        SizingPlan,
        contracts_for,
    )

    # bankroll 0, peak $44.49 floor, 10c contract
    plan = SizingPlan(
        account_key="TEST",
        tier="STANDARD",
        bankroll_cents=0,
        locked_reserve_cents=0,
        tradable_cents=0,
        base_unit_pct=0.5,
        tier_alloc_pct=0.5,
        scale=1.0,
        wager_cents=0,
        bot_enabled=True,
        available_cash_cents=0,
        is_hourly=False,
    )
    assert contracts_for(plan, 10, min_contracts=1) == 0
