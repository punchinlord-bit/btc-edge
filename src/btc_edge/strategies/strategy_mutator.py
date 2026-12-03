"""AI meta-mutation engine for the dynamic strategy orchestrator.

When an auto-kill event fires, this module synthesizes a fresh strategy variant via
the local Ollama model (``qwen2.5-coder:7b``). It ingests the post-mortem snapshot +
the failed parameter set, generates an inverse/orthogonal hypothesis (e.g. a
mean-reversion strategy that died in a trend is mutated toward a momentum bias), and
validates the result against strict bounds (min edge >= 4.5%, no out-of-range params)
before it is injected into the live pool.

If Ollama is offline or the mutated params fail validation, it falls back to a
robust conservative trend-following template so the orchestrator never dead-ends.
"""

from __future__ import annotations

import json
import logging
from typing import Any

from btc_edge.strategies.intra_window import (
    EarlyScalpStrategy,
    LateSnipeStrategy,
    MomentumBreakStrategy,
)

logger = logging.getLogger(__name__)

MIN_EDGE_FLOOR = 0.045  # mutated strategies must keep an edge floor >= 4.5%

# name -> (factory, {param: (min, max)}) — the mutation sandbox bounds.
STRATEGY_SPECS: dict[str, dict[str, Any]] = {
    "EARLY_SCALP": {
        "factory": EarlyScalpStrategy,
        "params": {
            "min_time_remaining": (300.0, 500.0),
            "max_time_remaining": (780.0, 860.0),
            "min_price": (0.30, 0.40),
            "max_price": (0.50, 0.60),
            "min_edge": (0.045, 0.06),
        },
    },
    "MOMENTUM_BREAK": {
        "factory": MomentumBreakStrategy,
        "params": {
            "min_time_remaining": (120.0, 240.0),
            "max_time_remaining": (480.0, 600.0),
            "min_lead": (2.0, 8.0),
            "min_edge": (0.045, 0.07),
        },
    },
    "LATE_SNIPE": {
        "factory": LateSnipeStrategy,
        "params": {
            "min_time_remaining": (40.0, 70.0),
            "max_time_remaining": (150.0, 200.0),
            "min_prob": (0.70, 0.80),
            "min_edge": (0.045, 0.08),
        },
    },
}

# Robust conservative trend-following defaults (fallback when mutation fails).
FALLBACK_CONFIG: dict[str, dict[str, float]] = {
    "EARLY_SCALP": {
        "min_time_remaining": 360.0, "max_time_remaining": 840.0,
        "min_price": 0.32, "max_price": 0.54, "min_edge": 0.045,
    },
    "MOMENTUM_BREAK": {
        "min_time_remaining": 180.0, "max_time_remaining": 540.0,
        "min_lead": 5.0, "min_edge": 0.045,
    },
    "LATE_SNIPE": {
        "min_time_remaining": 50.0, "max_time_remaining": 180.0,
        "min_prob": 0.72, "min_edge": 0.05,
    },
}

SYSTEM_PROMPT = (
    "You are a quant strategy mutator. Given a failed strategy's parameters and the "
    "spec bounds, return ONLY a JSON object with new parameter values that produce an "
    "orthogonal or inverse hypothesis (e.g. a mean-reversion strategy that failed in a "
    "trend should shift toward momentum; tighten volatility filters; widen the edge "
    "floor). Every value must be a number inside the given [min, max] range. No prose, "
    "no markdown, no code fences - just the JSON object."
)


class StrategyMutator:
    """Synthesizes + validates mutated strategy variants (Ollama + deterministic fallback)."""

    def __init__(
        self,
        *,
        ollama_url: str = "http://localhost:11434",
        model: str = "qwen2.5-coder:7b-instruct-q4_K_M",
        timeout: float = 45.0,
    ) -> None:
        self.ollama_url = ollama_url.rstrip("/")
        self.model = model
        self.timeout = timeout

    @staticmethod
    def extract_params(instance: Any, name: str) -> dict[str, float]:
        """Read the known tunable params off a live strategy instance."""
        spec = STRATEGY_SPECS.get(name)
        if spec is None:
            return {}
        return {k: float(getattr(instance, k)) for k in spec["params"] if hasattr(instance, k)}

    @staticmethod
    def build_instance(name: str, params: dict[str, float]) -> Any:
        spec = STRATEGY_SPECS.get(name)
        if spec is None:
            raise ValueError(f"unknown strategy {name}")
        return spec["factory"](**{k: params[k] for k in spec["params"] if k in params})

    def validate(self, name: str, params: dict[str, float]) -> tuple[bool, str]:
        """Static sandbox: bounds + min-edge floor (>= 4.5%)."""
        spec = STRATEGY_SPECS.get(name)
        if spec is None:
            return False, f"unknown strategy {name}"
        for k, (lo, hi) in spec["params"].items():
            v = params.get(k)
            if v is None:
                return False, f"missing param {k}"
            if not isinstance(v, (int, float)) or isinstance(v, bool):
                return False, f"param {k} is not numeric"
            if not (lo <= float(v) <= hi):
                return False, f"param {k}={v} out of bounds [{lo}, {hi}]"
        if float(params.get("min_edge", 0.0)) < MIN_EDGE_FLOOR:
            return False, f"min_edge < {MIN_EDGE_FLOOR}"
        return True, "ok"

    async def mutate(
        self,
        post_mortem: dict[str, Any],
        name: str,
        *,
        tick_context: dict[str, Any] | None = None,
    ) -> tuple[dict[str, float], str]:
        """Generate + validate a mutated param set; returns (params, diagnosis)."""
        tick_context = tick_context or {}
        ollama_params = await self._ollama_mutate(post_mortem, name, tick_context)
        if ollama_params:
            ok, reason = self.validate(name, ollama_params)
            if ok:
                return ollama_params, "Ollama mutation"
            logger.warning(
                "Ollama mutation for %s failed validation (%s); using fallback", name, reason
            )
        fallback = self._deterministic_mutate(post_mortem, name)
        ok, _ = self.validate(name, fallback)
        if not ok:
            fallback = dict(FALLBACK_CONFIG.get(name, {}))
        return fallback, "conservative fallback template"

    def _deterministic_mutate(self, post_mortem: dict[str, Any], name: str) -> dict[str, float]:
        """Conservative mutation: start from the fallback and nudge min_edge up."""
        params = dict(FALLBACK_CONFIG.get(name, {}))
        old_edge = float((post_mortem.get("params") or {}).get("min_edge", MIN_EDGE_FLOOR))
        spec = STRATEGY_SPECS.get(name, {})
        lo, hi = (spec.get("params") or {}).get("min_edge", (MIN_EDGE_FLOOR, 0.08))
        params["min_edge"] = max(lo, min(hi, old_edge + 0.005))
        return params

    async def _ollama_mutate(
        self,
        post_mortem: dict[str, Any],
        name: str,
        tick_context: dict[str, Any],
    ) -> dict[str, float] | None:
        """Ask the local Ollama model for a mutated param set (best-effort)."""
        spec = STRATEGY_SPECS.get(name)
        if spec is None:
            return None
        bounds = spec["params"]
        user = json.dumps({
            "strategy": name,
            "failed_params": post_mortem.get("params", {}),
            "trailing_win_rate": post_mortem.get("trailing_win_rate"),
            "diagnosis": post_mortem.get("diagnosis", ""),
            "bounds": {k: [lo, hi] for k, (lo, hi) in bounds.items()},
            "tick_context": tick_context,
        })
        payload = {
            "model": self.model,
            "messages": [
                {"role": "system", "content": SYSTEM_PROMPT},
                {"role": "user", "content": user},
            ],
            "stream": False,
            "keep_alive": -1,
            "options": {"temperature": 0.3, "num_ctx": 1024, "num_predict": 200},
        }
        import httpx

        try:
            async with httpx.AsyncClient(timeout=self.timeout) as client:
                resp = await client.post(f"{self.ollama_url}/api/chat", json=payload)
                resp.raise_for_status()
                text = (resp.json().get("message") or {}).get("content", "").strip()
        except Exception as exc:  # noqa: BLE001 - offline Ollama -> fallback
            logger.warning("Ollama mutation failed (%s); falling back", exc)
            return None
        params = _parse_json_params(text)
        if not params:
            return None
        out: dict[str, float] = {}
        for k, v in params.items():
            if k in bounds and isinstance(v, (int, float, str)):
                try:
                    out[k] = float(v)
                except (TypeError, ValueError):
                    continue
        return out or None


def _parse_json_params(text: str) -> dict[str, Any] | None:
    """Extract a JSON object from the model's raw output (tolerates code fences)."""
    t = text.strip()
    if t.startswith("```"):
        t = t.split("\n", 1)[-1]
        if t.rstrip().endswith("```"):
            t = t.rstrip()[:-3]
    try:
        data = json.loads(t)
    except json.JSONDecodeError:
        start = t.find("{")
        end = t.rfind("}")
        if start < 0 or end <= start:
            return None
        try:
            data = json.loads(t[start:end + 1])
        except json.JSONDecodeError:
            return None
    return data if isinstance(data, dict) else None

