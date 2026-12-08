#!/usr/bin/env python
"""Verify strike-anchor resolution against REAL captured window + tick data.

What it proves
--------------
A. **Authoritative path** — for every captured window, feeding the venue's
   ``kalshi_strike`` as ``floor_strike`` makes the resolver return exactly that
   value, labelled ``AUTHORITATIVE``, and the lock is immutable on re-resolve.
B. **Tick path (independent raw feed)** — for windows that have a real captured
   tick within ``--tol`` seconds of ``t0``, the resolver (given ONLY ticks, no
   floor) lands on the true open. This is the independent cross-check.
C. **Old mechanism** — the legacy trailing-60s TWAP evaluated at a late detection
   instant (``t0 + --late``) is computed on the same ticks and its error reported,
   so the improvement is measurable rather than asserted.
D. **Reported offset case** — the synthetic ``47575.74`` vs ``47592.13`` window.

Data sources (read-only, local):
  data/btc_15m_brain.db        -> window_outcomes(window_start_ts, kalshi_strike)
  data/whale_shark_ledger.db   -> whale_shark_ticks(ts, payload_json.price)

Usage:
  python scripts/verify_strike_anchor.py
  python scripts/verify_strike_anchor.py --tol 30 --late 75 --json data/strike_verify.json
"""

from __future__ import annotations

import argparse
import bisect
import contextlib
import json
import statistics
import sys
from pathlib import Path

REPO = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO / "src"))

with contextlib.suppress(Exception):  # cp1252 consoles must not crash the report
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")  # type: ignore[union-attr]

from btc_edge.features.indicators import time_weighted_average  # noqa: E402
from btc_edge.features.strike_anchor import (  # noqa: E402
    AnchorSource,
    ResolutionMode,
    StrikeAnchorResolver,
    price_at_t0,
)

BRAIN_DB = REPO / "data" / "btc_15m_brain.db"
TICK_DB = REPO / "data" / "whale_shark_ledger.db"


def load_windows() -> list[tuple[float, float]]:
    """``[(t0, kalshi_strike)]`` from the captured window outcomes."""
    import sqlite3

    if not BRAIN_DB.exists():
        return []
    con = sqlite3.connect(str(BRAIN_DB))
    try:
        rows = con.execute(
            "SELECT window_start_ts, kalshi_strike FROM window_outcomes"
            " WHERE kalshi_strike IS NOT NULL AND kalshi_strike > 0"
            " ORDER BY window_start_ts"
        ).fetchall()
    finally:
        con.close()
    return [(float(t), float(s)) for t, s in rows]


def load_ticks() -> list[tuple[float, float]]:
    """``[(ts, price)]`` from the captured whale-shark tick ledger."""
    import sqlite3

    if not TICK_DB.exists():
        return []
    con = sqlite3.connect(str(TICK_DB))
    try:
        rows = con.execute(
            "SELECT ts, payload_json FROM whale_shark_ticks ORDER BY ts"
        ).fetchall()
    finally:
        con.close()
    out: list[tuple[float, float]] = []
    for ts, payload in rows:
        try:
            price = json.loads(payload).get("price")
        except Exception:  # noqa: BLE001 - a malformed payload is skipped, not fatal
            continue
        if price:
            out.append((float(ts), float(price)))
    return out


# --------------------------------------------------------------------------- #
# A. Authoritative path (venue strike -> exact + immutable)
# --------------------------------------------------------------------------- #
def check_authoritative(windows: list[tuple[float, float]]) -> dict:
    resolver = StrikeAnchorResolver(now_fn=lambda: 0.0)
    failures: list[dict] = []
    for t0, strike in windows:
        anchor = resolver.resolve(t0=t0, ticks=[], kalshi_floor=strike, now=t0)
        # re-resolve with a wildly different tick: the lock must not move
        again = resolver.resolve(t0=t0, ticks=[(t0, strike * 2.0)], now=t0 + 30)
        good = (
            anchor.anchor_price == strike
            and anchor.source is AnchorSource.KALSHI_FLOOR
            and anchor.resolution_mode is ResolutionMode.AUTHORITATIVE
            and anchor.usable
            and anchor.is_locked
            and again.anchor_price == strike
        )
        if not good:
            failures.append({
                "t0": int(t0), "expected": strike,
                "got": anchor.anchor_price, "after_relock": again.anchor_price,
            })
    return {
        "checked": len(windows),
        "exact_and_immutable": len(windows) - len(failures),
        "failed": len(failures),
        "ok": not failures,
        "examples": failures[:5],
    }


# --------------------------------------------------------------------------- #
# B/C. Independent raw-feed tick check + the legacy mechanism's error
# --------------------------------------------------------------------------- #
#: below this many usable windows the tick-path comparison is advisory only.
MIN_POWERED_SAMPLE = 20


def check_tick_path(
    windows: list[tuple[float, float]],
    ticks: list[tuple[float, float]],
    *,
    tol: float,
    late: float,
) -> dict:
    """Compare the new anchor and the legacy TWAP on the SAME set of windows.

    Apples-to-apples: a window only enters the comparison when the resolver
    actually produced a LOCKED anchor for it (i.e. a real captured tick sat within
    the resolver's own tolerance of ``t0``). Both error series are then computed on
    exactly that population. When the captured feed is too sparse to power the
    comparison the result is reported as ``advisory`` and does not gate the run.
    """
    ts_list = [ts for ts, _ in ticks]
    new_errs: list[float] = []
    old_errs: list[float] = []
    candidates = 0
    for t0, strike in windows:
        i = bisect.bisect_left(ts_list, t0 - tol)
        if i >= len(ts_list) or ts_list[i] > t0 + tol:
            continue
        candidates += 1
        lo = bisect.bisect_left(ts_list, t0 - 70.0)
        hi = bisect.bisect_right(ts_list, t0 + late + 70.0)
        local = ticks[lo:hi]
        price, _ts, _source, _n, mode = price_at_t0(local, t0)
        legacy = time_weighted_average(local, 60.0, t0 + late)
        if price is None or mode is not ResolutionMode.LOCKED or legacy is None:
            continue  # apples-to-apples: both must exist for this window
        new_errs.append(abs(price - strike))
        old_errs.append(abs(legacy - strike))

    def _summary(errs: list[float]) -> dict:
        if not errs:
            return {"n": 0}
        ordered = sorted(errs)
        return {
            "n": len(errs),
            "median": round(statistics.median(errs), 2),
            "mean": round(statistics.fmean(errs), 2),
            "max": round(max(errs), 2),
            "p90": round(ordered[max(0, int(len(ordered) * 0.9) - 1)], 2),
        }

    new, old = _summary(new_errs), _summary(old_errs)
    powered = new.get("n", 0) >= MIN_POWERED_SAMPLE
    improved = bool(powered and new["median"] <= old.get("median", float("inf")))
    return {
        "tolerance_sec": tol,
        "legacy_late_sec": late,
        "windows_total": len(windows),
        "windows_with_tick_in_tolerance": candidates,
        "windows_compared": new.get("n", 0),
        "min_powered_sample": MIN_POWERED_SAMPLE,
        "advisory": not powered,
        "new_anchor_error": new,
        "legacy_twap_error": old,
        "new_beats_legacy": improved,
        # ``ok=None`` => inconclusive (not a failure): the captured feed is too
        # sparse to power a tick-level replay. The authoritative-path check (A)
        # covers all captured windows and is the decisive, well-powered signal.
        "ok": improved if powered else None,
    }


# --------------------------------------------------------------------------- #
# D. The reported offset case (synthetic, matches the incident)
# --------------------------------------------------------------------------- #
def check_offset_case() -> dict:
    t0 = 1_800_000_000.0
    true_start, reported = 47575.74, 47592.13

    def path(ts: float) -> float:
        off = ts - t0
        return true_start if off <= 0 else true_start + 0.4711 * min(off, 40.0)

    ticks = [(t0 - 70 + i, round(path(t0 - 70 + i), 2)) for i in range(161)]
    legacy = time_weighted_average(ticks, 60.0, t0 + 75)
    price, _ts, source, _n, mode = price_at_t0(ticks, t0)
    return {
        "true_start": true_start,
        "reported_graph_anchor": reported,
        "legacy_twap": None if legacy is None else round(legacy, 2),
        "new_anchor": price,
        "new_source": source.value if source else None,
        "new_mode": mode.value,
        "ok": price == true_start and mode is ResolutionMode.LOCKED,
    }


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(
        description="Verify strike-anchor resolution against real captured window/tick data"
    )
    ap.add_argument("--tol", type=float, default=30.0,
                    help="seconds around t0 within which a captured tick counts (default 30)")
    ap.add_argument("--late", type=float, default=75.0,
                    help="assumed legacy late-detection offset for the old TWAP (default 75s)")
    ap.add_argument("--json", default="", help="write the full report to this path")
    args = ap.parse_args(argv)

    windows = load_windows()
    ticks = load_ticks()
    if not windows:
        print("No captured windows found (data/btc_15m_brain.db) — cannot verify.")
        return 2

    report: dict = {
        "sources": {
            "windows": str(BRAIN_DB.relative_to(REPO)),
            "ticks": str(TICK_DB.relative_to(REPO)),
            "window_rows": len(windows),
            "tick_rows": len(ticks),
            "window_range": [int(windows[0][0]), int(windows[-1][0])],
        },
        "A_authoritative": check_authoritative(windows),
        "B_tick_path": check_tick_path(windows, ticks, tol=args.tol, late=args.late),
        "D_offset_case": check_offset_case(),
    }
    report["ok"] = bool(
        report["A_authoritative"]["ok"]
        and report["D_offset_case"]["ok"]
        and report["B_tick_path"]["ok"] is not False
    )

    print("=" * 78)
    print("STRIKE ANCHOR VERIFICATION (real captured data)")
    print("=" * 78)
    src = report["sources"]
    print(f"windows={src['window_rows']} ticks={src['tick_rows']} "
          f"range={src['window_range'][0]}..{src['window_range'][1]}")

    a = report["A_authoritative"]
    print(f"\n[A] authoritative path  : {a['exact_and_immutable']}/{a['checked']} exact+immutable"
          f"  -> {'PASS' if a['ok'] else 'FAIL'}")
    if a["examples"]:
        for ex in a["examples"]:
            print(f"     FAIL t0={ex['t0']} expected={ex['expected']} got={ex['got']}")

    b = report["B_tick_path"]
    verdict_b = "INCONCLUSIVE (advisory)" if b["ok"] is None else ("PASS" if b["ok"] else "FAIL")
    print(f"\n[B] independent tick path (tol=+/-{b['tolerance_sec']:.0f}s, "
          f"legacy late={b['legacy_late_sec']:.0f}s)")
    print(f"     windows with a tick in tolerance: {b['windows_with_tick_in_tolerance']}"
          f" / {b['windows_total']}  (compared apples-to-apples: {b['windows_compared']})")
    if b["new_anchor_error"].get("n"):
        ne, le = b["new_anchor_error"], b["legacy_twap_error"]
        print(f"     NEW  anchor error (abs): median={ne['median']} mean={ne['mean']} "
              f"p90={ne['p90']} max={ne['max']}")
        if le.get("n"):
            print(f"     OLD  TWAP   error (abs): median={le['median']} mean={le['mean']} "
                  f"p90={le['p90']} max={le['max']}")
        print(f"     new beats legacy: {b['new_beats_legacy']}  -> {verdict_b}")
    else:
        print(f"     no comparable windows  -> {verdict_b}")
    if b["advisory"]:
        print(f"     NOTE: n={b['windows_compared']} < {b['min_powered_sample']} "
              "— captured feed too sparse to power a tick-level replay.")

    d = report["D_offset_case"]
    print("\n[D] reported offset case")
    print(f"     true start={d['true_start']}  graph showed={d['reported_graph_anchor']}")
    print(f"     legacy 60s TWAP (late)={d['legacy_twap']}")
    print(f"     NEW anchor={d['new_anchor']} source={d['new_source']} mode={d['new_mode']}"
          f"  -> {'PASS' if d['ok'] else 'FAIL'}")

    print("\nOVERALL:", "PASS" if report["ok"] else "FAIL")
    if args.json:
        out = Path(args.json)
        out.parent.mkdir(parents=True, exist_ok=True)
        out.write_text(json.dumps(report, indent=2, default=str), encoding="utf-8")
        print(f"report -> {out}")
    return 0 if report["ok"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
