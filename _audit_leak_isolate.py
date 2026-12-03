"""Follow-up: isolate leaked features + measure TRUE OOS accuracy without them."""
import json
import math
import sqlite3
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent / "src"))

conn = sqlite3.connect("data/brain_dataset.db")
conn.row_factory = sqlite3.Row
rows = conn.execute(
    """
    SELECT s.window_id, s.asset, s.venue, s.features_json, s.ts, s.market_mid, o.outcome
    FROM window_snapshots s
    JOIN window_outcomes o ON o.window_id = s.window_id AND o.asset = s.asset AND o.venue = s.venue
    WHERE s.features_json IS NOT NULL AND o.outcome IS NOT NULL
    ORDER BY s.ts ASC
    """
).fetchall()

# For each numeric feature, compute sign-match vs outcome (a leak shows ~100% or ~0%).
print("=== per-feature sign/outcome agreement (leak probe) ===")
feat_agree = {}
feat_n = {}
for r in rows:
    f = json.loads(r["features_json"])
    outcome = int(r["outcome"])
    for k, v in f.items():
        if k in ("strike", "close") or not isinstance(v, (int, float)):
            continue
        feat_n[k] = feat_n.get(k, 0) + 1
        # for directional features, sign>0 should agree with outcome==1
        if (float(v) > 0) == (outcome == 1):
            feat_agree[k] = feat_agree.get(k, 0) + 1

for k in sorted(feat_n):
    rate = feat_agree.get(k, 0) / feat_n[k]
    flag = "  <-- LEAK" if rate > 0.9 or rate < 0.1 else ""
    print(f"  {k:24s} n={feat_n[k]:6d}  agreement={rate:6.1%}{flag}")

# --- TRUE OOS: use ONLY non-leaked features --------------------------------
# (distance_from_strike_pct, close, and anything >90% agreement are excluded)
CLEAN = [
    "1m_return_bps",
    "btc_velocity_15s_bps",
    "exhaustion_flag",
    "realized_vol_15m",
    "realized_vol_60m",
]

data = []
for r in rows:
    f = json.loads(r["features_json"])
    feats = {k: float(f.get(k, 0.0) or 0.0) for k in CLEAN}
    feats["market_mid"] = float(r["market_mid"] or 0.5) if r["market_mid"] is not None else 0.5
    data.append({"window_id": r["window_id"], "features": feats, "outcome": int(r["outcome"])})

data.sort(key=lambda d: d["window_id"])
split = int(len(data) * 0.70)
train, test = data[:split], data[split:]

def sigmoid(z):
    return 1.0 / (1.0 + math.exp(-max(-50.0, min(50.0, z))))

ORDER = CLEAN + ["market_mid"]
w = {k: 0.0 for k in ORDER}
b = 0.0
for _e in range(12):
    for d in train:
        x = [d["features"][k] for k in ORDER]
        z = b + sum(w[k] * x[i] for i, k in enumerate(ORDER))
        p = sigmoid(z)
        e = p - d["outcome"]
        for i, k in enumerate(ORDER):
            w[k] -= 0.01 * e * x[i]
        b -= 0.01 * e

def prob(d):
    x = [d["features"][k] for k in ORDER]
    return sigmoid(b + sum(w[k] * x[i] for i, k in enumerate(ORDER)))

correct = sum(1 for d in test if (prob(d) >= 0.5) == d["outcome"])
brier = sum((prob(d) - d["outcome"]) ** 2 for d in test) / len(test)
mkt_brier = sum((d["features"]["market_mid"] - d["outcome"]) ** 2 for d in test) / len(test)
ll = sum(-(d["outcome"] * math.log(max(prob(d), 1e-9)) + (1 - d["outcome"]) * math.log(max(1 - prob(d), 1e-9))) for d in test) / len(test)

print(f"\n=== TRUE OOS (NO leaked features; chronological 70/30) ===")
print(f"directional accuracy: {correct/len(test):.1%}")
print(f"Brier score:          {brier:.4f}  (market_mid baseline {mkt_brier:.4f})")
print(f"log-loss:             {ll:.4f}")
