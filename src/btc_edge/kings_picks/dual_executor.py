"""Dual-account Kalshi execution engine for BTC-Edge + Partner.

Primary account (BTC-Edge): runs the standard models AND executes THE BLACK PEARL.

Partner account (@knowthyself777): mirrors EVERY whale call on its own wallet and
its own budget (STANDARD, BOMB and EXPERIMENTAL alike). A whale call that only
reaches the ADMIN wallet is the production bug this module exists to prevent —
both wallets must fire on the same contract at the same reference price.

The two wallets are fully isolated: partner failures can never block (or corrupt)
primary execution. Routing contract:

* ``execute_primary_only``  -> primary wallet, never touches the partner wallet.
* ``execute_whale_signal``  -> both wallets, independently sized and submitted.
* ``plan_*``                -> dry-run, no orders transmitted.
"""

from __future__ import annotations

import asyncio
import contextlib
import contextvars
import logging
import math
import re
import time
from dataclasses import dataclass
from typing import Any

from btc_edge.execution.exposure_lock import (
    DEFAULT_TICKER_LOCK_TTL_SEC,
    WHALE_PRIMARY_ACCOUNT_ID,
    release_ticker_lock,
    try_acquire_ticker_lock,
)
from btc_edge.kings_picks.executor import KalshiExecutor as PrimaryKalshiExecutor
from btc_edge.kings_picks.executor import fetch_equity
from btc_edge.kings_picks.longshot_arbiter import (
    DECISION_AUTO_LONGSHOT,
    DECISION_AUTO_STANDARD,
    FAMILY_LONGSHOT,
    LONGSHOT_ALLOC_PCT,
    ArbiterVerdict,
    classify_call_family,
    evaluate_longshot_gate,
)
from btc_edge.kings_picks.signal_parser import (
    ACTION_EXIT,
    ACTION_OPEN,
    EXIT_FULL,
    EXIT_PARTIAL,
    KingsSignal,
    classify_call_tier,
    is_flip_exit,
)
from btc_edge.kings_picks.wallet_store import (
    ADMIN_ACCOUNT_KEY,
    PARTNER_ACCOUNT_KEY,
    SHIPMATE_ACCOUNT_KEY,
    KAIDONNO_ACCOUNT_KEY,
    TIER_LONGSHOT,
    call_scale,
    contracts_for,
    make_call_id,
    whale_hourly_enabled,
)

#: Full-access tenant @skubycx (6141174343) account key. Tenant-vault-backed (its
#: OWN Kalshi credentials live in ``data/tenants.db``), not an ``.env`` static lane.
SKUBCYCX_ACCOUNT_KEY = "USER_6141174343"

logger = logging.getLogger(__name__)
# WHALE CALL SERIALIZATION + 15-MINUTE PRIORITY
# ---------------------------------------------------------------------------
# At 8:51 PM an hourly call (KXBTCD-26NOV0821-T75099.99) and a 15-minute call
# (KXBTC15M-26NOV082100-00) arrived in the SAME SECOND. Both lanes fired
# concurrently, so two ``GET /portfolio/balance`` + two order submissions hit
# Kalshi in the same millisecond. One balance read came back degraded and the
# ADMIN wallet sized to ``$0.00 (0 contracts)``.
#
# This gate does two things and nothing else:
#   1. SERIALIZES every whale order placement — one call is planned, sized and
#      transmitted at a time, so simultaneous Discord messages can never race.
#   2. Lets a 15-minute ``KXBTC15M`` call JUMP THE QUEUE: an hourly call waits one
#      short grace window while any 15m call is pending/executing.
_WHALE_HOURLY_GRACE_S = 0.35

#: Contract types that identify an HOURLY (60m/1h) whale call.
_HOURLY_CONTRACT_TYPES: frozenset[str] = frozenset({"60m", "hourly", "1h", "60 min"})

#: Ticker prefixes that only ever appear on the hourly series.
_HOURLY_TICKER_MARKERS: tuple[str, ...] = ("KXBTCD", "KXBTC1H", "KXETHD")

#: Exact phrases in the raw whale text that mark an hourly market.
_HOURLY_TEXT_MARKERS: tuple[str, ...] = ("hourly market", "hourly btc", "60m market", "1h market")


def _is_hourly_whale_call(signal: Any, ticker: Any = None) -> bool:
    """True when this whale call targets an HOURLY (``KXBTCD``) contract.

    Detection order (any hit wins):
      1. ``signal.contract_type`` in {60m, hourly, 1h, 60 min}
      2. ``"KXBTCD"`` (or another hourly series prefix) inside the ticker
      3. an explicit "Hourly market" phrase in the raw whale text
    """
    kind = str(getattr(signal, "contract_type", "") or "").strip().lower()
    if kind in _HOURLY_CONTRACT_TYPES:
        return True
    text = str(ticker or getattr(signal, "ticker", "") or "").strip().upper()
    if text and any(marker in text for marker in _HOURLY_TICKER_MARKERS):
        return True
    raw = str(getattr(signal, "raw_text", "") or "").lower()
    return any(marker in raw for marker in _HOURLY_TEXT_MARKERS)


class WhaleExecutionGate:
    """Serialize whale order placement; 15-minute calls always jump the queue."""

    def __init__(self, hourly_grace_s: float = _WHALE_HOURLY_GRACE_S) -> None:
        self._lock = asyncio.Lock()
        self._fifteen_min_in_flight = 0
        self.hourly_grace_s = hourly_grace_s

    @contextlib.asynccontextmanager
    async def hold(self, *, hourly: bool):
        """Hold the exclusive whale lane for one call."""
        if not hourly:
            self._fifteen_min_in_flight += 1
        try:
            if hourly and self._fifteen_min_in_flight > 0:
                # 15M PRIORITY: a 15-minute call in the same burst must take the
                # lock first. The hourly call waits one grace window, then runs.
                logger.info("whale gate: hourly call yielding to a pending 15m call")
                await asyncio.sleep(self.hourly_grace_s)
            async with self._lock:
                yield
        finally:
            if not hourly:
                self._fifteen_min_in_flight = max(0, self._fifteen_min_in_flight - 1)


#: The process-wide whale execution gate (import-safe, loop-agnostic on 3.10+).
# --- Whale/Knight EXIT policy -------------------------------------------------
# BOTH "Partly closed" and "Closed" markers are treated as a FULL liquidation.
# The whale posts ONE exit per wager and LedgerAPP embeds are routinely edited in
# place: honouring a 50% "partial" leaves the book half-open, and the edited
# re-post then reads the leftover contracts as a fresh position (a flip short).
# The exit lane therefore ALWAYS liquidates 100% of the held contracts.
WHALE_EXIT_ALWAYS_FULL = True


def whale_exit_always_full() -> bool:
    """Whether the whale/knight exit lane ALWAYS liquidates 100% of held qty.

    Reads ``WHALE_EXIT_ALWAYS_FULL`` from the process env first (so tests can
    monkeypatch it), then from the pydantic Settings (which loads ``.env``).
    Defaults True (the historical safety policy — a half-closed book plus an
    in-place embed edit flips a wallet short). Set ``WHALE_EXIT_ALWAYS_FULL=false``
    to honour ``EXIT_PARTIAL`` and sell 50% (rounded up, min 1).
    """
    import os

    raw = os.getenv("WHALE_EXIT_ALWAYS_FULL")
    if raw is None:
        try:
            from btc_edge.config import get_settings

            return bool(get_settings().whale_exit_always_full)
        except Exception:  # noqa: BLE001 - config must never break an exit
            return True
    return raw.strip().lower() not in ("false", "0", "no", "off")


def whale_flip_auto_entry() -> bool:
    """Whether a FLIP/SWITCH exit auto-places the opposite-side entry.

    OFF by default — a flip only SELLS the old position. Set
    ``WHALE_FLIP_AUTO_ENTRY=true`` to place the opposite-side entry AFTER a
    successful flip exit (guarded in the listener: requires a filled sell and a
    fresh entry cap on the switch signal).
    """
    import os

    raw = os.getenv("WHALE_FLIP_AUTO_ENTRY")
    if raw is None:
        try:
            from btc_edge.config import get_settings

            return bool(get_settings().whale_flip_auto_entry)
        except Exception:  # noqa: BLE001 - config must never break an exit
            return False
    return raw.strip().lower() in ("true", "1", "yes", "on")


def whale_flip_max_wager_usd() -> float:
    """The hard dollar cap on a single whale-flip opposite-side leg.

    A flip must never blindly reuse the full tenant entry sizing (which can be a
    large % of bankroll); the flip leg is capped at this USD figure. Conservative
    default ($10); override with ``WHALE_FLIP_MAX_WAGER_USD``.
    """
    import os

    raw = os.getenv("WHALE_FLIP_MAX_WAGER_USD", "10").strip()
    try:
        value = float(raw)
    except (TypeError, ValueError):
        value = 10.0
    return max(0.0, value)
#: Marketable-limit offset under the live best bid, in dollars (3 cents).
WHALE_EXIT_BID_OFFSET = 0.03
#: Hard price floor for an exit limit — never dump contracts below 5 cents.
WHALE_EXIT_PRICE_FLOOR = 0.05
#: Per-ticker exit cooldown (seconds) so rapid LedgerAPP embed edits can never
#: double-sell a position the first post already closed.
EXIT_COOLDOWN_SECONDS = 60.0

whale_execution_lock = WhaleExecutionGate()

#: Context-local whale-flip wager cap (USD). Set only by ``execute_whale_flip`` so
#: the flip entry sizes against the cap; every other entry path reads the default
#: ``None``. ``contextvars`` keeps it task-local, so two concurrent whale flips (or
#: a flip racing a normal order) can never leak the cap into each other.
_FLIP_WAGER_CAP: contextvars.ContextVar[float | None] = contextvars.ContextVar(
    "whale_flip_max_wager_usd", default=None
)


def _exception_code(exc: BaseException) -> str:
    """Best-effort Kalshi/HTTP error code carried by ``exc`` (never raises)."""
    for attr in ("code", "error_code", "status_code", "http_status"):
        value = getattr(exc, attr, None)
        if value not in (None, ""):
            return str(value)[:64]
    response = getattr(exc, "response", None)
    if response is not None:
        status = getattr(response, "status_code", None)
        if status not in (None, ""):
            return f"HTTP {status}"
    return type(exc).__name__


def _exception_detail(exc: BaseException) -> str:
    """The FULL reason an order failed — status, code and raw body included.

    A blind ``(unknown error)`` hides the exchange's actual rejection, so this
    concatenates the exception type, its message, its HTTP status and (when the
    connector attached one) the raw Kalshi response body.
    """
    parts: list[str] = []
    message = str(exc).strip()
    if message:
        parts.append(message)
    response = getattr(exc, "response", None)
    if response is not None:
        status = getattr(response, "status_code", None)
        if status not in (None, ""):
            parts.append(f"HTTP {status}")
        body = None
        for attr in ("text", "content"):
            try:
                candidate = getattr(response, attr, None)
                if isinstance(candidate, bytes):
                    candidate = candidate.decode("utf-8", "ignore")
                if isinstance(candidate, str) and candidate.strip():
                    body = candidate.strip()
                    break
            except Exception:  # noqa: BLE001 - diagnostics must never raise
                continue
        if body:
            parts.append(body[:200])
    for attr in ("code", "error_code"):
        value = getattr(exc, attr, None)
        if value not in (None, ""):
            parts.append(f"code={value}")
            break
    detail = " | ".join(dict.fromkeys(parts)).strip()
    if not detail:
        detail = type(exc).__name__
    return detail[:240]


#: Max bounded retries for a TRANSIENT exit-sell rejection (stale price, post-only/
#: IOC/FOK mismatch, wide spread, rate limit). Terminal rejections (auth/balance/
#: invalid-ticker/halted) are never retried blindly.
WHALE_EXIT_MAX_RETRIES = 3
#: Short backoff between transient exit retries (seconds).
WHALE_EXIT_RETRY_DELAY_S = 0.2
#: Trigger reason stamped on a flipped opposite-side ledger entry.
FLIP_TRIGGER_EARLY_WHALE_EXIT = "early_whale_exit_flip"

#: Substrings in a rejection detail that mark a TERMINAL rejection (never retry).
_TERMINAL_REJECTION_MARKERS: tuple[str, ...] = (
    "auth", "401", "403", "not authorized", "unauthorized", "invalid ticker",
    "unknown market", "market not found", "insufficient balance", "not enough",
    "insufficient funds", "halted", "market is closed", "not open", "invalid api key",
    "bad credentials", "signature", "not found", "404",
)


def classify_order_rejection(exc: BaseException) -> tuple[str, str]:
    """Classify an order rejection as ``("terminal"|"transient", detail)``.

    A whale exit must NEVER blindly re-submit after an auth/balance/invalid-ticker/
    halted-market rejection (each retry could hit the same terminal error or, worse,
    double-fire on a partial). Transient rejections (stale price, post-only/IOC/FOK
    mismatch, wide spread, rate limit) are safe to retry with a re-queried price.
    """
    detail = _exception_detail(exc).lower()
    for marker in _TERMINAL_REJECTION_MARKERS:
        if marker in detail:
            return "terminal", detail
    return "transient", detail


def call_tier_of(signal: KingsSignal) -> str:
    """Resolve the THE BLACK PEARL tier (STANDARD / EXPERIMENTAL) for ``signal``.

    ``KingsSignal.call_tier`` defaults to ``"STANDARD"``, so a plain
    ``getattr(signal, "call_tier", "STANDARD")`` is always truthy and silently
    suppresses text classification — every bomb call would be treated as a normal
    call and the partner lane would never fire. Prefer the text classifier, and
    only ever let it *upgrade* an explicit EXPERIMENTAL tag.
    """
    field = str(getattr(signal, "call_tier", "") or "").upper()
    if field == "EXPERIMENTAL":
        return field
    classified = classify_call_tier(getattr(signal, "raw_text", "") or "")
    return str(classified or field or "STANDARD").upper()


def _is_whale_signal(signal: KingsSignal) -> bool:
    """True when the PARTNER wallet is eligible for ``signal``.

    Every parsed THE BLACK PEARL tier (STANDARD / NORMAL / BOMB / EXPERIMENTAL) is a
    whale call, so the partner mirrors all of them. Gating the partner out of
    STANDARD calls is what left the second wallet permanently idle while alerts
    still posted to the group — the "alerts posted, zero orders" regression.
    """
    return call_tier_of(signal) in {"STANDARD", "NORMAL", "BOMB", "EXPERIMENTAL"}


def _fallback_contract_reference(signal: KingsSignal) -> tuple[str | None, float | None]:
    """Best-effort ``(ticker, price)`` when the primary plan failed to resolve one.

    The dual executor must never let a primary-side planning failure starve the
    PARTNER wallet. When the primary resolver aborted (thin book, spread cap,
    transient REST error) we fall back to the whale's OWN stated contract and
    entry cap so the partner lane can still be planned and submitted. Both values
    come from the parsed signal, so nothing is invented.
    """
    ticker = str(getattr(signal, "ticker", "") or "").strip().upper() or None
    raw_cap = getattr(signal, "max_entry_price", None)
    try:
        price = float(raw_cap) if raw_cap is not None else None
    except (TypeError, ValueError):
        price = None
    if price is not None and not 0.0 < price < 1.0:
        price = None
    return ticker, price


# One-tap manual override buttons for a HOLD_MANUAL longshot. ``callback_data``
# stays well under Telegram's 64-byte limit and encodes the target account so the
# listener can force the 15% cap on that wallet alone.
FORCE_CALLBACK_PREFIX = "wl_force"

# Raw-text markers that flag a SECONDARY / bonus strike inside one message.
_EXTRA_CALL_RE = re.compile(
    r"\b(?:extra\s+call|bonus\s+(?:play|call|pick)|secondary\s+(?:strike|call|play)"
    r"|second\s+(?:call|strike|play)|also\s+play(?:ing)?)\b",
    re.IGNORECASE,
)


def _force_buttons_for(call_id: Any) -> list[dict[str, str]]:
    """The two ``⚡ Force 15% Entry`` buttons attached to a held longshot."""
    cid = str(call_id or "").strip()
    if not cid:
        return []
    return [
        {
            "text": "⚡ Force 15% Entry (Admin)",
            "callback_data": f"{FORCE_CALLBACK_PREFIX}:{ADMIN_ACCOUNT_KEY}:{cid}",
        },
        {
            "text": "⚡ Force 15% Entry (Partner)",
            "callback_data": f"{FORCE_CALLBACK_PREFIX}:{PARTNER_ACCOUNT_KEY}:{cid}",
        },
    ]


def _strike_label_of(signal: KingsSignal) -> str:
    """Human strike label for the grader row (``$75,699.99`` or ``15m``)."""
    raw = getattr(signal, "strike_price", None)
    try:
        strike = float(raw) if raw is not None else None
    except (TypeError, ValueError):
        strike = None
    if strike is not None and strike > 0:
        return f"${strike:,.2f}"
    return str(getattr(signal, "contract_type", "") or "15m").strip() or "15m"


def _is_extra_call(signal: KingsSignal) -> bool:
    """True when the message carried an explicit EXTRA CALL / bonus strike."""
    text = str(getattr(signal, "raw_text", "") or "")
    return bool(_EXTRA_CALL_RE.search(text)) if text else False


def _hard_max_cents_for(plan: dict[str, Any]) -> int:
    """The ACCEPTED CEILING in cents for a planned order.

    The plan carries ``hard_max_price_cents`` (the whale's entry cap plus the
    slippage allowance, clamped by the risk ceiling). That ceiling MUST be handed
    to ``submit_guaranteed_order``: its taker retry ladder breaks the instant
    ``target > hard_max``, so passing the bare starting ask collapsed the ladder
    to a single attempt and every one-cent book move became a bogus "no liquidity
    within 3 cents slippage cap" on a call that should have filled.

    The starting-price fallback only exists for legacy plans that predate the
    field; it deliberately restores the old zero-slippage behaviour rather than
    inventing a ceiling out of thin air.
    """
    try:
        explicit = plan.get("hard_max_price_cents")
        if explicit is not None:
            cents = int(explicit)
            if 1 <= cents <= 99:
                return cents
    except (TypeError, ValueError):
        pass
    try:
        return max(1, min(99, int(round(float(plan.get("price") or 0.0) * 100))))
    except (TypeError, ValueError):
        return 1


def _ceiling_cents_for(signal: Any, plan: Any) -> int | None:
    """Resolve the ACCEPTED CEILING (cents) for a call, for the PARTNER lane.

    Prefers the primary plan's ``hard_max_price_cents``. When the primary plan
    never resolved a quote (a rejected resolver — the exact case that used to
    leave the partner with zero slippage), it re-derives the ceiling from the
    WHALE'S OWN entry cap so the partner still gets a real retry ladder up to
    ``cap + WHALE_SLIPPAGE_CENTS``. Returns ``None`` only when neither is
    knowable, in which case the partner falls back to its own default.
    """
    if isinstance(plan, dict):
        explicit = plan.get("hard_max_price_cents")
        try:
            if explicit is not None:
                cents = int(explicit)
                if 1 <= cents <= 99:
                    return cents
        except (TypeError, ValueError):
            pass
    try:
        cap = getattr(signal, "max_entry_price", None)
        if cap is not None:
            from btc_edge.kings_picks.executor import whale_accepted_ceiling

            # Same tiered allowance + 15m hard ceiling as the ADMIN plan.
            ceiling = whale_accepted_ceiling(signal, getattr(signal, "ticker", None))
            if ceiling is not None:
                return max(1, min(99, int(round(ceiling * 100))))
    except (TypeError, ValueError):
        pass
    return None


def _shipmate_base_plan(result: dict[str, Any]) -> dict[str, Any] | None:
    """Derive the Tier-3 base plan from whichever trusted lane actually fired.

    The PARTNER plan is preferred (it mirrors EVERY whale call). The static
    SHIPMATE plan is the next preference, then ADMIN. Returns ``None`` when no
    lane produced a usable ticker/price/size, so the fan-out is a no-op.
    """
    for lane in ("partner", "shipmate", "primary"):
        plan = result.get(lane)
        if not isinstance(plan, dict):
            continue
        if plan.get("status") not in {"filled", "acknowledged", "unfilled", "planned"}:
            continue
        ticker = str(plan.get("ticker") or "").strip()
        try:
            price = float(plan.get("price") or 0.0)
            contracts = int(plan.get("contracts") or 0)
        except (TypeError, ValueError):
            continue
        if not ticker or not 0 < price < 1 or contracts < 1:
            continue
        return {
            "ticker": ticker,
            "side": "yes" if str(plan.get("side") or "yes").lower() == "yes" else "no",
            "price": price,
            "contracts": contracts,
            "tier": str(plan.get("tier") or ""),
        }
    return None


@dataclass(slots=True)
class PartnerConfig:
    """Partner account configuration (credentials come from the environment)."""
    enabled: bool = False
    alloc_pct: float = 0.10  # fraction of partner equity per whale signal


@dataclass(slots=True)
class ShipmateConfig:
    """SHIPMATE (Wallet 3, @l1lmanss) configuration from the environment.

    1:1 parity with :class:`PartnerConfig`. ``enabled`` defaults to False so a
    deployment without ``KALSHI_SHIPMATE_ENABLED`` never fires the third lane.
    """
    enabled: bool = False
    alloc_pct: float = 0.10  # fraction of shipmate equity per whale signal


@dataclass(slots=True)
class KaidonnoConfig:
    """KAIDONNO (Wallet 4, @kaidonno) configuration from the environment.

    1:1 parity with :class:`PartnerConfig`. ``enabled`` defaults to False so a
    deployment without ``KALSHI_KAIDONNO_ENABLED`` never fires the fourth lane.
    """
    enabled: bool = False
    alloc_pct: float = 0.10  # fraction of kaidonno equity per whale signal


# ---------------------------------------------------------------------------
# EXIT-LANE POSITION HELPERS
# ---------------------------------------------------------------------------
# A Kalshi ``/portfolio/positions`` row is one of two shapes:
#   * V2 signed:  {"ticker": ..., "position": -4}  (positive = long YES)
#   * counts:     {"ticker": ..., "yes": 4, "no": 0}
# Both are handled so a contract-format change can never silently turn an exit
# into a no-op (or, worse, a short).
def _position_side_and_qty(row: dict[str, Any]) -> tuple[str | None, int]:
    """Return ``(side, qty)`` for ONE held position row, or ``(None, 0)``.

    Kalshi moved the open-position count to ``position_fp`` — a signed fixed-point
    STRING (positive = YES contracts, negative = NO contracts; e.g. ``"9.01"`` =
    9 yes, ``"-7.00"`` = 7 no). The old ``position`` / ``yes`` / ``no`` fields are
    no longer returned, so they are kept only as a legacy fallback.
    """
    if not isinstance(row, dict):
        return None, 0
    fp = row.get("position_fp")
    if fp is not None:
        try:
            pos = float(str(fp))
        except (TypeError, ValueError):
            pos = 0.0
        if pos > 0:
            qty = int(pos)
            return ("yes", qty) if qty > 0 else (None, 0)
        if pos < 0:
            qty = int(-pos)
            return ("no", qty) if qty > 0 else (None, 0)
        return None, 0
    raw_pos = row.get("position")
    if raw_pos is not None:
        try:
            pos = int(float(raw_pos))
        except (TypeError, ValueError):
            pos = 0
        if pos > 0:
            return "yes", pos
        if pos < 0:
            return "no", abs(pos)
    try:
        yes = int(float(row.get("yes") or 0))
    except (TypeError, ValueError):
        yes = 0
    try:
        no = int(float(row.get("no") or 0))
    except (TypeError, ValueError):
        no = 0
    if yes > 0:
        return "yes", yes
    if no > 0:
        return "no", no
    return None, 0


_EXIT_FILL_KEYS = (
    "filled_count", "fill_count_fp", "fill_count", "yes_fill_count",
    "no_fill_count", "taker_fill_count", "maker_fill_count",
)


def _exit_fill_reported(resp: Any) -> bool:
    """True when an order payload explicitly reports a fill count (0 included)."""
    from btc_edge.connectors.kalshi_client import _order_envelope

    order = _order_envelope(resp)
    return bool(order) and any(order.get(k) is not None for k in _EXIT_FILL_KEYS)


def _position_row_matches(row: dict[str, Any], ticker: str) -> bool:
    """True when a position row belongs to ``ticker`` (exact, else series)."""
    row_ticker = str(row.get("ticker") or "").strip()
    if not row_ticker or not ticker:
        return False
    if row_ticker == ticker:
        return True
    # ``KXBTC15M-26NOV132000-T95000`` -> series ``KXBTC15M``. Only used as a
    # fallback when the whale's message carried no explicit ticker.
    series = ticker.split("-", 1)[0]
    return bool(series) and row_ticker.startswith(series)


class DualKalshiExecutor:
    """Execute on the primary and partner wallets without cross-contamination.

    Primary: every signal, its own budget.
    Partner: every whale signal, its own budget (skips only when paused/disabled).
    """

    def __init__(
        self,
        primary_client: Any | None = None,
        partner_config: PartnerConfig | None = None,
        partner_client: Any = None,
        wallet_config_store: Any = None,
        score_store: Any = None,
        grader_store: Any = None,
        shipmate_config: ShipmateConfig | None = None,
        shipmate_client: Any = None,
        kaidonno_config: KaidonnoConfig | None = None,
        kaidonno_client: Any = None,
    ) -> None:
        self.primary_executor = PrimaryKalshiExecutor(client=primary_client)
        self.partner_config = partner_config or self._config_from_settings()
        self._partner_client = partner_client
        self._partner_executor: Any | None = None
        # Tier-3 SHIPMATE lane (@l1lmanss). Defaults to DISABLED so a deployment
        # without KALSHI_SHIPMATE_ENABLED is byte-identical to the dual-wallet
        # engine. When enabled it fires CONCURRENTLY with the PARTNER lane, so
        # adding the third wallet adds zero serial latency to trade execution.
        self.shipmate_config = shipmate_config or self._shipmate_config_from_settings()
        self._shipmate_client = shipmate_client
        self._shipmate_executor: Any | None = None
        # Tier-4 KAIDONNO lane (@kaidonno). Defaults to DISABLED so a deployment
        # without KALSHI_KAIDONNO_ENABLED is byte-identical. When enabled it fires
        # CONCURRENTLY with the PARTNER/SHIPMATE lanes (zero serial latency).
        self.kaidonno_config = kaidonno_config or self._kaidonno_config_from_settings()
        self._kaidonno_client = kaidonno_client
        self._kaidonno_executor: Any | None = None
        # Full-tier tenant @skubycx lane. Tenant-vault-backed (no .env lane): the
        # executor builds only when the tenant's OWN credentials are verified
        # (``is_live_ready``), so a missing/unverified tenant fails closed.
        self._skubycx_client: Any = None
        self._skubycx_executor: Any | None = None
        # Per-account wallet personalization + dual-account live scoring. Both
        # default to ``None`` so offline tests / callers that do not inject a
        # store keep the historical sizing path bit-for-bit. ``run_engine`` wires
        # the process-wide SQLite stores so production always runs the locked
        # bankroll math.
        self.wallet_config_store = wallet_config_store
        self.score_store = score_store
        # Automated Whale Grader ledger. ``None`` keeps offline callers working;
        # ``run_engine`` injects the process-wide store so every accepted call is
        # tracked to settlement and rendered in the 3-family showcase.
        self.grader_store = grader_store
        # Last arbiter verdict, so the listener can render the caution banner and
        # wire the Force-15% override buttons without re-running the gate.
        self.last_verdict: ArbiterVerdict | None = None
        # Local position ledger (entry/exit fill fallback for cashout/exits). Built
        # lazily so offline callers/tests that never touch the exit path do not open
        # a SQLite file.
        self._position_ledger_obj: Any = None

    def _position_ledger(self) -> Any:
        """The process-wide local position ledger (lazily constructed).

        ``getattr`` keeps this safe for ``__new__``-constructed test doubles that
        never ran ``__init__``.
        """
        obj = getattr(self, "_position_ledger_obj", None)
        if obj is None:
            from btc_edge.execution.position_ledger import PositionLedger

            obj = PositionLedger()
            self._position_ledger_obj = obj
        return obj

    @staticmethod
    def _config_from_settings() -> PartnerConfig:
        """Read partner config from ``.env``-backed settings (fail-safe default off)."""
        try:
            from btc_edge.config import get_settings

            s = get_settings()
            return PartnerConfig(
                enabled=bool(s.kalshi_partner_enabled),
                alloc_pct=float(s.kalshi_partner_alloc_pct or 0.10),
            )
        except Exception as exc:  # noqa: BLE001
            logger.warning("Partner config unavailable; disabling partner lane: %s", exc)
            return PartnerConfig(enabled=False)

    def _get_partner_executor(self) -> Any | None:
        """Lazily build the partner executor. Returns None if unavailable."""
        if self._partner_executor is not None:
            return self._partner_executor
        if not self.partner_config.enabled:
            return None
        try:
            from btc_edge.kings_picks.partner_executor import (
                PartnerExecutor,
                build_partner_client,
            )

            client = self._partner_client or build_partner_client()
            if client is None:
                logger.warning("Partner credentials missing; partner lane disabled")
                return None
            self._partner_client = client
            self._partner_executor = PartnerExecutor(
                client=client,
                wallet_config_store=self.wallet_config_store,
                score_store=self.score_store,
            )
            return self._partner_executor
        except Exception as exc:  # noqa: BLE001 - fault isolation
            logger.error("Failed to initialize partner executor: %s", exc)
            return None

    @staticmethod
    def _shipmate_config_from_settings() -> ShipmateConfig:
        """Read SHIPMATE config from ``.env`` settings (fail-safe default off)."""
        try:
            from btc_edge.config import get_settings

            s = get_settings()
            return ShipmateConfig(
                enabled=bool(getattr(s, "kalshi_shipmate_enabled", False)),
                alloc_pct=float(getattr(s, "kalshi_shipmate_alloc_pct", 0.10) or 0.10),
            )
        except Exception as exc:  # noqa: BLE001
            logger.warning(
                "Shipmate config unavailable; disabling shipmate lane: %s", exc
            )
            return ShipmateConfig(enabled=False)

    def _get_shipmate_executor(self) -> Any | None:
        """Lazily build the SHIPMATE executor. Returns None if unavailable."""
        if self._shipmate_executor is not None:
            return self._shipmate_executor
        if not self.shipmate_config.enabled:
            return None
        try:
            from btc_edge.kings_picks.shipmate_wallet import (
                ShipmateWalletExecutor,
                build_shipmate_client,
            )

            client = self._shipmate_client or build_shipmate_client()
            if client is None:
                logger.warning("Shipmate credentials missing; shipmate lane disabled")
                return None
            self._shipmate_client = client
            self._shipmate_executor = ShipmateWalletExecutor(
                client=client,
                wallet_config_store=self.wallet_config_store,
                score_store=self.score_store,
            )
            return self._shipmate_executor
        except Exception as exc:  # noqa: BLE001 - fault isolation
            logger.error("Failed to initialize shipmate executor: %s", exc)
            return None

    @staticmethod
    def _kaidonno_config_from_settings() -> KaidonnoConfig:
        """Read KAIDONNO config from ``.env`` settings (fail-safe default off)."""
        try:
            from btc_edge.config import get_settings

            s = get_settings()
            return KaidonnoConfig(
                enabled=bool(getattr(s, "kalshi_kaidonno_enabled", False)),
                alloc_pct=float(getattr(s, "kalshi_kaidonno_alloc_pct", 0.10) or 0.10),
            )
        except Exception as exc:  # noqa: BLE001
            logger.warning(
                "Kaidonno config unavailable; disabling kaidonno lane: %s", exc
            )
            return KaidonnoConfig(enabled=False)

    def _get_kaidonno_executor(self) -> Any | None:
        """Lazily build the KAIDONNO executor. Returns None if unavailable."""
        if self._kaidonno_executor is not None:
            return self._kaidonno_executor
        if not self.kaidonno_config.enabled:
            return None
        try:
            from btc_edge.kings_picks.kaidonno_wallet import (
                KaidonnoWalletExecutor,
                build_kaidonno_client,
            )

            client = self._kaidonno_client or build_kaidonno_client()
            if client is None:
                logger.warning("Kaidonno credentials missing; kaidonno lane disabled")
                return None
            self._kaidonno_client = client
            self._kaidonno_executor = KaidonnoWalletExecutor(
                client=client,
                wallet_config_store=self.wallet_config_store,
                score_store=self.score_store,
            )
            return self._kaidonno_executor
        except Exception as exc:  # noqa: BLE001 - fault isolation
            logger.error("Failed to initialize kaidonno executor: %s", exc)
            return None

    def _get_tenant_executors(self) -> list[tuple[str, Any]]:
        """Lazily build EVERY live-ready full-tier tenant executor.

        Returns ``[(account_key, executor), ...]`` for each registered full-tier
        tenant whose OWN Kalshi credentials are verified (``is_live_ready``). A
        tenant is therefore onboarded with ZERO per-user code: registering the
        tenant + binding its keys is the only step. Each executor's ``is_enabled()``
        then reflects that tenant's ``auto_exec_armed`` flag.
        """
        try:
            from btc_edge.kings_picks.skubycx_wallet import build_skubycx_executor
            from btc_edge.kings_picks.tenants import (
                ROLE_SHIPMATE_FULL,
                get_tenant_registry,
                is_live_ready,
            )
        except Exception as exc:  # noqa: BLE001 - fault isolation
            logger.error("Failed to import tenant executor deps: %s", exc)
            return []
        executors: list[tuple[str, Any]] = []
        try:
            registry = get_tenant_registry()
            # Reload so tenants onboarded AFTER the engine started are picked up
            # without a restart. Without this, a tenant registered from a separate
            # onboarding script is silently absent from every execution + report.
            registry.reload_cache()
            profiles = registry.all_tenants()
        except Exception as exc:  # noqa: BLE001
            logger.error("Failed to list tenants: %s", exc)
            return []
        for profile in profiles:
            if profile.role != ROLE_SHIPMATE_FULL:
                continue
            if not is_live_ready(profile.user_id):
                logger.info("tenant %s not live-ready; lane disabled", profile.user_id)
                continue
            try:
                executor = build_skubycx_executor(
                    client=None,
                    wallet_config_store=self.wallet_config_store,
                    score_store=self.score_store,
                    user_id=profile.user_id,
                )
                executors.append((executor.ACCOUNT_KEY, executor))
            except Exception as exc:  # noqa: BLE001 - one dead tenant never blocks the rest
                logger.error("tenant %s executor build failed: %s", profile.user_id, exc)
        return executors

    def _get_skubycx_executor(self) -> Any | None:
        """Backward-compat: the FIRST live-ready tenant executor (or None)."""
        executors = self._get_tenant_executors()
        return executors[0][1] if executors else None

    # -- per-account wallet personalization --------------------------------

    def _apply_wallet_sizing(
        self,
        plan: dict[str, Any],
        account_key: str,
        signal: KingsSignal | None = None,
    ) -> dict[str, Any]:
        """Rescale a resolved plan to ``account_key``'s locked-bankroll settings.

        The primary plan resolves the *contract* (ticker + live ask); this layer
        resolves the *wallet* (pause flag, locked reserve, base unit, tier
        allocation, whale confidence scale). When no wallet-config store is
        injected — or the plan never reached ``planned`` — the plan is returned
        untouched so offline callers keep the legacy sizing path.
        """
        store = self.wallet_config_store
        if store is None or plan.get("status") != "planned":
            return plan
        cfg = store.get(account_key)
        if cfg is None:
            return plan
        if not cfg.bot_enabled:
            return {
                **plan,
                "status": "skipped",
                "reason": "wallet_paused",
                "account": account_key,
                "wallet_summary": cfg.summary(),
            }
        try:
            price = float(plan.get("price") or 0.0)
        except (TypeError, ValueError):
            return plan
        if not 0.0 < price < 1.0:
            return plan
        try:
            equity = float(plan.get("equity_usd") or 0.0)
        except (TypeError, ValueError):
            equity = 0.0
        bankroll_cents = max(0, int(round(equity * 100)))
        # Real uninvested cash (when the plan carries it) caps the spend to the
        # cash ABOVE the locked vault floor. Without it the wager is sized off the
        # equity-only tradable pool and the reserve floor is still untouchable.
        cash_cents: int | None = None
        raw_cash = plan.get("cash_usd")
        if raw_cash is not None:
            try:
                cash_cents = max(0, int(round(float(raw_cash) * 100)))
            except (TypeError, ValueError):
                cash_cents = None
        tier = str(plan.get("tier") or "STANDARD")
        scale = call_scale(signal, price) if signal is not None else 1.0
        price_cents = max(1, int(round(price * 100)))
        # ``ask_price_cents`` lets ``compute_sizing`` override the tier label: any
        # 15c-35c contract is a LONGSHOT and must be sized on the hard-capped 15%
        # band, never the 100%/50% regular band the tier field implies.
        sizing = store.compute_sizing(
            account_key,
            bankroll_cents,
            tier=tier,
            scale=scale,
            cash_cents=cash_cents,
            ask_price_cents=price_cents,
            # 🕒 An HOURLY Whale Call is sized on the SEPARATE per-wallet 1H dial
            # (``whale_1h_alloc_pct``), never the 15m tier band, so a burst of
            # back-to-back hourly calls can't compound the 15m % across them.
            hourly=_is_hourly_whale_call(signal, plan.get("ticker")),
            conviction=getattr(signal, "conviction", None),
        )
        # 1-contract minimum floor: never silently round a valid call to zero when
        # the account can still afford one contract above its locked vault floor.
        contracts = contracts_for(sizing, price_cents, min_contracts=1)
        # WHALE-FLIP cap: a flip leg never exceeds ``WHALE_FLIP_MAX_WAGER_USD``.
        # The cap is task-local (contextvar) — armed only by ``execute_whale_flip``;
        # the normal whale-entry path reads ``None`` and sizes unchanged.
        cap_usd = _FLIP_WAGER_CAP.get()
        if cap_usd is not None and cap_usd > 0 and price > 0:
            max_contracts = max(1, int(cap_usd / price))
            if contracts > max_contracts:
                contracts = max_contracts
        summary = sizing.summary()
        if contracts < 1:
            # Explicit, dollar-accurate skip reason. ``locked_bankroll_insufficient``
            # alone produced the opaque ``$0.00 (0 contracts @ 82¢)`` line; this
            # names the exact cash available against the exact contract price so the
            # operator never has to guess why ADMIN sized to zero.
            available = sizing.available_cash_cents
            if available is None:
                available = sizing.wager_cents
            return {
                **plan,
                "status": "skipped",
                "reason": "locked_bankroll_insufficient",
                "error": (
                    f"SKIPPED: Insufficient unlocked cash "
                    f"(${max(0, int(available)) / 100.0:,.2f} available for "
                    f"{price_cents}c contract)"
                ),
                "account": account_key,
                "wallet_summary": summary,
                "sizing_cents": sizing.wager_cents,
            }
        return {
            **plan,
            "contracts": contracts,
            "wager_usd": round(contracts * price, 2),
            "notional_usd": round(contracts * price, 2),
            "tier": sizing.tier,
            "account": account_key,
            "wallet_summary": summary,
            "sizing_cents": sizing.wager_cents,
        }

    def _record_open(
        self, plan: dict[str, Any], outcome: dict[str, Any], account_key: str
    ) -> None:
        """Write the OPEN ledger row the moment an order is confirmed filled."""
        store = self.score_store
        if store is None or not isinstance(outcome, dict):
            return
        ticker = str(plan.get("ticker") or "")
        if not ticker:
            return
        try:
            filled = int(outcome.get("filled") or outcome.get("filled_contracts") or 0)
        except (TypeError, ValueError):
            filled = 0
        if filled <= 0:
            return
        try:
            price = float(plan.get("price") or 0.0)
        except (TypeError, ValueError):
            price = 0.0
        try:
            store.record_open(
                call_id=make_call_id(ticker, plan.get("side")),
                account_key=account_key,
                ticker=ticker,
                tier=str(plan.get("tier") or "STANDARD"),
                contracts=filled,
                entry_price_cents=max(0, int(round(price * 100))),
            )
        except Exception as exc:  # noqa: BLE001 - the ledger must never break execution
            logger.warning("whale score ledger write failed (%s): %s", account_key, exc)

    # -- sub-5ms longshot micro-arbiter ------------------------------------
    def _arbitrate(
        self,
        signal: KingsSignal,
        price: Any,
        side: str,
        tier: str,
        plan: dict[str, Any],
    ) -> ArbiterVerdict:
        """Run the sub-5ms Longshot Micro-Arbiter on ONE resolved whale call.

        Pure in-memory: the resolved plan already carries a ``microstructure``
        snapshot measured from the live top-of-book, so the gate never performs
        I/O and never blocks the event loop. Any failure degrades to a fail-open
        ``AUTO_STANDARD`` verdict — an arbiter bug must never silence a whale call.
        """
        try:
            cents = max(1, int(round(float(price) * 100)))
        except (TypeError, ValueError):
            cents = 0
        microstructure = plan.get("microstructure") if isinstance(plan, dict) else None
        # The whale's OWN stated entry cap decides the call's family. A collapsed
        # live ask must never retroactively turn a standard call into a shielded
        # longshot (which skipped BOTH lanes inside the whale's accepted band).
        whale_cap = getattr(signal, "max_entry_price", None)
        try:
            family_cents = (
                max(1, int(round(float(whale_cap) * 100))) if whale_cap else None
            )
        except (TypeError, ValueError):
            family_cents = None
        try:
            return evaluate_longshot_gate(
                cents,
                side=side,
                tier=tier,
                text=getattr(signal, "raw_text", "") or "",
                microstructure=microstructure,
                family_price_cents=family_cents,
            )
        except Exception as exc:  # noqa: BLE001 - fail-open, never crash the bridge
            logger.error("arbiter failed (%s) — approving at the standard band: %s", cents, exc)
            return ArbiterVerdict(
                family=classify_call_family(cents, tier=tier),
                decision=DECISION_AUTO_STANDARD,
                ask_price_cents=cents or None,
                reason=f"arbiter error: {exc}"[:160],
            )

    def _shield_saved_cents(
        self,
        plan: dict[str, Any],
        signal: KingsSignal,
        ticker: str,
        side: str,
        price: Any,
    ) -> int:
        """The 15% dollar amount the Shield saved BOTH wallets from risking.

        Sizes the blocked call on each wallet exactly as the 15% longshot band
        would have, and sums the wagers that were never placed. Falls back to 15%
        of the plan's uninvested cash when no wallet-config store is injected.
        """
        total = 0
        sizing_keys = [
            ADMIN_ACCOUNT_KEY,
            PARTNER_ACCOUNT_KEY,
            SHIPMATE_ACCOUNT_KEY,
            KAIDONNO_ACCOUNT_KEY,
        ]
        try:
            sizing_keys.extend(key for key, _ex in self._get_tenant_executors())
        except Exception:  # noqa: BLE001 - shield sizing must not raise
            pass
        for account_key in sizing_keys:
            try:
                sized = self._apply_wallet_sizing(
                    {
                        **(plan or {}),
                        "status": "planned",
                        "ticker": ticker,
                        "side": side,
                        "price": float(price),
                        "tier": TIER_LONGSHOT,
                    },
                    account_key,
                    signal,
                )
                total += int(sized.get("sizing_cents") or 0)
            except Exception as exc:  # noqa: BLE001 - the shield must never break
                logger.debug("shield sizing failed (%s): %s", account_key, exc)
        if total > 0:
            return total
        try:
            cash = float((plan or {}).get("cash_usd") or 0.0)
        except (TypeError, ValueError):
            cash = 0.0
        return max(0, int(round(cash * 100 * LONGSHOT_ALLOC_PCT)))

    def _record_held_in_grader(
        self,
        *,
        signal: KingsSignal,
        ticker: str,
        side: str,
        price: Any,
        verdict: ArbiterVerdict,
        shield_saved_cents: int,
    ) -> None:
        """Record a HOLD_MANUAL longshot so the Grader can prove the save later."""
        store = self.grader_store
        if store is None:
            return
        try:
            store.record_held(
                call_id=make_call_id(ticker, side),
                ticker=ticker,
                asset=str(getattr(signal, "asset", "") or "BTC"),
                strike_label=_strike_label_of(signal),
                side=side,
                entry_price_cents=max(1, int(round(float(price) * 100))),
                call_family=verdict.family,
                is_extra_call=_is_extra_call(signal),
                shield_saved_cents=shield_saved_cents,
            )
        except Exception as exc:  # noqa: BLE001 - grading must never break execution
            logger.warning("whale grader held-record failed (%s): %s", ticker, exc)

    def _record_grader(
        self,
        *,
        signal: KingsSignal,
        ticker: str,
        side: str,
        price: Any,
        verdict: ArbiterVerdict,
        admin_contracts: int = 0,
        partner_contracts: int = 0,
        shipmate_contracts: int = 0,
        kaidonno_contracts: int = 0,
        skubycx_contracts: int = 0,
    ) -> None:
        """Upsert the PENDING grader row for an APPROVED call."""
        store = self.grader_store
        if store is None:
            return
        try:
            store.record_call(
                call_id=make_call_id(ticker, side),
                ticker=ticker,
                asset=str(getattr(signal, "asset", "") or "BTC"),
                strike_label=_strike_label_of(signal),
                side=side,
                entry_price_cents=max(1, int(round(float(price) * 100))),
                call_family=verdict.family,
                arbiter_decision=verdict.decision,
                is_extra_call=_is_extra_call(signal),
                admin_contracts=max(0, int(admin_contracts or 0)),
                partner_contracts=max(0, int(partner_contracts or 0)),
                shipmate_contracts=max(0, int(shipmate_contracts or 0)),
                kaidonno_contracts=max(0, int(kaidonno_contracts or 0)),
                skubycx_contracts=max(0, int(skubycx_contracts or 0)),
            )
        except Exception as exc:  # noqa: BLE001 - grading must never break execution
            logger.warning("whale grader record failed (%s): %s", ticker, exc)

    def _register_wager_watch(
        self,
        *,
        ticker: str,
        side: str,
        primary_res: Any = None,
        partner_res: Any = None,
        shipmate_res: Any = None,
        kaidonno_res: Any = None,
        skubycx_res: Any = None,
        price: Any = None,
    ) -> bool:
        """Schedule the PATH B settlement watcher for a freshly placed wager.

        Fires only when at least one wallet actually FILLED — a fully-skipped call
        has nothing to grade. The watcher is a detached task, so it can never
        delay or block the execution path that just placed the orders.
        """
        # Every call gets a settlement watch — even a fully-skipped one — so the
        # group always sees a WIN/LOSS grade when the market settles. A skipped
        # call still grades (it reports the pick's outcome with no P&L legs).
        # ``skubycx_res`` is now the TENANT OUTCOMES dict (``{account_key: outcome}``),
        # so sum every tenant's fills (a single tenant still works — it is just a
        # one-entry dict).
        if isinstance(skubycx_res, dict):
            tenant_filled = sum(self._filled_contracts(v) for v in skubycx_res.values())
        else:
            tenant_filled = self._filled_contracts(skubycx_res)
        filled = (
            self._filled_contracts(primary_res)
            + self._filled_contracts(partner_res)
            + self._filled_contracts(shipmate_res)
            + self._filled_contracts(kaidonno_res)
            + tenant_filled
        )
        if filled <= 0:
            logger.info(
                "wager watch: %s skipped by all wallets (filled=%s) — still watching for a grade",
                ticker,
                filled,
            )
        try:
            from btc_edge.kings_picks.wager_grader import get_wager_grader

            clients = self._exit_clients()
            client = clients.get(ADMIN_ACCOUNT_KEY) or next(iter(clients.values()), None)
            entry_cents = None
            if price is not None:
                try:
                    entry_cents = max(1, int(round(float(price) * 100)))
                except (TypeError, ValueError):
                    entry_cents = None
            return get_wager_grader().register_settlement_watch(
                ticker=str(ticker),
                side=side,
                client=client,
                clients=clients,
                entry_price_cents=entry_cents,
            )
        except Exception as exc:  # noqa: BLE001 - grading must never break execution
            logger.warning("wager watch registration failed (%s): %s", ticker, exc)
            return False

    @staticmethod
    def _filled_contracts(outcome: Any) -> int:
        """Filled contract count from one lane's result dict (0 when unknown)."""
        if not isinstance(outcome, dict):
            return 0
        for key in ("filled", "filled_contracts", "contracts"):
            try:
                value = int(outcome.get(key) or 0)
            except (TypeError, ValueError):
                continue
            if value > 0:
                return value
        return 0

    async def _submit_primary(self, plan: dict[str, Any]) -> dict[str, Any]:
        """Transmit an already-resolved primary plan (no re-planning)."""
        client = plan.pop("_client", None)
        if client is None:
            # The plan may have been rebuilt from a fallback reference (so it never
            # carried the resolved handle). Re-resolve the primary client so the
            # ADMIN wallet still submits instead of failing with "no primary client".
            try:
                client = self.primary_executor._ensure_client()
            except Exception as exc:  # noqa: BLE001 - fail closed, never raise
                logger.error("primary client unavailable: %s", exc)
                client = None
        if client is None:
            return {
                "status": "error",
                "error": "no primary client (Kalshi signer unavailable for ADMIN)",
                "code": "no_primary_client",
            }
        # --- ZERO-CONTRACT GUARD / 1-CONTRACT FLOOR ---------------------------
        # NEVER transmit a 0-contract order to Kalshi. The 8:51 PM log showed
        # ``Royal Wager Sizing: $0.00 (0 contracts @ 82¢)`` followed by
        # ``ORDER REJECTED (unknown error)`` — a blind rejection that hid the real
        # reason. If sizing produced 0 but the ADMIN wallet can still afford ONE
        # contract above its vault floor, force 1 contract. Otherwise return the
        # explicit SKIPPED reason so the receipt is never a mystery.
        try:
            price_now = float(plan.get("price") or 0.0)
        except (TypeError, ValueError):
            price_now = 0.0
        try:
            count_now = int(plan.get("contracts") or 0)
        except (TypeError, ValueError):
            count_now = 0
        cash_now: float | None = None
        if plan.get("cash_usd") is not None:
            try:
                cash_now = float(plan.get("cash_usd"))
            except (TypeError, ValueError):
                cash_now = None
        if count_now < 1:
            if cash_now is not None and 0.0 < price_now < 1.0 and cash_now >= price_now:
                # 1-CONTRACT FLOOR: enough unlocked cash for one contract.
                count_now = 1
                plan["contracts"] = 1
                plan["wager_usd"] = round(price_now, 2)
                plan["notional_usd"] = round(price_now, 2)
                plan["contract_floor_applied"] = True
                logger.info(
                    "primary submit: sizing gave 0 contracts on %s; forcing 1 contract "
                    "(cash $%.2f >= %.0fc)",
                    plan.get("ticker"),
                    cash_now,
                    price_now * 100,
                )
            else:
                price_cents = int(round(price_now * 100)) if price_now else 0
                available = "unknown" if cash_now is None else f"${cash_now:,.2f}"
                logger.info(
                    "primary submit SKIPPED: %s — 0 contracts, %s available for %dc contract",
                    plan.get("ticker"),
                    available,
                    price_cents,
                )
                return {
                    **plan,
                    "status": "skipped",
                    "reason": "insufficient_cash",
                    "error": (
                        f"SKIPPED: Insufficient unlocked cash ({available} available "
                        f"for {price_cents}c contract)"
                    ),
                    "ticker": plan.get("ticker"),
                }
        # Zero-leakage PRIMARY-account ticker lease. The partner wallet holds its
        # OWN lease on the same ticker (see partner_executor), so both wallets may
        # still fire the same whale signal in parallel — but neither account can
        # ever double-submit on the same contract. Released in ``finally``.
        ticker = str(plan.get("ticker") or "")
        lease_owner: str | None = None
        if ticker:
            # Dedicated whale lease id: the baseline 15m TradingLoop holds its own
            # PRIMARY_ACCOUNT_ID lease on the same contract, so sharing that id made
            # every whale call silently skip with "ticker_lease_held" while the
            # baseline engine was mid-lifecycle. The whale engine still cannot
            # double-submit (its own lease is exclusive), and the baseline engine is
            # preempted for this window so it stands down.
            lease_owner = try_acquire_ticker_lock(
                WHALE_PRIMARY_ACCOUNT_ID, ticker, ttl_sec=DEFAULT_TICKER_LOCK_TTL_SEC
            )
            if lease_owner is None:
                logger.info(
                    "primary submit skipped: ticker lease held by another submitter: %s",
                    ticker,
                )
                return {
                    "status": "skipped",
                    "reason": "ticker_lease_held",
                    "ticker": ticker,
                }
            # Shared cross-lane DIRECTIONAL lease on the PHYSICAL ADMIN wallet
            # (P1-8). Shark trades the same wallet under a different ticker-lease
            # id, so only this shared lease stops a whale NO landing on top of a
            # Shark YES (self-hedge, double fees). Fail-closed; held for the
            # market window (a whale call already preempts Shark on this ticker).
            from btc_edge.execution.exposure_lock import (
                LANE_KINGS,
                acquire_directional_lease,
            )
            from btc_edge.kings_picks.account_guards import kings_flip_active

            dir_owner, dir_reason = acquire_directional_lease(
                ADMIN_ACCOUNT_KEY, ticker, plan.get("side"), LANE_KINGS,
                flip=kings_flip_active(),
            )
            if dir_owner is None:
                if lease_owner is not None:
                    release_ticker_lock(WHALE_PRIMARY_ACCOUNT_ID, ticker, lease_owner)
                logger.info(
                    "primary submit skipped: %s on ADMIN %s", dir_reason, ticker
                )
                return {
                    "status": "skipped",
                    "reason": dir_reason,
                    "error": dir_reason,
                    "ticker": ticker,
                }
        try:
            # WHALE LANE: 100% REBUILD MODE. The Official Whale Calls lane is the
            # ONLY lane allowed to compound the full available cash, so it opts in
            # explicitly. ``lane="whale"`` switches the exposure ceiling to 100% of
            # real uninvested cash; the fee is still charged inside the clamp so
            # Kalshi can always settle. Every automated lane keeps the 40% rule.
            # Idempotent client_order_id: a timeout + retry reuses the SAME id so
            # Kalshi de-dupes it instead of double-filling the ADMIN wallet.
            from btc_edge.connectors.kalshi_client import idempotent_client_order_id

            _pc = max(1, min(99, int(round(float(plan.get("price") or 0.0) * 100))))
            cid = idempotent_client_order_id(
                WHALE_PRIMARY_ACCOUNT_ID,
                str(plan.get("ticker") or ""),
                str(plan.get("window_ts") or plan.get("ticker") or ""),
                str(plan.get("side") or "yes"),
                _pc,
            )
            # The taker ladder is bounded by BOTH ``max_slippage_cents`` and
            # ``hard_max_price_cents``. Previously only the ceiling was passed, so
            # the ladder defaulted to ``max_slippage_cents=6`` and could never reach
            # the accepted ceiling when the starting ask sat >6c below it — the
            # recurring "no liquidity within 6 cents slippage cap" that blocked the
            # ADMIN wallet while PARTNER (which passes its full chase) filled the
            # SAME call. Clamp to a positive minimum; the ceiling still bounds every rung.
            _cap_cents = _hard_max_cents_for(plan)
            _chase_cents = max(1, _cap_cents - _pc)
            # IOC-FIRST: never rests, so the cancel_status=none trap can't fire
            # (it killed hourly KXBTCD whale entries). Fall back to the legacy
            # maker/taker ladder only when the client predates IOC support.
            ioc_submit = getattr(client, "submit_instant_ioc_entry", None)
            if callable(ioc_submit):
                resp = await ioc_submit(
                    ticker=plan["ticker"],
                    side=plan["side"],
                    action="buy",
                    count=int(plan["contracts"]),
                    price=float(plan["price"]),
                    max_dynamic_cents=_cap_cents,
                    close_ts=plan.get("close_ts") or plan.get("target_close_ts"),
                    lane="whale",
                    client_order_id=cid,
                )
            else:
                resp = await client.submit_guaranteed_order(
                    ticker=plan["ticker"],
                    side=plan["side"],
                    action="buy",
                    count=int(plan["contracts"]),
                    price=float(plan["price"]),
                    maker_first=False,
                    # The ACCEPTED CEILING (whale cap + slippage), never the bare
                    # starting ask — the starting ask pins the ladder to zero slippage.
                    hard_max_price_cents=_cap_cents,
                    max_slippage_cents=_chase_cents,
                    lane="whale",
                    bypass_exposure_cap=True,
                    client_order_id=cid,
                )
        except Exception as exc:  # noqa: BLE001
            # NEVER swallow the real reason. A blind ``(unknown error)`` is what made
            # the 8:51 PM ADMIN rejection undiagnosable: the HTTP status, the Kalshi
            # error code and the raw response body are all carried through here.
            detail = _exception_detail(exc)
            logger.error(
                "primary submit failed for %s: %s", plan.get("ticker"), detail
            )
            return {
                "status": "unfilled",
                "error": detail,
                "message": detail,
                "code": _exception_code(exc),
                "ticker": plan.get("ticker"),
            }
        finally:
            if lease_owner is not None:
                release_ticker_lock(WHALE_PRIMARY_ACCOUNT_ID, ticker, lease_owner)

        filled = 0
        order_id = None
        resting = False
        if isinstance(resp, dict):
            order = resp.get("order") if isinstance(resp.get("order"), dict) else resp
            order_id = order.get("order_id")
            resting = str(order.get("status") or "").lower() == "resting"
            from btc_edge.connectors.kalshi_client import order_fill_snapshot

            filled = order_fill_snapshot(resp)["filled"]  # V2 fill_count_fp aware
        plan["order_id"] = order_id
        plan["filled"] = filled
        if filled > 0:
            # Track the open position locally so a positions-read outage during a
            # later cashout/exit can still resolve the held side and quantity.
            try:
                self._position_ledger().record_entry(
                    ADMIN_ACCOUNT_KEY, ticker, str(plan.get("side") or "yes"), filled
                )
            except Exception as exc:  # noqa: BLE001 - ledger write must not fail the entry
                logger.warning("entry ledger update failed for %s: %s", ticker, exc)
        if filled:
            plan["status"] = "executed"
        elif resting:
            # A genuine resting maker order (submitted, still live on the book).
            plan["status"] = "resting"
        else:
            # Nothing filled and nothing resting: an explicit unfilled — never a
            # misleading "placed" that reads as "acknowledged but no wager entered".
            status = str(order.get("status") or "").lower() if isinstance(resp, dict) else ""
            plan["status"] = status or "unfilled"
            reason = resp.get("reason") if isinstance(resp, dict) else ""
            if reason:
                plan["error"] = reason
        # Realized slippage audit (fill_price - reference_price) for the primary
        # wallet so post-fix fills can be measured against the reference ask.
        if filled > 0 and isinstance(resp, dict):
            from btc_edge.connectors.kalshi_client import order_fill_snapshot

            avg_price = order_fill_snapshot(resp)["avg_price"]
            # Audit trail on EVERY executed row: whale's stated price, our VWAP
            # fill, and the cents actually paid over the stated price.
            # ``signal_price`` is set by the plan (whale's stated price).
            plan.setdefault("signal_price", None)
            plan["fill_price"] = avg_price
            if avg_price is not None and plan["signal_price"] is not None:
                try:
                    plan["slippage_paid_cents"] = int(
                        round((float(avg_price) - float(plan["signal_price"])) * 100)
                    )
                except (TypeError, ValueError):
                    plan["slippage_paid_cents"] = None
            if avg_price is not None:
                try:
                    ref = float(plan.get("price") or 0.0)
                    slippage_cents = int(round((float(avg_price) - ref) * 100))
                    logger.info(
                        "[WHALE SLIPPAGE] ADMIN %s fill=%.2f ref=%.2f realized=%dc",
                        plan.get("ticker"), float(avg_price), ref, slippage_cents,
                    )
                except (TypeError, ValueError):
                    pass
        # Register a confirmed resting maker order with the shared sweeper tracker
        # so run_engine's _maker_sweeper_loop can cancel it on expiry/flip/disable.
        if order_id and resting:
            from btc_edge.kings_picks.account_guards import get_resting_maker_tracker

            get_resting_maker_tracker().add(WHALE_PRIMARY_ACCOUNT_ID, ticker, order_id)
        return plan

    async def execute_primary_only(
        self,
        signal: KingsSignal,
        *,
        alloc_pct: float | None = None,
    ) -> dict[str, Any]:
        """Execute ONLY on the primary wallet (standard model signals)."""
        return await self.primary_executor.execute(signal, alloc_pct=alloc_pct)

    async def execute(self, signal: KingsSignal, *, alloc_pct: float | None = None) -> dict[str, Any]:
        """Drop-in replacement for ``KalshiExecutor.execute`` in the alert path.

        Returns the PRIMARY outcome dict (so existing alert text / audit logging is
        unchanged) and attaches the partner outcome under ``"partner"``. Partner
        problems can never change the primary status.
        """
        combo = await self.execute_whale_signal(signal, alloc_pct=alloc_pct)
        primary = dict(combo.get("primary") or {"status": "error", "error": "no_primary_result"})
        # ALWAYS surface the PARTNER outcome — including ``skipped`` and
        # ``disabled`` — so the whale card can render the exact reason
        # (⏸️ Bot OFF / ⚠️ ORDER REJECTED) instead of silently dropping the
        # second wallet. Dropping the skip reason here is what made the
        # historical "alerts posted, zero orders" failure invisible.
        primary["partner"] = combo.get("partner")
        # Mirror the SHIPMATE lane through the SAME adapter so the whale card can
        # render its fill/skip/error line exactly like the PARTNER lane.
        primary["shipmate"] = combo.get("shipmate")
        # Forward the KAIDONNO, legacy SKUBYCX and multi-tenant outcomes too, so
        # the group card AND the per-wallet personal notices see EVERY wallet —
        # dropping these is what silently hid kaidonno/tenants from the receipt.
        primary["kaidonno"] = combo.get("kaidonno")
        primary["skubycx"] = combo.get("skubycx")
        primary["tenants"] = combo.get("tenants")
        logger.info(
            "whale execute: forwarded kaidonno=%s tenants=%s",
            bool(combo.get("kaidonno")),
            list((combo.get("tenants") or {}).keys()),
        )
        # Carry the shared contract reference so the alert/receipt shows the real
        # ticker + price even when the primary plan itself was blocked or skipped.
        for key in ("ticker", "side", "price"):
            if combo.get(key) is not None and primary.get(key) is None:
                primary[key] = combo[key]
        # Carry the arbiter verdict + 3-family classification through this adapter.
        # The listener renders the MAJOR CAUTION banner, the family tag and the
        # Force-15% buttons from these keys — dropping them here is what would make
        # a held longshot look like a plain API failure on the whale card.
        for key in (
            "arbiter",
            "call_family",
            "call_id",
            "held",
            "shield_saved_cents",
            "force_buttons",
        ):
            if combo.get(key) is not None:
                primary[key] = combo[key]
        return primary

    async def simulate(self, signal: KingsSignal, *, alloc_pct: float | None = None) -> dict[str, Any]:
        """Dry-run on the primary wallet (shadow mode)."""
        return await self.primary_executor.simulate(signal, alloc_pct=alloc_pct)

    async def execute_whale_signal(
        self,
        signal: KingsSignal,
        *,
        alloc_pct: float | None = None,
        partner_alloc_pct: float | None = None,
    ) -> dict[str, Any]:
        """Fire a THE BLACK PEARL on the primary wallet and, if eligible, the partner wallet.

        The primary plan (ticker + live ask) is resolved once and reused so both
        wallets act on the *same* contract at the *same* reference price.

        SERIALIZED + 15M PRIORITY. Every whale call runs inside
        :data:`whale_execution_lock`, so two Discord messages arriving in the same
        500ms can never fire concurrent Kalshi balance/order requests. A 15-minute
        ``KXBTC15M`` call always jumps ahead of an hourly ``KXBTCD`` call.

        🕒 1H WHALE GATE. An hourly whale call is skipped for BOTH wallets — with
        NO balance read, NO order, and NO preemption of the baseline 15m engine —
        unless the operator has armed ``whale_hourly_enabled``.
        """
        hourly = _is_hourly_whale_call(signal, getattr(signal, "ticker", None))
        if hourly and not whale_hourly_enabled():
            logger.info(
                "⏸️ Skipped Hourly Whale Call (1H Whale Toggle is OFF) — %s %s",
                str(getattr(signal, "ticker", "") or "unresolved"),
                str(getattr(signal, "raw_text", "") or "")[:80],
            )
            skip = {
                "status": "skipped",
                "reason": "hourly_whale_disabled",
                "error": "1H Whale toggle is OFF (15m KXBTC15M only)",
                "hourly": True,
            }
            return {
                "tier": call_tier_of(signal),
                "primary": {**skip, "account": ADMIN_ACCOUNT_KEY},
                "partner": {**skip, "account": PARTNER_ACCOUNT_KEY},
                "shipmate": {**skip, "account": SHIPMATE_ACCOUNT_KEY},
                "kaidonno": {**skip, "account": KAIDONNO_ACCOUNT_KEY},
                "ticker": str(getattr(signal, "ticker", "") or "") or None,
                "side": str(getattr(signal, "side", "") or "") or None,
                "price": None,
                "hourly_whale_disabled": True,
            }
        async with whale_execution_lock.hold(hourly=hourly):
            return await self._execute_whale_signal_locked(
                signal, alloc_pct=alloc_pct, partner_alloc_pct=partner_alloc_pct
            )

    async def _execute_whale_signal_locked(
        self,
        signal: KingsSignal,
        *,
        alloc_pct: float | None = None,
        partner_alloc_pct: float | None = None,
    ) -> dict[str, Any]:
        """The serialized body of :meth:`execute_whale_signal`."""
        tier = call_tier_of(signal)
        result: dict[str, Any] = {
            "tier": tier,
            "primary": None,
            "partner": None,
            "shipmate": None,
            "ticker": None,
            "side": None,
            "price": None,
        }

        # 1) Resolve the shared contract reference once (ticker + live ask). This is
        #    the ONLY thing the two wallets share; each account sizes and submits on
        #    its own. A primary-side failure to plan must NEVER stop the partner.
        plan: dict[str, Any]
        try:
            plan = await self.primary_executor._plan_order(signal, alloc_pct=alloc_pct)
        except Exception as exc:  # noqa: BLE001 - fail-open, never crash the bridge
            plan = {"status": "error", "error": str(exc)[:160]}

        ticker = plan.get("ticker")
        price = plan.get("price")
        side = plan.get("side") or ("yes" if str(getattr(signal, "side", "yes")) == "yes" else "no")

        # 2) When the primary plan failed to resolve a contract, fall back to the
        #    whale's own stated contract so the PARTNER lane can still fire. This is
        #    the fix for "one plan failure = zero orders on BOTH accounts".
        if not ticker or price is None:
            fb_ticker, fb_price = _fallback_contract_reference(signal)
            if fb_ticker and fb_price is not None:
                ticker, price = fb_ticker, fb_price
                if plan.get("status") != "planned":
                    logger.info(
                        "whale call: primary plan %r for %s; using fallback reference "
                        "%.4f so the partner lane can still fire",
                        plan.get("status") or plan.get("error"),
                        ticker,
                        float(price),
                    )

        result["ticker"] = str(ticker) if ticker else None
        result["side"] = side
        result["price"] = float(price) if price is not None else None

        if not ticker or price is None:
            # Neither account can act without a contract reference. Report the
            # primary's reason (if any) and make the partner's skip explicit.
            result["primary"] = plan
            result["partner"] = {
                "status": "skipped",
                "reason": "contract_unresolved",
                "error": str(plan.get("error") or "no ticker/price"),
            }
            # SHIPMATE is rendered even when NOTHING traded, so the third lane is
            # never silently absent from the receipt.
            result["shipmate"] = {
                "status": "skipped",
                "reason": "contract_unresolved",
                "error": str(plan.get("error") or "no ticker/price"),
                "account": SHIPMATE_ACCOUNT_KEY,
            }
            result["kaidonno"] = {
                "status": "skipped",
                "reason": "contract_unresolved",
                "error": str(plan.get("error") or "no ticker/price"),
                "account": KAIDONNO_ACCOUNT_KEY,
            }
            result["tenants"] = {}
            return result

        # 3) SUB-5MS LONGSHOT MICRO-ARBITER. Runs ONCE, after the contract
        #    reference is resolved and BEFORE either wallet is sized or submits.
        #    REGULAR/EXPERIMENTAL calls take the AUTO_STANDARD fast path (a couple
        #    of comparisons); a 15c-35c LONGSHOT must clear all five in-memory
        #    microstructure gates. A HOLD_MANUAL verdict blocks BOTH lanes at $0
        #    risked and records the call in the grader so the Shield can prove a
        #    save if that contract settles as a loss.
        verdict = self._arbitrate(signal, price, side, tier, plan)
        self.last_verdict = verdict
        result["arbiter"] = verdict
        result["call_family"] = verdict.family
        result["call_id"] = make_call_id(str(ticker), side)

        if verdict.held:
            shield_cents = self._shield_saved_cents(plan, signal, str(ticker), side, price)
            self._record_held_in_grader(
                signal=signal,
                ticker=str(ticker),
                side=side,
                price=price,
                verdict=verdict,
                shield_saved_cents=shield_cents,
            )
            result["held"] = True
            result["shield_saved_cents"] = shield_cents
            # Both lanes are blocked: nothing is sized, nothing is transmitted.
            result["primary"] = {
                "status": "skipped",
                "reason": "arbiter_hold_manual",
                "account": ADMIN_ACCOUNT_KEY,
                "arbiter_decision": verdict.decision,
                "arbiter_failed_gates": list(verdict.failed_gates),
            }
            result["partner"] = {
                "status": "skipped",
                "reason": "arbiter_hold_manual",
                "account": PARTNER_ACCOUNT_KEY,
                "arbiter_decision": verdict.decision,
                "arbiter_failed_gates": list(verdict.failed_gates),
            }
            # The shield blocks ALL THREE wallets, so SHIPMATE must appear on the
            # shielded receipt too — otherwise the card implied a two-wallet bot.
            result["shipmate"] = {
                "status": "skipped",
                "reason": "arbiter_hold_manual",
                "account": SHIPMATE_ACCOUNT_KEY,
                "arbiter_decision": verdict.decision,
                "arbiter_failed_gates": list(verdict.failed_gates),
            }
            result["kaidonno"] = {
                "status": "skipped",
                "reason": "arbiter_hold_manual",
                "account": KAIDONNO_ACCOUNT_KEY,
                "arbiter_decision": verdict.decision,
                "arbiter_failed_gates": list(verdict.failed_gates),
            }
            result["tenants"] = {}
            # One-tap manual override per wallet (the operator forces the 15% cap).
            result["force_buttons"] = _force_buttons_for(result["call_id"])
            logger.info(
                "whale call %s HELD by arbiter (%s) — shield saved %dc on %s",
                result["call_id"],
                ", ".join(verdict.failed_gates) or "microstructure",
                shield_cents,
                ticker,
            )
            return result

        # 4) Plan the ADMIN wallet from the resolved reference. A paused or
        #    fully-locked ADMIN wallet does NOT stop the PARTNER wallet.
        if plan.get("status") == "planned":
            primary_plan = self._apply_wallet_sizing(
                {**plan, "tier": tier}, ADMIN_ACCOUNT_KEY, signal
            )
        else:
            # The shared resolver REJECTED this contract. That rejection is the
            # real reason the call cannot fill and it must be preserved verbatim.
            #
            # REGRESSION THIS FIXES: "live ask exceeds whale slippage cap" used to
            # be re-sized through ``_apply_wallet_sizing`` with ``equity_usd=0.0``
            # (the skip dict carries no balance), so the Admin DM read
            # "SKIPPED: Insufficient unlocked cash ($0.00 available for 5c
            # contract)" while the ADMIN wallet actually held $40.03. The operator
            # chased a phantom wallet failure instead of the real market condition
            # (the live ask had already blown past the whale's 0-5c entry cap).
            recovered_reason = str(plan.get("error") or plan.get("status") or "").strip()
            if recovered_reason and recovered_reason.lower() != "planned":
                primary_plan = {
                    "status": "skipped",
                    "reason": recovered_reason,
                    "error": recovered_reason,
                    "ticker": str(ticker),
                    "side": side,
                    "price": float(price),
                    "tier": tier,
                    "contracts": 0,
                    "account": ADMIN_ACCOUNT_KEY,
                    "recovered_from": recovered_reason,
                    "_client": plan.get("_client"),
                }
            else:
                # A truly empty resolver result (no reason at all) leaves the
                # ADMIN's own wallet math (locked floor, pause flag, tier band) as
                # the final say on whether this wallet trades.
                primary_plan = self._apply_wallet_sizing(
                    {
                        "status": "planned",
                        "ticker": str(ticker),
                        "side": side,
                        "price": float(price),
                        "tier": tier,
                        "contracts": 0,
                        "equity_usd": float(plan.get("equity_usd") or 0.0),
                        "cash_usd": plan.get("cash_usd"),
                        "_client": plan.get("_client"),
                    },
                    ADMIN_ACCOUNT_KEY,
                    signal,
                )
        primary_blocked = primary_plan.get("status") != "planned"
        if primary_blocked:
            result["primary"] = primary_plan

        # 5) Plan the PARTNER and SHIPMATE wallets independently from the SAME
        #    reference. Each lane's own state drives its sizing; the primary
        #    allocation cannot override either mirror wallet.
        whale = _is_whale_signal(signal)
        partner_executor = self._get_partner_executor() if whale else None
        shipmate_executor = self._get_shipmate_executor() if whale else None
        kaidonno_executor = self._get_kaidonno_executor() if whale else None
        tenant_executors = self._get_tenant_executors() if whale else []
        partner_task: Any = None
        shipmate_task: Any = None
        kaidonno_task: Any = None
        tenant_tasks: list[tuple[str, Any]] = []
        if partner_executor is not None:
            # Partner-owned state determines sizing; primary allocation cannot override it.
            partner_task = partner_executor.execute_dunecalls_signal(
                signal,
                ticker=str(ticker),
                price=float(price),
                tier=tier,
                alloc_pct=partner_alloc_pct,
                # The SAME accepted ceiling the primary lane resolved, so the
                # partner's taker retry ladder can chase the book up to the whale's
                # own entry cap. Without it the partner is pinned to the starting
                # ask and a one-cent move reads as "no liquidity".
                hard_max_price_cents=_ceiling_cents_for(signal, plan),
            )
        elif not whale:
            result["partner"] = {"status": "skipped", "reason": "standard_tier_primary_only"}
        else:
            result["partner"] = {"status": "disabled", "reason": "partner_not_configured"}
        if shipmate_executor is not None:
            # SHIPMATE-owned state determines sizing; identical contract to the
            # PARTNER lane so the third wallet needs no special-casing.
            shipmate_task = shipmate_executor.execute_dunecalls_signal(
                signal,
                ticker=str(ticker),
                price=float(price),
                tier=tier,
                alloc_pct=None,
                hard_max_price_cents=_ceiling_cents_for(signal, plan),
            )
        elif not whale:
            result["shipmate"] = {"status": "skipped", "reason": "standard_tier_primary_only"}
        else:
            result["shipmate"] = {"status": "disabled", "reason": "shipmate_not_configured"}
        if kaidonno_executor is not None:
            # KAIDONNO-owned state determines sizing; identical contract to the
            # PARTNER/SHIPMATE lanes so the fourth wallet needs no special-casing.
            kaidonno_task = kaidonno_executor.execute_dunecalls_signal(
                signal,
                ticker=str(ticker),
                price=float(price),
                tier=tier,
                alloc_pct=None,
                hard_max_price_cents=_ceiling_cents_for(signal, plan),
            )
        elif not whale:
            result["kaidonno"] = {"status": "skipped", "reason": "standard_tier_primary_only"}
        else:
            result["kaidonno"] = {"status": "disabled", "reason": "kaidonno_not_configured"}
        if tenant_executors:
            # Each full-tier tenant owns its sizing/state; identical contract to the
            # PARTNER/SHIPMATE/KAIDONNO lanes so tenants need no special-casing.
            for account_key, tenant_executor in tenant_executors:
                tenant_tasks.append(
                    (
                        account_key,
                        tenant_executor.execute_dunecalls_signal(
                            signal,
                            ticker=str(ticker),
                            price=float(price),
                            tier=tier,
                            alloc_pct=None,
                            hard_max_price_cents=_ceiling_cents_for(signal, plan),
                        ),
                    )
                )
        elif not whale:
            result["tenants"] = {}
        else:
            result["tenants"] = {}

        # 6) Submit lanes in STRICT PRIORITY ORDER: PRIMARY FIRST, then the two
        #    mirror wallets CONCURRENTLY. The ADMIN/Primary account owns whale-call
        #    priority, so its order is transmitted and acknowledged BEFORE the
        #    mirror lanes are even scheduled. PARTNER and SHIPMATE then run under
        #    ONE ``asyncio.gather(..., return_exceptions=True)``, so adding the
        #    third wallet adds ZERO serial latency to the second. Fault isolation
        #    is preserved: every leg is wrapped so one wallet's exception can
        #    never change another's status.
        if partner_task is None and shipmate_task is None and kaidonno_task is None and not tenant_tasks:
            if primary_blocked:
                return result
            primary_res: Any = await self._submit_primary(primary_plan)
            self._record_open(primary_plan, primary_res, ADMIN_ACCOUNT_KEY)
            result["primary"] = primary_res
            self._record_grader(
                signal=signal,
                ticker=str(ticker),
                side=side,
                price=price,
                verdict=verdict,
                admin_contracts=self._filled_contracts(primary_res),
                shipmate_contracts=0,
                kaidonno_contracts=0,
            )
            return result

        if primary_blocked:
            primary_res = primary_plan
        else:
            # PRIMARY-FIRST SEQUENCING. ``partner_task``/``shipmate_task`` are
            # coroutines that have NOT started yet (a coroutine only runs when
            # awaited), so awaiting the primary leg here genuinely transmits and
            # acknowledges the ADMIN order before either mirror lane is scheduled.
            try:
                primary_res = await self._submit_primary(primary_plan)
            except Exception as exc:  # noqa: BLE001 - fault isolation
                primary_res = exc
            if not isinstance(primary_res, BaseException):
                self._record_open(primary_plan, primary_res, ADMIN_ACCOUNT_KEY)

        # Mirror lanes fire CONCURRENTLY under one gather. ``None`` slots are
        # dropped so the gather only ever awaits real coroutines.
        static_lanes = [
            (name, coro)
            for name, coro in (
                ("partner", partner_task),
                ("shipmate", shipmate_task),
                ("kaidonno", kaidonno_task),
            )
            if coro is not None
        ]
        tenant_lanes = [(f"tenant:{key}", coro) for key, coro in tenant_tasks if coro is not None]
        active_lanes = static_lanes + tenant_lanes
        lane_results: dict[str, Any] = {}
        if active_lanes:
            gathered = await asyncio.gather(
                *(coro for _, coro in active_lanes), return_exceptions=True
            )
            for (name, _), item in zip(active_lanes, gathered, strict=False):
                lane_results[name] = item
        partner_res: Any = lane_results.get("partner")
        shipmate_res: Any = lane_results.get("shipmate")
        kaidonno_res: Any = lane_results.get("kaidonno")

        if isinstance(primary_res, BaseException):
            logger.error("Primary execution failed: %s", primary_res)
            result["primary"] = {"status": "error", "error": str(primary_res)[:160]}
        else:
            result["primary"] = primary_res
        if "partner" in lane_results:
            if isinstance(partner_res, BaseException):
                logger.error("Partner execution failed (fault-isolated): %s", partner_res)
                result["partner"] = {
                    "status": "error",
                    "error": str(partner_res)[:160],
                    "reason": "fault_isolated",
                }
            else:
                result["partner"] = partner_res
        if "shipmate" in lane_results:
            if isinstance(shipmate_res, BaseException):
                logger.error(
                    "Shipmate execution failed (fault-isolated): %s", shipmate_res
                )
                result["shipmate"] = {
                    "status": "error",
                    "error": str(shipmate_res)[:160],
                    "reason": "fault_isolated",
                }
            else:
                # The SHIPMATE executor writes its own OPEN ledger row on a fill,
                # exactly like the PARTNER executor, so no duplicate write here.
                result["shipmate"] = shipmate_res
        if "kaidonno" in lane_results:
            if isinstance(kaidonno_res, BaseException):
                logger.error(
                    "Kaidonno execution failed (fault-isolated): %s", kaidonno_res
                )
                result["kaidonno"] = {
                    "status": "error",
                    "error": str(kaidonno_res)[:160],
                    "reason": "fault_isolated",
                }
            else:
                # The KAIDONNO executor writes its own OPEN ledger row on a fill,
                # exactly like the PARTNER/SHIPMATE executors.
                result["kaidonno"] = kaidonno_res
        tenant_outcomes: dict[str, Any] = {}
        for account_key, _coro in tenant_tasks:
            name = f"tenant:{account_key}"
            if name not in lane_results:
                continue
            item = lane_results[name]
            if isinstance(item, BaseException):
                logger.error(
                    "Tenant %s execution failed (fault-isolated): %s", account_key, item
                )
                tenant_outcomes[account_key] = {
                    "status": "error",
                    "error": str(item)[:160],
                    "reason": "fault_isolated",
                }
            else:
                # Each tenant executor writes its own OPEN ledger row on a fill,
                # exactly like the PARTNER/SHIPMATE/KAIDONNO executors.
                tenant_outcomes[account_key] = item
                # Read-only diagnostic: surface each tenant's outcome (status +
                # reason/error) so a tenant that planned but skipped is never a
                # silent mystery on the next whale call.
                if isinstance(item, dict):
                    logger.info(
                        "tenant outcome %s: status=%s reason=%s error=%s",
                        account_key,
                        item.get("status"),
                        item.get("reason") or "",
                        item.get("error") or "",
                    )
        result["tenants"] = tenant_outcomes
        # 7) TIER-3 SHIPMATE POOL FAN-OUT (dynamic multi-tenant members). Runs only
        #    AFTER the Admin, Partner and static Shipmate lanes
        #    have been transmitted and acknowledged, so a slow, dead or broke
        #    Shipmate can never delay or corrupt the trusted wallets. Every leg is
        #    fault-isolated and the whole block is wrapped so Tier-3 can never
        #    raise into the whale pipeline.
        if whale:
            try:
                base_plan = _shipmate_base_plan(result)
                if base_plan is not None:
                    from btc_edge.kings_picks.shipmate_executor import (
                        fanout_shipmates,
                    )

                    fanout = await fanout_shipmates(
                        base_plan,
                        tier=tier,
                        timeframe=(
                            "1h" if _is_hourly_whale_call(signal, ticker) else "15m"
                        ),
                        is_whale=True,
                        hard_max_price_cents=_ceiling_cents_for(signal, plan),
                    )
                    if fanout.outcomes:
                        result["shipmates"] = {
                            "summary": fanout.summary_line(),
                            "outcomes": [o.__dict__ for o in fanout.outcomes],
                            "filled_total": fanout.filled_total,
                            "errors": fanout.errors,
                        }
            except Exception as exc:  # noqa: BLE001 - Tier-3 must never bubble
                logger.warning("shipmate fan-out failed (fault-isolated): %s", exc)
        # 8) Track the APPROVED call in the Whale Grader so it is graded the moment
        #    Kalshi settles it. ``primary_res`` may be the blocked plan dict, in
        #    which case ``_filled_contracts`` reports 0 for that wallet.
        self._record_grader(
            signal=signal,
            ticker=str(ticker),
            side=side,
            price=price,
            verdict=verdict,
            admin_contracts=self._filled_contracts(primary_res),
            partner_contracts=self._filled_contracts(partner_res),
            shipmate_contracts=self._filled_contracts(shipmate_res),
            kaidonno_contracts=self._filled_contracts(kaidonno_res),
            skubycx_contracts=sum(
                self._filled_contracts(o) for o in tenant_outcomes.values()
            ),
        )
        # 9) IMMEDIATE POST-WAGER GRADER (PATH B). Register a per-ticker watcher
        #    targeted at THIS contract's close_time, so the instant the 15m window
        #    expires the wager is graded and the per-wallet PnL scorecard is
        #    posted. A no-op when nothing filled.
        self._register_wager_watch(
            ticker=str(ticker),
            side=side,
            primary_res=primary_res,
            partner_res=partner_res,
            shipmate_res=shipmate_res,
            kaidonno_res=kaidonno_res,
            skubycx_res=tenant_outcomes,
            price=price,
        )
        return result

    # -- EXIT / position-reducing lane ---------------------------------------
    #
    # ``@Knight`` posts "Partly closed" / "Closed" / "Exit 75-80¢" when he takes
    # profit or bails. Those are NOT new entries: they must REDUCE what each
    # wallet already holds. This lane never runs the entry arbiter, never opens a
    # position and never writes a grader row — it only sells.

    def _exit_clients(self) -> dict[str, Any]:
        """Return ``{account_key: client}`` for every ENABLED wallet.

        ADMIN is always present (the primary executor owns the primary client);
        PARTNER and SHIPMATE appear only when their lane is enabled and their
        credentials resolve. A missing lane is reported as ``disabled`` in the
        exit payload instead of raising — one dead wallet must never block the
        other two from closing.
        """
        clients: dict[str, Any] = {}
        primary = getattr(self, "primary_executor", None)
        if primary is not None:
            client = getattr(primary, "client", None)
            if client is None:
                try:
                    client = primary._ensure_client()
                except Exception as exc:  # noqa: BLE001 - fault isolation
                    logger.warning("Primary client unavailable for exit: %s", exc)
                    client = None
            if client is not None:
                clients[ADMIN_ACCOUNT_KEY] = client
        try:
            partner = self._get_partner_executor()
        except Exception as exc:  # noqa: BLE001 - fault isolation
            logger.warning("Partner lane unavailable for exit: %s", exc)
            partner = None
        if partner is not None and getattr(partner, "client", None) is not None:
            clients[PARTNER_ACCOUNT_KEY] = partner.client
        try:
            shipmate = self._get_shipmate_executor()
        except Exception as exc:  # noqa: BLE001 - fault isolation
            logger.warning("Shipmate lane unavailable for exit: %s", exc)
            shipmate = None
        if shipmate is not None and getattr(shipmate, "client", None) is not None:
            clients[SHIPMATE_ACCOUNT_KEY] = shipmate.client
        try:
            kaidonno = self._get_kaidonno_executor()
        except Exception as exc:  # noqa: BLE001 - fault isolation
            logger.warning("Kaidonno lane unavailable for exit: %s", exc)
            kaidonno = None
        if kaidonno is not None and getattr(kaidonno, "client", None) is not None:
            clients[KAIDONNO_ACCOUNT_KEY] = kaidonno.client
        try:
            tenant_executors = self._get_tenant_executors()
        except Exception as exc:  # noqa: BLE001 - fault isolation
            logger.warning("Tenant lanes unavailable for exit: %s", exc)
            tenant_executors = []
        for account_key, tenant_executor in tenant_executors:
            if getattr(tenant_executor, "client", None) is not None:
                clients[account_key] = tenant_executor.client
        return clients

    def _exit_cooldown_state(self) -> tuple[dict[str, float], asyncio.Lock]:
        """Lazily create the per-ticker exit cooldown map + its serializing lock.

        Built on first use so a ``DualKalshiExecutor.__new__`` instance (the dry-run
        traces and unit tests) works without ever running ``__init__``.
        """
        cooldowns = getattr(self, "_exit_cooldown_map", None)
        if cooldowns is None:
            cooldowns = {}
            self._exit_cooldown_map = cooldowns
        lock = getattr(self, "_exit_cooldown_lock", None)
        if lock is None:
            lock = asyncio.Lock()
            self._exit_cooldown_lock = lock
        return cooldowns, lock

    async def _exit_cooldown_blocked(self, ticker: str) -> float | None:
        """Reserve ``ticker``'s exit slot; return seconds left when blocked.

        LedgerAPP embeds are edited in place, so the SAME contract can be posted
        twice within seconds. Without this guard the second post re-sells a
        position the first post already closed — leaving the wallet short. The
        check-and-reserve happens under one lock so two concurrent exit signals
        can never both win the same slot.
        """
        cooldowns, lock = self._exit_cooldown_state()
        async with lock:
            now = time.monotonic()
            # Prune finished windows so the map stays proportional to live markets.
            for key, stamp in list(cooldowns.items()):
                if (now - stamp) >= EXIT_COOLDOWN_SECONDS:
                    cooldowns.pop(key, None)
            last = cooldowns.get(ticker)
            if last is not None:
                return round(EXIT_COOLDOWN_SECONDS - (now - last), 1)
            cooldowns[ticker] = now
            return None

    async def execute_exit_signal(self, signal: KingsSignal) -> dict[str, Any]:
        """Sell/close the held position on ALL enabled wallets — never open one.

        ``signal.action`` must be ``ACTION_EXIT`` (the parser sets it from the
        "Partly closed" / "Closed" / "Exit" markers). BOTH markers liquidate 100%
        of the held quantity on every wallet — the Whale/Knight lane never sells a
        half (see :data:`WHALE_EXIT_ALWAYS_FULL`), so a "Partly closed" post can
        never leave the book half-open. The limit crosses the book immediately so
        the exit fills instead of hanging while the wager moves against us.
        """
        action = str(getattr(signal, "action", ACTION_OPEN) or ACTION_OPEN).upper()
        if action != ACTION_EXIT:
            return {
                "status": "skipped",
                "reason": "not_an_exit_signal",
                "action": action,
            }
        return await self._execute_exit_signal_locked(signal)

    async def _execute_exit_signal_locked(self, signal: KingsSignal) -> dict[str, Any]:
        """The exit fan-out body (called only for ``ACTION_EXIT`` signals)."""
        exit_mode = str(getattr(signal, "exit_mode", None) or EXIT_FULL).lower()
        if exit_mode not in (EXIT_PARTIAL, EXIT_FULL):
            exit_mode = EXIT_FULL
        # WHALE/KNIGHT POLICY: "Partly closed" is NOT a half-sell here. The parsed
        # mode is kept for the audit trail, but the order path always liquidates
        # the FULL held quantity — a half-closed book plus an in-place embed edit
        # is what flips a wallet short.
        if whale_exit_always_full():
            exit_mode = EXIT_FULL
        clients = getattr(self, "_exit_clients_override", None) or self._exit_clients()
        ticker = await self._resolve_exit_ticker(signal, clients)
        result: dict[str, Any] = {
            "status": "ok",
            "action": ACTION_EXIT,
            "exit_mode": exit_mode,
            "ticker": ticker,
            "side": str(getattr(signal, "side", "") or ""),
            "is_flip": is_flip_exit(signal),
            "caller": getattr(signal, "caller", None),
            "timestamp": getattr(signal, "timestamp", None),
            "exit_price_lo": getattr(signal, "exit_price_lo", None),
            "exit_price_hi": getattr(signal, "exit_price_hi", None),
        }
        if not ticker:
            result["status"] = "skipped"
            result["reason"] = "no_active_ticker"
            logger.warning("EXIT skipped: no active ticker could be resolved")
            return result
        if not clients:
            result["status"] = "skipped"
            result["reason"] = "no_wallets_available"
            logger.warning("EXIT skipped: no execution wallet clients available")
            return result

        # 60s PER-TICKER COOLDOWN: one exit per contract per minute. A rapid
        # LedgerAPP embed edit reposts the SAME contract; the second post must be
        # a no-op instead of selling a position that is already closed.
        cooldown_left = await self._exit_cooldown_blocked(ticker)
        if cooldown_left is not None:
            result["status"] = "skipped"
            result["reason"] = "exit_cooldown_active"
            result["cooldown_remaining_s"] = cooldown_left
            logger.warning(
                "EXIT skipped: %s is inside its %.0fs exit cooldown (%.1fs left)",
                ticker,
                EXIT_COOLDOWN_SECONDS,
                cooldown_left,
            )
            return result

        active: dict[str, Any] = {}
        static_accounts = (
            ADMIN_ACCOUNT_KEY,
            PARTNER_ACCOUNT_KEY,
            SHIPMATE_ACCOUNT_KEY,
            KAIDONNO_ACCOUNT_KEY,
        )
        # Tenant lanes (``USER_<id>``) are appended dynamically from the exit clients.
        all_accounts = list(static_accounts)
        for key in clients:
            if key not in all_accounts:
                all_accounts.append(key)
        for account in all_accounts:
            if account in clients:
                active[account] = clients[account]
            else:
                result[account.lower()] = {
                    "status": "disabled",
                    "reason": "lane_not_enabled",
                }

        # ONE ``asyncio.gather`` for all enabled wallets: an exit is time-critical
        # (the wager is moving), so the three sells are transmitted concurrently
        # and a single wallet's failure is fault-isolated from the other two.
        legs = await asyncio.gather(
            *(
                self._sell_wallet_position(account, client, signal, ticker, exit_mode)
                for account, client in active.items()
            ),
            return_exceptions=True,
        )
        for account, leg in zip(active.keys(), legs, strict=False):
            if isinstance(leg, BaseException):
                logger.error("Exit leg failed for %s (fault-isolated): %s", account, leg)
                result[account.lower()] = {
                    "status": "error",
                    "error": str(leg)[:160],
                    "reason": "fault_isolated",
                }
            else:
                result[account.lower()] = leg
        # The entry path exposes the ADMIN leg as ``primary``; mirror it so the
        # same receipt helpers can render an exit card without special-casing.
        result["primary"] = result.get("admin")
        logger.info(
            "EXIT fan-out mode=%s side=%s ticker=%s legs=%s",
            exit_mode,
            signal.side,
            ticker,
            {
                key: (val or {}).get("status")
                for key, val in result.items()
                if key in ("admin", "partner", "shipmate", "kaidonno") and isinstance(val, dict)
            },
        )
        return result

    async def execute_whale_flip(
        self, signal: KingsSignal, exit_result: dict[str, Any] | None = None
    ) -> dict[str, Any]:
        """Execute the OPPOSITE-side entry after a whale FLIP exit.

        A flip ("Closed, switching to UP") sells the held side (e.g. NO/DOWN) and
        immediately buys the opposite side (YES/UP). This runs AFTER the exit sold,
        reuses the full entry path (sizing + arbiter + guards + completion-ledger
        write) and returns per-wallet flip-leg status. It NEVER fires the opposite
        buy when the exit did not actually sell (a hard-rejected exit must not be
        chased with a blind opposite entry). Never raises.
        """
        exited_side = str(getattr(signal, "side", "") or "").strip().lower()
        if exited_side not in ("yes", "no"):
            return {"status": "skipped", "reason": "no_exit_side", "is_flip": True}
        opposite = "no" if exited_side == "yes" else "yes"

        # GUARD: only flip when the exit actually sold at least one leg. A
        # hard-rejected exit (auth/balance/invalid-ticker/halted) must never
        # blindly buy the opposite side.
        if exit_result is not None:
            sold = any(
                isinstance(leg, dict) and leg.get("status") in ("filled", "partial")
                for leg in (
                    exit_result.get("admin"),
                    exit_result.get("partner"),
                    exit_result.get("shipmate"),
                    exit_result.get("kaidonno"),
                )
            )
            if not sold:
                logger.info(
                    "whale flip: exit did not sell; skipping opposite %s entry", opposite
                )
                return {
                    "status": "skipped",
                    "reason": "exit_did_not_sell",
                    "is_flip": True,
                    "prior_side": exited_side,
                    "flip_side": opposite,
                    "trigger": FLIP_TRIGGER_EARLY_WHALE_EXIT,
                }

        new_signal = KingsSignal(
            asset=getattr(signal, "asset", "BTC"),
            contract_type=getattr(signal, "contract_type", "15m"),
            side=opposite,
            max_entry_price=getattr(signal, "max_entry_price", None),
            ticker=getattr(signal, "ticker", None),
            url=getattr(signal, "url", None),
            raw_text=getattr(signal, "raw_text", ""),
            call_tier=getattr(signal, "call_tier", "STANDARD"),
            action=ACTION_OPEN,
            exit_mode=None,
            caller=getattr(signal, "caller", None),
        )
        logger.info(
            "whale flip: %s -> %s entry on %s", exited_side, opposite, new_signal.ticker
        )
        # Arm the flip wager cap (task-local contextvar) so the opposite-side
        # entry cannot reuse full tenant sizing. ``contextvars`` keeps it scoped
        # to this task, so a concurrent normal order or second flip never sees it.
        cap_token = _FLIP_WAGER_CAP.set(whale_flip_max_wager_usd())
        try:
            entry = await self.execute_whale_signal(new_signal)
        except Exception as exc:  # noqa: BLE001 - a flip entry must not raise
            logger.error("whale flip: opposite-side entry failed: %s", exc)
            entry = {"status": "error", "reason": "flip_entry_failed", "error": str(exc)[:160]}
        finally:
            _FLIP_WAGER_CAP.reset(cap_token)

        # Stamp the flip metadata on the completion ledger for every filled wallet
        # so the flipped leg links back to the parent contract + direction.
        self._stamp_flip_ledger(exited_side, opposite, entry, exit_result)
        return {
            "status": "ok",
            "is_flip": True,
            "prior_side": exited_side,
            "flip_side": opposite,
            "trigger": FLIP_TRIGGER_EARLY_WHALE_EXIT,
            "ticker": getattr(signal, "ticker", None) or (exit_result or {}).get("ticker"),
            "entry": entry,
        }

    def _stamp_flip_ledger(
        self,
        prior_side: str,
        flip_side: str,
        entry: dict[str, Any],
        exit_result: dict[str, Any] | None,
    ) -> None:
        """Annotate filled flip legs with their parent/trigger metadata (best-effort)."""
        store = self.score_store
        if store is None or not hasattr(store, "record_flip_open"):
            return
        ticker = str((exit_result or {}).get("ticker") or "").strip()
        parent_call_id = make_call_id(ticker, prior_side) if ticker else ""
        # The entry payload exposes per-wallet legs under admin/partner/shipmate/
        # kaidonno (and user_* tenant lanes); stamp each filled leg.
        for account, leg in (entry or {}).items():
            if not isinstance(leg, dict):
                continue
            if not str(account).startswith(("admin", "partner", "shipmate", "kaidonno", "user_")):
                continue
            if leg.get("status") not in ("filled", "executed", "placed", "acknowledged"):
                continue
            leg_ticker = str(leg.get("ticker") or ticker).strip() or ticker
            if not leg_ticker:
                continue
            try:
                filled = int(leg.get("filled") or leg.get("contracts") or 0)
                entry_cents = int(round(float(leg.get("price") or 0.0) * 100))
            except (TypeError, ValueError):
                continue
            if filled <= 0:
                continue
            try:
                store.record_flip_open(
                    call_id=make_call_id(leg_ticker, flip_side),
                    account_key=str(account).upper(),
                    ticker=leg_ticker,
                    tier=str(leg.get("tier") or "STANDARD"),
                    contracts=filled,
                    entry_price_cents=max(0, entry_cents),
                    trigger=FLIP_TRIGGER_EARLY_WHALE_EXIT,
                    prior_side=prior_side,
                    parent_call_id=parent_call_id,
                )
            except Exception as exc:  # noqa: BLE001 - ledger stamp must not break the flip
                logger.debug("whale flip: ledger stamp failed (%s): %s", account, exc)

    async def _resolve_exit_ticker(
        self, signal: KingsSignal, clients: dict[str, Any]
    ) -> str | None:
        """The contract to exit: the whale's explicit ticker, else the ACTIVE 15m."""
        override = getattr(self, "_exit_active_ticker_override", None)
        if override:
            return str(override)
        explicit = str(getattr(signal, "ticker", "") or "").strip()
        if explicit:
            return explicit
        client = clients.get(ADMIN_ACCOUNT_KEY) or next(iter(clients.values()), None)
        if client is None:
            return None
        try:
            from btc_edge.connectors.kalshi_client import resolve_btc_15m_market

            data = await client.get_markets(series_ticker="KXBTC15M", limit=200)
            markets = data.get("markets") if isinstance(data, dict) else data
            active = resolve_btc_15m_market(markets or [])
            if active:
                return str(active.get("ticker") or "").strip() or None
        except Exception as exc:  # noqa: BLE001 - never break an exit on a lookup
            logger.warning("Exit ticker resolution failed: %s", exc)
        return None

    async def _exit_limit_price(
        self, client: Any, signal: KingsSignal, ticker: str, side: str
    ) -> float | None:
        """Aggressive marketable limit for a SELL of ``side`` on ``ticker``.

        ``max(1, best_bid_cents - 3)`` — 3 cents UNDER the live best bid so the
        order crosses the book immediately — never below the 5-cent floor. The
        whale's own exit band is only a FALLBACK for an empty/stale book: a
        resting sell would hang while the wager moves against us. Returns ``None``
        only when neither a live bid nor an exit band is available (selling blind
        at 1 cent is worse than reporting "no price").
        """
        best_bid: float | None = None
        try:
            from btc_edge.connectors.kalshi_client import parse_orderbook

            raw = await client.get_orderbook(ticker)
            book = parse_orderbook(raw if isinstance(raw, dict) else {}, ticker)
            if side == "no":
                # A NO contract's bid is the mirror of the YES ask.
                best_bid = round(1.0 - float(book.best_ask), 4) if book.best_ask else 0.0
            else:
                best_bid = float(book.best_bid or 0.0)
            if best_bid <= 0.0 or best_bid >= 1.0:
                best_bid = None
        except Exception as exc:  # noqa: BLE001 - a book miss must not block the exit
            logger.warning("Exit orderbook unavailable for %s: %s", ticker, exc)
            best_bid = None

        # PRIMARY: 3 cents under the live best bid (a marketable limit that fills
        # now). FALLBACK: the whale's own exit band minus the same offset.
        exit_lo = getattr(signal, "exit_price_lo", None)
        if best_bid is not None:
            price = best_bid - WHALE_EXIT_BID_OFFSET
        elif exit_lo is not None:
            price = float(exit_lo) - WHALE_EXIT_BID_OFFSET
        else:
            return None
        return max(WHALE_EXIT_PRICE_FLOOR, min(0.99, round(price, 2)))

    async def _sell_wallet_position(
        self,
        account: str,
        client: Any,
        signal: KingsSignal,
        ticker: str,
        exit_mode: str,
    ) -> dict[str, Any]:
        """Sell ONE wallet's held position on ``ticker`` (partial or full)."""
        from btc_edge.execution.position_ledger import resolve_held_rows

        wanted_side = str(getattr(signal, "side", "") or "").strip().lower() or None
        # An explicit whale ticker must match EXACTLY; the series fallback is only
        # used when the message carried no contract id at all. Each held row keeps
        # its OWN ticker so a series match is never sold as a different contract.
        explicit_ticker = bool(str(getattr(signal, "ticker", "") or "").strip())
        # Live-first with a persistent-ledger fallback (tight 1.5s timeout). An empty
        # result is ``no_open_position`` — we NEVER place a new BUY on an exit signal.
        held: list[tuple[str, int, str]] = await resolve_held_rows(
            client, account, ticker,
            ledger=self._position_ledger(),
            wanted_side=wanted_side,
            exact_ticker=explicit_ticker,
        )
        if not held:
            return {"status": "skipped", "reason": "no_open_position", "account": account}

        legs: list[dict[str, Any]] = []
        for side, qty, row_ticker in held:
            # 100% LIQUIDATION by default: the whale/knight lane never sells a
            # half. ``EXIT_PARTIAL`` is honoured only when the
            # ``whale_exit_always_full()`` switch is flipped OFF via
            # ``WHALE_EXIT_ALWAYS_FULL=false`` — then it sells 50% (rounded up).
            if whale_exit_always_full() or exit_mode == EXIT_FULL:
                count = qty
            else:
                count = min(qty, max(1, math.ceil(qty / 2)))
            price = await self._exit_limit_price(client, signal, row_ticker, side)
            if price is None:
                legs.append(
                    {
                        "status": "skipped",
                        "reason": "no_exit_price",
                        "account": account,
                        "side": side,
                        "contracts": 0,
                        "held": qty,
                    }
                )
                continue
            # TRANSIENT-AWARE SELL with bounded retry. A terminal rejection
            # (auth/balance/invalid-ticker/halted) aborts immediately; a transient
            # rejection (stale price / IOC-FOK mismatch / wide spread / rate limit)
            # re-queries the book and retries up to WHALE_EXIT_MAX_RETRIES.
            filled = 0
            remaining = 0
            order_id = None
            sell_price = price
            sell_error = None
            sell_reason = None
            sell_kind = None
            for attempt in range(WHALE_EXIT_MAX_RETRIES + 1):
                try:
                    resp = await client.create_order(
                        row_ticker,
                        side,
                        "sell",
                        count,
                        sell_price,
                        order_type="immediate_or_cancel",
                        # Position-REDUCING only: Kalshi rejects (or worst-case
                        # reverses) an exit that would open the opposite side.
                        reduce_only=True,
                    )
                except Exception as exc:  # noqa: BLE001 - one leg must not kill the rest
                    kind, detail = classify_order_rejection(exc)
                    sell_error = detail[:160]
                    # ``reason`` stays ``sell_failed`` for backward-compat with the
                    # exit receipt + existing callers; ``rejection_kind`` carries the
                    # terminal-vs-transient classification for observability/retry.
                    sell_reason = "sell_failed"
                    sell_kind = kind
                    if kind == "terminal" or attempt >= WHALE_EXIT_MAX_RETRIES:
                        break
                    # Transient: re-query the book and reprice before the retry.
                    await asyncio.sleep(WHALE_EXIT_RETRY_DELAY_S)
                    repriced = await self._exit_limit_price(client, signal, row_ticker, side)
                    if repriced is None:
                        sell_reason = "no_exit_price_on_retry"
                        break
                    sell_price = repriced
                    continue
                # Filled (or ack): parse the fill.
                try:
                    from btc_edge.connectors.kalshi_client import _order_meta

                    meta = _order_meta(resp)
                    order_id = meta.get("order_id")
                    # Use the ACTUAL reported fill count — a reported 0 is a real
                    # zero fill (IOC found no bid), never "assume fully filled".
                    # Only a payload that reports no fill count at all keeps the
                    # legacy assumption that the ack traded in full.
                    filled = (
                        int(meta["filled_count"])
                        if _exit_fill_reported(resp)
                        else count
                    )
                    remaining = meta.get("remaining_count")
                    remaining = int(remaining) if remaining is not None else max(0, count - filled)
                except Exception:  # noqa: BLE001 - a meta miss must not lose the fill
                    order_id = None
                    filled = count
                    remaining = 0
                if remaining > 0:
                    # Surface an unfilled remainder clearly — a cashout that left
                    # contracts on the book must never be reported as a clean exit.
                    logger.warning(
                        "EXIT partially filled on %s %s: %d filled, %d remaining",
                        account, row_ticker, filled, remaining,
                    )
                # Reconcile the local ledger so a future positions-read outage still
                # reflects the reduced/closed position (never a stale "still open").
                try:
                    self._position_ledger().record_exit(account, row_ticker, side, filled)
                except Exception as exc:  # noqa: BLE001 - ledger write must not fail the exit
                    logger.warning("EXIT ledger update failed for %s: %s", account, exc)
                # The retry succeeded: clear any stale transient error so the leg
                # is reported as a fill, not as the earlier failed attempt.
                sell_error = None
                sell_reason = None
                sell_kind = None
                break

            if sell_error is not None:
                legs.append(
                    {
                        "status": "error",
                        "reason": sell_reason or "sell_failed",
                        "rejection_kind": sell_kind,
                        "error": sell_error,
                        "account": account,
                        "side": side,
                        "contracts": count,
                        "price": sell_price,
                    }
                )
                continue
            if filled <= 0:
                legs.append(
                    {
                        "status": "unfilled",
                        "reason": "exit_zero_fill",
                        "account": account,
                        "side": side,
                        "contracts": 0,
                        "requested": count,
                        "held": qty,
                        "price": sell_price,
                        "order_id": order_id,
                        "ticker": row_ticker,
                        "remaining_count": remaining,
                    }
                )
                continue
            legs.append(
                {
                    "status": "filled",
                    "account": account,
                    "side": side,
                    "contracts": filled,
                    "requested": count,
                    "held": qty,
                    "price": sell_price,
                    "order_id": order_id,
                    "ticker": row_ticker,
                    "remaining_count": remaining,
                }
            )

        if not legs:
            return {"status": "skipped", "reason": "no_open_position", "account": account}
        if len(legs) == 1:
            return legs[0]
        # More than one held row on the same contract (rare: YES and NO both
        # open). Report the aggregate while keeping every leg visible.
        any_filled = any(leg.get("status") == "filled" for leg in legs)
        return {
            "status": "filled" if any_filled else "unfilled",
            "account": account,
            "contracts": sum(int(leg.get("contracts") or 0) for leg in legs),
            "price": legs[0].get("price"),
            "side": legs[0].get("side"),
            "ticker": ticker,
            "legs": legs,
        }

    async def force_longshot_entry(
        self,
        call_id: str,
        account_key: str,
        *,
        signal: KingsSignal | None = None,
    ) -> dict[str, Any]:
        """Manual override: force a HELD longshot's 15% entry on ONE wallet.

        Serialized through the SAME :data:`whale_execution_lock` as an automatic
        whale call, so a Force tap can never race an incoming call's balance read
        or order submission in the same millisecond.
        """
        async with whale_execution_lock.hold(hourly=False):
            return await self._force_longshot_entry_locked(
                call_id, account_key, signal=signal
            )

    async def _force_longshot_entry_locked(
        self,
        call_id: str,
        account_key: str,
        *,
        signal: KingsSignal | None = None,
    ) -> dict[str, Any]:
        """The serialized body of :meth:`force_longshot_entry`.

        The operator taps ``⚡ Force 15% Entry (Admin|Partner)`` after the
        Micro-Arbiter returned ``HOLD_MANUAL``. The contract, side and entry price
        are read back from the grader row, so the override trades EXACTLY what the
        shield blocked; the wager is re-sized on the hard-capped 15% longshot band
        with the locked vault floor still respected. The grader row is re-filed as
        an approved call so the fill is graded as a real WIN/LOSS rather than a
        SHIELD_SAVED.
        """
        cid = str(call_id or "").strip()
        acct = str(account_key or "").strip().upper()
        if acct not in (ADMIN_ACCOUNT_KEY, PARTNER_ACCOUNT_KEY):
            return {"status": "error", "error": f"unknown account {acct!r}", "call_id": cid}

        row: dict[str, Any] | None = None
        if self.grader_store is not None:
            try:
                row = self.grader_store.entry(cid)
            except Exception as exc:  # noqa: BLE001 - never crash the bridge
                logger.warning("force: grader lookup failed for %s: %s", cid, exc)
        if row is None:
            return {"status": "error", "error": "call_id not tracked", "call_id": cid}

        ticker = str(row.get("ticker") or "").strip()
        if not ticker:
            return {"status": "error", "error": "grader row has no ticker", "call_id": cid}
        side = str(row.get("side") or "yes").strip().lower()
        try:
            price_cents = int(row.get("entry_price_cents") or 0)
        except (TypeError, ValueError):
            price_cents = 0
        if price_cents <= 0:
            return {"status": "error", "error": "grader row has no entry price", "call_id": cid}
        price = round(price_cents / 100.0, 2)
        family = str(row.get("call_family") or FAMILY_LONGSHOT).strip().upper()

        if signal is None:
            signal = KingsSignal(
                ticker=ticker,
                side=side,
                max_entry_price=price,
                raw_text=f"forced longshot {ticker} {side} {price_cents}c",
                call_tier="EXPERIMENTAL",
            )

        result: dict[str, Any] = {
            "status": "forced",
            "call_id": cid,
            "ticker": ticker,
            "side": side,
            "price": price,
            "call_family": family,
            "account": acct,
            "alloc_pct": LONGSHOT_ALLOC_PCT,
            "arbiter_decision": "FORCED_MANUAL",
        }

        if acct == ADMIN_ACCOUNT_KEY:
            try:
                client = self.primary_executor._ensure_client()
            except Exception as exc:  # noqa: BLE001 - fail closed
                logger.error("force: primary client unavailable: %s", exc)
                client = None
            if client is None:
                return {**result, "status": "error", "error": "no primary client"}
            try:
                equity, cash = await fetch_equity(client)
            except Exception as exc:  # noqa: BLE001 - fail closed, never raise
                logger.warning("force: equity fetch failed: %s", exc)
                equity, cash = 0.0, 0.0
            plan = self._apply_wallet_sizing(
                {
                    "status": "planned",
                    "ticker": ticker,
                    "side": side,
                    "price": price,
                    "contracts": 0,
                    "tier": TIER_LONGSHOT,
                    # Force the whale's own cap + slippage as the ceiling so the
                    # forced taker ladder can actually cross the book.
                    "hard_max_price_cents": _ceiling_cents_for(signal, None),
                    "equity_usd": round(float(equity or 0.0), 2),
                    "cash_usd": round(float(cash or 0.0), 2),
                    "_client": client,
                    "forced_override": True,
                },
                ADMIN_ACCOUNT_KEY,
                signal,
            )
            if plan.get("status") != "planned":
                return {**result, "status": "skipped", "primary": plan}
            outcome = await self._submit_primary(plan)
            self._record_open(plan, outcome, ADMIN_ACCOUNT_KEY)
            result["primary"] = outcome
        else:
            partner_executor = self._get_partner_executor()
            if partner_executor is None:
                return {**result, "status": "error", "error": "partner_not_configured"}
            outcome = await partner_executor.execute_dunecalls_signal(
                signal,
                ticker=ticker,
                price=price,
                tier=TIER_LONGSHOT,
                alloc_pct=LONGSHOT_ALLOC_PCT,
                # Forced entries get the whale's own cap + slippage ceiling so the
                # taker ladder can cross the book instead of sitting at one price.
                hard_max_price_cents=_ceiling_cents_for(signal, None),
            )
            result["partner"] = outcome

        # Re-file the row as an APPROVED call so the Grader grades the actual fill.
        self._record_grader(
            signal=signal,
            ticker=ticker,
            side=side,
            price=price,
            verdict=ArbiterVerdict(
                family=family,
                decision=DECISION_AUTO_LONGSHOT,
                ask_price_cents=price_cents,
                reason="manual force override",
            ),
            admin_contracts=self._filled_contracts(result.get("primary")),
            partner_contracts=self._filled_contracts(result.get("partner")),
            kaidonno_contracts=self._filled_contracts(result.get("kaidonno")),
            skubycx_contracts=sum(
                self._filled_contracts(o)
                for o in (result.get("tenants") or {}).values()
            ),
        )
        return result

    async def plan_whale_signal(
        self,
        signal: KingsSignal,
        *,
        alloc_pct: float | None = None,
        partner_alloc_pct: float | None = None,
    ) -> dict[str, Any]:
        """Dry-run both wallets: resolve ticker/price/sizing, transmit nothing."""
        tier = call_tier_of(signal)
        primary_plan = await self.primary_executor._plan_order(signal, alloc_pct=alloc_pct)
        # Mirror the live path: apply the ADMIN wallet's locked-bankroll settings.
        primary_plan = self._apply_wallet_sizing(primary_plan, ADMIN_ACCOUNT_KEY, signal)
        result: dict[str, Any] = {"tier": tier, "primary": primary_plan, "partner": None}
        if not _is_whale_signal(signal):
            result["partner"] = {"status": "skipped", "reason": "standard_tier_primary_only"}
            return result

        partner_executor = self._get_partner_executor()
        if partner_executor is None:
            result["partner"] = {"status": "disabled", "reason": "partner_not_configured"}
            return result

        ticker = primary_plan.get("ticker") or getattr(signal, "ticker", None)
        price = primary_plan.get("price")
        if price is None:
            price = getattr(signal, "max_entry_price", None)
        if not ticker or price is None:
            result["partner"] = {"status": "skipped", "reason": "unresolved_contract"}
            return result

        resolved_alloc = None  # partner-owned allocation settings
        try:
            result["partner"] = await partner_executor.plan_dunecalls_signal(
                signal,
                ticker=str(ticker),
                price=float(price),
                tier=tier,
                alloc_pct=resolved_alloc,
                # Mirror the live path so a dry-run shows the same ceiling.
                hard_max_price_cents=_ceiling_cents_for(signal, primary_plan),
            )
        except Exception as exc:  # noqa: BLE001 - fault isolation
            logger.error("Partner planning failed (fault-isolated): %s", exc)
            result["partner"] = {
                "status": "error",
                "error": str(exc)[:160],
                "reason": "fault_isolated",
            }
        return result


