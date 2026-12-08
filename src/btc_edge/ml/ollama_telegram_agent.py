"""Non-blocking DeepSeek-powered autonomous desk narrator + bidirectional Telegram agent.

A dedicated async "desk co-pilot" that narrates the 15-minute prediction-market
engine over Telegram using a local ``qwen2.5-coder:7b`` model. It is strictly
ADDITIVE to the existing deterministic alerts (it never blocks the OMS and never
removes the existing 🎯/✅/❌ fills & settlement pings).

Design guarantees:

* **Zero execution blocking** — every decision event is pushed via
  ``asyncio.Queue.put_nowait()`` into a bounded (maxsize=30) queue; the caller
  thread never touches Ollama or Telegram.
* **Strict dedup** — a ``(window_id, asset, event_type)`` tracker blocks repeat
  alerts for the same 15-minute round.
* **Anti-hallucination guardrail** — every outbound message = a deterministic
  Python-formatted header (asset, action, stake, price, edge %, regime) plus the
  Ollama tactical explanation (temperature=0.15, num_ctx=2048, num_predict=180).
* **Graceful fallback** — a timeout or connection error yields a clean deterministic
  telemetry summary instead of dropping the alert.
* **Bidirectional** — long-polls Telegram ``getUpdates`` restricted to the
  configured chat, so the operator can ask "why did we size up BTC?" and get a
  data-backed reply.
* **Personal-only routing** — the desk narrator NEVER posts to the whale section
  (the ``btc15`` group). Every narration event (TRADE_ENTRY, ROUND_PASS,
  ROUND_OUTCOME, REGIME_SHIFT) goes to the admin DM. The genuine THE BLACK PEARL whale
  cards are sent by the deterministic alerts path (``alerts.py`` /
  ``kings_picks``), which carry the real Kalshi market link — the Ollama
  commentary is personal operator chatter and would spam the group.

Uses ``httpx`` (the codebase's HTTP client) rather than ``aiohttp``, which is not
a project dependency.
"""

from __future__ import annotations

import asyncio
import json
import logging
import os
import time
from collections import deque
from typing import Any

import httpx

from btc_edge.execution.gating import asset_tag, ollama_label
from btc_edge.kings_picks import rbac as _rbac
from btc_edge.lanes.lane import LaneTag
from btc_edge.lanes.lane_registry import (
    build_order_callback,
    lane_tag_for,
    parse_order_callback,
    sizing_bounds,
    spec_for,
)
from btc_edge.telegram_routing import (
    TelegramRoutingStore,
    admin_user_id,
    extract_migrate_chat_id,
    group_chat_id,
)

logger = logging.getLogger(__name__)

# --- Tunables -------------------------------------------------------------
DEFAULT_OLLAMA_URL = "http://localhost:11434"
DEFAULT_MODEL = "qwen2.5-coder:7b"
# The local qwen2.5-coder:7b q4 model takes ~10-30s to generate a ~30-token
# commentary on this shared hardware (and a context-size change forces a ~25s full
# model reload). The timeout must therefore comfortably exceed the generation time —
# this still never blocks the OMS because it runs in the background worker, not the
# tick loop. On a timeout the deterministic header + fallback text is still sent.
OLLAMA_TIMEOUT_SECONDS = 45.0
TELEGRAM_MIN_GAP_SECONDS = 1.1
QUEUE_MAXSIZE = 30
HISTORY_MAXLEN = 25
MAX_SEEN_EVENTS = 4000

# Commands that mutate state or expose secrets -> admin-only (RBAC gate).
SENSITIVE_COMMANDS = {
    "/mode",
    "/floor",
    "/kings_on",
    "/kings_off",
    "/kings_set_channel",
    "/kings_set_token",
    "/kings_alloc",
    "/kings_simulate_call",
    "/kings_sound",
    "/kings_backfill",
    "/kings_exp_mode",
    "/brain_stats",
    "/force_digest",
    "/ledger_digest",
    "/set_bankroll_band",
    # Forensic audit of the whale provider's published call tape. Admin-only:
    # the report names regime economics and guard-rejection reasons, which must
    # never reach the partner or the whale group.
    "/angel_audit",
}

# Wallet personalization commands (whale scope): per-account locked-bankroll
# settings + the dual-account live scorecard. Admin may target either wallet;
# the partner is scoped to PARTNER by ``btc_edge.kings_picks.rbac``. These are
# dispatched before the Standard-System scaler guard so they work even when the
# wallet scaler is offline.
WALLET_COMMANDS = frozenset({
    "/wallet",
    "/wallet_help",
    "/wallet_admin",
    "/wallet_partner",
    "/wallet_reset",
    "/wallet_lock",
    "/wallet_std",
    "/wallet_exp",
    "/wallet_unit",
    "/scorecard",
    "/scores",
    "/dunecalls",
})

SYSTEM_PROMPT = (
    "You are a ruthless, street-smart desk narrator for a 15m crypto prediction-market "
    "trading bot talking to the operators on Telegram. You MUST start EVERY reply with the "
    "exact ``emit_prefix`` code from the JSON payload followed by a pipe (e.g. \"[WIN]|\"). "
    "After the pipe, talk heavy street slang (1 short sentence, max 20 words) breaking down "
    "the tape, the sizing call, or why the round hit/missed. Zero fluff, no markdown tables, "
    "no emojis. Use ONLY the exact numbers present in the JSON payload; never invent figures.\n\n"
    "Rules:\n"
    "1. emit_prefix \"[ENTRY]\" -> explain the edge and why we sized the bag up/down.\n"
    "2. emit_prefix \"[WIN]\" -> celebrate the bag we just secured (raw, not corny).\n"
    "3. emit_prefix \"[LOSS]\" -> keep it real about the L, what the tape did to us.\n"
    "4. emit_prefix \"[SKIP]\" -> explain why we passed and kept the bread tucked.\n\n"
    "Examples:\n"
    "[WIN]|Bag secured, we ate that round clean no crumbs!\n"
    "[LOSS]|Floor caved in, we took an L on that one—bread took a hit.\n"
    "[SKIP]|Tape lookin fugazi, kept the bread in the pocket on that chop.\n"
    "[ENTRY]|Bulls running the block, we loadin the Yes bag on this edge."
)

# Whale-channel assistant. The protected group (-1004487238478) may ONLY discuss
# official THE BLACK PEARL whale calls, live settlement scorecards and wallet
# personalization. This prompt hard-scopes the group assistant so it never
# leaks Standard-System diagnostics (sniper lanes, engine internals, kill
# switches) or any outside topic into the whale section.
WHALE_GROUP_SYSTEM_PROMPT = (
    "You are the THE BLACK PEARL whale-channel assistant. You ONLY discuss official "
    "whale calls, live settlement scorecards and per-account wallet "
    "personalization (locked reserve, Normal/Bomb/Experimental allocations, base "
    "unit, auto-trading on/off). Answer in at most 3 short sentences using ONLY "
    "the exact numbers in the JSON payload; never invent figures. Start EVERY "
    "reply with the literal words 'Whale personalization' followed by a newline. "
    "NEVER mention 15m/1h sniper lanes, engine diagnostics, model probabilities, "
    "regime, net_edge, kill switches, the wallet scaler or any Standard-System "
    "internals. If asked about anything outside whale calls/scorecards/wallets, "
    "reply exactly: 'Whale personalization\\nThis channel is for THE BLACK PEARL whale "
    "calls and wallet personalization only.'"
)


def _asset_key(asset: str) -> str:
    """Normalize an asset token to BTC/ETH/SOL/PM for dedup keys."""
    a = str(asset).strip().upper()
    if a in ("BTC", "ETH", "SOL", "PM"):
        return a
    return "BTC"


def _lane_tag(event: dict[str, Any]) -> str:
    """Resolve an event to its full lane tag so hourly/DEX signals never collapse
    into the 15-minute BTC key.

    Priority: explicit ``lane``/``tag`` field > ``timeframe`` (``1h``/``dex``)
    mapping > BTC defaults to ``[BTC-15M]``; the 15m altcoin micro-engines
    (ETH/SOL/PM) keep their short token so existing behavior is preserved.
    """
    lane = event.get("lane") or event.get("tag")
    if lane:
        return str(lane)
    asset = str(event.get("asset", "BTC")).strip().upper()
    timeframe = str(event.get("timeframe", "")).strip().lower()
    if timeframe == "1h":
        return lane_tag_for(asset, "1h")
    if timeframe == "dex":
        return lane_tag_for(asset, "dex")
    if asset == "BTC":
        return LaneTag.BTC_15M
    return _asset_key(asset)


class AutonomousDeskAgent:
    """Async desk narrator + Telegram agent (non-blocking, dedup'd, fallback-safe)."""

    def __init__(
        self,
        *,
        settings: Any = None,
        state: Any = None,
        snapshot_fn: Any = None,
        ollama_url: str | None = None,
        ollama_model: str | None = None,
        telegram_bot_token: str | None = None,
        telegram_chat_id: str | None = None,
        ollama_timeout: float = OLLAMA_TIMEOUT_SECONDS,
        queue_maxsize: int = QUEUE_MAXSIZE,
        wallet_scaler: Any = None,
        kings_listener: Any = None,
    ) -> None:
        self.state = state
        self.snapshot_fn = snapshot_fn
        self.wallet_scaler = wallet_scaler
        self.kings_listener = kings_listener

        # Ollama endpoint / model (env -> settings.ollama -> default).
        oll = getattr(settings, "ollama", None) if settings is not None else None
        if ollama_url is None:
            ollama_url = os.getenv("OLLAMA_URL") or ""
        if not ollama_url and oll is not None:
            ep = str(getattr(oll, "endpoint", "") or "")
            ollama_url = ep.rsplit("/api/chat", 1)[0] or DEFAULT_OLLAMA_URL
        if not ollama_url:
            ollama_url = DEFAULT_OLLAMA_URL
        self.base_url = ollama_url.rstrip("/")
        self.chat_url = f"{self.base_url}/api/chat"

        if ollama_model is None:
            ollama_model = (
                os.getenv("OLLAMA_MODEL")
                or (str(getattr(oll, "model", "") or "") if oll else "")
                or DEFAULT_MODEL
            )
        self.model = ollama_model
        self.ollama_timeout = ollama_timeout

        # Commentator generation params. ``num_ctx`` is deliberately aligned to the
        # Y/N/H execution gate (512) so Ollama does NOT reload the ~4.7GB model every
        # time the two clients swap (a context-size mismatch forces a ~25s reload that
        # would blow past the timeout). ``num_predict=128`` fits inside 512 with the
        # event JSON while still allowing 2-3 punchy sentences.
        self.temperature = 0.35
        self.num_ctx = 512
        self.num_predict = 128
        self.keep_alive: Any = -1

        # Telegram.
        self.bot_token = (
            telegram_bot_token if telegram_bot_token is not None else os.getenv("TELEGRAM_BOT_TOKEN", "")
        )
        self.chat_id = (
            telegram_chat_id
            if telegram_chat_id is not None
            else os.getenv("TELEGRAM_CHAT_ID", "") or str(group_chat_id())
        )
        # Authorized operator id (RBAC gate + DM routing for sensitive output).
        self.admin_user_id = os.getenv("TELEGRAM_ADMIN_ID", "") or str(admin_user_id())
        # Persist supergroup migrations (group upgrade -> -100... id) across restarts.
        self._routing_store = TelegramRoutingStore()

        # Non-blocking event queue + rolling context + dedup cache.
        self._queue: asyncio.Queue[dict[str, Any]] = asyncio.Queue(maxsize=queue_maxsize)
        self._history: deque[dict[str, Any]] = deque(maxlen=HISTORY_MAXLEN)
        self._seen: set[tuple[str, str, str]] = set()
        self._last_send_ts = 0.0
        self._update_offset = 0

        self._tasks: list[asyncio.Task[Any]] = []
        self._started = False
        #: Live Telegram -> Discord mirror (durable dead-letter on failure).
        self._mirror: Any = None

        self.stats: dict[str, Any] = {
            "events_emitted": 0,
            "events_deduped": 0,
            "events_dropped": 0,
            "commentary_ok": 0,
            "commentary_fallback": 0,
            "telegram_sent": 0,
            "telegram_errors": 0,
            "user_queries": 0,
        }

    # -- lifecycle -----------------------------------------------------------

    @property
    def _telegram_enabled(self) -> bool:
        return bool(self.bot_token) and bool(self.chat_id)

    async def start(self) -> None:
        """Spawn the Telegram queue worker.

        The Telegram long-poll lane is owned by the ``ComponentSupervisor`` in
        ``run_engine.py`` (``run_telegram_poller``), which cancels and respawns a
        wedged poller on a 45s heartbeat budget. ``start()`` therefore only
        spawns the worker; the backlog drain + long-poll live in
        ``run_telegram_poller`` so the supervisor can re-enter them cleanly.
        """
        if self._started:
            return
        self._started = True
        self._tasks.append(asyncio.create_task(self._worker(), name="desk-agent-worker"))
        await self._start_discord_mirror()

    async def _start_discord_mirror(self) -> None:
        """Start the non-blocking Telegram->Discord mirror (durable DLQ on failure)."""
        try:
            from btc_edge.discord_mirror import DiscordMirror, set_live_mirror

            if self._mirror is None:
                self._mirror = DiscordMirror()
            set_live_mirror(self._mirror)
            await self._mirror.start()
            logger.info(
                "desk agent: Telegram->Discord mirror started (configured=%s)",
                self._mirror.configured,
            )
        except Exception as exc:  # noqa: BLE001 - mirroring is best-effort, never fatal
            logger.warning("desk agent: Discord mirror start failed: %s", exc)

    def _mirror_telegram(self, msg: dict[str, Any], text: str) -> None:
        """Feed an accepted Telegram message to the Discord mirror (never blocks).

        Delivery is by chat-id routing (``TG_MIRROR_*_CHAT_ID``): an unmapped chat is
        skipped, and a failed post is persisted to ``data/discord_deadletter.db`` so a
        temporary Discord outage never drops a live call.
        """
        try:
            if self._mirror is None:
                return
            chat_id = str((msg.get("chat") or {}).get("id") or "")
            msg_id = int(msg.get("message_id") or 0)
            if not chat_id or not msg_id:
                return
            self._mirror.enqueue(chat_id, msg_id, text)
        except Exception as exc:  # noqa: BLE001 - a mirror hiccup must not stall the poller
            logger.debug("desk agent: discord mirror enqueue failed: %s", exc)

    async def run_telegram_poller(self) -> None:
        """Long-poll Telegram forever; the ComponentSupervisor owns this lane.

        Drains the backlog FIRST so a respawn never replays a burst of queued
        commands (a multi-day outage can leave dozens of ``/buy``, ``/wallet`` or
        ``/sync`` commands waiting), then long-polls until cancelled. Every
        iteration beats ``telegram-poller`` so a wedged socket is visible to the
        supervisor within 45s.
        """
        if not self._telegram_enabled:
            return
        await self._drain_stale_updates()
        await asyncio.gather(
            self._pulse_loop("telegram-poller"),
            self._poll_telegram_commands(),
        )

    async def _pulse_loop(self, name: str) -> None:
        """Command Deck heartbeat for a supervised lane (never raises).

        ``ComponentSupervisor`` declares the lane DEAD when its heartbeat goes
        stale for 45s. ``getUpdates`` long-polls for up to 20s per iteration, so
        a beat-per-iteration leaves a ~25s gap — longer than the 15s ``staleSec``
        threshold — and would flap STALE on every single cycle. A dedicated 10s
        pulse keeps the lane genuinely live while the long-poll is blocked,
        exactly as ``discord_bridge._pulse_loop`` does for the bridge lane.
        """
        while True:
            self._beat(name, {"detail": "polling"})
            await asyncio.sleep(10.0)

    def _beat(self, name: str, info: dict[str, Any] | None = None) -> None:
        """Command Deck heartbeat for a supervised lane (never raises)."""
        try:
            from btc_edge.web.app import get_ops_monitor

            get_ops_monitor().beat(name, info)
        except Exception:  # noqa: BLE001 - a heartbeat must never break the agent
            pass

    async def stop(self) -> None:
        for t in self._tasks:
            t.cancel()
        if self._tasks:
            await asyncio.gather(*self._tasks, return_exceptions=True)
        self._tasks.clear()
        self._started = False

    def status(self) -> dict[str, Any]:
        return {
            **self.stats,
            "model": self.model,
            "base_url": self.base_url,
            "telegram_enabled": self._telegram_enabled,
            "queue_size": self._queue.qsize(),
            "started": self._started,
        }

    # -- non-blocking event ingestion -----------------------------------------

    def emit_decision_event(self, event: dict[str, Any]) -> bool:
        """Synchronously enqueue a telemetry event (never blocks on Ollama/Telegram).

        Returns True if the event was queued, False if it was dedup'd or dropped.
        """
        asset = _lane_tag(event)
        window_id = str(event.get("window_id", ""))
        event_type = str(event.get("event_type", "?"))
        key = (window_id, asset, event_type)

        if key in self._seen:
            self.stats["events_deduped"] += 1
            return False
        self._seen.add(key)
        if len(self._seen) > MAX_SEEN_EVENTS:
            # Drop the oldest half to bound memory over a long session.
            self._seen = set(list(self._seen)[MAX_SEEN_EVENTS // 2:])

        try:
            self._queue.put_nowait(event)
            self.stats["events_emitted"] += 1
            return True
        except asyncio.QueueFull:
            # Prefer dropping the oldest (lowest-priority) ROUND_PASS to make room.
            if self._drop_oldest_pass():
                try:
                    self._queue.put_nowait(event)
                    self.stats["events_emitted"] += 1
                    return True
                except asyncio.QueueFull:
                    pass
            self.stats["events_dropped"] += 1
            logger.warning("desk agent queue full; dropped %s event", event_type)
            return False

    def _drop_oldest_pass(self) -> bool:
        """Remove the oldest ROUND_PASS from the queue (lowest priority)."""
        dq = getattr(self._queue, "_queue", None)
        if dq is None:
            return False
        for ev in dq:
            if ev.get("event_type") == "ROUND_PASS":
                try:
                    dq.remove(ev)
                except ValueError:
                    return False
                return True
        return False

    # -- worker ---------------------------------------------------------------

    async def _worker(self) -> None:
        """Drain the queue: header + Ollama commentary -> Telegram dispatch."""
        while True:
            event: dict[str, Any] | None = None
            try:
                event = await self._queue.get()
                await self._process_event(event)
            except asyncio.CancelledError:
                raise
            except Exception as exc:  # noqa: BLE001 - worker must never die
                logger.warning("desk agent worker error: %s", exc)
            finally:
                if event is not None:
                    self._queue.task_done()

    async def _process_event(self, event: dict[str, Any]) -> None:
        # --- TELEGRAM SPAM PURGE (telemetry stays in the local log) -----------
        # The production feed is reserved for real money events. Scanner chatter,
        # PASS/SKIP narration and zero-PnL shadow settlements must NEVER reach
        # Telegram — they bury the actual Whale Calls. Each suppressed event is
        # written to the local Python log only, so nothing is lost operationally.
        if self._is_telegram_noise(event):
            logger.info(
                "desk narrator suppressed (%s): %s",
                event.get("event_type"),
                self._deterministic_header(event),
            )
            self._history.append(
                {**event, "message": "", "suppressed": True, "ts": time.time()}
            )
            return
        header = self._deterministic_header(event)
        commentary = await self._generate_commentary(event)
        message = ollama_label(f"{header}\n{commentary}").strip()
        self._history.append({**event, "message": message, "ts": time.time()})
        reply_markup = self._build_reply_markup(event)
        await self._dispatch_telegram(message, reply_markup=reply_markup, event=event)

    @staticmethod
    def _is_telegram_noise(event: dict[str, Any]) -> bool:
        """True when an event is pure telemetry and must not hit Telegram.

        Suppressed by default: ``ROUND_PASS`` (the ``[SKIP]`` narration),
        ``REGIME_SHIFT``, ``WINDOW_START``, ``SCANNER_UPDATE``, ``ENTRY_PAUSE``,
        ``ROUND_SKIPPED``, ``WINDOW_SETTLED`` and any ``ROUND_OUTCOME`` whose real
        window PnL is exactly 0.00 (a shadow settlement where no real money was
        wagered). Genuine ``TRADE_ENTRY`` and non-zero ``ROUND_OUTCOME`` (WIN/LOSS)
        still narrate — those are the events the operator actually needs.

        ``TELEGRAM_VERBOSE_BROADCAST=1`` restores the diagnostic chatter types for
        troubleshooting without re-enabling the zero-PnL shadow noise.
        """
        from btc_edge.execution.broadcast_policy import verbose_broadcast_enabled

        et = str(event.get("event_type") or "")
        if et == "ROUND_OUTCOME":
            try:
                pnl = float(event.get("net_pnl_usd", 0.0) or 0.0)
            except (TypeError, ValueError):
                pnl = 0.0
            return abs(pnl) < 0.005
        if verbose_broadcast_enabled():
            return False
        return et in {
            "ROUND_PASS",
            "REGIME_SHIFT",
            "WINDOW_START",
            "SCANNER_UPDATE",
            "ENTRY_PAUSE",
            "ROUND_SKIPPED",
            "WINDOW_SETTLED",
        }

    # -- deterministic header (anti-hallucination guardrail) -------------------

    def _deterministic_header(self, event: dict[str, Any]) -> str:
        asset = asset_tag(_lane_tag(event).strip("[]").split("-")[0].upper())
        regime = event.get("regime") or self._snapshot_state().get("regime", "UNKNOWN")
        et = event.get("event_type", "?")

        if et == "TRADE_ENTRY":
            direction = event.get("direction", "?")
            stake = float(event.get("stake_usd", 0.0))
            price = float(event.get("contract_price", 0.0))
            edge = float(event.get("edge_pct", 0.0))
            return (
                f"[{asset}] ENTRY {direction} | stake ${stake:.2f} | "
                f"price {price * 100:.0f}c | edge {edge:+.2f}% | regime {regime}"
            )
        if et == "ROUND_PASS":
            edge = float(event.get("edge_pct", 0.0))
            req = float(event.get("required_edge_pct", 0.0))
            reason = event.get("reason", "")
            return f"[{asset}] PASS | edge {edge:+.2f}% vs req {req:.2f}% | regime {regime} | {reason}"
        if et == "ROUND_OUTCOME":
            result = event.get("result", "?")
            pnl = float(event.get("net_pnl_usd", 0.0))
            return f"[{asset}] {result} | net ${pnl:+.2f} | regime {regime}"
        if et == "REGIME_SHIFT":
            return f"[{asset}] REGIME {event.get('old_regime', '?')} -> {event.get('new_regime', '?')}"
        return f"[{asset}] {et}"

    def _build_reply_markup(self, event: dict[str, Any]) -> dict[str, Any] | None:
        """Build inline BUY YES / BUY NO buttons for an entry event.

        Each button's ``callback_data`` is a compact JSON payload carrying the exact
        lane tag, the contract ticker (hourly strike series / DEX mint), and the
        target side, so the order-action handler routes the click to the correct
        execution lane and its sizing bounds.
        """
        if event.get("event_type") != "TRADE_ENTRY":
            return None
        lane = _lane_tag(event)
        ticker = str(event.get("ticker", "") or spec_for(lane).series)
        if not ticker:
            return None
        return {
            "inline_keyboard": [
                [{"text": "BUY YES", "callback_data": build_order_callback(lane, ticker, "YES")}],
                [{"text": "BUY NO", "callback_data": build_order_callback(lane, ticker, "NO")}],
            ]
        }

    def route_order_action(self, lane: str, ticker: str, side: str) -> dict[str, str]:
        """Route an inline-button click to the correct execution lane.

        DEX lanes are bounded to the $0.10-$0.40 learning sandbox; kalshi lanes fall
        through to standard sizing. Paper-first: no live order is signed here — the
        returned ``status`` reflects the routing decision for the caller to log/act on.
        """
        lane = str(lane)
        lo, hi = sizing_bounds(lane)
        bounds = "standard" if hi == float("inf") else f"${lo:.2f}-${hi:.2f}"
        side = str(side).upper()
        return {
            "lane": lane,
            "ticker": str(ticker),
            "side": side,
            "sizing": bounds,
            "venue": spec_for(lane).venue,
            "status": "queued-paper",
            "message": (
                f"🎯 {lane} ORDER {side} on {ticker} | sizing {bounds} | status=queued-paper"
            ),
        }

    def _fallback_commentary(self, event: dict[str, Any]) -> str:
        """Deterministic summary used when Ollama is unreachable/slow."""
        asset = _lane_tag(event)
        et = event.get("event_type", "?")
        if et == "ROUND_PASS":
            edge = float(event.get("edge_pct", 0))
            req = float(event.get("required_edge_pct", 0))
            reason = event.get("reason", "no edge")
            return f"{asset} passed: edge {edge:+.2f}% vs {req:.2f}% threshold ({reason})."
        if et == "TRADE_ENTRY":
            price = float(event.get("contract_price", 0)) * 100
            stake = float(event.get("stake_usd", 0))
            return (
                f"{asset} entered {event.get('direction', '?')} at {price:.0f}c "
                f"for ${stake:.2f}; {event.get('sizing_rationale', '')}"
            )
        if et == "ROUND_OUTCOME":
            pnl = float(event.get("net_pnl_usd", 0))
            return f"{asset} round {event.get('result', '?')}: net ${pnl:+.2f}."
        if et == "REGIME_SHIFT":
            return (
                f"{asset} regime shifted "
                f"{event.get('old_regime', '?')} -> {event.get('new_regime', '?')}."
            )
        return f"{asset} {et}."

    # -- Ollama inference ------------------------------------------------------

    def _build_payload(
        self, user_content: str, system_prompt: str | None = None
    ) -> dict[str, Any]:
        return {
            "model": self.model,
            "messages": [
                {"role": "system", "content": system_prompt or SYSTEM_PROMPT},
                {"role": "user", "content": user_content},
            ],
            "stream": False,
            "keep_alive": self.keep_alive,
            "options": {
                "temperature": self.temperature,
                "num_ctx": self.num_ctx,
                "num_predict": self.num_predict,
            },
        }

    async def _chat(
        self, user_content: str, fallback: str, system_prompt: str | None = None
    ) -> tuple[str, bool]:
        """One LLM completion via the shared provider (DeepSeek primary → Ollama).

        The desk narrator now leads with the hosted DeepSeek provider configured in
        ``LLM_PRIMARY_PROVIDER`` (falling back to local Ollama only on failure), so it
        never re-implements its own endpoint logic. Returns ``(text, used_fallback)``.
        """
        try:
            from btc_edge.ml.llm_provider import get_llm_client

            result = await get_llm_client().chat(
                [
                    {"role": "system", "content": system_prompt or SYSTEM_PROMPT},
                    {"role": "user", "content": user_content},
                ],
                temperature=self.temperature,
                max_tokens=self.num_predict,
            )
            text = str(getattr(result, "text", "") or "").strip()
            if text:
                return text, False
            return fallback, True
        except Exception as exc:  # noqa: BLE001 - provider outage -> fallback
            logger.warning(
                "desk narrator LLM failed (%s); using deterministic fallback", exc
            )
            return fallback, True

    async def _generate_commentary(self, event: dict[str, Any]) -> str:
        fallback = self._fallback_commentary(event)
        # Inject the street-prefix code so the model starts with "[WIN]|" etc.
        user_content = json.dumps(
            {**event, "emit_prefix": self._event_code(event)}, default=str
        )
        text, used_fallback = await self._chat(user_content, fallback)
        if used_fallback:
            self.stats["commentary_fallback"] += 1
        else:
            self.stats["commentary_ok"] += 1
        return text

    @staticmethod
    def _event_code(event: dict[str, Any]) -> str:
        """Map an event to its street-narrator prefix code."""
        et = event.get("event_type", "")
        if et == "TRADE_ENTRY":
            return "[ENTRY]"
        if et == "ROUND_OUTCOME":
            return "[WIN]" if str(event.get("result", "")).upper() == "WIN" else "[LOSS]"
        return "[SKIP]"  # ROUND_PASS, REGIME_SHIFT, and anything else

    async def ping(self) -> dict[str, Any]:
        """Check Ollama reachability + list installed model names (for diagnostics)."""
        try:
            async with httpx.AsyncClient(timeout=3.0) as client:
                resp = await client.get(f"{self.base_url}/api/tags")
                resp.raise_for_status()
                names = [str(m.get("name")) for m in resp.json().get("models", [])]
            return {"ok": True, "models": names}
        except Exception as exc:  # noqa: BLE001
            return {"ok": False, "error": str(exc)[:120]}

    # -- live state snapshot ----------------------------------------------------

    def _snapshot_state(self) -> dict[str, Any]:
        out: dict[str, Any] = {}
        if self.snapshot_fn is not None:
            try:
                extra = self.snapshot_fn()
                if isinstance(extra, dict):
                    out.update(extra)
            except Exception as exc:  # noqa: BLE001
                logger.debug("desk agent snapshot_fn failed: %s", exc)
        s = self.state
        if s is None:
            return out
        out.update({
            "btc_price": getattr(s, "btc_price", None),
            "eth_price": getattr(s, "eth_price", None),
            "sol_price": getattr(s, "sol_price", None),
            "regime": getattr(s, "regime", "UNKNOWN"),
            "round_skipped": getattr(s, "round_skipped", False),
            "kill_switch": getattr(s, "kill_switch", False),
            "model_prob": getattr(s, "model_prob", {}),
            "wallet_balances": getattr(s, "wallet_balances", {}),
            "venue_stats": getattr(s, "venue_stats", {}),
            "open_positions": getattr(s, "open_positions", []),
            "news_sentiment": getattr(s, "news_sentiment", 0.0),
        })
        return out

    # -- Telegram outbound -------------------------------------------------------

    async def broadcast_status_card(self, text: str) -> None:
        """Send a deterministic status card DIRECTLY to Telegram (no Ollama rephrase).

        Used for high-signal events (e.g. the 🧬 auto-kill & mutation card) that must
        reach the operator verbatim, rate-limited and 429-safe like every other send.
        """
        await self._dispatch_telegram(text)

    async def _dispatch_telegram(
        self,
        text: str,
        reply_markup: dict | None = None,
        event: dict[str, Any] | None = None,
        recipient_chat_id: str | None = None,
    ) -> None:
        if not self._telegram_enabled:
            return
        # Enforce a min gap between outbound messages to avoid HTTP 429.
        wait = (self._last_send_ts + TELEGRAM_MIN_GAP_SECONDS) - time.monotonic()
        if wait > 0:
            await asyncio.sleep(wait)
        self._last_send_ts = time.monotonic()

        # PERSONAL-ONLY FIREWALL: the Ollama desk narrator NEVER posts to the whale
        # section (the btc15 group). Every narrator message goes to the admin DM; the
        # genuine THE BLACK PEARL whale cards are sent by the deterministic alerts path
        # (alerts.py / kings_picks), which carry the real Kalshi market link on the
        # inline button. guard_outbound_chat is the second layer: even if a caller
        # passes a group recipient, non-THE BLACK PEARL text is rerouted to the admin DM.
        from btc_edge.telegram_routing import guard_outbound_chat

        destination = recipient_chat_id or self._resolve_chat_id_for_event(event)
        chat_id = guard_outbound_chat(destination, text, admin_id=self.admin_user_id)

        url = f"https://api.telegram.org/bot{self.bot_token}/sendMessage"
        payload: dict[str, Any] = {"chat_id": chat_id, "text": text[:4000]}
        if reply_markup:
            payload["reply_markup"] = reply_markup
        try:
            async with httpx.AsyncClient(timeout=15.0) as client:
                resp = await client.post(url, json=payload)
                if resp.status_code == 429:
                    retry_after_raw = resp.headers.get("retry_after")
                    retry_after = float(retry_after_raw or 5.0)
                    logger.warning("Telegram 429; backing off %.1fs", retry_after)
                    await asyncio.sleep(retry_after)
                    resp = await client.post(url, json=payload)
                # Supergroup upgrade resilience: capture the new -100... id and retry once.
                migrated = extract_migrate_chat_id(resp)
                if migrated is not None:
                    logger.info("Telegram supergroup migration: %s -> %s", chat_id, migrated)
                    self.chat_id = str(migrated)
                    self._routing_store.set_chat_id(migrated)
                    payload["chat_id"] = str(migrated)
                    resp = await client.post(url, json=payload)
                resp.raise_for_status()
            self.stats["telegram_sent"] += 1
        except Exception as exc:  # noqa: BLE001
            self.stats["telegram_errors"] += 1
            logger.warning("Telegram dispatch failed: %s", exc)

    def _resolve_chat_id_for_event(self, event: dict[str, Any] | None) -> str:
        """The DeepSeek desk narrator is PERSONAL-ONLY — always the admin DM.

        The whale section (the ``btc15`` group, ``-1004487238478``) belongs to the
        deterministic THE BLACK PEARL alerts (``alerts.py`` / ``kings_picks``), which
        carry the real Kalshi market link on the inline button. The Ollama
        narrator's round-by-round commentary is personal operator chatter and
        must NEVER post there — it was spamming the whale section.

        Even when a whale call is preempted (``KINGS_PREEMPTION`` active) the
        narrator's own narrative stays in the DM; the whale's THE BLACK PEARL card is
        sent separately by the deterministic alerts path. There is deliberately
        no event that routes the narrator to the group.

        ``event`` is accepted for signature compatibility and ignored.
        """
        del event  # no event ever routes the narrator to the whale section
        return self.admin_user_id

    # -- Telegram inbound (bidirectional) -----------------------------------------

    async def _handle_callback_query(self, cbq: dict[str, Any]) -> None:
        """Route an inline-button click to the correct execution lane.

        Acknowledges the press immediately (Telegram requires ``answerCallbackQuery``
        or the button spins forever), then parses the callback payload and routes it
        through the order-action handler. Any failure is logged precisely (with the
        raw payload) and never locks the poll loop or the 15m runner.
        """
        cb_id = str(cbq.get("id", ""))
        data = str(cbq.get("data") or "")
        frm = cbq.get("from") or {}
        chat = (cbq.get("message") or {}).get("chat") or {}
        identity = self._authorized_identity(
            frm.get("id"), frm.get("username"), chat.get("id")
        )

        # 🚢 TIER-3 SHIPMATE pool buttons (``ship:``) — ADMIN ONLY. The handler
        # edits the pool card in place; a non-admin press is silently dropped.
        if data.startswith("ship:"):
            try:
                if self._is_admin_msg({"from": frm}):
                    from btc_edge.kings_picks import shipmate_commands

                    await shipmate_commands.handle_shipmate_callback(
                        data, chat.get("id")
                    )
                await self._answer_callback(cb_id, "✅ Updated!")
            except Exception as exc:  # noqa: BLE001 - never break the poll loop
                logger.warning("shipmate callback failed (%r): %s", data, exc)
            return

        # Wallet personalization buttons -> per-account RBAC + locked math.
        # The Personal Whale Control Center console runs first so a DM dashboard
        # refreshes IN PLACE (``editMessageText``) instead of spamming a new card
        # on every tap. It declines immediately for anything it does not own or
        # for a non-whale identity, and the wallet-panel handler then takes over.
        # 🦈 SHARK BOT buttons (``s_cfg:``) — our OWN algo engine. These ride a
        # dedicated namespace so a Shark tap can never be mistaken for a
        # Whale-Watch tap. Routed through the same console firewall first (so the
        # dashboard refreshes IN PLACE), then the shark handler as a fallback.
        # ⚙️ SHARK CONTROLS (``shark_ctrl:``) — the per-account asset/risk/paper
        # submenu from the Whale Control Center. Owned end-to-end by the console
        # (``personal_dm_console.handle_callback`` -> ``shark_controls``), which
        # acknowledges the tap and edits the menu in place. No fallback handler.
        if data.startswith("shark_ctrl:"):
            try:
                from btc_edge.kings_picks import personal_dm_console as _console

                _msg_id = (cbq.get("message") or {}).get("message_id")
                _handled = await _console.handle_callback(
                    cb_id,
                    data,
                    frm.get("id"),
                    frm.get("username"),
                    chat.get("id"),
                    _msg_id,
                    identity=identity,
                )
                if _handled:
                    return
            except Exception as exc:  # noqa: BLE001 - never break the poll loop
                logger.warning("shark controls callback failed (%r): %s", data, exc)
            # Refused (non-whale) or errored: still ack so the spinner never hangs.
            try:
                if self._telegram_enabled and cb_id:
                    await self._answer_callback(cb_id)
            except Exception as exc:  # noqa: BLE001
                logger.warning("answerCallbackQuery failed: %s", exc)
            return

        if data.startswith("s_cfg:"):
            try:
                from btc_edge.kings_picks import personal_dm_console as _console

                _msg_id = (cbq.get("message") or {}).get("message_id")
                _handled = await _console.handle_callback(
                    cb_id,
                    data,
                    frm.get("id"),
                    frm.get("username"),
                    chat.get("id"),
                    _msg_id,
                    identity=identity,
                )
                if _handled:
                    return
            except Exception as exc:  # noqa: BLE001 - never break the poll loop
                logger.warning("shark console callback failed (%r): %s", data, exc)
            await self._handle_shark_callback(cbq, data, identity, cb_id)
            return

        if data.startswith("w_cfg:"):
            try:
                from btc_edge.kings_picks import personal_dm_console as _console

                _msg_id = (cbq.get("message") or {}).get("message_id")
                _handled = await _console.handle_callback(
                    cb_id,
                    data,
                    frm.get("id"),
                    frm.get("username"),
                    chat.get("id"),
                    _msg_id,
                    identity=identity,
                )
                if _handled:
                    return
            except Exception as exc:  # noqa: BLE001 - never break the poll loop
                logger.warning("personal console callback failed (%r): %s", data, exc)
            await self._handle_wallet_callback(cbq, data, identity, cb_id)
            return

        # ⚓ QUARTERMASTER callbacks (``qm_cfg:``) — per-wallet execution-guard
        # toggles. Owned end-to-end by the console (``personal_dm_console.handle_callback``
        # -> ``quartermaster_ui``), which acknowledges the tap and edits the
        # dashboard in place. No fallback handler (there is no wallet-panel path for
        # the guard), so a refused/errored tap is still acked to stop the spinner.
        if data.startswith("qm_cfg:"):
            try:
                from btc_edge.kings_picks import personal_dm_console as _console

                _msg_id = (cbq.get("message") or {}).get("message_id")
                _handled = await _console.handle_callback(
                    cb_id,
                    data,
                    frm.get("id"),
                    frm.get("username"),
                    chat.get("id"),
                    _msg_id,
                    identity=identity,
                )
                if _handled:
                    return
            except Exception as exc:  # noqa: BLE001 - never break the poll loop
                logger.warning("quartermaster console callback failed (%r): %s", data, exc)
            try:
                if self._telegram_enabled and cb_id:
                    await self._answer_callback(cb_id)
            except Exception as exc:  # noqa: BLE001
                logger.warning("answerCallbackQuery failed: %s", exc)
            return

        # 🏴‍☠️ PAYBOT callbacks (``pay:``) — the invite/membership flow. Open to
        # anyone (a prospect taps a tier, then "I sent payment"); owned end-to-end
        # by the console's ``handle_paybot_callback``. No RBAC gate, no fallback.
        if data.startswith("pay:"):
            try:
                from btc_edge.kings_picks import personal_dm_console as _console

                _msg_id = (cbq.get("message") or {}).get("message_id")
                await _console.handle_paybot_callback(
                    cb_id,
                    data,
                    frm.get("id"),
                    frm.get("username"),
                    chat.get("id"),
                    _msg_id,
                )
            except Exception as exc:  # noqa: BLE001 - never break the poll loop
                logger.warning("paybot callback failed (%r): %s", data, exc)
                try:
                    if self._telegram_enabled and cb_id:
                        await self._answer_callback(cb_id)
                except Exception as exc2:  # noqa: BLE001
                    logger.warning("answerCallbackQuery failed: %s", exc2)
            return

        # Partner control-panel buttons (toggle / allocations / refresh).
        if data.startswith("p_ctl:"):
            try:
                if self._telegram_enabled and cb_id:
                    await self._answer_callback(cb_id)
            except Exception as exc:  # noqa: BLE001
                logger.warning("answerCallbackQuery failed: %s", exc)
            await self._handle_partner_callback(cbq, data)
            return

        # SHIPMATE (Wallet 3) control-panel buttons. A separate prefix (``s_ctl:``)
        # so a partner tap can never mutate the third wallet, or vice versa.
        if data.startswith("s_ctl:"):
            try:
                if self._telegram_enabled and cb_id:
                    await self._answer_callback(cb_id)
            except Exception as exc:  # noqa: BLE001
                logger.warning("answerCallbackQuery failed: %s", exc)
            await self._handle_shipmate_callback(cbq, data)
            return

        # --- 1-Click Strike Selector (AMBIGUOUS whale strike) ----------------
        # A whale strike that matches more than one open contract is HELD, never
        # guessed. The operator's tap supplies the exact contract and fires the
        # normal dual-wallet path. This places real money, so it is ADMIN-only and
        # the auth check runs BEFORE answerCallbackQuery so a stranger never sees
        # an acknowledgement.
        if data.startswith("strike_sel:"):
            if not _rbac.can_manage_standard_system(identity):
                logger.warning(
                    "strike selector denied for user %r (%r)", identity.user_id, data
                )
                await self._reject_callback(cb_id, _rbac.standard_denial_text())
                return
            try:
                if self._telegram_enabled and cb_id:
                    await self._answer_callback(cb_id)
            except Exception as exc:  # noqa: BLE001 - never break the poll loop
                logger.warning("answerCallbackQuery failed: %s", exc)
            listener = self.kings_listener
            if listener is None or not hasattr(
                listener, "handle_strike_selector_callback"
            ):
                await self._dispatch_telegram(
                    "⚠️ Strike selector is not wired in this process."
                )
                return
            result = await listener.handle_strike_selector_callback(data)
            logger.info("strike selector routed: %r", result)
            return

        # --- 1H-SNIPER TELEGRAM APPROVAL (Admin DM only) ---------------------
        # The hourly lane asks a human before every order. The engine is blocked
        # on this tap (inside a detached task), so a resolved approval releases a
        # real-money order. Admin-only, and the auth check runs BEFORE
        # answerCallbackQuery so a stranger never sees an acknowledgement.
        if data.startswith("hourly_appr:"):
            if not _rbac.can_manage_standard_system(identity):
                logger.warning(
                    "hourly approval denied for user %r (%r)", identity.user_id, data
                )
                await self._reject_callback(cb_id, _rbac.standard_denial_text())
                return
            try:
                if self._telegram_enabled and cb_id:
                    await self._answer_callback(cb_id)
            except Exception as exc:  # noqa: BLE001 - never break the poll loop
                logger.warning("answerCallbackQuery failed: %s", exc)
            from btc_edge.execution.hourly_approval import (
                approval_registry,
                parse_approval_callback,
            )

            parsed = parse_approval_callback(data)
            if parsed is None:
                logger.warning("hourly approval callback unparseable: %r", data)
                return
            call_id, approved = parsed
            if not approval_registry().resolve(
                call_id, approved, resolved_by=str(identity.user_id or "")
            ):
                await self._dispatch_telegram(
                    "⚠️ This 1H approval already expired or was handled."
                )
                return
            await self._dispatch_telegram(
                "✅ 1H order APPROVED — placing now."
                if approved
                else "❌ 1H order DECLINED — sitting this hour out."
            )
            return

        # --- ADMIN FIREWALL -------------------------------------------------
        # Order-action callbacks drive the Standard System (15m/1h sniper lane).
        # Any non-admin press is rejected with an ephemeral alert and nothing is
        # ever posted to the chat.
        if not _rbac.can_manage_standard_system(identity):
            logger.warning(
                "Standard-System callback denied for user %r (%r)", identity.user_id, data
            )
            await self._reject_callback(cb_id, _rbac.standard_denial_text())
            return
        try:
            if self._telegram_enabled and cb_id:
                await self._answer_callback(cb_id)
        except Exception as exc:  # noqa: BLE001
            logger.warning("answerCallbackQuery failed: %s", exc)

        parsed = parse_order_callback(data)
        if not parsed:
            logger.warning("order callback unparseable: %r", data)
            return
        lane = parsed.get("lane", "")
        ticker = parsed.get("ticker", "")
        side = parsed.get("side", "")
        if not lane or not ticker or not side:
            logger.warning("order callback missing fields: %r", parsed)
            return
        result = self.route_order_action(lane, ticker, side)
        logger.info("order action routed: %r", result)
        await self._dispatch_telegram(result["message"])

    async def _handle_partner_callback(self, cbq: dict[str, Any], data: str) -> None:
        """Route a partner control-panel button press, then re-render the panel."""
        from btc_edge.kings_picks.partner_control_panel import (
            build_live_partner_panel,
            handle_partner_callback,
        )

        frm = cbq.get("from") or {}
        try:
            user_id = int(frm.get("id"))
        except (TypeError, ValueError):
            user_id = 0
        chat = (cbq.get("message") or {}).get("chat") or {}
        chat_id = str(chat.get("id") or "")
        identity_msg = {"from": frm, "chat": chat}
        if not self._is_partner_msg(identity_msg):
            return

        try:
            result = await handle_partner_callback(
                data, user_id, "knowthyself777", chat_id, self._dispatch_telegram
            )
        except Exception as exc:  # noqa: BLE001 - never break the poll loop
            logger.warning("Partner callback failed (%r): %s", data, exc)
            result = "❌ Partner panel error — try /panel"
        await self._dispatch_telegram(result, recipient_chat_id=chat_id)

        if result.startswith("✅"):
            try:
                text, keyboard = await build_live_partner_panel()
                await self._dispatch_telegram(text, reply_markup=keyboard, recipient_chat_id=chat_id)
            except Exception as exc:  # noqa: BLE001
                logger.warning("Partner panel refresh failed: %s", exc)

    async def _handle_shipmate_callback(self, cbq: dict[str, Any], data: str) -> None:
        """Route a SHIPMATE control-panel button press, then re-render the panel."""
        from btc_edge.kings_picks.shipmate_control_panel import (
            build_live_shipmate_panel,
            handle_shipmate_callback,
        )

        frm = cbq.get("from") or {}
        try:
            user_id = int(frm.get("id"))
        except (TypeError, ValueError):
            user_id = 0
        chat = (cbq.get("message") or {}).get("chat") or {}
        chat_id = str(chat.get("id") or "")
        identity_msg = {"from": frm, "chat": chat}
        # STATIC-only: this panel mutates ``shipmate_state`` (the Wallet-3 lane in
        # ``.env``), so a DYNAMIC Tier-3 vault member's tap must never reach it.
        if not self._is_shipmate_static_msg(identity_msg):
            return

        try:
            result = await handle_shipmate_callback(
                data, user_id, "l1lmanss", chat_id, self._dispatch_telegram
            )
        except Exception as exc:  # noqa: BLE001 - never break the poll loop
            logger.warning("Shipmate callback failed (%r): %s", data, exc)
            result = "❌ Shipmate panel error — try /shipmate"
        await self._dispatch_telegram(result, recipient_chat_id=chat_id)

        if result.startswith("✅"):
            try:
                text, keyboard = await build_live_shipmate_panel()
                await self._dispatch_telegram(
                    text, reply_markup=keyboard, recipient_chat_id=chat_id
                )
            except Exception as exc:  # noqa: BLE001
                logger.warning("Shipmate panel refresh failed: %s", exc)

    # -- Role firewall helpers ------------------------------------------------

    def _msg_parts(self, msg: Any) -> tuple[Any, Any, Any]:
        """Return ``(user_id, username, chat_id)`` from a raw Telegram message."""
        if not isinstance(msg, dict):
            return None, None, None
        frm = msg.get("from") or {}
        chat = msg.get("chat") or {}
        return frm.get("id"), frm.get("username"), chat.get("id")

    def _msg_chat_type(self, msg: Any) -> str:
        """The chat type (``private``/``group``/``supergroup``/``channel``)."""
        if not isinstance(msg, dict):
            return "private"
        chat = msg.get("chat") or {}
        return str(chat.get("type") or "private").strip().lower()

    def _identity(self, msg: Any) -> _rbac.Identity:
        """Unverified role classification for a raw message."""
        uid, username, chat_id = self._msg_parts(msg)
        return _rbac.classify_identity(uid, username, chat_id)

    def _is_partner_sender(self, user_id: Any, username: Any) -> bool:
        """True when the sender is the *pinned* partner (DM or group callback).

        The username must match ``@knowthyself777`` AND — once the partner has
        pinned their Telegram id via ``/panel`` — the user id must match that pin.
        This blocks an impersonator who re-registers the handle from a new account.
        """
        if not _rbac.is_partner_user(user_id, username):
            return False
        try:
            from btc_edge.kings_picks.partner_state import get_partner_state_store

            state = get_partner_state_store().get()
        except Exception:  # noqa: BLE001 - never block on a state read failure
            return True
        pinned = getattr(state, "user_id", None)
        if pinned is None:
            return True
        try:
            return int(pinned) == int(user_id)
        except (TypeError, ValueError):
            return False

    def _is_shipmate_sender(self, user_id: Any, username: Any) -> bool:
        """True when the sender is the *pinned* SHIPMATE (DM or group callback).

        1:1 mirror of :meth:`_is_partner_sender`: the username must match
        ``@l1lmanss`` AND — once the shipmate has pinned their Telegram id via
        ``/shipmate`` — the user id must match that pin. An impersonator who
        re-registers the handle from a new account is rejected.
        """
        if not _rbac.is_shipmate_user(user_id, username):
            return False
        try:
            from btc_edge.kings_picks.shipmate_state import (
                get_shipmate_state_store,
            )

            state = get_shipmate_state_store().get()
        except Exception:  # noqa: BLE001 - never block on a state read failure
            return True
        pinned = getattr(state, "user_id", None)
        if pinned is None:
            return True
        try:
            return int(pinned) == int(user_id)
        except (TypeError, ValueError):
            return False

    def _is_kaidonno_sender(self, user_id: Any, username: Any) -> bool:
        """True when the sender is the *pinned* KAIDONNO (DM or group callback).

        1:1 mirror of :meth:`_is_partner_sender` / :meth:`_is_shipmate_sender`: the
        username must match ``@kaidonno`` AND — once the kaidonno has pinned their
        Telegram id — the user id must match that pin. An impersonator who
        re-registers the handle from a new account is rejected.
        """
        if not _rbac.is_kaidonno_user(user_id, username):
            return False
        try:
            from btc_edge.kings_picks.kaidonno_state import get_kaidonno_state_store

            state = get_kaidonno_state_store().get()
        except Exception:  # noqa: BLE001 - never block on a state read failure
            return True
        pinned = getattr(state, "user_id", None)
        if pinned is None:
            return True
        try:
            return int(pinned) == int(user_id)
        except (TypeError, ValueError):
            return False

    def _authorized_identity(
        self, user_id: Any = None, username: Any = None, chat_id: Any = None
    ) -> _rbac.Identity:
        """Role classification with partner-pinning enforcement applied."""
        base = _rbac.classify_identity(user_id, username, chat_id)
        if base.is_admin:
            return base
        if base.is_shipmate_full:
            # Full-tier tenants (@skubycx) authenticate strictly on the immutable
            # numeric id (``rbac.SHIPMATE_FULL_USER_IDS``); the username is
            # display-only. No pinning step is required — the numeric id IS the
            # identity — so pass it straight through.
            return base
        if base.is_partner and self._is_partner_sender(user_id, username):
            return base
        if base.is_shipmate and self._is_shipmate_sender(user_id, username):
            return base
        if base.is_kaidonno and self._is_kaidonno_sender(user_id, username):
            return base
        return _rbac.Identity(
            role=_rbac.ROLE_STRANGER,
            user_id=base.user_id,
            username=base.username,
            chat_id=base.chat_id,
        )

    def _recipient_chat_id(self, msg: Any) -> str:
        """Where a command reply must go: the sender's chat, else the admin DM."""
        _uid, _username, chat_id = self._msg_parts(msg)
        if chat_id not in (None, ""):
            return str(chat_id)
        return str(self.admin_user_id)

    def _is_whale_group_msg(self, msg: Any) -> bool:
        """True when the message arrived in the protected whale group."""
        _uid, _username, chat_id = self._msg_parts(msg)
        return _rbac.is_whale_group(chat_id)

    async def _handle_angel_audit(self, msg: Any = None) -> None:
        """Admin-only forensic audit of the whale provider's published tape.

        Builds the Regime A-E digest from the Angel Whale database and sends it to
        the admin DM only. Two independent OPSEC layers apply:

        * ``build_angel_audit_report`` runs every line through ``opsec_clean``, so
          the provider's brand name is replaced by an alias before the string
          exists.
        * The handler refuses to emit into the whale group at all, so even a future
          report change cannot leak regime economics into the channel.

        On a cold database the historical tape is ingested once so the digest has
        real numbers instead of "no calls yet".
        """
        recipient = self._recipient_chat_id(msg)
        in_group = self._is_whale_group_msg(msg)
        if not self._is_admin_msg(msg):
            logger.warning(
                "angel_audit denied for user %r (%s)",
                self._sender_user_id(msg), "group" if in_group else "dm",
            )
            if not in_group:
                await self._dispatch_telegram(
                    "⛔ Admin only.", recipient_chat_id=recipient
                )
            return
        if in_group:
            # Never publish a forensic audit into the whale channel.
            logger.warning("angel_audit ignored in whale group")
            return
        try:
            from whale_watch.angel_whale_mock import (
                LEDGER_TAPE,
                AngelWhaleStore,
                build_angel_audit_report,
            )

            store = AngelWhaleStore()
            if not store.list_signals(limit=1):
                # Cold database: seed the 75-row historical tape exactly once.
                store.ingest_tape(LEDGER_TAPE)
            report = build_angel_audit_report(store)
        except Exception as exc:  # noqa: BLE001 - never break the poll loop
            logger.warning("angel audit failed: %s", exc)
            await self._dispatch_telegram(
                "❌ Angel audit failed — see engine logs.", recipient_chat_id=recipient
            )
            return
        await self._dispatch_telegram(report, recipient_chat_id=recipient)

    async def _reject_callback(self, cb_id: str, text: str) -> None:
        """Raise an ephemeral alert on an inline button (nothing hits the chat)."""
        try:
            if self._telegram_enabled and cb_id:
                await self._answer_callback(cb_id, text, show_alert=True)
            else:
                logger.warning("callback rejected: %s", text)
        except Exception as exc:  # noqa: BLE001 - never break the poll loop
            logger.warning("reject callback failed: %s", exc)

    async def _handle_wallet_callback(
        self,
        cbq: dict[str, Any],
        data: str,
        identity: _rbac.Identity,
        cb_id: str,
    ) -> None:
        """Route a wallet personalization button through the RBAC firewall."""
        from btc_edge.kings_picks import wallet_panel as wallet_ui

        if not _rbac.can_use_whale(identity):
            await self._reject_callback(cb_id, _rbac.standard_denial_text())
            return
        try:
            result = await wallet_ui.handle_wallet_callback(
                data, identity.user_id, identity.username, identity.chat_id
            )
        except Exception as exc:  # noqa: BLE001 - never break the poll loop
            logger.warning("wallet callback failed (%r): %s", data, exc)
            result = "❌ wallet panel error — try /wallet"
        try:
            await self._answer_callback(cb_id, result)
        except Exception as exc:  # noqa: BLE001
            logger.warning("wallet callback ack failed: %s", exc)
        chat = (cbq.get("message") or {}).get("chat") or {}
        chat_id = str(chat.get("id") or "")
        if chat_id:
            # Receipts are already whale-scope; wrap defensively so the guard
            # never reroutes a wallet update to the Admin DM.
            await self._dispatch_telegram(
                wallet_ui.wallet_scope_text(result), recipient_chat_id=chat_id
            )
        if "✅" in result and chat_id:
            account = wallet_ui.callback_account(data)
            try:
                text, keyboard = wallet_ui.build_wallet_panel(
                    account, identity=identity
                )
                await self._dispatch_telegram(
                    text, reply_markup=keyboard, recipient_chat_id=chat_id
                )
            except Exception as exc:  # noqa: BLE001
                logger.warning("wallet panel refresh failed: %s", exc)

    async def _handle_shark_callback(
        self,
        cbq: dict[str, Any],
        data: str,
        identity: _rbac.Identity,
        cb_id: str,
    ) -> None:
        """Route a 🦈 SHARK BOT button through the RBAC firewall.

        This is the fallback path when the in-place console handler declines the
        tap. The Shark Bot is our OWN algo engine, so it needs the same
        whale-scope authorization as the whale panel: a stranger must never be
        able to arm or disarm it.
        """
        from btc_edge.kings_picks import wallet_panel as wallet_ui

        if not _rbac.can_use_whale(identity):
            await self._reject_callback(cb_id, _rbac.standard_denial_text())
            return
        try:
            result = await wallet_ui.handle_shark_callback(
                data, identity.user_id, identity.username, identity.chat_id
            )
        except Exception as exc:  # noqa: BLE001 - never break the poll loop
            logger.warning("shark callback failed (%r): %s", data, exc)
            result = "❌ shark panel error — try /wallet"
        try:
            await self._answer_callback(cb_id, result)
        except Exception as exc:  # noqa: BLE001
            logger.warning("shark callback ack failed: %s", exc)
        chat = (cbq.get("message") or {}).get("chat") or {}
        chat_id = str(chat.get("id") or "")
        if chat_id:
            # Receipts are already whale-scope; wrap defensively so the guard
            # never reroutes a shark update to the Admin DM.
            await self._dispatch_telegram(
                wallet_ui.wallet_scope_text(result), recipient_chat_id=chat_id
            )
        if "✅" in result and chat_id:
            account = wallet_ui.callback_shark_account(data)
            try:
                text, keyboard = wallet_ui.build_wallet_panel(
                    account, identity=identity
                )
                await self._dispatch_telegram(
                    text, reply_markup=keyboard, recipient_chat_id=chat_id
                )
            except Exception as exc:  # noqa: BLE001
                logger.warning("shark panel refresh failed: %s", exc)

    async def _handle_wallet_command(
        self, cmd: str, parts: list[str], msg: Any, identity: _rbac.Identity
    ) -> None:
        """Handle ``/wallet*`` + ``/scorecard`` commands with per-account RBAC."""
        from btc_edge.kings_picks import wallet_panel as wallet_ui

        recipient = self._recipient_chat_id(msg)
        in_group = self._is_whale_group_msg(msg)
        if identity.is_stranger:
            if not in_group:
                await self._dispatch_telegram("❌ Access denied.", recipient_chat_id=recipient)
            return
        if cmd == "/wallet_help":
            await self._dispatch_telegram(
                wallet_ui.wallet_help_text(identity), recipient_chat_id=recipient
            )
            return
        if cmd in ("/scorecard", "/scores", "/dunecalls"):
            raw = parts[1] if len(parts) > 1 else None
            account = wallet_ui.wallet_command_target(identity, raw)
            text = wallet_ui.build_wallet_scorecard_text(account)
            await self._dispatch_telegram(text, recipient_chat_id=recipient)
            return
        raw = None
        if cmd == "/wallet_admin":
            raw = "ADMIN"
        elif cmd == "/wallet_partner":
            raw = "PARTNER"
        elif len(parts) > 1:
            raw = parts[1]
        account = wallet_ui.wallet_command_target(identity, raw)
        if account is None:
            await self._dispatch_telegram("❌ Access denied.", recipient_chat_id=recipient)
            return
        if cmd == "/wallet_reset":
            cfg = wallet_ui.get_wallet_config_store().reset(account)
            receipt = wallet_ui.wallet_scope_text(
                f"♻️ {account} personalization reset\n{cfg.summary()}"
            )
            await self._dispatch_telegram(receipt, recipient_chat_id=recipient)
            return
        field_map = {
            "/wallet_lock": "locked_reserve_pct",
            "/wallet_std": "standard_alloc_pct",
            "/wallet_exp": "experimental_alloc_pct",
            "/wallet_unit": "base_unit_pct",
        }
        if cmd in field_map:
            if len(parts) < 2:
                await self._dispatch_telegram(f"usage: {cmd} <pct>", recipient_chat_id=recipient)
                return
            receipt = wallet_ui.set_wallet_field(identity, account, field_map[cmd], parts[1])
            await self._dispatch_telegram(
                wallet_ui.wallet_scope_text(receipt), recipient_chat_id=recipient
            )
            return
        # /wallet, /wallet_admin, /wallet_partner -> open the menu.
        balance = await wallet_ui.account_balance(account)
        text, keyboard = wallet_ui.build_wallet_panel(
            account, balance_usd=balance, identity=identity
        )
        await self._dispatch_telegram(
            text, reply_markup=keyboard, recipient_chat_id=recipient
        )

    async def _answer_callback(
        self, callback_id: str, text: str | None = None, *, show_alert: bool = False
    ) -> None:
        """Acknowledge a button press; optionally raise an ephemeral alert.

        ``show_alert=True`` renders a modal popup ONLY to the user who pressed the
        button (nothing is posted to the chat) — that is how the Admin Firewall
        rejects unauthorized Standard System callbacks without leaking anything
        into the whale group.
        """
        url = f"https://api.telegram.org/bot{self.bot_token}/answerCallbackQuery"
        payload: dict[str, Any] = {"callback_query_id": callback_id}
        if text:
            payload["text"] = str(text)[:200]
            payload["show_alert"] = bool(show_alert)
        async with httpx.AsyncClient(timeout=10.0) as client:
            resp = await client.post(url, json=payload)
            resp.raise_for_status()

    async def _drain_stale_updates(self) -> None:
        """Flush Telegram updates queued during an outage, then resume from "now".

        ``offset=-1`` asks Telegram for the newest queued update without
        acknowledging the backlog individually.  We advance ``_update_offset``
        past it and dispatch NOTHING, so the poll loop only ever acts on commands
        sent after this boot.  The offset is in-memory only (Telegram's own queue
        is the durable record), so this must run on every start.
        """
        try:
            url = f"https://api.telegram.org/bot{self.bot_token}/getUpdates"
            async with httpx.AsyncClient(timeout=15.0) as client:
                resp = await client.get(url, params={"offset": -1, "timeout": 0, "limit": 100})
                resp.raise_for_status()
                data = resp.json()
            if not data.get("ok"):
                logger.warning("desk agent: Telegram drain returned ok=False")
                return
            updates = list(data.get("result", []) or [])
            if not updates:
                logger.info("desk agent: Telegram drain found no backlog")
                return
            newest = max(int(u.get("update_id", 0)) for u in updates)
            self._update_offset = newest + 1
            logger.info(
                "desk agent: drained %d stale Telegram update(s); resuming at offset %d",
                len(updates),
                self._update_offset,
            )
        except Exception as exc:  # noqa: BLE001 - a failed drain must never block boot
            logger.warning("desk agent: Telegram drain failed: %s", exc)

    async def _poll_telegram_commands(self) -> None:
        """Long-poll getUpdates, restricted to the configured chat."""
        while True:
            # Heartbeat FIRST: ``getUpdates`` long-polls for up to 20s, so a beat
            # per iteration keeps the lane inside the 45s supervisor budget and a
            # socket that never returns is still detected as stale.
            self._beat("telegram-poller", {"detail": "polling"})
            try:
                updates = await self._get_updates(self._update_offset)
                for upd in updates:
                    self._update_offset = max(self._update_offset, int(upd.get("update_id", 0)) + 1)
                    cbq = upd.get("callback_query")
                    if cbq is not None:
                        await self._handle_callback_query(cbq)
                        continue
                    msg = upd.get("message") or {}
                    chat_id = str((msg.get("chat") or {}).get("id") or "")
                    # Accept messages from the broadcast group OR the admin DM,
                    # plus partner, kaidonno and registered Tier-3 Shipmate DMs
                    # (including full-access tenants like @skubycx).
                    if (chat_id not in (str(self.chat_id), str(self.admin_user_id))
                            and not self._is_partner_msg(msg)
                            and not self._is_shipmate_msg(msg)
                            and not self._is_kaidonno_msg(msg)
                            and not self._is_shipmate_full_msg(msg)):
                        continue
                    # Text OR a document caption — a ``/sync`` key file carries its
                    # command in the caption, and a bare key document must still
                    # reach the Shipmate group-leak guard.
                    text = str(msg.get("text") or msg.get("caption") or "").strip()
                    if not text and not msg.get("document"):
                        continue
                    # Live Telegram -> Discord mirror (non-blocking; durable on failure).
                    self._mirror_telegram(msg, text)
                    await self._handle_user_message(text, msg)
            except asyncio.CancelledError:
                raise
            except httpx.HTTPStatusError as exc:
                status = exc.response.status_code if exc.response is not None else 0
                if status == 409:
                    # Another getUpdates poller (or a live webhook) owns this token.
                    # Back off longer rather than hammering Telegram; the
                    # supervisor keeps the lane alive via the pulse loop.
                    logger.warning(
                        "desk agent: getUpdates returned 409 Conflict (another poller/"
                        "webhook is active) — backing off: %s", exc
                    )
                    await asyncio.sleep(15.0)
                else:
                    logger.warning(
                        "desk agent telegram poll HTTP error (%s): %s", status, exc
                    )
                    await asyncio.sleep(5.0)
            except Exception as exc:  # noqa: BLE001 - poll must never die
                logger.warning("desk agent telegram poll error: %s", exc)
                await asyncio.sleep(5.0)

    async def _get_updates(self, offset: int) -> list[dict[str, Any]]:
        url = f"https://api.telegram.org/bot{self.bot_token}/getUpdates"
        async with httpx.AsyncClient(timeout=25.0) as client:
            resp = await client.get(url, params={"offset": offset, "timeout": 20})
            resp.raise_for_status()
            data = resp.json()
            if not data.get("ok"):
                return []
            return list(data.get("result", []) or [])

    @staticmethod
    def _sender_user_id(msg: Any) -> int | None:
        """Extract the Telegram user id of the message sender (None if absent)."""
        if not isinstance(msg, dict):
            return None
        frm = msg.get("from") or {}
        raw = frm.get("id")
        if raw is None:
            return None
        try:
            return int(raw)
        except (TypeError, ValueError):
            return None

    def _is_admin_msg(self, msg: Any) -> bool:
        uid = self._sender_user_id(msg)
        return uid is not None and str(uid) == str(self.admin_user_id)

    async def _handle_command(self, text: str, msg: Any = None) -> None:
        """Deterministic Telegram control commands (no Ollama round-trip).

        /mode auto | /mode usd <$> | /mode pct <pct> | /floor <pct 0-0.5>
        """
        parts = text.split()
        if not parts:
            return
        cmd = parts[0].lower().split("@", 1)[0]
        # Role classification + whale-group detection for the Admin Firewall.
        identity = self._authorized_identity(*self._msg_parts(msg))
        in_group = self._is_whale_group_msg(msg)

        # --- Wallet personalization commands (whale scope; admin + partner) ---
        # Dispatched BEFORE the Standard-System scaler guard so the whale menus
        # keep working even when the 15m wallet scaler is offline.
        if cmd in WALLET_COMMANDS or cmd.startswith("/wallet"):
            await self._handle_wallet_command(cmd, parts, msg, identity)
            return

        # --- Forensic whale-tape audit (Admin-only, scaler-independent) ---------
        # Dispatched BEFORE the wallet-scaler guard: the audit reads a SQLite tape
        # and must still answer when the 15m scaler is offline. The handler does
        # its own admin gate and refuses to emit into the whale group.
        if cmd == "/angel_audit":
            await self._handle_angel_audit(msg)
            return

        # --- Partner control panel commands (whale scope; partner + admin) ------
        if cmd in ("/panel", "/partner", "/settings", "/start", "/status", "/on", "/off",
                   "/set_normal", "/set_exp"):
            if not self._is_partner_msg(msg):
                return
            if cmd in ("/panel", "/partner", "/settings", "/start", "/status"):
                await self._partner_panel(msg)
            elif cmd in ("/on", "/off"):
                await self._partner_toggle(cmd == "/on", msg)
            else:
                await self._partner_set_alloc(cmd, parts, msg)
            return

        # --- SHIPMATE (Wallet 3) control panel commands (shipmate + admin) ------
        # Dispatched BEFORE the Standard-System firewall so the third wallet's
        # operator keeps its own panel while every engine command stays admin-only.
        # ``/shipmate`` is the only ``whale``-scoped command that must not fall
        # through to the partner lane, so it is matched explicitly here.
        if cmd in (
            "/shipmate",
            "/shipmate_panel",
            "/shipmate_on",
            "/shipmate_off",
            "/shipmate_set_normal",
            "/shipmate_set_exp",
            "/shipmate_normal",
            "/shipmate_exp",
        ):
            # STATIC-only: these commands drive ``shipmate_state`` for Wallet 3.
            # Tier-3 vault members use ``/sync`` and must never touch this lane.
            if not self._is_shipmate_static_msg(msg):
                logger.warning(
                    "Shipmate command denied: %r from %r",
                    cmd, self._sender_user_id(msg),
                )
                return
            if cmd in ("/shipmate", "/shipmate_panel"):
                await self._shipmate_panel(msg)
            elif cmd in ("/shipmate_on", "/shipmate_off"):
                await self._shipmate_toggle(cmd == "/shipmate_on", msg)
            else:
                await self._shipmate_set_alloc(cmd, parts, msg)
            return

        # --- ADMIN FIREWALL: the Standard System is Admin-only ------------------
        # Every engine override, diagnostic and kill switch is admin-only. A
        # non-admin is rejected here (silent in the whale group so nothing leaks
        # there) and standard commands are never emitted into the whale group
        # even when the admin fires them there.
        if _rbac.command_scope(cmd) == "standard":
            if not _rbac.can_manage_standard_system(identity):
                logger.warning(
                    "Standard-System command denied: %r from %r (%s)",
                    cmd, identity.user_id, "group" if in_group else "dm",
                )
                if not in_group:
                    await self._dispatch_telegram(
                        "❌ Access denied.",
                        recipient_chat_id=self._recipient_chat_id(msg),
                    )
                return
            if in_group:
                logger.warning(
                    "Standard-System command ignored in whale group: %r", cmd
                )
                return

        scaler = self.wallet_scaler
        if scaler is None:
            await self._dispatch_telegram("❌ wallet scaler not connected")
            return
        parts = text.split()
        cmd = parts[0].lower()

        # Admin RBAC gate: state-changing / sensitive commands are admin-only.
        if cmd in SENSITIVE_COMMANDS and not self._is_admin_msg(msg):
            logger.warning(
                "Unauthorized command %r from user %r (silently ignored)",
                cmd, self._sender_user_id(msg),
            )
            return
        if cmd == "/mode" and len(parts) >= 2:
            sub = parts[1].lower()
            try:
                if sub == "auto":
                    scaler.set_mode("AUTO_SCALE")
                elif sub == "usd" and len(parts) >= 3:
                    scaler.set_mode("MANUAL_USD", float(parts[2]))
                elif sub == "pct" and len(parts) >= 3:
                    scaler.set_mode("MANUAL_PCT", float(parts[2]))
                else:
                    await self._dispatch_telegram("usage: /mode auto | usd <$> | pct <pct>")
                    return
            except ValueError:
                await self._dispatch_telegram("usage: /mode auto | usd <$> | pct <pct>")
                return
            await self._dispatch_telegram(scaler.banner_line())
            return
        if cmd == "/floor" and len(parts) >= 2:
            try:
                scaler.set_floor(float(parts[1]))
            except ValueError:
                await self._dispatch_telegram("usage: /floor <pct 0-0.5>")
                return
            await self._dispatch_telegram(scaler.banner_line())
            return
        if cmd in ("/kings_on", "/kings_off"):
            from btc_edge.kings_picks.state import KINGS_PICKS_ACTIVE

            KINGS_PICKS_ACTIVE.set_active(cmd == "/kings_on")
            if self.kings_listener is not None:
                self.kings_listener.config.set("active", cmd == "/kings_on")
            status = (
                "👑 KingsPicks ARMED — 60% royal wager deploys on whale call "
                "(baseline preempts that 15m window only)"
                if KINGS_PICKS_ACTIVE.active
                else "🛑 KingsPicks OFF (kill-switch) — SHADOW / WATCH-ONLY, baseline runs normal"
            )
            await self._dispatch_telegram(status)
            return
        if cmd == "/kings_status":
            await self._dispatch_telegram(await self._kings_status_line())
            return
        if cmd == "/kings_set_channel" and len(parts) >= 2:
            await self._kings_set_channel(parts[1])
            return
        if cmd == "/kings_set_token" and len(parts) >= 2:
            await self._kings_set_token(parts[1], msg)
            return
        if cmd == "/kings_test_ping":
            await self._kings_test_ping()
            return
        if cmd == "/kings_alloc" and len(parts) >= 3:
            await self._kings_alloc(parts[1], parts[2])
            return
        if cmd == "/kings_simulate_call":
            mode = "standard"
            rest = parts[1:]
            if rest and rest[0].lower() in ("standard", "exp", "experimental"):
                mode = rest[0].lower()
                rest = rest[1:]
            sample = " ".join(rest).strip()
            await self._kings_simulate_call(sample or None, mode=mode)
            return
        if cmd == "/kings_grader":
            await self._kings_grader()
            return
        if cmd == "/kings_sound" and len(parts) >= 2:
            await self._kings_sound(parts[1])
            return
        if cmd == "/kings_backfill":
            await self._kings_backfill(parts[1] if len(parts) >= 2 else None)
            return
        if cmd == "/kings_exp_mode" and len(parts) >= 2:
            await self._kings_set_exp_mode(parts[1])
            return
        if cmd == "/brain_stats":
            await self._brain_stats()
            return
        if cmd in ("/force_digest", "/ledger_digest"):
            await self._force_digest()
            return
        if cmd == "/set_bankroll_band" and len(parts) >= 3:
            await self._set_bankroll_band(parts[1], parts[2])
            return
        # --- Partner (@knowthyself777) autonomous-trading control panel -----
        if cmd in ("/panel", "/partner", "/settings", "/start"):
            await self._partner_panel(msg)
            return
        if cmd in ("/on", "/off"):
            await self._partner_toggle(cmd == "/on", msg)
            return
        if cmd in ("/set_normal", "/set_exp"):
            await self._partner_set_alloc(cmd, parts, msg)
            return
        await self._dispatch_telegram(f"unknown command: {text}")

    # -- Partner control panel ------------------------------------------------

    @staticmethod
    def _sender_username(msg: Any) -> str | None:
        if not isinstance(msg, dict):
            return None
        return (msg.get("from") or {}).get("username")

    def _is_partner_msg(self, msg: Any) -> bool:
        from btc_edge.kings_picks.partner_control_panel import is_partner_user
        from btc_edge.kings_picks.partner_state import get_partner_state_store

        if not isinstance(msg, dict):
            return False
        uid = self._sender_user_id(msg)
        chat = msg.get("chat") or {}
        try:
            chat_id = int(chat.get("id"))
        except (TypeError, ValueError):
            return False
        if uid is None or chat.get("type") != "private" or chat_id != uid:
            return False
        store = get_partner_state_store()
        state = store.get()
        if state.user_id is not None:
            return uid == state.user_id and chat_id == state.chat_id
        if state.chat_id is not None and chat_id != state.chat_id:
            return False
        if not is_partner_user(uid, self._sender_username(msg)) or self._is_admin_msg(msg):
            return False
        return store.pin_identity(uid, chat_id)

    def _is_shipmate_static_msg(self, msg: Any) -> bool:
        """True for the STATIC Wallet-3 lane (``KALSHI_SHIPMATE_*``).

        Mirrors :meth:`_is_partner_msg`: only a private DM from the pinned
        ``@l1lmanss`` identity (pinned in ``shipmate_state``) qualifies, plus the
        admin — who may INSPECT the third wallet but never BINDS it (the admin
        is filtered out before ``pin_identity`` is called).
        """
        if not isinstance(msg, dict):
            return False
        uid = self._sender_user_id(msg)
        if uid is None:
            return False
        chat = msg.get("chat") or {}
        if chat.get("type") != "private":
            return False
        try:
            chat_id = int(chat.get("id"))
        except (TypeError, ValueError):
            return False
        if chat_id != uid:
            return False
        # The admin has its own role and its own panel; allow inspection only.
        if self._is_admin_msg(msg):
            return True
        try:
            from btc_edge.kings_picks.rbac import is_shipmate_user
            from btc_edge.kings_picks.shipmate_state import get_shipmate_state_store

            store = get_shipmate_state_store()
            state = store.get()
            if state.user_id is not None:
                return uid == state.user_id and chat_id == state.chat_id
            if state.chat_id is not None and chat_id != state.chat_id:
                return False
            if not is_shipmate_user(uid, self._sender_username(msg)):
                return False
            return store.pin_identity(uid, chat_id)
        except Exception as exc:  # noqa: BLE001 - never break the poll loop
            logger.warning("Shipmate static identity check failed: %s", exc)
            return False

    def _is_shipmate_msg(self, msg: Any) -> bool:
        """True when a DM comes from the SHIPMATE wallet or a Tier-3 member.

        Two independent registration paths are accepted so the STATIC third
        wallet and the DYNAMIC Tier-3 pool coexist without sharing state:

        * STATIC lane — ``@l1lmanss`` (``KALSHI_SHIPMATE_*`` in ``.env``) plus
          the admin, resolved by :meth:`_is_shipmate_static_msg`.
        * DYNAMIC lane — a community member who self-registered with ``/sync``
          in ``shipmate_vault``.
        """
        if not isinstance(msg, dict):
            return False
        if self._is_shipmate_static_msg(msg):
            return True
        uid = self._sender_user_id(msg)
        if uid is None or self._is_admin_msg(msg):
            return False
        chat = msg.get("chat") or {}
        if chat.get("type") != "private":
            return False
        try:
            if int(chat.get("id")) != int(uid):
                return False
        except (TypeError, ValueError):
            return False
        try:
            from btc_edge.shipmate_vault import get_shipmate_registry

            return get_shipmate_registry().get(int(uid)) is not None
        except Exception:  # noqa: BLE001 - a broken vault must fail closed
            return False

    def _is_kaidonno_msg(self, msg: Any) -> bool:
        """True when a private DM comes from the KAIDONNO wallet (@kaidonno).

        1:1 mirror of :meth:`_is_partner_msg`: only a private DM from the pinned
        (or pre-bound) ``@kaidonno`` identity qualifies, and the FIRST such DM
        pins ``chat_id`` in ``kaidonno_state`` so the bot can reply reliably from
        then on. The pre-bound numeric id (``rbac.KAIDONNO_USER_ID``) is accepted
        even before any username capture, so a str/int mismatch can never lock
        Kai out of his own console.
        """
        if not isinstance(msg, dict):
            return False
        uid = self._sender_user_id(msg)
        if uid is None or self._is_admin_msg(msg):
            return False
        chat = msg.get("chat") or {}
        if chat.get("type") != "private":
            return False
        try:
            chat_id = int(chat.get("id"))
        except (TypeError, ValueError):
            return False
        if chat_id != uid:
            return False
        try:
            from btc_edge.kings_picks.kaidonno_state import get_kaidonno_state_store

            store = get_kaidonno_state_store()
            state = store.get()
            if state.user_id is not None:
                return uid == state.user_id and chat_id == state.chat_id
            if state.chat_id is not None and chat_id != state.chat_id:
                return False
            if not _rbac.is_kaidonno_user(uid, self._sender_username(msg)):
                return False
            return store.pin_identity(uid, chat_id)
        except Exception as exc:  # noqa: BLE001 - never break the poll loop
            logger.warning("Kaidonno identity check failed: %s", exc)
            return False

    def _is_shipmate_full_msg(self, msg: Any) -> bool:
        """True when a private DM comes from a full-access tenant (@skubycx).

        Auth is strictly on the immutable numeric Telegram id
        (``rbac.SHIPMATE_FULL_USER_IDS``); the username is display-only and never
        trusted for auth, so a squatted handle can never impersonate a tenant.
        """
        if not isinstance(msg, dict):
            return False
        uid = self._sender_user_id(msg)
        if uid is None or self._is_admin_msg(msg):
            return False
        chat = msg.get("chat") or {}
        if chat.get("type") != "private":
            return False
        try:
            if int(chat.get("id")) != int(uid):
                return False
        except (TypeError, ValueError):
            return False
        return _rbac.is_shipmate_full_user(uid, self._sender_username(msg))

    async def _handle_shipmates(self, text: str, msg: Any = None) -> bool:
        """Route a message to the Tier-3 Shipmate control surface.

        Runs BEFORE the personal console so the group-leak guard wipes a pasted
        private key before any other handler can see it.
        """
        try:
            from btc_edge.kings_picks import shipmate_commands
        except Exception as exc:  # noqa: BLE001 - optional module must not break
            logger.warning("shipmate commands unavailable: %s", exc)
            return False
        uid, username, chat_id = self._msg_parts(msg)
        try:
            return await shipmate_commands.handle_shipmate_message(
                uid, username, chat_id, text, msg
            )
        except Exception as exc:  # noqa: BLE001 - never break the poll loop
            logger.warning("shipmate command dispatch failed: %s", exc)
            return False

    async def _partner_panel(self, msg: Any = None) -> None:
        """Send the partner's live control panel (partner + admin only)."""
        if not self._is_partner_msg(msg):
            logger.warning(
                "Partner panel denied for user %r", self._sender_user_id(msg)
            )
            return
        from btc_edge.kings_picks.partner_control_panel import build_live_partner_panel

        text, keyboard = await build_live_partner_panel()
        chat_id = str(msg["chat"]["id"])
        await self._dispatch_telegram(text, reply_markup=keyboard, recipient_chat_id=chat_id)

    async def _partner_toggle(self, enabled: bool, msg: Any = None) -> None:
        if not self._is_partner_msg(msg):
            logger.warning("Partner toggle denied for user %r", self._sender_user_id(msg))
            return
        from btc_edge.kings_picks.partner_state import update_partner_state

        state = update_partner_state(enabled=enabled)
        status = "🟢 AUTO-TRADING: ON" if state.enabled else "🔴 AUTO-TRADING: OFF"
        await self._dispatch_telegram(status, recipient_chat_id=str(msg["chat"]["id"]))

    async def _partner_set_alloc(self, cmd: str, parts: list[str], msg: Any = None) -> None:
        if not self._is_partner_msg(msg):
            logger.warning("Partner alloc denied for user %r", self._sender_user_id(msg))
            return
        recipient = str(msg["chat"]["id"])
        if len(parts) < 2:
            await self._dispatch_telegram(f"usage: {cmd} <pct 1-100>", recipient_chat_id=recipient)
            return
        try:
            pct = float(parts[1].strip().rstrip("%"))
        except ValueError:
            await self._dispatch_telegram(f"usage: {cmd} <pct 1-100>", recipient_chat_id=recipient)
            return
        if pct > 1.0:  # accept 40 as 40%
            pct /= 100.0
        if not (0.01 <= pct <= 1.0):
            await self._dispatch_telegram(f"usage: {cmd} <pct 1-100>", recipient_chat_id=recipient)
            return
        from btc_edge.kings_picks.partner_state import update_partner_state

        if cmd == "/set_normal":
            update_partner_state(normal_alloc_pct=pct)
            label = "Normal / Bomb"
        else:
            update_partner_state(experimental_alloc_pct=pct)
            label = "Experimental"
        await self._dispatch_telegram(f"✅ {label} allocation: {pct * 100:.0f}%", recipient_chat_id=recipient)

    async def _shipmate_panel(self, msg: Any = None) -> None:
        """Send the SHIPMATE wallet's live control panel (shipmate + admin).

        STATIC-only: the panel renders Wallet 3's ``shipmate_state``, so the
        dynamic Tier-3 vault path must not reach it.
        """
        if not self._is_shipmate_static_msg(msg):
            logger.warning(
                "Shipmate panel denied for user %r", self._sender_user_id(msg)
            )
            return
        from btc_edge.kings_picks.shipmate_control_panel import (
            build_live_shipmate_panel,
        )

        text, keyboard = await build_live_shipmate_panel()
        chat_id = str(msg["chat"]["id"])
        await self._dispatch_telegram(
            text, reply_markup=keyboard, recipient_chat_id=chat_id
        )

    async def _shipmate_toggle(self, enabled: bool, msg: Any = None) -> None:
        if not self._is_shipmate_static_msg(msg):
            logger.warning("Shipmate toggle denied for user %r", self._sender_user_id(msg))
            return
        from btc_edge.kings_picks.shipmate_state import update_shipmate_state

        state = update_shipmate_state(enabled=enabled)
        status = "🟢 AUTO-TRADING: ON" if state.enabled else "🔴 AUTO-TRADING: OFF"
        await self._dispatch_telegram(status, recipient_chat_id=str(msg["chat"]["id"]))

    async def _shipmate_set_alloc(self, cmd: str, parts: list[str], msg: Any = None) -> None:
        """Set the SHIPMATE wallet's Normal or Experimental allocation.

        ``/shipmate_set_normal`` and ``/shipmate_set_exp`` are the canonical
        spellings; the shorter ``/shipmate_normal`` / ``/shipmate_exp`` aliases
        are accepted so the third wallet mirrors the partner's ergonomics.
        """
        if not self._is_shipmate_static_msg(msg):
            logger.warning("Shipmate alloc denied for user %r", self._sender_user_id(msg))
            return
        recipient = str(msg["chat"]["id"])
        if len(parts) < 2:
            await self._dispatch_telegram(
                f"usage: {cmd} <pct 1-100>", recipient_chat_id=recipient
            )
            return
        try:
            pct = float(parts[1].strip().rstrip("%"))
        except ValueError:
            await self._dispatch_telegram(
                f"usage: {cmd} <pct 1-100>", recipient_chat_id=recipient
            )
            return
        if pct > 1.0:  # accept 40 as 40%
            pct /= 100.0
        if not (0.01 <= pct <= 1.0):
            await self._dispatch_telegram(
                f"usage: {cmd} <pct 1-100>", recipient_chat_id=recipient
            )
            return
        from btc_edge.kings_picks.shipmate_state import update_shipmate_state

        if cmd in ("/shipmate_set_normal", "/shipmate_normal"):
            update_shipmate_state(normal_alloc_pct=pct)
            label = "Normal / Bomb"
        else:
            update_shipmate_state(experimental_alloc_pct=pct)
            label = "Experimental"
        await self._dispatch_telegram(
            f"✅ {label} allocation: {pct * 100:.0f}%", recipient_chat_id=recipient
        )

    async def _brain_stats(self) -> None:
        """Admin-only: dump the learned Kings Court signature (DM-routed)."""
        brain = getattr(self, "kings_brain", None)
        if brain is None:
            await self._dispatch_admin_dm("KingsShadowBrain not armed (restart engine)")
            return
        from multi_asset_scanner_and_brain import KnightsLedgerReverseLearner

        learner = KnightsLedgerReverseLearner(brain)
        per_asset = learner.run_learning_cycle()
        lines = ["🧠 Learned Kings Court Signature:"]
        for asset in ("BTC", "ETH", "SOL"):
            s = per_asset.get(asset, {})
            band = s.get("optimal_entry_cents_band") or "N/A"
            scale = s.get("optimal_scale_out_cents")
            scale_s = f"{scale:.0f}c" if scale is not None else "N/A"
            slip = s.get("whale_slippage_cents")
            slip_s = f"{slip:.1f}c" if slip is not None else "N/A"
            lines.append(f"- {asset}: entry {band} | scale-out {scale_s} | slippage {slip_s}")
        # Altcoin (ETH/SOL) calibration + entry-guard runtime diagnostic.
        w_book = getattr(self.state, "altcoin_w_book", 0.0) if self.state is not None else 0.0
        blocked = getattr(self.state, "altcoin_blocked", {}) if self.state is not None else {}
        lines.append(
            f"🛡️ ALT GUARD: w_book={w_book:.2f} | Blocked 24h: {blocked.get('blocked', 0)} "
            f"(Late Longshots: {blocked.get('late_longshot', 0)}, "
            f"Overconfident: {blocked.get('overconfident', 0)})"
        )
        await self._dispatch_admin_dm("\n".join(lines))

    async def _force_digest(self) -> None:
        """Admin-only: force the daily learner digest to the btc15 group."""
        brain = getattr(self, "kings_brain", None)
        if brain is None:
            await self._dispatch_admin_dm("KingsShadowBrain not armed (restart engine)")
            return
        from multi_asset_scanner_and_brain import DailyLearnerTelegramReporter

        reporter = DailyLearnerTelegramReporter(brain, chat_id=-1004487238478)
        await reporter.send_digest()

    async def _set_bankroll_band(self, min_raw: str, max_raw: str) -> None:
        """Admin-only: set the 20%-30% bankroll concentration band."""
        try:
            mn = float(min_raw)
            mx = float(max_raw)
        except ValueError:
            await self._dispatch_admin_dm("usage: /set_bankroll_band <min_pct> <max_pct>")
            return
        if not (0.0 < mn < mx <= 1.0):
            await self._dispatch_admin_dm("bankroll band must satisfy 0 < min < max <= 1.0")
            return
        from multi_asset_scanner_and_brain import KnightsBankrollAllocator

        KnightsBankrollAllocator.MIN_ACTIVE_ALLOCATION_PCT = mn
        KnightsBankrollAllocator.MAX_ACTIVE_ALLOCATION_PCT = mx
        await self._dispatch_admin_dm(f"💰 Bankroll band -> {mn:.0%}–{mx:.0%}")

    async def _kings_status_line(self) -> str:
        k = self.kings_listener
        if k is None:
            return "KingsPicks not started (no pinger)"
        r = k.status_report()
        return (
            f"KingsPicks: {r['status']} | {r['mode']} | "
            f"heartbeat {r['heartbeat_age_seconds']}s ago | "
            f"last_msg {r['last_message_id']} | calls {r['calls_logged']}"
        )

    async def _dispatch_admin_dm(self, text: str) -> None:
        """Route a message strictly to the operator DM (sensitive output only)."""
        original = self.chat_id
        self.chat_id = str(self.admin_user_id)
        try:
            await self._dispatch_telegram(text)
        finally:
            self.chat_id = original

    async def _kings_set_channel(self, raw: str) -> None:
        try:
            cid = int(raw)
        except ValueError:
            await self._dispatch_admin_dm("usage: /kings_set_channel <channel_id>")
            return
        k = self.kings_listener
        if k is None:
            await self._dispatch_admin_dm("KingsPicks not started")
            return
        k.config.set("channel_id", cid)
        # Config output is sensitive -> DM the admin, never echo to the group.
        await self._dispatch_admin_dm(f"KingsPicks channel -> {cid} (pinger hot-reloading)")

    async def _kings_set_token(self, token: str, msg: Any) -> None:
        k = self.kings_listener
        if k is None:
            await self._dispatch_admin_dm("KingsPicks not started")
            return
        k.config.set("discord_token", token.strip())
        if msg is not None:
            chat_id = str((msg.get("chat") or {}).get("id") or "")
            mid = msg.get("message_id")
            if chat_id and mid:
                await self._delete_message(chat_id, mid)
        # Token confirmation is sensitive -> DM the admin, never echo to the group.
        await self._dispatch_admin_dm("KingsPicks token saved — pinger restarting")

    async def _kings_test_ping(self) -> None:
        k = self.kings_listener
        if k is None:
            await self._dispatch_telegram("KingsPicks not started")
            return
        results = await k.test_ping()
        if not results:
            await self._dispatch_telegram("No messages fetched (check token / channel)")
            return
        lines = [f"KingsPicks test ping ({len(results)} recent msgs):"]
        for r in results:
            lines.append(f"- {r['parsed_side'] or '?'} strike {r['strike'] or '?'} | {r['link']}")
            lines.append(f"  {r['text']}")
        await self._dispatch_telegram("\n".join(lines))

    async def _kings_alloc(self, baseline_max_raw: str, kings_raw: str) -> None:
        try:
            baseline_max = float(baseline_max_raw)
            kings_pct = float(kings_raw)
        except ValueError:
            await self._dispatch_telegram(
                "usage: /kings_alloc <baseline_max_pct> <kings_pct>  e.g. /kings_alloc 0.20 0.60"
            )
            return
        if not (0.0 < baseline_max <= 0.5):
            await self._dispatch_telegram("baseline_max_pct must be in (0, 0.5]")
            return
        if not (0.0 < kings_pct <= 1.0):
            await self._dispatch_telegram("kings_pct must be in (0, 1.0]")
            return
        from btc_edge.kings_picks.state import get_kings_config

        cfg = get_kings_config()
        cfg.set("baseline_max_pct", baseline_max)
        cfg.set("kings_alloc_pct", kings_pct)
        await self._dispatch_telegram(
            f"👑 KingsPicks allocation updated — baseline max {baseline_max:.0%}, "
            f"royal wager {kings_pct:.0%} of equity"
        )

    async def _kings_simulate_call(self, sample: str | None, *, mode: str = "standard") -> None:
        # EXPERIMENTAL mode fires the Dropped Bomb snippet + experimental banner.
        if mode in ("exp", "experimental"):
            await self._kings_simulate_experimental(sample)
            return
        k = self.kings_listener
        if k is None:
            await self._dispatch_telegram("KingsPicks not started (no pinger)")
            return
        text = sample or "BTC 15m YES above $95,000 max 55c"
        result = await k.simulate_call(text)
        if result.get("status") == "error" and "unparseable" in str(result.get("error", "")):
            await self._dispatch_telegram(f"⚠️ KingsPicks dry-run: unparseable sample {text!r}")
            return
        bounce = "✅" if result.get("auto_bounced") else "❌"
        lines = [
            "👑 KingsPicks DRY-RUN complete (no order transmitted):",
            f"  📜 Contract: {result.get('ticker')}",
            f"  💰 60% Royal Wager: ${result.get('wager_usd', 0):.2f} "
            f"({result.get('contracts', 0)} contracts @ {int(round(float(result.get('price', 0)) * 100))}¢)",
            f"  💵 Live Equity: ${result.get('equity_usd', 0):.2f}",
            f"  ⚙️ Baseline Cap: {result.get('baseline_min_pct', 0.10):.0%}–"
            f"{result.get('baseline_max_pct', 0.20):.0%}",
            f"  🔄 Preemption Bounce: PREEMPTED={result.get('preempted_now')} "
            f"auto-bounce={bounce}",
            f"  ✅ Pipeline Status: {result.get('status')}",
        ]
        await self._dispatch_telegram("\n".join(lines))

    async def _kings_grader(self) -> None:
        k = self.kings_listener
        if k is None:
            await self._dispatch_telegram("KingsPicks not started (no pinger)")
            return
        s = k.grader.stats()
        wr = f"{s['win_rate']:.0%}" if s.get("win_rate") is not None else "—"
        lines = [
            "👑 KingsPicks Grader (independent performance):",
            f"  📡 Total calls logged: {s['total_calls']}",
            f"  ⚖️ Graded / settled: {s['graded']}",
            f"  ✅ Wins: {s['wins']}  ❌ Losses: {s['losses']}  🎯 Win rate: {wr}",
            f"  💰 Realized PnL: ${s['realized_pnl_usd']:.2f}",
            f"  📦 Executed trades: {s['executed_trades']} "
            f"({s['executed_contracts']} contracts, ${s['executed_notional_usd']:.2f} notional)",
            f"  ⏳ Open (awaiting settle): {s['open_trades']}",
        ]
        await self._dispatch_telegram("\n".join(lines))

    async def _kings_sound(self, arg: str) -> None:
        k = self.kings_listener
        if k is None:
            await self._dispatch_telegram("KingsPicks not started (no pinger)")
            return
        val = arg.strip().lower()
        if val in ("on", "true", "1", "yes"):
            k.config.set("sound_enabled", True)
            await self._dispatch_telegram("🔊 KingsPicks whale sound: ON 🤑")
        elif val in ("off", "false", "0", "no"):
            k.config.set("sound_enabled", False)
            await self._dispatch_telegram("🔇 KingsPicks whale sound: OFF")
        else:
            await self._dispatch_telegram("usage: /kings_sound on|off")

    async def _kings_set_exp_mode(self, arg: str) -> None:
        from btc_edge.kings_picks.state import get_kings_config

        val = arg.strip().lower()
        if val not in ("shadow", "micro", "off"):
            await self._dispatch_telegram("usage: /kings_exp_mode <shadow|micro|off>")
            return
        cfg = get_kings_config()
        cfg.set("exp_mode", val)
        await self._dispatch_telegram(
            f"🧪 KingsPicks experimental gate -> {val.upper()} "
            f"(exp micro-allocation {cfg.exp_alloc_pct:.0%} of equity when 'micro')"
        )

    async def _kings_simulate_experimental(self, sample: str | None) -> None:
        from btc_edge.execution.alerts import TelegramAlerter
        from btc_edge.kings_picks.audit import WhaleAlphaLogger
        from btc_edge.kings_picks.bomb import DroppedBombSender
        from btc_edge.kings_picks.signal_parser import KingsSignal, parse_kings_signal
        from btc_edge.kings_picks.state import get_kings_config

        text = (sample or "").strip() or "BTC 15m YES above $95,000 max 55c (exp)"
        signal = parse_kings_signal(text) or KingsSignal(side="yes", raw_text=text)
        signal.call_tier = "EXPERIMENTAL"

        ticker = "KXBTC15M-EXPERIMENTAL"
        if self.kings_listener is not None:
            resolved = await self.kings_listener._resolve_ticker()
            ticker = resolved or ticker

        entry_cents = int(round((signal.max_entry_price or 0.22) * 100))
        window = "hourly" if signal.contract_type in ("60m", "hourly") else "15m"
        cfg = get_kings_config()
        alloc_pct = cfg.exp_alloc_pct * 100.0
        deep_link = f"https://kalshi.com/markets/{ticker.lower()}"

        alerter = TelegramAlerter(
            self.bot_token, chat_id=self.chat_id, admin_user_id=self.admin_user_id
        )
        sender = DroppedBombSender(
            send_text=self._dispatch_telegram,
            send_audio=lambda p: alerter.send_audio(p),
            send_voice=lambda p: alerter.send_voice(p),
        )
        await sender.deliver(signal, ticker, entry_cents, window, cfg.exp_mode, alloc_pct, deep_link)

        # Isolated SQLite tracking: EXPERIMENTAL calls never pollute STANDARD win-rate
        # calibration (separate call_tier bucket in the audit ledger).
        audit = WhaleAlphaLogger()
        try:
            audit.log_signal(signal, outcome="shadow", call_tier="EXPERIMENTAL")
        finally:
            audit.close()
        await self._dispatch_telegram(
            "🧪 Experimental call logged to isolated bucket "
            f"(call_tier=EXPERIMENTAL, gate={cfg.exp_mode.upper()})"
        )

    async def _kings_backfill(self, count_raw: str | None) -> None:
        import asyncio

        brain = getattr(self, "kings_brain", None)
        if brain is None:
            await self._dispatch_telegram("KingsShadowBrain not armed (restart engine)")
            return
        cfg = self.kings_listener.config if self.kings_listener else None
        token = cfg.discord_token if cfg else ""
        channel = str(cfg.channel_id) if cfg else ""
        if not token or not channel:
            await self._dispatch_telegram(
                "No Discord token/channel configured (/kings_set_token + /kings_set_channel)"
            )
            return
        try:
            count = int(count_raw) if count_raw else 500
        except ValueError:
            await self._dispatch_telegram("usage: /kings_backfill [count]")
            return
        await self._dispatch_telegram(
            f"⏳ Backfilling last {count} #knigts-calls messages (rate-limit safe)..."
        )
        try:
            result = await asyncio.to_thread(
                brain.backfill_and_grade, channel, token, False, count
            )
        except Exception as exc:  # noqa: BLE001
            await self._dispatch_telegram(f"Backfill failed: {exc}")
            return
        if result.get("fetched", 0) == 0:
            await self._dispatch_telegram("No parsable whale calls found in that history window")
            return
        report = brain.analyze_and_reverse_engineer_algo("BTC")
        lines = [
            "🧠 KingsShadowBrain Backfill Report",
            f"📥 Fetched {result['fetched']} | ⚖️ Graded {result['graded']} | "
            f"⏳ Unresolved {result.get('unresolved', 0)} | ⚠️ Skipped {result.get('skipped', 0)}",
        ]
        if report.get("total_graded"):
            sig = report["inferred_algo_signature"]
            lines += [
                f"🏆 W {report['wins']} / L {report['losses']} "
                f"({report['win_rate_pct']}%) | Exp {report['expectancy_cents_per_contract']:+.2f}c",
                f"🧬 Archetype: {sig['detected_archetype']}",
                f"📈 WR w/ mom {sig['win_rate_with_momentum_pct']}% vs "
                f"against {sig['win_rate_against_momentum_pct']}%",
                f"🎯 Best window bucket: {report['best_window_bucket']}",
                f"🚦 Gate: {sig['recommended_model_gate']}",
            ]
        else:
            lines.append("⚠️ No settled outcomes graded yet (windows still open or candles unavailable).")
        await self._dispatch_telegram("\n".join(lines))

    async def _delete_message(self, chat_id: str, message_id: Any) -> None:
        import httpx

        url = f"https://api.telegram.org/bot{self.bot_token}/deleteMessage"
        try:
            async with httpx.AsyncClient(timeout=10.0) as client:
                await client.post(url, json={"chat_id": chat_id, "message_id": message_id})
        except Exception as exc:  # noqa: BLE001
            logger.warning("kings token message delete failed: %s", exc)

    def _whale_group_snapshot(self) -> dict[str, Any]:
        """Whale-scope data snapshot for the group assistant (scorecard + wallets).

        Deliberately excludes every Standard-System field (regime, model_prob,
        kill_switch, open_positions, wallet_scaler, ...) so nothing leaks into
        ``-1004487238478`` even when the assistant paraphrases the payload.
        """
        snap: dict[str, Any] = {"scorecard": "", "wallets": {}}
        try:
            from btc_edge.kings_picks.wallet_store import (
                dual_scorecard_text,
                get_wallet_config_store,
            )

            snap["scorecard"] = dual_scorecard_text()
            snap["wallets"] = {
                cfg.account_key: cfg.summary()
                for cfg in get_wallet_config_store().list_all()
            }
        except Exception as exc:  # noqa: BLE001 - a reply must always render
            logger.warning("whale group snapshot failed: %s", exc)
        return snap

    async def _handle_whale_group_message(self, text: str, msg: Any = None) -> None:
        """Scoped whale-channel assistant — only whale calls / scorecard / wallet.

        A non-whale question gets a deterministic, in-scope refusal; a whale
        question is answered by Ollama with :data:`WHALE_GROUP_SYSTEM_PROMPT`
        and the reply is forced through ``wallet_scope_text`` so the outbound
        guard never lets Standard-System chatter into the group.
        """
        from btc_edge.kings_picks import wallet_panel as wallet_ui
        from btc_edge.telegram_routing import whale_scope_allowed

        recipient = self._recipient_chat_id(msg)
        if not whale_scope_allowed(text):
            await self._dispatch_telegram(
                "🐋 Whale personalization\nThis channel is for THE BLACK PEARL whale "
                "calls, live scorecards and wallet personalization only. Use "
                "/wallet, /scorecard or /dunecalls.",
                recipient_chat_id=recipient,
            )
            return
        self.stats["user_queries"] += 1
        snap = self._whale_group_snapshot()
        fallback = "Whale personalization\n" + str(snap.get("scorecard") or "")
        user_content = json.dumps(
            {"question": text, "whale": snap}, default=str
        )[:1200]
        reply, _used = await self._chat(
            user_content, fallback, WHALE_GROUP_SYSTEM_PROMPT
        )
        await self._dispatch_telegram(
            wallet_ui.wallet_scope_text(reply or fallback),
            recipient_chat_id=recipient,
        )

    async def _handle_personal_console(self, text: str, msg: Any = None) -> bool:
        """Route a message to the Personal Whale Control Center console.

        The console owns ``/wallet /lock /std /exp /longshot /bot /showcase /help
        /start`` plus the plain-English settings parser. It runs BEFORE the desk
        narrator so a personal DM never falls through to the Standard-System
        reply path. Returns ``True`` when the console consumed the message.

        Identity is resolved by the agent first (so the partner-pinning firewall
        in :meth:`_authorized_identity` always runs) and passed down, which means
        the console never widens access on its own.
        """
        try:
            from btc_edge.kings_picks import personal_dm_console as console
        except Exception as exc:  # noqa: BLE001 - optional module must never break the loop
            logger.warning("personal console unavailable: %s", exc)
            return False
        uid, username, chat_id = self._msg_parts(msg)
        identity = self._authorized_identity(uid, username, chat_id)
        if not _rbac.can_use_whale(identity):
            return False
        try:
            return await console.handle_message(
                uid, username, chat_id, text, identity=identity,
                chat_type=self._msg_chat_type(msg),
            )
        except Exception as exc:  # noqa: BLE001 - never break the poll loop
            logger.warning("personal console dispatch failed: %s", exc)
            return False

    async def _handle_user_message(self, text: str, msg: Any = None) -> None:
        """Answer an operator question with a data-backed Ollama reply."""
        text = text.strip()
        # TIER-3 SHIPMATE CONTROL SURFACE. Runs FIRST so the group-leak guard
        # wipes a pasted private key before any other handler can see it.
        if await self._handle_shipmates(text, msg):
            return
        # Personal Whale Control Center owns its own command surface + the
        # plain-English settings parser. It must run first, in DM and in group.
        if await self._handle_personal_console(text, msg):
            return
        if text.startswith("/"):
            await self._handle_command(text, msg)
            return
        # The whale group is a hard-scoped channel — never run the desk narrator
        # there. Route it through the whale-only assistant instead.
        if self._is_whale_group_msg(msg):
            await self._handle_whale_group_message(text, msg)
            return
        self.stats["user_queries"] += 1
        snap = self._snapshot_state()
        recent = [
            {k: v for k, v in ev.items() if k != "message"}
            for ev in list(self._history)[-4:]
        ]
        telemetry = {"question": text, "state": snap, "recent_events": recent}
        # Cap the prompt to fit the 512-token context window shared with the gate.
        user_content = json.dumps(telemetry, default=str)[:1200]
        # NEVER leak internal state: the fallback is a clean line — the raw
        # ``state={...}`` snapshot must not be echoed into any chat.
        fallback = (
            "The desk narrator is offline right now — use /status, /wallet or "
            "/scorecard for a live readout."
        )
        reply, _used = await self._chat(user_content, fallback)
        if reply:
            await self._dispatch_telegram(ollama_label(reply))


def build_desk_agent(
    settings: Any = None, state: Any = None, snapshot_fn: Any = None
) -> AutonomousDeskAgent:
    """Construct the desk agent from settings + env (mirrors ``build_ollama_gate``)."""
    return AutonomousDeskAgent(settings=settings, state=state, snapshot_fn=snapshot_fn)




