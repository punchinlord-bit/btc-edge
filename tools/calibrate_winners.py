#!/usr/bin/env python
"""CLI entry point for the winner-only calibration analyzer (offline, no API).

Usage:
  python tools/calibrate_winners.py                # segmented EV whitelist table
  python tools/calibrate_winners.py --verify-math  # 5 deterministic math checks
"""

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from btc_edge.brain.winner_whitelist import main

if __name__ == "__main__":
    raise SystemExit(main())
