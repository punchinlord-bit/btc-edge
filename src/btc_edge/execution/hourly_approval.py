"""Admin-DM approval gate for the hourly (1H) sniper lane.

The hourly lane wagered ~90% of a live bankroll with no human in the loop. The
40% firewall in :mod:`btc_edge.connectors.kalshi_client` now makes that
mathematically impossible, but the operator asked for a human "yes" in front of
every hourly order as well. This module is that gate.

Flow:

1. ``HourlySniperEngine._execute_buy`` calls ``approval_hook(decision)``.
2. The hook registers a :class:`PendingApproval`, sends an Admin DM carrying
   ``APPROVE`` / ``DECLINE`` inline buttons, then awaits the tap.
3. ``OllamaTelegramAgent._handle_callback_query`` sees ``hourly_appr:`` and calls
   :func:`approval_registry` ``.resolve(...)``, which sets the pending event.
4. The hook returns ``True`` only on an explicit approval; a timeout or any error
   declines (fail-closed: no human "yes" means no trade).

The registry is IN-PROCESS because ``scripts/run_engine.py`` runs the trading loop
and the Telegram desk agent on the SAME event loop, so a tap resolves the engine's
pending event directly with no file or SQLite hop.
"""

from __future__ import annotations

import asyncio
import logging
import time
import uuid
from dataclasses import dataclass, field
from typing import Any

logger = logging.getLogger(__name__)

#: ``callback_data`` prefix for an approval tap: ``hourly_appr:<call_id>:<yes|no>``.
HOURLY_APPROVAL_PREFIX = "hourly_appr:"
#: How long the engine waits for the Admin before declining the entry.
DEFAULT_APPROVAL_TIMEOUT_SEC = 180.0
#: Caller identity label used when the registry itself times a request out.
_TIMEOUT_LABEL = "timeout"


@dataclass
class PendingApproval:
    """One hourly order waiting on an Admin tap."""

    call_id: str
    text: str
    created_at: float
    decision: Any = None
    resolved: asyncio.Event = field(default_factory=asyncio.Event)
    approved: bool = False
    resolved_by: str = ""


class ApprovalRegistry:
    """In-process registry of pending hourly approvals."""

    def __init__(self) -> None:
        self._pending: dict[str, PendingApproval] = {}

    def create(self, text: str, decision: Any = None) -> PendingApproval:
        """Register a new pending approval and return it."""
        call_id = uuid.uuid4().hex[:16]
        entry = PendingApproval(
            call_id=call_id, text=text, created_at=time.time(), decision=decision
        )
        self._pending[call_id] = entry
        return entry

    def get(self, call_id: str) -> PendingApproval | None:
        return self._pending.get(str(call_id or "").strip())

    def resolve(self, call_id: str, approved: bool, resolved_by: str = "") -> bool:
        """Resolve a pending approval. False when it is unknown/expired."""
        entry = self._pending.pop(str(call_id or "").strip(), None)
        if entry is None:
            return False
        entry.approved = bool(approved)
        entry.resolved_by = str(resolved_by or "")
        entry.resolved.set()
        return True

    def pending(self) -> list[PendingApproval]:
        return list(self._pending.values())

    def prune(
        self, now: float | None = None, ttl: float = DEFAULT_APPROVAL_TIMEOUT_SEC
    ) -> int:
        """Drop approvals nobody answered within ``ttl`` seconds."""
        now = time.time() if now is None else now
        stale = [cid for cid, e in self._pending.items() if now - e.created_at > ttl]
        for cid in stale:
            self._pending.pop(cid, None)
        return len(stale)


_REGISTRY = ApprovalRegistry()


def approval_registry() -> ApprovalRegistry:
    """The process-wide approval registry (shared by engine + Telegram agent)."""
    return _REGISTRY


def approval_buttons(call_id: str) -> dict[str, Any]:
    """Inline keyboard with one APPROVE / DECLINE pair for ``call_id``."""
    return {
        "inline_keyboard": [
            [
                {
                    "text": "✅ APPROVE",
                    "callback_data": f"{HOURLY_APPROVAL_PREFIX}{call_id}:yes",
                },
                {
                    "text": "❌ DECLINE",
                    "callback_data": f"{HOURLY_APPROVAL_PREFIX}{call_id}:no",
                },
            ]
        ]
    }


def parse_approval_callback(data: Any) -> tuple[str, bool] | None:
    """Split ``hourly_appr:<call_id>:<yes|no>`` into ``(call_id, approved)``.

    Returns ``None`` for anything that is not a well-formed approval payload.
    """
    raw = str(data or "").strip()
    if not raw.startswith(HOURLY_APPROVAL_PREFIX):
        return None
    body = raw[len(HOURLY_APPROVAL_PREFIX):]
    call_id, _, choice = body.rpartition(":")
    if not call_id or not choice:
        return None
    return call_id, choice.lower() in ("yes", "y", "1", "approve", "true")


def format_approval_text(decision: Any) -> str:
    """Human-readable Admin DM body for one hourly order awaiting approval."""
    ticker = str(getattr(decision, "ticker", "") or "?")
    side = str(getattr(decision, "side", "") or "").upper()
    contract_side = str(getattr(decision, "contract_side", "") or "?")
    try:
        contracts = int(getattr(decision, "contracts", 0) or 0)
    except (TypeError, ValueError):
        contracts = 0
    try:
        notional = float(getattr(decision, "notional_dollars", 0.0) or 0.0)
    except (TypeError, ValueError):
        notional = 0.0
    try:
        price_cents = float(getattr(decision, "entry_price", 0.0) or 0.0) * 100.0
    except (TypeError, ValueError):
        price_cents = 0.0
    try:
        edge = float(getattr(decision, "edge", 0.0) or 0.0)
    except (TypeError, ValueError):
        edge = 0.0
    tier = getattr(decision, "tier", 0)
    return (
        "⏳ 1H-SNIPER APPROVAL NEEDED\n"
        f"{ticker} {side} ({contract_side})\n"
        f"{contracts} contracts @ {price_cents:.0f}c ≈ ${notional:.2f}\n"
        f"tier {tier} | edge {edge:+.3f}\n"
        "Tap APPROVE to place it, or DECLINE to sit this hour out."
    )


async def await_approval(
    call_id: str, timeout_s: float = DEFAULT_APPROVAL_TIMEOUT_SEC
) -> bool:
    """Block until the Admin taps a button (or the timeout declines it)."""
    entry = _REGISTRY.get(call_id)
    if entry is None:
        return False
    try:
        await asyncio.wait_for(entry.resolved.wait(), timeout=timeout_s)
    except TimeoutError:
        _REGISTRY.resolve(call_id, False, _TIMEOUT_LABEL)
        logger.warning("1H approval timed out after %.0fs (%s)", timeout_s, call_id)
        return False
    return bool(entry.approved)


def build_approval_hook(
    alerter: Any, timeout_s: float = DEFAULT_APPROVAL_TIMEOUT_SEC
):
    """Build the async ``approval_hook`` consumed by ``HourlySniperEngine``.

    The hook FAILS CLOSED: a missing/disabled alerter, a failed send, a timeout or
    any exception all decline the entry. An hourly order is never placed without
    an explicit human "yes".
    """

    async def _approve(decision: Any) -> bool:
        text = format_approval_text(decision)
        entry = _REGISTRY.create(text, decision)
        if alerter is None or not getattr(alerter, "enabled", False):
            logger.warning(
                "1H approval requested but Telegram is disabled -> declining %s",
                getattr(decision, "ticker", "?"),
            )
            _REGISTRY.resolve(entry.call_id, False, "no-alerter")
            return False
        try:
            await alerter.send(
                text,
                reply_markup=approval_buttons(entry.call_id),
                channel_type="admin_dm",
            )
        except Exception as exc:  # noqa: BLE001 - a send failure must never trade
            logger.warning("1H approval DM failed (%s) -> declining", exc)
            _REGISTRY.resolve(entry.call_id, False, "send-failed")
            return False
        approved = await await_approval(entry.call_id, timeout_s)
        logger.info(
            "1H approval %s for %s (call_id=%s)",
            "GRANTED" if approved else "DENIED",
            getattr(decision, "ticker", "?"),
            entry.call_id,
        )
        return approved

    return _approve
