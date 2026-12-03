"""Detached launcher for the Black Pearl Telegram telemetry broadcaster.

Mirrors ``scripts/launch_engine.py``: spawns ``python -m btc_edge.telegram_telemetry``
detached from the calling shell with append-mode logging and ``CREATE_NO_WINDOW`` so
the broadcaster survives terminal close. The PID lockfile inside the module prevents
two instances from ever double-posting to the group.

Usage:  .venv\\Scripts\\python.exe scripts\\launch_telemetry.py [--dry-run]
"""

from __future__ import annotations

import os
import subprocess  # nosec B404 - fixed argv, no shell
import sys
import time

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
PY = os.path.join(ROOT, ".venv", "Scripts", "python.exe")
OUT = os.path.join(ROOT, "telemetry_out.txt")
ERR = os.path.join(ROOT, "telemetry_err.txt")


def main() -> int:
    if not os.path.exists(PY):
        print(f"FAIL venv python missing: {PY}")
        return 1

    dry = "--dry-run" in sys.argv
    argv = [PY, "-m", "btc_edge.telegram_telemetry"]
    if dry:
        argv.append("--dry-run")

    flags = 0
    if sys.platform == "win32":
        flags = subprocess.CREATE_NEW_PROCESS_GROUP | subprocess.CREATE_NO_WINDOW

    out = open(OUT, "a", encoding="utf-8", errors="replace")  # noqa: SIM115
    err = open(ERR, "a", encoding="utf-8", errors="replace")  # noqa: SIM115
    proc = subprocess.Popen(  # noqa: S603
        argv,
        cwd=ROOT,
        stdin=subprocess.DEVNULL,
        stdout=out,
        stderr=err,
        creationflags=flags,
        close_fds=True,
        env={**os.environ, "PYTHONIOENCODING": "utf-8", "PYTHONUNBUFFERED": "1"},
    )
    print(f"telemetry broadcaster launched pid={proc.pid} at {time.strftime('%Y-%m-%d %H:%M:%S')}")
    print(f"logs append to: {OUT}")
    print(f"              : {ERR}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
