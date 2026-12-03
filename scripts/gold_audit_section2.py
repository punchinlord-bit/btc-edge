"""Task 1 report: SEPARATED dependence vs economics on the real KXGOLD15M chain.

Reports, on real settlement data:
  (i)  DEPENDENCE  P(D|D) vs P(D|U)            -> Fisher exact p + CI on the diff
  (ii) ECONOMICS   win rate vs breakeven        -> one-sided tail p + one-sided
                                                   95% LOWER BOUND (Wilson)
  and unconditional P(D) with a 95% CI, plus Holm across every gate tried.
"""
from __future__ import annotations

import datetime as dt
import json
import math
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from btc_edge.gold.gold_quant import (  # noqa: E402
    GOLD_SERIES_15M,
    autocorrelation,
    binary_markov,
    evaluate_gold_edge,
    gold_tick_for,
    holm_adjust,
    kalshi_fee_exact,
    markov_report,
    runs_test,
    variance_ratio,
)


def load_returns() -> list[float]:
    raw = json.loads((ROOT / "data" / "gold_settled_markets.json").read_text(encoding="utf-8"))
    rows = []
    for m in raw:
        ev, fs = m.get("expiration_value"), m.get("floor_strike")
        if ev in (None, "") or fs in (None, ""):
            continue
        rows.append((dt.datetime.fromisoformat(m["close_time"].replace("Z", "+00:00")), float(ev)))
    rows.sort()
    return [b[1] - a[1] for a, b in zip(rows, rows[1:], strict=False)
            if (b[0] - a[0]).total_seconds() == 900]


def main() -> None:
    rets = load_returns()
    mk = binary_markov(rets)
    assert mk is not None
    print(f"contiguous 15m windows: {len(rets)}")
    dd, du, ud, uu = mk.table
    print(f"transition table (DD,DU,UD,UU) = {mk.table}")

    # ---------------- Task 1a: SEPARATED REPORTING --------------------------
    print("\n" + "=" * 78)
    print("TASK 1a -- DEPENDENCE and ECONOMICS reported as two separate tests")
    print("=" * 78)
    for label, price, maker in (("taker 50c", 0.50, False), ("maker 50c", 0.50, True)):
        fee = 0.0 if maker else kalshi_fee_exact(price, 1.0)
        slip = 1.0 * gold_tick_for(price)
        be = price + fee + slip
        rep = markov_report(mk, breakeven=be)
        print(f"\n[{label}]  breakeven = {price:.2f} + fee {fee:.4f} + slip {slip:.2f} = {be:.4f}")
        print(f"  (i)  DEPENDENCE   P(D|D)={rep.p_down_given_down:.4f} vs P(D|U)={rep.p_down_given_up:.4f}")
        print(f"       diff={rep.edge:+.4f}  95% CI=[{rep.edge_ci[0]:+.4f},{rep.edge_ci[1]:+.4f}]"
              f"   Fisher p={rep.dependence_p:.4f}")
        print(f"  (ii) ECONOMICS    win rate={rep.win_rate:.4f}  95% CI=[{rep.win_rate_ci[0]:.4f},"
              f"{rep.win_rate_ci[1]:.4f}]  n={rep.n_win_opportunities}")
        print(f"       one-sided 95% LOWER BOUND = {rep.win_rate_lb95:.4f}   vs breakeven {be:.4f}"
              f"   -> {'PASS' if rep.win_rate_lb95 > be else 'BREACH'}")
        print(f"       one-sided tail p (win rate > breakeven) = {rep.economics_p:.4f}")
    rep = markov_report(mk, breakeven=0.53)
    print(f"\nUNCONDITIONAL P(down) = {rep.unconditional_down:.4f}"
          f"  95% CI = [{rep.unconditional_down_ci[0]:.4f},{rep.unconditional_down_ci[1]:.4f}]")

    # ---------------- Task 1b: HOLM ------------------------------------------
    print("\n" + "=" * 78)
    print("TASK 1b -- Holm-adjusted gates (economics gate driven by the LOWER BOUND)")
    print("=" * 78)
    theta_is = runs_test(rets)
    vr2 = variance_ratio(rets, q=2)
    vr4 = variance_ratio(rets, q=4)
    ac1 = autocorrelation(rets, 1)
    if vr2 is not None:
        print(f"  VR(2) = {vr2.vr:.4f}  z_hom={vr2.z:+.4f}  p={vr2.p_value:.4f}")
    if vr4 is not None:
        print(f"  VR(4) = {vr4.vr:.4f}  z_hom={vr4.z:+.4f}  p={vr4.p_value:.4f}   <- the gate uses q=4")
    if ac1 is not None:
        print(f"  AC(1) = {ac1:+.4f}   (iid se ~ {1.0/math.sqrt(len(rets)):.4f})")
    print("  NOTE: both VR readings are MEAN REVERSION (VR<1). That is the OPPOSITE")
    print("        of the 'downs continue' trade, so it is evidence AGAINST the lane,")
    print("        not for it. VR(2) survives Holm but points the wrong way.")
    gates: list[tuple[str, float]] = []
    if vr2 is not None and math.isfinite(vr2.p_value):
        gates.append(("vr2_homosked", vr2.p_value))
    if vr4 is not None and math.isfinite(vr4.p_value):
        gates.append(("vr4_homosked", vr4.p_value))
    if theta_is is not None and math.isfinite(theta_is.p_value):
        gates.append(("runs", theta_is.p_value))
    gates.append(("markov_dependence", rep.dependence_p))
    gates.append(("markov_economics", rep.economics_p))
    adj = holm_adjust(tuple(p for _, p in gates))
    for (name, raw), a in zip(gates, adj, strict=True):
        print(f"  {name:<20} raw={raw:.4f}  holm={a:.4f}  {'SIG' if a < 0.05 else '-'}")

    # ---------------- Task 1c: WHAT THE CI EXCLUDES --------------------------
    print("\n" + "=" * 78)
    print("TASK 1c -- what the 95% CI on P(D|D)-P(D|U) does and does not exclude")
    print("=" * 78)
    lo, hi = rep.edge_ci
    print(f"  observed diff = {rep.edge:+.4f}   95% CI = [{lo:+.4f},{hi:+.4f}]")
    print(f"  EXCLUDES  |diff| > {max(abs(lo), abs(hi)):.4f}  (~{max(abs(lo), abs(hi))*100:.1f}pp)")
    still = [x for x in (0.02, 0.03) if lo <= x <= hi]
    print(f"  does NOT exclude a +{still[0]*100:.0f}pp effect" if still else "  excludes +2pp too")

    # ---------------- end-to-end verdict ------------------------------------
    print("\n" + "=" * 78)
    print("END-TO-END VERDICT")
    print("=" * 78)
    for label, maker in (("taker", False), ("maker", True)):
        v = evaluate_gold_edge(series=GOLD_SERIES_15M, returns=rets, win_prob=rep.win_rate,
                               entry_price=0.50, settlement_delay_hours=1.0, is_maker=maker)
        print(f"[{label}] deployable={v.deployable}")
        for b in v.breaches:
            print("   -", b)


if __name__ == "__main__":
    main()
