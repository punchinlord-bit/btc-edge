"""Activity scorecard for the regular 🦈 Shark Bot.

Tracks per-window and aggregate activity counters with a breakdown of rejection
reasons, so operators and the dashboard can see exactly why the Shark stood aside
or fired. Pure and side-effect free — the engine holds one in-memory instance and
calls the ``record_*`` helpers; ``to_dict`` serializes for the dashboard.

Counters are monotonically increasing; they never fabricate activity and never
count an unsubmitted wager as an executed trade.
"""

from __future__ import annotations

import time
from collections import Counter
from typing import Any


class SharkScorecard:
    """Single-source activity ledger for the regular Shark."""

    def __init__(self) -> None:
        self.windows_evaluated: int = 0
        self.identified: int = 0          # candidate opportunities surfaced
        self.qualified: int = 0           # passed risk + personality + guards
        self.rejected_total: int = 0      # opportunities rejected (any reason)
        self.wagers: int = 0              # orders submitted (confirmed placement)
        self.failures: int = 0            # errors / rejected submissions / exceptions
        self.rejected_by_reason: Counter = Counter()
        self.rejected_by_personality: Counter = Counter()
        self.last_wager_ts: float | None = None

    # ---- record helpers ----------------------------------------------------
    def record_window(self) -> None:
        self.windows_evaluated += 1

    def record_identified(self) -> None:
        self.identified += 1

    def record_qualified(self) -> None:
        self.qualified += 1

    def record_rejected(self, reason: str = "unspecified", personality: str | None = None) -> None:
        self.rejected_total += 1
        self.rejected_by_reason[reason] += 1
        if personality:
            self.rejected_by_personality[personality] += 1

    def record_wager(self) -> None:
        self.wagers += 1
        self.last_wager_ts = time.time()

    def record_failure(self, reason: str = "exception") -> None:
        self.failures += 1
        self.rejected_by_reason[f"failure:{reason}"] += 1

    def absorb_rejections(self, rejected: dict[str, str]) -> None:
        """Merge a ``{account_key: reason}`` map from a fanout rejection."""
        for account, reason in rejected.items():
            self.record_rejected(reason=reason or "personality", personality=account)

    # ---- serialization -----------------------------------------------------
    def to_dict(self) -> dict[str, Any]:
        return {
            "windows_evaluated": self.windows_evaluated,
            "identified": self.identified,
            "qualified": self.qualified,
            "rejected": self.rejected_total,
            "wagers": self.wagers,
            "failures": self.failures,
            "rejected_by_reason": dict(self.rejected_by_reason),
            "rejected_by_personality": dict(self.rejected_by_personality),
            "last_wager_ts": self.last_wager_ts,
        }

    def reset(self) -> None:
        self.__init__()


__all__ = ["SharkScorecard"]
