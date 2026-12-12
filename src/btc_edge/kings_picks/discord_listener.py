"""24/7 whale listener for the ``#knights-calls`` channel — BRIDGE-ONLY by default.

**Default (safe) mode — passive bridge:** Python makes **zero** requests to
``discord.com``. New whale messages are received from the local Firefox DOM bridge
on ``http://127.0.0.1:4555/discord-signal`` (a Tampermonkey userscript reads the
already-rendered Discord tab and forwards new messages over localhost). Pinging
``discord.com/api`` directly from Python got the previous account suspended, so
that path is hard-disabled unless ``use_direct_discord_token`` is explicitly True.

A "new calls only" gate rejects anything older than ``max_age_seconds`` (default
90s), so refreshing the Discord tab never replays the historical whale book. The
gate deliberately does **not** use the listener start time as a floor: a 15-minute
Kalshi contract cannot afford to lose a 45-second-old call just because the engine
was restarted moments ago. Replay protection comes from *persisted* deduplication
instead — every claimed ``message_id`` is recorded in SQLite
(``bridge_seen_ids``) so the same DOM message can never execute twice, even across
a restart. The last-seen message id is also mirrored to
``data/kings_picks_last_seen.json`` for backwards compatibility.

Every accepted message is parsed, enriched with the live BTC spot + the active
KXBTC15M ticker, logged to ``WhaleAlphaLogger``, and pushed to Telegram with a
clickable Kalshi link + one-tap bet button. When ``KINGS_PICKS_ACTIVE`` is set the
signal is also executed; otherwise it is logged in SHADOW / WATCH-ONLY mode.

BRANDING: All outgoing Telegram alerts use the THE BLACK PEARL brand name.
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import logging
import re
import time
from collections.abc import Awaitable, Callable
from pathlib import Path
from typing import Any

import aiohttp
import aiohttp.web

from btc_edge.bridge_guard import BridgeGuard, GuardConfig
from btc_edge.kings_picks.audit import WhaleAlphaLogger
from btc_edge.kings_picks.bomb import experimental_bomb_banner
from btc_edge.kings_picks.bridge_seen import SeenIdStore
from btc_edge.kings_picks.contract_resolver import (
    SOURCE_NONE,
    LiveContractResolution,
    build_strike_selector_buttons,
    format_strike_selector_message,
    resolve_live_kalshi_contract,
    selector_call_id,
    selector_payload,
)
from btc_edge.kings_picks.dual_executor import FORCE_CALLBACK_PREFIX
from btc_edge.kings_picks.links import (
    dual_execution_receipt,
    dunecalls_vault_card,
    execution_failures,
    format_exit_receipt,
    format_group_roster,
    kalshi_buttons,
    kalshi_market_link,
    manual_pick_buttons,
    royal_buttons,
    royal_whale_alert,
    short_order_id,
    signal_summary,
)
from btc_edge.kings_picks.longshot_arbiter import (
    classify_call_family,
    family_alloc_pct,
)
from btc_edge.kings_picks.opsec_formatter import (
    deterministic_tactical_blurb,
    format_caution_banner,
    format_extra_call_block,
    generate_ollama_blurb,
    html_safe_text,
    sanitize_outbound_text,
    should_show_caution,
)
from btc_edge.kings_picks.signal_parser import (
    ACTION_EXIT,
    ACTION_OPEN,
    KingsSignal,
    classify_call_tier,
    clean_whale_text,
    parse_kings_signal,
)
from btc_edge.kings_picks.sound import play_call_sound
from btc_edge.kings_picks.state import (
    KINGS_PICKS_ACTIVE,
    KINGS_PREEMPTION,
    KingsPicksConfig,
    get_kings_config,
)
from btc_edge.kings_picks.wallet_store import (
    ADMIN_ACCOUNT_KEY,
    make_call_id,
    whale_hourly_enabled,
)
from btc_edge.kings_picks.whale_grader import (
    format_showcase_only,
    format_whale_grader_showcase_card,
)

#: Full-tier tenant account key (tenant-vault-backed). Mirrors ``dual_executor``.
SKUBCYCX_ACCOUNT_KEY = "USER_6141174343"

logger = logging.getLogger(__name__)

# --- Discord primary-calls mirror (presentation only; no trading effect) -----
DISCORD_STATUS_LIVE = "⚡ **Auto-fired by the fleet** — match the rate on Kalshi"
DISCORD_STATUS_1H_OFF = "⏸️ **1H lane off** — not auto-traded; manual pick only"
DISCORD_STATUS_HELD = "⏳ **Held** — strike being confirmed before any order"
DISCORD_STATUS_SHADOW = "👀 **Shadow / watch only**"


def discord_whale_event_key(mid: Any, tg_message_id: Any = None, signal: Any = None) -> str:
    """Stable ``live_calls`` key: the upstream call id (same id the bridge claims)."""
    if mid:
        return f"whale:{mid}"
    if tg_message_id:
        return f"whale:tg:{tg_message_id}"
    basis = f"{getattr(signal, 'ticker', '')}|{getattr(signal, 'side', '')}|{int(time.time() // 60)}"
    return "whale:h:" + basis


def _discord_whale_call(signal: Any, ticker: Any, spot: Any, mid: Any, tg_message_id: Any,
                        *, status: str, call_tier: str = "STANDARD") -> None:
    """Fire-and-forget a primary-calls card. Never raises, never awaits Discord."""
    try:
        from btc_edge.discord_cards import whale_call_embed
        from btc_edge.discord_streams import STREAM_LIVE_CALLS, publish

        embed = whale_call_embed(
            ticker=str(ticker or ""), side=str(getattr(signal, "side", "") or "yes"),
            max_entry=getattr(signal, "max_entry_price", None),
            asset=str(getattr(signal, "asset", "") or "BTC"), url=getattr(signal, "url", None),
            conviction=getattr(signal, "conviction", None), spot=spot,
            strike=getattr(signal, "strike_price", None), status=status, call_tier=call_tier,
        )
        publish(STREAM_LIVE_CALLS, discord_whale_event_key(mid, tg_message_id, signal), embed)
    except Exception as exc:  # noqa: BLE001 - Discord must never break a call
        logger.debug("kings listener: discord call mirror failed: %s", exc)


def _discord_whale_exit(signal: Any, mid: Any) -> None:
    try:
        from btc_edge.discord_cards import whale_exit_embed
        from btc_edge.discord_streams import STREAM_LIVE_CALLS, publish

        entry = _entry_band_text(getattr(signal, "raw_text", ""))
        embed = whale_exit_embed(
            side=str(getattr(signal, "side", "") or "yes"), exit_mode=getattr(signal, "exit_mode", None),
            exit_lo=getattr(signal, "exit_price_lo", None), exit_hi=getattr(signal, "exit_price_hi", None),
            entry=entry, ticker=getattr(signal, "ticker", None),
            asset=str(getattr(signal, "asset", "") or "BTC"),
            contract_type=str(getattr(signal, "contract_type", "") or "15m"),
            band_text=_exit_band_text(getattr(signal, "raw_text", "")),
        )
        key = f"whale_exit:{mid}" if mid else "whale_exit:h:" + str(int(time.time() // 60))
        publish(STREAM_LIVE_CALLS, key, embed)
    except Exception as exc:  # noqa: BLE001
        logger.debug("kings listener: discord exit mirror failed: %s", exc)


def _entry_band_text(raw: Any) -> str:
    """Only the parsed ``Entry: 60-65¢`` band (never the raw call text)."""
    m = re.search(r"Entry:\s*(\d{1,2})\s*-\s*(\d{1,2})\s*¢", str(raw or ""))
    return f"{m.group(1)}-{m.group(2)}¢" if m else ""


def _exit_band_text(raw: Any) -> str:
    """Only the parsed ``Exit: 25-30¢`` band (never the raw call text)."""
    m = re.search(r"Exit:\s*(\d{1,2})\s*-\s*(\d{1,2})\s*¢", str(raw or ""))
    return f"{m.group(1)}-{m.group(2)}¢" if m else ""

DISCORD_API = "https://discord.com/api/v10"
DISCORD_GATEWAY = "wss://gateway.discord.gg/?v=10&encoding=json"
REST_POLL_SECONDS = 0.5
HTTP_BRIDGE_PORT = 4555

# Discord snowflake epoch (2015-01-01T00:00:00Z) in ms. Every message id encodes
# its creation time as ``(id >> 22) + DISCORD_EPOCH_MS`` so we can reject stale
# DOM replays without trusting the browser's clock.
DISCORD_EPOCH_MS = 1420070400000
# 3 minutes. A 15-minute Kalshi contract cannot afford to lose a signal that
# arrived while the engine was rebooting: the 90s gate dropped calls posted
# 91-180s before a restart finished. The time floor is now WIDE and replay
# protection comes from the persisted ``discord_message_id`` claim in the SQLite
# ``kings_signals`` table — an id claim is exact, a time floor only guesses.
BRIDGE_MAX_AGE_SECONDS = 120.0
BRIDGE_STATUS = "BRIDGE_LISTENING (PORT 4555 - SAFE PASSIVE MODE)"
DEFAULT_LAST_SEEN_PATH = "data/kings_picks_last_seen.json"

SendFn = Callable[[str, dict | None], Awaitable[Any]]

# Secondary-strike markers. A message that flags an EXTRA CALL / bonus play gets
# its own separated high-visibility block instead of being buried in the prose.
_EXTRA_CALL_RE = re.compile(
    r"\b(?:extra\s+call|bonus\s+(?:play|call|pick)|secondary\s+(?:strike|call|play)"
    r"|second\s+(?:call|strike|play)|also\s+play(?:ing)?)\b",
    re.IGNORECASE,
)


_HOURLY_CONTRACT_TYPES: frozenset[str] = frozenset({"60m", "hourly", "1h", "60 min"})


def _is_hourly_contract(signal: KingsSignal | None) -> bool:
    """True when the whale called an HOURLY (60m/1h) contract, not a 15m one.

    TICKER-MAPPER FIX: the listener used to fall back to the current
    ``KXBTC15M`` 15-minute window for EVERY call, so a 60m Whale Call was
    executed against a 15-minute ticker — the wrong contract, wrong strike and
    wrong settlement time. The timeframe on the parsed signal now decides which
    series the fallback ticker is resolved from.
    """
    kind = str(getattr(signal, "contract_type", "") or "").strip().lower()
    return kind in _HOURLY_CONTRACT_TYPES


#: Exact phrases in the raw whale text that mark an HOURLY market.
_HOURLY_TEXT_MARKERS: tuple[str, ...] = (
    "hourly market",
    "hourly btc",
    "60m market",
    "1h market",
)


def _is_hourly_whale_call(signal: KingsSignal | None, ticker: Any = None) -> bool:
    """True when the whale call targets an HOURLY contract.

    🕒 1H WHALE GATE detection — any hit wins:
      1. ``signal.contract_type`` in {60m, hourly, 1h, 60 min} (:func:`_is_hourly_contract`)
      2. ``"KXBTCD"`` (or another hourly series prefix) inside the ticker
      3. an explicit "Hourly market" phrase in the raw whale text
    """
    if _is_hourly_contract(signal):
        return True
    text = str(ticker or getattr(signal, "ticker", "") or "").strip().upper()
    if text and "KXBTCD" in text:
        return True
    raw = str(getattr(signal, "raw_text", "") or "").lower()
    return any(marker in raw for marker in _HOURLY_TEXT_MARKERS)


def _hourly_whale_enabled() -> bool:
    """True only when the operator has ARMED 🕒 WHALE 1H CALLS (fails closed)."""
    try:
        return bool(whale_hourly_enabled())
    except Exception as exc:  # noqa: BLE001 - a gate must never crash the bridge
        logger.warning("kings listener: hourly toggle read failed: %s", exc)
        return False


def _strike_label(signal: KingsSignal) -> str:
    """Human strike label for the tactical blurb (``$75,699.99`` or ``15m``)."""
    raw = getattr(signal, "strike_price", None)
    try:
        strike = float(raw) if raw is not None else None
    except (TypeError, ValueError):
        strike = None
    if strike is not None and strike > 0:
        return f"${strike:,.2f}"
    return str(getattr(signal, "contract_type", "") or "15m").strip() or "15m"


def _entry_cents_of(signal: KingsSignal, outcome: Any = None) -> int:
    """Best entry price in cents: the actual fill when known, else the whale cap."""
    if isinstance(outcome, dict):
        for key in ("price", "fill_price"):
            try:
                value = float(outcome.get(key))
            except (TypeError, ValueError):
                continue
            if 0.0 < value < 1.0:
                return max(1, int(round(value * 100)))
    try:
        cap = float(signal.max_entry_price or 0.0)
    except (TypeError, ValueError):
        cap = 0.0
    return max(1, int(round(cap * 100))) if 0.0 < cap < 1.0 else 0


def _is_extra_call_signal(signal: KingsSignal) -> bool:
    """True when the message carried an explicit EXTRA CALL / bonus strike."""
    text = str(getattr(signal, "raw_text", "") or "")
    return bool(_EXTRA_CALL_RE.search(text)) if text else False


def _force_button_markup(force_buttons: Any) -> dict[str, Any] | None:
    """Turn the executor's ``force_buttons`` list into Telegram inline markup.

    Each entry is ``{"text": ..., "callback_data": "wl_force:<ACCOUNT>:<call_id>"}``
    so a single tap forces the 15% longshot entry on that wallet.
    """
    if not isinstance(force_buttons, (list, tuple)):
        return None
    rows: list[list[dict[str, Any]]] = []
    for item in force_buttons:
        if not isinstance(item, dict):
            continue
        text = str(item.get("text") or "").strip()
        callback = str(item.get("callback_data") or "").strip()
        if text and callback:
            rows.append([{"text": text, "callback_data": callback}])
    return {"inline_keyboard": rows} if rows else None


def _snowflake_ts_ms(snowflake: str | int | None) -> int | None:
    """Recover a Discord message's creation timestamp (ms) from its snowflake id."""
    try:
        value = int(str(snowflake))
    except (TypeError, ValueError):
        return None
    if value <= 0:
        return None
    return (value >> 22) + DISCORD_EPOCH_MS


def make_snowflake(ts_ms: int | None = None) -> str:
    """Build a snowflake id whose embedded creation time is ``ts_ms`` (default: now)."""
    if ts_ms is None:
        ts_ms = int(time.time() * 1000)
    return str((int(ts_ms) - DISCORD_EPOCH_MS) << 22)


async def _noop_send(_text: str, _markup: dict | None = None, **_kwargs: Any) -> None:
    """Default no-op sender. Accepts ``channel_type`` so the LIVE call sites that
    pass ``channel_type="knights_group"`` never raise on the default sender."""
    return None


def _snowflake_le(a: str, b: str) -> bool:
    """Compare Discord snowflake ids numerically (string-safe fallback).

    Snowflakes are 64-bit ints serialized as strings; string comparison breaks
    when ids differ in length, so compare as integers first.
    """
    try:
        return int(a) <= int(b)
    except (TypeError, ValueError):
        return a <= b


class DiscordKingsListener:
    """Always-on whale listener.

    Two ingestion modes, selected by ``config.use_direct_discord_token``:

    * **BRIDGE-ONLY (default, safe)** — Python makes **zero** requests to
      ``discord.com``. New messages are received from the local Firefox DOM
      bridge on ``127.0.0.1:4555``. A dead/revoked token can never suspend the
      account because the token is never transmitted.
    * **direct** — only when explicitly opted in. Reserved for accounts that
      accept the rate-limit/suspension risk.
    """

    def __init__(
        self,
        config: KingsPicksConfig,
        *,
        executor: Any = None,
        logger: WhaleAlphaLogger | None = None,
        grader: Any = None,
        send_telegram: SendFn | None = None,
        kalshi_client: Any = None,
        get_spot: Callable[[], float | None] | None = None,
        active_flag: Any = KINGS_PICKS_ACTIVE,
        port: int = HTTP_BRIDGE_PORT,
        listener_start_epoch: float | None = None,
        last_seen_path: str | Path | None = None,
        seen_store: SeenIdStore | None = None,
        grader_store: Any = None,
        edit_telegram: Callable[..., Awaitable[Any]] | None = None,
    ) -> None:
        self.config = config
        self.executor = executor
        # ⚓ Quartermaster lane (optional, wired by run_engine). ``None`` by default so
        # the bridge stays hermetic for tests; the engine injects a real supervisor +
        # a KingsSignal -> SignalEvent adapter. Its own guardrails (disabled toggles,
        # cross-lane position check, idempotency) prevent double-ordering.
        self.quartermaster: Any = None
        self._qm_adapter: Any = None
        #: Wallet ids the King's-pick intake feeds the Quartermaster for. Defaults
        #: to [] (no wallets) so the lane can never fire until run_engine arms it
        #: explicitly — and it only ever routes the wallet(s) whose Kalshi client the
        #: supervisor actually holds (single-client design -> ADMIN only by default).
        self._qm_wallets: list[str] = []
        self.logger = logger or WhaleAlphaLogger()
        from btc_edge.kings_picks.grader import KingsPicksGrader

        self.grader = grader if grader is not None else KingsPicksGrader()
        self.send_telegram: SendFn = send_telegram or _noop_send
        # Share this listener's Telegram transport with the immediate post-wager
        # grader, so the per-wallet PnL scorecard rides the SAME opsec-sanitised,
        # channel-routed sender as every other whale alert.
        try:
            from btc_edge.kings_picks.wager_grader import configure_wager_grader

            configure_wager_grader(
                send=self.send_telegram,
                grader_store=grader_store,
                ledger=getattr(executor, "score_store", None),
                config_store=getattr(executor, "wallet_config_store", None),
            )
        except Exception as exc:  # noqa: BLE001 - wiring must never block startup
            logger.debug("kings listener: wager grader wiring failed: %s", exc)
        self.kalshi_client = kalshi_client
        self.get_spot = get_spot or (lambda: None)
        self.active_flag = active_flag

        # -- bridge configuration -------------------------------------------------
        self.port: int = int(port)
        self.listener_start_epoch: float = (
            float(listener_start_epoch) if listener_start_epoch is not None else time.time()
        )
        self.max_age_seconds: float = float(self.config.bridge_max_age_seconds)
        self._last_seen_path = (
            Path(last_seen_path) if last_seen_path is not None else Path(DEFAULT_LAST_SEEN_PATH)
        )
        # Persistent, cross-restart dedupe for bridged message ids.  The in-memory
        # set is only a fast path; this SQLite table is the authority, so a Firefox
        # tab refresh can never re-execute a message even after an engine restart.
        # ``None`` keeps the listener hermetic for tests and leaves replay
        # protection to the on-disk watermark; the engine wires a real
        # ``SeenIdStore`` so production additionally gets an exact-id claim.
        self.seen_store: SeenIdStore | None = seen_store
        # Passive-bridge telemetry: heartbeat from the Firefox tab, and the count of
        # stale vs fresh messages so operators can see the tab is truly connected.
        self._bridge_heartbeat_ns: float = 0.0
        self._bridge_connected: bool = False
        self._stale_rejected: int = 0
        self._fresh_processed: int = 0
        # Epoch timestamps surfaced by GET /health so the operator can prove the
        # Vultr Firefox relay is pinging us (last_heartbeat_ts updates on every
        # /health hit) and that a signal actually landed (last_signal_ts).
        self._last_signal_ts: float = 0.0
        self._last_heartbeat_ts: float = 0.0
        self._pending_handle_tasks: set[asyncio.Task] = set()

        # Automated Whale Grader: grades every whale call on Kalshi settlement and
        # owns the persistent 3-family showcase. ``None`` keeps offline/test callers
        # working; ``run_engine`` injects the process-wide store.
        self.grader_store = grader_store
        # Two-phase Ollama delivery: the card posts IMMEDIATELY with a deterministic
        # tactical line, then ``editMessageText`` swaps in the model's blurb as soon
        # as local Ollama answers. Both are tracked so shutdown can cancel them.
        self.edit_telegram: Callable[..., Awaitable[Any]] | None = edit_telegram
        self._ollama_tasks: set[asyncio.Task] = set()
        # Held-longshot registry: call_id -> the original signal, so a Force tap can
        # re-submit the exact contract the shield blocked.
        self._held_signals: dict[str, KingsSignal] = {}
        # Held Strike Selector registry: candidate ticker -> the original signal, so
        # a 1-Click selector tap fires the exact contract the operator picked. Keyed
        # by ticker as well as call id because ``_selector_callback`` drops the call
        # id when the payload would breach Telegram's 64-byte cap.
        self._held_selectors: dict[str, KingsSignal] = {}

        self.status: str = BRIDGE_STATUS if self.bridge_mode else "WAITING_FOR_CREDENTIALS"
        # Why the last auth attempt failed (401 = revoked/expired bot token). This
        # is surfaced in status_report() so a dead token can never masquerade as
        # "waiting for credentials" while the whale channel silently goes unread.
        self._auth_error: str = ""
        self._auth_ok: bool = False
        self._heartbeat_ns: float = 0.0
        self._last_message_id: str | None = None
        self._seen_ids: set[str] = set()
        self._calls_logged: int = 0
        self._token: str = ""
        self._is_bot: bool = False
        self._http_server: aiohttp.web.Application | None = None
        self._http_runner: aiohttp.web.AppRunner | None = None

    # -- ingestion mode --------------------------------------------------------

    @property
    def direct_polling_enabled(self) -> bool:
        """True only when direct discord.com/api polling is explicitly enabled."""
        try:
            return bool(self.config.get("use_direct_discord_token", False))
        except Exception:  # noqa: BLE001 - never let a config quirk crash the loop
            return False

    @property
    def bridge_mode(self) -> bool:
        """True when Python must make ZERO calls to discord.com (bridge-only)."""
        return not self.direct_polling_enabled

    # -- passive bridge watermark persistence ----------------------------------

    def _load_last_seen(self) -> None:
        """Load persisted dedupe state so a restart never replays old calls.

        Two sources, both authoritative for their own purpose:

        * ``bridge_seen_ids`` (SQLite) — the set of every claimed ``message_id``.
          This is what makes a tab refresh idempotent across restarts.
        * ``kings_picks_last_seen.json`` — the newest handled id (watermark),
          kept for backwards compatibility with existing deployments.
        """
        try:
            if self.seen_store is not None:
                loaded = self.seen_store.load_all()
                self._seen_ids.update(loaded)
                logger.debug("kings bridge_seen loaded %d ids", len(loaded))
                # Bound the table once per boot instead of paying a COUNT+DELETE
                # on every signal claim.
                pruned = self.seen_store.prune()
                if pruned:
                    logger.info("kings bridge_seen pruned %d old ids", pruned)
        except Exception as exc:  # noqa: BLE001
            logger.debug("kings bridge_seen load failed: %s", exc)
        try:
            if self._last_seen_path.exists():
                raw = json.loads(self._last_seen_path.read_text(encoding="utf-8"))
                mid = str((raw or {}).get("last_message_id") or "")
                if mid:
                    self._last_message_id = mid
                    self._seen_ids.add(mid)
        except Exception as exc:  # noqa: BLE001
            logger.debug("kings last_seen load failed: %s", exc)

    def _persist_last_seen(self) -> None:
        """Atomically persist the newest handled message id (survives restarts)."""
        try:
            self._last_seen_path.parent.mkdir(parents=True, exist_ok=True)
            tmp = self._last_seen_path.with_suffix(".tmp")
            tmp.write_text(
                json.dumps(
                    {"last_message_id": self._last_message_id, "ts": time.time()},
                    indent=2,
                ),
                encoding="utf-8",
            )
            tmp.replace(self._last_seen_path)
        except Exception as exc:  # noqa: BLE001
            logger.debug("kings last_seen persist failed: %s", exc)

    # -- HTTP bridge server ----------------------------------------------------

    @property
    def bridge_guard(self) -> BridgeGuard:
        """Fail-closed ingress guard (guild/channel/mention/whale-card checks)."""
        guard = getattr(self, "_bridge_guard", None)
        if guard is None:
            guard = self._bridge_guard = BridgeGuard(GuardConfig.from_env(
                guild_id=getattr(self.config, "guild_id", None),
                channel_ids=getattr(self.config, "allowed_channel_ids", None),
            ))
        return guard

    def _bridge_verdict(
        self, payload: dict[str, Any], now_epoch: float | None = None
    ) -> dict[str, Any]:
        """Classify a Firefox bridge payload as ``fresh`` / ``stale`` / ``duplicate``.

        Rejects anything that is NOT a brand-new message:

          * missing message id,
          * a channel outside the configured allow-list,
          * an id already claimed (persisted SQLite set + in-memory set),
          * a message older than ``max_age_seconds`` — kills tab-refresh replays.

        The listener start time is deliberately NOT used as a floor.  A 15-minute
        Kalshi contract cannot afford to lose a 45-second-old call just because the
        engine restarted moments ago.  Replay protection comes from the persisted
        ``message_id`` claim instead, which is strictly stronger than a time floor:
        a time floor only guesses, an id claim is exact.
        """
        now = time.time() if now_epoch is None else float(now_epoch)
        mid = str(payload.get("message_id") or "").strip()
        if not mid:
            return {"action": "ignore", "reason": "missing_message_id", "message_id": ""}

        channel = str(payload.get("channel_id") or "").strip()
        allowed = self.config.allowed_channel_ids
        if channel and allowed and channel not in {str(c) for c in allowed}:
            return {"action": "ignore", "reason": f"wrong_channel:{channel}", "message_id": mid}

        guild = str(payload.get("guild_id") or "").strip()
        if guild and self.config.guild_id and guild != str(self.config.guild_id):
            return {"action": "ignore", "reason": f"wrong_guild:{guild}", "message_id": mid}

        if self._is_seen(mid):
            return {"action": "duplicate", "reason": "already_handled", "message_id": mid}

        created_ms = _snowflake_ts_ms(mid)
        if created_ms is None:
            raw = payload.get("message_ts") or payload.get("ts")
            try:
                created_ms = int(float(raw))
            except (TypeError, ValueError):
                created_ms = None
        if created_ms is None:
            return {"action": "ignore", "reason": "no_timestamp", "message_id": mid}

        # Accept only messages created within the last ``max_age_seconds``.
        # ``self.listener_start_epoch`` is DELIBERATELY excluded from this floor:
        # an engine restart must never swallow a signal that arrived while it was
        # rebooting. Replay protection is the persisted ``discord_message_id``
        # claim (SQLite ``kings_signals`` + ``bridge_seen_ids``), which is exact.
        cutoff_ms = (now - self.max_age_seconds) * 1000.0
        if created_ms < cutoff_ms:
            return {
                "action": "stale",
                "reason": f"older than {self.max_age_seconds:.0f}s",
                "message_id": mid,
                "created_at": created_ms / 1000.0,
                "age_seconds": round(now - created_ms / 1000.0, 1),
            }
        return {
            "action": "fresh",
            "reason": "ok",
            "message_id": mid,
            "created_at": created_ms / 1000.0,
            "age_seconds": round(now - created_ms / 1000.0, 1),
        }

    async def _http_handle_signal(self, request: aiohttp.web.Request) -> aiohttp.web.Response:
        """Handle POST /discord-signal (alias /ingest) from the Firefox bridge.

        ONLY brand-new messages from the allow-listed guild/channel are accepted;
        anything stale (> ``max_age_seconds``) or already handled is dropped, so
        refreshing the Discord tab never replays the whale book.
        """
        try:
            data = await request.json()
        except Exception as exc:  # noqa: BLE001
            logger.error("http signal handler error: %s", exc)
            return aiohttp.web.json_response({"status": "error", "error": str(exc)}, status=400)

        # Fail-closed ingress guard: only whale cards from the allow-listed
        # guild/channel, with no user mentions, may reach the parser.
        guard = self.bridge_guard.check(data if isinstance(data, dict) else {})
        if not guard.admit:
            return aiohttp.web.json_response({"status": "rejected", "reason": guard.reason})

        verdict = self._bridge_verdict(data)
        action = verdict["action"]
        if action == "stale":
            self._stale_rejected += 1
            logger.warning(
                "bridge STALE rejected: %s (%s, age=%ss)",
                verdict.get("message_id"),
                verdict.get("reason"),
                verdict.get("age_seconds"),
            )
            # A stale call used to vanish with nothing but an INFO line. Alert the
            # whale group so a missed entry is never silent.
            self._alert_missed_call(data, verdict)
            return aiohttp.web.json_response({"status": "stale", "reason": verdict["reason"]})
        if action in ("duplicate", "ignore"):
            return aiohttp.web.json_response({"status": action, "reason": verdict["reason"]})

        mid = verdict["message_id"]
        self._last_signal_ts = time.time()
        msg = {
            "id": mid,
            "channel_id": str(data.get("channel_id", "") or ""),
            "author": {"username": data.get("author", "unknown")},
            "content": data.get("content", ""),
            "embeds": data.get("embeds", []) or [],
        }
        self._fresh_processed += 1
        task = asyncio.create_task(self._dedup_handle(msg))
        self._pending_handle_tasks.add(task)
        task.add_done_callback(self._pending_handle_tasks.discard)
        return aiohttp.web.json_response({"status": "ok", "message_id": mid})

    def _alert_missed_call(self, data: dict[str, Any], verdict: dict[str, Any]) -> None:
        """Alert the whale group when a REAL entry call arrived too late to trade.

        A stale rejection used to leave NO trace beyond an INFO line, so a whale
        call that arrived after ``max_age_seconds`` simply vanished and the
        operator only found out when the market settled without them.

        The payload is PARSED first and the alert fires ONLY for a genuine ENTRY
        call, so ordinary stale chatter can never spam the group — and a P&L recap
        (rejected by ``is_pnl_recap``) can never raise a false "missed call".
        """
        try:
            text = self._extract_text(data)
            if not text:
                return
            signal = parse_kings_signal(text)
        except Exception as exc:  # noqa: BLE001 - an alert must never break the bridge
            logger.debug("kings listener: stale-call parse failed: %s", exc)
            return
        if signal is None:
            return
        if str(getattr(signal, "action", ACTION_OPEN) or ACTION_OPEN).upper() != ACTION_OPEN:
            return
        age = verdict.get("age_seconds")
        try:
            age_text = f"{float(age):.0f}s"
        except (TypeError, ValueError):
            age_text = "unknown"
        body = " ".join(str(text).split())[:400]
        alert = "\n".join(
            [
                "⏰ MISSED WHALE CALL (STALE)",
                f"⌛ Age: {age_text} (limit {self.max_age_seconds:.0f}s)",
                f"📜 Message: {verdict.get('message_id') or '?'}",
                "━━━━━━━━━━━━━━━━━━━━━━",
                body,
                "⚠️ Arrived too late to trade — NO order was placed.",
            ]
        )
        try:
            task = asyncio.create_task(self._send_missed_call_alert(alert))
            self._pending_handle_tasks.add(task)
            task.add_done_callback(self._pending_handle_tasks.discard)
        except Exception as exc:  # noqa: BLE001 - never break the bridge handler
            logger.debug("kings listener: missed-call alert scheduling failed: %s", exc)

    async def _send_missed_call_alert(self, text: str) -> None:
        """Send the stale-call alert to the whale group (best effort, never raises)."""
        try:
            await self.send_telegram(text, None, channel_type="knights_group")
        except Exception as exc:  # noqa: BLE001 - an alert must never break the bridge
            logger.warning("kings listener: missed-call alert failed: %s", exc)

    async def _handle_heartbeat(self, request: aiohttp.web.Request) -> aiohttp.web.Response:
        """Handle POST /discord-heartbeat (alias /heartbeat) from the Firefox tab."""
        self._bridge_heartbeat_ns = time.monotonic_ns()
        self._heartbeat_ns = self._bridge_heartbeat_ns
        self._last_heartbeat_ts = time.time()
        self._bridge_connected = True
        if self.bridge_mode:
            self.status = BRIDGE_STATUS
        return aiohttp.web.json_response({"status": "ok", "bridge_mode": self.bridge_mode})

    async def _handle_health(self, request: aiohttp.web.Request) -> aiohttp.web.Response:
        """GET /health — liveness probe the Firefox userscript pings every 30s.

        A successful GET also counts as a heartbeat so ``status_report()`` shows the
        Discord tab is actively connected to the passive bridge.
        """
        self._bridge_heartbeat_ns = time.monotonic_ns()
        self._heartbeat_ns = self._bridge_heartbeat_ns
        self._last_heartbeat_ts = time.time()
        self._bridge_connected = True
        if self.bridge_mode:
            self.status = BRIDGE_STATUS
        return aiohttp.web.json_response({
            "status": "ok",
            "bridge_mode": self.bridge_mode,
            "port": self.port,
            "bridge_connected": self._bridge_connected,
            "fresh_processed": self._fresh_processed,
            "stale_rejected": self._stale_rejected,
            "max_age_seconds": self.max_age_seconds,
            "last_signal_ts": self._last_signal_ts,
            "last_heartbeat_ts": self._last_heartbeat_ts,
            "server_time": round(time.time(), 3),
        })

    async def _start_http_server(self) -> None:
        """Start the local passive HTTP bridge on 127.0.0.1:<port> (default 4555)."""
        if self._http_runner is not None:
            # A respawned lane must not leak the previous runner: port 4555 would
            # stay bound and ``TCPSite.start`` would fail with EADDRINUSE.
            await self._stop_http_server()
        self._http_server = aiohttp.web.Application()
        router = self._http_server.router
        router.add_post("/discord-signal", self._http_handle_signal)
        router.add_post("/ingest", self._http_handle_signal)
        router.add_post("/discord-heartbeat", self._handle_heartbeat)
        router.add_post("/heartbeat", self._handle_heartbeat)
        router.add_get("/health", self._handle_health)
        self._http_runner = aiohttp.web.AppRunner(self._http_server)
        await self._http_runner.setup()
        site = aiohttp.web.TCPSite(self._http_runner, "127.0.0.1", self.port)
        await site.start()
        logger.info("HTTP bridge listening on http://127.0.0.1:%d", self.port)

    async def _stop_http_server(self) -> None:
        """Stop the HTTP bridge server."""
        if self._http_runner:
            await self._http_runner.cleanup()
            self._http_runner = None
        self._bridge_connected = False

    async def drain_bridge(self, timeout: float = 10.0) -> None:
        """Await any in-flight bridge handlers (deterministic verification hook)."""
        if not self._pending_handle_tasks:
            return
        pending = [t for t in self._pending_handle_tasks if not t.done()]
        if pending:
            await asyncio.wait(pending, timeout=timeout)

    async def identify_auth(self) -> str | None:
        """Return the working auth header (``Bot <t>`` or ``<t>``) or None.

        In BRIDGE-ONLY mode this makes ZERO requests to discord.com — the token is
        never transmitted, so a revoked/expired token can never suspend the
        account. ``auth_ok`` is reported True because the bridge needs no token.
        """
        import aiohttp

        if self.bridge_mode:
            self._auth_ok = True
            self._auth_error = ""
            return None

        token = self.config.discord_token.strip()
        if not token:
            self._auth_ok = False
            self._auth_error = "no discord_token configured"
            return None
        last_error = ""
        for auth in (f"Bot {token}", token):
            try:
                async with aiohttp.ClientSession() as session, session.get(
                    f"{DISCORD_API}/users/@me", headers={"Authorization": auth}
                ) as resp:
                    if resp.status == 200:
                        self._token = token
                        self._is_bot = auth.startswith("Bot ")
                        self._auth_ok = True
                        self._auth_error = ""
                        return auth
                    last_error = f"HTTP {resp.status}"
                    if resp.status == 401:
                        # A 401 on BOTH auth forms means the token is revoked or
                        # expired — not a transient network blip. Report it loudly.
                        last_error = "HTTP 401 Unauthorized (token revoked or expired)"
            except Exception as exc:  # noqa: BLE001
                last_error = str(exc)[:120]
                logger.debug("kings auth probe failed: %s", exc)
        self._auth_ok = False
        self._auth_error = last_error or "auth probe failed"
        logger.error("kings discord auth FAILED: %s", self._auth_error)
        return None

    # -- REST -------------------------------------------------------------------

    async def fetch_messages(self, limit: int = 5) -> list[dict[str, Any]]:
        """REST fetch of the last ``limit`` messages — returns [] in bridge mode.

        Direct REST polling is disabled unless ``use_direct_discord_token`` is
        explicitly True, so this is a hard no-op (zero discord.com calls) by default.
        """
        import aiohttp

        if self.bridge_mode:
            return []
        if not self.config.discord_token or not self.config.channel_id:
            return []
        auth = f"Bot {self._token}" if self._is_bot else self._token
        url = f"{DISCORD_API}/channels/{self.config.channel_id}/messages?limit={limit}"
        try:
            async with aiohttp.ClientSession() as session, session.get(
                url, headers={"Authorization": auth}
            ) as resp:
                if resp.status != 200:
                    return []
                data = await resp.json()
                return data if isinstance(data, list) else []
        except Exception as exc:  # noqa: BLE001
            logger.debug("kings REST fetch failed: %s", exc)
            return []

    # -- processing -------------------------------------------------------------

    async def _resolve_ticker(self, contract_type: str | None = None) -> str | None:
        """Resolve the CURRENT tradable ticker for ``contract_type``.

        ``None``/``15m`` resolves the live ``KXBTC15M`` 15-minute window (the
        baseline engine's contract). ``60m``/``hourly``/``1h`` resolves the
        ``KXBTCD`` hourly series instead — a 60m Whale Call must never be mapped
        onto a 15-minute ticker. Hourly discovery returning nothing yields
        ``None`` so the caller's explicit ticker / the live resolver decides.
        """
        if self.kalshi_client is None:
            return None
        kind = str(contract_type or "15m").strip().lower()
        if kind in _HOURLY_CONTRACT_TYPES:
            try:
                markets = await self.kalshi_client.discover_hourly_markets()
            except Exception as exc:  # noqa: BLE001 - fall through to 15m resolution
                logger.debug("kings hourly ticker resolve failed: %s", exc)
                return None
            if markets:
                # Nearest close first — that is the contract we can trade NOW.
                ordered = sorted(
                    markets, key=lambda m: float(m.get("close_ts") or 0.0)
                )
                resolved = str(ordered[0].get("ticker") or "").strip()
                if resolved:
                    return resolved
            logger.info(
                "kings listener: no active hourly KXBTCD market for a 60m call; "
                "leaving the ticker to the live contract resolver"
            )
            return None
        try:
            from btc_edge.connectors.kalshi_client import resolve_btc_15m_market

            markets = await self.kalshi_client.get_btc_markets()
            market = resolve_btc_15m_market(markets)
            return market.get("ticker") if market else None
        except Exception as exc:  # noqa: BLE001
            logger.debug("kings ticker resolve failed: %s", exc)
            return None

    async def _resolve_live_contract(
        self, signal: KingsSignal, spot: float | None = None
    ) -> LiveContractResolution:
        """Resolve the EXACT live Kalshi contract for ``signal`` (Part 2).

        Wraps :func:`resolve_live_kalshi_contract` so a resolver failure degrades to
        an explicit ``SOURCE_NONE`` result. The caller keeps its existing fallback
        path instead of losing the alert — a resolution bug must never silence a
        whale call.
        """
        if self.kalshi_client is None:
            return LiveContractResolution(
                source=SOURCE_NONE, reason="no kalshi client attached"
            )
        try:
            return await resolve_live_kalshi_contract(
                self.kalshi_client, signal, spot=spot
            )
        except Exception as exc:  # noqa: BLE001 - resolution must never kill the alert
            logger.warning("kings listener: live contract resolution failed: %s", exc)
            return LiveContractResolution(
                source=SOURCE_NONE, reason=f"resolver error: {exc}"[:160]
            )

    async def _send_strike_selector(
        self,
        signal: KingsSignal,
        resolution: LiveContractResolution,
        display_ticker: str,
    ) -> None:
        """Send the 1-Click Strike Selector to the Admin DM AND the whale group.

        A held strike is never guessed with real money. Both the operator and the
        group see the exact candidate contracts so one tap resolves the call. Send
        failures are swallowed — an ambiguous call must still reach the operator.
        """
        try:
            call_id = make_call_id(display_ticker, getattr(signal, "side", "yes"))
        except Exception:  # noqa: BLE001 - the selector must never crash on an id
            call_id = str(display_ticker or "")
        text = format_strike_selector_message(resolution, call_id=call_id)
        buttons = build_strike_selector_buttons(resolution, call_id)
        markup = _force_button_markup(buttons)
        # ADMIN DM ONLY. A selector tap fires a real dual-wallet order, so the live
        # buttons never reach the group. The group still sees the hold notice via
        # the listener's main card (text only, no markup).
        try:
            await self.send_telegram(text, markup, channel_type="admin_dm")
        except Exception as exc:  # noqa: BLE001 - never crash the bridge
            logger.warning("kings listener: strike selector send failed: %s", exc)

    def _extract_text(self, msg: dict[str, Any]) -> str:
        """Flatten ``content`` + embed text into ONE parseable string.

        v2.4.0 Tampermonkey already flattens the embed title/description/fields/
        footer into ``content``, so ``content`` is kept whole and the structured
        ``embeds`` are only appended when a line is NOT already present — this
        avoids double-concatenating the embed and reliably surfaces a
        ``Market KXBTC15M-…`` ticker from ``content`` OR ``embeds[].footer`` /
        ``embeds[].fields``. ``fields`` entries may be ``{name, value}`` dicts or
        bare strings; both are handled without throwing.
        """
        content = str(msg.get("content") or "").strip()
        extra: list[str] = []

        def add(value: Any) -> None:
            s = str(value or "").strip()
            if s and s not in content and s not in extra:
                extra.append(s)

        for embed in msg.get("embeds", []) or []:
            if not isinstance(embed, dict):
                continue
            add(embed.get("title"))
            add(embed.get("description"))
            add(embed.get("url"))
            add(embed.get("footer"))
            for field in embed.get("fields", []) or []:
                if isinstance(field, dict):
                    add(field.get("name"))
                    add(field.get("value"))
                else:
                    add(field)
        return "\n".join(p for p in ([content] + extra) if p)

    def _is_seen(self, mid: str | None) -> bool:
        """True when ``mid`` was already handled or is at/behind the watermark."""
        if not mid:
            return True
        if mid in self._seen_ids:
            return True
        # At/behind the watermark -> pre-existing or already handled.
        if self._last_message_id is not None and _snowflake_le(mid, self._last_message_id):
            return True
        # PERSISTED authority: a ``kings_signals`` row carrying this
        # ``discord_message_id`` proves a prior process already executed it. This
        # survives restarts, so the 180s acceptance window can never double-fire.
        try:
            if self.logger is not None and self.logger.is_discord_message_seen(mid):
                return True
        except Exception as exc:  # noqa: BLE001 - dedupe must fail OPEN, not closed
            logger.debug("kings discord_message_id lookup failed: %s", exc)
        return False

    def _mark_seen(self, mid: str | None) -> bool:
        """Dedupe gate: returns False if ``mid`` was already processed, else True.

        Order matters. The in-memory/watermark check is a cheap fast path, but the
        SQLite ``bridge_seen_ids`` claim is the authority: it is what survives a
        restart, so a Firefox tab refresh can never re-execute a message the
        previous process already handled.  If the store rejects the claim we return
        False immediately and skip the whole pipeline.
        """
        if not mid:
            return True
        if self._is_seen(mid):
            return False
        if self.seen_store is not None:
            try:
                if not self.seen_store.mark(mid):
                    # Another process (or an earlier one) already claimed this id.
                    self._seen_ids.add(mid)
                    return False
            except Exception as exc:  # noqa: BLE001
                logger.debug("kings bridge_seen mark failed: %s", exc)
        # Persisted claim in ``kings_signals`` — the authority the operator asked
        # for. It is what makes a restart-safe 180s window safe to use.
        try:
            if self.logger is not None and not self.logger.record_discord_message_id(mid):
                self._seen_ids.add(mid)
                return False
        except Exception as exc:  # noqa: BLE001 - a DB hiccup must not drop a signal
            logger.debug("kings discord_message_id claim failed: %s", exc)
        self._seen_ids.add(mid)
        if len(self._seen_ids) > 2000:
            # Bounded in-memory set; the SQLite table remains the authority.
            self._seen_ids = {mid}
        self._last_message_id = mid
        self._persist_last_seen()
        return True

    async def _dedup_handle(self, msg: dict[str, Any]) -> None:
        """Skip already-processed messages, then run the full pipeline once."""
        if not self._mark_seen(str(msg.get("id") or "")):
            return
        await self.handle_message(msg)

    async def _handle_exit_signal(self, signal: KingsSignal, msg: dict[str, Any]) -> None:
        """Sell/close across all three wallets, then alert the group + Admin DM.

        A whale exit is time-critical, so the orders are transmitted FIRST and the
        Telegram receipt follows immediately with the real fill results. A failure
        in one wallet is fault-isolated by the executor and still reported.
        """
        executor = self.executor
        if executor is None or not hasattr(executor, "execute_exit_signal"):
            logger.warning("kings listener: exit signal with no dual executor wired")
            return
        try:
            result = await executor.execute_exit_signal(signal)
        except Exception as exc:  # noqa: BLE001 - never break the poll loop
            logger.error("kings listener: exit execution failed: %s", exc)
            result = {"status": "error", "reason": "exit_execution_failed", "error": str(exc)[:160]}
        text_alert = format_exit_receipt(result, signal)
        # Group first (the whale section), then the Admin DM. Both are the SAME
        # text so the operator sees exactly what the group sees.
        for channel in ("knights_group", "admin_dm"):
            try:
                await self.send_telegram(text_alert, None, channel_type=channel)
            except Exception as exc:  # noqa: BLE001 - an alert must never block
                logger.warning("kings listener: exit alert failed (%s): %s", channel, exc)
        _discord_whale_exit(signal, str(msg.get("id") or "") or None)
        try:
            self.logger.log_signal(
                signal,
                "exit",
                filled=int((result.get("admin") or {}).get("contracts") or 0),
                error=str(result.get("reason") or "") or None,
                call_tier=getattr(signal, "call_tier", "STANDARD") or "STANDARD",
                discord_message_id=str(msg.get("id") or "") or None,
            )
        except Exception as exc:  # noqa: BLE001 - audit must never break an exit
            logger.debug("kings listener: exit audit log failed: %s", exc)
        # IMMEDIATE POST-WAGER GRADER (PATH A). The sells are already transmitted,
        # so grade the closed book and post the per-wallet PnL scorecard right now.
        # The (ticker, entry_batch_id) claim makes this a no-op if the 15m expiry
        # watcher already graded the same wager — and vice versa.
        try:
            from btc_edge.kings_picks.wager_grader import get_wager_grader

            exit_clients = None
            if hasattr(executor, "_exit_clients"):
                try:
                    exit_clients = executor._exit_clients()
                except Exception as exc:  # noqa: BLE001 - balances are cosmetic
                    logger.debug("kings listener: exit clients unavailable: %s", exc)
            await get_wager_grader().grade_and_announce_wager(
                ticker=result.get("ticker") or getattr(signal, "ticker", None),
                side=result.get("side") or getattr(signal, "side", None),
                close_type="early_exit",
                exit_result=result,
                clients=exit_clients,
                # Fallback ONLY: the whale's own entry cap, used when the per-wallet
                # ledger row is missing. The ledger's real fill price always wins.
                entry_price_cents=getattr(signal, "max_entry_price", None),
                # WHALE FLIP branding: an early exit that flips to the opposite
                # side is graded as a WHALE FLIP EXIT, never a plain [❌ LOSS].
                is_flip=bool(result.get("is_flip")),
            )
        except Exception as exc:  # noqa: BLE001 - grading must never break an exit
            logger.warning("kings listener: immediate wager grading failed: %s", exc)
        # WHALE FLIP FOLLOW-UP ENTRY (opt-in, guarded). When the exit signal is a
        # flip ("Closed, switching to UP") AND auto-entry is enabled, execute the
        # dedicated flip state machine: verify the exit actually sold, submit the
        # opposite-side entry per wallet with balance guards, and stamp the flip
        # leg on the completion ledger. Never fires on a hard-rejected exit.
        if result.get("is_flip"):
            try:
                from btc_edge.kings_picks.dual_executor import whale_flip_auto_entry

                if whale_flip_auto_entry() and hasattr(executor, "execute_whale_flip"):
                    await executor.execute_whale_flip(signal, result)
            except Exception as exc:  # noqa: BLE001 - a follow-up must never crash the loop
                logger.warning("kings listener: flip follow-up entry failed: %s", exc)

    async def _followup_flip_entry(self, signal: KingsSignal, exit_result: dict[str, Any]) -> None:
        """Place the OPPOSITE-side entry AFTER a successful flip exit (opt-in).

        A flip ("Closed, switching to UP") closes the old position and opens the
        opposite side. This follow-up runs only when (a) ``WHALE_FLIP_AUTO_ENTRY``
        is on, (b) the exit actually SOLD on at least one wallet, and (c) the
        switch signal carries a fresh entry cap. It routes through the normal
        ``execute_whale_signal`` path so every existing gate (arbiter, sizing,
        exposure, dual-wallet, preemption) still applies — the exit and the entry
        are kept strictly separate so the sell can never be skipped by the entry.
        """
        executor = self.executor
        if executor is None or not hasattr(executor, "execute_whale_signal"):
            return
        sold = any(
            isinstance(leg, dict) and leg.get("status") == "filled"
            for leg in (
                exit_result.get("admin"),
                exit_result.get("shipmate"),
                exit_result.get("kaidonno"),
            )
        )
        if not sold:
            logger.info("flip follow-up skipped: the exit did not actually sell")
            return
        new_side = str(getattr(signal, "side", "") or "").strip().lower()
        if new_side not in ("yes", "no"):
            logger.info("flip follow-up skipped: no direction on the switch signal")
            return
        if not getattr(signal, "max_entry_price", None):
            logger.info("flip follow-up skipped: no entry cap on the switch signal")
            return
        new_signal = KingsSignal(
            asset=getattr(signal, "asset", "BTC"),
            contract_type=getattr(signal, "contract_type", "15m"),
            side=new_side,
            max_entry_price=signal.max_entry_price,
            ticker=getattr(signal, "ticker", None),
            url=getattr(signal, "url", None),
            raw_text=getattr(signal, "raw_text", ""),
            call_tier=getattr(signal, "call_tier", "STANDARD"),
            action=ACTION_OPEN,
            exit_mode=None,
            caller=getattr(signal, "caller", None),
        )
        logger.info("flip follow-up: placing %s entry on %s", new_side, new_signal.ticker)
        await executor.execute_whale_signal(new_signal)

    async def _prime_watermark(self) -> None:
        """Advance to the newest existing message WITHOUT processing it, so a
        restart never replays old calls (the #1 source of alert spam).

        The token is only known after ``identify_auth()``; without it the REST
        fetch silently 401s and the watermark is never primed, which is exactly
        what let the whole whale book replay on every restart.

        In BRIDGE-ONLY mode we make NO Discord call at all — we simply load the
        persisted last-seen watermark so a restart still suppresses old calls.
        """
        if self.bridge_mode:
            self._load_last_seen()
            return
        try:
            if not self._token and self.config.discord_token:
                await self.identify_auth()
            msgs = await self.fetch_messages(5)
            if msgs:
                newest = str(msgs[0].get("id") or "")
                if newest:
                    self._last_message_id = newest
        except Exception as exc:  # noqa: BLE001
            logger.debug("kings watermark prime failed: %s", exc)

    async def _run_quartermaster_lane(self, signal: KingsSignal, ticker: str) -> None:
        """Feed ONE King's pick through the Quartermaster for every armed wallet.

        Fault-isolated: a Quartermaster error must never break the whale call. The
        supervisor's own guardrails (master/sub-toggle disabled checks, cross-lane
        position check, deterministic idempotency key, AI timeout) guarantee it
        never stacks a duplicate order alongside the whale/shark/kraken lanes.
        """
        qm = self.quartermaster
        adapter = self._qm_adapter
        if qm is None or adapter is None:
            return
        # Only wallets explicitly armed for the intake (never auto-derived from the
        # shared Sentinel config, which would stack orders on the whale lane).
        wallets = list(self._qm_wallets or [])
        for wallet_id in wallets:
            try:
                event = adapter(signal, ticker)
                await qm.handle_signal(event, wallet_id)
            except Exception as exc:  # noqa: BLE001 - one wallet must not kill the rest
                logger.warning("quartermaster lane: %s failed: %s", wallet_id, exc)

    async def handle_message(self, msg: dict[str, Any]) -> None:
        """Parse + enrich + log + alert (+ execute when active) one message."""
        text = self._extract_text(msg)
        if not text:
            return
        # The bridge already CLAIMED this id in ``kings_signals``; every audit
        # write below carries it so the claim row is filled in place (P1-5).
        mid = str(msg.get("id") or "").strip() or None
        signal = parse_kings_signal(text)
        if signal is None:
            # NEVER default an unparseable chat message to BTC/15m/YES (the
            # ``KingsSignal`` dataclass defaults). It is recorded with an EMPTY
            # asset/contract/side and an explicit ``unparseable`` outcome, and it
            # UPDATES the bridge claim row in place (same ``discord_message_id``)
            # instead of inserting a second, orphan-producing row.
            self.logger.log_signal(
                KingsSignal(asset="", contract_type="", side="", raw_text=text),
                "unparseable",
                error="unparseable",
                discord_message_id=mid,
            )
            return

        # 🔔 EXIT/CLOSE: "Partly closed" / "Closed" / "Exit 75-80¢" / "cash out" /
        # "cut" / "sell" is a POSITION-REDUCING instruction. It must never enter
        # the entry ladder (arbiter, preemption, sizing, exposure) — it only sells
        # what the three wallets already hold on the active contract. Routed here,
        # before any entry logic, so an exit is never dropped as "unparseable".
        if str(getattr(signal, "action", ACTION_OPEN) or ACTION_OPEN).upper() == ACTION_EXIT:
            await self._handle_exit_signal(signal, msg)
            return

        # Classify STANDARD vs EXPERIMENTAL ("Dropped Bomb") before execution/alerting.
        # ``KingsSignal.call_tier`` defaults to "STANDARD" (truthy), so the old
        # ``getattr(...) or classify_call_tier(text)`` never ran the classifier and
        # every bomb call was silently downgraded to STANDARD. Classify the text and
        # only allow an explicit EXPERIMENTAL tag to win.
        call_tier = classify_call_tier(text) or getattr(signal, "call_tier", None) or "STANDARD"
        if str(getattr(signal, "call_tier", "")).upper() == "EXPERIMENTAL":
            call_tier = "EXPERIMENTAL"
        signal.call_tier = call_tier
        is_experimental = call_tier == "EXPERIMENTAL"
        exp_cfg = get_kings_config()

        self._calls_logged += 1
        # Part 3 — TIER-AWARE AUDIO: a dropped-bomb / experimental / longshot /
        # shark call fires the bomb-drop cue, a regular whale keeps the classic
        # rich-biatch clip. ``_call_family_of`` is cheap and never raises.
        if self.config.sound_enabled:
            play_call_sound(
                self._call_family_of(signal, None, call_tier),
                fallback=self.config.sound_path,
            )
        resolved = await self._resolve_ticker()  # current 15m BTC ticker (for preemption)
        # TICKER-MAPPER FIX: the fallback ticker must match the CALL's timeframe.
        # ``resolved`` is always a KXBTC15M 15-minute window — fine for preemption,
        # but a 60m Whale Call must never be mapped onto it. For an hourly call the
        # fallback is resolved from the KXBTCD hourly series instead.
        if _is_hourly_contract(signal):
            resolved_for_call = await self._resolve_ticker("60m")
            fallback_label = "KXBTCD"  # hourly series label, never a 15m window
        else:
            resolved_for_call = resolved
            fallback_label = "KXBTC15M"
        # The whale's EXACT contract ticker (hourly / specific-strike) wins over the
        # resolved window so the pick executes on the precise Kalshi contract.
        ticker = signal.ticker or resolved_for_call
        spot = self.get_spot()
        display_ticker = ticker or fallback_label

        # EXPERIMENTAL gate: only "micro" mode fires live (capped); "shadow"/"off"
        # never route a live order for a lotto/degen call.
        live_allowed = self.active_flag.active
        if is_experimental and exp_cfg.exp_mode != "micro":
            live_allowed = False

        # 🕒 1H WHALE GATE. An hourly (KXBTCD) Whale Call is skipped for BOTH the
        # ADMIN and member wallets while the operator's 1H toggle is OFF. This is
        # enforced HERE — before contract resolution, before KINGS_PREEMPTION, and
        # before any balance read or order — so a disabled hourly call can never
        # stand the baseline 15m engine down or touch the bankroll. The default is
        # OFF: the whale lane snipes 15-minute KXBTC15M calls only.
        hourly_whale_blocked = False
        if live_allowed and _is_hourly_whale_call(signal, ticker) and not _hourly_whale_enabled():
            live_allowed = False
            hourly_whale_blocked = True
            outcome = {
                "status": "skipped",
                "reason": "hourly_whale_disabled",
                "error": "⏸️ Skipped Hourly Whale Call (1H Whale Toggle is OFF)",
                "hourly": True,
            }
            logger.info(
                "⏸️ Skipped Hourly Whale Call (1H Whale Toggle is OFF) — %s",
                display_ticker,
            )

        # Part 2: resolve the EXACT live contract before a single order fires. A
        # whale strike with no explicit ticker is only a guess until the live
        # market list proves it. When the strike cannot be matched to ONE open
        # contract we HOLD the call and send the 1-Click Strike Selector to the
        # Admin DM + the group -- guessing a strike with real money is worse than
        # a missed call. ``outcome`` is initialised here so the SHADOW branch
        # below never references an unbound name.
        outcome: dict[str, Any] = {"status": "shadow", "reason": "watch_only"}
        ambiguous_held = False
        if live_allowed:
            resolution = await self._resolve_live_contract(signal, spot)
            if resolution.ambiguous:
                await self._send_strike_selector(signal, resolution, display_ticker)
                live_allowed = False
                ambiguous_held = True
                held_call_id = make_call_id(display_ticker, signal.side)
                outcome = {
                    "status": "held",
                    "reason": "ambiguous_strike",
                    "call_id": held_call_id,
                    "resolution": resolution.summary(),
                }
                # Remember the call so a 1-Click selector tap can fire the exact
                # contract the operator picks. Registered under BOTH the call id
                # and every candidate ticker: ``_selector_callback`` drops the
                # call id when the payload would breach Telegram's 64-byte cap.
                self._held_signals[held_call_id] = signal
                for _candidate in resolution.candidates:
                    _cand_ticker = str(_candidate.get("ticker") or "").strip().upper()
                    if _cand_ticker:
                        self._held_selectors[_cand_ticker] = signal
                text_alert = format_strike_selector_message(
                    resolution, call_id=held_call_id
                )
                # The GROUP card carries the hold notice but NO live buttons: a
                # selector tap fires real money and stays Admin-only.
                buttons = None
            elif resolution.resolved and resolution.ticker:
                # Adopt the resolver's contract so the executor and the card agree.
                signal.ticker = resolution.ticker
                ticker = resolution.ticker
                display_ticker = resolution.ticker

        # --- POST-THEN-EDIT (the ~30s Discord->Telegram delay fix) --------------
        # The order ladder can burn 20-30s on its own: a 25s resting-maker TTL plus
        # up to four taker retries, each followed by a cancel/reconcile. Publishing
        # the card only AFTER all of that is why the operator measured ~30s between
        # the Discord message and the Telegram card. So the card is published the
        # moment the contract resolves — while the orders are still working — and
        # the SAME message is EDITED in place with the live receipt when the ladder
        # finishes. ``edit_telegram`` is only wired when the transport supports it;
        # without it we fall back to the original single-post behaviour.
        pre_message_id: Any = None
        if live_allowed and not ambiguous_held and self.edit_telegram is not None:
            try:
                # ⚡ AUTO-FIRE PING — the fleet's reaction speed: seconds from the
                # Discord signal hitting the bridge to the wager locking in. This is
                # the metric that sells autonomous execution: no human can react this
                # fast, so every wallet fires the instant the King calls it.
                latency_ms = (
                    int((time.time() - self._last_signal_ts) * 1000)
                    if self._last_signal_ts > 0
                    else None
                )
                if latency_ms is not None and 0 <= latency_ms <= 60_000:
                    ping_line = f"⚡ Auto-fire ping: {latency_ms / 1000:.2f}s from call → wager"
                else:
                    ping_line = "⚡ Auto-fire engaged — the fleet wagers for you"
                pre_text = sanitize_outbound_text(
                    f"{signal_summary(signal, display_ticker, spot)}\n"
                    "🏴‍☠️ ALL HANDS ON DECK — THE FLEET IS FIRING\n"
                    "🦅 Every wallet in the crew auto-wagers the instant the King calls "
                    "it. No manual entry. No missed signal. Speed is the whole edge.\n"
                    f"{ping_line}\n"
                    "✅ This card updates in place with the live receipt.",
                    brand=True,
                )
                pre_buttons = royal_buttons(display_ticker, signal.url) if ticker else None
                pre_message_id = await self._send_and_capture(pre_text, pre_buttons)
                # Discord primary-calls mirror at pre-alert speed (non-blocking).
                _discord_whale_call(signal, display_ticker, spot, mid, pre_message_id,
                                    status=DISCORD_STATUS_LIVE, call_tier=call_tier)
            except Exception as exc:  # noqa: BLE001 - a pre-alert must never break a call
                logger.warning("kings listener: pre-alert failed: %s", exc)
                pre_message_id = None

        if live_allowed:
            # Preempt the baseline 15m engine for the current window (not the whale's
            # possibly-hourly ticker).
            if resolved:
                KINGS_PREEMPTION.preempt(resolved)
            # KingsShadowBrain confluence boost: scale (up to 1.5x) on high-WR pattern
            # alignment, or 0x shadow-throttle when their rolling expectancy is negative.
            confluence = 1.0
            brain = getattr(self, "kings_brain", None)
            if brain is not None:
                try:
                    minute = int((time.time() // 60) % 15)
                    c = brain.evaluate_live_confluence_boost(
                        asset=signal.asset,
                        direction="ABOVE" if signal.side == "yes" else "BELOW",
                        window_minute=minute,
                        ret_60s_bps=0.0,
                        btc_lead_60s_bps=0.0,
                    )
                    confluence = float(c.get("confluence_multiplier", 1.0))
                except Exception:  # noqa: BLE001
                    confluence = 1.0
            if confluence <= 0.0:
                outcome = {"status": "shadow_throttled", "error": "brain kill-switch (negative expectancy)"}
            elif self.executor is None:
                outcome = {"status": "error", "error": "no_executor"}
            else:
                # Experimental calls use a smaller micro-allocation (e.g. 30%),
                # standard calls use the full 60% royal wager.
                alloc = exp_cfg.exp_alloc_pct if is_experimental else None
                logger.info("kings listener: call_tier=%s, is_experimental=%s, exp_alloc_pct=%.2f, alloc=%s",
                            call_tier, is_experimental, exp_cfg.exp_alloc_pct, alloc)
                outcome = await self.executor.execute(signal, alloc_pct=alloc)
                if confluence != 1.0:
                    outcome["confluence_multiplier"] = confluence
                # Per-wallet personal DM notices — each crew member hears about
                # THEIR wager (filled / held back / rejected) in plain pirate-ship
                # language, plus the admin gets a one-line report per wallet. A DM
                # failure must never break the whale call or the group card.
                try:
                    from btc_edge.kings_picks.personal_wager_notices import (
                        dispatch_personal_notices,
                    )

                    await dispatch_personal_notices(
                        outcome,
                        side=signal.side,
                        ticker=display_ticker,
                        price=outcome.get("price", signal.max_entry_price or 0.0),
                    )
                except Exception as exc:  # noqa: BLE001 - notices are best-effort
                    logger.warning("kings listener: personal wager notices failed: %s", exc)

                # ⚓ Quartermaster lane: evaluate the SAME pick for every armed
                # wallet AFTER the whale lane, fault-isolated. Its guardrails
                # (disabled toggles + cross-lane position check + idempotency)
                # prevent it from stacking a duplicate order.
                if self.quartermaster is not None:
                    try:
                        await self._run_quartermaster_lane(signal, display_ticker)
                    except Exception as exc:  # noqa: BLE001
                        logger.warning("kings listener: quartermaster lane failed: %s", exc)
            self.logger.log_signal(
                signal, outcome.get("status"),
                order_id=outcome.get("order_id"), filled=outcome.get("filled", 0),
                error=outcome.get("error"), call_tier=call_tier,
                discord_message_id=mid,
                signal_price=outcome.get("signal_price"),
                fill_price=outcome.get("fill_price"),
                slippage_paid_cents=outcome.get("slippage_paid_cents"),
            )
            wager = outcome.get("wager_usd", 0.0)
            contracts = outcome.get("contracts", 0)
            fill = outcome.get("price", signal.max_entry_price or 0.0)
            KINGS_PREEMPTION.last_order_status = outcome.get("status", "")
            KINGS_PREEMPTION.last_order_id = outcome.get("order_id", "") or ""
            KINGS_PREEMPTION.last_wager_usd = float(wager)
            self.grader.record(
                signal, display_ticker,
                outcome=outcome.get("status", "executed"),
                entry_price=float(fill), contracts=int(contracts),
                notional=float(fill) * int(contracts),
                order_id=outcome.get("order_id"),
            )
            if is_experimental:
                entry_cents = int(round(float(fill) * 100))
                window = "hourly" if signal.contract_type in ("60m", "hourly") else "15m"
                text_alert = experimental_bomb_banner(
                    signal, display_ticker, entry_cents, window,
                    exp_cfg.exp_mode, exp_cfg.exp_alloc_pct * 100.0,
                    kalshi_market_link(display_ticker),
                )
                buttons = None
            else:
                text_alert = royal_whale_alert(
                    signal, display_ticker, float(wager), int(contracts), float(fill),
                    outcome.get("status", ""), outcome.get("order_id"),
                    call_family=self._call_family_of(signal, outcome, call_tier),
                    # The STATIC third wallet (@l1lmanss) must render its own line
                    # with its real fill/skip outcome — it was omitted here, which
                    # is why the receipt once showed only two wallets.
                    shipmate=outcome.get("shipmate"),
                    # ONE consolidated Tier-3 line — never a message per member.
                    shipmates=outcome.get("shipmates"),
                    kaidonno=outcome.get("kaidonno"),
                    skubycx=outcome.get("skubycx"),
                    tenants=outcome.get("tenants"),
                )
                buttons = royal_buttons(display_ticker, signal.url) if ticker else None
        elif hourly_whale_blocked:
            # 🕒 1H WHALE GATE: ONE quiet single-line notice — no wallet receipts, no
            # balance read, no order, and NO baseline preemption. The call is logged
            # for the audit trail but deliberately not graded or escalated.
            self.logger.log_signal(
                signal, "skipped", error="hourly_whale_disabled", call_tier=call_tier,
                discord_message_id=mid,
            )
            # 🔔 The GROUP still hears about every hourly call even while the 1H
            # lane is OFF. This used to be a bare "⏸️ Skipped …" one-liner with
            # ``buttons = None`` — and because the outbound routing firewall only
            # releases a card to the whale group when it carries the THE BLACK PEARL
            # brand AND a real ``kalshi.com/markets/`` link, that line was
            # silently rerouted to the Admin DM. The group never saw it.
            # Now it is a FULL THE BLACK PEARL card + a deep-link button to the exact
            # pick, so the group can see the call and take it manually.
            text_alert = sanitize_outbound_text(
                dunecalls_vault_card(
                    signal,
                    display_ticker,
                    spot=spot,
                    status_line="⏸️ 1H WHALE LANE OFF — NOT auto-traded, no order placed.",
                    footer="👆 Tap the link or button below to open this exact contract.",
                ),
                brand=True,
            )
            # ONE deep-link button to the specific pick the Discord call named.
            # Deliberately NO one-tap bet callback: the lane is disabled, so the
            # group must never be offered an automated order.
            buttons = manual_pick_buttons(display_ticker, signal)
            # Still grade this blocked hourly pick WIN/LOSS when the market
            # settles, so the group tracks EVERY pick — even one the crew sat out
            # because the 1H lane is OFF.
            try:
                from btc_edge.kings_picks.wager_grader import get_wager_grader

                _clients = self.executor._exit_clients() if self.executor is not None else {}
                _client = _clients.get("ADMIN") or next(iter(_clients.values()), None)
                if _client is not None and ticker:
                    get_wager_grader().register_settlement_watch(
                        ticker=str(ticker or display_ticker),
                        side=str(signal.side or "yes").lower() or "yes",
                        client=_client,
                        clients=_clients,
                        entry_price_cents=_entry_cents_of(signal),
                    )
            except Exception as exc:  # noqa: BLE001 - a grade watch must never break the notice
                logger.debug("kings listener: hourly skip grade watch failed: %s", exc)
        elif ambiguous_held:
            # Part 2: the selector card was already composed above. No order fires.
            self.logger.log_signal(
                signal, "held", error="ambiguous_strike", call_tier=call_tier,
                discord_message_id=mid,
            )
        else:
            self.logger.log_signal(
                signal, "shadow", error="watch_only", call_tier=call_tier,
                discord_message_id=mid,
            )
            self.grader.record(signal, display_ticker, outcome="shadow")
            if is_experimental:
                entry_cents = int(round((signal.max_entry_price or 0.22) * 100))
                window = "hourly" if signal.contract_type in ("60m", "hourly") else "15m"
                text_alert = experimental_bomb_banner(
                    signal, display_ticker, entry_cents, window,
                    exp_cfg.exp_mode, exp_cfg.exp_alloc_pct * 100.0,
                    kalshi_market_link(display_ticker),
                )
                buttons = None
            else:
                text_alert = f"{signal_summary(signal, display_ticker, spot)}\n👀 SHADOW / WATCH ONLY"
                buttons = kalshi_buttons(display_ticker, signal) if ticker else None

        # A HELD longshot carries its own Force-15% buttons and must remember the
        # original signal so a tap can re-submit the exact blocked contract.
        held = bool(isinstance(outcome, dict) and outcome.get("held"))
        if held and isinstance(outcome, dict):
            call_id = str(outcome.get("call_id") or "").strip()
            if call_id:
                self._held_signals[call_id] = signal
                buttons = _force_button_markup(outcome.get("force_buttons"))

        # Compose the final card: brand + zero-leak firewall + MAJOR CAUTION banner
        # for risky wagers + a SEPARATE EXTRA CALL block when a secondary strike
        # was flagged. Returns the instant deterministic tactical blurb too.
        text_alert, call_family, blurb = self._compose_alert(
            signal, display_ticker, outcome, text_alert, call_tier=call_tier
        )
        if blurb and not hourly_whale_blocked:
            # ``_compose_alert`` already applied the brand line, so append the
            # instant tactical blurb WITHOUT re-branding (no duplicate header).
            # The 🕒 1H skip notice stays a single quiet line — no blurb.
            text_alert = sanitize_outbound_text(f"{text_alert}\n{blurb}")

        # --- ONE-CLEAN-MESSAGE RULE (GROUP) --------------------------------
        # Exactly ONE group card per Whale Call. The compact per-account roster
        # below replaces the wall of per-wallet receipt lines with a single
        # scannable summary. This is the ONLY roster emission: nothing downstream
        # (vault settlement card / grader card) re-posts this same call, and the
        # interactive Ambiguous-Strike selector NEVER lands in the group — it is
        # routed to the affected user's Private DM (see ``_send_strike_selector``).
        try:
            _primary_outcome = outcome if isinstance(outcome, dict) else None
            roster = format_group_roster(
                _primary_outcome,
                shipmate=outcome.get("shipmate") if isinstance(outcome, dict) else None,
                kaidonno=outcome.get("kaidonno") if isinstance(outcome, dict) else None,
                skubycx=outcome.get("skubycx") if isinstance(outcome, dict) else None,
                tenants=outcome.get("tenants") if isinstance(outcome, dict) else None,
                ambiguous_user="@Admin" if ambiguous_held else None,
            )
        except Exception as exc:  # noqa: BLE001 - a roster must never silence the call
            logger.debug("kings listener: group roster build failed: %s", exc)
            roster = ""
        if roster and not hourly_whale_blocked:
            # The 🕒 1H skip notice stays a SINGLE quiet line — no per-wallet roster.
            text_alert = sanitize_outbound_text(f"{text_alert}\n{roster}")

        # Phase 1: publish IMMEDIATELY (no Ollama wait). When the pre-alert already
        # went out, EDIT that same message in place with the real receipt — one
        # clean card, delivered in ~1s instead of waiting out the 20-30s order
        # ladder. Without a pre-alert (shadow / held / no edit transport) this is
        # exactly the original single post.
        message_id = None
        if pre_message_id is not None and self.edit_telegram is not None:
            try:
                await self.edit_telegram(pre_message_id, text_alert, parse_mode="HTML")
                message_id = pre_message_id
            except Exception as exc:  # noqa: BLE001 - fall back to a fresh post
                logger.warning("kings listener: pre-alert edit failed: %s", exc)
        if message_id is None:
            message_id = await self._send_and_capture(text_alert, buttons, parse_mode="HTML")

        # Discord primary-calls mirror (non-blocking queue). Same event key as the
        # pre-alert, so a live call is posted once and only edited if it changed.
        if hourly_whale_blocked:
            _dstatus = DISCORD_STATUS_1H_OFF
        elif ambiguous_held:
            _dstatus = DISCORD_STATUS_HELD
        elif live_allowed:
            _dstatus = DISCORD_STATUS_LIVE
        else:
            _dstatus = DISCORD_STATUS_SHADOW
        _discord_whale_call(signal, display_ticker, spot, mid, message_id,
                            status=_dstatus, call_tier=call_tier)

        # Phase 2: fire-and-forget Ollama tactical upgrade. Never blocks this path.
        # A held selector card is NOT upgraded: it is an operator prompt, not a
        # trade card, and an Ollama blurb would bury the tap buttons.
        if not ambiguous_held and not hourly_whale_blocked:
            # A disabled hourly skip is NOT narrated by Ollama — quiet by design.
            self._schedule_ollama(
                message_id,
                text_alert,
                signal,
                display_ticker,
                call_family,
                _entry_cents_of(signal, outcome),
            )

        # Admin failure telemetry: a failed or skipped whale entry must NEVER be
        # silent. The group card only shows one-line receipts, so the full Kalshi
        # API error payload / wallet skip reason goes to the Admin DM. This is the
        # diagnostic that makes the "alerts posted, zero orders" failure visible.
        if live_allowed:
            await self._report_admin_failure(signal, display_ticker, outcome)

    async def _send_and_capture(
        self, text: str, buttons: Any, *, parse_mode: str | None = None
    ) -> Any:
        """Post the whale card and return its Telegram ``message_id`` when known.

        ``send_telegram`` is a ``(text, markup)`` callable in production and in
        tests; the Telegram notifier returns the message id, a plain bool, or
        ``None``. All three shapes are tolerated so phase 2 can edit when possible
        and silently skip when the id is unavailable.

        ``parse_mode="HTML"`` is passed for the whale card: the card is authored as
        Telegram HTML by :mod:`btc_edge.kings_picks.opsec_formatter` and rendered
        literally (raw ``<b>``/``<u>`` tags on the operator's screen) without it.
        The text has already been through :func:`html_safe_text`, so any bare ``&``
        or ``<`` is escaped and the send cannot 400.
        """
        try:
            sent = await self.send_telegram(
                text, buttons, channel_type="knights_group", parse_mode=parse_mode
            )
        except TypeError:
            # A test/legacy sender that does not accept ``parse_mode``.
            try:
                sent = await self.send_telegram(text, buttons, channel_type="knights_group")
            except Exception as exc:  # noqa: BLE001 - an alert must always be attempted
                logger.warning("kings listener: telegram send failed: %s", exc)
                return None
        except Exception as exc:  # noqa: BLE001 - an alert must always be attempted
            logger.warning("kings listener: telegram send failed: %s", exc)
            return None
        if isinstance(sent, dict):
            return sent.get("message_id") or sent.get("result", {}).get("message_id")
        if isinstance(sent, int):
            return sent
        return None

    # -- whale-channel composition (caution banner, extra call, Ollama) --------
    def _call_family_of(self, signal: KingsSignal, outcome: Any, call_tier: str) -> str:
        """Resolve the official 3-family classification for ``signal``."""
        family = ""
        if isinstance(outcome, dict):
            family = str(outcome.get("call_family") or "").strip().upper()
        if family:
            return family
        cents = _entry_cents_of(signal, outcome)
        try:
            return classify_call_family(
                cents, tier=call_tier, text=getattr(signal, "raw_text", "") or ""
            )
        except Exception:  # noqa: BLE001 - classification must never block an alert
            return "REGULAR"

    def _compose_alert(
        self,
        signal: KingsSignal,
        ticker: str,
        outcome: Any,
        text_alert: str,
        *,
        call_tier: str,
    ) -> tuple[str, str, str]:
        """Append the MAJOR CAUTION banner + separated EXTRA CALL block, sanitize.

        Returns ``(text, family, tactical_blurb)``. Every string leaving this
        method has passed the zero-Discord-leak firewall and is branded THE BLACK PEARL.
        """
        family = self._call_family_of(signal, outcome, call_tier)
        cents = _entry_cents_of(signal, outcome)
        verdict = outcome.get("arbiter") if isinstance(outcome, dict) else None
        elapsed_ms = getattr(verdict, "elapsed_ms", None)
        verdict_text = getattr(verdict, "verdict_text", "") or ""

        blocks: list[str] = [str(text_alert or "")]
        if should_show_caution(ask_price_cents=cents or None, call_family=family):
            banner = format_caution_banner(
                ask_price_cents=cents or 1,
                call_family=family,
                alloc_pct=family_alloc_pct(family),
                arbiter_verdict=verdict_text,
                elapsed_ms=elapsed_ms,
            )
            if banner:
                blocks.append(banner)
        if _is_extra_call_signal(signal):
            shipmate = outcome.get("shipmate") if isinstance(outcome, dict) else None
            kaidonno = outcome.get("kaidonno") if isinstance(outcome, dict) else None
            skubycx = outcome.get("skubycx") if isinstance(outcome, dict) else None
            tenants = outcome.get("tenants") if isinstance(outcome, dict) else None
            try:
                receipt = dual_execution_receipt(
                    outcome, shipmate=shipmate, kaidonno=kaidonno,
                    skubycx=skubycx, tenants=tenants,
                )
            except Exception:  # noqa: BLE001 - decorative only
                receipt = ""
            block = format_extra_call_block(
                ticker=ticker,
                side=signal.side,
                call_family=family,
                entry_cents=cents or None,
                alloc_pct=family_alloc_pct(family),
                receipt=receipt,
                url=getattr(signal, "url", None),
            )
            if block:
                blocks.append(block)

        blurb = deterministic_tactical_blurb(
            ticker=ticker,
            side=signal.side,
            call_family=family,
            entry_cents=cents or None,
            strike_label=_strike_label(signal),
        )
        text = sanitize_outbound_text("\n".join(blocks), brand=True)
        # The card is authored as Telegram ``parse_mode="HTML"`` (``<b>``/``<u>``
        # banners). Sending it without an escape pass meant either raw tags in the
        # group or — worse — an HTTP 400 whenever a Kalshi error body carried a bare
        # ``&``/``<``. ``html_safe_text`` keeps our allow-listed tags and escapes
        # everything else, so the card can ride parse_mode="HTML" safely.
        return html_safe_text(text), family, blurb

    async def _two_phase_ollama(
        self,
        message_id: Any,
        base_text: str,
        signal: KingsSignal,
        ticker: str,
        family: str,
        cents: int,
    ) -> None:
        """Phase 2: swap the deterministic blurb for the model's tactical read.

        Runs as a fire-and-forget task so order placement and the first Telegram
        card stay under 50ms. A cold/offline Ollama simply never fires the edit.
        """
        try:
            blurb = await generate_ollama_blurb(
                ticker=ticker,
                side=signal.side,
                call_family=family,
                entry_cents=cents or None,
                strike_label=_strike_label(signal),
                spot=self.get_spot(),
            )
        except Exception as exc:  # noqa: BLE001 - phase 2 must never raise
            logger.debug("kings listener: ollama blurb failed: %s", exc)
            return
        if not blurb or self.edit_telegram is None or message_id is None:
            return
        try:
            await self.edit_telegram(
                message_id, sanitize_outbound_text(f"{base_text}\n{blurb}", brand=True)
            )
        except Exception as exc:  # noqa: BLE001 - a failed edit is cosmetic only
            logger.debug("kings listener: telegram edit failed: %s", exc)

    def _schedule_ollama(
        self,
        message_id: Any,
        base_text: str,
        signal: KingsSignal,
        ticker: str,
        family: str,
        cents: int,
    ) -> None:
        """Queue the phase-2 Ollama edit on the running loop (non-blocking)."""
        if self.edit_telegram is None:
            return
        try:
            task = asyncio.create_task(
                self._two_phase_ollama(message_id, base_text, signal, ticker, family, cents)
            )
        except RuntimeError:
            # No running loop (sync test path) — phase 2 is optional, so skip it.
            return
        self._ollama_tasks.add(task)
        task.add_done_callback(self._ollama_tasks.discard)

    async def _report_admin_failure(
        self,
        signal: KingsSignal,
        ticker: str,
        outcome: Any,
    ) -> None:
        """Push a failed/skipped whale entry to the Admin DM with the raw payload.

        ``execution_failures`` already knows which accounts genuinely traded vs.
        skipped/rejected. When it returns anything, the operator gets the receipt
        lines, the human reason per account, and the raw primary/member outcome
        dicts (including Kalshi's ``error`` text) so a rejected entry is never a
        mystery. Telemetry failures are swallowed — alerting must never crash the
        listener.
        """
        if not isinstance(outcome, dict):
            return
        shipmate = outcome.get("shipmate")
        kaidonno = outcome.get("kaidonno")
        skubycx = outcome.get("skubycx")
        tenants = outcome.get("tenants")
        try:
            failures = execution_failures(outcome, shipmate, kaidonno, skubycx, tenants)
        except Exception as exc:  # noqa: BLE001 - telemetry must never crash the listener
            logger.warning("kings listener: execution_failures raised: %s", exc)
            return
        if not failures:
            return
        try:
            raw_call = clean_whale_text(getattr(signal, "raw_text", "") or "")
        except Exception:  # noqa: BLE001
            raw_call = str(getattr(signal, "raw_text", "") or "")[:400]
        # Keep the echoed whale call SHORT and single-instance. ``clean_whale_text``
        # de-duplicates the DOM bridge's repeated embed and drops the ``·``/``,``
        # separator noise, so this line reads as one call instead of the same
        # message pasted twice with stray commas.
        raw_call = " ".join(str(raw_call).split())[:400]
        # The raw outcome dicts are diagnostic gold but unreadable when dumped as
        # one giant JSON blob. Render each lane's *actionable* fields on its own
        # short line and keep the full payload as a compact single-line tail.
        def _lane_summary(lane: Any) -> str:
            if not isinstance(lane, dict):
                return "no result"
            bits: list[str] = []
            for key in ("status", "reason", "code"):
                value = str(lane.get(key) or "").strip()
                if value:
                    bits.append(f"{key}={value}")
            contracts = lane.get("contracts")
            if contracts not in (None, "", 0, "0"):
                bits.append(f"contracts={contracts}")
            try:
                cents = int(round(float(lane.get("price") or 0.0) * 100))
            except (TypeError, ValueError):
                cents = 0
            if cents:
                bits.append(f"price={cents}c")
            order_id = str(lane.get("order_id") or "").strip()
            if order_id:
                bits.append(f"order={short_order_id(order_id)}")
            recovered = str(lane.get("recovered_from") or "").strip()
            if recovered:
                bits.append(f"recovered_from={recovered}")
            return " | ".join(bits) or "no result"

        # A HOLD_MANUAL longshot is a deliberate SHIELD, not a crash. Titling it
        # "EXECUTION FAILURE" made the operator read a protective skip as breakage.
        #
        # ONE lane skipping must NEVER brand a call that DID fire as a failure: a
        # member balance skip alongside a filled ADMIN is a partial fill, not an
        # execution failure. The failure header is reserved for "no lane traded".
        def _lane_filled(lane: Any) -> bool:
            if not isinstance(lane, dict):
                return False
            return str(lane.get("status") or "").strip().lower() in (
                "executed",
                "filled",
                "partial",
                "placed",
            )

        shielded = "arbiter_hold_manual" in " ".join(str(f) for f in failures)
        tenant_filled = any(
            _lane_filled(v) for v in (tenants or {}).values()
        ) if isinstance(tenants, dict) else False
        any_filled = any(
            _lane_filled(lane) for lane in (outcome, shipmate, kaidonno, skubycx)
        ) or tenant_filled
        if shielded:
            header = "🛡️ WHALE CALL SHIELDED (manual review)"
            detail_label = "🛡️ Shield Detail (nothing was risked):"
        elif any_filled:
            header = "🔔 WHALE CALL — LANE SKIPPED (the call DID fire)"
            detail_label = "🔍 Lane Detail:"
        else:
            header = "⚠️ WHALE CALL EXECUTION FAILURE"
            detail_label = "🔍 Failure Detail:"
        lines: list[str] = [
            header,
            f"📜 Contract: {ticker or '(unresolved ticker)'}",
            "━━━━━━━━━━━━━━━━━━━━━━",
            "🏦 Live Execution Receipt:",
            dual_execution_receipt(primary=outcome, shipmate=shipmate, kaidonno=kaidonno, skubycx=skubycx, tenants=tenants),
            "━━━━━━━━━━━━━━━━━━━━━━",
            detail_label,
        ]
        lines.extend(f"• {failure}" for failure in failures)
        lines.append("")
        lines.append("🧾 Lane outcomes:")
        lines.append(f"• ADMIN  → {_lane_summary(outcome)}")
        if shipmate is not None:
            lines.append(f"• ⚓ SHIPMATE (@l1lmanss) → {_lane_summary(shipmate)}")
        if kaidonno is not None:
            lines.append(f"• ⚓ KAIDONNO (@kaidonno) → {_lane_summary(kaidonno)}")
        if skubycx is not None:
            lines.append(f"• 🦈 SKUBYCX (@skubycx) → {_lane_summary(skubycx)}")
        if isinstance(tenants, dict):
            for account_key, outcome in tenants.items():
                from btc_edge.kings_picks.links import _tenant_label

                lines.append(f"• {_tenant_label(account_key)} → {_lane_summary(outcome)}")
        if raw_call:
            lines.append("")
            lines.append(f"🗣️ Whale Call: {raw_call}")
        # Zero-leak firewall: the raw Discord text and the Kalshi error bodies are
        # both echoed here, so the finished card is scrubbed like every other
        # outbound whale message. ``sanitize_outbound_text`` never raises.
        text = sanitize_outbound_text("\n".join(line for line in lines if line is not None))
        try:
            await self.send_telegram(text, None, channel_type="admin_dm")
        except Exception as exc:  # noqa: BLE001 - never let telemetry break the bridge
            logger.warning("kings listener: admin failure telemetry send failed: %s", exc)

    async def simulate_call(self, text: str) -> dict[str, Any]:
        """End-to-end dry-run of the whale pipeline (one step short of the exchange).

        Parses ``text`` through the exact signal pipeline, resolves the live 15m
        ticker, queries live Kalshi equity, sizes the 60% royal wager + baseline
        10-20% cap, exercises the preemption bounce (NORMAL -> PREEMPTED -> NORMAL),
        logs to the audit DB, and fires the 👑💥🚨 Telegram blast. Returns a compact
        summary dict (never raises).
        """
        signal = parse_kings_signal(text)
        if signal is None:
            return {"status": "error", "error": "unparseable sample"}

        # Classify the dry-run call exactly like the live path so the audio cue
        # matches the tier the operator would really hear.
        call_tier = (
            classify_call_tier(text)
            or getattr(signal, "call_tier", None)
            or "STANDARD"
        )
        if str(getattr(signal, "call_tier", "")).upper() == "EXPERIMENTAL":
            call_tier = "EXPERIMENTAL"
        signal.call_tier = call_tier

        # Part 3 — TIER-AWARE AUDIO (dry-run): bomb cue vs regular whale cue.
        if self.config.sound_enabled:
            play_call_sound(
                self._call_family_of(signal, None, call_tier),
                fallback=self.config.sound_path,
            )

        ticker = await self._resolve_ticker()
        display_ticker = ticker or "KXBTC15M"
        spot = self.get_spot()

        # Dry-run the 60% royal wager WITHOUT transmitting to the exchange.
        if self.executor is not None and hasattr(self.executor, "simulate"):
            outcome = await self.executor.simulate(signal)
        else:
            outcome = {"status": "error", "error": "no_executor"}

        wager = float(outcome.get("wager_usd", 0.0))
        contracts = int(outcome.get("contracts", 0))
        fill = float(outcome.get("price", signal.max_entry_price or 0.0))
        status = str(outcome.get("status", "error"))

        # Preemption bounce: NORMAL -> PREEMPTED (same ticker) -> NORMAL (rollover).
        preempted_now = False
        auto_bounced = True
        if ticker:
            KINGS_PREEMPTION.preempt(ticker)
            preempted_now = KINGS_PREEMPTION.is_preempted(ticker)
            # Simulate the 15m window rolling to a fresh ticker -> auto-bounce.
            auto_bounced = not KINGS_PREEMPTION.is_preempted(ticker + "-NEXT")
            KINGS_PREEMPTION.clear()

        # Baseline cap (10-20%) for comparison in the dry-run report.
        baseline_min, baseline_max = (0.10, 0.20)
        try:
            from btc_edge.kings_picks.state import baseline_pct_bounds

            baseline_min, baseline_max = baseline_pct_bounds()
        except Exception:  # noqa: BLE001
            pass

        # Log the dry-run to the audit DB (tagged with its STANDARD/EXPERIMENTAL tier).
        self.logger.log_signal(
            signal, status, order_id=None, filled=0, error=outcome.get("error"),
            call_tier=getattr(signal, "call_tier", "STANDARD"),
        )

        text_alert = royal_whale_alert(
            signal, display_ticker, wager, contracts, fill,
            f"{status} (DRY-RUN)", outcome.get("order_id"),
        )
        await self.send_telegram(
            text_alert, royal_buttons(display_ticker, signal.url) if ticker else None
        )

        return {
            "status": status,
            "ticker": display_ticker,
            "wager_usd": wager,
            "contracts": contracts,
            "price": fill,
            "equity_usd": float(outcome.get("equity_usd", 0.0)),
            "baseline_min_pct": baseline_min,
            "baseline_max_pct": baseline_max,
            "preempted_now": preempted_now,
            "auto_bounced": auto_bounced,
            "spot": spot,
        }

    # -- run loops --------------------------------------------------------------

    async def _rest_poll_loop(self) -> None:
        """1.5s REST fallback poller (works even when the gateway is blocked).

        Only NEW messages are processed — already-seen ids are deduped and the
        startup watermark primes past messages so old calls are never replayed.

        DISABLED in bridge-only mode: returns immediately so Python never pings
        ``discord.com/api`` (the exact behaviour that suspended the old account).
        """
        if self.bridge_mode:
            logger.info("Direct Discord REST polling DISABLED (bridge-only mode)")
            return
        while True:
            try:
                msgs = await self.fetch_messages(5)
                if msgs:
                    self.status = "CONNECTED"
                    self._heartbeat_ns = time.monotonic_ns()
                    for m in reversed(msgs):
                        # REST messages carry no guild_id; they come from the configured channel.
                        if self.bridge_guard.check(m, assumed_guild_id=str(self.config.guild_id)).admit:
                            await self._dedup_handle(m)
            except Exception as exc:  # noqa: BLE001 - poller never dies
                logger.debug("kings REST poll loop error: %s", exc)
            await asyncio.sleep(REST_POLL_SECONDS)

    async def _gateway_loop(self) -> None:
        """Direct Discord WebSocket gateway — DISABLED in bridge-only mode.

        Opening a gateway session with a revoked token is what triggered the
        account suspension, so this returns immediately by default.
        """
        if self.bridge_mode:
            logger.info("Direct Discord gateway DISABLED (bridge-only mode)")
            return
        import websockets

        backoff = 1.0
        while True:
            if not self.config.discord_token:
                self.status = "WAITING_FOR_CREDENTIALS"
                await asyncio.sleep(5.0)
                continue
            auth = await self.identify_auth()
            if auth is None:
                # A configured-but-rejected token is NOT "waiting for credentials" —
                # say so explicitly so the operator sees the dead credential instead
                # of assuming the bridge is idle.
                self.status = "AUTH_FAILED" if self.config.discord_token else "WAITING_FOR_CREDENTIALS"
                await asyncio.sleep(10.0)
                continue
            self.status = "CONNECTING"
            try:
                async with websockets.connect(DISCORD_GATEWAY) as ws:
                    hello = json.loads(await ws.recv())
                    interval = hello["d"]["heartbeat_interval"] / 1000.0
                    identify: dict[str, Any] = {
                        "op": 2,
                        "d": {
                            "token": self._token,
                            "properties": {"os": "linux", "browser": "kingspicks", "device": "kingspicks"},
                        },
                    }
                    if self._is_bot:
                        identify["d"]["intents"] = (1 << 9) | (1 << 15)
                    await ws.send(json.dumps(identify))

                    async def _heartbeat(interval: float = interval) -> None:
                        while True:
                            await asyncio.sleep(interval)
                            await ws.send(json.dumps({"op": 1, "d": None}))

                    hb = asyncio.create_task(_heartbeat())
                    try:
                        self.status = "CONNECTED"
                        self._heartbeat_ns = time.monotonic_ns()
                        async for raw in ws:
                            self._heartbeat_ns = time.monotonic_ns()
                            try:
                                payload = json.loads(raw)
                            except json.JSONDecodeError:
                                continue
                            if payload.get("op") == 0 and payload.get("t") == "MESSAGE_CREATE":
                                d = payload.get("d") or {}
                                if (int(d.get("channel_id", 0) or 0) == self.config.channel_id
                                        and self.bridge_guard.check(d).admit):
                                    await self._dedup_handle(d)
                    finally:
                        hb.cancel()
                        with contextlib.suppress(asyncio.CancelledError):
                            await hb
            except Exception as exc:  # noqa: BLE001
                logger.warning("kings gateway error: %s — retry in %.0fs", exc, backoff)
                self.status = "RECONNECTING"
            await asyncio.sleep(backoff)
            backoff = min(backoff * 2.0, 60.0)

    async def _pulse_loop(self) -> None:
        """Command Deck heartbeat for the bridge lane (never raises).

        ``ComponentSupervisor`` declares ``discord-bridge`` DEAD when this
        heartbeat goes stale for 45s, so it must keep beating even when no whale
        call arrives — liveness means "the listener process is still running",
        not "a message arrived". A silent bridge is exactly the outage this
        supervisor exists to catch.
        """
        while True:
            try:
                from btc_edge.web.app import get_ops_monitor

                get_ops_monitor().beat("discord-bridge", {"detail": self.status})
            except Exception:  # noqa: BLE001 - a heartbeat must never kill the bridge
                pass
            await asyncio.sleep(10.0)

    async def run(self) -> None:
        """Run the passive bridge (+ optional direct Discord loops) forever."""
        await self._start_http_server()
        try:
            if self.bridge_mode:
                # ZERO discord.com calls. The Firefox bridge on 127.0.0.1:<port> is the
                # only ingestion path; a revoked token can never suspend the account.
                self._load_last_seen()
                self.status = BRIDGE_STATUS
                logger.info(
                    "KingsPicks BRIDGE-ONLY passive mode: 0 direct discord.com calls; "
                    "listening on 127.0.0.1:%d (max message age %.0fs)",
                    self.port, self.max_age_seconds,
                )
                tasks = [self._grading_loop(), self._pulse_loop()]
            else:
                await self._prime_watermark()
                tasks = [
                    self._grading_loop(),
                    self._pulse_loop(),
                    self._gateway_loop(),
                    self._rest_poll_loop(),
                ]
            await asyncio.gather(*tasks)
        finally:
            # ALWAYS release port 4555. The ComponentSupervisor respawns this lane
            # by CANCELLING ``run()``; without this ``finally`` the aiohttp runner
            # leaks and the replacement cannot bind the bridge port.
            with contextlib.suppress(Exception):
                await self._stop_http_server()

    # -- grading ----------------------------------------------------------------

    async def _grade_pending(self) -> None:
        """Grade recorded KingsPicks trades against Kalshi settled 15m markets."""
        if self.kalshi_client is None:
            return
        settled = await self.kalshi_client.get_settled_btc_markets(limit=50)
        self.grader.grade_from_settled_markets(settled)
        await self._grade_whale_ledger()
        await self._grade_wager_ledger()

    async def _grade_wager_ledger(self) -> None:
        """Drive the WAGER grader's reconciliation backstop (PATH B retry).

        The one-shot ``watch_settlement`` watcher gives up after
        ``SETTLEMENT_POLL_MAX_S``; hourly/daily markets settle slower, so this
        sweep re-checks every pending wager against Kalshi until it stamps a
        result — guaranteeing EVERY wager eventually posts its "🏁 WAGER GRADED"
        card. Never raises.
        """
        try:
            from btc_edge.kings_picks.wager_grader import get_wager_grader

            _clients = self.executor._exit_clients() if self.executor is not None else {}
            client = (
                _clients.get("ADMIN")
                or next(iter(_clients.values()), None)
                or self.kalshi_client
            )
            if client is None:
                return
            results = await get_wager_grader().reconcile_pending(
                client=client, clients=_clients
            )
            for res in results:
                if res.get("status") == "graded":
                    logger.info(
                        "kings listener: wager grader reconciled %s", res.get("ticker")
                    )
        except Exception as exc:  # noqa: BLE001 - grading must never crash the loop
            logger.debug("kings listener: wager grader reconcile failed: %s", exc)

    async def _grade_whale_ledger(self) -> list[dict[str, Any]]:
        """Settle every PENDING Whale Grader row and post its showcase card.

        For each tracked ticker still open in the ledger we hit
        ``GET /trade-api/v2/markets/{ticker}`` and grade as soon as Kalshi reports
        ``status in ("settled", "finalized")`` with a resolvable result. A WIN,
        LOSS or SHIELD_SAVED row then triggers the full "OFFICIAL VERDICT &
        3-FAMILY SHOWCASE" card to the whale channel. Never raises.
        """
        store = self.grader_store
        if store is None or self.kalshi_client is None:
            return []
        graded: list[dict[str, Any]] = []
        try:
            tickers = store.pending_tickers()
        except Exception as exc:  # noqa: BLE001 - grading must never crash the loop
            logger.warning("kings listener: grader pending_tickers failed: %s", exc)
            return []
        for ticker in tickers:
            try:
                market = await self.kalshi_client.get_market(ticker)
            except Exception as exc:  # noqa: BLE001 - a dead market must not stop the loop
                logger.debug("kings listener: get_market(%s) failed: %s", ticker, exc)
                continue
            try:
                graded.extend(store.grade_from_market(market))
            except Exception as exc:  # noqa: BLE001
                logger.warning("kings listener: grade_from_market(%s) failed: %s", ticker, exc)
        for row in graded:
            await self._post_grader_card(row)
        return graded

    async def _post_grader_card(self, row: dict[str, Any]) -> None:
        """Emit the spectacular WHALE GRADER OFFICIAL VERDICT card for ``row``."""
        store = self.grader_store
        if store is None:
            return
        try:
            stats, overall = store.showcase_stats()
            card = format_whale_grader_showcase_card(
                row,
                family_stats=stats,
                overall=overall,
                admin_payout=self._account_payout(ADMIN_ACCOUNT_KEY),
                shipmate_payout=self._account_payout("SHIPMATE"),
                kaidonno_payout=self._account_payout("KAIDONNO"),
                skubycx_payout=self._account_payout(SKUBCYCX_ACCOUNT_KEY),
            )
        except Exception as exc:  # noqa: BLE001 - a grading card must never crash the loop
            logger.warning("kings listener: grader card failed: %s", exc)
            return
        try:
            # The showcase card is authored as Telegram HTML (29 ``<b>``/``<u>``/
            # ``<code>`` tags in :mod:`btc_edge.kings_picks.whale_grader`), so it
            # MUST ride ``parse_mode="HTML"`` or the operator sees raw markup.
            # ``html_safe_text`` keeps those tags and escapes anything else.
            await self.send_telegram(
                html_safe_text(card), None, channel_type="knights_group", parse_mode="HTML"
            )
        except TypeError:
            # A sender that predates ``parse_mode`` support.
            try:
                await self.send_telegram(card, None, channel_type="knights_group")
            except Exception as exc:  # noqa: BLE001
                logger.warning("kings listener: grader card send failed: %s", exc)
        except Exception as exc:  # noqa: BLE001
            logger.warning("kings listener: grader card send failed: %s", exc)

    def _account_payout(self, account_key: str) -> dict[str, Any] | None:
        """Live vault payout snapshot for one wallet (None when unavailable).

        The reserve/floor math comes from the wallet config store; the P&L and
        W/L record come from the whale score ledger when the executor carries
        one. A ``TypeError`` (older store without ``ledger=``) falls back to the
        config-only snapshot so a mixed-version deploy still renders the card.
        """
        store = getattr(self.executor, "wallet_config_store", None)
        if store is None:
            return None
        ledger = getattr(self.executor, "score_store", None)
        try:
            return store.account_payout(account_key, ledger)
        except TypeError:
            try:
                return store.account_payout(account_key)
            except Exception as exc:  # noqa: BLE001 - cosmetic block only
                logger.debug(
                    "kings listener: account_payout(%s) failed: %s", account_key, exc
                )
                return None
        except Exception as exc:  # noqa: BLE001 - cosmetic block only
            logger.debug("kings listener: account_payout(%s) failed: %s", account_key, exc)
            return None

    async def _grading_loop(self) -> None:
        """Periodically settle recorded calls (never raises)."""
        while True:
            try:
                await self._grade_pending()
            except Exception as exc:  # noqa: BLE001
                logger.debug("kings grading loop error: %s", exc)
            await asyncio.sleep(60.0)

    # -- on-demand grader commands (/grades, /showcase) -------------------------
    async def handle_grades_command(self) -> str:
        """Return the on-demand ``/grades`` showcase card text (never raises)."""
        store = self.grader_store
        if store is None:
            return "🏴‍☠️ THE BLACK PEARL\n\n⚠️ Whale Grader is not wired in this process."
        try:
            stats, overall = store.showcase_stats()
            return format_showcase_only(
                family_stats=stats,
                overall=overall,
                admin_payout=self._account_payout(ADMIN_ACCOUNT_KEY),
                shipmate_payout=self._account_payout("SHIPMATE"),
                kaidonno_payout=self._account_payout("KAIDONNO"),
                skubycx_payout=self._account_payout(SKUBCYCX_ACCOUNT_KEY),
            )
        except Exception as exc:  # noqa: BLE001 - a command must never crash the listener
            logger.warning("kings listener: /grades failed: %s", exc)
            return "🏴‍☠️ THE BLACK PEARL\n\n⚠️ Grader stats unavailable right now."

    async def handle_showcase_command(self) -> str:
        """``/showcase`` is an alias of ``/grades`` for the module leaderboard."""
        return await self.handle_grades_command()

    async def handle_force_callback(
        self, callback_data: str, account_key: str | None = None
    ) -> dict[str, Any]:
        """Handle a ``[⚡ Force 15% Entry]`` tap from the whale channel.

        ``callback_data`` is ``wl_force:<ACCOUNT>:<call_id>``. The held signal is
        re-submitted on the tapped wallet only, at the hard-capped 15% band.
        """
        text = str(callback_data or "").strip()
        if not text.startswith(FORCE_CALLBACK_PREFIX):
            return {"status": "error", "error": "not a force callback"}
        parts = text.split(":", 2)
        if len(parts) < 3:
            return {"status": "error", "error": "malformed force callback"}
        acct = str(account_key or parts[1]).strip().upper()
        call_id = parts[2].strip()
        executor = self.executor
        if executor is None or not hasattr(executor, "force_longshot_entry"):
            return {"status": "error", "error": "executor cannot force entries"}
        signal = self._held_signals.get(call_id)
        try:
            outcome = await executor.force_longshot_entry(call_id, acct, signal=signal)
        except Exception as exc:  # noqa: BLE001 - a tap must never crash the listener
            logger.error("kings listener: force entry failed: %s", exc)
            return {"status": "error", "error": str(exc)[:160], "call_id": call_id}
        try:
            receipt = dual_execution_receipt(
                outcome,
                shipmate=outcome.get("shipmate") if isinstance(outcome, dict) else None,
                kaidonno=outcome.get("kaidonno") if isinstance(outcome, dict) else None,
                skubycx=outcome.get("skubycx") if isinstance(outcome, dict) else None,
                tenants=outcome.get("tenants") if isinstance(outcome, dict) else None,
            )
            await self.send_telegram(
                sanitize_outbound_text(f"⚡ FORCED 15% ENTRY ({acct})\n{receipt}", brand=True),
                None,
                channel_type="knights_group",
            )
        except Exception as exc:  # noqa: BLE001 - the force already fired
            logger.debug("kings listener: force receipt send failed: %s", exc)
        return outcome

    async def handle_strike_selector_callback(
        self, callback_data: str, account_key: str | None = None
    ) -> dict[str, Any]:
        """Handle a 1-Click Strike Selector tap (``strike_sel:<call_id>:<ticker>``).

        An ambiguous whale strike is HELD rather than guessed. The operator's tap
        supplies the exact contract, so the original signal is re-submitted with
        ``ticker`` set to the chosen candidate. A tap must never crash the bridge
        and must never double-fire: the held entry is popped after the attempt.
        """
        ticker = selector_payload(callback_data)
        if not ticker:
            return {"status": "error", "error": "not a strike selector callback"}
        call_id = selector_call_id(callback_data) or ""
        signal = self._held_signals.get(call_id) if call_id else None
        if signal is None:
            signal = self._held_selectors.get(ticker.upper())
        if signal is None:
            return {
                "status": "error",
                "error": "selector expired or unknown",
                "call_id": call_id,
                "ticker": ticker,
            }
        executor = self.executor
        if executor is None:
            return {"status": "error", "error": "no_executor", "ticker": ticker}
        # Claim the hold first so a double tap cannot submit two orders.
        if call_id:
            self._held_signals.pop(call_id, None)
        self._held_selectors.pop(ticker.upper(), None)
        signal.ticker = ticker
        try:
            outcome = await executor.execute(signal)
        except Exception as exc:  # noqa: BLE001 - a tap must never crash the listener
            logger.error("kings listener: strike selector execute failed: %s", exc)
            return {"status": "error", "error": str(exc)[:160], "ticker": ticker}
        try:
            receipt = dual_execution_receipt(
                outcome,
                shipmate=outcome.get("shipmate") if isinstance(outcome, dict) else None,
                kaidonno=outcome.get("kaidonno") if isinstance(outcome, dict) else None,
                skubycx=outcome.get("skubycx") if isinstance(outcome, dict) else None,
                tenants=outcome.get("tenants") if isinstance(outcome, dict) else None,
            )
            await self.send_telegram(
                sanitize_outbound_text(
                    f"🎯 STRIKE SELECTED — {ticker}\n{receipt}", brand=True
                ),
                None,
                channel_type="knights_group",
            )
        except Exception as exc:  # noqa: BLE001 - the order already fired
            logger.debug("kings listener: selector receipt send failed: %s", exc)
        return outcome

    # -- telemetry --------------------------------------------------------------

    @property
    def heartbeat_age_seconds(self) -> float:
        if self._heartbeat_ns == 0.0:
            return -1.0
        return (time.monotonic_ns() - self._heartbeat_ns) / 1e9

    def status_report(self) -> dict[str, Any]:
        preempted = KINGS_PREEMPTION.is_preempted(None)
        bridge = self.bridge_mode
        bridge_hb = (
            (time.monotonic_ns() - self._bridge_heartbeat_ns) / 1e9
            if self._bridge_heartbeat_ns
            else -1.0
        )
        return {
            "status": BRIDGE_STATUS if bridge else self.status,
            "heartbeat_age_seconds": round(self.heartbeat_age_seconds, 1),
            "bridge_heartbeat_age_seconds": round(bridge_hb, 1),
            "bridge_connected": self._bridge_connected,
            "bridge_mode": bridge,
            "bridge_port": self.port,
            "ingestion": (
                "bridge-only (port 4555, zero direct discord API)"
                if bridge
                else "discord-gateway+rest"
            ),
            "listener_start_epoch": round(self.listener_start_epoch, 1),
            "max_age_seconds": self.max_age_seconds,
            "fresh_processed": self._fresh_processed,
            "stale_rejected": self._stale_rejected,
            "seen_ids_cached": len(self._seen_ids),
            "last_message_id": self._last_message_id,
            "mode": "ACTIVE - 60% ROYAL WAGER" if self.active_flag.active else "STANDBY - SHADOW LOGGING",
            "calls_logged": self._calls_logged,
            "channel_id": self.config.channel_id,
            "guild_id": self.config.guild_id,
            "has_token": bool(self.config.discord_token),
            "auth_ok": True if bridge else self._auth_ok,
            "auth_error": "" if bridge else self._auth_error,
            "preempted_ticker": KINGS_PREEMPTION.active_king_ticker if preempted else None,
            "last_order_status": KINGS_PREEMPTION.last_order_status,
            "last_order_id": KINGS_PREEMPTION.last_order_id,
            "last_wager_usd": round(KINGS_PREEMPTION.last_wager_usd, 2),
            "kings_alloc_pct": self.config.kings_alloc_pct,
            "baseline_min_pct": self.config.baseline_min_pct,
            "baseline_max_pct": self.config.baseline_max_pct,
        }

    async def test_ping(self) -> list[dict[str, Any]]:
        """Fetch the last 3 real messages and parse them (for /kings_test_ping).

        Bridge-only mode returns [] (no direct Discord calls are ever made).
        """
        if self.bridge_mode:
            return []
        msgs = await self.fetch_messages(3)
        ticker = await self._resolve_ticker()
        out: list[dict[str, Any]] = []
        for m in msgs:
            text = self._extract_text(m)
            sig = parse_kings_signal(text)
            out.append({
                "id": m.get("id"),
                "text": text[:120],
                "parsed_side": sig.side if sig else None,
                "strike": sig.strike_price if sig else None,
                "link": kalshi_market_link(ticker),
            })
        return out

    def start_background(self) -> asyncio.Task:
        """Schedule ``run()`` as a background task on the running loop."""
        return asyncio.create_task(self.run(), name="kings-picks-discord")


