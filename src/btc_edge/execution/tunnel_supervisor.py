"""Built-in reverse-SSH tunnel supervisor for the btc-edge engine.

Runs the reverse tunnel (Vultr relay ``216.128.145.39:4555`` -> local
``127.0.0.1:4555`` Discord bridge) as a background asyncio task INSIDE the engine
process, replacing the separate desktop console launcher. Handles reconnect
backoff with jitter, UP/DOWN state tracking, Telegram alerts on outage/recovery,
and clean child-``ssh`` teardown on engine shutdown.
"""

from __future__ import annotations

import asyncio
import logging
import os
import random
import shutil
import subprocess
import time
from dataclasses import dataclass
from typing import Any

logger = logging.getLogger(__name__)

DEFAULT_TUNNEL_HOST = "216.128.145.39"
DEFAULT_TUNNEL_USER = "rdpuser"
DEFAULT_TUNNEL_REMOTE_PORT = 4555
DEFAULT_TUNNEL_LOCAL_PORT = 4555
DEFAULT_TUNNEL_KEY_PATH = "~/.ssh/id_ed25519"

# Minimum seconds an ``ssh`` process must stay alive before we brand it "up".
# A failed connect exits in well under a second; requiring 3s means a
# connection-refused/timeout storm is never reported as a real drop.
MIN_UP_DURATION_S = 3.0

# Reconnect backoff: start at BASE, double to MAX, add uniform jitter so a
# fleet of reconnect attempts never thundering-herds the VPS on the same second.
BACKOFF_BASE_S = 2.0
BACKOFF_MAX_S = 60.0
BACKOFF_JITTER_S = 2.0

# Minimum interval between DOWN alerts (debounce the ~21s timeout storm).
DOWN_ALERT_MIN_INTERVAL_S = 300.0
# After this long continuously down, re-alert (sustained-outage reminder).
SUSTAINED_OUTAGE_REALERT_S = 900.0


@dataclass(slots=True)
class TunnelConfig:
    host: str = DEFAULT_TUNNEL_HOST
    user: str = DEFAULT_TUNNEL_USER
    remote_port: int = DEFAULT_TUNNEL_REMOTE_PORT
    local_port: int = DEFAULT_TUNNEL_LOCAL_PORT
    key_path: str = DEFAULT_TUNNEL_KEY_PATH
    ssh_path: str = "ssh"


class ReverseSshTunnelSupervisor:
    """Supervise one reverse SSH tunnel with state tracking + Telegram alerts."""

    def __init__(self, config: TunnelConfig | None = None, alerter: Any = None) -> None:
        self.config = config or TunnelConfig()
        self.alerter = alerter  # TelegramAlerter (or None in tests)
        self.up = False
        self.last_error = ""
        self.last_transition_ts = 0.0
        self.reconnect_attempts = 0
        self.started_at = time.time()
        self._proc: asyncio.subprocess.Process | None = None
        self._task: asyncio.Task | None = None
        self._stopped = False
        self._dropped_before = False  # True after the first real UP->DOWN
        self._backoff_s = BACKOFF_BASE_S
        self._down_since = 0.0
        self._last_down_alert_ts = 0.0

    # -- public surface -----------------------------------------------------

    def target(self) -> str:
        return f"{self.config.user}@{self.config.host}:{self.config.remote_port}"

    def local(self) -> str:
        return f"127.0.0.1:{self.config.local_port}"

    def snapshot(self) -> dict[str, Any]:
        """The tunnel state block exposed on the engine health endpoint."""
        return {
            "up": self.up,
            "target": self.target(),
            "local": self.local(),
            "last_error": self.last_error,
            "last_transition_ts": self.last_transition_ts,
            "reconnect_attempts": self.reconnect_attempts,
            "backoff_s": round(self._backoff_s, 1),
            "down_for_s": round((time.time() - self._down_since) if self._down_since else 0.0, 1),
        }

    def start(self) -> asyncio.Task:
        """Start the supervisor loop (idempotent).

        Uses the RUNNING loop when inside one, else the SET loop — the engine
        ``set``s its loop via ``asyncio.set_event_loop`` before serving, so the
        module-level ``asyncio.create_task`` (which needs a *running* loop) would
        raise ``no running event loop`` here.
        """
        if self._task is not None and not self._task.done():
            return self._task
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            loop = asyncio.get_event_loop()
        self._task = loop.create_task(self._run(), name="reverse-ssh-tunnel")
        return self._task

    def shutdown(self) -> None:
        """Synchronous best-effort teardown: kill the child ``ssh`` + mark stopped.

        Safe to call from a ``finally`` without a running event loop — the child
        ``ssh.exe`` is hard-terminated so an orphaned process can never hold the
        remote ``4555`` binding after the engine exits.
        """
        self._stopped = True
        if self._proc is not None and self._proc.returncode is None:
            try:
                self._proc.terminate()
            except ProcessLookupError:  # pragma: no cover - already gone
                pass

    async def stop(self) -> None:
        """Async teardown: shutdown + cancel/await the loop task."""
        self.shutdown()
        if self._task is not None:
            self._task.cancel()
            try:
                await self._task
            except (asyncio.CancelledError, Exception):  # noqa: BLE001
                pass

    # -- internals ----------------------------------------------------------

    def _expanded_key_path(self) -> str:
        p = self.config.key_path
        if p.startswith("~/"):
            p = os.path.join(os.path.expanduser("~"), p[2:])
        return p

    def _ssh_argv(self) -> list[str]:
        cfg = self.config
        return [
            cfg.ssh_path,
            "-N",
            "-o", "BatchMode=yes",
            "-o", "ExitOnForwardFailure=yes",
            "-o", "ServerAliveInterval=15",
            "-o", "ServerAliveCountMax=3",
            "-o", "ConnectTimeout=10",
            "-o", "StrictHostKeyChecking=accept-new",
            "-R", f"127.0.0.1:{cfg.remote_port}:127.0.0.1:{cfg.local_port}",
            "-i", self._expanded_key_path(),
            f"{cfg.user}@{cfg.host}",
        ]

    async def _spawn(self) -> asyncio.subprocess.Process | None:
        argv = self._ssh_argv()
        resolved = shutil.which(self.config.ssh_path)
        if resolved:
            argv = [resolved] + argv[1:]
        # ``ssh`` is a console app; when the engine runs under ``pythonw.exe`` (no
        # console) it would otherwise open a VISIBLE console window on every spawn —
        # the "window that keeps popping up" during tunnel reconnects. CREATE_NO_WINDOW
        # keeps the child fully headless on Windows.
        creationflags = getattr(subprocess, "CREATE_NO_WINDOW", 0) if os.name == "nt" else 0
        try:
            return await asyncio.create_subprocess_exec(
                *argv,
                stdin=asyncio.subprocess.DEVNULL,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
                creationflags=creationflags,
            )
        except OSError as exc:  # noqa: BLE001 - report, don't crash the loop
            self.last_error = f"ssh spawn failed: {exc}"
            logger.warning("tunnel: %s", self.last_error)
            return None

    async def _drain_reason(self, proc: asyncio.subprocess.Process) -> str:
        """Classify the disconnect from the child's stderr (best-effort)."""
        try:
            if proc.stderr is not None:
                data = await proc.stderr.read()
                return self._classify_reason(data.decode("utf-8", "replace"))
        except Exception:  # noqa: BLE001 - a read miss must not lose the drop
            pass
        return ""

    @staticmethod
    def _classify_reason(text: str) -> str:
        low = text.lower()
        if "connection reset" in low:
            return "Connection reset"
        if "connection timed out" in low or "timed out" in low:
            return "Connection timed out"
        if "connection refused" in low:
            return "Connection refused"
        if "host key verification failed" in low:
            return "Host key verification failed"
        if "permission denied" in low:
            return "Permission denied (auth)"
        if "remote port forwarding failed" in low or "cannot bind" in low:
            return "Remote port already in use"
        for line in text.splitlines():
            line = line.strip()
            if line:
                return line[:80]
        return ""

    def _next_backoff(self) -> float:
        b = min(BACKOFF_MAX_S, self._backoff_s)
        self._backoff_s = min(BACKOFF_MAX_S, self._backoff_s * 2.0)
        return b + random.uniform(0.0, BACKOFF_JITTER_S)

    def _reset_backoff(self) -> None:
        self._backoff_s = BACKOFF_BASE_S

    # -- transitions + alerts ----------------------------------------------

    async def _mark_up(self) -> None:
        was_up = self.up
        self.up = True
        self.last_transition_ts = time.time()
        self._down_since = 0.0
        self._reset_backoff()
        if was_up:
            return
        if self._dropped_before:
            logger.info("tunnel RECOVERED: %s -> %s", self.target(), self.local())
            await self._alert(
                f"🟢 TUNNEL RECOVERED\nReverse SSH tunnel to {self.target()} -> "
                f"{self.local()} is back UP."
            )
        else:
            logger.info("tunnel UP (initial): %s -> %s", self.target(), self.local())

    async def _mark_down(self, reason: str) -> None:
        self.up = False
        self.last_error = reason
        self.last_transition_ts = time.time()
        if not self._down_since:
            self._down_since = time.time()
        self._dropped_before = True
        now = time.time()
        logger.warning("tunnel DOWN: %s (%s)", self.target(), reason or "unknown")
        if now - self._last_down_alert_ts >= DOWN_ALERT_MIN_INTERVAL_S:
            self._last_down_alert_ts = now
            await self._alert(
                f"🔴 TUNNEL DOWN\nReverse SSH tunnel to {self.target()} -> {self.local()} "
                f"lost connection.\nReason: {reason or 'unknown'}\n"
                f"Check the RDP/VPS — live Discord signals may be interrupted."
            )

    async def _maybe_sustained_realert(self) -> None:
        if self.up or not self._down_since:
            return
        now = time.time()
        down_for = now - self._down_since
        if (
            down_for >= SUSTAINED_OUTAGE_REALERT_S
            and now - self._last_down_alert_ts >= DOWN_ALERT_MIN_INTERVAL_S
        ):
            self._last_down_alert_ts = now
            await self._alert(
                f"🔴 TUNNEL STILL DOWN\nReverse SSH tunnel to {self.target()} has been "
                f"down for {down_for / 60.0:.0f} min.\nLast error: {self.last_error or 'unknown'}"
            )

    async def _alert(self, text: str) -> None:
        if self.alerter is None or not getattr(self.alerter, "enabled", False):
            return
        # Fire-and-forget with its own retry, so a Telegram outage during a
        # network drop can never block the reconnect loop.
        asyncio.create_task(self._alert_with_retry(text))

    async def _alert_with_retry(self, text: str, retries: int = 3) -> None:
        for attempt in range(retries):
            try:
                await self.alerter.send_dm(text)
                return
            except Exception as exc:  # noqa: BLE001 - retry, then drop
                logger.debug("tunnel alert send failed (attempt %d): %s", attempt + 1, exc)
                await asyncio.sleep(2 ** attempt)

    # -- main loop ----------------------------------------------------------

    def _kill_stale_local_tunnels(self) -> int:
        """Kill orphaned local ``ssh`` processes holding our reverse-tunnel bind.

        A hard-killed engine can orphan its ``ssh.exe`` child, which keeps the
        remote port bound and makes every subsequent reconnect fail with
        "Remote port already in use" (dropping live Discord signals). On Windows
        we sweep for ``ssh.exe`` whose command line carries our exact ``-R``
        signature and terminate them before the first spawn, so a cold restart
        never fights a zombie tunnel. Best-effort: never raises.
        """
        if os.name != "nt":
            return 0
        sig = f"-R 127.0.0.1:{self.config.remote_port}:127.0.0.1:{self.config.local_port}"
        script = (
            "Get-CimInstance Win32_Process -Filter \"Name='ssh.exe'\" | "
            f"Where-Object {{ $_.CommandLine -like '*{sig}*' }} | "
            "ForEach-Object { Stop-Process -Id $_.ProcessId -Force "
            "-ErrorAction SilentlyContinue; $_.ProcessId }"
        )
        try:
            out = subprocess.run(
                [
                    "powershell.exe",
                    "-NoProfile",
                    "-NonInteractive",
                    "-Command",
                    script,
                ],
                capture_output=True,
                text=True,
                timeout=20,
                creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
            )
            pids = [
                ln.strip()
                for ln in (out.stdout or "").splitlines()
                if ln.strip().isdigit()
            ]
            if pids:
                logger.warning(
                    "tunnel: killed %d stale ssh tunnel process(es) %s holding %s",
                    len(pids),
                    pids,
                    self.target(),
                )
            return len(pids)
        except Exception as exc:  # noqa: BLE001 - cleanup is best-effort
            logger.debug("tunnel stale-ssh sweep failed: %s", exc)
            return 0

    async def _run(self) -> None:
        self._kill_stale_local_tunnels()
        while not self._stopped:
            self.reconnect_attempts += 1
            proc = await self._spawn()
            if proc is None:
                await self._mark_down(self.last_error or "ssh spawn failed")
                await self._maybe_sustained_realert()
                await asyncio.sleep(self._next_backoff())
                continue
            self._proc = proc
            wait_task = asyncio.create_task(proc.wait())
            done, pending = await asyncio.wait({wait_task}, timeout=MIN_UP_DURATION_S)
            if pending:
                # Still alive past the grace period -> the tunnel established.
                await self._mark_up()
            try:
                rc = await wait_task
            except Exception:  # noqa: BLE001
                rc = proc.returncode if proc.returncode is not None else -1
            self._proc = None
            reason = await self._drain_reason(proc)
            if self.up:
                await self._mark_down(reason or f"ssh exited (rc={rc})")
            else:
                # Never established: a connect failure, not a drop.
                self.last_error = reason or f"connect failed (rc={rc})"
                self.last_transition_ts = time.time()
                if not self._down_since:
                    self._down_since = time.time()
                logger.warning("tunnel connect failed: %s", self.last_error)
            if self._stopped:
                break
            await self._maybe_sustained_realert()
            await asyncio.sleep(self._next_backoff())


#: Process-wide tunnel supervisor singleton (wired by ``run_engine.py``, read by
#: the health endpoint). ``None`` means the tunnel lane is disabled/unwired.
_tunnel_supervisor: ReverseSshTunnelSupervisor | None = None


def set_tunnel_supervisor(sup: ReverseSshTunnelSupervisor | None) -> None:
    """Register (or clear) the process-wide tunnel supervisor."""
    global _tunnel_supervisor
    _tunnel_supervisor = sup


def get_tunnel_supervisor() -> ReverseSshTunnelSupervisor | None:
    """Return the process-wide tunnel supervisor, or ``None`` when unwired."""
    return _tunnel_supervisor


