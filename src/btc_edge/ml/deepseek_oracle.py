"""Oracle — an independent LLM "voter" for the prediction ensemble.

Adds a non-correlated signal to the bot's probability estimate: every
``refresh_interval`` seconds the engine sends the oracle a compact snapshot of live
features (price action, window delta, book, micro-acceleration, news, regime) and
asks it for a single ``p_up`` (probability BTC settles UP this 15m window).

The result is cached and blended into the ensemble's ``prob_estimate`` at a small
weight, so the LLM *informs* the model without ever dominating it.

TRANSPORT: this speaks the OpenAI chat-completions shape against a LOCAL OLLAMA
server (``http://localhost:11434/v1``) by default. The hosted DeepSeek endpoint
returned ``HTTP 402 Payment Required`` and silently degraded the oracle on every
tick, so the default now points at the local ``qwen2.5-coder:7b`` model: zero
spend, no external rate limit, and nothing to expire.

RELIABILITY CONTRACT — the oracle NEVER degrades to "no opinion" and NEVER blocks
a Whale Call. When the HTTP call times out (default 1.5s), errors, or returns an
unparseable reply, :meth:`Oracle.query` falls back to the in-memory deterministic
microstructure math (:func:`deterministic_p_up`, the same order-book imbalance +
spot-velocity arithmetic the sub-5ms longshot arbiter uses). ``last_source``
reports which path produced the value so telemetry stays honest.
"""

from __future__ import annotations

import json
import logging
import time
from typing import Any

logger = logging.getLogger(__name__)

SYSTEM_PROMPT = (
    "Quant oracle for BTC 15-minute UP probability. "
    "Reply ONLY with JSON on one line: "
    '{"p_up":<0..1>,"confidence":<0..1>,"reason":"<max 6 words>"}. '
    "No markdown, no code fences, no extra text."
)


def _parse_p_up(text: str) -> float | None:
    """Parse the LLM reply into a 0..1 probability (tolerant of stray text)."""
    if not text:
        return None
    try:
        data = json.loads(text.strip())
        p = data.get("p_up")
        if isinstance(p, (int, float)):
            return float(max(0.0, min(1.0, p)))
    except (json.JSONDecodeError, AttributeError):
        pass
    import re

    m = re.search(r'"p_up"\s*:\s*([0-9]*\.?[0-9]+)', text)
    if m:
        try:
            return float(max(0.0, min(1.0, float(m.group(1)))))
        except ValueError:
            return None
    return None


def _clamp(value: float, low: float, high: float) -> float:
    return max(low, min(high, value))


def _f(value: Any, default: float = 0.0) -> float:
    """Coerce to a finite float without ever raising."""
    try:
        out = float(value)
    except (TypeError, ValueError):
        return default
    if out != out:  # NaN
        return default
    return out


def deterministic_p_up(snapshot: dict[str, Any]) -> float:
    """Deterministic microstructure ``p_up`` — the in-memory fail-safe.

    Runs whenever the LLM is unreachable, times out (>1.5s), errors, or returns
    an unparseable reply. It is the SAME arithmetic the sub-5ms longshot arbiter
    runs on order-book imbalance + spot velocity, so the ensemble keeps a real
    opinion instead of collapsing to "no signal" and blocking a live Whale Call.

    Inputs (all optional, every one clamped):
    ``book_imbalance`` 0..1 (0.5 = balanced book, dominant term),
    ``option_implied_prob`` 0..1 (the market's own price, blended at 25%),
    ``window_delta_pct``, ``micro_acceleration``, ``news_sentiment`` -1..1,
    ``recent_prices`` (derives spot velocity when not supplied),
    ``time_remaining`` seconds (scales conviction toward the window close).

    Always returns a finite float in [0.01, 0.99]; never raises.
    """
    try:
        imbalance = _clamp(_f(snapshot.get("book_imbalance"), 0.5), 0.0, 1.0)
        implied = _f(snapshot.get("option_implied_prob"), 0.0)
        if implied > 1.0:
            implied = implied / 100.0
        implied = _clamp(implied, 0.0, 1.0)
        delta = _f(snapshot.get("window_delta_pct"), 0.0)
        accel = _f(snapshot.get("micro_acceleration"), 0.0)
        sentiment = _clamp(_f(snapshot.get("news_sentiment"), 0.0), -1.0, 1.0)

        # Spot velocity from the tape when the caller did not supply one.
        velocity = 0.0
        prices = snapshot.get("recent_prices")
        if isinstance(prices, (list, tuple)) and len(prices) >= 2:
            vals = [v for v in (_f(p) for p in prices) if v > 0]
            if len(vals) >= 2 and vals[0] > 0:
                velocity = (vals[-1] - vals[0]) / vals[0] * 100.0

        # 1) Order-book imbalance (0.5 neutral -> -0.5 .. +0.5 swing).
        p = 0.5 + (imbalance - 0.5) * 0.55
        # 2) Momentum: window delta, tape velocity, acceleration.
        p += _clamp(delta, -2.0, 2.0) * 0.08
        p += _clamp(velocity, -2.0, 2.0) * 0.05
        p += _clamp(accel, -2.0, 2.0) * 0.04
        # 3) The market's own price, blended at a modest weight.
        if implied > 0.0:
            p = 0.75 * p + 0.25 * implied
        # 4) News tone, small influence.
        p += sentiment * 0.03
        # 5) Time remaining: less time left -> conviction toward the current state.
        remaining = _f(snapshot.get("time_remaining"), 0.0)
        if remaining > 0:
            p = 0.5 + (p - 0.5) * _clamp(1.0 - remaining / 900.0, 0.35, 1.0)
        return _clamp(p, 0.01, 0.99)
    except Exception:  # noqa: BLE001 - the fail-safe must never raise
        return 0.5


class DeepSeekOracle:
    """Cached oracle client: local Ollama first, deterministic math as fail-safe.

    The class name is retained for import compatibility across the codebase; the
    default transport is now the LOCAL Ollama OpenAI-compatible endpoint.
    """

    def __init__(
        self,
        base_url: str = "http://127.0.0.1:11434/v1",
        api_key: str = "ollama",
        model: str = "qwen2.5-coder:3b",
        timeout: float = 1.5,
        weight: float = 0.15,
        ttl_seconds: float = 30.0,
        keep_alive: str = "24h",
        temperature: float = 0.1,
        max_tokens: int = 48,
        num_ctx: int = 1024,
        num_gpu: int = 99,
        llm: Any = None,
    ) -> None:
        self.base_url = base_url.rstrip("/")
        self.api_key = api_key
        self.model = model
        self.timeout = timeout
        self.weight = weight
        self.ttl_seconds = ttl_seconds
        # Pin the weights in GPU VRAM so the first call after a quiet period is
        # not a multi-second cold load. ``24h`` is Ollama's keep_alive syntax.
        self.keep_alive = keep_alive
        self.temperature = temperature
        self.max_tokens = max_tokens
        # VRAM BUDGET. The default Ollama context (4096) plus the 4.7GB of q4_K_M
        # weights does NOT fit a 6GB RTX 3060 that already has ~1.6GB used by
        # desktop apps, so layers spill to CPU and a call takes 11-25s. Dropping
        # num_ctx to 1024 frees ~1.2GB of KV cache immediately and num_gpu=99
        # pushes every layer onto the card. Together they buy a 100% GPU load.
        self.num_ctx = max(256, int(num_ctx))
        self.num_gpu = max(0, int(num_gpu))
        self._latest: float | None = None
        self._latest_confidence: float | None = None
        self._reason: str = ""
        self._last_ts: float = 0.0
        self._error_count: int = 0
        # "ollama" when the LLM answered, "deterministic" when the fail-safe ran.
        self._last_source: str = ""
        # OpenRouter-primary provider client (``btc_edge.ml.llm_provider``). When
        # present it becomes the PRIMARY inference leg for trade math /
        # probability gating; the local Ollama model answers automatically as the
        # hot fallback and ``deterministic_p_up`` remains the final fail-safe.
        self.llm = llm
        # Model actually used for the most recent successful answer.
        self._last_model: str = ""
        # True when the last successful answer came from the Ollama fallback leg.
        self._last_fallback_used: bool = False

    @property
    def configured(self) -> bool:
        """True when ANY inference leg is available (provider, or legacy HTTP)."""
        if self.llm is not None and getattr(self.llm, "configured", False):
            return True
        return bool(self.api_key) and bool(self.base_url)

    @property
    def latest(self) -> float | None:
        return self._latest

    @property
    def latest_confidence(self) -> float | None:
        return self._latest_confidence

    @property
    def reason(self) -> str:
        return self._reason

    @property
    def error_count(self) -> int:
        return self._error_count

    @property
    def last_source(self) -> str:
        """``"openrouter"``/``"ollama"`` when the LLM answered, else ``"deterministic"``."""
        return self._last_source

    @property
    def last_model(self) -> str:
        """Model id behind the most recent successful answer (empty on fail-safe)."""
        return self._last_model

    @property
    def last_fallback_used(self) -> bool:
        """True when the most recent answer came from the Ollama fallback leg."""
        return bool(self._last_fallback_used)

    def stale(self, now: float | None = None) -> bool:
        now = time.time() if now is None else now
        return (now - self._last_ts) >= self.ttl_seconds

    @staticmethod
    def build_prompt(snapshot: dict[str, Any]) -> str:
        """Render a compact live snapshot into the LLM prompt.

        Emitted as a single short KEY=VALUE line rather than a JSON blob. The
        3B model prefills ~3x faster on this form (467 chars JSON -> ~110 chars),
        which is the difference between ~1200ms and sub-800ms per oracle call.
        """
        tape = snapshot.get("recent_prices") or []
        try:
            tape_s = ",".join(f"{_f(p):.0f}" for p in list(tape)[-3:])
        except TypeError:
            tape_s = ""

        def _fmt(name: str, value: Any, spec: str = ".3f") -> str:
            if value is None:
                return ""
            try:
                return f"{name}={float(value):{spec}}"
            except (TypeError, ValueError):
                return f"{name}={value}"

        parts = [
            _fmt("d", snapshot.get("window_delta_pct"), "+.2f"),
            _fmt("imp", snapshot.get("option_implied_prob")),
            _fmt("acc", snapshot.get("micro_acceleration"), "+.2f"),
            _fmt("imb", snapshot.get("book_imbalance")),
            _fmt("sent", snapshot.get("news_sentiment"), "+.2f"),
            _fmt("t", snapshot.get("time_remaining"), ".0f"),
            _fmt("regime", snapshot.get("regime")),
            _fmt("rv", snapshot.get("realized_vol")),
            _fmt("iv", snapshot.get("implied_vol")),
            _fmt("px", snapshot.get("contract_price")),
            _fmt("bid", snapshot.get("best_bid")),
            _fmt("ask", snapshot.get("best_ask")),
            _fmt("spot", snapshot.get("btc_price"), ".0f"),
            _fmt("open", snapshot.get("window_open_price"), ".0f"),
        ]
        if tape_s:
            parts.append(f"tape={tape_s}")
        body = " | ".join(p for p in parts if p)
        return f"BTC 15m snapshot: {body}\nEstimate p_up (window settles UP)."

    def _fail_safe(self, snapshot: dict[str, Any], why: str) -> float:
        """Deterministic microstructure fallback — NEVER returns None.

        The whole point of this path is that a 402 / timeout / parse failure must
        not strip the ensemble of its non-correlated voter. The deterministic
        math always produces a usable ``p_up``, so a Whale Call is never blocked
        by an unavailable LLM.
        """
        p = deterministic_p_up(snapshot)
        self._latest = p
        self._last_ts = time.time()
        self._last_source = "deterministic"
        self._latest_confidence = 0.5
        self._reason = f"deterministic fallback ({why})"
        self._last_model = ""
        self._last_fallback_used = False
        return p

    async def _query_via_provider(self, snapshot: dict[str, Any]) -> float:
        """PRIMARY path — OpenRouter first, local Ollama automatically, math last.

        ``LLMClient.chat`` already implements the failover ladder (timeout / 429 /
        402 / 401 / 403 / 5xx -> local Ollama). Whatever it cannot answer routes to
        :meth:`_fail_safe`, so the oracle never loses its non-correlated voter.
        """
        messages = [
            {"role": "system", "content": SYSTEM_PROMPT},
            {"role": "user", "content": self.build_prompt(snapshot)},
        ]
        result = await self.llm.chat(
            messages,
            fast=False,  # trade math / probability gating -> primary model
            temperature=self.temperature,
            max_tokens=max(self.max_tokens, 96),
            json_mode=True,
            # Primary leg uses OPENROUTER_TIMEOUT_MS (2200ms default); the local
            # fallback keeps the oracle's tuned fast cap so a warm 7B answers in
            # ~0.5s instead of waiting on a slow remote.
            timeout=None,
            fallback_timeout=max(self.timeout, 0.2),
        )
        if not result.ok:
            self._error_count += 1
            logger.warning(
                "Oracle LLM legs failed [%s] -> deterministic microstructure fallback",
                result.reason,
            )
            return self._fail_safe(snapshot, f"llm:{result.reason}")

        p = _parse_p_up(result.text)
        if p is None:
            self._error_count += 1
            logger.warning(
                "Oracle returned unparseable reply (%r) -> deterministic fallback",
                result.text[:120],
            )
            return self._fail_safe(snapshot, "unparseable")

        self._latest = p
        self._last_ts = time.time()
        self._last_source = result.provider or "ollama"
        self._last_model = result.model
        self._last_fallback_used = bool(result.fallback_used)
        self._error_count = 0
        try:
            data = json.loads(result.text.strip())
            self._latest_confidence = float(data.get("confidence", 0.5))
            self._reason = str(data.get("reason", ""))
        except (json.JSONDecodeError, AttributeError, TypeError, ValueError):
            self._latest_confidence = 0.5
            self._reason = result.text
        return p

    async def query(self, snapshot: dict[str, Any]) -> float | None:
        """Ask local Ollama for ``p_up``; fall back to deterministic math on failure.

        Never returns ``None`` when the oracle is configured: a timeout (>1.5s),
        HTTP error, or unparseable reply all route to :meth:`_fail_safe` so the
        oracle can never degrade into "no opinion" and block a live Whale Call.
        """
        if not self.configured:
            return None
        # PRIMARY LADDER — when an OpenRouter/Ollama provider client is attached,
        # route trade math + probability gating through it: OpenRouter first, the
        # local Ollama model as the automatic hot fallback, deterministic math last.
        if self.llm is not None and getattr(self.llm, "configured", False):
            return await self._query_via_provider(snapshot)

        import httpx

        prompt = self.build_prompt(snapshot)
        # TRANSPORT SELECTION — native vs OpenAI-compatible.
        #
        # Ollama's OpenAI layer (``/v1/chat/completions``) SILENTLY IGNORES the
        # ``options`` block, so num_gpu / num_ctx / num_predict never reach the
        # loader. That made the model auto-fit, which chose 100% CPU on this 6GB
        # card, and every call took >1s. The native ``/api/chat`` endpoint DOES
        # honour ``options``, so we use it whenever we are pointed at local
        # Ollama; anything else keeps the OpenAI-compatible path.
        messages = [
            {"role": "system", "content": SYSTEM_PROMPT},
            {"role": "user", "content": prompt},
        ]
        options = {
            "num_gpu": self.num_gpu,
            "num_ctx": self.num_ctx,
            "temperature": self.temperature,
            "num_predict": self.max_tokens,
        }
        native = "11434" in self.base_url or self.api_key == "ollama"
        if native:
            url = self.base_url.replace("/v1", "").rstrip("/") + "/api/chat"
            payload = {
                "model": self.model,
                "messages": messages,
                "stream": False,
                "keep_alive": self.keep_alive,
                "options": options,
            }
            headers: dict[str, str] = {}
        else:
            url = f"{self.base_url}/chat/completions"
            payload = {
                "model": self.model,
                "messages": messages,
                "temperature": self.temperature,
                "max_tokens": self.max_tokens,
                "keep_alive": self.keep_alive,
                "stream": False,
                "options": options,
            }
            headers = {"Authorization": f"Bearer {self.api_key}"}
        try:
            async with httpx.AsyncClient(timeout=self.timeout) as client:
                resp = await client.post(url, json=payload, headers=headers)
                resp.raise_for_status()
                data = resp.json()
                text = (
                    data.get("message", {}).get("content")
                    or data.get("choices", [{}])[0].get("message", {}).get("content", "")
                )
                text = (text or "").strip()
        except Exception as exc:  # noqa: BLE001 - ALWAYS degrade to deterministic
            self._error_count += 1
            logger.warning(
                "Oracle HTTP call failed (%s) -> deterministic microstructure fallback",
                exc,
            )
            return self._fail_safe(snapshot, type(exc).__name__)

        p = _parse_p_up(text)
        if p is None:
            self._error_count += 1
            logger.warning(
                "Oracle returned unparseable reply (%r) -> deterministic fallback",
                text[:120],
            )
            return self._fail_safe(snapshot, "unparseable")

        self._latest = p
        self._last_ts = time.time()
        self._last_source = "ollama"
        self._last_model = self.model
        self._last_fallback_used = False
        self._error_count = 0
        try:
            data = json.loads(text.strip())
            self._latest_confidence = float(data.get("confidence", 0.5))
            self._reason = str(data.get("reason", ""))
        except (json.JSONDecodeError, AttributeError):
            self._latest_confidence = 0.5
            self._reason = text
        return p


def build_oracle(settings) -> DeepSeekOracle:
    """Build the oracle from env + config, defaulting to LOCAL Ollama.

    Transport resolution order:

    1. ``AI_BASE_URL`` / ``AI_API_KEY`` / ``AI_MODEL`` env vars (``.env`` now
       points at ``http://localhost:11434/v1`` with the key ``ollama``).
    2. ``settings.ai.*`` from ``config/config.yaml``.
    3. The local-Ollama defaults baked into :class:`DeepSeekOracle`.

    ``OLLAMA_TIMEOUT_SECONDS`` / ``OLLAMA_KEEP_ALIVE`` / ``OLLAMA_MAX_TOKENS`` /
    ``OLLAMA_TEMPERATURE`` optionally override the latency and VRAM-pinning
    parameters without editing code. With no API key at all the oracle is
    disabled and ``query`` stays a no-op.
    """
    import os

    def _env_float(name: str, default: float) -> float:
        try:
            return float(os.getenv(name, "") or default)
        except (TypeError, ValueError):
            return default

    def _env_int(name: str, default: int) -> int:
        try:
            return int(float(os.getenv(name, "") or default))
        except (TypeError, ValueError):
            return default

    return DeepSeekOracle(
        base_url=os.getenv("AI_BASE_URL", settings.ai.base_url),
        api_key=os.getenv("AI_API_KEY", ""),
        model=os.getenv("AI_MODEL", settings.ai.model),
        # 1.5s hard cap: past this the deterministic microstructure math answers
        # instead of letting a slow local model stall the tick.
        timeout=_env_float("OLLAMA_TIMEOUT_SECONDS", 1.5),
        keep_alive=os.getenv("OLLAMA_KEEP_ALIVE", "24h"),
        temperature=_env_float("OLLAMA_TEMPERATURE", 0.1),
        max_tokens=_env_int("OLLAMA_MAX_TOKENS", 48),
        # 1024 context frees ~1.2GB of KV cache vs the 4096 default — the
        # difference between spilling to CPU and fitting 100% on a 6GB card.
        num_ctx=_env_int("OLLAMA_NUM_CTX", 1024),
        num_gpu=_env_int("OLLAMA_NUM_GPU", 99),
        # OpenRouter-primary provider: trade math + probability gating run there
        # first, with the local Ollama model as the automatic hot fallback.
        llm=_build_shared_llm_client(),
    )


def _build_shared_llm_client() -> Any:
    """Return the process-wide OpenRouter/Ollama provider client (or ``None``).

    A shared singleton keeps the failover counters coherent across the oracle,
    the execution gate and the dashboard telemetry. Any import/configuration
    error degrades to ``None`` so the legacy transport stays the active path
    instead of taking the engine down.
    """
    try:
        from btc_edge.ml.llm_provider import get_llm_client

        return get_llm_client()
    except Exception as exc:  # noqa: BLE001 - never break engine startup
        logger.warning("LLM provider unavailable (%s); using legacy transport", exc)
        return None


# Descriptive alias — the module keeps its historical name for imports, but the
# transport is now a local Ollama model, so new code can import ``Oracle``.
Oracle = DeepSeekOracle

