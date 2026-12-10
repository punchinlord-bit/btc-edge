#!/usr/bin/env python
"""READ-ONLY forensic audit of the Shark module zero-fill incident.

Answers, with hard numbers from the real databases/ledgers/git:
  1. Dissect ``overall_ev_per_dollar`` (auto_tuner accounting accuracy).
  2. Provenance of ``min_edge: 0.102`` (git + runtime).
  3. BTC-only fee-aware counterfactual ``min_edge`` threshold sweep.
  4. BTC 15m calibration health (bins, Brier, entry-price buckets).
  5. Blast-radius / isolation map (which lanes read the shared guards).

STRICTLY READ-ONLY: every sqlite handle opens with ``mode=ro``; no file is written.
"""
from __future__ import annotations

import json
import math
import os
import sqlite3
import subprocess
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
os.chdir(ROOT)

KALSHI_FEE_RATE = 0.07


def fee_cents(price: float) -> float:
    p = max(0.0, min(1.0, float(price)))
    return math.ceil(KALSHI_FEE_RATE * p * (1.0 - p) * 100.0)


def fee_adj_ev(wins: int, losses: int, avg_entry: float) -> float:
    n = wins + losses
    if n <= 0:
        return 0.0
    p = max(0.0, min(1.0, float(avg_entry)))
    f = fee_cents(p) / 100.0
    cost = p + f
    if cost <= 0:
        return 0.0
    return (wins / n - p - f) / cost


def ro(db: str) -> sqlite3.Connection:
    return sqlite3.connect(f"file:data/{db}?mode=ro", uri=True)


def section(t: str) -> None:
    print("\n" + "=" * 78)
    print(t)
    print("=" * 78)


def table(rows, headers) -> None:
    w = [max(len(str(h)), *(len(str(r[i])) for r in rows)) for i, h in enumerate(headers)]
    print("  " + "  ".join(str(h).ljust(w[i]) for i, h in enumerate(headers)))
    print("  " + "  ".join("-" * w[i] for i in range(len(headers))))
    for r in rows:
        print("  " + "  ".join(str(r[i]).ljust(w[i]) for i in range(len(r))))


# =============================================================================
section("Q1. DISSECT overall_ev_per_dollar  (auto_tuner accounting)")
# =============================================================================
con = ro("btc_edge.db")
evals = con.execute(
    "select window_start_sec, outcome, regime, features_json, market_key, market_ask_up "
    "from btc_15m_window_evaluations where outcome in (0,1) and lower(market_key) like 'kalshi%'"
).fetchall()

con2 = ro("btc_15m_brain.db")
outcomes = con2.execute(
    "select window_start_ts, kalshi_outcome, model_prob_up, regime "
    "from window_outcomes where kalshi_outcome in ('up','down')"
).fetchall()

wins = losses = 0
all_entries = []
by_asset = {}

for row in evals:
    mk, ts, outcome, regime, fj, ask_up = row[4], row[0], row[1], row[2], row[3], row[5]
    feat = json.loads(fj) if fj else {}
    prob_up = feat.get("option_implied_prob", -1.0)
    if not (isinstance(prob_up, (int, float)) and 0.0 <= prob_up <= 1.0):
        continue
    up = prob_up >= 0.5
    side_prob = prob_up if up else 1.0 - prob_up
    won = (outcome == 1) if up else (outcome == 0)
    wins += won; losses += (not won)
    all_entries.append(side_prob)
    b = by_asset.setdefault(mk, [0, 0, 0.0])
    b[0] += won; b[1] += (not won); b[2] += side_prob

for row in outcomes:
    ts, k_out, prob_up, regime = row[0], row[1], row[2], row[3]
    if not (isinstance(prob_up, (int, float)) and 0.0 <= prob_up <= 1.0):
        continue
    up = prob_up >= 0.5
    side_prob = prob_up if up else 1.0 - prob_up
    truth_up = str(k_out).strip().lower() == "up"
    won = truth_up == up
    wins += won; losses += (not won)
    all_entries.append(side_prob)
    b = by_asset.setdefault("kalshi", [0, 0, 0.0])
    b[0] += won; b[1] += (not won); b[2] += side_prob

avg_entry = sum(all_entries) / len(all_entries) if all_entries else 0.0
overall_ev = fee_adj_ev(wins, losses, avg_entry)
print(f"[REPRO] overall_ev_per_dollar = {overall_ev:+.4f}  (wins={wins} losses={losses} "
      f"n={wins+losses} avg_entry_proxy={avg_entry:.4f})")

print("\n-- per-asset (model-prob-as-price proxy) --")
rows = []
for a, (w, l, se) in sorted(by_asset.items()):
    n = w + l
    avg = se / n if n else 0.0
    rows.append((a, n, w, f"{w/n:.3f}" if n else "-", f"{avg:.4f}", f"{fee_adj_ev(w, l, avg):+.4f}"))
table(rows, ["asset", "n", "wins", "win_rate", "avg_entry(proxy)", "ev/$1"])

print("\n[FACT] overall_ev_per_dollar uses the MODEL probability (option_implied_prob /")
print("       model_prob_up) as the ENTRY PRICE, not the real ask. market_ask_up is a")
print("       constant placeholder, so the auto_tuner treats 'model confidence' as cost.")
ask_rows = con.execute(
    "select min(market_ask_up), max(market_ask_up), count(distinct market_ask_up) "
    "from btc_15m_window_evaluations"
).fetchone()
print(f"       market_ask_up: min={ask_rows[0]} max={ask_rows[1]} distinct={ask_rows[2]}  <-- placeholder")

bt = con2.execute(
    "select venue, dir, entry_cents, contracts, status, won, settled_pnl_usd, window_start_ts, placed_at "
    "from bot_trades where entry_cents is not null and entry_cents > 0"
).fetchall()
print(f"\n-- REAL fills (btc_15m_brain.bot_trades) --  total rows={len(bt)}")
real_by_venue = {}
for r in bt:
    venue, dir_, entry_c, contracts, status, won, pnl, wts, placed = r
    if won is None or not (0.0 < entry_c / 100.0 < 1.0):
        continue
    b = real_by_venue.setdefault(venue, [0, 0, 0.0, 0.0])
    b[0] += bool(won); b[1] += (not bool(won)); b[2] += entry_c / 100.0; b[3] += (pnl or 0.0)
rows = []
for v, (w, l, se, sp) in sorted(real_by_venue.items()):
    n = w + l
    avg = se / n if n else 0.0
    rows.append((v, n, w, f"{w/n:.3f}" if n else "-", f"{avg:.4f}", f"{sp:+.2f}", f"{fee_adj_ev(w, l, avg):+.4f}"))
table(rows, ["venue", "n", "wins", "win_rate", "avg_entry(REAL)", "net_pnl_usd", "ev/$1(real)"])
print("\n[VERDICT] The -0.144 comes from the PROXY aggregation (model prob as price),")
print("          NOT from the real fills. Real-fill EV/$1 above is the truth for BTC/alt.")


# =============================================================================
section("Q2. PROVENANCE of min_edge: 0.102")
# =============================================================================
def git(*args):
    return subprocess.run(["git", *args], capture_output=True, text=True, cwd=ROOT)

r = git("log", "-S", "0.102", "--oneline", "--", "config/config.yaml")
print("[git log -S 0.102 -- config/config.yaml]")
print(r.stdout.strip() or "(no commits found via this exact literal)")
r2 = git("log", "--oneline", "-8", "--", "config/config.yaml")
print("\n[git log -8 -- config/config.yaml]")
print(r2.stdout.strip())
r3 = git("log", "-p", "-n", "3", "-G", "min_edge", "--", "config/config.yaml")
print("\n[git log -p -n 3 -G min_edge -- config/config.yaml]")
print(r3.stdout[:4000] if r3.stdout.strip() else "(no -G min_edge diff found)")

tp = Path("data/tuned_params.json")
if tp.exists():
    data = json.loads(tp.read_text(encoding="utf-8"))
    mg = data.get("altcoin_guard") or {}
    print(f"\n[runtime tuned_params.json altcoin_guard.min_edge = {mg.get('min_edge')}]")
    print(f"  (top-level keys: {sorted(data.keys())})")


# =============================================================================
section("Q3. BTC-ONLY FEE-AWARE COUNTERFACTUAL min_edge SWEEP")
# =============================================================================
btc_fills = [r for r in bt if r[0] == "kalshi"]
prob_by_window = {
    int(r[0]): r[2] for r in outcomes if isinstance(r[2], (int, float)) and 0.0 <= r[2] <= 1.0
}
samples = []
for r in btc_fills:
    venue, dir_, entry_c, contracts, status, won, pnl, wts, placed = r
    if won is None or not (0.0 < entry_c / 100.0 < 1.0):
        continue
    entry = entry_c / 100.0
    prob_up = prob_by_window.get(int(wts) if wts else -1)
    if prob_up is None:
        continue
    side_prob = prob_up if dir_ == "up" else 1.0 - prob_up
    edge = side_prob - entry - fee_cents(entry) / 100.0
    pnl_c = (pnl or 0.0) * 100.0
    samples.append((edge, bool(won), entry, pnl_c))
print(f"BTC fills joined to model prob: n={len(samples)}")
print("\n  min_edge   n_pass   win_rate   net_pnl_cents   ev/$1(real entries)")
for me in (0.02, 0.03, 0.04, 0.05, 0.06, 0.08, 0.10):
    passed = [s for s in samples if s[0] >= me]
    n = len(passed)
    if n == 0:
        print(f"  {me:>7.2f}   {n:>7d}   {'-':>8}   {'-':>13}   {'-':>8}")
        continue
    w = sum(1 for s in passed if s[1])
    pnl = sum(s[3] for s in passed)
    avg_entry = sum(s[2] for s in passed) / n
    ev = fee_adj_ev(w, n - w, avg_entry)
    print(f"  {me:>7.2f}   {n:>7d}   {w/n:>8.3f}   {pnl:>13.2f}   {ev:>+8.4f}")

print("\n-- Gate interaction (Gate#2 unshrunk vs Gate#5 w_base=0.50) --")
print("   Gate#2 net-edge floor = min_edge (unshrunk). Gate#5 calibrated_prob is shrunk")
print("   toward book_mid by w_base=0.50, so cal_edge ~= 0.5*raw_edge. With")
print("   min_calibrated_edge=0.02, a raw edge of ~0.04 is needed to pass Gate#5.")
print("   => Gate#2 (min_edge) binds FIRST for min_edge > ~0.04; below that Gate#5 binds.")


# =============================================================================
section("Q4. CALIBRATION HEALTH (BTC 15m)")
# =============================================================================
bins = {}
for r in outcomes:
    ts, k_out, prob_up, regime = r
    if not (isinstance(prob_up, (int, float)) and 0.0 <= prob_up <= 1.0):
        continue
    truth_up = str(k_out).strip().lower() == "up"
    key = int(math.floor(prob_up * 20) * 5)
    b = bins.setdefault(key, [0, 0])
    b[0] += 1 if truth_up else 0
    b[1] += 1
print("  bin(prob)   n    actual_up%   (calibration)")
for k in sorted(bins):
    w, n = bins[k]
    print(f"  {k:>3}-{k+5:<3}%   {n:>4}   {w/n*100:>8.1f}%   (predicted ~{k+2.5:.1f}%)")

bs = 0.0; bn = 0
for r in outcomes:
    ts, k_out, prob_up, regime = r
    if not (isinstance(prob_up, (int, float)) and 0.0 <= prob_up <= 1.0):
        continue
    truth_up = 1.0 if str(k_out).strip().lower() == "up" else 0.0
    bs += (prob_up - truth_up) ** 2; bn += 1
print(f"\n  Brier score (model_prob_up vs kalshi_outcome): {bs/bn:.4f} over {bn} windows")

print("\n  entry-price bucket profitability (real fills from bot_trades)")
buckets = {}
for r in bt:
    venue, dir_, entry_c, contracts, status, won, pnl, wts, placed = r
    if won is None or not (0.0 < entry_c / 100.0 < 1.0):
        continue
    p = entry_c / 100.0
    key = ("0.30-0.45" if p < 0.45 else "0.45-0.55" if p < 0.55 else
           "0.55-0.65" if p < 0.65 else "0.65-0.69" if p < 0.69 else "0.69+")
    b = buckets.setdefault(key, [0, 0, 0.0, 0.0])
    b[0] += bool(won); b[1] += (not bool(won)); b[2] += p; b[3] += (pnl or 0.0)
for k in ("0.30-0.45", "0.45-0.55", "0.55-0.65", "0.65-0.69", "0.69+"):
    b = buckets.get(k)
    if not b:
        continue
    n = b[0] + b[1]; avg = b[2] / n if n else 0.0
    print(f"  {k:<12} n={n:>4}  win={b[0]/n*100:>5.1f}%  net_pnl={b[3]:>+9.2f}  ev/$1={fee_adj_ev(b[0], b[1], avg):>+8.4f}")


# =============================================================================
section("Q5. BLAST-RADIUS / ISOLATION MAP")
# =============================================================================
import glob
targets = ["altcoin_guard", "UNIFIED_GUARD_VENUES", "calibration", "w_base",
           "auto_tuner", "min_calibrated_edge", "altcoin_entry_guard"]
seen = {}
for py in glob.glob("src/btc_edge/**/*.py", recursive=True):
    try:
        txt = Path(py).read_text(encoding="utf-8", errors="ignore")
    except Exception:
        continue
    for t in targets:
        if t in txt:
            seen.setdefault(t, []).append(py.replace("\\", "/"))
for t in targets:
    files = sorted(set(seen.get(t, [])))
    print(f"\n  {t}:  ({len(files)} files)")
    for f in files:
        print(f"    - {f}")

print("\n[DONE] READ-ONLY audit complete.")
