"""Section 1 audit: rebuild the KXGOLD15M chain from Kalshi's own settlement
records and run the gate statistics (Tasks B, C, D, E).

Ground truth: each settled market publishes ``expiration_value`` (the Pyth
close Kalshi determined) and ``floor_strike`` (the reference close).  The
chain identity ``expiration_value(i) == floor_strike(i+1)`` means
r_i = expiration_value(i) - expiration_value(i-1) is exactly the signed move
of the underlying across consecutive 15-minute windows.
"""
from __future__ import annotations

import datetime as dt
import json
import math
from collections import Counter
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
MARKETS = ROOT / "data" / "gold_settled_markets.json"

SESSION_BOUNDS_UTC = [
    (0, 7, "asia"), (7, 12, "london"), (12, 16, "overlap"),
    (16, 21, "ny"), (21, 24, "late"),
]


def session_of(hour_utc: int) -> str:
    for lo, hi, name in SESSION_BOUNDS_UTC:
        if lo <= hour_utc < hi:
            return name
    return "late"


def load_rows() -> list[dict]:
    raw = json.loads(MARKETS.read_text(encoding="utf-8"))
    rows = []
    for m in raw:
        ev, fs = m.get("expiration_value"), m.get("floor_strike")
        if ev in (None, "") or fs in (None, ""):
            continue
        rows.append({
            "ticker": m["ticker"],
            "close": dt.datetime.fromisoformat(m["close_time"].replace("Z", "+00:00")),
            "open": dt.datetime.fromisoformat(m["open_time"].replace("Z", "+00:00")),
            "expiration_value": float(ev),
            "floor_strike": float(fs),
            "result": m.get("result"),
        })
    rows.sort(key=lambda r: r["close"])
    return rows


def build_obs(rows: list[dict]) -> list[dict]:
    obs = []
    for a, b in zip(rows, rows[1:], strict=False):
        if (b["close"] - a["close"]).total_seconds() != 900:
            continue
        r = b["expiration_value"] - a["expiration_value"]
        obs.append({
            "ticker": b["ticker"], "close": b["close"],
            "ref": a["expiration_value"], "settle": b["expiration_value"],
            "ret": r, "sign": 1 if r > 0 else (-1 if r < 0 else 0),
            "result": b["result"], "session": session_of(b["close"].hour),
            "dow": b["close"].strftime("%a"),
        })
    return obs


def fisher_exact_2x2(a: int, b: int, c: int, d: int) -> float:
    def lf(n: int) -> float:
        return math.lgamma(n + 1)

    def pr(a_: int, b_: int, c_: int, d_: int) -> float:
        n = a_ + b_ + c_ + d_
        return math.exp(
            lf(a_ + b_) + lf(c_ + d_) + lf(a_ + c_) + lf(b_ + d_)
            - lf(n) - lf(a_) - lf(b_) - lf(c_) - lf(d_)
        )

    r1, r2, c1 = a + b, c + d, a + c
    p_obs = pr(a, b, c, d)
    tot = 0.0
    for x in range(max(0, c1 - r2), min(r1, c1) + 1):
        p = pr(x, r1 - x, c1 - x, r2 - (c1 - x))
        if p <= p_obs + 1e-12:
            tot += p
    return min(1.0, tot)


def runs_test(signs: list[int]) -> dict:
    s = [x for x in signs if x != 0]
    n1, n2 = s.count(1), s.count(-1)
    n = n1 + n2
    if n1 < 1 or n2 < 1:
        return {"n": n, "runs": 0, "z": float("nan"), "p": float("nan")}
    runs = 1 + sum(1 for i in range(1, n) if s[i] != s[i - 1])
    mu = (2.0 * n1 * n2) / n + 1
    var = (2.0 * n1 * n2 * (2 * n1 * n2 - n)) / (n * n * (n - 1))
    z = (runs - mu) / math.sqrt(var) if var > 0 else float("nan")
    return {"n": n, "n_up": n1, "n_dn": n2, "runs": runs, "exp_runs": mu,
            "z": z, "p": math.erfc(abs(z) / math.sqrt(2))}


def lo_mackinlay_vr(returns: list[float], q: int = 2) -> dict:
    """VR(q); z_homosked (M1) and heteroskedasticity-robust z* (M2)."""
    n = len(returns)
    mu = sum(returns) / n
    dev = [x - mu for x in returns]
    ss = sum(d * d for d in dev)
    var1 = ss / (n - 1)
    agg = [sum(returns[i:i + q]) for i in range(n - q + 1)]
    m = q * (n - q + 1) * (1 - q / n)
    varq = sum((x - q * mu) ** 2 for x in agg) / m
    vr = varq / var1 if var1 > 0 else float("nan")
    z_h = math.sqrt(n) * (vr - 1) / math.sqrt(2 * (q - 1)) if q > 1 else float("nan")
    delta = 0.0
    for j in range(1, q):
        num = sum((dev[t] ** 2) * (dev[t - j] ** 2) for t in range(j, n))
        dj = (n * num) / (ss * ss) if ss else 0.0
        delta += ((2.0 * (q - j) / q) ** 2) * dj
    z_star = math.sqrt(n) * (vr - 1) / math.sqrt(delta) if delta > 0 else float("nan")
    return {"n": n, "q": q, "vr": vr, "z_homosked": z_h, "z_star": z_star,
            "p_star": math.erfc(abs(z_star) / math.sqrt(2)) if z_star == z_star else float("nan")}


def binom_two_sided(k: int, n: int, p: float = 0.5) -> float:
    if n == 0:
        return float("nan")
    lg = math.lgamma
    lp = [lg(n + 1) - lg(i + 1) - lg(n - i + 1) + i * math.log(p) + (n - i) * math.log(1 - p)
          for i in range(n + 1)]
    obs = lp[k]
    return min(1.0, sum(math.exp(x) for x in lp if x <= obs + 1e-12))


def markov_gate(obs: list[dict]) -> dict:
    seq = [o["sign"] for o in obs if o["sign"] != 0]
    dd = du = ud = uu = 0
    for a, b in zip(seq, seq[1:], strict=False):
        if a < 0 and b < 0:
            dd += 1
        elif a < 0 and b > 0:
            du += 1
        elif a > 0 and b < 0:
            ud += 1
        else:
            uu += 1
    p_dd = dd / (dd + du) if (dd + du) else float("nan")
    p_du = ud / (ud + uu) if (ud + uu) else float("nan")
    return {"p_down_given_down": p_dd, "p_down_given_up": p_du,
            "n_down": dd + du, "n_up": ud + uu,
            "fisher_p": fisher_exact_2x2(dd, du, ud, uu),
            "table": {"DD": dd, "DU": du, "UD": ud, "UU": uu}}


def power_two_prop(p1: float, p2: float, n1: int, n2: int) -> float:
    if n1 <= 0 or n2 <= 0 or not (0 < p1 < 1) or not (0 < p2 < 1):
        return float("nan")
    pbar = (p1 * n1 + p2 * n2) / (n1 + n2)
    se0 = math.sqrt(pbar * (1 - pbar) * (1 / n1 + 1 / n2))
    se1 = math.sqrt(p1 * (1 - p1) / n1 + p2 * (1 - p2) / n2)
    if se0 == 0 or se1 == 0:
        return float("nan")
    zc, dlt = 1.959963985, abs(p1 - p2)
    return 1 - (0.5 * math.erfc((zc * se0 - dlt) / (se1 * math.sqrt(2)))
                + 0.5 * math.erfc((zc * se0 + dlt) / (se1 * math.sqrt(2))))


def min_detectable_effect(n1: int, n2: int, p0: float = 0.5, power: float = 0.8) -> float:
    zb = 0.8416212336 if power >= 0.8 else 0.5244005127
    se0 = math.sqrt(p0 * (1 - p0) * (1 / n1 + 1 / n2))
    return (1.959963985 + zb) * se0




def bachelier_digital(z: float) -> float:
    """Driftless Bachelier digital: P(S_T >= K) = Phi(z), z=(S-K)/(sigma*sqrt(tau))."""
    return 0.5 * math.erfc(-z / math.sqrt(2))


def main() -> None:
    rows = load_rows()
    obs = build_obs(rows)
    print("=" * 78)
    print("TASK B/C -- KXGOLD15M chain rebuilt from Kalshi settlement records")
    print("=" * 78)
    n = len(obs)
    print(f"settled markets with ev & fs : {len(rows)}")
    print(f"consecutive 900s windows     : {n}")
    print(f"span                         : {rows[0]['close']:%Y-%m-%d} .. {rows[-1]['close']:%Y-%m-%d}")
    ok = sum(1 for o in obs if ("yes" if o["ret"] >= 0 else "no") == o["result"])
    print(f"rebuilt outcome == result    : {ok}/{n} = {ok/n:.4%}")
    ups = sum(1 for o in obs if o["sign"] > 0)
    dns = sum(1 for o in obs if o["sign"] < 0)
    ties = sum(1 for o in obs if o["sign"] == 0)
    print(f"up {ups} ({ups/n:.4%})  down {dns} ({dns/n:.4%})  tie {ties} ({ties/n:.4%})")
    print(f"exact binom p (ups vs .5)    : {binom_two_sided(ups, ups + dns):.6f}")

    print("\n--- session frequency / tie rate ---")
    by: dict[str, Counter] = {}
    for o in obs:
        by.setdefault(o["session"], Counter())["u" if o["sign"] > 0 else ("d" if o["sign"] < 0 else "t")] += 1
    for s in ("asia", "london", "overlap", "ny", "late"):
        c = by.get(s, Counter())
        tot = sum(c.values())
        if tot:
            print(
                f"  {s:<8} n={tot:<5} tie={c['t']:<3} ({c['t']/tot:.2%})"
                f"  P(up|non-tie)={c['u']/max(tot-c['t'],1):.4f}"
            )
    print("\n--- day of week ---")
    for d in ("Mon", "Tue", "Wed", "Thu", "Fri", "Sat", "Sun"):
        tot = sum(1 for o in obs if o["dow"] == d)
        if tot:
            print(f"  {d} n={tot}")

    print("\n" + "=" * 78)
    print("TASK D -- gate statistics")
    print("=" * 78)
    gates: list[tuple[str, float]] = []
    mk = markov_gate(obs)
    print(f"G1 Markov  P(D|D)={mk['p_down_given_down']:.4f}  P(D|U)={mk['p_down_given_up']:.4f}"
          f"  diff={mk['p_down_given_down']-mk['p_down_given_up']:+.4f}")
    print(f"           table={mk['table']}  Fisher p={mk['fisher_p']:.4f}")
    gates.append(("markov_DD_vs_DU", mk["fisher_p"]))
    rt = runs_test([o["sign"] for o in obs])
    print(f"G2 Runs    runs={rt['runs']} exp={rt['exp_runs']:.1f} z={rt['z']:+.3f} p={rt['p']:.4f}")
    gates.append(("runs_test", rt["p"]))
    rets = [o["ret"] for o in obs]
    for q in (2, 4):
        vr = lo_mackinlay_vr(rets, q)
        print(
            f"G3 VR({q})   VR={vr['vr']:.4f} z_hom={vr['z_homosked']:+.3f}"
            f" z*={vr['z_star']:+.3f} p*={vr['p_star']:.4f}"
        )
        gates.append((f"vr{q}_robust", vr["p_star"]))

    print("\n--- Holm correction over all gates tried ---")
    ordered = sorted(gates, key=lambda kv: kv[1])
    m = len(ordered)
    for i, (name, p) in enumerate(ordered):
        adj = min(1.0, p * (m - i))
        print(f"  {name:<18} raw={p:.4f}  holm={adj:.4f}  {'SIG' if adj < 0.05 else '-'}")

    pw = power_two_prop(mk["p_down_given_down"], mk["p_down_given_up"], mk["n_down"], mk["n_up"])
    mde = min_detectable_effect(mk["n_down"], mk["n_up"])
    print(f"\npower for observed Markov effect : {pw:.4f}")
    print(f"min detectable |P(D|D)-P(D|U)|   : {mde:.4f} (n1={mk['n_down']}, n2={mk['n_up']})")

    cut = int(len(obs) * 0.6)
    print("\n--- chronological 60/40 split ---")
    for label, part in (("FIT 60%", obs[:cut]), ("OOS 40%", obs[cut:])):
        m2 = markov_gate(part)
        vr2 = lo_mackinlay_vr([o["ret"] for o in part], 2)
        print(f"  {label:<8} n={len(part):<5} P(D|D)={m2['p_down_given_down']:.4f} "
              f"P(D|U)={m2['p_down_given_up']:.4f} fisher={m2['fisher_p']:.4f}"
              f" VR2={vr2['vr']:.4f} z*={vr2['z_star']:+.3f}")

    mean = sum(rets) / len(rets)
    sd = math.sqrt(sum((x - mean) ** 2 for x in rets) / (len(rets) - 1))
    print(f"\nper-15m move sd = {sd:.4f} USD (mean {mean:+.4f})  [Bachelier sigma]")
    print("--- Bachelier digital fair value vs elapsed ---")
    print("      z=-1.0  z=-0.5  z=0.0   z=+0.5  z=+1.0")
    for frac, label in ((0.0, "tau=15m "), (0.5, "tau=7.5m"), (0.9, "tau=1.5m")):
        rem = math.sqrt(max(1 - frac, 1e-9))
        vals = "  ".join(f"{bachelier_digital(zz/rem):.4f}" for zz in (-1, -.5, 0, .5, 1))
        print(f"  {label} {vals}")

    (ROOT / "data" / "gold_section1_stats.json").write_text(
        json.dumps({"n_obs": n, "ups": ups, "downs": dns, "ties": ties, "markov": mk,
                    "runs": rt, "gates": gates, "power_observed": pw, "mde": mde, "oos_cut": cut},
                   indent=2), encoding="utf-8")
    print("\nwrote data/gold_section1_stats.json")


if __name__ == "__main__":
    main()

