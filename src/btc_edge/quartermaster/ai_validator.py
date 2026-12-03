"""DeepSeek AI validity gate for the Quartermaster.

Calls DeepSeek's chat-completions endpoint with ``response_format=json_object``
and a STRICT timeout, then parses the verdict. Every failure path is explicit:
malformed / markdown-wrapped JSON -> ``valid=False``; out-of-range confidence ->
clamped; HTTP 429 / 5xx / timeout -> ``source=fallback_*`` so the supervisor can
honor ``ai_fail_open``. The HTTP transport is injectable for tests.
"""

from __future__ import annotations

import asyncio
import json
import re
from dataclasses import dataclass
from typing import Any, Awaitable, Callable, Optional

from btc_edge.quartermaster.models import AIValidationResult

DEFAULT_BASE_URL = "https://api.deepseek.com"
DEFAULT_MODEL = "deepseek-chat"

#: async (url, headers, json_body, timeout_s) -> (status_code:int, text:str)
Transport = Callable[
    [str, dict[str, str], dict[str, Any], float],
    Awaitable[tuple[int, str]],
]

_PROMPT = (
    "You are the Quartermaster validity gate for a Kalshi prediction-market trade. "
    "Decide whether this King pick is still valid RIGHT NOW given current market "
    "state. Reply with ONLY a JSON object (no markdown, no commentary) matching "
    "exactly: {\"valid\": bool, \"confidence\": number 0.0-1.0, "
    "\"suggested_max_cents\": int|null, \"reason\": string}. "
    "Input: {input_json}"
)


def build_prompt(context: dict[str, Any]) -> str:
    """Render the compact prompt from the signal + live-market context."""
    keys = (
        "signal_id", "ticker", "side", "reference_price_cents",
        "current_ask_cents", "current_bid_cents", "seconds_since_signal",
        "seconds_to_expiry", "underlying_symbol", "spot_price", "strike_price",
        "raw_note",
    )
    safe = {k: context.get(k) for k in keys}
    # ``.replace`` (not ``.format``) so the JSON braces in the instruction are
    # never mistaken for format fields.
    return _PROMPT.replace("{input_json}", json.dumps(safe, separators=(",", ":")))


def parse_validation_response(text: str) -> AIValidationResult:
    """Parse the DeepSeek JSON verdict, tolerating markdown fences + junk.

    A parse failure yields ``valid=False`` with ``source="malformed"`` (never raises).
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
        return AIValidationResult(
            valid=False, confidence=0.0, reason="AI returned malformed JSON",
            source="malformed", raw=raw[:500],
        )
    if not isinstance(data, dict):
        return AIValidationResult(
            valid=False, confidence=0.0, reason="AI returned non-object JSON",
            source="malformed", raw=raw[:500],
        )

    valid = bool(data.get("valid", False))
    reason = str(data.get("reason") or "").strip() or ("AI veto" if not valid else "AI approved")

    try:
        confidence = float(data.get("confidence", 0.0))
    except (TypeError, ValueError):
        confidence = 0.0

    suggested: Optional[int] = None
    s = data.get("suggested_max_cents")
    if s is not None:
        try:
            suggested = int(s)
        except (TypeError, ValueError):
            suggested = None

    return AIValidationResult(
        valid=valid,
        confidence=confidence,
        suggested_max_cents=suggested,
        reason=reason,
        source="deepseek",
        raw=raw[:500],
    )


@dataclass(slots=True)
class DeepSeekValidator:
    """Async DeepSeek validity checker with strict timeout + fail-open semantics."""

    api_key: str
    base_url: str = DEFAULT_BASE_URL
    model: str = DEFAULT_MODEL
    timeout_ms: int = 1500
    transport: Optional[Transport] = None

    def configured(self) -> bool:
        return bool(self.api_key)

    async def validate(self, context: dict[str, Any]) -> AIValidationResult:
        if not self.configured():
            return AIValidationResult(
                valid=True, confidence=0.0, reason="AI not configured", source="disabled",
            )
        prompt = build_prompt(context)
        url = f"{self.base_url.rstrip('/')}/chat/completions"
        headers = {
            "Authorization": f"Bearer {self.api_key}",
            "Content-Type": "application/json",
        }
        body = {
            "model": self.model,
            "messages": [{"role": "user", "content": prompt}],
            "response_format": {"type": "json_object"},
            "temperature": 0,
        }
        timeout_s = max(0.05, self.timeout_ms / 1000.0)

        transport = self.transport or _default_transport
        try:
            status, text = await asyncio.wait_for(
                transport(url, headers, body, timeout_s), timeout=timeout_s + 0.5
            )
        except asyncio.TimeoutError:
            return AIValidationResult(
                valid=True, confidence=0.0, reason="AI timed out", source="fallback_timeout",
            )
        except Exception as exc:  # noqa: BLE001 - any transport error degrades gracefully
            return AIValidationResult(
                valid=True, confidence=0.0, reason=f"AI transport error: {exc}",
                source="fallback_error",
            )

        if status != 200:
            return AIValidationResult(
                valid=True, confidence=0.0, reason=f"AI HTTP {status}", source="fallback_error",
            )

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
        return parse_validation_response(content)


async def _default_transport(
    url: str, headers: dict[str, str], body: dict[str, Any], timeout_s: float
) -> tuple[int, str]:
    import httpx

    async with httpx.AsyncClient(timeout=timeout_s) as client:
        resp = await client.post(url, headers=headers, json=body)
        return resp.status_code, resp.text


__all__ = [
    "DEFAULT_BASE_URL",
    "DEFAULT_MODEL",
    "DeepSeekValidator",
    "build_prompt",
    "parse_validation_response",
]

