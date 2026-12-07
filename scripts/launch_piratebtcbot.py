"""Detached launcher for the @piratebtcbot long-poller.

Mirrors ``launch_engine.py``: spawns ``run_piratebtcbot.py`` headless with its
own append-only logs so a restart never truncates prior evidence. Single-instance
is enforced by the poller's own PID lock file (``data/piratebtcbot.pid``).

Usage:  .venv\\Scripts\\python.exe scripts\\launch_piratebtcbot.py
"""

from __future__ import annotations

import os
import subprocess  # nosec B404 - fixed argv, no shell
import sys
import time

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
PY = os.path.join(ROOT, ".venv", "Scripts", "python.exe")
OUT = os.path.join(ROOT, "piratebtcbot_out.txt")
ERR = os.path.join(ROOT, "piratebtcbot_err.txt")


def main() -> int:
    if not os.path.exists(PY):
        print(f"FAIL venv python missing: {PY}")
        return 1
    flags = 0
    if sys.platform == "win32":
        flags = subprocess.CREATE_NEW_PROCESS_GROUP | subprocess.CREATE_NO_WINDOW
    out = open(OUT, "a", encoding="utf-8", errors="replace")  # noqa: SIM115
    err = open(ERR, "a", encoding="utf-8", errors="replace")  # noqa: SIM115
    proc = subprocess.Popen(  # noqa: S603  # nosec B603 - fixed argv, no shell
        [PY, "scripts/run_piratebtcbot.py"],
        cwd=ROOT,
        stdin=subprocess.DEVNULL,
        stdout=out,
        stderr=err,
        creationflags=flags,
        close_fds=True,
        env={**os.environ, "PYTHONIOENCODING": "utf-8", "PYTHONUNBUFFERED": "1"},
    )
    print(f"piratebtcbot launched pid={proc.pid} at {time.strftime('%Y-%m-%d %H:%M:%S')}")
    print(f"logs append to: {OUT}")
    print(f"              : {ERR}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
