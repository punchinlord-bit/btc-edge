"""Tests for the HWM (high-water-mark) confirmation gate + admin reset.

Covers the hardening in ``WalletConfigStore``:
* transient balance spikes never poison the stored peak (single, double, or 1.9x);
* 3 confirmed reads promote the peak to the conservative ``min()`` of the reads;
* a real drawdown keeps the peak floor (no auto-reset inside ``compute_sizing``);
* ``admin_reset_high_water`` is the ONLY manual lowering path;
* the Squid DB readiness state is surfaced (disabled/ready/failed) and a failed
  ``SquidDB.init()`` propagates (so ``run_engine.py`` can fail fast).
"""

from __future__ import annotations

import pytest

from btc_edge.kings_picks.wallet_store import WalletConfigStore


def _store(tmp_path, clock=None):
    now_fn = (lambda: clock["t"]) if clock is not None else None
    return WalletConfigStore(str(tmp_path / "wallet.db"), now_fn=now_fn)


# --- 1. transient spike rejection -------------------------------------------
def test_transient_spike_does_not_raise_hwm(tmp_path):
    clock = {"t": 0.0}
    store = _store(tmp_path, clock)
    store.admin_reset_high_water("ADMIN", 23_500, "seed")

    # $235 -> $500 (spike) -> $235: the spike never persists.
    assert store.record_high_water("ADMIN", 50_000) == 23_500
    clock["t"] = 6.0
    assert store.record_high_water("ADMIN", 23_500) == 23_500  # resets streak
    assert store.get("ADMIN").high_water_bankroll_cents == 23_500


def test_two_spikes_then_normal_do_not_raise_hwm(tmp_path):
    clock = {"t": 0.0}
    store = _store(tmp_path, clock)
    store.admin_reset_high_water("ADMIN", 23_500, "seed")

    store.record_high_water("ADMIN", 50_000)  # spike 1 (t=0)
    clock["t"] = 6.0
    store.record_high_water("ADMIN", 50_000)  # spike 2 (t=6)
    clock["t"] = 12.0
    store.record_high_water("ADMIN", 23_500)  # normal -> resets streak
    assert store.get("ADMIN").high_water_bankroll_cents == 23_500


# --- 2. confirmed peak promotion --------------------------------------------
def test_confirmed_peak_promotion_uses_min(tmp_path):
    clock = {"t": 0.0}
    store = _store(tmp_path, clock)
    store.admin_reset_high_water("ADMIN", 23_500, "seed")

    store.record_high_water("ADMIN", 30_000)  # t=0
    clock["t"] = 6.0
    store.record_high_water("ADMIN", 31_000)  # t=6
    clock["t"] = 12.0
    assert store.record_high_water("ADMIN", 32_000) == 30_000  # t=12 -> promote min

    assert store.get("ADMIN").high_water_bankroll_cents == 30_000


def test_confirmed_promotion_requires_interval(tmp_path):
    clock = {"t": 0.0}
    store = _store(tmp_path, clock)
    store.admin_reset_high_water("ADMIN", 23_500, "seed")

    # Reads too close together (< 5s) do NOT count toward the confirmation.
    store.record_high_water("ADMIN", 30_000)  # t=0
    clock["t"] = 1.0
    store.record_high_water("ADMIN", 31_000)  # too soon, skipped
    clock["t"] = 2.0
    store.record_high_water("ADMIN", 32_000)  # too soon, skipped
    assert store.get("ADMIN").high_water_bankroll_cents == 23_500  # not promoted


def test_invalid_read_is_ignored(tmp_path):
    clock = {"t": 0.0}
    store = _store(tmp_path, clock)
    store.admin_reset_high_water("ADMIN", 23_500, "seed")

    assert store.record_high_water("ADMIN", None) == 23_500
    assert store.record_high_water("ADMIN", 0) == 23_500
    assert store.record_high_water("ADMIN", -5) == 23_500
    assert store.get("ADMIN").high_water_bankroll_cents == 23_500


# --- 3. real drawdown protection intact -------------------------------------
def test_drawdown_does_not_reset_hwm_inside_compute(tmp_path):
    store = _store(tmp_path)
    store.update("ADMIN", locked_reserve_pct=0.40)
    store.admin_reset_high_water("ADMIN", 50_000, "seed")  # $500 peak

    plan = store.compute_sizing("ADMIN", 24_000)  # 52% drawdown to $240

    # Locked reserve remains 40% of the $500 peak, not the $240 current.
    assert plan.locked_reserve_cents == 20_000
    assert plan.tradable_cents == 4_000
    # The peak is NOT auto-reset by compute_sizing (pure read/calc).
    assert store.get("ADMIN").high_water_bankroll_cents == 50_000


# --- 4. 1.9x glitch prevention ----------------------------------------------
def test_1_9x_glitch_does_not_poison_hwm(tmp_path):
    clock = {"t": 0.0}
    store = _store(tmp_path, clock)
    store.admin_reset_high_water("ADMIN", 23_500, "seed")

    store.record_high_water("ADMIN", 44_000)  # ~1.87x glitch
    clock["t"] = 6.0
    store.record_high_water("ADMIN", 23_500)  # back to normal -> reset
    assert store.get("ADMIN").high_water_bankroll_cents == 23_500


# --- 5. manual admin reset ---------------------------------------------------
def test_admin_reset_high_water_updates_and_logs(tmp_path, caplog):
    store = _store(tmp_path)
    store.admin_reset_high_water("ADMIN", 50_000, "seed")
    assert store.get("ADMIN").high_water_bankroll_cents == 50_000

    # Lowering is allowed ONLY via the explicit admin path.
    assert store.admin_reset_high_water("ADMIN", 20_000, "withdrawal") == 20_000
    assert store.get("ADMIN").high_water_bankroll_cents == 20_000

    import logging

    with caplog.at_level(logging.WARNING):
        store.admin_reset_high_water("ADMIN", 10_000, "manual cleanup")
    assert any("ADMIN HWM reset" in r.message for r in caplog.records)


def test_admin_reset_clears_pending_streak(tmp_path):
    clock = {"t": 0.0}
    store = _store(tmp_path, clock)
    store.admin_reset_high_water("ADMIN", 23_500, "seed")

    store.record_high_water("ADMIN", 30_000)  # pending streak starts
    store.admin_reset_high_water("ADMIN", 23_500, "reset")
    # After a reset the pending streak is cleared, so a single new read won't promote.
    clock["t"] = 6.0
    store.record_high_water("ADMIN", 30_000)
    clock["t"] = 12.0
    store.record_high_water("ADMIN", 31_000)
    assert store.get("ADMIN").high_water_bankroll_cents == 23_500


# --- 6. Squid DB readiness state --------------------------------------------
def test_squid_db_status_roundtrip():
    from btc_edge.squid import get_squid_db_status, set_squid_db_status

    try:
        set_squid_db_status("ready")
        assert get_squid_db_status() == "ready"
        set_squid_db_status("failed")
        assert get_squid_db_status() == "failed"
        set_squid_db_status("disabled")
        assert get_squid_db_status() == "disabled"
    finally:
        set_squid_db_status("disabled")


def test_squid_db_init_failure_propagates(tmp_path):
    """A SquidDB init failure must RAISE (so run_engine.py can fail fast)."""
    import asyncio

    from btc_edge.squid.squid_db import SquidDB

    # A path inside a NON-directory file makes aiosqlite.connect raise.
    bad = tmp_path / "not_a_dir"
    bad.write_text("x")
    db = SquidDB(str(bad / "squid.db"))
    with pytest.raises(Exception):
        asyncio.run(db.init())

