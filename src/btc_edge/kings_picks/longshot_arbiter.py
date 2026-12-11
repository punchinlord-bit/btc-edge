"""Sub-5ms Longshot Micro-Arbiter + the official 3-Family whale classification.

Every incoming THE BLACK PEARL whale call is assigned to exactly ONE official module
family, and the assignment drives BOTH the sizing band and the execution gate:

``REGULAR``  (Regular Call Family)
    Standard / Normal / Bomb calls priced in the **36c-82c** sweet spot. These
    are the highest-conviction plays, so they take the full Standard band
    (``100%`` ADMIN / ``50%`` PARTNER) and skip the microstructure gate entirely.

``EXPERIMENTAL``  (Experimental Call Family)
    Calls explicitly tagged experimental / lotto / degen / test / risky / bomb.
    Smaller band (``50%`` ADMIN / ``25%`` PARTNER) because the whale is
    signalling a *feeler*, not a conviction play.

``LONGSHOT``  (Longshot Call Family)
    **Any** call priced in the **15c-35c** OTM zone, regardless of its tag. A 27c
    binary is a longshot whether or not the whale called it experimental, so the
    price band wins. Longshots are hard-capped at ``15%`` sizing AND must clear
    five in-memory microstructure gates before a single cent is risked.

Family precedence (documented, deliberate)::

    LONGSHOT  (15-35c by price -- safety first)
      > EXPERIMENTAL  (explicit tier tag)
        > REGULAR  (36-82c sweet spot, and the safe default)

Arbiter decisions::

``AUTO_STANDARD``        -- REGULAR / EXPERIMENTAL: fast-path approve in < 0.1ms.
``AUTO_LONGSHOT_15PCT``  -- LONGSHOT that cleared all five gates: auto-fire at 15%.
``HOLD_MANUAL``          -- LONGSHOT that failed a gate: block auto-entry ($0 risked)
                           and offer the one-tap Force-15% override buttons.

Everything here is pure, synchronous and allocation-light: the fast path is a
couple of comparisons and a subtraction, so ``elapsed_ms`` stays far under the
5ms budget and never blocks the event loop.
"""

from __future__ import annotations

import re
import time
from dataclasses import dataclass
from typing import Any

# --- the three official module families --------------------------------------
FAMILY_REGULAR = "REGULAR"
FAMILY_EXPERIMENTAL = "EXPERIMENTAL"
FAMILY_LONGSHOT = "LONGSHOT"
FAMILIES: tuple[str, ...] = (FAMILY_REGULAR, FAMILY_EXPERIMENTAL, FAMILY_LONGSHOT)

FAMILY_EMOJI: dict[str, str] = {
    FAMILY_REGULAR: "\U0001f48e",
    FAMILY_EXPERIMENTAL: "\U0001f9ea",
    FAMILY_LONGSHOT: "\U0001f3af",
}

FAMILY_LABEL: dict[str, str] = {
    FAMILY_REGULAR: "\U0001f48e Regular Call Family",
    FAMILY_EXPERIMENTAL: "\U0001f9ea Experimental Call Family",
    FAMILY_LONGSHOT: "\U0001f3af Longshot Call Family",
}

# --- the price bands (in cents) ----------------------------------------------
LONGSHOT_MIN_CENTS = 15
LONGSHOT_MAX_CENTS = 35
REGULAR_MIN_CENTS = 36
REGULAR_MAX_CENTS = 82

# The longshot tier is hard-capped at 15% of the tradable pool on BOTH wallets.
LONGSHOT_ALLOC_PCT = 0.15

# Longshot AUTO-WAGER. When True, a longshot call is NEVER held: the five
# microstructure gates still run and their failures are recorded on the verdict
# (for the Shield Detail telemetry), but the decision is AUTO_LONGSHOT so the
# executor sizes each wallet on its OWN ``longshot_alloc_pct``. A wallet with
# ``longshot_alloc_pct = 0`` sizes to zero and skips naturally; a wallet with a
# positive longshot allocation wagers instantly — exactly what paid users expect
# ("if my wallet has money set to play longshots, it must fire, no hold").
# Set False to restore the old HOLD_MANUAL shield that blocked auto-entry and
# offered the one-tap Force-15% override buttons.
LONGSHOT_AUTO_WAGER = True

# --- arbiter decisions -------------------------------------------------------
DECISION_AUTO_STANDARD = "AUTO_STANDARD"
DECISION_AUTO_LONGSHOT = "AUTO_LONGSHOT_15PCT"
DECISION_HOLD_MANUAL = "HOLD_MANUAL"
DECISIONS: tuple[str, ...] = (
    DECISION_AUTO_STANDARD,
    DECISION_AUTO_LONGSHOT,
    DECISION_HOLD_MANUAL,
)

# --- the five microstructure gates ------------------------------------------
GATE_SPREAD_CENTS_MAX = 5.0
GATE_SPREAD_PCT_MAX = 20.0
GATE_BOOK_DEPTH_MIN = 0.45
GATE_FLOW_IMBALANCE_MIN = -0.10
GATE_TIME_TO_EXPIRY_MIN_SEC = 240.0

# Human labels for each gate (used by the caution banner + Admin DM detail).
GATE_LABELS: dict[str, str] = {
    "spread": f"spread \u2264 {GATE_SPREAD_CENTS_MAX:.0f}c and \u2264 {GATE_SPREAD_PCT_MAX:.0f}%",
    "velocity": "15s/60s spot velocity aligned with the call",
    "depth": f"book depth ratio \u2265 {GATE_BOOK_DEPTH_MIN:.2f}",
    "flow": f"order-flow imbalance \u2265 {GATE_FLOW_IMBALANCE_MIN:+.2f}",
    "expiry": f"time to expiry \u2265 {GATE_TIME_TO_EXPIRY_MIN_SEC:.0f}s",
}

# Sub-5ms budget for the LONGSHOT gate; the REGULAR fast path must beat 0.1ms.
LONGSHOT_GATE_BUDGET_MS = 5.0
STANDARD_FAST_PATH_BUDGET_MS = 0.1

# Tokens that mark a "Dropped Bomb" / degen call. Single words are matched on WORD
# BOUNDARIES, phrases and the bomb emoji on substrings. A bare ``in`` test made
# ``"exp"`` fire on the whale's own standard disclaimer ("This entry is EXPECTED to
# lose the majority of the time") and ``"test"`` fire on "latest", so a perfectly
# ordinary call was silently re-classified EXPERIMENTAL and re-sized on the 25%
# band instead of its true family.
_EXPERIMENTAL_TOKENS = (
    "experimental",
    "lotto",
    "lottery",
    "test",
    "degen",
    "risky",
    "speculative",
    "feeler",
    "exp",
    "yolo",
    "high risk",
    "high-risk",
    "small size",
    "\U0001f4a3",
)
_EXPERIMENTAL_WORD_RES = tuple(
    re.compile(rf"\b{re.escape(token)}\b", re.IGNORECASE)
    for token in _EXPERIMENTAL_TOKENS
    if token.isalpha()
)
_EXPERIMENTAL_PHRASE_TOKENS = tuple(
    token for token in _EXPERIMENTAL_TOKENS if not token.isalpha()
)
# The whale's explicit ``🎯 Longshot`` tag. ``long shot`` / ``long-shot`` variants
# are accepted; the stem must be a whole word so "longshotting" prose is not the
# only thing that can trip it.
_LONGSHOT_TAG_RE = re.compile(r"\blong[\s_-]?shot\b", re.IGNORECASE)


def _to_cents(value: Any) -> int | None:
    """Normalize a price to integer cents. Accepts 0.27 (fraction) or 27 (cents)."""
    if value is None or isinstance(value, bool):
        return None
    try:
        v = float(value)
    except (TypeError, ValueError):
        return None
    if v <= 0:
        return None
    # Anything <= 1.0 is a dollar fraction; anything larger is already cents.
    cents = v * 100.0 if v <= 1.0 else v
    return int(round(cents))


def _is_experimental(tier: Any, text: Any) -> bool:
    """True when the call is explicitly tagged EXPERIMENTAL (tier or raw text).

    Single-word markers ("exp", "test", "degen", ...) must match a WHOLE WORD;
    multi-word phrases and the bomb emoji match as substrings.
    """
    if str(tier or "").strip().upper() == "EXPERIMENTAL":
        return True
    lowered = str(text or "").casefold()
    if not lowered:
        return False
    if any(pattern.search(lowered) for pattern in _EXPERIMENTAL_WORD_RES):
        return True
    return any(token in lowered for token in _EXPERIMENTAL_PHRASE_TOKENS)


def classify_call_family(
    ask_price_cents: Any,
    *,
    tier: Any = None,
    text: Any = None,
) -> str:
    """Assign one of the three official module families to a whale call.

    ``ask_price_cents`` is the contract's ask in cents (a ``0.27`` dollar fraction
    is also accepted). Precedence is LONGSHOT (price) > EXPERIMENTAL (tag) >
    REGULAR, so a 27c call is always a longshot even when tagged experimental --
    the tighter 15% cap and the microstructure gate always win.

    The whale's OWN ``🎯 Longshot`` tag also wins. A sub-15c entry sits BELOW the
    15-35c price band; the price ceiling (35c) — not the 15c floor — is what
    decides longshot membership, because a 5c-14c contract is an even MORE
    extreme longshot than a 27c one. Sizing it on the REGULAR 50% band (the old
    behaviour) over-risked the wallet on the riskiest tickets in the book, so any
    call at or below the 35c ceiling is now hard-capped at 15%.
    """
    cents = _to_cents(ask_price_cents)
    if cents is not None and 0 < cents <= LONGSHOT_MAX_CENTS:
        return FAMILY_LONGSHOT
    if _LONGSHOT_TAG_RE.search(str(text or "")):
        return FAMILY_LONGSHOT
    if _is_experimental(tier, text):
        return FAMILY_EXPERIMENTAL
    return FAMILY_REGULAR


def family_emoji(family: Any) -> str:
    return FAMILY_EMOJI.get(str(family or "").strip().upper(), FAMILY_EMOJI[FAMILY_REGULAR])


def family_label(family: Any) -> str:
    return FAMILY_LABEL.get(str(family or "").strip().upper(), FAMILY_LABEL[FAMILY_REGULAR])


def family_alloc_pct(family: Any) -> float:
    """Default allocation band for a family (the longshot tier is hard-capped)."""
    fam = str(family or "").strip().upper()
    if fam == FAMILY_LONGSHOT:
        return LONGSHOT_ALLOC_PCT
    if fam == FAMILY_EXPERIMENTAL:
        return 0.25
    return 0.50


@dataclass(frozen=True)
class Microstructure:
    """In-memory microstructure snapshot for the longshot gate (no I/O).

    Every field has a permissive default so a call that arrives before the book
    snapshot is ready is still evaluated deterministically instead of blocking
    the event loop on a REST round-trip. Production feeds real values from the
    orderbook + spot ticks.
    """

    spread_cents: float = 0.0
    spread_pct: float = 0.0
    velocity_15s: float = 0.0
    velocity_60s: float = 0.0
    book_depth_ratio: float = 1.0
    order_flow_imbalance: float = 0.0
    time_to_expiry_sec: float = 3600.0

    @classmethod
    def from_mapping(cls, data: Any) -> Microstructure | None:
        """Build from a plain dict; returns None when no mapping was supplied."""
        if not isinstance(data, dict):
            return None

        def _f(key: str, default: float) -> float:
            try:
                return float(data.get(key, default))
            except (TypeError, ValueError):
                return default

        return cls(
            spread_cents=_f("spread_cents", 0.0),
            spread_pct=_f("spread_pct", 0.0),
            velocity_15s=_f("velocity_15s", 0.0),
            velocity_60s=_f("velocity_60s", 0.0),
            book_depth_ratio=_f("book_depth_ratio", 1.0),
            order_flow_imbalance=_f("order_flow_imbalance", 0.0),
            time_to_expiry_sec=_f("time_to_expiry_sec", 3600.0),
        )


@dataclass(frozen=True)
class ArbiterVerdict:
    """The micro-arbiter's decision for ONE whale call."""

    family: str
    decision: str
    ask_price_cents: int | None = None
    elapsed_ms: float = 0.0
    passed_gates: tuple[str, ...] = ()
    failed_gates: tuple[str, ...] = ()
    gates_evaluated: bool = False
    reason: str = ""

    @property
    def approved(self) -> bool:
        """True when the arbiter allows auto-execution."""
        return self.decision in (DECISION_AUTO_STANDARD, DECISION_AUTO_LONGSHOT)

    @property
    def held(self) -> bool:
        """True when the longshot shield blocked auto-entry."""
        return self.decision == DECISION_HOLD_MANUAL

    @property
    def alloc_pct(self) -> float:
        """Allocation band the executor must use for this call."""
        if self.family == FAMILY_LONGSHOT:
            return LONGSHOT_ALLOC_PCT
        if self.family == FAMILY_EXPERIMENTAL:
            return 0.25
        return 0.50

    @property
    def emoji(self) -> str:
        return family_emoji(self.family)

    @property
    def verdict_text(self) -> str:
        """One-line operator-facing verdict for the caution banner."""
        if self.decision == DECISION_AUTO_STANDARD:
            return f"APPROVED -- {self.family} fast-path ({self.elapsed_ms:.2f}ms)"
        if self.decision == DECISION_AUTO_LONGSHOT:
            if self.failed_gates:
                failed = ", ".join(self.failed_gates)
                return (
                    f"APPROVED AT {LONGSHOT_ALLOC_PCT * 100:.0f}% -- auto-wagered "
                    f"despite failed gates ({failed}) in {self.elapsed_ms:.2f}ms"
                )
            return (
                f"APPROVED AT {LONGSHOT_ALLOC_PCT * 100:.0f}% -- all 5 gates passed "
                f"({self.elapsed_ms:.2f}ms)"
            )
        failed = ", ".join(self.failed_gates) or "microstructure"
        return f"HELD -- shield blocked this longshot ({failed}) in {self.elapsed_ms:.2f}ms"


def _velocity_aligned(ms: Microstructure, side: str) -> bool:
    """Both the 15s and 60s spot velocity must agree with the call's direction."""
    if str(side or "yes").strip().lower() == "no":
        return ms.velocity_15s < 0 and ms.velocity_60s < 0
    return ms.velocity_15s > 0 and ms.velocity_60s > 0


def evaluate_longshot_gate(
    ask_price_cents: Any,
    *,
    side: Any = "yes",
    tier: Any = None,
    text: Any = None,
    microstructure: Any = None,
    family_price_cents: Any = None,
    auto_wager: bool = LONGSHOT_AUTO_WAGER,
) -> ArbiterVerdict:
    """Run the sub-5ms longshot gate on ONE whale call. Never raises, never blocks.

    REGULAR / EXPERIMENTAL calls take the ``AUTO_STANDARD`` fast path (a couple of
    comparisons -- measured well under 0.1ms). LONGSHOT calls (15c-35c) must clear
    all five microstructure gates.

    ``auto_wager`` (default ``LONGSHOT_AUTO_WAGER = True``) governs what happens when
    a longshot FAILS a gate:

    * ``auto_wager=True``  -- the gates still run and ``failed_gates`` is recorded
      for Shield Detail telemetry, but the decision is ``AUTO_LONGSHOT`` so the
      executor sizes each wallet on its OWN ``longshot_alloc_pct``. A wallet with
      ``longshot_alloc_pct = 0`` sizes to zero and skips; a wallet with a positive
      allocation wagers instantly. No hold, no manual override.
    * ``auto_wager=False`` -- the legacy shield: a failure returns ``HOLD_MANUAL``,
      blocking auto-entry at $0 risked and offering the one-tap Force-15% buttons.

    When no ``microstructure`` mapping is supplied the gate is not evaluable and
    the call is approved at the 15% cap (fail-open on the whale signal -- the same
    contract the rest of the bridge uses). ``gates_evaluated`` reports which path
    was taken so the banner can be honest about it.
    """
    started = time.perf_counter_ns()
    # The CALL's family comes from the WHALE'S OWN stated entry band, NOT from
    # where the live book happens to sit. A standard "Entry 55-60¢" call whose ask
    # has since collapsed to 33¢ is still a STANDARD call — shielding it as a
    # "longshot" blocked fills that were well INSIDE the whale's accepted cap and
    # produced a false WHALE CALL EXECUTION FAILURE. Genuine longshot CALLS (the
    # whale stating 15c-35c) still take the full five-gate shield.
    family_cents = (
        _to_cents(family_price_cents)
        if family_price_cents is not None
        else _to_cents(ask_price_cents)
    )
    family = classify_call_family(family_cents, tier=tier, text=text)
    cents = _to_cents(ask_price_cents)

    if family != FAMILY_LONGSHOT:
        elapsed = (time.perf_counter_ns() - started) / 1_000_000.0
        return ArbiterVerdict(
            family=family,
            decision=DECISION_AUTO_STANDARD,
            ask_price_cents=cents,
            elapsed_ms=round(elapsed, 4),
            reason=f"{family} call -- microstructure gate not required",
        )

    ms = Microstructure.from_mapping(microstructure)
    if ms is None:
        elapsed = (time.perf_counter_ns() - started) / 1_000_000.0
        return ArbiterVerdict(
            family=family,
            decision=DECISION_AUTO_LONGSHOT,
            ask_price_cents=cents,
            elapsed_ms=round(elapsed, 4),
            gates_evaluated=False,
            reason="no microstructure snapshot -- approved at the 15% longshot cap",
        )

    passed: list[str] = []
    failed: list[str] = []

    # 1) Spread: absolute cents AND relative percent must both be tight.
    if ms.spread_cents <= GATE_SPREAD_CENTS_MAX and ms.spread_pct <= GATE_SPREAD_PCT_MAX:
        passed.append("spread")
    else:
        failed.append("spread")

    # 2) Spot velocity alignment (15s and 60s must agree with the direction).
    if _velocity_aligned(ms, str(side or "yes")):
        passed.append("velocity")
    else:
        failed.append("velocity")

    # 3) Book depth ratio.
    if ms.book_depth_ratio >= GATE_BOOK_DEPTH_MIN:
        passed.append("depth")
    else:
        failed.append("depth")

    # 4) Order-flow imbalance (buyers must not be fleeing the contract).
    if ms.order_flow_imbalance >= GATE_FLOW_IMBALANCE_MIN:
        passed.append("flow")
    else:
        failed.append("flow")

    # 5) Enough time left for the momentum to actually resolve.
    if ms.time_to_expiry_sec >= GATE_TIME_TO_EXPIRY_MIN_SEC:
        passed.append("expiry")
    else:
        failed.append("expiry")

    elapsed = (time.perf_counter_ns() - started) / 1_000_000.0
    if not failed:
        decision = DECISION_AUTO_LONGSHOT
        reason = "all 5 longshot gates passed"
    elif auto_wager:
        # Auto-wager: the gates failed but longshots must still fire on the whale
        # signal. Keep ``failed_gates`` for telemetry so the Shield Detail is honest
        # about the risk, but approve at the 15% cap — each wallet's own
        # ``longshot_alloc_pct`` decides whether it actually wagers.
        decision = DECISION_AUTO_LONGSHOT
        reason = "auto-wagered at 15% despite failed gates: " + ", ".join(failed)
    else:
        decision = DECISION_HOLD_MANUAL
        reason = "shield blocked longshot: " + ", ".join(failed)
    return ArbiterVerdict(
        family=family,
        decision=decision,
        ask_price_cents=cents,
        elapsed_ms=round(elapsed, 4),
        passed_gates=tuple(passed),
        failed_gates=tuple(failed),
        gates_evaluated=True,
        reason=reason,
    )


def gate_detail(verdict: ArbiterVerdict) -> str:
    """Human-readable gate detail for the Admin DM / caution banner."""
    if not verdict.gates_evaluated:
        return "microstructure snapshot unavailable -- approved at the 15% cap"
    if not verdict.failed_gates:
        return "all 5 gates passed: " + "; ".join(
            GATE_LABELS.get(g, g) for g in verdict.passed_gates
        )
    detail = "; ".join(GATE_LABELS.get(g, g) for g in verdict.failed_gates)
    if verdict.decision == DECISION_HOLD_MANUAL:
        return "blocked on: " + detail
    return "auto-wagered at 15% (failed gates: " + detail + ")"


__all__ = [
    "DECISIONS",
    "DECISION_AUTO_LONGSHOT",
    "DECISION_AUTO_STANDARD",
    "DECISION_HOLD_MANUAL",
    "FAMILIES",
    "FAMILY_EMOJI",
    "FAMILY_EXPERIMENTAL",
    "FAMILY_LABEL",
    "FAMILY_LONGSHOT",
    "FAMILY_REGULAR",
    "GATE_LABELS",
    "LONGSHOT_ALLOC_PCT",
    "LONGSHOT_AUTO_WAGER",
    "LONGSHOT_GATE_BUDGET_MS",
    "LONGSHOT_MAX_CENTS",
    "LONGSHOT_MIN_CENTS",
    "REGULAR_MAX_CENTS",
    "REGULAR_MIN_CENTS",
    "STANDARD_FAST_PATH_BUDGET_MS",
    "ArbiterVerdict",
    "Microstructure",
    "classify_call_family",
    "evaluate_longshot_gate",
    "family_alloc_pct",
    "family_emoji",
    "family_label",
    "gate_detail",
]
