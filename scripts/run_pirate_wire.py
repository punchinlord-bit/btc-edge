#!/usr/bin/env python
"""The Pirate Wire: curated BTC / Kalshi / Coinbase / macro news cards for Discord.

Standalone (scheduled task), never imported by the engine. Logs to logs/pirate_wire.log.

    python scripts/run_pirate_wire.py --dry-run          # score + preview, post nothing
    python scripts/run_pirate_wire.py                    # daily morning brief (once per ET day)
    python scripts/run_pirate_wire.py --max-posts 3
    python scripts/run_pirate_wire.py --breaking         # >= 9/10 only, 1 post, honours the 5/24h cap
"""

from __future__ import annotations

import argparse
import json
import logging
import os
import sys
from logging.handlers import RotatingFileHandler
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))
os.chdir(ROOT)

from dotenv import load_dotenv  # noqa: E402

load_dotenv(ROOT / ".env")

from btc_edge.pirate_wire import BRIEF_MAX_POSTS, Editor, Webhook, WireStore, fetch_all, run  # noqa: E402

LOCK = ROOT / "data" / "pirate_wire.lock"


def _single_instance():
    LOCK.parent.mkdir(parents=True, exist_ok=True)
    fh = open(LOCK, "a+")  # noqa: SIM115 - held for the process lifetime
    try:
        if os.name == "nt":
            import msvcrt

            fh.seek(0)
            msvcrt.locking(fh.fileno(), msvcrt.LK_NBLCK, 1)
        else:
            import fcntl

            fcntl.flock(fh, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError:
        raise SystemExit("The Pirate Wire is already running") from None
    return fh


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--dry-run", action="store_true", help="fetch, score and preview; post nothing")
    ap.add_argument("--max-posts", type=int, default=BRIEF_MAX_POSTS)
    ap.add_argument("--breaking", action="store_true", help="breaking check: >= 9/10 only, one post")
    ap.add_argument("--force", action="store_true", help="allow a second brief today (caps still apply)")
    args = ap.parse_args()

    (ROOT / "logs").mkdir(exist_ok=True)
    fh = RotatingFileHandler(ROOT / "logs" / "pirate_wire.log", maxBytes=2_000_000, backupCount=3, encoding="utf-8")
    fh.setFormatter(logging.Formatter("%(asctime)s %(levelname)s %(name)s: %(message)s"))
    logging.basicConfig(level=logging.INFO, handlers=[fh])
    for noisy in ("httpx", "httpcore"):
        logging.getLogger(noisy).setLevel(logging.WARNING)

    hook_url = os.getenv("DISCORD_WEBHOOK_NEWS", "").strip()
    if not args.dry_run and not hook_url:
        raise SystemExit("DISCORD_WEBHOOK_NEWS is not set")
    lock = _single_instance()  # noqa: F841 - keep the handle open
    if args.breaking and os.getenv("PIRATE_WIRE_BREAKING", "0").strip() not in ("1", "true", "yes"):
        logging.getLogger("pirate_wire").info("breaking mode disabled (PIRATE_WIRE_BREAKING!=1)")
        return 0
    store = WireStore(ROOT / "data" / "pirate_wire.db")
    editor = Editor(os.getenv("DEEPSEEK_API_KEY", "").strip(), model=os.getenv("PIRATE_WIRE_MODEL", "deepseek-flash"))
    report = run(store=store, editor=editor, hook=None if args.dry_run else Webhook(hook_url),
                 items=fetch_all(), mode="breaking" if args.breaking else "brief",
                 max_posts=max(1, args.max_posts), dry_run=args.dry_run, force=args.force)
    report["deepseek_usage"] = editor.usage
    logging.getLogger("pirate_wire").info("run report: %s", json.dumps(report, ensure_ascii=False))
    if sys.stdout is not None:
        print(json.dumps(report, ensure_ascii=False, indent=1))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
