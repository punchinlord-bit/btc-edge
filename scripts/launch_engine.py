"""Detached launcher for the BTC-Edge engine.

Why this exists: the engine was found dead for ~44 hours after a silent kill
with no traceback and no scheduled task to restart it.  This launcher starts it
detached from the calling shell and APPENDS to server_out.txt / server_err.txt so
that prior evidence in those logs is never truncated.

The ``.venv\\Scripts\\python.exe`` stub re-execs the real interpreter, and an
earlier DETACHED_PROCESS launch died instantly with no log output because the
stub inherited no valid std handles.  The fix is to hand the child a real
``stdin`` (DEVNULL) plus opened file handles, and to hide the console with
``CREATE_NO_WINDOW`` instead of detaching the process entirely.

Usage:  .venv\\Scripts\\python.exe scripts\\launch_engine.py
"""

from __future__ import annotations

import os
import subprocess  # nosec B404 - fixed argv, no shell, used only to spawn the engine
import sys
import time

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
PY = os.path.join(ROOT, ".venv", "Scripts", "python.exe")
OUT = os.path.join(ROOT, "server_out.txt")
ERR = os.path.join(ROOT, "server_err.txt")


def main() -> int:
    if not os.path.exists(PY):
        print(f"FAIL venv python missing: {PY}")
        return 1

    # CREATE_NO_WINDOW keeps the engine headless without detaching it from the
    # console session; DETACHED_PROCESS left the venv stub with no valid std
    # handles, which is why the first launch died with an empty log.
    flags = 0
    if sys.platform == "win32":
        flags = subprocess.CREATE_NEW_PROCESS_GROUP | subprocess.CREATE_NO_WINDOW

    # These handles are intentionally not closed: the child inherits them and the
    # parent exits immediately, so the OS closes them when the engine stops.
    out = open(OUT, "a", encoding="utf-8", errors="replace")  # noqa: SIM115
    err = open(ERR, "a", encoding="utf-8", errors="replace")  # noqa: SIM115
    proc = subprocess.Popen(  # noqa: S603  # nosec B603 - fixed argv, no shell
        [PY, "scripts/run_engine.py"],
        cwd=ROOT,
        stdin=subprocess.DEVNULL,
        stdout=out,
        stderr=err,
        creationflags=flags,
        close_fds=True,
        # PYTHONUNBUFFERED: stdout is a file here, so without it the last lines
        # before a kill sit in the buffer and are lost — the exact reason the
        # previous silent death left no traceback in server_out.txt.
        env={
            **os.environ,
            "PYTHONIOENCODING": "utf-8",
            "PYTHONUNBUFFERED": "1",
        },
    )
    print(f"engine launched pid={proc.pid} at {time.strftime('%Y-%m-%d %H:%M:%S')}")
    print(f"logs append to: {OUT}")
    print(f"              : {ERR}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
