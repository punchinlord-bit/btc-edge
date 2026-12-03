"""OpenRouter-primary LLM client with an automatic local-Ollama hot fallback.

Every LLM call that drives trade math, probability gating or execution control
goes through ONE place so the routing policy is enforced, not merely documented:

    1. PRIMARY  -- OpenRouter ``/chat/completions`` (DeepSeek V3 for trade math /
                   probability, Qwen 2.5 Coder 32B for the fast execution gate).
    2. FALLBACK -- the LOCAL Ollama ``/api/chat`` server (``qwen2.5-coder:7b``),
                   used automatically the moment OpenRouter times out, rate-limits
                   (HTTP 429), runs out of credits (HTTP 402), rejects the key
                   (401/403) or returns a 5xx.

The fallback is automatic and transparent: callers get one :class:`LLMResult`
with ``provider`` / ``fallback_used`` / ``reason`` populated, so telemetry stays
honest about which engine answered. Nothing here ever raises into a trade path —
a total outage returns ``ok=False`` and the caller keeps its own fail-safe.

Environment (see ``.env.example``)::

    LLM_PRIMARY_PROVIDER=openrouter
    OPENROUTER_API_KEY=sk-or-v1-...
    OPENROUTER_BASE_URL=https://openrouter.ai/api/v1
    OPENROUTER_PRIMARY_MODEL=deepseek/deepseek-chat-v3-0324
    OPENROUTER_FAST_MODEL=qwen/qwen-2.5-coder-32b-instruct
    OPENROUTER_TIMEOUT_MS=2200
    OLLAMA_FALLBACK_ENABLED=true
    OLLAMA_BASE_URL=http://127.0.0.1:11434
    OLLAMA_MODEL=qwen2.5-coder:7b
"""

from __future__ import annotations

import logging
import os
import time
from dataclasses import dataclass
from functools import lru_cache
from typing import Any

import httpx

logger = logging.getLogger(__name__)

# --- defaults (mirror ``config.LLMConfig`` / ``.env.example``) --------------
DEFAULT_PRIMARY_PROVIDER = "openrouter"
DEFAULT_OPENROUTER_BASE_URL = "https://openrouter.ai/api/v1"
DEFAULT_OPENROUTER_PRIMARY_MODEL = "deepseek/deepseek-chat-v3-0324"
DEFAULT_OPENROUTER_FAST_MODEL = "qwen/qwen-2.5-coder-32b-instruct"
DEFAULT_OPENROUTER_TIMEOUT_MS = 2200
DEFAULT_OLLAMA_BASE_URL = "http://127.0.0.1:11434"
DEFAULT_OLLAMA_MODEL = "qwen2.5-coder:7b"
DEFAULT_OLLAMA_TIMEOUT_SEC = 2.0
DEFAULT_DEEPSEEK_BASE_URL = "https://api.deepseek.com/v1"
DEFAULT_DEEPSEEK_MODEL = "deepseek-chat"

# HTTP statuses that MUST fail over immediately (retrying cannot help):
#   401/403 -> bad or revoked key, 402 -> out of credits, 408 -> upstream timeout,
#   429 -> rate limited, 5xx -> provider-side outage.
FAILOVER_STATUS_CODES: frozenset[int] = frozenset(
    {401, 402, 403, 408, 429, 500, 502, 503, 504}
)

# Stable reason codes surfaced to telemetry (safe to log / plot / alert on).
REASON_OK = "ok"
REASON_TIMEOUT = "timeout"
REASON_CREDITS = "insufficient_credits"
REASON_RATE_LIMIT = "rate_limit"
REASON_AUTH = "auth_failed"
REASON_SERVER = "server_error"
REASON_NETWORK = "network_error"
REASON_UNPARSEABLE = "unparseable_reply"
REASON_DISABLED = "primary_disabled"
REASON_FALLBACK_DISABLED = "fallback_disabled"

# Lazily flipped once ``.env`` has been merged into ``os.environ``.
_DOTENV_LOADED = False


# --- env coercion helpers (never raise on malformed input) -----------------
def _env_bool(name: str, default: bool) -> bool:
    raw = os.getenv(name)
    if raw is None or raw.strip() == "":
        return default
    return raw.strip().lower() in {"true", "1", "yes", "on"}


def _env_int(name: str, default: int) -> int:
    try:
        return int(float(os.getenv(name, "") or default))
    except (TypeError, ValueError):
        return default


def _env_float(name: str, default: float) -> float:
    try:
        return float(os.getenv(name, "") or default)
    except (TypeError, ValueError):
        return default


def _env_str(name: str, default: str) -> str:
    raw = os.getenv(name)
    if raw is None or raw.strip() == "":
        return default
    return raw.strip()


def _ensure_dotenv() -> None:
    """Populate ``os.environ`` from ``.env`` when the caller has not already.

    ``scripts/run_engine.py`` calls ``load_dotenv()`` before importing the
    package, so this is a no-op there. It matters for probes, the desktop app and
    one-off scripts that build a client without loading dotenv themselves.
    Existing environment variables always win (``override=False``).
    """
    global _DOTENV_LOADED
    if _DOTENV_LOADED:
        return
    _DOTENV_LOADED = True
    try:
        from dotenv import load_dotenv

        load_dotenv(override=False)
    except Exception:  # noqa: BLE001 - optional dependency / unreadable .env
        logger.debug("python-dotenv unavailable; relying on the process environment")


def _reason_for_status(status: int) -> str:
    """Map an HTTP status to a stable failover reason code."""
    if status == 402:
        return REASON_CREDITS
    if status == 429:
        return REASON_RATE_LIMIT
    if status in (401, 403):
        return REASON_AUTH
    if status >= 500:
        return REASON_SERVER
    return f"http_{status}"


def _extract_openai_text(data: Any) -> str:
    """Pull the assistant text out of an OpenAI-shaped chat-completions body."""
    try:
        choices = data.get("choices") or []
        if choices:
            message = choices[0].get("message") or {}
            content = message.get("content")
            if isinstance(content, str) and content.strip():
                return content.strip()
    except (AttributeError, TypeError, IndexError, KeyError):
        pass
    return ""


def _extract_ollama_text(data: Any) -> str:
    """Pull the assistant text out of a native Ollama ``/api/chat`` body."""
    try:
        message = data.get("message") or {}
        content = message.get("content")
        if isinstance(content, str) and content.strip():
            return content.strip()
        # Older/other Ollama endpoints answer with a bare ``response`` field.
        resp = data.get("response")
        if isinstance(resp, str) and resp.strip():
            return resp.strip()
    except (AttributeError, TypeError, KeyError):
        pass
    return ""


@dataclass
class LLMProviderConfig:
    """Resolved provider configuration (env -> ``settings.llm`` -> defaults)."""

    primary_provider: str = DEFAULT_PRIMARY_PROVIDER
    openrouter_api_key: str = ""
    openrouter_base_url: str = DEFAULT_OPENROUTER_BASE_URL
    openrouter_primary_model: str = DEFAULT_OPENROUTER_PRIMARY_MODEL
    openrouter_fast_model: str = DEFAULT_OPENROUTER_FAST_MODEL
    openrouter_timeout_ms: int = DEFAULT_OPENROUTER_TIMEOUT_MS
    openrouter_app_name: str = "BTC-Edge"
    openrouter_site_url: str = ""
    ollama_fallback_enabled: bool = True
    ollama_base_url: str = DEFAULT_OLLAMA_BASE_URL
    ollama_model: str = DEFAULT_OLLAMA_MODEL
    ollama_num_ctx: int = 1024
    ollama_num_gpu: int = 99
    ollama_temperature: float = 0.35
    ollama_max_tokens: int = 32
    ollama_keep_alive: str = "24h"
    ollama_timeout: float = DEFAULT_OLLAMA_TIMEOUT_SEC
    # Direct DeepSeek API (OpenAI-compatible). Selected by
    # ``LLM_PRIMARY_PROVIDER=deepseek``; used INSTEAD of OpenRouter.
    deepseek_api_key: str = ""
    deepseek_base_url: str = DEFAULT_DEEPSEEK_BASE_URL
    deepseek_model: str = DEFAULT_DEEPSEEK_MODEL
    deepseek_timeout_ms: int = 30000

    @classmethod
    def from_env(cls, settings: Any = None) -> LLMProviderConfig:
        """Build the config from ``OPENROUTER_*`` / ``OLLAMA_*`` env vars.

        Precedence per knob: explicit env var -> ``settings.llm`` -> module
        default. ``settings`` is optional so this module imports cleanly in
        scripts and probes that never build a full ``Settings``.
        """
        _ensure_dotenv()
        llm = getattr(settings, "llm", None) if settings is not None else None
        orouter = getattr(llm, "openrouter", None) if llm is not None else None

        def pick_str(env: str, attr: str, default: str) -> str:
            v = os.getenv(env)
            if v is not None and v.strip() != "":
                return v.strip()
            if orouter is not None:
                vv = getattr(orouter, attr, None)
                if vv is not None and str(vv).strip() != "":
                    return str(vv).strip()
            return default

        def pick_int(env: str, attr: str, default: int) -> int:
            v = os.getenv(env)
            if v is not None and v.strip() != "":
                try:
                    return int(float(v))
                except (TypeError, ValueError):
                    pass
            if orouter is not None:
                vv = getattr(orouter, attr, None)
                if vv is not None:
                    try:
                        return int(vv)
                    except (TypeError, ValueError):
                        pass
            return default

        def ollama_str(env: str, attr: str, default: str) -> str:
            v = os.getenv(env)
            if v is not None and v.strip() != "":
                return v.strip()
            if llm is not None:
                vv = getattr(llm, attr, None)
                if vv is not None and str(vv).strip() != "":
                    return str(vv).strip()
            return default

        return cls(
            primary_provider=pick_str(
                "LLM_PRIMARY_PROVIDER", "primary_provider", DEFAULT_PRIMARY_PROVIDER
            ),
            openrouter_api_key=pick_str("OPENROUTER_API_KEY", "api_key", ""),
            openrouter_base_url=pick_str(
                "OPENROUTER_BASE_URL", "base_url", DEFAULT_OPENROUTER_BASE_URL
            ),
            openrouter_primary_model=pick_str(
                "OPENROUTER_PRIMARY_MODEL",
                "primary_model",
                DEFAULT_OPENROUTER_PRIMARY_MODEL,
            ),
            openrouter_fast_model=pick_str(
                "OPENROUTER_FAST_MODEL", "fast_model", DEFAULT_OPENROUTER_FAST_MODEL
            ),
            openrouter_timeout_ms=pick_int(
                "OPENROUTER_TIMEOUT_MS", "timeout_ms", DEFAULT_OPENROUTER_TIMEOUT_MS
            ),
            openrouter_app_name=pick_str("OPENROUTER_APP_NAME", "app_name", "BTC-Edge"),
            openrouter_site_url=pick_str("OPENROUTER_SITE_URL", "site_url", ""),
            ollama_fallback_enabled=_env_bool("OLLAMA_FALLBACK_ENABLED", True),
            ollama_base_url=ollama_str(
                "OLLAMA_BASE_URL", "ollama_base_url", DEFAULT_OLLAMA_BASE_URL
            ),
            ollama_model=ollama_str("OLLAMA_MODEL", "ollama_model", DEFAULT_OLLAMA_MODEL),
            ollama_num_ctx=_env_int("OLLAMA_NUM_CTX", 1024),
            ollama_num_gpu=_env_int("OLLAMA_NUM_GPU", 99),
            ollama_temperature=_env_float("OLLAMA_TEMPERATURE", 0.35),
            ollama_max_tokens=_env_int("OLLAMA_NUM_PREDICT", 32),
            ollama_keep_alive=os.getenv("OLLAMA_KEEP_ALIVE", "24h") or "24h",
            ollama_timeout=_env_float("OLLAMA_TIMEOUT", DEFAULT_OLLAMA_TIMEOUT_SEC),
            deepseek_api_key=_env_str("DEEPSEEK_API_KEY", ""),
            deepseek_base_url=_env_str("DEEPSEEK_BASE_URL", DEFAULT_DEEPSEEK_BASE_URL),
            deepseek_model=_env_str("DEEPSEEK_MODEL", DEFAULT_DEEPSEEK_MODEL),
            deepseek_timeout_ms=_env_int("DEEPSEEK_TIMEOUT_MS", 30000),
        )

    def resolved_remote(self) -> tuple[str, str, str, str]:
        """Resolve ``(base_url, api_key, primary_model, fast_model)`` for the
        active remote provider so OpenRouter and direct DeepSeek share one
        OpenAI-compatible ``/chat/completions`` code path."""
        provider = str(self.primary_provider or "").strip().lower()
        if provider == "deepseek":
            return (
                self.deepseek_base_url,
                self.deepseek_api_key,
                self.deepseek_model,
                self.deepseek_model,  # DeepSeek has no separate "fast" tag
            )
        return (
            self.openrouter_base_url,
            self.openrouter_api_key,
            self.openrouter_primary_model,
            self.openrouter_fast_model,
        )

    def summary(self) -> str:
        """One-line, secret-free description for logs and the dashboard."""
        key = "set" if self.openrouter_api_key else "unset"
        return (
            f"primary={self.primary_provider} "
            f"openrouter={self.openrouter_base_url} key={key} "
            f"models={self.openrouter_primary_model}/{self.openrouter_fast_model} "
            f"timeout={self.openrouter_timeout_ms}ms | "
            f"fallback={'on' if self.ollama_fallback_enabled else 'off'} "
            f"ollama={self.ollama_base_url} model={self.ollama_model}"
        )


@dataclass
class LLMResult:
    """Outcome of one chat call (primary or fallback)."""

    text: str = ""
    provider: str = ""  # "openrouter" | "ollama" | "none"
    model: str = ""
    ok: bool = False
    fallback_used: bool = False
    # ``reason`` describes the OUTCOME: "ok" when either leg answered, else the
    # failure cause. ``primary_reason`` keeps the remote leg's failure code even
    # when the local fallback rescued the call, so telemetry stays honest.
    reason: str = REASON_OK
    primary_reason: str = ""
    status_code: int | None = None
    latency_ms: float = 0.0

    def as_dict(self) -> dict[str, Any]:
        """Secret-free snapshot for telemetry."""
        return {
            "provider": self.provider,
            "model": self.model,
            "ok": self.ok,
            "fallback_used": self.fallback_used,
            "reason": self.reason,
            "primary_reason": self.primary_reason,
            "status_code": self.status_code,
            "latency_ms": self.latency_ms,
        }


class LLMClient:
    """OpenRouter primary + local-Ollama fallback, in one async call surface."""

    def __init__(self, config: LLMProviderConfig | None = None) -> None:
        self.config = config or LLMProviderConfig.from_env()
        # Live counters exposed to the dashboard / logs. Never contains secrets.
        self.stats: dict[str, Any] = {
            "primary_calls": 0,
            "primary_ok": 0,
            "primary_failures": 0,
            "fallback_calls": 0,
            "fallback_ok": 0,
            "fallback_failures": 0,
            "last_provider": "",
            "last_model": "",
            "last_reason": "",
            # Why the REMOTE leg failed on the most recent fallback rescue.
            "last_primary_reason": "",
            "last_status_code": None,
            "last_latency_ms": 0.0,
        }
        # Cached name of the Ollama model actually installed locally. ``OLLAMA_MODEL``
        # documents ``qwen2.5-coder:7b``, but Ollama usually ships the quantized
        # ``qwen2.5-coder:7b-instruct-q4_K_M`` tag — resolution keeps the hot
        # fallback from silently 404ing on a missing tag.
        self._ollama_model_resolved: str = ""

    # --- capability flags --------------------------------------------------
    @property
    def primary_enabled(self) -> bool:
        """True only when the selected primary provider has a key set."""
        provider = str(self.config.primary_provider or "").strip().lower()
        if provider == "deepseek":
            return bool(self.config.deepseek_api_key)
        return provider == "openrouter" and bool(self.config.openrouter_api_key)

    @property
    def fallback_enabled(self) -> bool:
        """True when the local Ollama fallback is switched on and reachable-looking."""
        return bool(self.config.ollama_fallback_enabled) and bool(
            self.config.ollama_base_url
        )

    @property
    def configured(self) -> bool:
        return self.primary_enabled or self.fallback_enabled

    def status(self) -> dict[str, Any]:
        """Secret-free status snapshot for telemetry."""
        out = dict(self.stats)
        out["primary_enabled"] = self.primary_enabled
        out["fallback_enabled"] = self.fallback_enabled
        out["primary_provider"] = self.config.primary_provider
        out["primary_model"] = self.config.openrouter_primary_model
        out["fast_model"] = self.config.openrouter_fast_model
        out["ollama_model"] = self.config.ollama_model
        # Actual installed tag used for the fallback (may differ from the
        # configured one after auto-resolution).
        out["ollama_model_resolved"] = self._ollama_model_resolved or ""
        out["openrouter_base_url"] = self.config.openrouter_base_url
        out["ollama_base_url"] = self.config.ollama_base_url
        out["openrouter_timeout_ms"] = self.config.openrouter_timeout_ms
        return out

    # --- public API --------------------------------------------------------
    async def chat(
        self,
        messages: list[dict[str, str]],
        *,
        fast: bool = False,
        temperature: float | None = None,
        max_tokens: int | None = None,
        json_mode: bool = False,
        timeout: float | None = None,
        fallback_timeout: float | None = None,
    ) -> LLMResult:
        """Run one chat completion: OpenRouter first, local Ollama on any failure.

        ``fast`` selects ``OPENROUTER_FAST_MODEL`` (the execution gate) instead of
        ``OPENROUTER_PRIMARY_MODEL`` (trade math / probability). ``json_mode`` asks
        both providers for a JSON object.

        Timeouts are per-leg so a slow remote never eats the local budget:
        ``timeout`` caps the PRIMARY leg (default ``OPENROUTER_TIMEOUT_MS/1000``) and
        ``fallback_timeout`` caps the local leg (default ``OLLAMA_TIMEOUT``).

        The call NEVER raises — a total outage returns ``ok=False`` so the caller
        can run its own deterministic fail-safe.
        """
        temp = (
            self.config.ollama_temperature if temperature is None else float(temperature)
        )
        tokens = self.config.ollama_max_tokens if max_tokens is None else int(max_tokens)

        # 1) PRIMARY — OpenRouter.
        primary_failure: LLMResult | None = None
        if self.primary_enabled:
            result = await self.chat_primary(
                messages,
                fast=fast,
                temperature=temp,
                max_tokens=tokens,
                json_mode=json_mode,
                timeout=timeout,
            )
            if result.ok:
                return result
            primary_failure = result
            logger.warning(
                "LLM primary (OpenRouter) failed [%s] -> falling back to local Ollama",
                result.reason,
            )

        # 2) FALLBACK — local Ollama.
        if self.fallback_enabled:
            result = await self._ollama_chat(
                messages,
                temperature=temp,
                max_tokens=tokens,
                json_mode=json_mode,
                timeout=fallback_timeout,
            )
            if result.ok:
                result.fallback_used = primary_failure is not None
                if primary_failure is not None:
                    # Preserve WHY the remote leg failed even though we rescued it.
                    result.primary_reason = primary_failure.reason
                    self.stats["last_primary_reason"] = primary_failure.reason
                return result
            # Both legs failed: report the PRIMARY reason (the operator's real
            # problem is almost always the remote side) but keep both latencies.
            if primary_failure is not None:
                primary_failure.fallback_used = True
                primary_failure.latency_ms = round(
                    primary_failure.latency_ms + result.latency_ms, 1
                )
                return primary_failure
            return result

        # 3) Nothing available.
        if primary_failure is not None:
            primary_failure.reason = primary_failure.reason or REASON_FALLBACK_DISABLED
            return primary_failure
        return LLMResult(provider="none", ok=False, reason=REASON_DISABLED)

    async def chat_primary(
        self,
        messages: list[dict[str, str]],
        *,
        fast: bool = False,
        temperature: float | None = None,
        max_tokens: int | None = None,
        json_mode: bool = False,
        timeout: float | None = None,
    ) -> LLMResult:
        """OpenRouter-only call — no local fallback inside this method.

        Latency-critical callers (the execution gate) use this and keep their OWN
        local streaming fallback, so a failed primary never costs a second
        round-trip. Returns ``ok=False`` with ``reason=REASON_DISABLED`` when the
        primary is switched off or keyless.
        """
        if not self.primary_enabled:
            return LLMResult(provider="none", ok=False, reason=REASON_DISABLED)
        temp = (
            self.config.ollama_temperature if temperature is None else float(temperature)
        )
        tokens = (
            self.config.ollama_max_tokens if max_tokens is None else int(max_tokens)
        )
        _base_url, _api_key, primary_model, fast_model = self.config.resolved_remote()
        return await self._openrouter_chat(
            messages,
            model=(fast_model if fast else primary_model),
            temperature=temp,
            max_tokens=tokens,
            json_mode=json_mode,
            timeout=timeout,
        )

    # --- primary leg -------------------------------------------------------
    async def _openrouter_chat(
        self,
        messages: list[dict[str, str]],
        *,
        model: str,
        temperature: float,
        max_tokens: int,
        json_mode: bool,
        timeout: float | None,
    ) -> LLMResult:
        """One OpenRouter call. Returns ``ok=False`` + a reason code on failure."""
        cfg = self.config
        provider_label = (
            "deepseek" if str(cfg.primary_provider or "").strip().lower() == "deepseek" else "openrouter"
        )
        start = time.perf_counter()

        def _elapsed() -> float:
            return round((time.perf_counter() - start) * 1000.0, 1)

        self.stats["primary_calls"] += 1
        base_url, api_key, _primary_model, _fast_model = cfg.resolved_remote()
        url = f"{base_url.rstrip('/')}/chat/completions"
        headers = {
            "Authorization": f"Bearer {api_key}",
            "Content-Type": "application/json",
            "X-Title": cfg.openrouter_app_name or "BTC-Edge",
        }
        # OpenRouter uses these for attribution/rankings; harmless when blank.
        if cfg.openrouter_site_url:
            headers["HTTP-Referer"] = cfg.openrouter_site_url
        payload: dict[str, Any] = {
            "model": model,
            "messages": messages,
            "temperature": temperature,
            "max_tokens": max_tokens,
            "stream": False,
        }
        if json_mode:
            payload["response_format"] = {"type": "json_object"}
        if timeout is not None:
            call_timeout = float(timeout)
        elif str(cfg.primary_provider or "").strip().lower() == "deepseek":
            call_timeout = max(0.2, cfg.deepseek_timeout_ms / 1000.0)
        else:
            call_timeout = max(0.2, cfg.openrouter_timeout_ms / 1000.0)
        try:
            async with httpx.AsyncClient(timeout=call_timeout) as client:
                resp = await client.post(url, json=payload, headers=headers)
                status = resp.status_code
                if status >= 400 or status in FAILOVER_STATUS_CODES:
                    reason = _reason_for_status(status)
                    self.stats["primary_failures"] += 1
                    self.stats["last_reason"] = reason
                    self.stats["last_status_code"] = status
                    try:
                        body = resp.text[:200]
                    except Exception:  # noqa: BLE001 - diagnostics only
                        body = ""
                    logger.warning("%s HTTP %s (%s): %s", provider_label, status, reason, body)
                    return LLMResult(
                        provider=provider_label,
                        model=model,
                        ok=False,
                        reason=reason,
                        status_code=status,
                        latency_ms=_elapsed(),
                    )
                data = resp.json()
                text = _extract_openai_text(data)
        except httpx.TimeoutException as exc:
            self.stats["primary_failures"] += 1
            self.stats["last_reason"] = REASON_TIMEOUT
            self.stats["last_status_code"] = None
            logger.warning("%s timeout after %.1fs: %s", provider_label, call_timeout, exc)
            return LLMResult(
                provider=provider_label,
                model=model,
                ok=False,
                reason=REASON_TIMEOUT,
                latency_ms=_elapsed(),
            )
        except (httpx.HTTPError, OSError, ValueError) as exc:
            self.stats["primary_failures"] += 1
            self.stats["last_reason"] = REASON_NETWORK
            self.stats["last_status_code"] = None
            logger.warning("%s network/parse error: %s", provider_label, exc)
            return LLMResult(
                provider=provider_label,
                model=model,
                ok=False,
                reason=REASON_NETWORK,
                latency_ms=_elapsed(),
            )
        if not text:
            self.stats["primary_failures"] += 1
            self.stats["last_reason"] = REASON_UNPARSEABLE
            return LLMResult(
                provider=provider_label,
                model=model,
                ok=False,
                reason=REASON_UNPARSEABLE,
                status_code=status,
                latency_ms=_elapsed(),
            )
        self.stats["primary_ok"] += 1
        self.stats["last_provider"] = provider_label
        self.stats["last_model"] = model
        self.stats["last_reason"] = REASON_OK
        self.stats["last_status_code"] = status
        latency = _elapsed()
        self.stats["last_latency_ms"] = latency
        return LLMResult(
            text=text,
            provider=provider_label,
            model=model,
            ok=True,
            reason=REASON_OK,
            status_code=status,
            latency_ms=latency,
        )

    # --- fallback leg ------------------------------------------------------
    async def _ollama_chat(
        self,
        messages: list[dict[str, str]],
        *,
        temperature: float,
        max_tokens: int,
        json_mode: bool,
        timeout: float | None,
    ) -> LLMResult:
        """One local Ollama call against ``OLLAMA_BASE_URL``. Never raises."""
        cfg = self.config
        start = time.perf_counter()

        def _elapsed() -> float:
            return round((time.perf_counter() - start) * 1000.0, 1)

        self.stats["fallback_calls"] += 1
        model = await self._ollama_model_name()
        url = f"{cfg.ollama_base_url.rstrip('/')}/api/chat"
        payload: dict[str, Any] = {
            "model": model,
            "messages": messages,
            "stream": False,
            "keep_alive": cfg.ollama_keep_alive,
            "options": {
                "temperature": temperature,
                "num_ctx": cfg.ollama_num_ctx,
                "num_predict": max_tokens,
                "num_gpu": cfg.ollama_num_gpu,
            },
        }
        if json_mode:
            payload["format"] = "json"
        call_timeout = float(timeout) if timeout is not None else cfg.ollama_timeout
        try:
            async with httpx.AsyncClient(timeout=call_timeout) as client:
                resp = await client.post(url, json=payload)
                status = resp.status_code
                if status >= 400:
                    self.stats["fallback_failures"] += 1
                    self.stats["last_reason"] = _reason_for_status(status)
                    logger.warning("Ollama HTTP %s on fallback", status)
                    return LLMResult(
                        provider="ollama",
                        model=model,
                        ok=False,
                        reason=_reason_for_status(status),
                        status_code=status,
                        latency_ms=_elapsed(),
                    )
                data = resp.json()
                text = _extract_ollama_text(data)
        except httpx.TimeoutException:
            self.stats["fallback_failures"] += 1
            self.stats["last_reason"] = REASON_TIMEOUT
            logger.warning("Ollama fallback timeout after %.1fs", call_timeout)
            return LLMResult(
                provider="ollama",
                model=model,
                ok=False,
                reason=REASON_TIMEOUT,
                latency_ms=_elapsed(),
            )
        except (httpx.HTTPError, OSError, ValueError) as exc:
            self.stats["fallback_failures"] += 1
            self.stats["last_reason"] = REASON_NETWORK
            logger.warning("Ollama fallback unreachable: %s", exc)
            return LLMResult(
                provider="ollama",
                model=model,
                ok=False,
                reason=REASON_NETWORK,
                latency_ms=_elapsed(),
            )
        if not text:
            self.stats["fallback_failures"] += 1
            self.stats["last_reason"] = REASON_UNPARSEABLE
            return LLMResult(
                provider="ollama",
                model=model,
                ok=False,
                reason=REASON_UNPARSEABLE,
                status_code=status,
                latency_ms=_elapsed(),
            )
        self.stats["fallback_ok"] += 1
        self.stats["last_provider"] = "ollama"
        self.stats["last_model"] = model
        self.stats["last_reason"] = REASON_OK
        self.stats["last_status_code"] = status
        latency = _elapsed()
        self.stats["last_latency_ms"] = latency
        return LLMResult(
            text=text,
            provider="ollama",
            model=model,
            ok=True,
            reason=REASON_OK,
            status_code=status,
            latency_ms=latency,
        )

    # --- Ollama model resolution -------------------------------------------
    async def _ollama_model_name(self) -> str:
        """Return the configured Ollama model, auto-resolving a missing tag.

        ``OLLAMA_MODEL`` documents ``qwen2.5-coder:7b``, but Ollama commonly ships
        only the quantized ``qwen2.5-coder:7b-instruct-q4_K_M`` tag. When the
        configured name is absent from ``/api/tags`` we switch to the closest
        installed 7B coder variant so the hot fallback never silently 404s.
        Resolved once per client and cached.
        """
        if self._ollama_model_resolved:
            return self._ollama_model_resolved
        configured = self.config.ollama_model
        self._ollama_model_resolved = configured
        try:
            async with httpx.AsyncClient(timeout=2.0) as client:
                resp = await client.get(
                    f"{self.config.ollama_base_url.rstrip('/')}/api/tags"
                )
                if resp.status_code == 200:
                    names = [
                        m.get("name")
                        for m in (resp.json().get("models") or [])
                        if isinstance(m, dict)
                    ]
                    if configured in names:
                        return configured
                    base, _, tag = configured.partition(":")
                    # Prefer a variant whose TAG starts with the configured tag
                    # (``qwen2.5-coder:7b`` -> ``qwen2.5-coder:7b-instruct-q4_K_M``)
                    # so a 3B sibling is never picked to stand in for a 7B model.
                    same_tag = [
                        n
                        for n in names
                        if isinstance(n, str)
                        and n.partition(":")[0] == base
                        and tag
                        and n.partition(":")[2].startswith(tag)
                    ]
                    same_base = [
                        n
                        for n in names
                        if isinstance(n, str) and n.partition(":")[0] == base
                    ]
                    candidates = same_tag or same_base
                    if candidates:
                        # Shortest tag wins among equally-prefixed variants.
                        pick = sorted(candidates, key=lambda n: (len(n), n))[0]
                        logger.warning(
                            "Ollama model %r not installed; using installed %r",
                            configured,
                            pick,
                        )
                        self._ollama_model_resolved = pick
        except Exception:  # noqa: BLE001 - resolution is best-effort only
            pass
        return self._ollama_model_resolved


# --- module-level factories -------------------------------------------------
def build_llm_client(settings: Any = None) -> LLMClient:
    """Build a fresh :class:`LLMClient` from env + optional ``Settings``."""
    return LLMClient(LLMProviderConfig.from_env(settings))


@lru_cache(maxsize=1)
def get_llm_client() -> LLMClient:
    """Process-wide singleton so counters/telemetry stay coherent."""
    return build_llm_client()


def llm_status(client: LLMClient | None = None) -> dict[str, Any]:
    """Secret-free status snapshot for dashboards / health endpoints."""
    return (client or get_llm_client()).status()


__all__ = [
    "DEFAULT_OLLAMA_BASE_URL",
    "DEFAULT_OLLAMA_MODEL",
    "DEFAULT_OLLAMA_TIMEOUT_SEC",
    "DEFAULT_OPENROUTER_BASE_URL",
    "DEFAULT_OPENROUTER_FAST_MODEL",
    "DEFAULT_OPENROUTER_PRIMARY_MODEL",
    "DEFAULT_OPENROUTER_TIMEOUT_MS",
    "DEFAULT_PRIMARY_PROVIDER",
    "FAILOVER_STATUS_CODES",
    "LLMClient",
    "LLMProviderConfig",
    "LLMResult",
    "REASON_AUTH",
    "REASON_CREDITS",
    "REASON_DISABLED",
    "REASON_FALLBACK_DISABLED",
    "REASON_NETWORK",
    "REASON_OK",
    "REASON_RATE_LIMIT",
    "REASON_SERVER",
    "REASON_TIMEOUT",
    "REASON_UNPARSEABLE",
    "build_llm_client",
    "get_llm_client",
    "llm_status",
]
