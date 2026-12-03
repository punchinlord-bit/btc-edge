"""Thread-safe persistent state manager for Partner Autonomous Trading System.

Manages @knowthyself777's autonomous trading configuration in a dedicated
data/partner_state.json file, completely isolated from the primary wallet.

Features:
- Thread-safe file I/O with lock protection
- Auto-capture of chat_id on first /start message
- Live Kalshi balance fetching
- Configurable allocations per signal tier
"""

from __future__ import annotations

import json
import logging
import os
import tempfile
import threading
from dataclasses import dataclass, replace
from pathlib import Path
from typing import Any

logger = logging.getLogger(__name__)

PARTNER_STATE_PATH = Path("data/partner_state.json")

DEFAULT_STATE = {
    "enabled": True,
    "normal_alloc_pct": 0.50,
    "experimental_alloc_pct": 0.25,
    "brain_lane_enabled": False,
    "max_bet_usd": 250.0,
    "chat_id": None,
}


class PartnerStateError(RuntimeError):
    """Raised when state file operations fail."""


@dataclass(slots=True)
class PartnerState:
    """Partner trading configuration state."""
    enabled: bool = True
    normal_alloc_pct: float = 0.50
    experimental_alloc_pct: float = 0.25
    brain_lane_enabled: bool = False
    max_bet_usd: float = 250.0
    chat_id: int | None = None
    user_id: int | None = None


class PartnerStateStore:
    """Thread-safe persistent state manager for partner account."""

    def __init__(self, path: Path = PARTNER_STATE_PATH) -> None:
        from btc_edge.execution.exposure_lock import StateCoordinator

        self.path = Path(path)
        self._lock = threading.RLock()
        self._coordinator = StateCoordinator(self.path.parent / "state_locks.db")
        self._state: PartnerState | None = None

    def _load(self) -> PartnerState:
        """Load state from file (thread-safe)."""
        with self._lock:
            if self._state is not None:
                return self._state

            self.path.parent.mkdir(parents=True, exist_ok=True)

            if not self.path.exists():
                state = PartnerState(**DEFAULT_STATE)
                self._save(state)
                self._state = state
                return state

            try:
                with self.path.open("r", encoding="utf-8") as f:
                    data = json.load(f)

                state = PartnerState(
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
                logger.error("Failed to load partner state: %s", exc)
                raise PartnerStateError(f"Failed to load state: {exc}") from exc

    def _save(self, state: PartnerState) -> None:
        """Save state to file (thread-safe)."""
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
            self.path.parent.mkdir(parents=True, exist_ok=True)
            tmp_path = None
            try:
                with tempfile.NamedTemporaryFile(
                    mode="w", encoding="utf-8", dir=self.path.parent,
                    prefix=f".{self.path.name}.", suffix=".tmp", delete=False,
                ) as f:
                    tmp_path = f.name
                    json.dump(data, f, indent=2, allow_nan=False)
                    f.flush()
                    os.fsync(f.fileno())
                os.replace(tmp_path, self.path)
                self._state = state
            finally:
                if tmp_path is not None and os.path.exists(tmp_path):
                    os.unlink(tmp_path)
            logger.info("Partner state saved: %s", self.path)

    def get(self) -> PartnerState:
        """Return a snapshot; callers cannot mutate the cached state."""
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
    ) -> PartnerState:
        """Serialize read-modify-write across cooperating processes."""
        with self._lock, self._coordinator.transaction():
            self._state = None
            state = replace(self._load())
            if enabled is not None:
                state.enabled = enabled
            if normal_alloc_pct is not None:
                state.normal_alloc_pct = max(0.0, min(1.0, float(normal_alloc_pct)))
            if experimental_alloc_pct is not None:
                state.experimental_alloc_pct = max(0.0, min(1.0, float(experimental_alloc_pct)))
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
        """Clear the partner's chat_id (for re-registration)."""
        with self._lock, self._coordinator.transaction():
            self._state = None
            state = replace(self._load(), chat_id=None)
            self._save(state)

    def to_dict(self) -> dict[str, Any]:
        """Return state as dictionary."""
        state = self.get()
        return {
            "enabled": state.enabled,
            "normal_alloc_pct": state.normal_alloc_pct,
            "experimental_alloc_pct": state.experimental_alloc_pct,
            "brain_lane_enabled": state.brain_lane_enabled,
            "max_bet_usd": state.max_bet_usd,
            "chat_id": state.chat_id,
        }


# Module-level singleton
_state_store: PartnerStateStore | None = None


def get_partner_state_store() -> PartnerStateStore:
    """Get or create the module-level PartnerStateStore singleton."""
    global _state_store
    if _state_store is None:
        _state_store = PartnerStateStore()
    return _state_store


def partner_state() -> PartnerState:
    """Get current partner state (convenience wrapper)."""
    return get_partner_state_store().get()


def update_partner_state(**kwargs) -> PartnerState:
    """Update partner state (convenience wrapper)."""
    return get_partner_state_store().update(**kwargs)
