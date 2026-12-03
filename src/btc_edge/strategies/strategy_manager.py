"""Dynamic self-optimizing strategy lifecycle manager.

Replaces the static "kill-and-halt" auto-kill with a meta-orchestrator: when a
strategy's trailing win rate trips the floor, it is QUARANTINED (not just ignored),
a JSON post-mortem is logged, and a mutation cycle is scheduled to hot-swap a fresh
variant in WITHOUT restarting the process or dropping the live feeds.

States:
  * ACTIVE       - evaluated every tick.
  * QUARANTINED  - auto-killed, removed from the evaluation loop, pending mutation.
  * MUTATING     - a replacement variant is being synthesized (async).
"""

from __future__ import annotations

import json
import logging
import time
from collections import deque
from dataclasses import dataclass, field
from enum import StrEnum
from pathlib import Path
from typing import Any

logger = logging.getLogger(__name__)


class StrategyState(StrEnum):
    ACTIVE = "ACTIVE"
    QUARANTINED = "QUARANTINED"
    MUTATING = "MUTATING"


@dataclass(slots=True)
class ManagedStrategy:
    """One live strategy instance + its lifecycle metadata."""

    strategy_id: str
    name: str
    instance: Any
    state: StrategyState = StrategyState.ACTIVE
    generation: int = 0
    params: dict[str, float] = field(default_factory=dict)
    trailing: deque[bool] = field(default_factory=lambda: deque(maxlen=20))
    trades: int = 0
    wins: int = 0
    losses: int = 0

    @property
    def trailing_win_rate(self) -> float | None:
        if not self.trailing:
            return None
        return sum(self.trailing) / len(self.trailing)


class StrategyManager:
    """Registry of live strategies with kill -> post-mortem -> mutation -> hot-swap."""

    def __init__(
        self,
        *,
        kill_floor: float = 0.45,
        kill_window: int = 20,
        kill_min_samples: int = 10,
        post_mortem_path: str | Path = "logs/strategy_post_mortems.jsonl",
    ) -> None:
        self.kill_floor = kill_floor
        self.kill_window = kill_window
        self.kill_min_samples = kill_min_samples
        self._post_mortem_path = Path(post_mortem_path)
        self._managed: list[ManagedStrategy] = []
        self._by_id: dict[str, ManagedStrategy] = {}
        self._by_name: dict[str, ManagedStrategy] = {}

    def register(
        self,
        name: str,
        instance: Any,
        *,
        params: dict[str, float] | None = None,
        generation: int = 0,
    ) -> ManagedStrategy:
        ms = ManagedStrategy(
            strategy_id=f"{name}-g{generation}",
            name=name,
            instance=instance,
            params=dict(params or {}),
            generation=generation,
        )
        ms.trailing = deque(maxlen=self.kill_window)
        self._managed.append(ms)
        self._by_id[ms.strategy_id] = ms
        self._by_name[name] = ms
        return ms

    def get(self, strategy_id: str) -> ManagedStrategy | None:
        return self._by_id.get(strategy_id)

    def active_instances(self) -> list[Any]:
        """Instances that are evaluated every tick."""
        return [ms.instance for ms in self._managed if ms.state is StrategyState.ACTIVE]

    def active(self) -> list[ManagedStrategy]:
        return [ms for ms in self._managed if ms.state is StrategyState.ACTIVE]

    def is_disabled(self, strategy_id: str) -> bool:
        ms = self._by_id.get(strategy_id)
        return ms is None or ms.state is not StrategyState.ACTIVE

    def record_outcome(self, strategy_id: str, won: bool) -> bool:
        """Record a resolved W/L; returns True if this JUST tripped the auto-kill."""
        ms = self._by_id.get(strategy_id)
        if ms is None:
            return False
        ms.trailing.append(bool(won))
        ms.trades += 1
        ms.wins += 1 if won else 0
        ms.losses += 0 if won else 1
        if ms.state is not StrategyState.ACTIVE:
            return False
        n = len(ms.trailing)
        if n < self.kill_min_samples:
            return False
        if (sum(ms.trailing) / n) < self.kill_floor:
            self.quarantine(strategy_id)
            return True
        return False

    def quarantine(self, strategy_id: str) -> ManagedStrategy | None:
        ms = self._by_id.get(strategy_id)
        if ms is None:
            return None
        if ms.state is StrategyState.ACTIVE:
            ms.state = StrategyState.QUARANTINED
            logger.warning("QUARANTINED strategy %s", strategy_id)
        return ms

    def mark_mutating(self, strategy_id: str) -> None:
        ms = self._by_id.get(strategy_id)
        if ms is not None:
            ms.state = StrategyState.MUTATING

    def hot_swap(
        self,
        old_strategy_id: str,
        new_instance: Any,
        *,
        new_params: dict[str, float] | None = None,
        generation: int | None = None,
    ) -> ManagedStrategy:
        """Atomically replace a dead/quarantined instance with a fresh variant."""
        old = self._by_id.get(old_strategy_id)
        name = old.name if old else "UNKNOWN"
        gen = generation if generation is not None else (old.generation + 1 if old else 1)
        new_ms = self.register(name, new_instance, params=new_params, generation=gen)
        if old is not None:
            self._managed = [m for m in self._managed if m.strategy_id != old_strategy_id]
            self._by_id.pop(old_strategy_id, None)
        logger.info("HOT-SWAPPED %s -> %s (gen %d)", old_strategy_id, new_ms.strategy_id, gen)
        return new_ms

    def post_mortem(self, record: dict[str, Any], *, diagnosis: str = "") -> dict[str, Any]:
        """Log a JSON post-mortem snapshot of the failed strategy (never raises).

        ``record`` should carry the strategy identity + params + trailing W/L; this
        method adds the timestamp, event tag, and diagnosis, then appends to the
        ``logs/strategy_post_mortems.jsonl`` audit trail.
        """
        record = {
            "ts": time.time(),
            "event": "post_mortem",
            "diagnosis": diagnosis,
            **record,
        }
        try:
            self._post_mortem_path.parent.mkdir(parents=True, exist_ok=True)
            with self._post_mortem_path.open("a", encoding="utf-8") as fh:
                fh.write(json.dumps(record, default=str) + "\n")
        except Exception as exc:  # noqa: BLE001 - logging must never crash the loop
            logger.warning("post-mortem log failed: %s", exc)
        return record

    def telemetry(self) -> dict[str, Any]:
        return {
            "active": [ms.strategy_id for ms in self.active()],
            "quarantined": [
                ms.strategy_id for ms in self._managed if ms.state is StrategyState.QUARANTINED
            ],
            "mutating": [
                ms.strategy_id for ms in self._managed if ms.state is StrategyState.MUTATING
            ],
            "total": len(self._managed),
        }

