"""Objective 1: leakage audit + strict OOS evaluation of the brain dataset.

Checks whether any feature (especially ``distance_from_strike_pct`` / ``close``)
leaks the settlement outcome, then trains on the first 70% chronological rows and
reports out-of-sample directional accuracy, Brier score and log-loss.
"""
import json
import math
import sqlite3
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent / "src"))

conn = sqlite3.connect("data/brain_dataset.db")
conn.row_factory = sqlite3.Row

# Join snapshots to outcomes (same window_id + asset + venue).
rows = conn.execute(
    """
    SELECT s.window_id, s.asset, s.venue, s.features_json, s.ts,
           s.raw_prob, s.calibrated_prob, s.market_mid,
           o.outcome
    FROM window_snapshots s
    JOIN window_outcomes o ON o.window_id = s.window_id
        AND o.asset = s.asset AND o.venue = s.venue
    WHERE s.features_json IS NOT NULL AND o.outcome IS NOT NULL
    ORDER BY s.ts ASC
    """
).fetchall()

print(f"total joined rows: {len(rows)}")

# ---- Leakage checks -------------------------------------------------------
# distance_from_strike_pct sign vs outcome (a settlement-price leak would be ~100%)
sign_matches = 0
n_with_dist = 0
feature_corr = {}
for r in rows:
    try:
        f = json.loads(r["features_json"])
    except (TypeError, ValueError):
        continue
    outcome = int(r["outcome"])
    dist = f.get("distance_from_strike_pct")
    if dist is not None:
        n_with_dist += 1
        # up (outcome 1) means price > strike => distance > 0
        if (float(dist) > 0) == (outcome == 1):
            sign_matches += 1

print(f"\n[LEAK CHECK] distance_from_strike_pct sign vs outcome: "
      f"{sign_matches}/{n_with_dist} = {sign_matches/n_with_dist:.1%} accurate")
print("  -> if this is ~100%, 'close' is the settlement price (LEAK). "
      "~55-60% means current price (legitimate).")

# ---- Build a clean feature set for OOS evaluation -------------------------
FEATURES = [
    "distance_from_strike_pct",
    "1m_return_bps",
    "btc_velocity_15s_bps",
    "exhaustion_flag",
    "realized_vol_15m",
    "realized_vol_60m",
]
data = []
for r in rows:
    try:
        f = json.loads(r["features_json"])
    except (TypeError, ValueError):
        continue
    feats = {k: float(f.get(k, 0.0) or 0.0) for k in FEATURES}
    feats["market_mid"] = float(r["market_mid"] or 0.5) if r["market_mid"] is not None else 0.5
    data.append({"window_id": r["window_id"], "features": feats, "outcome": int(r["outcome"])})

print(f"\nusable rows for model eval: {len(data)}")

# Chronological split (70/30).
data = sorted(data, key=lambda d: d["window_id"])
split = int(len(data) * 0.70)
train, test = data[:split], data[split:]
print(f"train rows: {len(train)}, test rows: {len(test)}")

# ---- Train a tiny logistic model on train only (plain SGD) ----------------
def sigmoid(z):
    return 1.0 / (1.0 + math.exp(-max(-50.0, min(50.0, z))))

# feature order fixed
ORDER = FEATURES + ["market_mid"]
w = {k: 0.0 for k in ORDER}
b = 0.0
LR = 0.01
for _epoch in range(12):
    for d in train:
        x = [d["features"][k] for k in ORDER]
        z = b + sum(w[k] * x[i] for i, k in enumerate(ORDER))
        p = sigmoid(z)
        err = p - d["outcome"]
        for i, k in enumerate(ORDER):
            w[k] -= LR * err * x[i]
        b -= LR * err

def prob(d):
    x = [d["features"][k] for k in ORDER]
    z = b + sum(w[k] * x[i] for i, k in enumerate(ORDER))
    return sigmoid(z)

# ---- OOS metrics ----------------------------------------------------------
correct = 0
brier = 0.0
logloss = 0.0
for d in test:
    p = prob(d)
    pred = 1 if p >= 0.5 else 0
    if pred == d["outcome"]:
        correct += 1
    brier += (p - d["outcome"]) ** 2
    logloss += -(d["outcome"] * math.log(max(p, 1e-9)) + (1 - d["outcome"]) * math.log(max(1 - p, 1e-9)))

n = len(test)
acc = correct / n
brier = brier / n
logloss = logloss / n
print(f"\n=== OOS RESULTS (strict chronological 70/30) ===")
print(f"directional accuracy: {acc:.1%}")
print(f"Brier score:          {brier:.4f}  (market_mid baseline Brier: "
      f"{sum((d['features']['market_mid'] - d['outcome'])**2 for d in test)/n:.4f})")
print(f"log-loss:             {logloss:.4f}")
print(f"\nmean |prob - 0.5| (confidence spread): "
      f"{sum(abs(prob(d)-0.5) for d in test)/n:.4f}")
