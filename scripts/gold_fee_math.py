"""Task A -- Kalshi fee math for KXGOLD15M.

Source (VERIFIED): https://kalshi.com/docs/kalshi-fee-schedule.pdf ,
"Last updated and effective: July 7, 2026".

    General (taker): fees = roundup(M * 0.07   * C * P * (1-P))   M default 1
    Maker:           fees = roundup(M * 0.0175 * C * P * (1-P))   M default 0
    roundup -> the fee + positionCost is rounded up to the next cent.

KXGOLD15M is NOT one of the 87 tickers in the non-standard table, and the
series object reports fee_type="quadratic", fee_multiplier=1 with an empty
/series/fee_changes response -> the GENERAL schedule applies: taker M=1,
maker M=0 (i.e. no maker fee).

Economics: buying YES at P, the fee f is charged in every outcome, so
    EV = q * (1-P-f) - (1-q) * (P+f) = q - P - f
    breakeven q* = P + f.
"""
from __future__ import annotations

import math

EPS = 1e-9


def taker_fee(price: float, contracts: int, multiplier: float = 1.0) -> float:
    """Exact taker fee in dollars (round up so fee+cost lands on a whole cent)."""
    raw = multiplier * 0.07 * contracts * price * (1.0 - price)
    return math.ceil(raw * 100.0 - EPS) / 100.0


def maker_fee(price: float, contracts: int, multiplier: float = 0.0) -> float:
    """Exact maker fee in dollars. Multiplier defaults to 0 -> fee is 0."""
    raw = multiplier * 0.0175 * contracts * price * (1.0 - price)
    return math.ceil(raw * 100.0 - EPS) / 100.0


def breakeven_prob(price: float, fee_total: float, contracts: int) -> float:
    return price + fee_total / contracts


def main() -> None:
    print("=" * 78)
    print("TASK A -- KXGOLD15M taker fees (general schedule, M=1)")
    print("=" * 78)
    print(
        f"{'price':>6} | {'C=1 fee':>8} {'be':>7} | {'C=10 fee':>9} {'be':>7}"
        f" | {'C=100 fee':>10} {'be':>7}"
    )

    checks = {(0.20, 100): 1.12, (0.35, 100): 1.60, (0.50, 100): 1.75}
    for p in (0.20, 0.35, 0.50):
        cells = []
        for c in (1, 10, 100):
            f = taker_fee(p, c)
            cells.append(f"{f:>8.4f} {breakeven_prob(p, f, c):>7.4f}")
        print(f"{p:>6.2f} | " + " | ".join(cells))

    print("\npublished general table cross-check (100 contracts):")
    for (p, c), expected in checks.items():
        got = taker_fee(p, c)
        flag = "OK" if abs(got - expected) < 1e-9 else "MISMATCH"
        print(f"  p={p:.2f} C={c}: computed={got:.2f} published={expected:.2f} {flag}")

    print(f"\n1-contract fee at p=0.50 -> ${taker_fee(0.50, 1):.2f}  (task's stated '50c = 2c' example)")

    print("\n" + "=" * 78)
    print("TASK A -- maker fees (general schedule, M=0 -> zero fee)")
    print("=" * 78)
    for p in (0.20, 0.35, 0.50):
        for c in (1, 10, 100):
            assert maker_fee(p, c) == 0.0
        print(f"  p={p:.2f}: maker fee = $0.00 for C in (1,10,100) -> breakeven = {p:.2f}")
    print("  (a NON-zero maker fee would need M_maker=1 -> 0.0175; see below)")

    print("\nhypothetical maker fee if KXGOLD15M had M_maker=1 (it does NOT):")
    for p in (0.20, 0.35, 0.50):
        f = maker_fee(p, 1, multiplier=1.0)
        print(f"  p={p:.2f} C=1 -> ${f:.2f}, breakeven={breakeven_prob(p, f, 1):.4f}")

    print("\n" + "=" * 78)
    print("TASK A -- breakeven edge vs the observed KXGOLD15M down-persistence")
    print("=" * 78)
    observed_dd = 0.5122  # Section 1, N=2212 down-states (see gold_audit_section1.py)
    for p, c in ((0.50, 1), (0.50, 10), (0.50, 100)):
        f = taker_fee(p, c)
        be = breakeven_prob(p, f, c)
        print(f"  buy YES @ {p:.2f} x{c}: fee/contract=${f/c:.5f}  breakeven q*={be:.4f}  "
              f"observed={observed_dd:.4f}  edge={observed_dd-be:+.5f}  "
              f"{'PROFITABLE' if observed_dd > be else 'LOSS'}")
    for p in (0.50,):
        print(f"  maker (fee=0) @ {p:.2f}: breakeven q*={p:.4f}  observed={observed_dd:.4f}  "
              f"edge={observed_dd-p:+.5f}  {'PROFITABLE' if observed_dd > p else 'LOSS'}")


if __name__ == "__main__":
    main()
