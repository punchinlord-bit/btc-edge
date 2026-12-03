"""Local Ollama 7B execution gate for the 15m BTC pipeline (Street OG persona).

A fast, on-premise LLM gate that decides the trade direction from a compact signal
string. It uses a **prefix-first streaming protocol**: the model is told to start
every reply with ``Y|`` / ``N|`` / ``H|`` (the action) followed by one punchy
street-slang sentence, and the gate extracts the action the instant that first
token lands — firing in ~0.5-1s instead of waiting for the full sentence. It is
ASYNC, fails safe to ``H`` (Hold), and guards against back-to-back ticks piling up
in Ollama's queue via an in-flight lock.

Spec:
* Endpoint: http://127.0.0.1:11434/api/chat
* Model: qwen2.5-coder:7b-instruct-q4_K_M
* Options: temperature=0.35, top_p=0.9, num_ctx=512, num_predict=32, num_gpu=99
* Input: "SIGNAL_STATE: [ALIGNED_BULL|ALIGNED_BEAR|CONFLICT_TRAP|PIN_RISK] | TAPE: [Note]"
* Output: single char 'Y' (Buy Yes) | 'N' (Buy No) | 'H' (Hold) + street-slang talk
"""

from __future__ import annotations

import json
import logging
import re
import time
from typing import Any

import httpx

logger = logging.getLogger(__name__)

DEFAULT_ENDPOINT = "http://127.0.0.1:11434/api/chat"
# 3B: 1.9GB fits 100% in the 6GB RTX 3060's usable VRAM. The 7B spilled 13% to
# CPU and took >1s per call, which blew the oracle's 1.5s hard timeout.
DEFAULT_MODEL = "qwen2.5-coder:3b"
# Fail-safe timeout: the prefix token must land within this window (first-token
# dominated on the 7B; a true hang -> HOLD).
TIMEOUT_SECONDS = 2.0
# Model-picker capability filter: only show models "high enough to actually work".
# 3B/4B are too small to reliably emit Y/N/H (benchmarked: always wrong), and
# ~9GB models (14B / panelmaster) can't load on the 6GB GPU. So keep only 7B-class
# q4 models that both fit and reason well enough for the gate.
MIN_CAPABLE_SIZE_GB = 4.0  # 7B q4 and up (~4.7GB); excludes 3B (1.9GB) / 4B (3.3GB)
MAX_FIT_SIZE_GB = 6.0      # must fit the 6GB VRAM; excludes 14B / panelmaster (~9GB)


def compute_signal_state(model_prob: float, delta_pct: float) -> str:
    """Classify the current signal into one of the four states."""
    if model_prob >= 0.55 and delta_pct >= 0.0:
        return "ALIGNED_BULL"
    if model_prob <= 0.45 and delta_pct <= 0.0:
        return "ALIGNED_BEAR"
    if (model_prob >= 0.55 and delta_pct < 0.0) or (model_prob <= 0.45 and delta_pct > 0.0):
        return "CONFLICT_TRAP"
    return "PIN_RISK"


SYSTEM_PROMPT = (
    "You are a ruthless, street-smart 15m BTC market execution OG running local on the block. "
    'You MUST start EVERY response with the exact action code followed by a pipe: "Y|", "N|", or "H|". '
    "After the pipe, talk heavy street slang (1 short sentence, max 20 words) breaking down "
    "the tape, order book trap, or why we taking the play or keeping our bread tucked. "
    "Never use corny textbook finance words. Keep it raw, sharp, and 100% locked to the "
    "actual numbers/tape provided.\n\n"
    "Rules:\n"
    "1. If SIGNAL_STATE is PIN_RISK or CONFLICT_TRAP -> Start with \"H|\" "
    "(warn 'em MMs setting a trap/pinned strike, keep the bread in your pocket).\n"
    "2. If TAPE shows rejection, absorption against the trade, or chop -> Start with \"H|\" "
    "(tell 'em the tape is fugazi/brick wall, don't donate bread).\n"
    "3. If SIGNAL_STATE is ALIGNED_BULL and TAPE confirms buying -> Start with \"Y|\" "
    "(tell 'em bulls eating the ask wall, run that Yes bag up).\n"
    "4. If SIGNAL_STATE is ALIGNED_BEAR and TAPE confirms selling -> Start with \"N|\" "
    "(tell 'em sellers dumping bricks on the bid, slam the No).\n\n"
    "Examples:\n"
    "H|Man hell nah, that strike is pinned tight—MMs setting a whole trap, keep your bread tucked.\n"
    "Y|Bulls eating up the whole ask wall no crumbs, run that Yes bag up right now!\n"
    "N|Sellers dumping heavy bricks on the bid, floor finna drop out—slam the No!"
)

# Prefix-first regex: the action code MUST be the first non-whitespace char, followed
# immediately by a pipe (e.g. "Y|", "N|", "H|"). This is what makes the gate able to
# fire the verdict on token #1 rather than waiting for the whole slang sentence.
_PREFIX_RE = re.compile(r"^\s*([YNH])\s*\|", re.IGNORECASE)



class OllamaGate:
    """Async Ollama chat client that returns a single Y/N/H verdict."""

    def __init__(
        self,
        endpoint: str = DEFAULT_ENDPOINT,
        model: str = DEFAULT_MODEL,
        timeout: float = TIMEOUT_SECONDS,
        # num_ctx MUST match deepseek_oracle's num_ctx (1024). A mismatch makes
        # Ollama reload the weights on every alternation between the gate's
        # warmup call and the oracle's query, which costs ~1.7s per reload.
        num_ctx: int = 1024,
        num_predict: int = 32,
        temperature: float = 0.35,
        top_p: float = 0.9,
        num_gpu: int = 99,
        keep_alive: Any = -1,
        llm: Any = None,
    ) -> None:
        self.endpoint = endpoint.rstrip("/")
        self.model = model
        self.timeout = timeout
        self.num_ctx = num_ctx
        self.num_predict = num_predict
        self.temperature = temperature
        self.top_p = top_p
        self.num_gpu = num_gpu
        self.keep_alive = keep_alive  # -1 (int) = forever, 0 = unload, or "5m"/"30s"
        # OpenRouter-primary provider client (``btc_edge.ml.llm_provider``). When
        # attached, the FAST model (Qwen 2.5 Coder 32B) answers the Y/N/H verdict
        # first and the local streaming path below stays as the hot fallback.
        # ``None`` keeps the historical local-only behaviour.
        self.llm = llm
        # Provider/model behind the most recent verdict (telemetry only).
        self._last_provider: str = ""
        # True once the configured model tag has been checked against /api/tags.
        self._model_resolved: bool = False
        # In-flight guard: only ONE Ollama request at a time. Back-to-back 15m ticks
        # that arrive while a verdict is still streaming return "H" immediately (fail
        # open) instead of piling into Ollama's queue and producing a stale verdict.
        self._in_flight = False
        # Live status exposed to the dashboard (blinking panel indicator).
        self.stats: dict[str, Any] = {
            "ready": False,
            "last_verdict": "",
            "last_talk": "",
            "last_latency_ms": 0.0,
            "num_verdicts": 0,
            "num_vetoes": 0,
            "num_timeouts": 0,
            "num_busy_holds": 0,
            "last_error": "",
        }

    @property
    def configured(self) -> bool:
        return bool(self.endpoint)

    @staticmethod
    def build_input(signal_state: str, tape_note: str) -> str:
        return f"SIGNAL_STATE: [{signal_state}] | TAPE: [{tape_note}]"

    @staticmethod
    def _parse(text: str) -> str:
        c = (text or "").strip().upper()
        if not c:
            return "H"
        return c[0] if c[0] in ("Y", "N", "H") else "H"

    @staticmethod
    def _extract_prefix(text: str) -> str | None:
        """Return the Y/N/H action the instant a ``Y|``/``N|``/``H|`` prefix appears."""
        m = _PREFIX_RE.match(text or "")
        return m.group(1).upper() if m else None

    @staticmethod
    def _strip_prefix(text: str) -> str:
        """Remove the leading ``Y|``/``N|``/``H|`` prefix, returning the slang talk."""
        return _PREFIX_RE.sub("", text or "").strip()

    def status(self) -> dict[str, Any]:
        """Snapshot of the gate for the dashboard (no secrets)."""
        out = dict(self.stats)
        out["model"] = self.model
        out["endpoint"] = self.endpoint
        out["last_provider"] = self._last_provider
        out["primary_enabled"] = bool(
            self.llm is not None and getattr(self.llm, "primary_enabled", False)
        )
        if out["primary_enabled"]:
            out["primary_model"] = getattr(self.llm.config, "openrouter_fast_model", "")
        return out

    def note_veto(self) -> None:
        """Called by the trading loop when the gate's verdict vetoes a buy."""
        self.stats["num_vetoes"] += 1

    def _payload(self, input_str: str, num_predict: int | None = None, stream: bool = True) -> dict[str, Any]:
        np = self.num_predict if num_predict is None else num_predict
        return {
            "model": self.model,
            "messages": [
                {"role": "system", "content": SYSTEM_PROMPT},
                {"role": "user", "content": input_str},
            ],
            "stream": stream,
            "keep_alive": self.keep_alive,
            "options": {
                "temperature": self.temperature,
                "top_p": self.top_p,
                "num_ctx": self.num_ctx,
                "num_predict": np,
                "num_gpu": self.num_gpu,
            },
        }

    def set_model(self, model: str) -> None:
        """Switch the active model (dashboard picker). Resets the verdict counters."""
        self.model = model
        # A deliberate switch must not be silently overridden by resolution.
        self._model_resolved = True
        self.stats["ready"] = False
        self.stats["last_verdict"] = ""
        self.stats["last_talk"] = ""
        self.stats["num_verdicts"] = 0
        self.stats["num_vetoes"] = 0
        self.stats["num_timeouts"] = 0
        self.stats["num_busy_holds"] = 0
        self.stats["last_error"] = ""

    def set_llm(self, llm: Any) -> None:
        """Attach (or clear) the OpenRouter-primary provider client.

        Called by ``build_ollama_gate`` and available to the dashboard so the
        execution gate can be re-pointed without restarting the engine.
        """
        self.llm = llm

    def base_url(self) -> str:
        """Derive the Ollama base URL (for /api/tags, /api/ps, etc.)."""
        return self.endpoint.rsplit("/api/chat", 1)[0]

    async def unload(self, model: str | None = None) -> None:
        """Free VRAM by unloading a model (``keep_alive=0``)."""
        m = model or self.model
        try:
            async with httpx.AsyncClient(timeout=10.0) as client:
                await client.post(
                    self.endpoint,
                    json={"model": m, "keep_alive": 0, "stream": False},
                )
            logger.info("Ollama unloaded model %s", m)
        except Exception as exc:  # noqa: BLE001 - best-effort unload
            logger.warning("Ollama unload failed for %s: %s", m, exc)

    async def list_models(self) -> list[dict[str, Any]]:
        """List *capable* installed Ollama models (7B-class, fits VRAM) via /api/tags.

        Smaller models (3B/4B) can't reliably emit Y/N/H and larger-than-VRAM
        models (14B/panelmaster at ~9GB) can't load on the 6GB card, so both are
        hidden from the picker.
        """
        try:
            async with httpx.AsyncClient(timeout=5.0) as client:
                resp = await client.get(self.base_url() + "/api/tags")
                resp.raise_for_status()
                out: list[dict[str, Any]] = []
                for m in resp.json().get("models", []):
                    size_gb = round((m.get("size") or 0) / 1e9, 2)
                    if size_gb < MIN_CAPABLE_SIZE_GB or size_gb > MAX_FIT_SIZE_GB:
                        continue
                    out.append({
                        "name": m.get("name"),
                        "size_gb": size_gb,
                    })
                return out
        except Exception:  # noqa: BLE001
            return []

    async def resolve_model(self) -> str:
        """Pick the installed Ollama model matching the configured tag.

        ``OLLAMA_MODEL`` documents ``qwen2.5-coder:7b``, but Ollama commonly ships
        only the quantized ``qwen2.5-coder:7b-instruct-q4_K_M`` tag. If the
        configured tag is not installed we switch to the closest installed
        variant sharing the configured TAG prefix (so a 3B sibling is never used
        in place of a 7B model) and return the active name. Best-effort: on any
        error the configured model is kept untouched.
        """
        try:
            async with httpx.AsyncClient(timeout=5.0) as client:
                resp = await client.get(self.base_url() + "/api/tags")
                resp.raise_for_status()
                names = [
                    m.get("name")
                    for m in (resp.json().get("models") or [])
                    if isinstance(m, dict)
                ]
        except Exception:  # noqa: BLE001 - resolution must never break warmup
            return self.model
        if not names or self.model in names:
            return self.model
        base, _, tag = self.model.partition(":")
        same_tag = [
            n
            for n in names
            if isinstance(n, str)
            and n.partition(":")[0] == base
            and tag
            and n.partition(":")[2].startswith(tag)
        ]
        same_base = [
            n for n in names if isinstance(n, str) and n.partition(":")[0] == base
        ]
        candidates = same_tag or same_base
        if candidates:
            pick = sorted(candidates, key=lambda n: (len(n), n))[0]
            logger.warning(
                "Ollama model %r not installed; switching gate to %r", self.model, pick
            )
            self.set_model(pick)
            return pick
        return self.model

    async def warmup(self, timeout: float = 180.0) -> bool:
        """Pre-load the model so the first live gate call is already warm.

        Uses a long timeout because the first call must load ~4GB of weights into
        GPU/CPU. With ``keep_alive=-1`` the model then stays resident for the whole
        engine session. The configured tag is resolved against ``/api/tags`` first
        so a documented-but-missing tag never bricks the gate.
        """
        if not getattr(self, "_model_resolved", False):
            self._model_resolved = True
            await self.resolve_model()
        try:
            async with httpx.AsyncClient(timeout=timeout) as client:
                resp = await client.post(
                    self.endpoint,
                    json=self._payload(
                        "SIGNAL_STATE: [PIN_RISK] | TAPE: [warmup]", num_predict=1, stream=False
                    ),
                )
                resp.raise_for_status()
            self.stats["ready"] = True
            logger.info("Ollama model loaded (warmup OK): %s", self.model)
            return True
        except Exception as exc:  # noqa: BLE001
            self.stats["ready"] = False
            self.stats["last_error"] = str(exc)[:160]
            logger.warning("Ollama warmup failed: %s", exc)
            return False

    async def is_loaded(self) -> bool:
        """Check whether the model is currently resident via Ollama's /api/ps."""
        try:
            async with httpx.AsyncClient(timeout=3.0) as client:
                resp = await client.get(self.base_url() + "/api/ps")
                resp.raise_for_status()
                models = resp.json().get("models", [])
            return any(m.get("name") == self.model for m in models)
        except Exception:  # noqa: BLE001
            return False

    async def chat(self, input_str: str) -> str:
        """Stream Ollama and return Y/N/H the instant the prefix token lands.

        The verdict fires on the FIRST token (~0.5-1s) instead of waiting for the
        full slang sentence, then fails safe to ``H`` on any timeout/error. A busy
        in-flight guard returns ``H`` immediately so back-to-back 15m ticks never
        pile up in Ollama's queue and produce a stale verdict.
        """
        if self._in_flight:
            self.stats["num_busy_holds"] += 1
            logger.debug("ollama gate busy (in-flight) -> HOLD")
            return "H"
        self._in_flight = True
        start = time.perf_counter()

        # 1) PRIMARY — OpenRouter FAST model (execution control). A primary failure
        #    here costs only the OpenRouter round-trip; the local streaming path
        #    below still answers immediately afterwards.
        primary_verdict = await self._primary_verdict(input_str)
        if primary_verdict is not None:
            self._in_flight = False
            return primary_verdict

        # 2) FALLBACK — local Ollama streaming (unchanged historical path).
        try:
            verdict, talk = await self._stream_chat(input_str)
        except Exception as exc:  # noqa: BLE001 - timeout, connection error, bad body -> HOLD
            self.stats["num_timeouts"] += 1
            self.stats["last_error"] = str(exc)[:160]
            logger.warning("Ollama gate failed (timeout/error) -> HOLD")
            return "H"
        finally:
            self._in_flight = False
        self.stats["ready"] = True
        self.stats["last_verdict"] = verdict
        self.stats["last_talk"] = talk
        self.stats["last_latency_ms"] = round((time.perf_counter() - start) * 1000.0, 1)
        self.stats["num_verdicts"] += 1
        self._last_provider = "ollama"
        return verdict

    async def _primary_verdict(self, input_str: str) -> str | None:
        """Ask the OpenRouter FAST model for the Y/N/H verdict.

        Returns the verdict character when the primary answered cleanly, or
        ``None`` so :meth:`chat` can fall through to the local streaming path.
        A primary outage is never fatal: the caller's ``H`` fail-safe still holds.
        """
        if self.llm is None or not getattr(self.llm, "primary_enabled", False):
            return None
        start = time.perf_counter()
        try:
            result = await self.llm.chat_primary(
                [
                    {"role": "system", "content": SYSTEM_PROMPT},
                    {"role": "user", "content": input_str},
                ],
                fast=True,  # execution controls -> OPENROUTER_FAST_MODEL
                temperature=self.temperature,
                max_tokens=max(self.num_predict, 32),
                timeout=self.timeout,
            )
        except Exception as exc:  # noqa: BLE001 - primary must never break the gate
            logger.warning("Gate primary raised (%s) -> local streaming fallback", exc)
            return None
        if not result.ok:
            logger.info(
                "Gate primary unavailable [%s] -> local streaming fallback",
                result.reason,
            )
            return None
        verdict = self._parse(result.text)
        talk = self._strip_prefix(result.text) or str(result.text or "").strip()
        self.stats["ready"] = True
        self.stats["last_verdict"] = verdict
        self.stats["last_talk"] = talk
        self.stats["last_latency_ms"] = round((time.perf_counter() - start) * 1000.0, 1)
        self.stats["num_verdicts"] += 1
        self._last_provider = result.provider or "openrouter"
        return verdict

    async def _stream_chat(self, input_str: str) -> tuple[str, str]:
        """Stream the NDJSON response and extract ``(verdict, talk)`` prefix-first.

        Breaks the stream as soon as the ``Y|``/``N|``/``H|`` prefix is locked in, so
        the caller fires the trade decision on token #1 without waiting for the rest
        of the street-slang sentence. Falls back to first-char parsing if the model
        broke the prefix format.
        """
        payload = self._payload(input_str)
        full = ""
        verdict: str | None = None
        async with httpx.AsyncClient(timeout=self.timeout) as client:  # noqa: SIM117
            async with client.stream("POST", self.endpoint, json=payload) as resp:
                resp.raise_for_status()
                async for line in resp.aiter_lines():
                    if not line.strip():
                        continue
                    try:
                        data = json.loads(line)
                    except json.JSONDecodeError:
                        continue
                    token = (data.get("message") or {}).get("content", "")
                    if token:
                        full += token
                        if verdict is None:
                            verdict = self._extract_prefix(full)
                    if verdict is not None:
                        break  # zero-latency: action locked, stop buffering
        if verdict is None:
            verdict = self._parse(full)
        return verdict, self._strip_prefix(full)


def _parse_keep_alive(value: Any) -> Any:
    """Coerce a keep-alive value: '-1' -> -1 (int), '0' -> 0, '512' -> 512; else string."""
    if isinstance(value, (int, float)):
        return int(value)
    s = str(value).strip()
    if s.lstrip("-").isdigit():
        return int(s)
    return s


def build_ollama_gate(settings: Any = None) -> OllamaGate:
    """Build the gate from env overrides, then ``settings.ollama``, then defaults.

    Every knob is configurable via ``OLLAMA_*`` env vars or the ``ollama:`` section
    of ``config/config.yaml``.
    """
    import os

    oll = getattr(settings, "ollama", None) if settings is not None else None

    def pick(env: str, attr: str, default: Any) -> Any:
        v = os.getenv(env)
        if v not in (None, ""):
            return v
        if oll is not None:
            vv = getattr(oll, attr, None)
            if vv is not None:
                return vv
        return default

    return OllamaGate(
        endpoint=str(pick("OLLAMA_ENDPOINT", "endpoint", DEFAULT_ENDPOINT)),
        model=str(pick("OLLAMA_MODEL", "model", DEFAULT_MODEL)),
        timeout=float(pick("OLLAMA_TIMEOUT", "timeout_seconds", TIMEOUT_SECONDS)),
        num_ctx=int(pick("OLLAMA_NUM_CTX", "num_ctx", 1024)),
        num_predict=int(pick("OLLAMA_NUM_PREDICT", "num_predict", 32)),
        temperature=float(pick("OLLAMA_TEMPERATURE", "temperature", 0.35)),
        top_p=float(pick("OLLAMA_TOP_P", "top_p", 0.9)),
        num_gpu=int(pick("OLLAMA_NUM_GPU", "num_gpu", 99)),
        keep_alive=_parse_keep_alive(pick("OLLAMA_KEEP_ALIVE", "keep_alive", -1)),
        # OpenRouter-primary execution control: the FAST model answers Y/N/H first
        # and the local streaming path above remains the automatic hot fallback.
        llm=_build_shared_llm_client(),
    )


def _build_shared_llm_client() -> Any:
    """Return the process-wide OpenRouter/Ollama provider client (or ``None``).

    Shares the same singleton as the oracle so the failover counters line up.
    Any import/config error degrades to ``None`` (local-only gate) rather than
    breaking engine startup.
    """
    try:
        from btc_edge.ml.llm_provider import get_llm_client

        return get_llm_client()
    except Exception as exc:  # noqa: BLE001 - never break engine startup
        logger.warning("LLM provider unavailable (%s); gate stays local-only", exc)
        return None
