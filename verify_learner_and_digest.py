"""Deterministic verification for the Knights Ledger reverse-learner, bankroll
gate, Kalshi fee/maker routing, and the daily Telegram learner digest.

Run::

    python verify_learner_and_digest.py
"""

from __future__ import annotations

import contextlib
import json
import sys
import tempfile
import time
from pathlib import Path

from multi_asset_scanner_and_brain import (
    LABEL_LEDGER_VERIFIED,
    LABEL_SYNTHETIC,
    CrossMarketExecutionFixes,
    DailyLearnerTelegramReporter,
    KingsShadowBrain,
    KnightsBankrollAllocator,
    KnightsLedgerReverseLearner,
    kalshi_maker_fee_cents,
    kalshi_taker_fee_cents,
)

_NOW_MS = int(time.time() * 1000)


def _make_brain() -> KingsShadowBrain:
    tmp = Path(tempfile.mkdtemp()) / "learner_test.db"
    return KingsShadowBrain(db_path=str(tmp))


def _seed_snapshot(brain, asset, ts_sec, mid, *, ofi=0.0, cvd3m=0.0, lead5s=0.0,
                   trinity=0, spread=1.0, remaining=400.0):
    brain.persist_microstructure_snapshot(
        asset, ts_sec, kalshi_yes_mid_cents=mid, ofi=ofi, cvd_5m=cvd3m,
        btc_lead_lag_bps=lead5s, time_remaining_sec=remaining,
        kalshi_spread_cents=spread, cvd_3m=cvd3m, btc_lead_velocity_5s=lead5s,
        trinity_alignment_score=trinity,
    )


def _seed_call(brain, msg_id, asset, direction, entry_cents, won, ts_sec, *,
               label=LABEL_LEDGER_VERIFIED, ledger_entry=None, ledger_exit=None, early=0):
    with brain._connect() as conn:
        conn.execute(
            "INSERT OR REPLACE INTO kings_historical_calls "
            "(message_id, timestamp_ms, raw_content, asset, direction, entry_cents, won, "
            "label_source, ledger_entry_cents, ledger_exit_cents, early_exit_detected, "
            "net_pnl_per_contract, call_tier) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (msg_id, int(ts_sec * 1000), "test", asset, direction, entry_cents, won, label,
             ledger_entry, ledger_exit, early, (100 - entry_cents) if won else -entry_cents,
             "STANDARD"),
        )
        conn.commit()


def _test_reverse_learner() -> bool:
    brain = _make_brain()
    learner = KnightsLedgerReverseLearner(brain)
    now = _NOW_MS // 1000

    _seed_snapshot(brain, "BTC", now - 300, 30.0, ofi=0.4, cvd3m=1.0, lead5s=0.5, trinity=2, spread=1.0)
    _seed_snapshot(brain, "BTC", now - 200, 40.0, ofi=0.5, cvd3m=1.2, lead5s=0.3, trinity=3, spread=1.5)
    _seed_snapshot(brain, "ETH", now - 250, 45.0, ofi=0.2, cvd3m=0.8, lead5s=6.0, trinity=1, spread=2.0)
    _seed_snapshot(brain, "SOL", now - 180, 28.0, ofi=0.6, cvd3m=1.5, lead5s=18.0, trinity=3, spread=5.0)
    _seed_snapshot(brain, "SOL", now - 120, 22.0, ofi=0.5, cvd3m=1.0, lead5s=14.0, trinity=2, spread=4.0)

    _seed_call(brain, "L1", "BTC", "ABOVE", 32, 1, now - 290, ledger_entry=30, ledger_exit=100)
    _seed_call(brain, "L2", "BTC", "ABOVE", 44, 1, now - 190, ledger_entry=40, ledger_exit=85, early=1)
    _seed_call(brain, "L3", "ETH", "ABOVE", 48, 1, now - 240, ledger_entry=45, ledger_exit=100)
    _seed_call(brain, "L4", "SOL", "ABOVE", 33, 1, now - 170, ledger_entry=28, ledger_exit=100)
    _seed_call(brain, "L5", "SOL", "ABOVE", 26, 1, now - 110, ledger_entry=22, ledger_exit=80, early=1)
    _seed_call(brain, "L6", "BTC", "BELOW", 55, 0, now - 150, label=LABEL_SYNTHETIC)

    learner.run_learning_cycle()

    json_path = Path(KnightsLedgerReverseLearner.WEIGHTS_JSON_PATH)
    ok_json = json_path.is_file()
    payload = json.loads(json_path.read_text(encoding="utf-8")) if ok_json else {}
    assets = payload.get("assets", {})

    ok_bands = all(
        assets.get(a, {}).get("optimal_entry_cents_band") not in (None, "N/A")
        for a in ("BTC", "ETH", "SOL")
    )
    ok_scale = assets.get("BTC", {}).get("optimal_scale_out_cents") is not None
    ok_weights = all(bool(assets.get(a, {}).get("feature_weights")) for a in ("BTC", "ETH", "SOL"))

    print(f"  Reverse-Learner: json_written={ok_json} bands={ok_bands} "
          f"scale_out={ok_scale} weights={ok_weights}")
    print(f"    BTC band={assets.get('BTC', {}).get('optimal_entry_cents_band')} "
          f"scale_out={assets.get('BTC', {}).get('optimal_scale_out_cents')}")
    print(f"    SOL band={assets.get('SOL', {}).get('optimal_entry_cents_band')} "
          f"scale_out={assets.get('SOL', {}).get('optimal_scale_out_cents')}")
    return ok_json and ok_bands and ok_scale and ok_weights


def _test_bankroll_gate() -> bool:
    allocator = KnightsBankrollAllocator(profit_target_usd=1000.0)
    fee = 0.02

    std = allocator.allocate(500.0, 50.0, 0.0, 0.0, fee)
    ok_std = abs(std["target_usd"] - 100.0) < 0.01 and std["allowed_alloc_pct"] == 0.20

    hi = allocator.allocate(500.0, 50.0, 1.0, 0.0, fee)
    ok_hi = abs(hi["target_usd"] - 150.0) < 0.01 and hi["allowed_alloc_pct"] == 0.30

    blocked = allocator.allocate(500.0, 50.0, 1.0, 0.30, fee)
    ok_cap = blocked["blocked"] and blocked["contracts"] == 0

    print(f"  Bankroll Gate: std=${std['target_usd']} ({std['allowed_alloc_pct']:.0%}) "
          f"hi=${hi['target_usd']} ({hi['allowed_alloc_pct']:.0%}) "
          f"concurrent_blocked={ok_cap}")
    return ok_std and ok_hi and ok_cap


def _test_fee_and_maker() -> bool:
    t50 = kalshi_taker_fee_cents(10, 50)
    m50 = kalshi_maker_fee_cents(10, 50)
    t30 = kalshi_taker_fee_cents(10, 30)
    m30 = kalshi_maker_fee_cents(10, 30)
    ok_fee = (t50 == 18 and m50 == 5 and t30 == 15 and m30 == 4)

    post_only = CrossMarketExecutionFixes.should_post_only_maker(5.0)
    maker_price = CrossMarketExecutionFixes.maker_limit_price(48.0, whale_ledger_band_cap=80.0)
    ok_maker = post_only and maker_price == 49

    print(f"  Fee/Maker: taker50={t50}c maker50={m50}c taker30={t30}c maker30={m30}c "
          f"| post_only={post_only} maker_price={maker_price}c")
    return ok_fee and ok_maker


def _test_digest() -> bool:
    brain = _make_brain()
    learner = KnightsLedgerReverseLearner(brain)
    now = _NOW_MS // 1000
    _seed_snapshot(brain, "BTC", now - 300, 30.0, ofi=0.4, cvd3m=1.0, lead5s=0.5, trinity=2)
    _seed_call(brain, "D1", "BTC", "ABOVE", 32, 1, now - 290, ledger_entry=30, ledger_exit=100)
    learner.run_learning_cycle()

    reporter = DailyLearnerTelegramReporter(brain)
    digest = reporter.build_digest(balance_usd=500.0, pnl_24h_usd=25.0)

    ok_sections = all(
        s in digest for s in (
            "RECONCILIATION", "KINGS COURT SIGNATURE",
            "CROSS-MARKET DIAGNOSTICS", "BANKROLL COMPOUNDER",
        )
    )
    ok_no_nan = "nan" not in digest.lower()

    print("\n  --- Daily Digest Dry-Run ---")
    print(digest)
    print("  --- end digest ---")
    print(f"  Digest: sections={ok_sections} no_nan={ok_no_nan}")
    return ok_sections and ok_no_nan


def main() -> int:
    with contextlib.suppress(Exception):
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")  # type: ignore[union-attr]

    print("=== KNIGHTS LEDGER LEARNER + BANKROLL + DIGEST VERIFICATION ===\n")
    results: dict[str, bool] = {
        "Reverse-Learner & JSON persistence": _test_reverse_learner(),
        "20%-30% Bankroll gate & concurrent cap": _test_bankroll_gate(),
        "Kalshi fee & SOL/ETH maker routing": _test_fee_and_maker(),
        "Daily digest dry-run": _test_digest(),
    }

    print()
    failed = [name for name, ok in results.items() if not ok]
    if failed:
        print(f"FAILED: {', '.join(failed)}")
        return 1
    print("VERIFICATION OK: all learner, bankroll, fee, and digest checks pass.")
    return 0


if __name__ == "__main__":
    sys.exit(main())

