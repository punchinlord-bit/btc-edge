"""Thread-safe persistent state for the KAIDONNO wallet (@kaidonno, Wallet 3).

This is the STATIC third Kalshi execution wallet. It is deliberately a 1:1
mirror of :mod:`btc_edge.kings_picks.partner_state` so the KAIDONNO lane has
exactly the same operator controls as the PARTNER lane:

* auto-capture of ``chat_id`` on the first ``/start`` message,
* an ON/OFF autonomous-trading switch,
* independent per-tier allocation dials,
* a hard per-trade USD cap.

State lives in its own ``data/kaidonno_state.json`` file so a KAIDONNO write can
never corrupt the PARTNER or ADMIN state.

NOTE — name collision guard
---------------------------
``shipmate_vault`` (module ``btc_edge.shipmate_vault``) is the DYNAMIC Tier-3
multi-tenant pool that community members self-onboard into from Telegram. This
module is the separate STATIC Wallet-3 lane whose credentials come from ``.env``
(``KALSHI_KAIDONNO_*``). They share the word "kaidonno" but never share state.
"""

from __future__ import annotations

import json
import logging
import tempfile
import threading
from dataclasses import dataclass, replace
from pathlib import Path
from typing import Any

logger = logging.getLogger(__name__)

KAIDONNO_STATE_PATH = Path("data/kaidonno_state.json")

DEFAULT_STATE = {
    "enabled": True,
    "normal_alloc_pct": 0.50,
    "experimental_alloc_pct": 0.25,
    "brain_lane_enabled": False,
    "max_bet_usd": 250.0,
    "chat_id": None,
    "user_id": None,
}


class KaidonnoStateError(RuntimeError):
    """Raised when state file operations fail."""


@dataclass(slots=True)
class KaidonnoState:
    """KAIDONNO wallet trading configuration state."""

    enabled: bool = True
    normal_alloc_pct: float = 0.50
    experimental_alloc_pct: float = 0.25
    brain_lane_enabled: bool = False
    max_bet_usd: float = 250.0
    chat_id: int | None = None
    user_id: int | None = None


class KaidonnoStateStore:
    """Thread-safe persistent state manager for the KAIDONNO wallet.

    Mirrors :class:`~btc_edge.kings_picks.partner_state.PartnerStateStore`
    exactly: same JSON layout, same cross-process :class:`StateCoordinator`
    transaction guard, same ``replace``-based copy-on-write semantics.
    """

    def __init__(self, path: Path = KAIDONNO_STATE_PATH) -> None:
        from btc_edge.execution.exposure_lock import StateCoordinator

        self.path = Path(path)
        self._lock = threading.RLock()
        self._coordinator = StateCoordinator(self.path.parent / "state_locks.db")
        self._state: KaidonnoState | None = None

    def _load(self) -> KaidonnoState:
        """Load state from file (thread-safe)."""
        with self._lock:
            if self._state is not None:
                return self._state

            self.path.parent.mkdir(parents=True, exist_ok=True)

            if not self.path.exists():
                state = KaidonnoState(**DEFAULT_STATE)
                self._save(state)
                self._state = state
                return state

            try:
                with self.path.open("r", encoding="utf-8-sig") as f:
                    data = json.load(f)

                state = KaidonnoState(
                    enabled=data.get("enabled", True),
                    normal_alloc_pct=data.get("normal_alloc_pct", 0.50),
                    experimental_alloc_pct=data.get("experimental_alloc_pct", 0.25),
                    brain_lane_enabled=data.get("brain_lane_enabled", False),
                    max_bet_usd=data.get("max_bet_usd", 250.0),
                    chat_id=data.get("chat_id"),
                    user_id=data.get("user_id"),
                )
                self._state = state
                return state
            except Exception as exc:
                logger.error("Failed to load kaidonno state: %s", exc)
                raise KaidonnoStateError(f"Failed to load kaidonno state: {exc}") from exc

    def _save(self, state: KaidonnoState) -> None:
        """Atomically save state to file (thread-safe).

        Writes to a temp file in the SAME directory then ``os.replace``s it over
        the target so a crash mid-write can never leave a truncated JSON file
        (which would silently reset the KAIDONNO wallet to defaults).
        """
        with self._lock:
            data = {
                "enabled": state.enabled,
                "normal_alloc_pct": state.normal_alloc_pct,
                "experimental_alloc_pct": state.experimental_alloc_pct,
                "brain_lane_enabled": state.brain_lane_enabled,
                "max_bet_usd": state.max_bet_usd,
                "chat_id": state.chat_id,
                "user_id": state.user_id,
            }
            try:
                with tempfile.NamedTemporaryFile(
                    "w",
                    encoding="utf-8",
                    dir=str(self.path.parent),
                    delete=False,
                    suffix=".tmp",
                ) as fh:
                    json.dump(data, fh, indent=2)
                    tmp_name = fh.name
                Path(tmp_name).replace(self.path)
                # Refresh the cache to what is now on disk. Without this every
                # ``update`` / ``clear_chat_id`` left ``get()`` returning the
                # stale pre-write state (a panel toggle looked unapplied).
                self._state = replace(state)
            except Exception as exc:
                logger.error("Failed to save kaidonno state: %s", exc)
                raise KaidonnoStateError(f"Failed to save kaidonno state: {exc}") from exc

    def get(self) -> KaidonnoState:
        """Return a copy of the current state."""
        with self._lock:
            return replace(self._load())

    def reload(self) -> KaidonnoState:
        """Force a re-read from disk (used after another process writes)."""
        with self._lock, self._coordinator.transaction():
            self._state = None
            return replace(self._load())

    def update(
        self,
        enabled: bool | None = None,
        normal_alloc_pct: float | None = None,
        experimental_alloc_pct: float | None = None,
        max_bet_usd: float | None = None,
        chat_id: int | None = None,
        brain_lane_enabled: bool | None = None,
        user_id: int | None = None,
    ) -> KaidonnoState:
        """Serialize read-modify-write across cooperating processes."""
        with self._lock, self._coordinator.transaction():
            self._state = None
            state = replace(self._load())
            if enabled is not None:
                state.enabled = enabled
            if normal_alloc_pct is not None:
                state.normal_alloc_pct = max(0.0, min(1.0, float(normal_alloc_pct)))
            if experimental_alloc_pct is not None:
                state.experimental_alloc_pct = max(
                    0.0, min(1.0, float(experimental_alloc_pct))
                )
            if brain_lane_enabled is not None:
                state.brain_lane_enabled = brain_lane_enabled
            if max_bet_usd is not None:
                state.max_bet_usd = max(0.0, float(max_bet_usd))
            if chat_id is not None:
                state.chat_id = int(chat_id)
            if user_id is not None:
                state.user_id = int(user_id)
            self._save(state)
            return replace(state)

    def pin_identity(self, user_id: int, chat_id: int) -> bool:
        """Pin a private-chat identity once; reject conflicting re-registration."""
        if user_id <= 0 or chat_id != user_id:
            return False
        with self._lock, self._coordinator.transaction():
            self._state = None
            state = replace(self._load())
            if state.user_id is not None and state.user_id != user_id:
                return False
            if state.chat_id is not None and state.chat_id != chat_id:
                return False
            state.user_id, state.chat_id = user_id, chat_id
            self._save(state)
            return True

    def clear_chat_id(self) -> None:
        """Clear the KAIDONNO chat_id (for re-registration)."""
        with self._lock, self._coordinator.transaction():
            self._state = None
            state = replace(self._load(), chat_id=None)
            self._save(state)

    def to_dict(self) -> dict[str, Any]:
        """Return state as a dictionary."""
        state = self.get()
        return {
            "enabled": state.enabled,
            "normal_alloc_pct": state.normal_alloc_pct,
            "experimental_alloc_pct": state.experimental_alloc_pct,
            "brain_lane_enabled": state.brain_lane_enabled,
            "max_bet_usd": state.max_bet_usd,
            "chat_id": state.chat_id,
            "user_id": state.user_id,
        }


# Module-level singleton
_state_store: KaidonnoStateStore | None = None


def get_kaidonno_state_store() -> KaidonnoStateStore:
    """Get or create the module-level KaidonnoStateStore singleton."""
    global _state_store
    if _state_store is None:
        _state_store = KaidonnoStateStore()
    return _state_store


def kaidonno_state() -> KaidonnoState:
    """Get current KAIDONNO state (convenience wrapper)."""
    return get_kaidonno_state_store().get()


def update_kaidonno_state(**kwargs: Any) -> KaidonnoState:
    """Update KAIDONNO state (convenience wrapper)."""
    return get_kaidonno_state_store().update(**kwargs)


def reset_kaidonno_state_store() -> None:
    """Drop the singleton (test hook — mirrors ``reset_wallet_stores``)."""
    global _state_store
    _state_store = None


__all__ = [
    "DEFAULT_STATE",
    "KAIDONNO_STATE_PATH",
    "KaidonnoState",
    "KaidonnoStateError",
    "KaidonnoStateStore",
    "get_kaidonno_state_store",
    "reset_kaidonno_state_store",
    "kaidonno_state",
    "update_kaidonno_state",
]
