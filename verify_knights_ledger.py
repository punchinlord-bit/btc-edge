"""Deterministic verification for the Knights Ledger ground-truth engine.

Run::

    python verify_knights_ledger.py

Executes 4 parser/reconciliation cases + a Kings Court profile dump and asserts
100% pass (zero placeholders, real SQLite WAL writes on a temp DB).
"""

from __future__ import annotations

import contextlib
import sys
import tempfile
import time
from pathlib import Path

from knights_ledger import (
    LABEL_ORPHAN,
    LABEL_SYNTHETIC,
    KnightsLedgerParser,
)
from multi_asset_scanner_and_brain import KingsShadowBrain

_NOW_MS = int(time.time() * 1000)


def _make_brain() -> KingsShadowBrain:
    tmp = Path(tempfile.mkdtemp()) / "knights_ledger_test.db"
    return KingsShadowBrain(db_path=str(tmp))


def _insert_call(
    brain: KingsShadowBrain,
    message_id: str,
    asset: str,
    direction: str,
    entry_cents: int,
    won: int,
    timestamp_ms: int,
) -> None:
    with brain._connect() as conn:
        conn.execute(
            "INSERT OR REPLACE INTO kings_historical_calls "
            "(message_id, timestamp_ms, raw_content, asset, direction, strike_price, entry_cents, "
            "window_minute, hour_utc, spot_at_call, dist_to_strike_bps, ret_60s_bps, ret_300s_bps, "
            "rsi_14_1m, btc_lead_60s_bps, realized_vol_bps, terminal_spot, won, "
            "net_pnl_per_contract, label_source, call_tier) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (message_id, timestamp_ms, "test", asset, direction, None, entry_cents,
             5, 0, 0.0, 0.0, 0.0, 0.0, 50.0, 0.0, 0.0, 0.0, won,
             (100 - entry_cents) if won else -entry_cents, LABEL_SYNTHETIC, "STANDARD"),
        )
        conn.commit()


def _check_case_a(parser: KnightsLedgerParser) -> bool:
    text = "KXBTCD WIN | BTC NO @ 34c -> 100c | +$194.12"
    t = parser.parse_text(text, msg_id="1300000000000000001", posted_ts=_NOW_MS)
    assert t is not None, "Case A parse returned None"
    ok = (
        t.direction == "NO"
        and t.entry_cents == 34
        and t.exit_cents == 100
        and t.held_to_expiration == 1
        and t.outcome == "WIN"
        and abs((t.realized_pnl or 0) - 194.12) < 0.01
    )
    print(f"  Case A (BTC NO 34c->100c +$194.12): direction={t.direction} entry={t.entry_cents} "
          f"exit={t.exit_cents} held={t.held_to_expiration} -> {'OK' if ok else 'FAIL'}")
    return ok


def _check_case_b(parser: KnightsLedgerParser) -> bool:
    text = "SOL YES @ 28c -> Sold at 82c | +192%"
    t = parser.parse_text(text, msg_id="1300000000000000002", posted_ts=_NOW_MS)
    assert t is not None, "Case B parse returned None"
    ok = (
        t.direction == "YES"
        and t.entry_cents == 28
        and t.exit_cents == 82
        and t.outcome == "EARLY_TAKE_PROFIT"
        and t.held_to_expiration == 0
        and abs((t.roi_pct or 0) - 192.0) < 0.01
    )
    print(
        f"  Case B (SOL YES 28c->82c +192%): outcome={t.outcome} exit={t.exit_cents} -> "
        f"{'OK' if ok else 'FAIL'}"
    )
    return ok


def _check_case_c(brain: KingsShadowBrain, parser: KnightsLedgerParser) -> bool:
    posted_ms = _NOW_MS
    snap_ts = (posted_ms // 1000) - 90
    brain.persist_microstructure_snapshot("ETH", snap_ts, kalshi_yes_mid_cents=41.0,
                                          ofi=0.3, cvd_5m=1.2, btc_lead_lag_bps=5.0,
                                          time_remaining_sec=400.0)
    t = parser.parse_text("ETH YES @ 41c -> 100c (orphan win)", msg_id="1300000000000000003",
                          posted_ts=posted_ms)
    assert t is not None
    status = brain.ingest_ledger_ticket(t)
    ok_status = status == "ORPHAN_BACKFILLED"
    with brain._connect() as conn:
        row = conn.execute(
            "SELECT message_id, label_source, entry_cents FROM kings_historical_calls "
            "WHERE message_id = ?",
            ("LEDGER_ORPHAN_1300000000000000003",),
        ).fetchone()
    ok_row = row is not None and row[1] == LABEL_ORPHAN and row[2] == 41
    print(f"  Case C (orphan ETH 41c): status={status} row={'found' if ok_row else 'MISSING'} -> "
          f"{'OK' if (ok_status and ok_row) else 'FAIL'}")
    return ok_status and ok_row


def _check_case_d(brain: KingsShadowBrain) -> bool:
    _insert_call(brain, "call_loser_1", "BTC", "ABOVE", 55, won=0, timestamp_ms=_NOW_MS - 60_000)
    counts = brain.reconcile_all_ledger()
    with brain._connect() as conn:
        row = conn.execute(
            "SELECT label_source, won FROM kings_historical_calls WHERE message_id = ?",
            ("call_loser_1",),
        ).fetchone()
    ok_retained = row is not None and row[0] == LABEL_SYNTHETIC and row[1] == 0
    report = brain.analyze_and_reverse_engineer_algo("BTC")
    wr = report.get("win_rate_pct", 100.0)
    ok_negative = wr < 100.0
    print(f"  Case D (survivorship): labels={counts} retained={'yes' if ok_retained else 'no'} "
          f"win_rate={wr:.1f}% -> {'OK' if (ok_retained and ok_negative) else 'FAIL'}")
    return ok_retained and ok_negative


def _check_profile(brain: KingsShadowBrain) -> bool:
    profiles = brain.recompute_kings_court_profile()
    ok = isinstance(profiles, dict) and set(profiles) >= {"BTC", "ETH", "SOL"}
    print("\n  Kings Court Profile summary:")
    print("  ─────────────────────────────────────────────")
    for asset, p in profiles.items():
        band = p.get("optimal_entry_cents_band", "N/A")
        scale = p.get("scale_out_threshold_cents")
        scale_s = f"{scale:.0f}c" if scale is not None else "N/A"
        sig = p.get("entry_microstructure_signature", {})
        print(f"  {asset}: band={band} | scale_out={scale_s} | "
              f"ofi_z={sig.get('ofi_z')} cvd5m={sig.get('cvd_5m_mean')}")
    print("  ─────────────────────────────────────────────")
    return ok


def main() -> int:
    with contextlib.suppress(Exception):
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")

    print("=== KNIGHTS LEDGER GROUND-TRUTH ENGINE VERIFICATION ===\n")
    parser = KnightsLedgerParser()
    brain = _make_brain()

    results: dict[str, bool] = {
        "Case A (parser: BTC NO win)": _check_case_a(parser),
        "Case B (parser: SOL early TP)": _check_case_b(parser),
        "Case C (orphan ETH reconstruction)": _check_case_c(brain, parser),
        "Case D (survivorship bias guard)": _check_case_d(brain),
        "Kings Court profile": _check_profile(brain),
    }

    print()
    failed = [name for name, ok in results.items() if not ok]
    if failed:
        print(f"FAILED: {', '.join(failed)}")
        return 1
    print("VERIFICATION OK: all Knights Ledger parser + reconciliation + profile checks pass.")
    return 0


if __name__ == "__main__":
    sys.exit(main())

