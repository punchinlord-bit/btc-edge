"""Deterministic verification for the SOL/ETH altcoin calibration + entry guard.

Run::

    python verify_altcoin_guard.py

Proves the log-odds shrinkage in ``calibrate_altcoin_prob`` kills the thin-book
tail hallucination (``76%`` vs ``24c``) at its root, the time-regime
``altcoin_entry_guard`` blocks late longshots without clipping early whale snipes,
and the altcoin Phase-2/Phase-3 time-decay thresholds are no longer zero.
"""

from __future__ import annotations

import contextlib
import sys

from btc_edge.features.time_decay_gate import (
    ALT_PHASE2_MIN_EDGE,
    ALT_PHASE2_MIN_Z,
    ALT_PHASE3_MIN_EDGE,
    ALT_PHASE3_MIN_Z,
    PreGraderGate,
)
from btc_edge.strategies.altcoin_gate import (
    altcoin_entry_guard,
    altcoin_shrink_weight,
    btc_lead_lag_gate,
    calibrate_altcoin_prob,
)


def main() -> int:
    with contextlib.suppress(Exception):
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")

    print("=== SOL/ETH ALTCOIN CALIBRATION + ENTRY GUARD VERIFICATION ===\n")

    checks: list[tuple[str, bool]] = []

    # 1) THE ORIGINAL BUG (P_raw=0.76, book_mid=0.24, 30s left).
    p_cal, w_book = calibrate_altcoin_prob(0.76, 0.24, time_remaining=30.0, btc_velocity_15s_bps=0.0)
    shrunk = p_cal < 0.34
    checks.append(("bug: log-odds shrink 0.76 -> <0.34", shrunk))
    print(f"  [bug] P_raw=0.76 / book=0.24 / 30s -> P_cal={p_cal:.4f} (w_book={w_book:.2f}) "
          f"-> {'SHRUNK' if shrunk else 'NOT SHRUNK'}")

    ok, reason = altcoin_entry_guard("up", entry_price=0.24, prob_for_side=p_cal, time_remaining=30.0)
    blocked = (not ok) and (0.24 < 0.38) and (p_cal < 0.65)
    checks.append(("bug: guard blocks on price floor + conviction", blocked))
    print(f"  [bug] guard -> {'BLOCKED' if not ok else 'ALLOWED'}: {reason}")

    # 2) THE CLIFF-EDGE HALLUCINATION (P_raw=0.67, book_mid=0.33, 120s).
    p_cal2, _ = calibrate_altcoin_prob(0.67, 0.33, time_remaining=120.0, btc_velocity_15s_bps=0.0)
    edge2 = p_cal2 - 0.33
    edge_shrunk = edge2 < 0.15 and p_cal2 < 0.67
    checks.append(("cliff: 34% edge shrunk below threshold", edge_shrunk))
    print(f"  [cliff] P_raw=0.67 / book=0.33 / 120s -> P_cal={p_cal2:.4f}, edge={edge2:+.3f} "
          f"-> {'SHRUNK' if edge_shrunk else 'NOT SHRUNK'}")

    ok2, reason2 = altcoin_entry_guard("up", entry_price=0.33, prob_for_side=p_cal2, time_remaining=120.0)
    checks.append(("cliff: guard blocks the trade", not ok2))
    print(f"  [cliff] guard -> {'BLOCKED' if not ok2 else 'ALLOWED'}: {reason2}")

    # 3) VALID EARLY-WINDOW WHALE/LEAD-LAG SNIPE (P_raw=0.48, book=0.25, 600s, vel=+18).
    w_no_relief = altcoin_shrink_weight(600.0, btc_velocity_15s_bps=0.0, model_favors_up=True)
    p_cal3, w_book3 = calibrate_altcoin_prob(0.48, 0.25, time_remaining=600.0, btc_velocity_15s_bps=18.0)
    relief = w_book3 < w_no_relief
    checks.append(("snipe: velocity_relief lowers w_book", relief))
    edge3 = p_cal3 - 0.25
    edge_kept = edge3 > 0.06
    checks.append(("snipe: >6% net edge preserved", edge_kept))
    print(f"  [snipe] P_raw=0.48 / book=0.25 / 600s / vel=+18bps -> P_cal={p_cal3:.4f}, "
          f"w_book={w_book3:.2f} (vs {w_no_relief:.2f} no-relief), edge={edge3:+.3f}")

    ok3, reason3 = altcoin_entry_guard("up", entry_price=0.25, prob_for_side=p_cal3, time_remaining=600.0)
    allowed = ok3 and (0.25 >= 0.22)
    checks.append(("snipe: early 22c floor allows entry", allowed))
    print(f"  [snipe] guard -> {'ALLOWED' if ok3 else 'BLOCKED'}: {reason3}")

    # 4) TIME-DECAY GATE: altcoin Phase-2/Phase-3 thresholds are non-zero.
    checks.append(("gate: altcoin phase2/3 thresholds non-zero",
                   ALT_PHASE2_MIN_Z > 0 and ALT_PHASE2_MIN_EDGE > 0
                   and ALT_PHASE3_MIN_Z > 0 and ALT_PHASE3_MIN_EDGE > 0))
    gate = PreGraderGate()
    r_alt = gate.evaluate(600.0, spot_price=100.0, strike_price=100.0,
                          realized_vol_per_sec=0.0, market_ask=0.50,
                          swarm_consensus=0.5, true_prob=0.50, is_altcoin=True)
    checks.append(("gate: altcoin low-z/low-edge blocked in phase 2", not r_alt.allow))
    r_btc = gate.evaluate(600.0, spot_price=100.0, strike_price=100.0,
                          realized_vol_per_sec=0.0, market_ask=0.50,
                          swarm_consensus=0.5, true_prob=0.50, is_altcoin=False)
    checks.append(("gate: BTC phase-2 permissive unchanged", r_btc.allow))
    print(f"  [gate] altcoin phase2 (z=0/edge=0) -> {'BLOCKED' if not r_alt.allow else 'ALLOWED'}; "
          f"BTC -> {'ALLOWED' if r_btc.allow else 'BLOCKED'}")

    # 5) REGRESSION: price band + BTC lead-lag veto still intact.
    ok, reason = altcoin_entry_guard("up", entry_price=0.12, prob_for_side=0.70, time_remaining=300.0)
    checks.append(("regression: sub-22c longshot blocked", not ok))
    ok, reason = altcoin_entry_guard("up", entry_price=0.88, prob_for_side=0.90, time_remaining=300.0)
    checks.append(("regression: over-80c overpriced blocked", not ok))
    ok, reason = altcoin_entry_guard("up", entry_price=0.55, prob_for_side=0.62, time_remaining=300.0)
    checks.append(("regression: good in-band entry allowed", ok))
    ok, reason = btc_lead_lag_gate("down", [100.0 + i * 0.1 for i in range(300)], spread_cents=2.0)
    checks.append(("regression: BTC lead-lag veto intact", not ok))

    print()
    failed = [name for name, ok in checks if not ok]
    if failed:
        print(f"FAILED: {', '.join(failed)}")
        return 1
    print(f"VERIFICATION OK ({len(checks)} checks): log-odds calibration shrinks the "
          "thin-book hallucination at its root, the time-regime guard blocks late "
          "longshots while preserving early whale snipes, and the altcoin "
          "Phase-2/Phase-3 thresholds are closed.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
