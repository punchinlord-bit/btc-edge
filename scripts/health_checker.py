"""Autonomous health checker: keeps the BTC-Edge engine alive.

Runs as a SEPARATE process from the engine (so it can restart the engine when it
dies). Every ``CHECK_SECONDS`` it probes:

* ``GET /api/health`` — is the web/engine process responding?
* ``GET /api/btc-15m/ops`` — are any Command Deck components DEAD?

FAILURE POLICY — 3 CONSECUTIVE CHECKS = 45 SECONDS. ``CHECK_SECONDS`` is 15 and
``FAIL_THRESHOLD`` is 3, so a hard-down engine is restarted 45s after the first
failed probe. A restart force-kills the WHOLE process tree on the engine's three
ports (``taskkill /F /T /PID``) and then relaunches ``scripts/run_engine.py``
DETACHED, so the replacement survives the watchdog's own console teardown:

* ``8080``  — the uvicorn dashboard / ``/api/health`` listener
* ``4555``  — the passive Discord bridge (Firefox userscript ingress)
* ``54321`` — the engine's single-instance lock socket

It NEVER touches orders, balances, or risk — it only restarts a dead process.

ONE-SHOT MODES (used by ``scripts/start_autonomous_bot.bat``):

    --stop-orphans      kill every process tree holding 8080/4555/54321, then exit
    --checker-running   exit 0 if a watchdog already runs, 1 if the lock is free

Single instance is enforced by binding ``127.0.0.1:4557`` for the whole run, so a
5-minute launcher cycle can never stack duplicate watchdogs (and duplicate
restart alerts). Windows releases the port the instant the process dies.

Run with the venv python so ``sys.executable`` is the engine interpreter:
    .venv\\Scripts\\python.exe scripts/health_checker.py
"""

from __future__ import annotations

import contextlib
import json
import os
import subprocess
import sys
import time
import urllib.error
import urllib.request

# Subprocess console hardening: the watchdog runs under pythonw.exe (no console),
# so spawning a console app (powershell.exe / netstat.exe / taskkill.exe / wmic)
# WITHOUT this flag pops a VISIBLE window on every probe — the source of the
# "endless popups" while the engine is down.
_NO_WINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0)

# --- Windows console hardening (UTF-8) -------------------------------------
# This watchdog must NEVER die on an emoji ``print``. On a cp1252 console any
# ``UnicodeEncodeError`` here would kill the only process able to restart a dead
# engine, leaving production unsupervised. Force UTF-8 with ``errors="replace"``.
#
# ``pythonw.exe`` (the scheduled-task interpreter) has NO console, so
# ``sys.stdout``/``sys.stderr`` are None and every ``print`` would raise. Rebind
# them to the same append-only log the ``_log`` helper writes to, so a headless
# watchdog still leaves a full evidence trail on disk.
_LOG_PATH = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "hc_out.txt")
_ERR_PATH = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "hc_err.txt")
if sys.stdout is None:  # pragma: no cover - pythonw-only path
    sys.stdout = open(  # noqa: SIM115
        _LOG_PATH, "a", encoding="utf-8", errors="replace", buffering=1
    )
if sys.stderr is None:  # pragma: no cover - pythonw-only path
    sys.stderr = open(  # noqa: SIM115
        _ERR_PATH, "a", encoding="utf-8", errors="replace", buffering=1
    )

for _stream in (sys.stdout, sys.stderr):
    if hasattr(_stream, "reconfigure"):
        with contextlib.suppress(Exception):  # hardening must never block startup
            _stream.reconfigure(encoding="utf-8", errors="replace")

# 3 consecutive 15s probes = 45s total, which is the watchdog contract. A 15s
# cadence is cheap (``/api/health`` is a trivial JSON read) while still catching a
# hard-down engine inside 45s — a 30s cadence would take 90s to reach 3 failures.
CHECK_SECONDS = int(os.getenv("HC_CHECK_SECONDS", "15"))
FAIL_THRESHOLD = int(os.getenv("HC_FAIL_THRESHOLD", "3"))  # 3 x 15s = 45s of failure
# A COLD engine boot (LLM gate warmup, SQLite init, connector handshakes) takes
# ~3-4 minutes — far longer than the 45s FAIL_THRESHOLD. Without a grace window
# the checker would kill the engine MID-BOOT, relaunch it, kill it again, and
# loop forever: an engine that is merely slow to boot would never come up.
# While a launch grace is active and an engine process actually exists, an
# unreachable /api/health is treated as "starting", never as "dead".
STARTUP_GRACE_SECONDS = int(os.getenv("HC_STARTUP_GRACE_SECONDS", "420"))
HEALTH_URL = "http://127.0.0.1:8080/api/health"
OPS_URL = "http://127.0.0.1:8080/api/btc-15m/ops"
TELEGRAM_TOKEN = os.getenv("TELEGRAM_BOT_TOKEN", "")
TELEGRAM_CHAT_ID = os.getenv("TELEGRAM_CHAT_ID", "")
ENGINE_SCRIPT = "scripts/run_engine.py"
# The three ports owned by the engine's process tree. A restart must kill every
# owner of these ports, not just the ``run_engine.py`` parent: the venv parent
# spawns the real engine as a CHILD on the system interpreter, so killing the
# parent alone leaves the child holding 8080/4555/54321 and the replacement
# engine cannot bind ("Another BTC-Edge engine is already running").
ENGINE_PORTS = (
    int(os.getenv("HC_ENGINE_PORT", "8080")),
    int(os.getenv("HC_BRIDGE_PORT", "4555")),
    int(os.getenv("HC_LOCK_PORT", "54321")),
)
# The watchdog's OWN single-instance lock. The 1-click launcher runs on a
# 5-minute schedule and always launches the watchdog, so without this guard each
# cycle would spawn another checker and every restart would send duplicate
# Telegram alerts. A dedicated port keeps it away from the engine's three.
CHECKER_LOCK_PORT = int(os.getenv("HC_CHECKER_LOCK_PORT", "4557"))
# The dashboard/health port alone. Used to tell a slow BOOT (process alive, port
# not yet bound) from a genuine HANG (process alive AND port bound, no response).
ENGINE_PORT = ENGINE_PORTS[0]


def _stdout_is_our_log() -> bool:
    """True when ``sys.stdout`` already writes to ``_LOG_PATH``.

    Two launch paths land stdout on hc_out.txt: the pythonw rebind above and a
    ``cmd /c ... >> hc_out.txt`` scheduled-task action. In BOTH cases ``print``
    already persists the line, so the explicit append in ``_log`` would duplicate
    every entry and double the file size for no benefit.
    """
    try:
        name = getattr(sys.stdout, "name", None)
        return bool(name) and os.path.abspath(str(name)) == os.path.abspath(_LOG_PATH)
    except Exception:  # noqa: BLE001 - a weird stdout must never break logging
        return False


def _log(msg: str) -> None:
    line = f"[health-checker {time.strftime('%H:%M:%S')}] {msg}"
    try:
        print(line, flush=True)
    except Exception:  # noqa: BLE001 - a dead stdout must never kill the watchdog
        pass
    if _stdout_is_our_log():
        return
    # Belt-and-braces: even if stdout was rebound to a closed/None handle, keep
    # appending to the durable log so a silent death always leaves evidence.
    try:
        with open(_LOG_PATH, "a", encoding="utf-8", errors="replace") as fh:
            fh.write(line + "\n")
    except Exception:  # noqa: BLE001
        pass


# Monotonic timestamp of the last engine launch (watchdog start or a restart).
_launched_at: float | None = None


def _mark_launch() -> None:
    """Start (or restart) the boot-grace clock."""
    global _launched_at
    _launched_at = time.monotonic()


def _clear_launch() -> None:
    """The engine proved itself healthy — the grace window is over."""
    global _launched_at
    _launched_at = None


def _grace_left() -> float:
    """Seconds of boot grace still remaining (0.0 when not in grace)."""
    if _launched_at is None:
        return 0.0
    return max(0.0, STARTUP_GRACE_SECONDS - (time.monotonic() - _launched_at))


def _routed_chat_id(text: str) -> str:
    """Apply the shared Telegram routing firewall to an ops alert.

    Health-checker output is operator plumbing (restart notices, DEAD-component
    warnings) and must NEVER land in the public Knights group. ``guard_outbound_chat``
    is the single source of truth for that decision; the import is deferred and
    fail-safe so this standalone script still runs if ``src`` isn't on the path.
    """
    try:
        import sys
        from pathlib import Path

        src = str(Path(__file__).resolve().parents[1] / "src")
        if src not in sys.path:
            sys.path.insert(0, src)
        from btc_edge.telegram_routing import guard_outbound_chat

        return str(guard_outbound_chat(TELEGRAM_CHAT_ID, text))
    except Exception:  # noqa: BLE001 - never block an ops alert on the guard
        return str(TELEGRAM_CHAT_ID)


def _telegram(text: str) -> None:
    if not (TELEGRAM_TOKEN and TELEGRAM_CHAT_ID):
        return
    url = f"https://api.telegram.org/bot{TELEGRAM_TOKEN}/sendMessage"
    try:
        req = urllib.request.Request(
            url,
            data=json.dumps(
                {"chat_id": _routed_chat_id(text), "text": text[:4000]}
            ).encode(),
            headers={"Content-Type": "application/json"},
        )
        urllib.request.urlopen(req, timeout=10)
    except Exception as exc:  # noqa: BLE001 - alerting must never crash the checker
        _log(f"telegram alert failed: {exc}")


def _fetch(url: str) -> dict | None:
    try:
        with urllib.request.urlopen(url, timeout=8) as resp:
            return json.loads(resp.read().decode())
    except Exception:  # noqa: BLE001 - a probe must NEVER kill the watchdog
        # ``http.client.IncompleteRead`` / ``BadStatusLine`` / ``RemoteDisconnected``
        # inherit DIRECTLY from Exception (NOT OSError), so a narrow ``except``
        # tuple still lets an engine that dies MID-RESPONSE crash the checker.
        # Catch Exception so a truncated/malformed reply can never take it down.
        return None


def _engine_pids() -> list[int]:
    """Return PIDs of any python process running the engine script.

    ``wmic`` is deprecated and NOT present on current Windows 11 builds, so the
    PowerShell CIM query is the primary discovery path and ``wmic`` is kept only
    as a fallback for older hosts. This matters: when the lookup finds nothing,
    ``_restart_engine`` kills no one and the replacement engine exits with
    "Another BTC-Edge engine is already running" — so a crashed engine would
    never actually come back.
    """
    pids: list[int] = []
    if os.name != "nt":
        return pids

    def _collect(rows: list[str]) -> None:
        for row in rows:
            if "run_engine.py" not in row:
                continue
            parts = row.strip().split()
            if parts and parts[-1].isdigit():
                candidate = int(parts[-1])
                if candidate not in pids and candidate != os.getpid():
                    pids.append(candidate)

    # 1) PowerShell CIM — primary (wmic is gone on modern Windows).
    try:
        out = subprocess.run(
            [
                "powershell.exe",
                "-NoProfile",
                "-NonInteractive",
                "-Command",
                "Get-CimInstance Win32_Process -Filter "
                "\"(name='python.exe' OR name='pythonw.exe')\" "
                "| ForEach-Object { \"$($_.CommandLine) :: $($_.ProcessId)\" }",
            ],
            capture_output=True,
            text=True,
            timeout=25,
            creationflags=_NO_WINDOW,
        )
        _collect(out.stdout.splitlines())
    except Exception:  # noqa: BLE001 - discovery must never crash the checker
        pass

    # 2) wmic fallback for older hosts.
    if not pids:
        try:
            out = subprocess.run(
                ["wmic", "process", "where", "(name='python.exe' OR name='pythonw.exe')", "get", "processid,commandline"],
                capture_output=True, text=True, timeout=15,
                creationflags=_NO_WINDOW,
            )
            _collect(out.stdout.splitlines())
        except Exception:  # noqa: BLE001
            pass
    return pids


def _pids_on_ports(ports: tuple[int, ...] = ENGINE_PORTS) -> list[int]:
    """Return PIDs LISTENING on any of ``ports`` (Windows only).

    ``netstat -ano`` is the most portable discovery path on Windows 11 (``wmic``
    is gone and ``Get-NetTCPConnection`` needs a PowerShell module that may not be
    loaded in a headless task). This catches the *child* interpreter that actually
    owns the sockets when the venv parent spawned it — the case ``_engine_pids``
    misses, because the child's command line is the system ``python.exe`` running
    ``run_engine.py`` in a different argv shape.

    Only ``LISTENING`` rows are matched: an ``ESTABLISHED`` row would hand back the
    *client* PID (a browser tab, the Telegram poller) and killing that would be a
    real outage.
    """
    found: list[int] = []
    if os.name != "nt":
        return found
    wanted = {str(p) for p in ports}
    try:
        out = subprocess.run(
            ["netstat", "-ano", "-p", "TCP"],
            capture_output=True,
            text=True,
            timeout=20,
            creationflags=_NO_WINDOW,
        )
    except Exception:  # noqa: BLE001 - discovery must never crash the checker
        return found
    for line in (out.stdout or "").splitlines():
        parts = line.split()
        # TCP <local> <remote> <state> <pid>
        if len(parts) < 5 or parts[0].upper() != "TCP":
            continue
        if parts[3].upper() != "LISTENING":
            continue
        local = parts[1]
        if ":" not in local:
            continue
        port = local.rsplit(":", 1)[1]
        if port not in wanted:
            continue
        pid = parts[-1]
        if not pid.isdigit():
            continue
        candidate = int(pid)
        if candidate != os.getpid() and candidate not in found:
            found.append(candidate)
    return found


# Restart-loop bookkeeping: two restarts inside one run escalate to a manual alert.
_restart_count = 0
_manual_alert_ts = 0.0


def _kill_orphaned_ssh(remote_port: int = 4555, local_port: int = 4555) -> int:
    """Kill orphaned ``ssh.exe`` holding our reverse-tunnel bind (Windows only).

    A hard-killed engine leaves its ``ssh.exe`` child alive, which keeps the
    remote port bound and makes the replacement tunnel fail with "Remote port
    already in use" (dropping live Discord signals). This terminates ONLY
    ``ssh.exe`` processes whose command line carries our exact ``-R`` signature,
    so an unrelated operator SSH session is never touched. Returns PIDs killed.
    """
    if os.name != "nt":
        return 0
    sig = f"-R 127.0.0.1:{remote_port}:127.0.0.1:{local_port}"
    try:
        out = subprocess.run(
            [
                "powershell.exe",
                "-NoProfile",
                "-NonInteractive",
                "-Command",
                "Get-CimInstance Win32_Process -Filter \"Name='ssh.exe'\" | "
                f"Where-Object {{ $_.CommandLine -like '*{sig}*' }} | "
                "ForEach-Object { Stop-Process -Id $_.ProcessId -Force "
                "-ErrorAction SilentlyContinue; $_.ProcessId }",
            ],
            capture_output=True,
            text=True,
            timeout=20,
            creationflags=_NO_WINDOW,
        )
        pids = [
            ln.strip() for ln in (out.stdout or "").splitlines() if ln.strip().isdigit()
        ]
        if pids:
            _log(f"killed orphaned ssh tunnel process(es): {pids}")
        return len(pids)
    except Exception as exc:  # noqa: BLE001 - cleanup is best-effort
        _log(f"orphaned ssh sweep failed: {exc}")
        return 0


def _restart_engine() -> None:
    global _restart_count, _manual_alert_ts
    _log("restarting engine…")
    _restart_count += 1
    # Union of BOTH discovery paths: the argv match catches the venv parent, the
    # port match catches the child that really owns 8080/4555/54321. Deduplicate so
    # the same PID is never taskkilled twice.
    targets = _engine_pids() + _pids_on_ports(ENGINE_PORTS)
    targets = [pid for pid in dict.fromkeys(targets) if pid != os.getpid()]
    if targets:
        _log(f"killing engine process tree: {targets}")
    for pid in targets:
        with contextlib.suppress(Exception):
            # ``/T`` kills the whole tree: the parent's children inherit the port
            # bindings, so ``/PID`` alone leaves an orphan holding 8080/4555/54321.
            subprocess.run(
                ["taskkill", "/F", "/T", "/PID", str(pid)],
                capture_output=True,
                timeout=15,
                creationflags=_NO_WINDOW,
            )
    # The engine's reverse-SSH tunnel child (``ssh.exe -R 4555:4555``) survives a
    # hard engine kill and keeps the remote binding, so the replacement engine's
    # tunnel would fail with "Remote port already in use". Terminate it BEFORE
    # spawning so the new engine binds cleanly on its FIRST tunnel attempt.
    _kill_orphaned_ssh()
    time.sleep(3)
    log_dir = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    # A DETACHED child survives the watchdog's own console teardown: if this
    # checker runs from a console window the operator closes (or a scheduled task
    # that ends), a child in the same console is killed with it — leaving the
    # engine down and nothing left to restart it.
    flags = (
        getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0)
        | getattr(subprocess, "DETACHED_PROCESS", 0)
        | getattr(subprocess, "CREATE_NO_WINDOW", 0)
    )
    try:
        subprocess.Popen(
            [sys.executable, ENGINE_SCRIPT],
            cwd=log_dir,
            stdin=subprocess.DEVNULL,
            stdout=open(os.path.join(log_dir, "server_out.txt"), "a"),  # noqa: SIM115
            stderr=open(os.path.join(log_dir, "server_err.txt"), "a"),  # noqa: SIM115
            creationflags=flags,
            close_fds=True,
        )
        _mark_launch()  # a fresh boot gets the full grace window
        _telegram(
            "♻️ BTC-Edge engine was DOWN — health-checker restarted it "
            f"({time.strftime('%H:%M:%S')})."
        )
        # Two restarts inside one run means the engine is crash-looping: escalate
        # to a MANUAL INTERVENTION alert (rate-limited to once per 10 minutes).
        if _restart_count >= 2 and time.monotonic() - _manual_alert_ts >= 600:
            _manual_alert_ts = time.monotonic()
            _telegram(
                "🚨 MANUAL INTERVENTION REQUIRED — BTC-Edge engine restart loop "
                f"(restart #{_restart_count}). Check server_err.txt for the crash trace."
            )
    except Exception as exc:  # noqa: BLE001
        _log(f"restart failed: {exc}")


def _acquire_checker_lock(port: int = CHECKER_LOCK_PORT):
    """Bind a localhost socket so only ONE health checker can ever run.

    Windows frees the port the instant the process exits or crashes, so a crashed
    watchdog can never wedge the lock — exactly the same trick ``run_engine.py``
    uses on 54321. Returns the bound socket, or ``None`` if another checker holds
    it (the caller then exits quietly instead of double-alerting).
    """
    import socket

    s = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    if os.name == "nt":
        # SO_EXCLUSIVEADDRUSE prevents a second bind even with SO_REUSEADDR set.
        with contextlib.suppress(OSError):
            s.setsockopt(socket.SOL_SOCKET, socket.SO_EXCLUSIVEADDRUSE, 1)
    try:
        s.bind(("127.0.0.1", port))
        s.listen(1)
        return s
    except OSError:
        s.close()
        return None


def _stop_orphans() -> int:
    """Kill every process tree holding the engine's three ports.

    Called by ``scripts/start_autonomous_bot.bat`` BEFORE a fresh launch, and only
    when ``/api/health`` did not answer: a healthy engine is never touched. This
    reuses the same discovery paths as ``_restart_engine`` so the one-click
    launcher and the watchdog can never disagree about who owns 8080/4555/54321.

    Returns the number of PIDs killed.
    """
    targets = _engine_pids() + _pids_on_ports(ENGINE_PORTS)
    targets = [pid for pid in dict.fromkeys(targets) if pid != os.getpid()]
    if not targets:
        _log("no orphan engine listeners found")
        return 0
    _log(f"killing orphan engine PIDs: {targets}")
    for pid in targets:
        with contextlib.suppress(Exception):
            subprocess.run(
                ["taskkill", "/F", "/T", "/PID", str(pid)],
                capture_output=True,
                timeout=15,
                creationflags=_NO_WINDOW,
            )
    return len(targets)


def _dead_components() -> list[str]:
    data = _fetch(OPS_URL)
    if not data:
        return []
    return [
        c["name"]
        for c in data.get("components", [])
        if c["status"] in ("DEAD", "ERROR")
    ]


# Tunnel-DOWN + heartbeat bookkeeping.
_tunnel_down_alert_ts = 0.0
_last_heartbeat_ts = 0.0
HEARTBEAT_INTERVAL = int(os.getenv("HC_HEARTBEAT_SECONDS", "3600"))


def _tunnel_up(data: dict | None) -> bool | None:
    """``True``/``False`` from /api/health's ``tunnel.up``, else ``None``."""
    if not isinstance(data, dict):
        return None
    tunnel = data.get("tunnel")
    if not isinstance(tunnel, dict) or "up" not in tunnel:
        return None
    return bool(tunnel["up"])


def _send_heartbeat(health: dict | None, dead: list[str]) -> None:
    """Hourly 'all-clear' ping to the admin DM so the operator KNOWS it's alive."""
    global _last_heartbeat_ts
    now = time.monotonic()
    if now - _last_heartbeat_ts < HEARTBEAT_INTERVAL:
        return
    _last_heartbeat_ts = now
    tunnel = _tunnel_up(health)
    tunnel_s = "UP" if tunnel is True else ("DOWN" if tunnel is False else "unknown")
    lanes = "all lanes healthy" if not dead else "DEAD: " + ", ".join(dead)
    _telegram(
        f"🟢 BTC-Edge all-clear ({time.strftime('%H:%M:%S')})\n"
        "• Engine: HEALTHY\n"
        f"• Tunnel: {tunnel_s}\n"
        f"• Command Deck: {lanes}"
    )


def main() -> None:
    global _restart_count, _tunnel_down_alert_ts
    _log("health-checker started (watching engine + Command Deck)")
    fails = 0
    alerted_dead: set[str] = set()
    # Grace from the WRONG moment is worse than no grace: a checker started
    # alongside an already-booting engine would otherwise kill it at 90s.
    _mark_launch()
    while True:
        try:
            health = _fetch(HEALTH_URL)
            healthy = health is not None
            dead = _dead_components() if healthy else []
            if healthy:
                _restart_count = 0
                fails = 0
                _clear_launch()
                for name in dead:
                    if name not in alerted_dead:
                        alerted_dead.add(name)
                        _telegram(f"🚨 BTC-Edge component DEAD: {name}")
                for name in list(alerted_dead):
                    if name not in dead:
                        alerted_dead.discard(name)
                # TUNNEL guard: the reverse-SSH tunnel is the ONLY path for live
                # Discord signals. Alert (rate-limited 10 min) when it drops so a
                # silent signal outage can never go unnoticed.
                if (
                    _tunnel_up(health) is False
                    and time.monotonic() - _tunnel_down_alert_ts >= 600
                ):
                    _tunnel_down_alert_ts = time.monotonic()
                    _telegram(
                        "🔴 BTC-Edge TUNNEL DOWN — reverse-SSH to the Vultr relay is down. "
                        "Live Discord signals are interrupted until it recovers."
                    )
                _send_heartbeat(health, dead)
                _log(f"OK (dead={dead or 'none'})")
            else:
                # BOOT GRACE. A COLD engine takes 3-4 minutes to bind 8080 (LLM gate
                # warmup, SQLite init, connector handshakes), so a 45s failure budget
                # would kill a healthy engine MID-BOOT, relaunch it, and loop forever.
                # The engine counts as "booting" when a run_engine.py process EXISTS
                # but 8080 is not yet LISTENING. That also keeps HANG detection sharp:
                # a wedged engine still HOLDS 8080, so ``not listening`` is false and it
                # is restarted at 45s exactly as intended. The launcher starts engines
                # too (not just this watchdog), so the check must be process-based and
                # not depend on ``_launched_at`` having been set here.
                engine_alive = bool(_engine_pids())
                engine_bound = bool(_pids_on_ports((ENGINE_PORT,)))
                # A live-but-unbound engine is EITHER still booting OR hung. Start the
                # grace clock the first time we observe it (a launcher-started engine
                # needs its full boot window), then treat a still-unbound engine after
                # grace expiry as a HANG. A GONE process is a CRASH and must fail fast
                # (never be masked by the grace window).
                if engine_alive and not engine_bound and _launched_at is None:
                    _mark_launch()
                booting = engine_alive and _grace_left() > 0.0
                if booting:
                    _log(
                        f"engine still booting (grace {_grace_left():.0f}s left) "
                        "— not counting as a failure"
                    )
                    fails = 0
                else:
                    fails += 1
                    _log(f"engine unreachable ({fails}/{FAIL_THRESHOLD})")
                    if fails >= FAIL_THRESHOLD:
                        _restart_engine()
                        fails = 0
        except Exception as exc:  # noqa: BLE001 - the watchdog must NEVER die
            _log(f"probe loop error (continuing): {exc}")
            try:
                import traceback

                with open(_ERR_PATH, "a", encoding="utf-8", errors="replace") as fh:
                    fh.write(
                        f"[health-checker {time.strftime('%Y-%m-%d %H:%M:%S')}] "
                        f"UNHANDLED:\n{traceback.format_exc()}\n"
                    )
            except Exception:  # noqa: BLE001 - a dead log must not mask the error
                pass
        time.sleep(CHECK_SECONDS)


if __name__ == "__main__":
    # A native fault (access violation / segfault) kills this watchdog with NO
    # traceback and leaves production unsupervised. faulthandler dumps the stack
    # to stderr so even a hard crash leaves evidence in hc_err.txt.
    with contextlib.suppress(Exception):
        import faulthandler

        faulthandler.enable()
    _args = sys.argv[1:]
    # ``--stop-orphans`` is a one-shot mode used by the 1-click launcher
    # (``scripts/start_autonomous_bot.bat``) to clear a wedged engine before it
    # relaunches. It never starts the watch loop and never launches anything.
    if "--stop-orphans" in _args:
        _stop_orphans()
        raise SystemExit(0)
    # ``--checker-running`` is a probe: exit 0 when a watchdog already holds the
    # lock, exit 1 when the port is free. The launcher uses it to avoid spawning
    # a duplicate watchdog on its 5-minute cycle.
    if "--checker-running" in _args:
        _probe = _acquire_checker_lock()
        if _probe is None:
            raise SystemExit(0)
        _probe.close()
        raise SystemExit(1)
    # Hold the watchdog lock for the whole run. A second checker exits instantly
    # instead of racing this one on restarts and duplicate alerts.
    _lock = _acquire_checker_lock()
    if _lock is None:
        _log("another health checker already holds port "
             f"{CHECKER_LOCK_PORT} — exiting")
        raise SystemExit(0)
    try:
        main()
    finally:
        _lock.close()
