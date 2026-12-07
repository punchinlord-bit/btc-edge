"""ROUGH_SEAS — autonomous volatility state + paid-member pause warning.

ROUGH_SEAS is a binary "rough seas" volatility flag, DISTINCT from the Kraken
Mode kill-switch. Kraken Mode is the admin's broadcast ON/OFF gate; ROUGH_SEAS is
a market-condition flag (autonomous or admin-forced) that tells paid members to
PAUSE their wallets when Kalshi is unstable — sharp swings, choppy quotes, and
rapid loss spikes that can shred a wager in a single candle.

Detection is hysteresis-gated so it never flaps on a single tick or minor noise:

* ENTER when ``rough_seas_score >= ENTER_THRESHOLD`` sustained for ``enter_hold_sec``.
* EXIT only after ``rough_seas_score <= CLEAR_THRESHOLD`` sustained for
  ``clear_hold_sec`` AND ``cooldown_sec`` elapsed since entry.

An admin override (``set_rough_seas_mode``) wins over the autonomous detector and
is persisted atomically to ``data/rough_seas_mode.json`` (UTF-8, temp + ``os.replace``)
— the same convention as :mod:`btc_edge.squid.kraken_mode`. ``ROUGH_SEAS_MODE`` env
is honoured as an explicit override when set.

Pure scoring + state-machine functions live here for direct unit testing; no I/O
is performed except inside the persistence helpers.
"""

from __future__ import annotations

import json
import logging
import os
import threading
import time
from pathlib import Path
from typing import Any

logger = logging.getLogger(__name__)

# Hysteresis thresholds (calibrated for 15M crypto binaries; tunable).
ENTER_THRESHOLD = 0.65
CLEAR_THRESHOLD = 0.35
ENTER_HOLD_SEC = 60.0
CLEAR_HOLD_SEC = 180.0
COOLDOWN_SEC = 300.0

_DEFAULT_PATH = "data/rough_seas_mode.json"


# --------------------------------------------------------------------------- #
# Pure scoring
# --------------------------------------------------------------------------- #
def whip_score(*, reversals: int, flip_count: int) -> float:
    """0..1 chop/reversal score — higher = more whipsaw."""
    return round(min(1.0, float(reversals) / 6.0) * 0.6 + min(1.0, float(flip_count) / 4.0) * 0.4, 4)


def instability_score(*, spread_cents: float, book_gaps: int, reject_rate: float) -> float:
    """0..1 quote/spread/execution instability score."""
    return round(
        min(1.0, float(spread_cents) / 12.0) * 0.4
        + min(1.0, float(book_gaps) / 4.0) * 0.3
        + min(1.0, max(0.0, float(reject_rate))) * 0.3,
        4,
    )


def loss_cluster_score(*, recent_loss_cents: float, loss_spike_cents: float) -> float:
    """0..1 rapid loss/drawdown spike score (amounts are non-negative cents)."""
    return round(
        min(1.0, float(recent_loss_cents) / 500.0) * 0.5
        + min(1.0, float(loss_spike_cents) / 300.0) * 0.5,
        4,
    )


def compute_rough_seas_score(
    *,
    reversals: int = 0,
    flip_count: int = 0,
    spread_cents: float = 0.0,
    book_gaps: int = 0,
    reject_rate: float = 0.0,
    recent_loss_cents: float = 0.0,
    loss_spike_cents: float = 0.0,
) -> float:
    """Composite 0..1 rough-seas score from the three sub-scores."""
    whip = whip_score(reversals=reversals, flip_count=flip_count)
    instability = instability_score(
        spread_cents=spread_cents, book_gaps=book_gaps, reject_rate=reject_rate
    )
    loss = loss_cluster_score(
        recent_loss_cents=recent_loss_cents, loss_spike_cents=loss_spike_cents
    )
    return round(whip * 0.4 + instability * 0.35 + loss * 0.25, 4)



# --------------------------------------------------------------------------- #
# Hysteresis state machine
# --------------------------------------------------------------------------- #
class RoughSeasDetector:
    """Hysteresis state machine over a rolling telemetry stream.

    Enter only on SUSTAINED high scores; exit only on SUSTAINED calm plus a
    cooldown so a single tick or a brief lull can never flap the flag.
    """

    def __init__(
        self,
        *,
        enter_threshold: float = ENTER_THRESHOLD,
        clear_threshold: float = CLEAR_THRESHOLD,
        enter_hold_sec: float = ENTER_HOLD_SEC,
        clear_hold_sec: float = CLEAR_HOLD_SEC,
        cooldown_sec: float = COOLDOWN_SEC,
    ) -> None:
        self.enter_threshold = enter_threshold
        self.clear_threshold = clear_threshold
        self.enter_hold_sec = enter_hold_sec
        self.clear_hold_sec = clear_hold_sec
        self.cooldown_sec = cooldown_sec
        self.active = False
        self.score = 0.0
        self.entered_at = 0.0
        self.cleared_at = 0.0
        self.episode = 0
        self._enter_breach_since: float | None = None
        self._clear_since: float | None = None

    def observe(self, *, ts: float, score: float) -> str:
        """Feed one score sample; return ``"entered"`` / ``"exited"`` / ``""``."""
        self.score = round(float(score), 4)
        if not self.active:
            if self.score >= self.enter_threshold:
                if self._enter_breach_since is None:
                    self._enter_breach_since = ts
                elif (ts - self._enter_breach_since) >= self.enter_hold_sec:
                    self._activate(ts)
                    return "entered"
            else:
                self._enter_breach_since = None
            return ""
        # active: only clear after sustained calm AND the entry cooldown elapsed.
        if self.score <= self.clear_threshold:
            if (ts - self.entered_at) < self.cooldown_sec:
                return ""  # still inside the no-flap cooldown
            if self._clear_since is None:
                self._clear_since = ts
            elif (ts - self._clear_since) >= self.clear_hold_sec:
                self._deactivate(ts)
                return "exited"
        else:
            self._clear_since = None
        return ""

    def _activate(self, ts: float) -> None:
        self.active = True
        self.entered_at = ts
        self.cleared_at = 0.0
        self.episode += 1
        self._clear_since = None
        self._enter_breach_since = None

    def _deactivate(self, ts: float) -> None:
        self.active = False
        self.cleared_at = ts
        self.entered_at = 0.0
        self._clear_since = None



# --------------------------------------------------------------------------- #
# Pirate-themed warning + episode dedup gate
# --------------------------------------------------------------------------- #
def format_rough_seas_warning(*, trigger: str, score: float) -> str:
    """Pirate-themed warning telling paid members to PAUSE their wallets."""
    return (
        "🌊⚓ <b>ROUGH SEAS — KALSHI WATERS ARE UNSTABLE</b> ⚓🌊\n\n"
        "<i>Ahoy, crew — the sea has turned.</i> Kalshi is churning with sharp "
        "swings, choppy books, and sudden squalls that can rip a full wager to "
        "the deep in a single candle.\n\n"
        "🚨 <b>PAUSE YOUR WALLETS</b> while the waters are rough. Batten the "
        "hatches and stand down from new wagers until the captain signals calm "
        "seas again.\n\n"
        f"<i>Cause: {trigger} · rough-seas score {score:.2f}</i>"
    )


class RoughSeasWarningGate:
    """Fires ONE pirate warning per episode (dedup + cooldown, never spams).

    Tracks the EFFECTIVE active state so it fires identically whether ROUGH_SEAS
    was entered autonomously or forced ON by an admin.
    """

    def __init__(self, *, cooldown_sec: float = COOLDOWN_SEC) -> None:
        self.cooldown_sec = cooldown_sec
        self._last_active = False
        self._last_fired_at = float("-inf")

    def should_fire(self, *, active: bool, now: float) -> bool:
        entered = bool(active) and not self._last_active
        self._last_active = bool(active)
        if not entered:
            return False
        if now - self._last_fired_at < self.cooldown_sec:
            return False
        self._last_fired_at = now
        return True



# --------------------------------------------------------------------------- #
# Module-level state: admin override (persisted) + autonomous detector (memory)
# --------------------------------------------------------------------------- #
_lock = threading.RLock()
_cache: dict[str, Any] = {"value": None, "mtime": 0.0}
_detector = RoughSeasDetector()
_gate = RoughSeasWarningGate()


def _path() -> Path:
    return Path(os.getenv("ROUGH_SEAS_PATH", _DEFAULT_PATH))


def _env_override() -> bool | None:
    raw = os.getenv("ROUGH_SEAS_MODE", "").strip().lower()
    if raw in ("1", "true", "yes", "on"):
        return True
    if raw in ("0", "false", "no", "off"):
        return False
    return None


def _load_override() -> bool | None:
    p = _path()
    try:
        mtime = p.stat().st_mtime if p.exists() else 0.0
        with _lock:
            if _cache["value"] is not None and mtime == _cache["mtime"]:
                return _cache["value"]
        data = json.loads(p.read_text(encoding="utf-8"))
        raw = data.get("override")
        val = None if raw is None else bool(raw)
        with _lock:
            _cache["value"] = val
            _cache["mtime"] = mtime
        return val
    except Exception as exc:  # noqa: BLE001 - missing/corrupt flag defaults to auto
        logger.debug("rough-seas override read failed (defaulting auto): %s", exc)
        return None


def set_rough_seas_mode(enabled: bool | None) -> bool | None:
    """Persist the admin override atomically (``None`` clears back to auto)."""
    p = _path()
    p.parent.mkdir(parents=True, exist_ok=True)
    tmp = p.with_suffix(".json.tmp")
    payload = json.dumps({"override": enabled, "updated_at": time.time()})
    tmp.write_text(payload, encoding="utf-8")
    os.replace(tmp, p)
    with _lock:
        _cache["value"] = enabled
        _cache["mtime"] = p.stat().st_mtime
    return enabled


def is_rough_seas_active() -> bool:
    """Effective state: env override > admin override > autonomous detector."""
    env = _env_override()
    if env is not None:
        return env
    override = _load_override()
    if override is not None:
        return override
    return _detector.active


def get_rough_seas_state() -> dict[str, Any]:
    env = _env_override()
    override = None if env is not None else _load_override()
    active = is_rough_seas_active()
    if env is not None:
        trigger = "env"
    elif override is not None:
        trigger = "admin" if override else "admin_off"
    elif _detector.active:
        trigger = "autonomous"
    else:
        trigger = "none"
    return {
        "active": active,
        "override": override,
        "env_override": env is not None,
        "autonomous": _detector.active,
        "score": _detector.score,
        "episode": _detector.episode,
        "entered_at": _detector.entered_at,
        "trigger": trigger,
        "thresholds": {
            "enter": ENTER_THRESHOLD,
            "clear": CLEAR_THRESHOLD,
            "enter_hold_sec": ENTER_HOLD_SEC,
            "clear_hold_sec": CLEAR_HOLD_SEC,
            "cooldown_sec": COOLDOWN_SEC,
        },
    }



def observe_rough_seas(
    *,
    ts: float,
    reversals: int = 0,
    flip_count: int = 0,
    spread_cents: float = 0.0,
    book_gaps: int = 0,
    reject_rate: float = 0.0,
    recent_loss_cents: float = 0.0,
    loss_spike_cents: float = 0.0,
) -> str:
    """Feed one telemetry sample into the autonomous detector (process-global).

    Returns ``"entered"`` / ``"exited"`` / ``""`` for the transition.
    """
    score = compute_rough_seas_score(
        reversals=reversals,
        flip_count=flip_count,
        spread_cents=spread_cents,
        book_gaps=book_gaps,
        reject_rate=reject_rate,
        recent_loss_cents=recent_loss_cents,
        loss_spike_cents=loss_spike_cents,
    )
    return _detector.observe(ts=ts, score=score)


def consume_rough_seas_warning(now: float) -> str | None:
    """Return the pirate pause-warning text once per rough-seas episode.

    Deduplicated + cooldown-gated against the EFFECTIVE active state, so it fires
    identically whether ROUGH_SEAS was entered autonomously or forced ON by an
    admin. Returns ``None`` when there is nothing new to broadcast.
    """
    if _gate.should_fire(active=is_rough_seas_active(), now=now):
        state = get_rough_seas_state()
        return format_rough_seas_warning(trigger=state["trigger"], score=state["score"])
    return None


def reset_rough_seas_state() -> None:
    """Reset the process-global detector, gate, and persistence cache (tests)."""
    global _detector, _gate
    _detector = RoughSeasDetector()
    _gate = RoughSeasWarningGate()
    with _lock:
        _cache["value"] = None
        _cache["mtime"] = 0.0


__all__ = [
    "CLEAR_HOLD_SEC",
    "CLEAR_THRESHOLD",
    "COOLDOWN_SEC",
    "ENTER_HOLD_SEC",
    "ENTER_THRESHOLD",
    "RoughSeasDetector",
    "RoughSeasWarningGate",
    "compute_rough_seas_score",
    "consume_rough_seas_warning",
    "format_rough_seas_warning",
    "get_rough_seas_state",
    "instability_score",
    "is_rough_seas_active",
    "loss_cluster_score",
    "observe_rough_seas",
    "reset_rough_seas_state",
    "set_rough_seas_mode",
    "whip_score",
]
