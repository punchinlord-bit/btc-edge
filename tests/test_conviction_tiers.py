"""Tests for King's Conviction tiers: parsing, pirate mapping, sizing cap, migration."""
from __future__ import annotations

import pytest

from btc_edge.kings_picks.conviction import (
    apply_conviction_alloc,
    conviction_badge,
    conviction_badge_line,
    conviction_multiplier,
    conviction_wager_importance,
    parse_conviction,
)


# --- parsing -----------------------------------------------------------------

@pytest.mark.parametrize(
    "text, expected",
    [
        ("Conviction: BRONZE", "BRONZE"),
        ("Conviction: SILVER", "SILVER"),
        ("Conviction: GOLD", "GOLD"),
        ("Conviction: PLATINUM", "PLATINUM"),
        ("Conviction: **Bronze**", "BRONZE"),
        ("conviction: gold", "GOLD"),
        ("💎 Platinum", "PLATINUM"),
        ("🥇 Gold", "GOLD"),
        ("⚔️ Silver Cutlass", "SILVER"),
        ("Up 15m, Conviction: Silver, Entry 55-60¢", "SILVER"),
        ("just a normal call", None),
        ("", None),
        (None, None),
    ],
)
def test_parse_conviction(text, expected):
    assert parse_conviction(text) == expected


def test_parse_conviction_dict_payload():
    assert parse_conviction({"body": "Conviction: GOLD", "side": "yes"}) == "GOLD"


# --- pirate notification mapping ---------------------------------------------

def test_conviction_badge_exact():
    assert conviction_badge("BRONZE") == "🪙 Copper Skirmish"
    assert conviction_badge("SILVER") == "⚔️ Silver Cutlass"
    assert conviction_badge("GOLD") == "💰 Captain's Gold"
    assert conviction_badge("PLATINUM") == "🏴‍☠️ Black Pearl Plunder"


def test_conviction_wager_importance_exact():
    assert conviction_wager_importance("BRONZE") == "Thin Edge · Light Powder (Reduced Wager)"
    assert conviction_wager_importance("SILVER") == "Solid Edge · Standard Broadside"
    assert conviction_wager_importance("GOLD") == "Strong Edge · Heavy Cannons"
    assert conviction_wager_importance("PLATINUM") == "Peak Edge · Top Priority (High Edge ≠ Guaranteed Win)"


def test_conviction_badge_line_none_omits_cleanly():
    assert conviction_badge_line(None) == ""
    assert conviction_badge_line("") == ""
    assert conviction_badge_line("BRONZE") == "🪙 Copper Skirmish — Thin Edge · Light Powder (Reduced Wager)"


# --- sizing multiplier + hard cap --------------------------------------------

def test_bronze_cuts_stake_to_50pct():
    assert conviction_multiplier("BRONZE") == pytest.approx(0.50)
    assert apply_conviction_alloc(0.50, "BRONZE") == pytest.approx(0.25)


def test_platinum_longshot_still_capped_at_15pct():
    # 10c and 25c are both longshots (<= 35c); PLATINUM must NOT exceed the 15% cap.
    assert apply_conviction_alloc(0.15, "PLATINUM") == pytest.approx(0.15)
    assert conviction_multiplier("PLATINUM") == pytest.approx(1.25)


def test_missing_conviction_keeps_exact_legacy_sizing():
    assert apply_conviction_alloc(0.50, None) == pytest.approx(0.50)
    assert apply_conviction_alloc(0.15, None) == pytest.approx(0.15)
    assert conviction_multiplier(None) == pytest.approx(1.00)


def test_silver_unchanged_gold_capped():
    assert apply_conviction_alloc(0.50, "SILVER") == pytest.approx(0.50)
    # GOLD 1.15x is clamped back to the family cap (no overshoot).
    assert apply_conviction_alloc(0.50, "GOLD") == pytest.approx(0.50)


# --- compute_sizing integration ----------------------------------------------

def _seed_admin(store):
    from btc_edge.kings_picks.wallet_store import ACCOUNT_DEFAULTS, ADMIN_ACCOUNT_KEY

    store.get_or_create(ADMIN_ACCOUNT_KEY, defaults=ACCOUNT_DEFAULTS[ADMIN_ACCOUNT_KEY])


def test_compute_sizing_conviction_integration(tmp_path):
    from btc_edge.kings_picks.wallet_store import WalletConfigStore

    store = WalletConfigStore(path=tmp_path / "wallet.db")
    _seed_admin(store)

    legacy = store.compute_sizing("ADMIN", 100_000, tier="STANDARD", conviction=None)
    assert legacy.wager_cents == 100_000  # full 100% band

    bronze = store.compute_sizing("ADMIN", 100_000, tier="STANDARD", conviction="BRONZE")
    assert bronze.wager_cents == 50_000  # halved

    plat = store.compute_sizing(
        "ADMIN", 100_000, tier="STANDARD", ask_price_cents=10, conviction="PLATINUM"
    )
    assert plat.tier == "LONGSHOT"
    assert plat.tier_alloc_pct == pytest.approx(0.15)
    assert plat.wager_cents == 15_000  # 15% cap, NOT 18_750


# --- idempotent DB migration -------------------------------------------------

def test_db_migration_adds_conviction_idempotent(tmp_path):
    from btc_edge.kings_picks.audit import WhaleAlphaLogger
    from btc_edge.kings_picks.signal_parser import parse_kings_signal

    db = tmp_path / "audit.db"
    logger = WhaleAlphaLogger(db_path=db)
    cols = [r[1] for r in logger._conn.execute("PRAGMA table_info(kings_signals)").fetchall()]
    assert "conviction" in cols

    sig = parse_kings_signal("BTC 15m yes above $95,000 Conviction: GOLD")
    assert sig is not None
    assert sig.conviction == "GOLD"
    row_id = logger.log_signal(sig, outcome="filled", filled=1)
    row = logger._conn.execute(
        "SELECT conviction FROM kings_signals WHERE id=?", (row_id,)
    ).fetchone()
    assert row is not None and row[0] == "GOLD"
    logger.close()

    # Re-open the same DB: migration is a no-op and the row survives.
    logger2 = WhaleAlphaLogger(db_path=db)
    n = logger2._conn.execute("SELECT COUNT(*) FROM kings_signals").fetchone()[0]
    assert n == 1
    logger2.close()
