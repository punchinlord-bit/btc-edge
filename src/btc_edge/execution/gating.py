"""Pure execution gating, settlement grading, and celebration banner utilities.

These functions are the single source of truth for the 15m lane gate (skip
enforcement), the YES/NO win/loss math (no side inversion, no unexecuted
contamination), and the victory banner — all side-effect-free so they can be
verified deterministically in ``test_cleanup_and_whale_ready.py``.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass

logger = logging.getLogger(__name__)

#: Fallback edge floor, used ONLY when the configured ``min_net_edge`` cannot be
#: read. The authoritative value lives in ``config.yaml`` -> ``trading.min_net_edge``.
DEFAULT_MIN_EDGE_FLOOR = 0.045
MAX_SPREAD_CENTS = 4.0


def min_edge_floor() -> float:
    """The single configured fee-adjusted net-edge floor (``trading.min_net_edge``).

    Read at call time so the 15m lane gate and the risk gate always agree on ONE
    number. Falls back to :data:`DEFAULT_MIN_EDGE_FLOOR` (logged) only when the
    settings cannot be loaded, so a config read failure can never silently LOOSEN
    the gate.
    """
    try:
        from btc_edge.config import get_settings

        value = float(get_settings().trading.min_net_edge)
        if value < 0.0:
            raise ValueError(f"negative min_net_edge {value}")
        return value
    except Exception as exc:  # noqa: BLE001 - fail closed at the floor
        logger.warning(
            "gating: trading.min_net_edge unavailable (%s); using fallback %.4f",
            exc,
            DEFAULT_MIN_EDGE_FLOOR,
        )
        return DEFAULT_MIN_EDGE_FLOOR
ADVERSE_OFI_FLOOR = -0.35
TAKER_FEE_CENTS = 2.0
SHADOW_SLIPPAGE_CENTS = 1.5

ASSET_EMOJI = {
    "BTC": "🟠",
    "ETH": "💜",
    "SOL": "🟢",
    "XRP": "🔵",
}


def asset_tag(asset: str) -> str:
    """High-visibility asset label so lanes are distinguishable at a glance.

    Returns e.g. ``🟠 BTC 🟠`` / ``💜 ETH 💜`` / ``🟢 SOL 🟢``.
    """
    a = str(asset).strip().upper()
    e = ASSET_EMOJI.get(a, "⚪")
    return f"{e} {a} {e}"


def ollama_label(text: str) -> str:
    """Prefix LLM-generated narration so it is clearly marked as the desk narrator.

    The function name is retained for import compatibility; the narrator now leads
    with the hosted DeepSeek provider (see ``btc_edge.ml.llm_provider``).
    """
    return f"🤖 DEEPSEEK DESK NARRATOR 🤖\n{text}"


@dataclass(frozen=True, slots=True)
class LaneGate:
    should_execute: bool
    skip_reason: str


def evaluate_and_gate_lane(
    asset: str, edge: float, ofi: float, spread: float | None, mode: str = "live"
) -> LaneGate:
    """Single atomic gate: returns ``LaneGate(should_execute, skip_reason)``.

    A lane is skipped (no order, no brain-pick insert) when any of:
      * mode == "shadow" (watch-only, never executes),
      * net edge below the 0.045 floor,
      * adverse OFI below the floor,
      * top-of-book spread wider than the cap.
    """
    del asset  # reserved for future per-asset floors; not used yet
    if mode == "shadow":
        return LaneGate(False, "shadow_watch_only")
    if edge < min_edge_floor():
        return LaneGate(False, f"low_net_edge_{edge:.3f}")
    if ofi < ADVERSE_OFI_FLOOR:
        return LaneGate(False, f"adverse_ofi_{ofi:.2f}")
    if spread is not None and spread > MAX_SPREAD_CENTS:
        return LaneGate(False, f"wide_spread_{spread:.1f}c")
    return LaneGate(True, "")


def grade_position(side: str, entry_cents: float, settlement_yes: bool) -> tuple[bool, float, float]:
    """Grade a single contract at settlement. Returns ``(won, net_pnl_cents, roi_pct)``.

    - ``side`` is "YES" or "NO".
    - ``entry_cents`` is the true fill price in cents (0..100).
    - ``settlement_yes`` is whether the YES side won (Kalshi settled at 100c).

    A NO bet wins when the market settles NO (``settlement_yes is False``). Both
    sides incur the taker fee + a slippage penalty so shadow grades never use a
    zero-spread mid price.
    """
    s = str(side).upper()
    won = settlement_yes if s in ("YES", "UP") else (not settlement_yes)
    fee = TAKER_FEE_CENTS + SHADOW_SLIPPAGE_CENTS
    net = (100.0 - entry_cents - fee) if won else (-entry_cents - fee)
    roi = (net / entry_cents) * 100.0 if entry_cents > 0 else 0.0
    return won, round(net, 2), round(roi, 1)


def win_banner(net_profit: float, roi_pct: float) -> str:
    """The high-visibility victory header for a settled winning bet."""
    return f"🎉💰🏆 WINNER LOCKED! +{net_profit:.2f} (+{roi_pct:.1f}%) 🏆💰🎉"


class AntiSpamLatch:
    """One-shot per-``window_id`` event latch: never sends a lifecycle alert twice."""

    def __init__(self) -> None:
        self._states: dict[str, bool] = {}

    @staticmethod
    def window_id(ts: float | None = None) -> int:
        import time

        return int((ts if ts is not None else time.time()) // 900)

    def mark(self, window_id: int, event: str) -> bool:
        """Return True the first time ``event`` fires for ``window_id``, else False."""
        key = f"{window_id}:{event}"
        if key in self._states:
            return False
        self._states[key] = True
        return True

    def reset(self) -> None:
        self._states.clear()
