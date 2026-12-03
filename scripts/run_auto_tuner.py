"""Run the Auto-Tuning & Model-Improvement pipeline against the real databases.

Usage::

    python scripts/run_auto_tuner.py --apply      # tune + snapshot + apply + digest
    python scripts/run_auto_tuner.py              # DRY RUN (writes nothing)
    python scripts/run_auto_tuner.py --json       # machine-readable dump
    python scripts/run_auto_tuner.py --rollback   # restore the newest snapshot
"""

from __future__ import annotations

import argparse
import asyncio
import contextlib
import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT / "src") not in sys.path:
    sys.path.insert(0, str(ROOT / "src"))

# The report carries emoji; a cp1252 console would crash on print without this.
with contextlib.suppress(Exception):
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")

from btc_edge.brain.auto_tuner import (  # noqa: E402
    SNAPSHOT_DIR,
    TUNED_PARAMS_PATH,
    Telemetry,
    list_snapshots,
    rollback,
    run_pipeline,
)

_BUCKET_GROUPS = (
    ("ENTRY PRICE TIERS - brain (price = model conviction)", "entry_tiers"),
    ("ENTRY PRICE TIERS - real money fills", "whale_entry_tiers"),
    ("TIME-TO-EXPIRY BUCKETS", "time_buckets"),
    ("HOUR-OF-DAY (EST)", "hours_est"),
    ("CONVICTION BUCKETS", "prob_buckets"),
    ("WHALE vs BRAIN CONFLUENCE", "confluence"),
    ("MARKET REGIMES", "regimes"),
)


def _print_telemetry(telemetry: Telemetry) -> None:
    """Stage 1 report: every bucket with its fee-adjusted expectancy."""
    print("=" * 78)
    print("STAGE 1 - CROSS-DATABASE TELEMETRY")
    print("=" * 78)
    print(f"sources      : {json.dumps(telemetry.sources)}")
    totals = telemetry.totals
    print(
        f"settled rows : {totals.get('settled_rows')} "
        f"({totals.get('wins')}W / {totals.get('losses')}L, "
        f"win rate {float(totals.get('win_rate') or 0):.1%})"
    )
    print(
        f"avg entry    : {float(totals.get('avg_entry') or 0):.3f}   "
        f"FEE-ADJUSTED EV : {float(totals.get('overall_ev_per_dollar') or 0):+.4f} per $1 risked"
    )
    for title, attr in _BUCKET_GROUPS:
        buckets = getattr(telemetry, attr)
        print(f"\n-- {title}")
        if not buckets:
            print("   (no settled rows in this dimension)")
            continue
        print(
            f"   {'bucket':<24}{'n':>6}{'W':>5}{'L':>5}{'win%':>8}"
            f"{'entry':>8}{'fee_c':>7}{'EV/$1':>11}"
        )
        for bucket in buckets:
            print(
                f"   {bucket.label:<24}{bucket.n:>6}{bucket.wins:>5}{bucket.losses:>5}"
                f"{bucket.win_rate * 100:>7.1f}%{bucket.avg_entry:>8.3f}"
                f"{bucket.fee_cents:>7.2f}{bucket.ev_per_dollar:>+11.4f}"
            )


def _print_params_table(title: str, current: dict, applied: dict) -> None:
    """The before/after parameter table."""
    print(f"\n-- {title}")
    print(f"   {'parameter':<26}{'OLD':>12}{'NEW':>12}{'delta':>12}")
    for key in sorted(set(current) | set(applied)):
        old = current.get(key)
        new = applied.get(key)
        if old is None or new is None:
            continue
        delta = new - old
        marker = "  <-- CHANGED" if abs(delta) > 1e-9 else ""
        print(f"   {key:<26}{old:>12.4f}{new:>12.4f}{delta:>+12.4f}{marker}")


def _print_stage2(result: dict) -> None:
    """Stage 2 report: the provider, its raw verdict and the findings."""
    proposal = result["proposal"]
    print("\n" + "=" * 78)
    print("STAGE 2 - OPTIMIZER VERDICT")
    print("=" * 78)
    print(f"provider     : {proposal.provider}   (usable={proposal.ok})")
    print("raw reply    :")
    print(proposal.raw[:2500] or "   (none - deterministic fallback)")
    print("\nreasoning per parameter:")
    for key in sorted(proposal.reasoning):
        print(f"   {key:<26} {proposal.reasoning[key]}")
    print("\nfindings:")
    for idx, finding in enumerate(proposal.findings, start=1):
        print(f"   {idx}. {finding}")


def _print_stage3(result: dict) -> None:
    """Stage 3 report: every clamp event + the snapshot state."""
    print("\n" + "=" * 78)
    print("STAGE 3 - HARD SAFETY CLAMPS + SNAPSHOT")
    print("=" * 78)
    clamps = result["clamps"]
    if clamps:
        for event in clamps:
            print(f"   • {event}")
    else:
        print("   (no clamp was needed)")
    print(f"\nsnapshot     : {result.get('snapshot') or 'not taken (dry run)'}")
    print(f"snapshot dir : {SNAPSHOT_DIR}   ({len(list_snapshots())} total)")


def _print_stage4(result: dict) -> None:
    """Stage 4 report: the exact Telegram digest + where it was written."""
    print("\n" + "=" * 78)
    print("STAGE 4 - LIVE APPLICATION + TELEGRAM DIGEST")
    print("=" * 78)
    print(result["digest"])
    print(f"\ntuned params : {TUNED_PARAMS_PATH}  (exists={TUNED_PARAMS_PATH.exists()})")
    print(f"digest sent  : {result.get('sent')}")


async def _main(args: argparse.Namespace) -> int:
    if args.rollback is not None:
        target = args.rollback if isinstance(args.rollback, str) else None
        outcome = rollback(target)
        print(f"ROLLBACK: {json.dumps(outcome, indent=2, default=str)}")
        return 0 if outcome.get("ok") else 1

    result = await run_pipeline(
        apply=args.apply, note=args.note, send=not args.no_send
    )
    if args.json:
        print(
            json.dumps(
                {
                    "status": result["status"],
                    "telemetry": result["telemetry"].as_dict(),
                    "current": result["current"],
                    "proposal": {
                        "provider": result["proposal"].provider,
                        "params": result["proposal"].params,
                        "reasoning": result["proposal"].reasoning,
                        "findings": result["proposal"].findings,
                        "raw": result["proposal"].raw,
                    },
                    "applied": result["applied_params"],
                    "changes": result["changes"],
                    "clamps": result["clamps"],
                    "snapshot": result["snapshot"],
                    "sent": result["sent"],
                },
                indent=2,
                default=str,
            )
        )
        return 0

    _print_telemetry(result["telemetry"])
    _print_stage2(result)
    _print_stage3(result)
    _print_params_table(
        "PARAMETERS: OLD -> NEW (post-clamp)", result["current"], result["applied_params"]
    )
    _print_stage4(result)
    print("\n" + "=" * 78)
    print(f"RESULT: {result['status'].upper()}")
    print("=" * 78)
    return 0


def main() -> int:
    parser = argparse.ArgumentParser(
        description="Auto-Tuning & Model-Improvement pipeline"
    )
    parser.add_argument(
        "--apply", action="store_true", help="snapshot + write config + send digest"
    )
    parser.add_argument("--json", action="store_true", help="machine-readable output")
    parser.add_argument(
        "--no-send", action="store_true", help="apply but skip the Telegram digest"
    )
    parser.add_argument("--note", default="", help="free-text note stored in the snapshot")
    parser.add_argument(
        "--rollback",
        nargs="?",
        const=True,
        default=None,
        help="restore a snapshot (newest when no path is given)",
    )
    return asyncio.run(_main(parser.parse_args()))


if __name__ == "__main__":
    raise SystemExit(main())

