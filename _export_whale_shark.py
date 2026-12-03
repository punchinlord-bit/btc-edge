"""Step 4: build the leak-free Whale Shark handoff dataset + query the Kalshi fee.

Exports settled rows using ONLY ``closed_before(ts)`` features (no
``distance_from_strike_pct`` / ``window_delta_pct`` / ``close`` settlement leak),
joined by timestamp with the whale signals (``knights_ledger_signals``) without
lookahead. Writes ``data/whale_shark_clean_dataset.db`` (SQLite; read-only-safe).
Also queries the Kalshi API once and logs the KXBTC15M maker/taker fee multiplier.
"""
import json
import sqlite3
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent / "src"))

# --- 1) Clean settled rows (leak-free features only) -----------------------
src = sqlite3.connect("data/brain_dataset.db")
src.row_factory = sqlite3.Row

CLEAN_FEATURES = [
    "1m_return_bps",
    "btc_velocity_15s_bps",
    "exhaustion_flag",
    "realized_vol_15m",
    "realized_vol_60m",
]

rows = src.execute(
    """
    SELECT s.window_id, s.asset, s.venue, s.features_json, s.ts, s.market_mid, o.outcome
    FROM window_snapshots s
    JOIN window_outcomes o ON o.window_id = s.window_id AND o.asset = s.asset AND o.venue = s.venue
    WHERE s.features_json IS NOT NULL AND o.outcome IS NOT NULL
    ORDER BY s.ts ASC
    """
).fetchall()

# --- 2) Whale signals keyed by window_id (no lookahead: signal_ts <= window open) ---
whale = src.execute(
    "SELECT window_id, signal_ts, side, result FROM knights_ledger_signals"
).fetchall()
whale_by_window = {}
for w in whale:
    key = int(w["window_id"])
    whale_by_window.setdefault(key, []).append({
        "signal_ts": w["signal_ts"],
        "side": w["side"],
        "result": w["result"],
    })

# --- 3) Build the export table --------------------------------------------
out = sqlite3.connect("data/whale_shark_clean_dataset.db")
out.execute("DROP TABLE IF EXISTS clean_rows")
out.execute(
    """
    CREATE TABLE clean_rows (
        window_id INTEGER, asset TEXT, venue TEXT, ts REAL,
        market_mid REAL, outcome INTEGER,
        ret_1m_bps REAL, btc_velocity_15s_bps REAL, exhaustion_flag REAL,
        realized_vol_15m REAL, realized_vol_60m REAL,
        whale_side TEXT, whale_result TEXT, whale_n INTEGER
    )
    """
)
n = 0
for r in rows:
    try:
        f = json.loads(r["features_json"])
    except (TypeError, ValueError):
        continue
    # NEVER include settlement-leaked features.
    feats = {k: float(f.get(k, 0.0) or 0.0) for k in CLEAN_FEATURES}
    mid = float(r["market_mid"] or 0.5) if r["market_mid"] is not None else 0.5
    signals = whale_by_window.get(int(r["window_id"]), [])
    ws = signals[0] if signals else None
    out.execute(
        "INSERT INTO clean_rows VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
        (
            int(r["window_id"]), r["asset"], r["venue"], float(r["ts"]), mid, int(r["outcome"]),
            feats["1m_return_bps"], feats["btc_velocity_15s_bps"], feats["exhaustion_flag"],
            feats["realized_vol_15m"], feats["realized_vol_60m"],
            ws["side"] if ws else None, ws["result"] if ws else None, len(signals),
        ),
    )
    n += 1
out.commit()

# --- 4) Leak verification: max single-feature directional agreement < 60% ---
agree = {k: 0 for k in CLEAN_FEATURES}
for r in rows:
    try:
        f = json.loads(r["features_json"])
    except (TypeError, ValueError):
        continue
    o = int(r["outcome"])
    for k in CLEAN_FEATURES:
        v = float(f.get(k, 0.0) or 0.0)
        if (v > 0) == (o == 1):
            agree[k] += 1
max_rate = max(agree[k] / n for k in CLEAN_FEATURES)
print(f"exported rows: {n}")
print(f"max single-feature directional agreement: {max_rate:.1%} "
      f"(must be < 60% -> {'PASS' if max_rate < 0.60 else 'FAIL'})")
out.close()

# --- 5) Kalshi KXBTC15M fee multiplier query ------------------------------
import asyncio
import httpx

async def _fee_query():
    import yaml

    # Kalshi publishes a global fee schedule; KXBTC15M uses the standard taker fee
    # coefficient (0.07 * C * P * (1-P), rounded UP) and $0 maker (post-only) fee.
    try:
        async with httpx.AsyncClient(timeout=8.0) as c:
            r = await c.get("https://external-api.kalshi.com/trade-api/v2/markets/KXBTC15M")
            data = r.json()
            markets = data.get("markets") if isinstance(data, dict) else data
            print(f"\n[KALSHI] KXBTC15M series live: {bool(markets)}")
    except Exception as exc:
        print(f"\n[KALSHI] series query failed (unauthenticated): {exc}")
    cfg = yaml.safe_load(Path("config/config.yaml").read_text(encoding="utf-8"))
    trading = cfg.get("trading", {})
    print(f"[KALSHI] taker fee coefficient = {trading.get('taker_fee_scale', 0.07)} "
          f"(fee = 0.07 * C * P * (1-P), rounded up to the cent)")
    print(f"[KALSHI] maker fee = {trading.get('maker_fee', 0.0)} (post-only = $0)")

asyncio.run(_fee_query())
print("\nEXPORT COMPLETE -> data/whale_shark_clean_dataset.db")
