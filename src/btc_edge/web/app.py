"""FastAPI web dashboard: live state, kill switch, AI assistant, and health check."""

from __future__ import annotations

import asyncio
import json
import logging
import math
import os
import time
from pathlib import Path
from typing import Any

from fastapi import Depends, FastAPI, Header, HTTPException, Request, WebSocket, WebSocketDisconnect
from fastapi.responses import FileResponse, HTMLResponse, JSONResponse
from fastapi.staticfiles import StaticFiles

from btc_edge.config import get_settings
from btc_edge.execution.alerts import TelegramAlerter, build_alerter
from btc_edge.execution.audit import AuditLog
from btc_edge.execution.killswitch import KillSwitch
from btc_edge.execution.ops_monitor import OpsMonitor, run_preflight
from btc_edge.ml.ai_assistant import AIAssistant, build_assistant
from btc_edge.ml.strategy_registry import Registry
from btc_edge.web import market_data

logger = logging.getLogger(__name__)

app = FastAPI(title="BTC-Edge Dashboard")


@app.middleware("http")
async def _no_cache_assets(request: Request, call_next):
    """Hard no-cache on EVERY response so mobile Safari/Chrome never serve a stale
    cached dashboard or /rocket iframe (standard meta tags are ignored on phones)."""
    response = await call_next(request)
    response.headers["Cache-Control"] = "no-store, no-cache, must-revalidate, proxy-revalidate, max-age=0"
    response.headers["Pragma"] = "no-cache"
    response.headers["Expires"] = "-1"
    response.headers["Surrogate-Control"] = "no-store"
    return response


TEMPLATE_DIR = Path(__file__).parent / "templates"
STATIC_DIR = Path(__file__).parent / "static"

# Mount static assets only if bundled; the dashboard must never crash on a
# missing favicon/banner (they're cosmetic — the API + health check are core).
if STATIC_DIR.is_dir():
    app.mount("/static", StaticFiles(directory=str(STATIC_DIR)), name="static")


def require_auth(x_api_key: str | None = Header(default=None)) -> None:
    """Require a shared API key on protected endpoints.

    Reads ``DASHBOARD_API_KEY`` from the process environment first (so it can be
    set at deploy time, e.g. Render env vars), then falls back to the value in
    ``.env`` via :class:`Settings`. When the key is unset (local development)
    auth is skipped; in production it MUST be set.
    """
    expected = os.getenv("DASHBOARD_API_KEY", "") or _settings.dashboard_api_key
    if expected and x_api_key != expected:
        raise HTTPException(status_code=401, detail="Unauthorized")


class EngineState:
    """In-memory live engine state shared with the dashboard."""

    def __init__(self) -> None:
        self.mode: str = "live"
        self.kill_switch: bool = False
        self.window_countdowns: dict[str, float] = {}
        self.brti_60s: float | None = None
        self.open_strike: float | None = None
        # Provenance for ``open_strike`` (window_id / anchor_ts / source /
        # resolution_mode) so any chart can prove which window's open it renders.
        self.open_strike_anchor: dict[str, Any] | None = None
        self.regime: str = "UNKNOWN"
        self.strategy_metrics: dict[str, dict[str, Any]] = {}
        self.equity_curve: list[tuple[float, float]] = []
        self.news_sentiment: float = 0.0
        self.risk: dict[str, float] = {}
        self.signals: list[str] = []
        self.news_headlines: list[dict[str, Any]] = []
        self.btc_price: float | None = None
        self.price_history: list[tuple[float, float]] = []
        self.polymarket_markets: dict[str, dict[str, Any]] = {}
        self.kalshi_market: dict[str, Any] = {}
        # Altcoin micro-engines (KXETH15M / KXSOL15M): parallel spot prices + markets.
        self.eth_price: float | None = None
        self.sol_price: float | None = None
        self.eth_price_history: list[tuple[float, float]] = []
        self.sol_price_history: list[tuple[float, float]] = []
        self.kalshi_eth_market: dict[str, Any] = {}
        self.kalshi_sol_market: dict[str, Any] = {}
        # Hourly crypto series (KXBTCD / KXETHD) discovered at the top of each hour.
        self.hourly_markets: dict[str, list[dict[str, Any]]] = {}
        # Active SOL/XRP DEX liquidity pairs (Phantom/Ripple), registered into the
        # central desk state so they are eligible for the lane-tagged formatter.
        self.dex_lanes: dict[str, dict[str, Any]] = {}
        # Lead-lag microstructure edge snapshot (SHADOW observation / ACTIVE signal).
        self.lead_lag_edge: dict[str, Any] = {}
        # Our model's own up-probability per venue (the "ahead" reading vs market).
        self.model_prob: dict[str, float] = {}
        # DeepSeek oracle's cached p_up (None until the first successful call).
        self.deepseek_prob: float | None = None
        self.deepseek_reason: str = ""
        # Reconciler's AI_LIVE / AI_SHADOW / HUMAN_MANUAL attribution scoreboards.
        self.attribution: dict[str, dict[str, float]] = {}
        # 20-agent swarm consensus per venue (quorum/dispersion/net-edge telemetry).
        self.swarm: dict[str, dict[str, Any]] = {}
        # Altcoin (KXETH15M / KXSOL15M) calibration + guard runtime state for the
        # Telegram /brain_stats diagnostic: the current log-odds shrinkage weight
        # and a rolling counter of blocked entries.
        self.altcoin_w_book: float = 0.0
        self.altcoin_blocked: dict[str, int] = {
            "blocked": 0,
            "late_longshot": 0,
            "overconfident": 0,
        }
        self.feed_updated_at: float = 0.0
        self.recent_trades: list[dict[str, Any]] = []
        self.trade_totals: dict[str, float] = {}
        self.venue_stats: dict[str, dict[str, Any]] = {}
        self.wallet_balances: dict[str, float | None] = {"kalshi": None, "polymarket": None}
        self.open_positions: list[dict[str, Any]] = []
        self.nightly_analysis: dict[str, Any] = {}
        self.gusto_mode: bool = False
        self.gusto_armed_at: float = 0.0
        self.whale_mode: bool = False
        self.kings_picks: dict[str, Any] = {}
        self.bot_bets: list[dict[str, Any]] = []
        self.kalshi_auth_status: str = "unknown"
        self.bot_status: dict[str, str] = {}
        self.last_settled_bet: dict[str, Any] | None = None
        # Monotonic counter bumped on every profitable sell/exit. The dashboard
        # watches this to play the "yeaaa" celebration sound on a win.
        self.sell_win_seq: int = 0
        # Maker-entry + realized reward:risk telemetry (surfaced on the dashboard).
        self.entry_modes: dict[str, int] = {
            "maker_filled": 0, "maker_ttl_canceled": 0, "maker_spot_aborted": 0
        }
        # True while the active 15m round is being skipped (suppress routine pings).
        self.round_skipped: bool = False
        self.realized_rr: dict[str, float | None] = {"avg_win": 0.0, "avg_loss": 0.0, "rr_ratio": None}
        self.spot_prices: dict[str, float | None] = {"kalshi": None, "polymarket": None}
        self.spot_ts: dict[str, float] = {"kalshi": 0.0, "polymarket": 0.0}
        # Local Ollama 7B execution gate status (blinking panel indicator).
        self.ollama_status: dict[str, Any] = {
            "state": "loading",  # loading | ready | offline | disabled
            "model": "",
            "last_verdict": "",
            "last_latency_ms": 0.0,
            "num_verdicts": 0,
            "num_vetoes": 0,
            "num_timeouts": 0,
            # OpenRouter-primary routing (execution gate): which engine answered
            # and whether the remote primary is currently live for the gate.
            "last_provider": "",
            "primary_enabled": False,
            "primary_model": "",
        }
        self.updated_at: float = time.time()

    def snapshot(self) -> dict[str, Any]:
        self.updated_at = time.time()
        return {
            "mode": self.mode,
            "kill_switch": self.kill_switch,
            "window_countdowns": self.window_countdowns,
            "brti_60s": self.brti_60s,
            "open_strike": self.open_strike,
            "regime": self.regime,
            "strategy_metrics": self.strategy_metrics,
            "equity_curve": self.equity_curve,
            "news_sentiment": self.news_sentiment,
            "risk": self.risk,
            "signals": self.signals,
            "news_headlines": self.news_headlines,
            "btc_price": self.btc_price,
            "price_history": self.price_history,
            "polymarket_markets": self.polymarket_markets,
            "kalshi_market": self.kalshi_market,
            "model_prob": self.model_prob,
            "recent_trades": self.recent_trades,
            "trade_totals": self.trade_totals,
            "venue_stats": self.venue_stats,
            "wallet_balances": self.wallet_balances,
            "open_positions": self.open_positions,
            "nightly_analysis": self.nightly_analysis,
            "gusto_mode": self.gusto_mode,
            "bot_bets": self.bot_bets,
            "kalshi_auth_status": self.kalshi_auth_status,
            "bot_status": self.bot_status,
            "last_settled_bet": self.last_settled_bet,
            "sell_win_seq": self.sell_win_seq,
            "entry_modes": self.entry_modes,
            "realized_rr": self.realized_rr,
            "feed_updated_at": self.feed_updated_at,
            "ollama_status": self.ollama_status,
            "updated_at": self.updated_at,
        }


engine_state = EngineState()

# Shared services (no network on import).
_settings = get_settings()
_audit = AuditLog()
_killswitch = KillSwitch(_settings.safety.kill_switch_file)
_alerter: TelegramAlerter = build_alerter(_settings)
_assistant: AIAssistant = build_assistant(_settings)
_registry: Registry = Registry()
_boot_ts = time.time()

# Command Deck watchdog: liveness + readiness + trade log. The read-only probes
# are registered by run_engine.py once the real clients are built.
_ops = OpsMonitor()
_ops_probes: dict[str, dict[str, Any]] = {}
_ops_preflight_cache: dict[str, Any] = {"at": 0.0, "val": None}


def set_ops_probes(probes: dict[str, dict[str, Any]]) -> None:
    """Register the per-venue readiness probes (called once from run_engine.py)."""
    global _ops_probes
    _ops_probes = probes or {}


def get_ops_monitor() -> OpsMonitor:
    return _ops


# Local Ollama gate reference (set by run_engine.py after the trader is built) so
# the dashboard's model picker can list + switch models on the LIVE gate instance.
_ollama_gate: Any = None


def set_ollama_gate(gate: Any) -> None:
    """Register the live Ollama gate (called once from run_engine.py)."""
    global _ollama_gate
    _ollama_gate = gate


# Live TradingLoop reference (set by run_engine.py) so the dashboard can switch the
# operator-pickable aggressiveness preset at runtime.
_trading_loop: Any = None
_kings_listener: Any = None


def set_trading_loop(loop: Any) -> None:
    global _trading_loop
    _trading_loop = loop


def set_kings_picks(listener: Any) -> None:
    global _kings_listener
    _kings_listener = listener


def get_aggressiveness() -> dict[str, Any]:
    """Current aggressiveness + available presets (booleans/names only, no secrets)."""
    from btc_edge.execution.risk_gate import DEFAULT_MIN_NET_EDGE, TRADING_PRESETS

    current = _settings.trading.aggressiveness
    presets = []
    for name, p in TRADING_PRESETS.items():
        presets.append({
            "name": name,
            "min_contract_price": p.get("min_contract_price", 0.0),
            # `min_net_edge` is only present on some presets; fall back to the
            # configured single edge floor when a preset omits it (safe .get).
            "min_net_edge": p.get("min_net_edge", DEFAULT_MIN_NET_EDGE),
        })
    return {"current": current, "presets": presets}

# ---- Champion/Challenger gate + operator readiness (booleans only, no secrets) ----
_OPERATORS = [
    {
        "id": "op1",
        "label": "Operator 1 (Self)",
        "kalshi": "OP1_KALSHI_KEY_ID",
        "poly": "OP1_POLY_WALLET",
        "armed": False,
    },
    {
        "id": "op2",
        "label": "Operator 2 (Partner)",
        "kalshi": "OP2_KALSHI_KEY_ID",
        "poly": "OP2_POLY_WALLET",
        "armed": False,
    },
]


def _operators_view(live: dict[str, Any] | None = None) -> list[dict[str, Any]]:
    """Operator readiness as booleans only — never expose key material."""
    live = live or {}
    signal = "UP" if (live.get("championProbUp") or 0.5) >= 0.5 else "DOWN"
    out: list[dict[str, Any]] = []
    for o in _OPERATORS:
        out.append(
            {
                "id": o["id"],
                "label": o["label"],
                "armed": o["armed"],
                "kalshiReady": bool(os.getenv(o["kalshi"])),
                "polymarketReady": bool(os.getenv(o["poly"])),
                "signal": signal,
            }
        )
    return out


def _gate_to_chart(result: dict[str, Any] | None) -> dict[str, Any] | None:
    """Translate the Python GateResult into the rocket chart's gate shape."""
    if not result:
        return None
    checks = result.get("checks") or {}
    regimes = result.get("regime_win_rates") or {}
    active = [r for r in regimes if isinstance(regimes.get(r), (int, float))]
    min_regime = min(active, key=lambda r: regimes[r]) if active else None
    min_rate = regimes[min_regime] if min_regime is not None else None
    passed = bool(result.get("passed", False))
    ev_bps = round((result.get("challenger_net_ev", 0.0) - result.get("champion_net_ev", 0.0)) * 10000)
    gate_name = {
        "brier": "brier",
        "net_ev": "ev",
        "regime_floor": "regime",
        "jitter": "jitter",
        "sample_floor": "sample",
    }
    failed = [name for key, name in gate_name.items() if not checks.get(key, True)]
    return {
        "verdict": "PROMOTED" if passed else "REJECTED",
        "failed": failed,
        "gates": {
            "brier": {
                "pass": checks.get("brier", False),
                "challenger": result.get("challenger_brier", 0.0),
                "champion": result.get("champion_brier", 0.0),
            },
            "ev": {"pass": checks.get("net_ev", False), "edgeBps": ev_bps},
            "regime": {"pass": checks.get("regime_floor", False), "min": min_rate, "minRegime": min_regime},
            "jitter": {"pass": checks.get("jitter", False), "retention": result.get("jitter_retention", 0.0)},
        },
    }


def _apply_kill(armed: bool, source: str) -> None:
    # Dedup: only alert/audit on an actual state CHANGE so repeated halt/resume
    # clicks don't spam Telegram with identical "ENGAGED" messages.
    changed = bool(engine_state.kill_switch) != bool(armed)
    engine_state.kill_switch = armed
    if armed:
        _killswitch.arm()
        if changed:
            _audit.record("kill_switch", armed=True, source=source)
            _alerter.send_sync("🛑 Trading paused (safety switch). Resume whenever you're ready.")
    else:
        _killswitch.reset()
        if changed:
            _audit.record("kill_switch", armed=False, source=source)


@app.get("/api/status", dependencies=[Depends(require_auth)])
def status() -> JSONResponse:
    hourly_status = None
    if _trading_loop is not None and getattr(_trading_loop, "hourly_lane", None) is not None:
        hourly_status = _trading_loop.hourly_lane.status()
    wallet_budget = None
    if _trading_loop is not None and getattr(_trading_loop, "wallet_scaler", None) is not None:
        wallet_budget = _trading_loop.wallet_scaler.banner()
    # Whale Shark lane status (isolated, experimental). Fail-safe: a load error
    # never breaks /api/status, it just reports the lane as unavailable.
    whale_shark_status: dict[str, Any]
    try:
        from btc_edge.lanes.whale_shark import load_config
        from btc_edge.lanes.whale_shark.alerts import api_status_block

        whale_shark_status = api_status_block(load_config())
    except Exception as exc:  # noqa: BLE001 - status must never raise
        whale_shark_status = {"lane": "whale_shark", "available": False, "error": str(exc)}
    return JSONResponse(
        {
            "mode": engine_state.mode,
            "kill_switch": engine_state.kill_switch,
            "regime": engine_state.regime,
            "live_allowed": _settings.live_trading_allowed(),
            "trade_only_keys": _settings.safety.trade_only_keys,
            "ollama_status": engine_state.ollama_status,
            "llm_status": _llm_status_snapshot(),
            "hourly": hourly_status,
            "wallet_budget": wallet_budget,
            "whale_shark": whale_shark_status,
        }
    )


def _llm_status_snapshot() -> dict[str, Any]:
    """Secret-free OpenRouter/Ollama routing snapshot (never raises)."""
    try:
        from btc_edge.ml.llm_provider import llm_status

        return llm_status()
    except Exception as exc:  # noqa: BLE001 - status must never break the endpoint
        return {"error": str(exc)[:120]}


@app.get("/api/kings_picks/status", dependencies=[Depends(require_auth)])
def kings_picks_status() -> JSONResponse:
    if _kings_listener is None:
        return JSONResponse({
            "status": "not_started", "has_token": False, "channel_id": 0,
            "mode": "STANDBY - SHADOW LOGGING", "calls_logged": 0,
        })
    return JSONResponse(_kings_listener.status_report())


@app.get("/api/kings_picks/config", dependencies=[Depends(require_auth)])
def kings_picks_config() -> JSONResponse:
    if _kings_listener is None:
        return JSONResponse({
            "has_token": False, "channel_id": 0, "per_trade_usd": 2.0,
            "active": False, "baseline_min_pct": 0.10,
            "baseline_max_pct": 0.20, "kings_alloc_pct": 0.60,
        })
    cfg = _kings_listener.config
    return JSONResponse({
        "has_token": bool(cfg.discord_token),
        "channel_id": cfg.channel_id,
        "per_trade_usd": cfg.per_trade_usd,
        "active": cfg.active,
        "baseline_min_pct": cfg.baseline_min_pct,
        "baseline_max_pct": cfg.baseline_max_pct,
        "kings_alloc_pct": cfg.kings_alloc_pct,
    })


@app.get("/api/kings_picks/grader", dependencies=[Depends(require_auth)])
def kings_picks_grader() -> JSONResponse:
    if _kings_listener is None:
        return JSONResponse({
            "total_calls": 0, "wins": 0, "losses": 0, "win_rate": None,
            "realized_pnl_usd": 0.0, "open_trades": 0,
        })
    return JSONResponse(_kings_listener.grader.stats())


async def _switch_model(gate: Any, model: str) -> None:
    """Background model switch: unload the old model, load + warm the new one."""
    old = getattr(gate, "model", "")
    gate.set_model(model)
    engine_state.ollama_status["model"] = model
    engine_state.ollama_status["state"] = "loading"
    # Reset the dashboard counters immediately (fresh model = fresh stats).
    engine_state.ollama_status["last_verdict"] = ""
    engine_state.ollama_status["num_verdicts"] = 0
    engine_state.ollama_status["num_vetoes"] = 0
    engine_state.ollama_status["num_timeouts"] = 0
    if old and old != model:
        await gate.unload(old)
    ok = await gate.warmup()
    engine_state.ollama_status["state"] = "ready" if ok else "offline"


@app.get("/api/ollama/models", dependencies=[Depends(require_auth)])
async def ollama_models() -> JSONResponse:
    """List installed Ollama models + the currently selected one."""
    models: list[dict[str, Any]] = []
    if _ollama_gate is not None:
        models = await _ollama_gate.list_models()
    return JSONResponse({
        "current": engine_state.ollama_status.get("model", ""),
        "models": models,
    })


@app.post("/api/ollama/switch", dependencies=[Depends(require_auth)])
async def ollama_switch(request: Request) -> JSONResponse:
    """Switch the live gate to a different installed model (re-warms in background)."""
    if _ollama_gate is None:
        return JSONResponse({"error": "Ollama gate not configured"}, status_code=400)
    try:
        payload = await request.json()
    except Exception:  # noqa: BLE001
        payload = {}
    model = str(payload.get("model") or "").strip()
    if not model:
        return JSONResponse({"error": "model is required"}, status_code=400)
    asyncio.create_task(_switch_model(_ollama_gate, model))
    return JSONResponse({"ok": True, "model": model, "status": "switching"})


#: Process start (≈ engine boot): the tunnel gets this long to come up at boot.
_HEALTH_BOOT_TS = __import__("time").time()
#: Boot / reconnect grace before a down tunnel degrades /api/health.
TUNNEL_DEGRADED_GRACE_S = 60.0


def overall_health_status(
    tunnel: dict | None, *, now: float, boot_ts: float,
    grace_s: float = TUNNEL_DEGRADED_GRACE_S,
) -> tuple[str, list[str]]:
    """``("ok", [])`` or ``("degraded", reasons)`` for /api/health.

    A configured tunnel that is DOWN beyond the grace window — measured from its
    own ``down_for_s`` after a drop, or from process boot when it never came up —
    degrades the status instead of hiding behind ``"ok"``. A tunnel that is not
    configured (``up is None``) never degrades.
    """
    if not isinstance(tunnel, dict) or tunnel.get("up") is not False:
        return "ok", []
    try:
        down_for = float(tunnel.get("down_for_s") or 0.0)
    except (TypeError, ValueError):
        down_for = 0.0
    if down_for <= 0.0:
        down_for = max(0.0, float(now) - float(boot_ts))  # never up since boot
    if down_for > grace_s:
        return "degraded", [f"tunnel_down_{int(down_for)}s"]
    return "ok", []


@app.post("/api/portal/webhook")
async def portal_webhook(request: Request) -> JSONResponse:
    """Paid-member lifecycle events from the checkout portal (Cloudflare Worker).

    Authenticated ONLY by ``X-BlackPearl-Signature`` = ``v1=<hex HMAC-SHA256>``
    over ``f"{X-BlackPearl-Timestamp}.{raw_body}"`` with
    ``BLACKPEARL_PORTAL_WEBHOOK_SECRET``; the timestamp must be within 300s. An
    unset secret fails CLOSED (503). Replays return the original outcome. Error
    bodies are generic: no hint about which check failed.
    """
    from btc_edge.accounts import provisioning

    raw = await request.body()
    try:
        provisioning.verify_webhook(
            raw,
            request.headers.get(provisioning.TIMESTAMP_HEADER),
            request.headers.get(provisioning.SIGNATURE_HEADER),
        )
        try:
            payload = json.loads(raw.decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError):
            raise provisioning.WebhookRejected(400, "bad_json") from None
        result = provisioning.process_event(payload, secret=provisioning.webhook_secret())
    except provisioning.WebhookRejected as exc:
        generic = {401: "unauthorized", 503: "unavailable"}.get(exc.status_code, "rejected")
        return JSONResponse({"error": generic}, status_code=exc.status_code)
    except Exception:  # noqa: BLE001 - never leak internals to the caller
        logger.exception("portal webhook failed")
        return JSONResponse({"error": "internal"}, status_code=500)
    if result.status != "duplicate" and result.admin_alert:
        try:
            from btc_edge.kings_picks.personal_dm_console import admin_chat_id, send_message

            await send_message(admin_chat_id(), result.admin_alert)
        except Exception as exc:  # noqa: BLE001 - the alert is best-effort
            logger.warning("portal admin alert failed: %s", exc)
    return JSONResponse(result.response(), status_code=200)


@app.get("/api/health")
def health() -> JSONResponse:
    """Liveness/readiness probe + reverse-SSH tunnel state (public, minimal)."""
    from btc_edge.execution.tunnel_supervisor import get_tunnel_supervisor

    sup = get_tunnel_supervisor()
    tunnel = sup.snapshot() if sup is not None else {"up": None, "enabled": False}
    try:
        from btc_edge.squid import get_squid_db_status

        kraken_db = get_squid_db_status()
    except Exception:  # noqa: BLE001 - Kraken is an optional add-on
        kraken_db = "disabled"
    try:
        from btc_edge.discord_mirror import mirror_telemetry

        discord = mirror_telemetry()
    except Exception:  # noqa: BLE001 - Discord mirroring is an optional add-on
        discord = {"running": False, "configured": False}
    # ``kraken_db`` is the user-facing key; ``squid_db`` is retained for
    # backward-compatibility with any existing dashboard consumers. ``discord`` is
    # additive: breaker state, 429/fallback counters and DLQ backlog for the cockpit.
    import time as _time

    status, reasons = overall_health_status(
        tunnel, now=_time.time(), boot_ts=_HEALTH_BOOT_TS
    )
    return JSONResponse({
        "status": status,
        "degraded_reasons": reasons,
        "tunnel": tunnel,
        "kraken_db": kraken_db,
        "squid_db": kraken_db,
        "discord": discord,
    })


@app.get("/api/nightly-analysis", dependencies=[Depends(require_auth)])
def nightly_analysis() -> JSONResponse:
    """Latest late-night analyzer report (calibration + grid search + candidate)."""
    return JSONResponse(engine_state.nightly_analysis or {})


@app.post("/api/gusto-mode", dependencies=[Depends(require_auth)])
async def gusto_mode(request: Request) -> JSONResponse:
    """Arm/disarm aggressive Polymarket "gusto" recovery mode."""
    try:
        payload = await request.json()
    except Exception:  # noqa: BLE001
        payload = {}
    enabled = bool(payload.get("enabled", False))

    if enabled:
        import hmac

        keyword = str(payload.get("keyword") or "")
        expected = os.getenv("GUSTO_MODE_KEYWORD", "") or _settings.gusto_mode_keyword
        if not expected or not hmac.compare_digest(keyword, expected):
            raise HTTPException(status_code=403, detail="Incorrect or missing gusto keyword")
        engine_state.gusto_mode = True
        engine_state.gusto_armed_at = time.time()
    else:
        engine_state.gusto_mode = False
        engine_state.gusto_armed_at = 0.0

    return JSONResponse({"gusto_mode": engine_state.gusto_mode})


@app.post("/api/whale-mode", dependencies=[Depends(require_auth)])
async def whale_mode(request: Request) -> JSONResponse:
    """Toggle whale mode: /whalemode on /whalemode off.

    When whale_mode == ON: ONLY KingsPicks signals execute live trades.
    Base BTC/ETH/SOL models run in shadow mode (learning only).
    When whale_mode == OFF: Both KingsPicks and base models execute live.
    """
    try:
        payload = await request.json()
    except Exception:  # noqa: BLE001
        payload = {}

    enabled = bool(payload.get("enabled", False))
    engine_state.whale_mode = enabled

    # Update KingsPicks config
    try:
        from btc_edge.kings_picks.state import get_kings_config
        cfg = get_kings_config()
        cfg.set("whale_mode", enabled)
    except Exception:
        pass

    return JSONResponse({"whale_mode": engine_state.whale_mode})


@app.get("/api/admin/kraken-mode", dependencies=[Depends(require_auth)])
async def get_kraken_mode() -> JSONResponse:
    """Return the persisted Admin Kraken Mode flag + env-override status."""
    from btc_edge.squid.kraken_mode import env_override_active, is_kraken_mode_enabled

    return JSONResponse({
        "kraken_mode_enabled": is_kraken_mode_enabled(),
        "env_override": env_override_active(),
    })


@app.post("/api/admin/kraken-mode", dependencies=[Depends(require_auth)])
async def set_kraken_mode(request: Request) -> JSONResponse:
    """Toggle Admin Kraken Mode ON/OFF (persisted, atomic).

    When OFF, SquidListener stops broadcasting to chat channels and stops
    dispatching copy-trades to paid wallets + Trial Kraken users.
    """
    from btc_edge.squid.kraken_mode import set_kraken_mode

    try:
        payload = await request.json()
    except Exception:  # noqa: BLE001
        payload = {}
    enabled = bool(payload.get("enabled", True))
    set_kraken_mode(enabled)
    return JSONResponse({"kraken_mode_enabled": enabled})


@app.get("/api/admin/rough-seas", dependencies=[Depends(require_auth)])
async def get_rough_seas() -> JSONResponse:
    """Return the Rough-Seas (``ROUGH_SEAS``) volatility state + trigger summary."""
    from btc_edge.squid.rough_seas import get_rough_seas_state

    return JSONResponse(get_rough_seas_state())


@app.post("/api/admin/rough-seas", dependencies=[Depends(require_auth)])
async def set_rough_seas(request: Request) -> JSONResponse:
    """Toggle Rough-Seas (``ROUGH_SEAS``) mode ON/OFF via the admin override.

    ON forces the flag active (the paid-member pirate pause-warning fires,
    deduped per episode); OFF forces it inactive. ``enabled: null`` clears the
    override back to the autonomous detector. Distinct from the Kraken Mode
    kill-switch (``/api/admin/kraken-mode``), which only gates broadcast/order
    dispatch.
    """
    from btc_edge.squid.rough_seas import get_rough_seas_state, set_rough_seas_mode

    try:
        payload = await request.json()
    except Exception:  # noqa: BLE001
        payload = {}
    enabled = payload.get("enabled")
    enabled = None if enabled is None else bool(enabled)
    set_rough_seas_mode(enabled)
    return JSONResponse(get_rough_seas_state())


@app.get("/api/brain", dependencies=[Depends(require_auth)])
def brain_analysis() -> JSONResponse:
    """Brain analysis report for /brain Telegram command."""
    try:
        from btc_edge.db.brain import BrainStore
        from scripts.analyze_brain import analyze_brain

        brain = BrainStore()
        data = analyze_brain(brain)
        return JSONResponse(data)
    except Exception as e:
        return JSONResponse({"error": str(e)}, status_code=500)


@app.get("/api/metrics", dependencies=[Depends(require_auth)])
def metrics() -> JSONResponse:
    return JSONResponse(
        {
            "window_countdowns": engine_state.window_countdowns,
            "brti_60s": engine_state.brti_60s,
            "open_strike": engine_state.open_strike,
            "strategy_metrics": engine_state.strategy_metrics,
            "equity_curve": engine_state.equity_curve,
            "btc_price": engine_state.btc_price,
            "price_history": engine_state.price_history,
            "polymarket_markets": engine_state.polymarket_markets,
            "kalshi_market": engine_state.kalshi_market,
            "recent_trades": engine_state.recent_trades,
            "trade_totals": engine_state.trade_totals,
            "venue_stats": engine_state.venue_stats,
            "wallet_balances": engine_state.wallet_balances,
            "open_positions": engine_state.open_positions,
            "risk": engine_state.risk,
            "feed_updated_at": engine_state.feed_updated_at,
            "sell_win_seq": engine_state.sell_win_seq,
        }
    )


@app.get("/api/candles", dependencies=[Depends(require_auth)])
async def candles(granularity: int = 60, limit: int = 120) -> JSONResponse:
    """Real 1m BTC-USD OHLCV candles + EMAs + realized vol + forecast fan.

    The forecast fan projects from the last close to the next 15-minute Kalshi
    window boundary, with 1σ/2σ bands derived from realized volatility and the
    calibrated ``modelProbUp`` (drift tilt) — no fabricated numbers.
    """
    data = await market_data.get_candles(granularity, limit)
    candles = data["candles"]
    rv = data["realized_vol_60m"]
    last = candles[-1]["c"] if candles else None

    now = time.time()
    window_end = (int(now) // 900 + 1) * 900
    horizon = max(60.0, window_end - now)
    model_prob = engine_state.model_prob.get("kalshi")

    fan = None
    if last is not None and rv is not None:
        sigma_t = rv * math.sqrt(horizon / 31536000.0)
        drift = 0.0
        if model_prob is not None:
            drift = (model_prob - 0.5) * 2.0 * sigma_t
        mid = last * (1.0 + drift)
        band = last * sigma_t
        fan = {
            "anchor_time": int(now),
            "anchor_price": last,
            "horizon_seconds": int(horizon),
            "mid": round(mid, 2),
            "upper_1s": round(mid + band, 2),
            "lower_1s": round(mid - band, 2),
            "upper_2s": round(mid + 2 * band, 2),
            "lower_2s": round(mid - 2 * band, 2),
            "model_prob_up": model_prob,
        }

    return JSONResponse({
        "granularity": granularity,
        "candles": candles,
        "ema9": data["ema9"],
        "ema21": data["ema21"],
        "realized_vol_60m": rv,
        "forecast_fan": fan,
    })


@app.get("/api/market-summary", dependencies=[Depends(require_auth)])
async def market_summary() -> JSONResponse:
    """24h stats (Coinbase → Kraken fallback) + Crypto Fear & Greed sentiment."""
    stats = await market_data.get_24h_stats()
    fng = await market_data.get_fear_greed()

    last = stats.get("last")
    open_ = stats.get("open")
    change_pct = None
    if last is not None and open_:
        change_pct = (last - open_) / open_ * 100.0

    vol_btc = stats.get("volume")
    vol_usd = (vol_btc * last) if (vol_btc is not None and last is not None) else None

    return JSONResponse({
        "spot": last,
        "high_24h": stats.get("high"),
        "low_24h": stats.get("low"),
        "volume_24h_btc": vol_btc,
        "volume_24h_usd": vol_usd,
        "change_24h_pct": change_pct,
        "sentiment_value": fng.get("value"),
        "sentiment_label": fng.get("label"),
    })


@app.get("/api/overview", dependencies=[Depends(require_auth)])
def overview() -> JSONResponse:
    """Single plain-English snapshot for a layperson."""
    sentiment = engine_state.news_sentiment
    tone = "bullish" if sentiment > 0.15 else ("bearish" if sentiment < -0.15 else "neutral")
    risk = engine_state.risk
    at_risk = risk.get("at_risk_usd", 0.0)
    totals = engine_state.trade_totals
    return JSONResponse(
        {
            "mode": engine_state.mode,
            "kill_switch": engine_state.kill_switch,
            "regime": engine_state.regime,
            "news_tone": tone,
            "news_sentiment": sentiment,
            "at_risk_usd": at_risk,
            "signals": engine_state.signals,
            "total_trades": totals.get("total_trades", 0),
            "total_notional_usd": totals.get("total_notional_usd", 0.0),
            "total_pnl_usd": totals.get("total_pnl_usd", 0.0),
            "total_fees_usd": totals.get("total_fees_usd", 0.0),
            "advice": _advice_text(sentiment, engine_state.regime, engine_state.kill_switch),
        }
    )


def _advice_text(sentiment: float, regime: str, killed: bool) -> str:
    if killed:
        return "Trading is halted. Press RESUME only if you intend to restart."
    if regime == "AMPLIFYING":
        return "High volatility: the bot is reducing size. Consider waiting to add money."
    if sentiment > 0.15:
        return "Signals lean bullish: the bot may add. Only risk money you can afford to lose."
    if sentiment < -0.15:
        return "Signals lean bearish: the bot is cautious. Consider pulling risk off."
    return "No strong signal. The bot is waiting for a setup."


@app.get("/api/signals", dependencies=[Depends(require_auth)])
def signals() -> JSONResponse:
    return JSONResponse({"signals": engine_state.signals})


@app.get("/api/news", dependencies=[Depends(require_auth)])
def news() -> JSONResponse:
    return JSONResponse(
        {
            "sentiment": engine_state.news_sentiment,
            "headlines": engine_state.news_headlines,
        }
    )


def _telemetry_signal(engine_state: EngineState, venue: str, spot: Any) -> dict[str, Any]:
    """Derive the signal-strength / key-level fields the dashboard cards consume.

    The 20-agent swarm exposes ``consensus_prob`` / ``quorum`` / ``dispersion_iqr``
    but not the flat ``confidence`` / ``verdict`` / ``support`` / ``resistance``
    fields ``normalizeTelemetry`` maps. This bridges that gap so the SIGNAL
    STRENGTH gauge, KEY LEVELS, PREDICTION RANGE and MARKET INSIGHTS cards render
    real numbers instead of ``—``.
    """
    import math

    swarm = engine_state.swarm.get(venue) or {}
    model_prob = engine_state.model_prob.get(venue)
    consensus = swarm.get("consensus_prob")
    quorum = int(swarm.get("quorum", 0) or 0)
    quorum_total = int(swarm.get("quorum_total", 20) or 20)

    p_up = consensus if consensus is not None else model_prob
    direction = 1 if (p_up or 0.5) >= 0.5 else -1

    history = engine_state.price_history or []
    closes = [float(p) for _, p in history[-60:]]
    support = resistance = momentum = volatility = None
    if len(closes) >= 2:
        support = min(closes)
        resistance = max(closes)
        momentum = (closes[-1] / closes[0] - 1.0) * 100.0
        rets = [math.log(closes[i] / closes[i - 1]) for i in range(1, len(closes))]
        if len(rets) >= 2:
            mean = sum(rets) / len(rets)
            var = sum((r - mean) ** 2 for r in rets) / (len(rets) - 1)
            volatility = math.sqrt(var * 525600.0)

    # --- Signal strength: a BOUNDED blend of independent evidence --------------
    # ``quorum`` is the count of agents AGREEING with the consensus side, so
    # ``quorum/total`` is 1.0 whenever the swarm is unanimous — an *agreement*
    # fraction, NOT a calibrated confidence. Using it directly pegged the gauge at
    # 100% and contradicted the model/trend readouts. We instead blend the model
    # conviction (distance from a coin flip) with momentum + sentiment agreement,
    # use agreement only as a reliability WEIGHT, penalise high volatility, and
    # explicitly report NO EDGE / WEAK when the evidence is thin.
    sentiment = (p_up * 100.0) if p_up is not None else 50.0
    confidence: int | None = None
    verdict = "NO EDGE"
    basis = "no model probability"
    if p_up is not None:
        conviction = abs(p_up - 0.5) * 200.0                          # 0-100
        agreement = (quorum / quorum_total) if quorum_total > 0 else 0.5
        mom_ok = 1.0 if (momentum is not None and (momentum > 0) == (direction > 0)) else 0.0
        sent_ok = 1.0 if ((sentiment >= 50) == (direction > 0)) else 0.0
        evidence = 0.55 * conviction + 0.25 * (mom_ok * 100.0) + 0.20 * (sent_ok * 100.0)
        score = evidence * (0.65 + 0.35 * agreement)
        if volatility is not None and volatility > 1.2:
            score *= 0.85
        confidence = int(round(max(0.0, min(100.0, score))))
        if conviction < 8.0:
            verdict, basis = "NO EDGE", "near coin-flip"
        elif confidence < 20:
            verdict, basis = "WEAK", "thin evidence"
        else:
            verdict = "UP" if direction > 0 else "DOWN"
            basis = "model + swarm + momentum"

    return {
        "verdict": verdict,
        "confidence": confidence,
        "confidenceBasis": basis,
        "sentiment": round(sentiment, 1),
        "trend": ("UP" if direction > 0 else "DOWN") if p_up is not None else None,
        "momentum": round(momentum, 4) if momentum is not None else None,
        "volatility": round(volatility, 4) if volatility is not None else None,
        "support": round(support, 2) if support is not None else None,
        "resistance": round(resistance, 2) if resistance is not None else None,
        "target": engine_state.open_strike,
        "entry": spot,
        "predictionHigh": round(resistance, 2) if resistance is not None else None,
        "predictionLow": round(support, 2) if support is not None else None,
        "liquidity": "20-agent swarm",
    }


@app.get("/api/btc-15m/telemetry", dependencies=[Depends(require_auth)])
def btc_15m_telemetry(venue: str = "kalshi") -> JSONResponse:
    """Per-venue 15m window state for the rocket widgets + dashboard.

    Returns a ``venues`` map (``kalshi`` + ``polymarket``) so each graph instance
    reads only its own venue's feed + bets, plus ``buildVersion`` for
    cache-busting. Reads in-memory state only — never makes an outbound network
    call — so it returns in well under 5ms.
    """
    from btc_edge.connectors.kalshi_client import _parse_ts
    from btc_edge.version import BUILD_TIMESTAMP, BUILD_VERSION

    telemetry = _registry.telemetry()
    now = time.time()
    start = int(now) // 900 * 900
    spot = engine_state.btc_price

    def _venue_state(v: str) -> dict[str, Any]:
        strike = engine_state.open_strike
        close_ts: float | None = None
        if v == "polymarket":
            pm = engine_state.polymarket_markets.get("15m", {})
            strike = pm.get("open_price") or engine_state.open_strike
            end = pm.get("end_date")
            close_ts = _parse_ts(end) if end else None
        else:
            close_ts = engine_state.kalshi_market.get("close_time")
        # Use the venue's ACTUAL market close time (Kalshi KXBTC15M / Polymarket
        # cpc-btc-updown-15m) so the rocket countdown matches each site exactly,
        # falling back to the UTC-aligned boundary only if the feed is stale.
        window_end = close_ts if close_ts else (start + 900)
        window_start = window_end - 900
        vs = engine_state.venue_stats.get(v, {}) or {}
        bets = [b for b in engine_state.bot_bets if b.get("venue") == v]
        wins = int(vs.get("wins", 0) or 0)
        losses = int(vs.get("losses", 0) or 0)
        net = float(vs.get("pnl_usd", 0.0) or 0.0)
        # The venue's OWN live spot feed (Kalshi synthetic BRTI / Polymarket
        # Chainlink), falling back to the shared Coinbase spot until connected.
        price = engine_state.spot_prices.get(v) or spot
        return {
            "price": price,
            "strike": strike,
            "ts": now,
            "windowStart": window_start,
            "windowEnd": window_end,
            "modelProbUp": engine_state.model_prob.get(v),
            "sigma": 1.45,
            "bets": bets,
            "stats": {
                "balanceUsd": engine_state.wallet_balances.get(v),
                "wins": wins,
                "losses": losses,
                "netPnlUsd": net,
                "equityUsd": vs.get("equity_usd"),
                "balanceSource": vs.get("balance_source", "api"),
            },
            "armed": not engine_state.kill_switch,
            "botStatus": engine_state.bot_status.get(v) or (
                "ARMED · Scanning 15m Edge" if not engine_state.kill_switch else "HALTED"
            ),
            # 20-agent swarm consensus signal (quorum / dispersion / net edge).
            "swarm": engine_state.swarm.get(v),
            "lastSettledBet": engine_state.last_settled_bet
            if (engine_state.last_settled_bet or {}).get("venue") == v
            else None,
        }

    kalshi = _venue_state("kalshi")
    polymarket = _venue_state("polymarket")
    # Ghost comparison line: expose the other venue's price so each graph can
    # render the ~1s lead/lag between feeds.
    kalshi["otherVenuePrice"] = polymarket["price"]
    polymarket["otherVenuePrice"] = kalshi["price"]

    # Live lead/lag: Kalshi's synthetic BRTI leads Polymarket's Chainlink by ~1s,
    # and the dollar spread is the live difference between the two spot feeds.
    price_spread = round((kalshi["price"] or 0.0) - (polymarket["price"] or 0.0), 2)
    lag_ms = int(
        (engine_state.spot_ts.get("kalshi", 0.0) - engine_state.spot_ts.get("polymarket", 0.0)) * 1000
    ) or 1000

    return JSONResponse(
        {
            "buildVersion": BUILD_VERSION,
            "buildTimestamp": BUILD_TIMESTAMP,
            "windowStart": start,
            "windowLength": 900,
            "serverTime": now,
            # Rocket chart account-telemetry strip toggle (Bal:/W/L:/Net:). Hidden
            # by default so the panel never renders wallet balance / win-rate /
            # simulated net PnL. Set SHOW_ROCKET_ACCOUNT_TELEMETRY=true to show.
            "showAccountTelemetry": os.getenv(
                "SHOW_ROCKET_ACCOUNT_TELEMETRY", "false"
            ).strip().lower() in ("1", "true", "yes", "on"),
            # Rolling per-venue tick backfill so a chart opened mid-round is full.
            # (Shared Coinbase history is a close proxy for both venues' spot.)
            "priceHistory": [
                {"t": float(ts), "p": float(p)}
                for ts, p in engine_state.price_history[-900:]
            ],
            "venues": {"kalshi": kalshi, "polymarket": polymarket},
            "kalshiAuthStatus": engine_state.kalshi_auth_status,
            "sellWinSeq": engine_state.sell_win_seq,
            "priceSpread": price_spread,
            "lagMs": lag_ms,
            # Flat aliases kept for the existing dashboard + any older widgets.
            "window_start_sec": start,
            "window_end_sec": start + 900,
            "strike_price": kalshi["strike"] if venue == "kalshi" else polymarket["strike"],
            "current_price": spot,
            "model_prob_up": engine_state.model_prob.get(venue),
            # Signal-strength / key-level / prediction fields the dashboard cards
            # consume (confidence %, verdict, support/resistance, momentum, vol).
            **_telemetry_signal(engine_state, venue, spot),
            "champion_version_id": telemetry["champion_version_id"],
            "oos_window_count": telemetry["oos_window_count"],
            "last_result": telemetry["last_result"],
            "gate": _gate_to_chart(_registry.last_result or telemetry.get("last_result")),
            "operators": _operators_view({"championProbUp": engine_state.model_prob.get(venue)}),
        }
    )


@app.post("/api/btc-15m/operators/{op_id}/arm", dependencies=[Depends(require_auth)])
async def btc_15m_operator_arm(op_id: str, request: Request) -> JSONResponse:
    """Arm/disarm an operator (booleans only — never returns keys)."""
    op = next((o for o in _OPERATORS if o["id"] == op_id), None)
    if op is None:
        return JSONResponse({"error": "unknown operator"}, status_code=404)
    try:
        payload = await request.json()
    except Exception:  # noqa: BLE001 - empty body is fine
        payload = {}
    op["armed"] = bool(payload.get("armed", False))
    return JSONResponse({"id": op_id, "armed": op["armed"]})


def _ops_write_allowed(x_ops_key: str | None) -> bool:
    """Writes (heartbeat/trade) need ``x-ops-key`` when OPS_KEY is set; else localhost."""
    ops_key = os.getenv("OPS_KEY", "")
    if ops_key:
        return bool(x_ops_key) and x_ops_key == ops_key
    return True  # single-process local dashboard: internal beats call ops directly


@app.get("/api/btc-15m/bets")
def btc_15m_bets() -> JSONResponse:
    """Per-venue bot bets for the rocket widgets (empty when no engine is running)."""
    bets = {"kalshi": [], "polymarket": []}
    for b in engine_state.bot_bets:
        venue = b.get("venue") or "kalshi"
        bets.setdefault(venue, []).append(b)
    return JSONResponse(bets)


@app.get("/api/btc-15m/ops")
async def btc_15m_ops() -> JSONResponse:
    """Command Deck snapshot: component tiles + venue readiness + trade log.

    Public (no auth): exposes only booleans and masked/rounded values, never secrets.
    """
    if _ops_preflight_cache["val"] is None or time.time() - _ops_preflight_cache["at"] > 10.0:
        kalshi = await run_preflight(_ops, "kalshi", _ops_probes.get("kalshi", {}))
        polymarket = await run_preflight(_ops, "polymarket", _ops_probes.get("polymarket", {}))
        _ops_preflight_cache["at"] = time.time()
        _ops_preflight_cache["val"] = {"kalshi": kalshi, "polymarket": polymarket}
    snap = _ops.snapshot()
    snap["readiness"] = _ops_preflight_cache["val"]
    # Trading telemetry for the Command Deck: maker-entry outcomes, realized
    # reward:risk, and whether the active 15m round is being skipped. Public-safe
    # (counters + ratios only, never secrets).
    rr = engine_state.realized_rr or {}
    snap["trading"] = {
        "entry_modes": engine_state.entry_modes or {},
        "rr_ratio": rr.get("rr_ratio"),
        "avg_win": rr.get("avg_win"),
        "avg_loss": rr.get("avg_loss"),
        "round_skipped": bool(engine_state.round_skipped),
    }
    return JSONResponse(snap)


@app.post("/api/btc-15m/ops/heartbeat")
async def btc_15m_ops_heartbeat(
    request: Request, x_ops_key: str | None = Header(default=None)
) -> JSONResponse:
    if not _ops_write_allowed(x_ops_key):
        return JSONResponse({"error": "bad x-ops-key"}, status_code=401)
    body = await request.json()
    name = str(body.get("name") or "")
    if not name:
        return JSONResponse({"error": "name required"}, status_code=400)
    _ops.beat(
        name,
        {"status": body.get("status"), "detail": body.get("detail"), "progress": body.get("progress")},
    )
    return JSONResponse({"ok": True})


@app.post("/api/btc-15m/ops/trade")
async def btc_15m_ops_trade(
    request: Request, x_ops_key: str | None = Header(default=None)
) -> JSONResponse:
    if not _ops_write_allowed(x_ops_key):
        return JSONResponse({"error": "bad x-ops-key"}, status_code=401)
    body = await request.json()
    try:
        rec = _ops.record_trade(body)
        return JSONResponse(rec)
    except (TypeError, ValueError) as exc:
        return JSONResponse({"error": str(exc)}, status_code=400)


@app.post("/api/btc-15m/ops/trade/{trade_id}/grade")
async def btc_15m_ops_grade(
    trade_id: str, request: Request, x_ops_key: str | None = Header(default=None)
) -> JSONResponse:
    if not _ops_write_allowed(x_ops_key):
        return JSONResponse({"error": "bad x-ops-key"}, status_code=401)
    body = await request.json()
    rec = _ops.grade_trade(trade_id, body)
    if rec is None:
        return JSONResponse({"error": "unknown trade id"}, status_code=404)
    return JSONResponse(rec)


@app.get("/api/trading-mode", dependencies=[Depends(require_auth)])
def trading_mode_get() -> JSONResponse:
    """Current aggressiveness preset + the available options."""
    return JSONResponse(get_aggressiveness())


@app.post("/api/trading-mode", dependencies=[Depends(require_auth)])
async def trading_mode_set(request: Request) -> JSONResponse:
    """Switch the aggressiveness preset live (conservative/moderate/aggressive)."""
    try:
        payload = await request.json()
    except Exception:  # noqa: BLE001
        payload = {}
    name = str(payload.get("preset") or "").strip().lower()
    if _trading_loop is None:
        return JSONResponse({"error": "trading loop not ready"}, status_code=503)
    active = _trading_loop.set_aggressiveness(name)
    return JSONResponse(get_aggressiveness() | {"active": active})


@app.get("/api/shark/personalities", dependencies=[Depends(require_auth)])
def shark_personalities() -> JSONResponse:
    """The four 🦈 Shark personality cards + live activity scorecard.

    Each card carries the persona's key parameters (edge floor, longshot floor,
    fractional-Kelly, per-trade bankroll cap, position slots, cooldown) plus the
    number of armed member accounts currently using it. The scorecard is the
    running activity ledger from the live trading loop (windows / identified /
    qualified / rejected / wagers / failures).
    """
    from btc_edge.kings_picks.shark_personalities import PERSONALITIES, personality_card
    from btc_edge.kings_picks.wallet_store import get_wallet_config_store

    store = get_wallet_config_store()
    try:
        configs = store.list_all()
    except Exception:  # noqa: BLE001 - a DB blip must never break the dashboard
        configs = []
    cards = []
    for key in PERSONALITIES:
        card = personality_card(key)
        card["active_members"] = sum(
            1
            for cfg in configs
            if bool(getattr(cfg, "shark_bot_enabled", False))
            and (getattr(cfg, "shark_personality", None) or key) == key
        )
        cards.append(card)

    scorecard = {}
    loop = _trading_loop
    if loop is not None and hasattr(loop, "scorecard"):
        scorecard = loop.scorecard.to_dict()

    return JSONResponse({"personalities": cards, "scorecard": scorecard})


@app.get("/rocket", response_class=HTMLResponse)
def rocket() -> HTMLResponse:
    path = TEMPLATE_DIR / "rocketChart.html"
    if not path.exists():
        return HTMLResponse("<html><body><h1>Rocket Chart</h1><p>Template missing.</p></body></html>")
    return HTMLResponse(
        path.read_text(encoding="utf-8"),
        headers={
            "Cache-Control": "no-cache, no-store, must-revalidate",
            "Pragma": "no-cache",
            "Expires": "0",
        },
    )


@app.get("/boat", response_class=HTMLResponse)
def boat() -> HTMLResponse:
    """Pirate-ship live price graph (embeds as an iframe on the dashboard)."""
    path = TEMPLATE_DIR / "boat.html"
    if not path.exists():
        return HTMLResponse("<html><body><h1>Ship</h1><p>Template missing.</p></body></html>")
    return HTMLResponse(
        path.read_text(encoding="utf-8"),
        headers={
            "Cache-Control": "no-cache, no-store, must-revalidate",
            "Pragma": "no-cache",
            "Expires": "0",
        },
    )
@app.get("/wrath-of-the-kraken", response_class=HTMLResponse)
def wrath_of_the_kraken() -> HTMLResponse:
    """Wrath of the Kraken — read-only cinematic BTC 15m battle panel (full view).

    The panel reads GET /api/dead-reckoning/* (the Dead Reckoning Terminal spine)
    and never places, amends or cancels orders. It is a static asset with no
    backend import, so it can never take the dashboard down.
    """
    path = STATIC_DIR / "wrath-of-the-kraken" / "index.html"
    if not path.exists():
        return HTMLResponse("<html><body><h1>Wrath of the Kraken</h1><p>Panel missing.</p></body></html>")
    return HTMLResponse(
        path.read_text(encoding="utf-8"),
        headers={
            "Cache-Control": "no-cache, no-store, must-revalidate",
            "Pragma": "no-cache",
            "Expires": "0",
        },
    )


@app.get("/wrath-of-the-kraken/panel", response_class=HTMLResponse)
def wrath_of_the_kraken_panel() -> HTMLResponse:
    """Wrath of the Kraken — compact embeddable panel (scene + chart only)."""
    path = STATIC_DIR / "wrath-of-the-kraken" / "panel.html"
    if not path.exists():
        return HTMLResponse("<html><body><h1>Wrath of the Kraken</h1><p>Panel missing.</p></body></html>")
    return HTMLResponse(
        path.read_text(encoding="utf-8"),
        headers={
            "Cache-Control": "no-cache, no-store, must-revalidate",
            "Pragma": "no-cache",
            "Expires": "0",
        },
    )




@app.get("/ops", response_class=HTMLResponse)
def ops_page() -> HTMLResponse:
    """Command Deck widget page (watchdog + readiness + shadow trade log)."""
    path = TEMPLATE_DIR / "opsWidget.html"
    if not path.exists():
        return HTMLResponse("<html><body><h1>Command Deck</h1><p>Template missing.</p></body></html>")
    return HTMLResponse(
        path.read_text(encoding="utf-8"),
        headers={
            "Cache-Control": "no-cache, no-store, must-revalidate",
            "Pragma": "no-cache",
            "Expires": "0",
        },
    )


@app.get("/naval", response_class=HTMLResponse)
def naval_radar() -> HTMLResponse:
    """Black Pearl vs Royal Navy tactical radar (standalone full-screen view)."""
    path = STATIC_DIR / "naval_battle_radar.html"
    if not path.exists():
        return HTMLResponse("<html><body><h1>Naval Radar</h1><p>Asset missing.</p></body></html>")
    return HTMLResponse(
        path.read_text(encoding="utf-8"),
        headers={
            "Cache-Control": "no-cache, no-store, must-revalidate",
            "Pragma": "no-cache",
            "Expires": "0",
        },
    )


@app.post("/api/assistant", dependencies=[Depends(require_auth)])
async def assistant() -> JSONResponse:
    reply = await _assistant.explain(engine_state.snapshot())
    return JSONResponse({"text": reply.text, "backend": reply.backend})


@app.post("/api/start", dependencies=[Depends(require_auth)])
def start() -> JSONResponse:
    _apply_kill(False, "dashboard")
    return JSONResponse({"kill_switch": False, "message": "Engine resumed"})


@app.post("/api/halt", dependencies=[Depends(require_auth)])
def halt() -> JSONResponse:
    _apply_kill(True, "dashboard")
    return JSONResponse({"kill_switch": True, "message": "Emergency kill switch engaged"})


@app.post("/api/kill-switch", dependencies=[Depends(require_auth)])
def kill_switch() -> JSONResponse:
    return halt()


@app.post("/api/kill-switch/reset", dependencies=[Depends(require_auth)])
def kill_switch_reset() -> JSONResponse:
    return start()


@app.get("/", response_class=HTMLResponse)
def index() -> HTMLResponse:
    path = TEMPLATE_DIR / "index.html"
    if not path.exists():
        return HTMLResponse("<html><body><h1>BTC-Edge</h1><p>Dashboard template missing.</p></body></html>")
    return HTMLResponse(
        path.read_text(encoding="utf-8"),
        headers={
            "Cache-Control": "no-cache, no-store, must-revalidate",
            "Pragma": "no-cache",
            "Expires": "0",
        },
    )


@app.get("/favicon.ico", include_in_schema=False)
def favicon() -> FileResponse:
    icon = STATIC_DIR / "favicon.ico"
    if not icon.exists():
        return FileResponse(icon, status_code=404)
    return FileResponse(icon)


@app.websocket("/ws/telemetry")
async def ws_telemetry(ws: WebSocket, key: str | None = None) -> None:
    """Compact 15m microstructure telemetry stream for the naval radar.

    Emits ``{type, strike, spot, yes, no}`` once per second from in-memory engine
    state (never makes an outbound call). Auth mirrors the other admin surfaces:
    when ``DASHBOARD_API_KEY`` is set, the ``?key=`` query must match it.
    """
    expected = os.getenv("DASHBOARD_API_KEY", "") or _settings.dashboard_api_key
    if expected and key != expected:
        await ws.close(code=1008)  # policy violation
        return
    await ws.accept()
    try:
        while True:
            prob_up = engine_state.model_prob.get("kalshi")
            payload: dict[str, Any] = {
                "type": "telemetry",
                "strike": engine_state.open_strike,
                "spot": engine_state.btc_price or engine_state.spot_prices.get("kalshi"),
            }
            if prob_up is not None:
                payload["yes"] = prob_up
                payload["no"] = max(0.0, min(1.0, 1.0 - prob_up))
            await ws.send_json(payload)
            await asyncio.sleep(1.0)
    except WebSocketDisconnect:
        return


@app.websocket("/ws/live")
async def ws_live(ws: WebSocket, x_api_key: str | None = Header(default=None)) -> None:
    expected = os.getenv("DASHBOARD_API_KEY", "") or _settings.dashboard_api_key
    if expected and x_api_key != expected:
        await ws.close(code=1008)  # policy violation
        return
    await ws.accept()
    try:
        while True:
            # Emit a rocket-chart tick frame ({"type":"tick","price":number}) alongside
            # the full dashboard snapshot.
            price = engine_state.btc_price
            if price is not None:
                await ws.send_json({"type": "tick", "price": price})
            await ws.send_json(engine_state.snapshot())
            await asyncio.sleep(1.0)
    except WebSocketDisconnect:
        return


def run(host: str = "0.0.0.0", port: int = 8000) -> None:
    import uvicorn

    uvicorn.run(app, host=host, port=port)


# --- Public Trial Kraken (isolated self-serve copy-trading lane) -------------
# Registered ONLY when the lane's master encryption key is configured, so a
# missing key can never break the paid dashboard. The isolated store/router are
# kept fully separate from paid wallet routing and permissions.
def _trial_kraken_enabled() -> bool:
    return bool(os.getenv("TRIAL_KRAKEN_MASTER_ENCRYPTION_KEY", "").strip())


if _trial_kraken_enabled():
    from btc_edge.trial_kraken.db import TrialKrakenStore
    from btc_edge.trial_kraken.routes import (
        create_trial_kraken_router,
        trial_kraken_web_ui,
    )

    _tk_store = TrialKrakenStore(os.getenv("TRIAL_KRAKEN_DB", "data/trial_kraken.db"))

    async def _tk_ensure_initialized() -> None:
        if _tk_store._conn is None:  # type: ignore[attr-defined]
            await _tk_store.init()

    app.include_router(create_trial_kraken_router(_tk_store))
    _tk_pages = trial_kraken_web_ui()
    app.add_api_route("/trial-kraken/register", lambda: _tk_pages["register"], methods=["GET"])
    app.add_api_route("/trial-kraken/login", lambda: _tk_pages["login"], methods=["GET"])
    app.add_api_route("/trial-kraken/dashboard", lambda: _tk_pages["dashboard"], methods=["GET"])

    @app.on_event("startup")
    async def _trial_kraken_startup() -> None:
        try:
            await _tk_ensure_initialized()
        except Exception as exc:  # noqa: BLE001 - trial lane must never break startup
            import logging
            logging.getLogger("trial_kraken").warning("trial kraken store init failed: %s", exc)



# --- THE BLACK PEARL — Dead Reckoning Terminal (read-only) --------------------
# Adds GET /terminal, GET /api/dead-reckoning/* and WS /ws/dead-reckoning. The
# module never places orders and starts its own read-only feeds lazily on first
# request. Wrapped so an import problem can never take down the dashboard.
try:
    from btc_edge.dead_reckoning.routes import create_dead_reckoning_router

    app.include_router(
        create_dead_reckoning_router(
            require_auth,
            lambda: os.getenv("DASHBOARD_API_KEY", "") or _settings.dashboard_api_key,
        )
    )

    @app.on_event("shutdown")
    async def _dead_reckoning_shutdown() -> None:
        from btc_edge.dead_reckoning.service import _SERVICE

        if _SERVICE is not None:
            await _SERVICE.stop()
except Exception as _dr_exc:  # noqa: BLE001 - optional surface
    import logging

    logging.getLogger("dead_reckoning").warning("Dead Reckoning Terminal disabled: %s", _dr_exc)
