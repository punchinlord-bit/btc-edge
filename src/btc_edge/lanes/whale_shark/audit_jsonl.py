"""Append-only JSONL audit receipts for every Whale Shark decision.

One JSON object per line. Every cycle that reaches the order engine writes at
least one receipt (including blocked/abstained cycles), so an operator can
reconstruct WHY the bot did or did not trade from this file alone:

* ``raw_input_hash`` - sha256 of the canonical JSON of the raw window row, so a
  receipt can be matched to the exact input without storing the full row.
* ``scan_scores`` - the edge's own signal fields (side, price, confidence...).
* ``ev_net_cents`` - expected value per position AFTER the exact fee.
* ``gate_reasons`` - every breaker/sizing reason that blocked (or ``[]``).
* ``idempotency_key`` - the deterministic ``client_order_id``.
* ``order_id`` / ``fill_price_cents`` / ``filled_contracts`` - exchange outcome.
* ``reconciliation_delta`` - ledger vs wallet drift, when known.

Writes are flushed + fsynced under a lock so a crash cannot lose an
acknowledged receipt, and a write failure NEVER raises into the trading path
(it is counted in ``write_failures`` and logged).
"""

from __future__ import annotations

import hashlib
import json
import logging
import os
import threading
import time
from pathlib import Path
from typing import Any

logger = logging.getLogger(__name__)

AUDIT_JSONL_PATH = "data/whale_shark_audit.jsonl"


def _default(value: Any) -> Any:
    """JSON fallback: enums -> value, dataclasses/objects -> repr, sets -> sorted list."""
    if hasattr(value, "value"):
        return value.value
    if isinstance(value, (set, frozenset)):
        return sorted(value, key=str)
    return repr(value)


def raw_input_hash(raw: Any) -> str:
    """Stable sha256 (first 32 hex chars) of the canonical JSON of ``raw``."""
    blob = json.dumps(raw, sort_keys=True, separators=(",", ":"), default=_default)
    return hashlib.sha256(blob.encode("utf-8")).hexdigest()[:32]


class AuditLog:
    """Thread-safe append-only JSONL writer."""

    def __init__(self, path: str | Path = AUDIT_JSONL_PATH, *, fsync: bool = True) -> None:
        self._path = Path(path)
        self._path.parent.mkdir(parents=True, exist_ok=True)
        self._lock = threading.Lock()
        self._fsync = bool(fsync)
        self.write_failures = 0
        self.records_written = 0

    @property
    def path(self) -> Path:
        return self._path

    def record(self, event: str, **fields: Any) -> dict[str, Any]:
        """Append one receipt and return it. Never raises."""
        receipt: dict[str, Any] = {"ts": time.time(), "event": str(event)}
        receipt.update(fields)
        try:
            line = json.dumps(receipt, sort_keys=True, default=_default)
            with self._lock:
                with self._path.open("a", encoding="utf-8") as fh:
                    fh.write(line + "\n")
                    fh.flush()
                    if self._fsync:
                        os.fsync(fh.fileno())
                self.records_written += 1
        except Exception as exc:  # noqa: BLE001 - audit I/O must never break trading
            self.write_failures += 1
            logger.error("whale_shark audit: write failed: %s", exc)
        return receipt

    def read_all(self) -> list[dict[str, Any]]:
        """Parse every receipt (skips a torn trailing line from a crash)."""
        if not self._path.exists():
            return []
        out: list[dict[str, Any]] = []
        with self._lock, self._path.open("r", encoding="utf-8") as fh:
            for line in fh:
                line = line.strip()
                if not line:
                    continue
                try:
                    out.append(json.loads(line))
                except ValueError:
                    logger.warning("whale_shark audit: skipped torn/corrupt line")
        return out

    def for_key(self, idempotency_key: str) -> list[dict[str, Any]]:
        return [r for r in self.read_all() if r.get("idempotency_key") == idempotency_key]


__all__ = ["AUDIT_JSONL_PATH", "AuditLog", "raw_input_hash"]
