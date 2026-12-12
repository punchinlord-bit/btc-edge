#!/usr/bin/env python
"""Run Mr. Gibbs' Watch: a standalone, read-only live window log in Discord.

Isolated from run_engine.py: separate process, HTTP-only inputs, no trading imports.
Single instance (lock file); logs to logs/gibbs_watch.log.

    python scripts/run_gibbs_watch.py            # run forever
    python scripts/run_gibbs_watch.py --once     # one tick (smoke test)
"""

from __future__ import annotations

import argparse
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

from btc_edge.gibbs_watch import DeckWebhook, GibbsWatch, GibbsWriter, Inputs  # noqa: E402

STATE = ROOT / "data" / "gibbs_watch_state.json"
LOCK = ROOT / "data" / "gibbs_watch.lock"
PID_FILE = ROOT / "data" / "gibbs_watch.pid"


def _single_instance():
    """Hold an exclusive OS lock on data/gibbs_watch.lock and record our PID in it.

    The OS lock (not the PID text) is what prevents a second copy, so a crashed or
    killed process never leaves a stale lock behind: the OS releases it on exit.
    A refused launch names the PID that holds the lock.
    """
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
        holder = PID_FILE.read_text(encoding="utf-8").strip() if PID_FILE.exists() else "unknown"
        raise SystemExit(f"Mr. Gibbs' Watch is already running (PID {holder})") from None
    PID_FILE.write_text(str(os.getpid()), encoding="utf-8")
    return fh


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--once", action="store_true", help="run a single tick and exit")
    args = ap.parse_args()

    (ROOT / "logs").mkdir(exist_ok=True)
    handler = RotatingFileHandler(ROOT / "logs" / "gibbs_watch.log", maxBytes=2_000_000, backupCount=3,
                                  encoding="utf-8")
    handler.setFormatter(logging.Formatter("%(asctime)s %(levelname)s %(name)s: %(message)s"))
    root = logging.getLogger()
    root.setLevel(logging.INFO)
    root.addHandler(handler)
    if sys.stderr is not None and not args.once:
        root.addHandler(logging.StreamHandler())
    for noisy in ("httpx", "httpcore", "matplotlib"):
        logging.getLogger(noisy).setLevel(logging.WARNING)

    hook_url = os.getenv("DISCORD_WEBHOOK_LIVE_DECK", "").strip()
    if not hook_url:
        raise SystemExit("DISCORD_WEBHOOK_LIVE_DECK is not set")
    radar_url = os.getenv("DISCORD_WEBHOOK_RADAR_15M", "").strip()
    lock = _single_instance()  # noqa: F841 - keep the handle open
    watch = GibbsWatch(
        Inputs(api_key=os.getenv("DASHBOARD_API_KEY", "").strip()),
        GibbsWriter(os.getenv("DEEPSEEK_API_KEY", "").strip(), model=os.getenv("GIBBS_MODEL", "deepseek-flash")),
        DeckWebhook(hook_url),
        STATE,
        radar_hook=DeckWebhook(radar_url) if radar_url else None,
        deck_channel_id=os.getenv("DISCORD_CHANNEL_LIVE_DECK", "").strip() or None,
    )
    if args.once:
        watch.tick()
        return 0
    watch.run_forever()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
