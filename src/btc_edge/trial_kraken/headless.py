"""Silent / headless process + watchdog helpers (Windows and cross-platform).

Eliminates flashing console windows and foreground focus-steals from watchdog,
``supervisor.py`` and worker subprocesses by:

* applying ``CREATE_NO_WINDOW`` (+ ``DETACHED_PROCESS`` for daemons) and a
  hidden ``STARTUPINFO`` (``STARTF_USESHOWWINDOW`` + ``SW_HIDE``) on Windows,
* coalescing rapid watchdog restarts/health-checks with a minimum cooldown, and
* honoring ``WATCHDOG_SILENT_MODE`` (default on) so routine recovery stays quiet.

All helpers degrade to plain ``subprocess`` on non-Windows platforms.
"""

from __future__ import annotations

import os
import subprocess  # noqa: S404  # nosec B404 - fixed argv, no shell, used only for spawn
import sys
import time
from collections.abc import Sequence
from typing import Any


def silent_mode_enabled() -> bool:
    """True when the watchdog should stay quiet on screen (default ON)."""
    return os.getenv("WATCHDOG_SILENT_MODE", "true").strip().lower() in (
        "1", "true", "yes", "on",
    )


def _windows_creationflags(detached: bool = False) -> int:
    flags = subprocess.CREATE_NO_WINDOW
    if detached:
        flags |= subprocess.DETACHED_PROCESS | subprocess.CREATE_NEW_PROCESS_GROUP
    return flags


def _hidden_startupinfo() -> Any:
    """A ``STARTUPINFO`` that hides the child window (Windows only)."""
    if sys.platform != "win32":
        return None
    si = subprocess.STARTUPINFO()
    si.dwFlags |= subprocess.STARTF_USESHOWWINDOW
    si.wShowWindow = 0  # SW_HIDE
    return si


def silent_popen(
    args: Sequence[str],
    *,
    detached: bool = False,
    cwd: str | None = None,
    stdout: Any = None,
    stderr: Any = None,
    **kwargs: Any,
) -> subprocess.Popen:
    """Spawn a subprocess WITHOUT a flashing console window.

    On Windows this sets ``CREATE_NO_WINDOW`` (and ``DETACHED_PROCESS`` when
    ``detached=True``) plus a hidden ``STARTUPINFO``. On POSIX it passes through
    unchanged. The caller may supply ``stdout``/``stderr`` handles to keep the
    child's logs append-only (never truncating prior evidence).
    """
    if sys.platform == "win32":
        kwargs.setdefault("creationflags", _windows_creationflags(detached))
        kwargs.setdefault("startupinfo", _hidden_startupinfo())
    kwargs.setdefault("stdin", subprocess.DEVNULL)
    if stdout is not None:
        kwargs["stdout"] = stdout
    if stderr is not None:
        kwargs["stderr"] = stderr
    return subprocess.Popen(list(args), cwd=cwd, **kwargs)  # noqa: S603  # nosec B603


def silent_run(
    args: Sequence[str],
    *,
    detached: bool = False,
    cwd: str | None = None,
    timeout: float | None = None,
    **kwargs: Any,
) -> subprocess.CompletedProcess:
    """Run a subprocess to completion WITHOUT a flashing console window."""
    if sys.platform == "win32":
        kwargs.setdefault("creationflags", _windows_creationflags(detached))
        kwargs.setdefault("startupinfo", _hidden_startupinfo())
    kwargs.setdefault("stdin", subprocess.DEVNULL)
    return subprocess.run(list(args), cwd=cwd, timeout=timeout, **kwargs)  # noqa: S603  # nosec B603


class WatchdogCoalescer:
    """Coalesces rapid watchdog restarts/health-checks with a minimum cooldown.

    A flappy check cannot rapid-fire restarts: ``should_act(key)`` returns True
    at most once per ``cooldown_sec`` per key. ``should_alert(key)`` gates the
    (rare) admin Telegram alert on an independent, longer cooldown.
    """

    def __init__(
        self,
        *,
        cooldown_sec: float = 10.0,
        alert_cooldown_sec: float = 300.0,
        now_fn: Any = None,
    ) -> None:
        self.cooldown_sec = cooldown_sec
        self.alert_cooldown_sec = alert_cooldown_sec
        self._now = now_fn or time.monotonic
        self._last_act: dict[str, float] = {}
        self._last_alert: dict[str, float] = {}

    def should_act(self, key: str) -> bool:
        now = self._now()
        last = self._last_act.get(key)
        if last is None or now - last >= self.cooldown_sec:
            self._last_act[key] = now
            return True
        return False

    def should_alert(self, key: str) -> bool:
        now = self._now()
        last = self._last_alert.get(key)
        if last is None or now - last >= self.alert_cooldown_sec:
            self._last_alert[key] = now
            return True
        return False

    def reset(self, key: str) -> None:
        self._last_act.pop(key, None)
        self._last_alert.pop(key, None)


__all__ = [
    "WatchdogCoalescer",
    "silent_mode_enabled",
    "silent_popen",
    "silent_run",
]
