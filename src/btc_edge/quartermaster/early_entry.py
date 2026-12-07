"""Quartermaster early-entry watcher + DeepSeek validation gate for King's calls.

King (``KingTradezz`` / ``TheHandOfTheKing``) frequently enters 15-minute and
hourly BTC contracts *early* in the window via his bot — sometimes catching
strong momentum, other times jumping in prematurely and taking avoidable losses.

This module intercepts those early entries with a fast ``deepseek-chat`` gate:

* :func:`is_early_king_entry` — deterministic detector (first-5-min 15m entries,
  >40-min-remaining hourly entries, coin-flip <52c and premium-chase >86c zones).
* :func:`validate_king_early_entry_with_deepseek` — a STRICT 3.5s async DeepSeek
  scan returning ``VALID`` / ``WAIT_CONFIRMATION`` / ``PREMATURE_FADE``. Every
  failure path (timeout / transport error / unconfigured) is FAIL-CLOSED to
  ``PREMATURE_FADE`` so a premature chase is never blindly copied.
* :class:`KingEarlyEntryGate` — applies the supervision rules (allow on ``VALID``
  at ``confidence >= 0.65`` up to ``max_safe_entry_cents``, hold on
  ``WAIT_CONFIRMATION``, block + alert on ``PREMATURE_FADE``) and tracks King's
  active calls for loss-mitigation (``win_prob < 0.42`` with ``< 4m`` left).
"""

from __future__ import annotations

import asyncio
import json
import logging
import os
import re
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from typing import Any

logger = logging.getLogger(__name__)

DEFAULT_BASE_URL = "https://api.deepseek.com"
DEFAULT_MODEL = "deepseek-chat"
STRICT_TIMEOUT_S = 3.5

# Early-entry detection thresholds.
EARLY_15M_SECONDS_ELAPSED = 300        # entered in the first 5 minutes
EARLY_HOURLY_MINUTES_REMAINING = 40    # >40 min remaining before close
COINFLIP_LOW_CENTS = 52                # <52c coin-flip zone
PREMIUM_CHASE_HIGH_CENTS = 86          # >86c chasing premium early

# Supervision thresholds.
VALID_CONFIDENCE_MIN = 0.65
MITIGATE_WIN_PROB = 0.42
MITIGATE_MINUTES_LEFT = 4.0

#: async (url, headers, json_body, timeout_s) -> (status_code:int, text:str)
Transport = Callable[
    [str, dict[str, str], dict[str, Any], float],
    Awaitable[tuple[int, str]],
]

_PROMPT = (
    "You are the early-entry validity gate for a Kalshi prediction-market trade. "
    "A trader (King) entered this contract EARLY in its window. Decide whether "
    "copy-entering RIGHT NOW is valid. Reply with ONLY a JSON object (no markdown, "
    "no commentary) matching exactly: {\"verdict\": \"VALID\"|\"PREMATURE_FADE\"|"
    "\"WAIT_CONFIRMATION\", \"confidence\": number 0.0-1.0, "
    "\"max_safe_entry_cents\": int, \"reason\": string}. "
    "VALID only if spot is clearly on King's side with strong momentum and the "
    "entry price is not chasing premium; WAIT_CONFIRMATION if spot is near the "
    "strike and direction is unconfirmed; PREMATURE_FADE if time decay plus spot "
    "distance makes the early entry negative-EV. "
    "Input: {input_json}"
)

_VERDICTS = ("VALID", "WAIT_CONFIRMATION", "PREMATURE_FADE")
@dataclass(slots=True)
class EarlyEntryVerdict:
    """The parsed + validated DeepSeek verdict for one early King entry."""

    verdict: str = "PREMATURE_FADE"
    confidence: float = 0.0
    max_safe_entry_cents: int = 0
    reason: str = ""
    source: str = ""  # "deepseek" | "fallback_timeout" | "fallback_error" | "disabled"
    raw: str = ""

    def __post_init__(self) -> None:
        v = str(self.verdict or "").strip().upper()
        self.verdict = v if v in _VERDICTS else "PREMATURE_FADE"
        try:
            self.confidence = max(0.0, min(1.0, float(self.confidence)))
        except (TypeError, ValueError):
            self.confidence = 0.0
        try:
            self.max_safe_entry_cents = max(0, min(99, int(self.max_safe_entry_cents)))
        except (TypeError, ValueError):
            self.max_safe_entry_cents = 0


@dataclass(slots=True)
class EarlyEntryDecision:
    """The supervision outcome for one early King entry."""

    action: str  # "copy_enter" | "hold_watch" | "block"
    verdict: str
    confidence: float
    max_safe_entry_cents: int
    reason: str


def is_early_king_entry(
    *,
    ticker: str,
    entry_cents: int,
    seconds_elapsed_in_window: float | None = None,
    minutes_remaining: float | None = None,
) -> tuple[bool, list[str]]:
    """Return ``(is_early, reasons)`` for one King fill.

    Flags EARLY when: a ``KXBTC15M`` contract was entered in the first 5 minutes
    (``seconds_elapsed_in_window < 300``), a ``KXBTCD`` hourly contract has
    ``> 40`` minutes remaining, or the entry price sits in a high-risk zone
    (``< 52c`` coin-flip or ``> 86c`` premium-chase).
    """
    t = str(ticker or "").upper()
    reasons: list[str] = []
    try:
        cents = int(entry_cents)
    except (TypeError, ValueError):
        cents = 0

    is_15m = "15M" in t
    is_hourly = bool(re.search(r"-(T|B)\d", t)) or bool(re.match(r"^KX[A-Z]{2,6}D-", t))

    if (
        is_15m
        and seconds_elapsed_in_window is not None
        and float(seconds_elapsed_in_window) < EARLY_15M_SECONDS_ELAPSED
    ):
        reasons.append("15m_first_5min")
    if (
        is_hourly
        and minutes_remaining is not None
        and float(minutes_remaining) > EARLY_HOURLY_MINUTES_REMAINING
    ):
        reasons.append("hourly_>40min_left")
    if 0 < cents < COINFLIP_LOW_CENTS:
        reasons.append("coinflip_zone(<52c)")
    if cents > PREMIUM_CHASE_HIGH_CENTS:
        reasons.append("chasing_premium(>86c)")

    return bool(reasons), reasons


def build_early_entry_context(**fields: Any) -> dict[str, Any]:
    """Build the compact JSON context payload handed to DeepSeek.

    Accepts the raw signal/market fields and normalizes them into the exact keys
    the gate consumes (missing values default to ``None`` so the model sees a
    complete, stable schema).
    """
    return {
        "ticker": str(fields.get("ticker") or ""),
        "side": str(fields.get("side") or "").lower(),
        "entry_cents": fields.get("entry_cents"),
        "time_remaining_sec": fields.get("time_remaining_sec"),
        "spot_price": fields.get("spot_price"),
        "strike_price": fields.get("strike_price"),
        "distance_to_strike_dollars": fields.get("distance_to_strike_dollars"),
        "distance_to_strike_pct": fields.get("distance_to_strike_pct"),
        "momentum_1m": fields.get("momentum_1m"),
        "momentum_3m": fields.get("momentum_3m"),
        "cvd_delta": fields.get("cvd_delta"),
        "best_bid_cents": fields.get("best_bid_cents"),
        "best_ask_cents": fields.get("best_ask_cents"),
    }


def build_early_entry_prompt(context: dict[str, Any]) -> str:
    """Render the strict JSON-object prompt from the context payload."""
    safe = {
        "ticker": context.get("ticker"),
        "side": context.get("side"),
        "entry_cents": context.get("entry_cents"),
        "time_remaining_sec": context.get("time_remaining_sec"),
        "spot_price": context.get("spot_price"),
        "strike_price": context.get("strike_price"),
        "distance_to_strike_dollars": context.get("distance_to_strike_dollars"),
        "distance_to_strike_pct": context.get("distance_to_strike_pct"),
        "momentum_1m": context.get("momentum_1m"),
        "momentum_3m": context.get("momentum_3m"),
        "cvd_delta": context.get("cvd_delta"),
        "best_bid_cents": context.get("best_bid_cents"),
        "best_ask_cents": context.get("best_ask_cents"),
    }
    return _PROMPT.replace("{input_json}", json.dumps(safe, separators=(",", ":")))
def parse_early_entry_verdict(text: str) -> EarlyEntryVerdict:
    """Parse the DeepSeek JSON verdict, tolerating markdown fences + junk.

    A parse failure yields ``PREMATURE_FADE`` (fail-closed), never raises.
    """
    raw = str(text or "").strip()
    fence = re.search(r"```(?:json)?\s*(\{.*?\})\s*```", raw, re.DOTALL)
    if fence:
        raw = fence.group(1).strip()
    else:
        m = re.search(r"\{.*\}", raw, re.DOTALL)
        raw = m.group(0) if m else raw
    try:
        data = json.loads(raw)
    except (TypeError, ValueError):
        return EarlyEntryVerdict(
            verdict="PREMATURE_FADE", confidence=0.0,
            reason="DeepSeek returned malformed JSON", source="fallback_error",
            raw=raw[:500],
        )
    if not isinstance(data, dict):
        return EarlyEntryVerdict(
            verdict="PREMATURE_FADE", confidence=0.0,
            reason="DeepSeek returned non-object JSON", source="fallback_error",
            raw=raw[:500],
        )
    return EarlyEntryVerdict(
        verdict=str(data.get("verdict") or "PREMATURE_FADE"),
        confidence=float(data.get("confidence", 0.0) or 0.0),
        max_safe_entry_cents=int(data.get("max_safe_entry_cents", 0) or 0),
        reason=str(data.get("reason") or "").strip(),
        source="deepseek",
        raw=raw[:500],
    )


async def _default_transport(
    url: str, headers: dict[str, str], body: dict[str, Any], timeout_s: float
) -> tuple[int, str]:
    import httpx

    async with httpx.AsyncClient(timeout=timeout_s) as client:
        resp = await client.post(url, headers=headers, json=body)
        return resp.status_code, resp.text


def _fail_closed(why: str, source: str) -> EarlyEntryVerdict:
    return EarlyEntryVerdict(
        verdict="PREMATURE_FADE", confidence=0.0,
        reason=why, source=source,
    )


async def validate_king_early_entry_with_deepseek(
    context: dict[str, Any],
    *,
    api_key: str | None = None,
    base_url: str = DEFAULT_BASE_URL,
    model: str = DEFAULT_MODEL,
    timeout_s: float = STRICT_TIMEOUT_S,
    transport: Transport | None = None,
) -> EarlyEntryVerdict:
    """Run the STRICT 3.5s DeepSeek early-entry scan (fail-closed on any error).

    Returns ``EarlyEntryVerdict``. A timeout, transport error, non-200 response,
    unconfigured key, or unparseable reply all resolve to ``PREMATURE_FADE`` so a
    premature King chase is never blindly copied.
    """
    key = api_key if api_key is not None else os.getenv("DEEPSEEK_API_KEY", "").strip()
    if not key:
        return _fail_closed("DeepSeek API key not configured", "disabled")

    url = f"{base_url.rstrip('/')}/chat/completions"
    headers = {
        "Authorization": f"Bearer {key}",
        "Content-Type": "application/json",
    }
    body = {
        "model": model,
        "messages": [{"role": "user", "content": build_early_entry_prompt(context)}],
        "response_format": {"type": "json_object"},
        "temperature": 0,
    }
    timeout = max(0.1, float(timeout_s))

    send = transport or _default_transport
    try:
        status, text = await asyncio.wait_for(
            send(url, headers, body, timeout), timeout=timeout + 0.5
        )
    except TimeoutError:
        return _fail_closed("DeepSeek early-entry scan timed out", "fallback_timeout")
    except Exception as exc:  # noqa: BLE001 - any transport error degrades fail-closed
        return _fail_closed(f"DeepSeek transport error: {exc}", "fallback_error")

    if status != 200:
        return _fail_closed(f"DeepSeek HTTP {status}", "fallback_error")

    content = text
    try:
        data = json.loads(text)
    except (TypeError, ValueError):
        data = None
    if isinstance(data, dict):
        try:
            content = data["choices"][0]["message"]["content"]
        except (KeyError, IndexError, TypeError):
            content = text
    return parse_early_entry_verdict(content)


def classify_early_entry(verdict: EarlyEntryVerdict) -> EarlyEntryDecision:
    """Apply the supervision rules to a verdict.

    ``VALID`` at ``confidence >= 0.65`` -> ``copy_enter``; ``WAIT_CONFIRMATION``
    -> ``hold_watch``; everything else (incl. ``PREMATURE_FADE``, low-confidence
    ``VALID``, timeout/error) -> ``block``.
    """
    v = verdict.verdict
    if v == "VALID" and verdict.confidence >= VALID_CONFIDENCE_MIN:
        return EarlyEntryDecision(
            action="copy_enter", verdict=v, confidence=verdict.confidence,
            max_safe_entry_cents=verdict.max_safe_entry_cents, reason=verdict.reason,
        )
    if v == "WAIT_CONFIRMATION":
        return EarlyEntryDecision(
            action="hold_watch", verdict=v, confidence=verdict.confidence,
            max_safe_entry_cents=verdict.max_safe_entry_cents, reason=verdict.reason,
        )
    return EarlyEntryDecision(
        action="block", verdict=v, confidence=verdict.confidence,
        max_safe_entry_cents=0, reason=verdict.reason,
    )


def should_mitigate_early_call(win_prob: Any, minutes_remaining: Any) -> bool:
    """True when King's early call should trigger loss-mitigation (early exit).

    Triggers when implied win probability has dropped below ``0.42`` with fewer
    than ``4`` minutes remaining — i.e. a premature call drifting to ``0¢``.
    """
    try:
        wp = float(win_prob)
    except (TypeError, ValueError):
        wp = 0.0
    try:
        mr = float(minutes_remaining)
    except (TypeError, ValueError):
        mr = 0.0
    return wp < MITIGATE_WIN_PROB and mr < MITIGATE_MINUTES_LEFT
class KingEarlyEntryGate:
    """DeepSeek early-entry gate + King active-call supervisor.

    Usage::

        gate = build_gate_from_env()
        decision = await gate.intercept(
            ticker="KXBTC15M-26DEC061330-30", side="yes", entry_cents=58,
            seconds_elapsed_in_window=180,
            spot_price=46520.0, strike_price=46500.0, ...
        )
        # decision is None (not early) or an EarlyEntryDecision.
    """

    def __init__(
        self,
        *,
        api_key: str | None = None,
        base_url: str = DEFAULT_BASE_URL,
        model: str = DEFAULT_MODEL,
        timeout_s: float = STRICT_TIMEOUT_S,
        transport: Transport | None = None,
        alerter: Callable[[str], Awaitable[None]] | None = None,
        on_copy_enter: Callable[[str, str, int], Awaitable[None]] | None = None,
    ) -> None:
        self.api_key = api_key if api_key is not None else os.getenv("DEEPSEEK_API_KEY", "").strip()
        self.base_url = base_url
        self.model = model
        self.timeout_s = timeout_s
        self.transport = transport
        self.alerter = alerter
        self.on_copy_enter = on_copy_enter
        self._active: dict[str, dict[str, Any]] = {}
        self._watch_queue: dict[str, dict[str, Any]] = {}

    @property
    def configured(self) -> bool:
        return bool(self.api_key)

    async def validate(self, context: dict[str, Any]) -> EarlyEntryVerdict:
        return await validate_king_early_entry_with_deepseek(
            context, api_key=self.api_key, base_url=self.base_url,
            model=self.model, timeout_s=self.timeout_s, transport=self.transport,
        )

    async def intercept(
        self,
        *,
        ticker: str,
        side: str,
        entry_cents: int,
        seconds_elapsed_in_window: float | None = None,
        minutes_remaining: float | None = None,
        **market_fields: Any,
    ) -> EarlyEntryDecision | None:
        """Detect + gate one King fill. Returns ``None`` when not early."""
        early, reasons = is_early_king_entry(
            ticker=ticker, entry_cents=entry_cents,
            seconds_elapsed_in_window=seconds_elapsed_in_window,
            minutes_remaining=minutes_remaining,
        )
        if not early:
            return None

        time_remaining_sec = market_fields.pop("time_remaining_sec", None)
        if time_remaining_sec is None and minutes_remaining is not None:
            time_remaining_sec = float(minutes_remaining) * 60.0
        context = build_early_entry_context(
            ticker=ticker, side=side, entry_cents=entry_cents,
            time_remaining_sec=time_remaining_sec, **market_fields,
        )
        verdict = await self.validate(context)
        decision = classify_early_entry(verdict)

        if decision.action == "copy_enter":
            self.register_active_call(
                ticker=ticker, side=side, entry_cents=entry_cents,
                max_safe_entry_cents=decision.max_safe_entry_cents,
                confidence=decision.confidence,
            )
            logger.info(
                "early-entry VALID ticker=%s side=%s conf=%.2f max=%dc (%s) reasons=%s",
                ticker, side, decision.confidence, decision.max_safe_entry_cents,
                verdict.reason, ",".join(reasons),
            )
            if self.on_copy_enter is not None:
                try:
                    await self.on_copy_enter(ticker, side, decision.max_safe_entry_cents)
                except Exception as exc:  # noqa: BLE001 - supervisor hook must not raise
                    logger.warning("early-entry on_copy_enter hook failed: %s", exc)
        elif decision.action == "hold_watch":
            self._watch_queue[ticker] = {
                "side": side, "entry_cents": entry_cents, "reasons": reasons,
            }
            logger.info(
                "early-entry WAIT_CONFIRMATION ticker=%s side=%s (%s) reasons=%s",
                ticker, side, verdict.reason, ",".join(reasons),
            )
        else:  # block
            await self._alert_block(ticker, side, entry_cents, verdict, context, reasons)
        return decision
    async def _alert_block(
        self, ticker: str, side: str, entry_cents: int,
        verdict: EarlyEntryVerdict, context: dict[str, Any], reasons: list[str],
    ) -> None:
        spot = context.get("spot_price")
        strike = context.get("strike_price")
        spot_vs = ""
        if spot is not None and strike is not None:
            try:
                spot_vs = f"spot ${float(spot):,.0f} vs strike ${float(strike):,.0f}"
            except (TypeError, ValueError):
                spot_vs = ""
        line = (
            f"[KingEarlyEntry] PREMATURE_FADE {ticker} {side} @{entry_cents}c "
            f"({','.join(reasons) or verdict.source})\n"
            f"DeepSeek: {verdict.reason}\n{spot_vs}".strip()
        )
        logger.warning("early-entry BLOCKED %s", line)
        if self.alerter is not None:
            try:
                await self.alerter(line)
            except Exception as exc:  # noqa: BLE001 - alerting must never raise
                logger.warning("early-entry alert failed: %s", exc)

    def register_active_call(
        self, *, ticker: str, side: str, entry_cents: int,
        max_safe_entry_cents: int = 0, confidence: float = 0.0,
    ) -> None:
        """Track one of King's active calls for tick-by-tick supervision."""
        self._active[str(ticker)] = {
            "ticker": ticker, "side": side, "entry_cents": entry_cents,
            "max_safe_entry_cents": max_safe_entry_cents, "confidence": confidence,
        }

    @property
    def active_calls(self) -> dict[str, dict[str, Any]]:
        return dict(self._active)

    def mitigate(self, *, win_prob: float | None, minutes_remaining: float | None) -> bool:
        """True when King's early call should trigger loss-mitigation (early exit)."""
        return should_mitigate_early_call(win_prob, minutes_remaining)


def build_gate_from_env(
    *, alerter: Callable[[str], Awaitable[None]] | None = None,
) -> KingEarlyEntryGate:
    """Build the gate from ``DEEPSEEK_*`` env vars (``.env``).

    Honors ``DEEPSEEK_API_KEY`` / ``DEEPSEEK_BASE_URL`` / ``DEEPSEEK_MODEL``; the
    strict 3.5s timeout is fixed so a slow model can never stall an entry.
    """
    base_url = os.getenv("DEEPSEEK_BASE_URL", DEFAULT_BASE_URL).strip() or DEFAULT_BASE_URL
    model = os.getenv("DEEPSEEK_MODEL", DEFAULT_MODEL).strip() or DEFAULT_MODEL
    return KingEarlyEntryGate(
        api_key=os.getenv("DEEPSEEK_API_KEY", "").strip(),
        base_url=base_url,
        model=model,
        timeout_s=STRICT_TIMEOUT_S,
        alerter=alerter,
    )


__all__ = [
    "COINFLIP_LOW_CENTS",
    "DEFAULT_BASE_URL",
    "DEFAULT_MODEL",
    "EARLY_15M_SECONDS_ELAPSED",
    "EARLY_HOURLY_MINUTES_REMAINING",
    "EarlyEntryDecision",
    "EarlyEntryVerdict",
    "KingEarlyEntryGate",
    "MITIGATE_MINUTES_LEFT",
    "MITIGATE_WIN_PROB",
    "PREMIUM_CHASE_HIGH_CENTS",
    "STRICT_TIMEOUT_S",
    "VALID_CONFIDENCE_MIN",
    "build_early_entry_context",
    "build_early_entry_prompt",
    "build_gate_from_env",
    "classify_early_entry",
    "is_early_king_entry",
    "parse_early_entry_verdict",
    "should_mitigate_early_call",
    "validate_king_early_entry_with_deepseek",
]




