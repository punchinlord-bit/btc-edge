"""Command-line interface for the Whale Watch intelligence engine.

Usage::

    python -m whale_watch.cli --scan-leaderboard [--timeframe all_time]
    python -m whale_watch.cli --scan-market KXBTC15M-...
    python -m whale_watch.cli --resolve-whales
    python -m whale_watch.cli --export-report [--output report.md]
    python -m whale_watch.cli --test-auto-exec --ticker KXBTCD --side no --dry-run
"""

from __future__ import annotations

import argparse
import sys
from pathlib import Path

from whale_watch.arbiter_sync import WhaleArbiter
from whale_watch.database import WhaleWatchDatabase, compute_reputation_score
from whale_watch.scraper import (
    DEFAULT_STORAGE_STATE,
    KalshiScraper,
    PlaywrightUnavailable,
    extract_profile_fields,
)

_WHALE_WATCH_DB = "whale_watch.db"


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="whale_watch",
        description="Kalshi 15m BTC whale-intelligence engine",
    )
    parser.add_argument("--scan-leaderboard", action="store_true", help="Scrape the Kalshi leaderboard")
    parser.add_argument("--timeframe", default="all_time", choices=["all_time", "weekly", "monthly"])
    parser.add_argument("--scan-market", metavar="TICKER", help="Scrape comments on a KXBTC15M market")
    parser.add_argument(
        "--resolve-whales", action="store_true", help="Re-resolve OSINT links for stored whales"
    )
    parser.add_argument("--export-report", action="store_true", help="Export a Markdown whale report")
    parser.add_argument("--output", default="whale_report.md", help="Report output path")
    parser.add_argument("--db", default=_WHALE_WATCH_DB, help="SQLite database path")
    parser.add_argument(
        "--storage-state", default=DEFAULT_STORAGE_STATE, help="Playwright storage state file"
    )
    parser.add_argument("--headless", action="store_true", default=True, help="Run browser headless")
    parser.add_argument(
        "--test-auto-exec", action="store_true", help="Dry-run the autonomous execution pipeline"
    )
    parser.add_argument("--ticker", default="", help="Series (KXBTCD/KXBTC15M) or full market ticker")
    parser.add_argument("--side", default="no", choices=["yes", "no"], help="Contract side to go long")
    parser.add_argument("--price", type=float, default=0.50, help="Entry price for the dry-run (0..1)")
    parser.add_argument("--dry-run", action="store_true", help="Force non-transmitting dry-run")
    return parser


def _cmd_scan_leaderboard(args: argparse.Namespace) -> int:
    db = WhaleWatchDatabase(args.db)
    try:
        scraper = KalshiScraper(headless=args.headless, storage_state_path=args.storage_state)
        try:
            whales = scraper.scan_leaderboard(timeframe=args.timeframe)
        except PlaywrightUnavailable as exc:
            print(f"ERROR: {exc}", file=sys.stderr)
            return 2
        finally:
            scraper.close()

        for whale in whales:
            db.upsert_whale(whale)
        print(f"Discovered and stored {len(whales)} whales (min PnL $10,000).")
        return 0
    finally:
        db.close()


def _cmd_scan_market(args: argparse.Namespace) -> int:
    ticker = (args.scan_market or "").strip().upper()
    if not ticker:
        print("ERROR: --scan-market requires a non-empty ticker", file=sys.stderr)
        return 2
    db = WhaleWatchDatabase(args.db)
    try:
        scraper = KalshiScraper(headless=args.headless, storage_state_path=args.storage_state)
        try:
            comments = scraper.scan_market_comments(ticker)
        except PlaywrightUnavailable as exc:
            print(f"ERROR: {exc}", file=sys.stderr)
            return 2
        finally:
            scraper.close()

        written = 0
        for comment in comments:
            if db.insert_comment(comment):
                written += 1
        print(f"Stored {written} new comments for {ticker}.")
        return 0
    finally:
        db.close()


def _cmd_resolve_whales(args: argparse.Namespace) -> int:
    db = WhaleWatchDatabase(args.db)
    try:
        whales = db.list_whales()
        for whale in whales:
            profile = extract_profile_fields(whale.bio)
            whale.external_links = profile["external_links"]
            whale.signal_channels = profile["signal_channels"]
            whale.is_membership_seller = bool(profile["is_membership_seller"])
            whale.reputation_score = compute_reputation_score(
                whale.net_pnl, whale.win_rate, whale.volume, whale.is_membership_seller
            )
            db.upsert_whale(whale)
        print(f"Resolved OSINT links for {len(whales)} whales.")
        return 0
    finally:
        db.close()


def _format_whale_report(db: WhaleWatchDatabase) -> str:
    whales = db.top_whales(limit=50, min_pnl=10_000.0)
    lines: list[str] = ["# Whale Watch Intelligence Report", ""]
    lines.append(f"*Generated report — {len(whales)} qualifying whales (Net PnL >= $10,000)*")
    lines.append("")

    lines.append("## Top Whales")
    lines.append("")
    lines.append("| Rank | Handle | Net PnL | Win Rate | Volume | Rep | Seller |")
    lines.append("|------|--------|---------|----------|--------|-----|--------|")
    for i, w in enumerate(whales, start=1):
        handle = w.username or w.user_id
        lines.append(
            f"| {i} | @{handle} | ${w.net_pnl:,.0f} | {w.win_rate:.0%} "
            f"| {w.volume:,.0f} | {w.reputation_score:.0f} "
            f"| {'yes' if w.is_membership_seller else 'no'} |"
        )

    lines.append("")
    lines.append("## Bio Links & Signal Channels")
    lines.append("")
    for w in whales:
        sc = w.signal_channels if isinstance(w.signal_channels, dict) else {}
        channels = sc.get("channels", []) if isinstance(sc, dict) else []
        groups = sc.get("matched_groups", []) if isinstance(sc, dict) else []
        if not channels and not groups:
            continue
        handle = w.username or w.user_id
        lines.append(f"### @{handle}")
        if groups:
            lines.append(f"- **Groups:** {', '.join(groups)}")
        for ch in channels:
            lines.append(f"- {ch}")
        lines.append("")

    arbiter = WhaleArbiter(db)
    tickers = sorted({s.market_ticker for s in db.list_signals()})
    if tickers:
        lines.append("## Active Whale Bias")
        lines.append("")
        for ticker in tickers:
            bias = arbiter.get_active_whale_bias(ticker)
            lines.append(
                f"- **{ticker}**: net_score={bias.net_score:.3f} "
                f"conviction={bias.conviction:.3f} dominant={bias.dominant_side} "
                f"({bias.signal_count} signals)"
            )
        lines.append("")

    return "\n".join(lines) + "\n"


def _cmd_export_report(args: argparse.Namespace) -> int:
    db = WhaleWatchDatabase(args.db)
    try:
        report = _format_whale_report(db)
        out_path = Path(args.output)
        out_path.write_text(report, encoding="utf-8")
        print(f"Wrote report to {out_path}")
        return 0
    finally:
        db.close()


def _cmd_test_auto_exec(args: argparse.Namespace) -> int:
    import asyncio
    import json

    from btc_edge.kings_picks.signal_parser import KingsSignal
    from whale_watch.auto_executor import AutoExecutor, load_auto_exec_config

    ticker = (args.ticker or "").strip().upper()
    side = (args.side or "no").strip().lower()
    if not ticker:
        print("ERROR: --test-auto-exec requires --ticker (KXBTCD / KXBTC15M / full ticker)", file=sys.stderr)
        return 2

    if ticker.startswith("KXBTCD"):
        contract_type = "60m"
    elif ticker.startswith("KXBTC15M"):
        contract_type = "15m"
    else:
        print(f"ERROR: unknown series in --ticker {ticker!r}", file=sys.stderr)
        return 2

    # A full market ticker carries the exact contract; a bare series resolves it.
    signal = KingsSignal(
        contract_type=contract_type,
        side=side,
        ticker=ticker if "-" in ticker else None,
        max_entry_price=args.price,
    )

    config = load_auto_exec_config()
    config.dry_run = bool(args.dry_run) or config.dry_run

    db = WhaleWatchDatabase(args.db)
    try:
        # --test-auto-exec is a test harness: always non-transmitting (SHADOW).
        executor = AutoExecutor(db, mode="SHADOW", config=config)
        receipt = asyncio.run(executor.execute_signal(signal, channel="cli_test"))
        print(json.dumps(receipt.as_dict(), indent=2))
        return 0 if receipt.status in {"FILLED", "SHADOW", "OFF"} else 1
    finally:
        db.close()


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)

    if args.scan_leaderboard:
        return _cmd_scan_leaderboard(args)
    if args.scan_market:
        return _cmd_scan_market(args)
    if args.resolve_whales:
        return _cmd_resolve_whales(args)
    if args.export_report:
        return _cmd_export_report(args)
    if args.test_auto_exec:
        return _cmd_test_auto_exec(args)

    build_parser().print_help()
    return 1


if __name__ == "__main__":
    sys.exit(main())

