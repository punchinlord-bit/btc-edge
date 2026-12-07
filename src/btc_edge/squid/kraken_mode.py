"""Admin Kraken Mode ON/OFF kill-switch — atomic, persisted, UTF-8 safe.

When the admin is experimenting, Kraken must be switchable OFF so picks/signals
are NOT broadcast to chat channels and NOT dispatched to follower wallets. The
flag is persisted to ``data/kraken_mode.json`` with an atomic write (temp +
``os.replace``) so a restart preserves the admin's choice. ``KRAKEN_MODE_ENABLED``
env is honoured as an explicit override (defaults to ON when unset).
"""

from __future__ import annotations

import json
import logging
import os
import threading
import time
from pathlib import Path

logger = logging.getLogger(__name__)

_DEFAULT_PATH = "data/kraken_mode.json"

_lock = threading.RLock()
_cache: dict[str, float | None | bool] = {"value": None, "mtime": 0.0}


def _path() -> Path:
    return Path(os.getenv("KRAKEN_MODE_PATH", _DEFAULT_PATH))


def _env_override() -> bool | None:
    raw = os.getenv("KRAKEN_MODE_ENABLED", "").strip().lower()
    if raw in ("1", "true", "yes", "on"):
        return True
    if raw in ("0", "false", "no", "off"):
        return False
    return None


def is_kraken_mode_enabled() -> bool:
    """Return the persisted Kraken mode (ON by default)."""
    env = _env_override()
    if env is not None:
        return env
    p = _path()
    try:
        mtime = p.stat().st_mtime if p.exists() else 0.0
        with _lock:
            if _cache["value"] is not None and mtime == _cache["mtime"]:
                return bool(_cache["value"])
        # Strict UTF-8 read (never cp1252) so a corrupted flag fails closed to ON
        # via the except below rather than crashing the listener.
        data = json.loads(p.read_text(encoding="utf-8"))
        val = bool(data.get("enabled", True))
        with _lock:
            _cache["value"] = val
            _cache["mtime"] = mtime
        return val
    except Exception as exc:  # noqa: BLE001 - missing/corrupt flag defaults to ON
        logger.debug("kraken mode read failed (defaulting ON): %s", exc)
        return True


def set_kraken_mode(enabled: bool) -> bool:
    """Atomically persist the Kraken mode and update the in-process cache."""
    p = _path()
    p.parent.mkdir(parents=True, exist_ok=True)
    tmp = p.with_suffix(".json.tmp")
    payload = json.dumps({"enabled": bool(enabled), "updated_at": time.time()})
    # Write strict UTF-8, then atomic rename so a crash never leaves a torn file.
    tmp.write_text(payload, encoding="utf-8")
    os.replace(tmp, p)
    with _lock:
        _cache["value"] = bool(enabled)
        _cache["mtime"] = p.stat().st_mtime
    return bool(enabled)


def env_override_active() -> bool:
    """True when ``KRAKEN_MODE_ENABLED`` is set, which overrides the persisted flag
    and blocks the dashboard toggle from taking effect."""
    return _env_override() is not None


__all__ = ["env_override_active", "is_kraken_mode_enabled", "set_kraken_mode"]
