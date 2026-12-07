"""Kraken Control — per-account toggles, cross-bot wallet budgeting, and
dual-channel premium desk broadcasting for the rebranded Squid (manual Kalshi
trade mirror).

This module is the control plane layered on top of the existing
``btc_edge.squid`` package (which stays import/DB backward-compatible). It adds:

* a per-personal-account ON/OFF toggle plus a custom wager floor/ceiling
  (default $150-$500),
* cross-bot shared-wallet percentage allocation so Kraken + Shark + Whale + Kings
  never double-spend the same bankroll,
* atomic (locked) wager reservation so two bots firing in the same instant cannot
  both claim the same capital,
* premium "Private Trading Desk" entry/settlement card formatters,
* a failure-isolated dual-channel Telegram broadcaster.

All decision math is in PURE, deterministic functions so it is unit-testable
without a network, a DB, or an event loop.
"""

from __future__ import annotations

import logging
import threading
import time
from dataclasses import dataclass
from typing import Any, Callable

logger = logging.getLogger(__name__)

#: Default custom wager bounds (USD). A Kraken wager must land inside
#: ``[floor, ceiling]`` — below the floor it is SKIPPED (too small), above the
#: ceiling it is CLAMPED. Per-account overrides live in ``wallet_configs``.
DEFAULT_WAGER_FLOOR_USD = 150.0
DEFAULT_WAGER_CEILING_USD = 500.0

#: Default Kraken slice of the tradable pool (10%).
DEFAULT_KRAKEN_ALLOC_PCT = 0.10

#: Deterministic wager dispositions.
PLACE = "place"
SKIP_DISABLED = "skip_disabled"
SKIP_NO_BUDGET = "skip_no_budget"
SKIP_BELOW_FLOOR = "skip_below_floor"
CLAMP_ABOVE_CEILING = "clamp_above_ceiling"

#: Dual broadcast destinations (Section 3). Public/private channel + the private
#: supergroup topic. Env overrides exist for each.
DEST_CHANNEL = "@btcpearlblk"
DEST_TOPIC_CHAT = "-1004487238478"
DEST_TOPIC_THREAD = "849"


# --------------------------------------------------------------------------- #
# Config and decision dataclasses
# --------------------------------------------------------------------------- #

@dataclass(frozen=True)
class KrakenConfig:
    """Per-account Kraken control-plane settings."""

    enabled: bool = True
    wager_floor_usd: float = DEFAULT_WAGER_FLOOR_USD
    wager_ceiling_usd: float = DEFAULT_WAGER_CEILING_USD
    alloc_pct: float = DEFAULT_KRAKEN_ALLOC_PCT

    def normalized(self) -> "KrakenConfig":
        floor, ceiling = clamp_wager_bounds(self.wager_floor_usd, self.wager_ceiling_usd)
        return KrakenConfig(
            enabled=bool(self.enabled),
            wager_floor_usd=floor,
            wager_ceiling_usd=ceiling,
            alloc_pct=normalize_alloc_pct(self.alloc_pct),
        )


@dataclass(frozen=True)
class WagerDecision:
    """Outcome of :func:`decide_wager` — the final wager and why."""

    amount_usd: float
    disposition: str
    reason: str = ""

    @property
    def skipped(self) -> bool:
        return self.disposition != PLACE

    @property
    def clamped(self) -> bool:
        return self.disposition == CLAMP_ABOVE_CEILING


# --------------------------------------------------------------------------- #
# Pure helpers
# --------------------------------------------------------------------------- #

def clamp_wager_bounds(floor_usd: Any, ceiling_usd: Any) -> tuple[float, float]:
    """Return ``(floor, ceiling)`` with ``0 <= floor <= ceiling <= 5000``.

    Junk input fails soft: a missing/invalid floor becomes the default floor and a
    ceiling below the floor is raised to the floor so the band is never inverted.
    """
    try:
        floor = float(floor_usd)
    except (TypeError, ValueError):
        floor = DEFAULT_WAGER_FLOOR_USD
    try:
        ceiling = float(ceiling_usd)
    except (TypeError, ValueError):
        ceiling = DEFAULT_WAGER_CEILING_USD
    floor = max(0.0, min(5000.0, floor))
    ceiling = max(0.0, min(5000.0, ceiling))
    ceiling = max(floor, ceiling)
    return floor, ceiling


def normalize_alloc_pct(value: Any) -> float:
    """Normalise ``10`` / ``"10%"`` / ``0.10`` to a 0..1 FRACTION (10% -> 0.10)."""
    text = str(value if value is not None else "").strip().rstrip("%").strip()
    try:
        number = float(text)
    except (TypeError, ValueError):
        return 0.0
    if number < 0:
        return 0.0
    if number > 1.0:
        number /= 100.0
    return max(0.0, min(1.0, number))


def compute_kraken_budget(
    *,
    tradable_usd: Any,
    kraken_alloc_pct: Any,
    other_active_alloc_pcts: dict[str, float] | None = None,
) -> float:
    """Kraken's available risk budget across *all active bots* on the wallet.

    Each active bot claims a fraction of the tradable pool (the cash above the
    locked reserve). When the combined fractions exceed 1.0 — e.g. Kraken + Shark
    + Whale all on — every slice is scaled down proportionally so the wallet can
    never over-allocate or double-spend the same bankroll.

    Returns Kraken's slice in USD (>= 0).
    """
    tradable = max(0.0, float(tradable_usd or 0.0))
    kraken = normalize_alloc_pct(kraken_alloc_pct)
    others = sum(
        normalize_alloc_pct(v) for v in (other_active_alloc_pcts or {}).values()
    )
    total_active = kraken + others
    if total_active <= 0.0:
        return 0.0
    scale = 1.0 / total_active if total_active > 1.0 else 1.0
    return round(tradable * kraken * scale, 2)


def decide_wager(computed_usd: Any, config: KrakenConfig | None) -> WagerDecision:
    """Apply the explicit, deterministic floor/ceiling rule.

    * disabled           -> SKIP
    * no budget (<= 0)   -> SKIP
    * below floor        -> SKIP (a sub-floor wager is too small to be meaningful)
    * above ceiling      -> CLAMP to the ceiling
    * otherwise          -> PLACE

    This is the single source of truth for the "skip vs. clamp" rule: below floor
    SKIPS (never silently inflates a tiny wager), above ceiling CLAMPS (never lets
    a % allocation exceed the hard cap).
    """
    cfg = (config or KrakenConfig()).normalized()
    if not cfg.enabled:
        return WagerDecision(0.0, SKIP_DISABLED, "Kraken is OFF for this account")
    try:
        computed = max(0.0, float(computed_usd))
    except (TypeError, ValueError):
        computed = 0.0
    if computed <= 0.0:
        return WagerDecision(0.0, SKIP_NO_BUDGET, "no risk budget available")
    if computed < cfg.wager_floor_usd:
        return WagerDecision(
            0.0,
            SKIP_BELOW_FLOOR,
            f"${computed:.2f} < ${cfg.wager_floor_usd:.0f} floor — skipping (too small)",
        )
    if computed > cfg.wager_ceiling_usd:
        return WagerDecision(
            round(cfg.wager_ceiling_usd, 2),
            CLAMP_ABOVE_CEILING,
            f"${computed:.2f} > ${cfg.wager_ceiling_usd:.0f} ceiling — clamped",
        )
    return WagerDecision(round(computed, 2), PLACE, "")


# --------------------------------------------------------------------------- #
# Atomic reservation
# --------------------------------------------------------------------------- #

class KrakenControl:
    """Per-account Kraken configs + atomic in-flight wager reservations.

    ``reserve``/``release`` are guarded by a single lock so two bots firing in the
    same instant cannot both claim the same capital: the second ``reserve`` that
    would push the account past its tradable pool returns ``False`` and the caller
    must skip or downsize.
    """

    def __init__(self, configs: dict[str, KrakenConfig] | None = None) -> None:
        self._lock = threading.RLock()  # reentrant: toggle() nests set_config()
        self._configs: dict[str, KrakenConfig] = {}
        self._pending: dict[str, float] = {}
        for key, cfg in (configs or {}).items():
            self._configs[self._key(key)] = cfg.normalized()

    def _key(self, account_key: Any) -> str:
        return str(account_key or "").strip().upper()

    def get_config(self, account_key: Any) -> KrakenConfig:
        return self._configs.get(self._key(account_key), KrakenConfig()).normalized()

    def set_config(self, account_key: Any, config: KrakenConfig) -> KrakenConfig:
        key = self._key(account_key)
        with self._lock:
            self._configs[key] = config.normalized()
            return self._configs[key]

    def toggle(self, account_key: Any) -> KrakenConfig:
        key = self._key(account_key)
        with self._lock:
            cfg = self.get_config(key)
            return self.set_config(key, KrakenConfig(
                enabled=not cfg.enabled,
                wager_floor_usd=cfg.wager_floor_usd,
                wager_ceiling_usd=cfg.wager_ceiling_usd,
                alloc_pct=cfg.alloc_pct,
            ))

    def pending_exposure(self, account_key: Any) -> float:
        with self._lock:
            return round(self._pending.get(self._key(account_key), 0.0), 2)

    def reserve(self, account_key: Any, amount_usd: Any, tradable_usd: Any) -> bool:
        """Atomically reserve ``amount_usd`` against ``tradable_usd``.

        Returns ``True`` if the reservation succeeded, ``False`` if it would push
        the account's total pending exposure past the tradable pool (double-spend
        guard).
        """
        key = self._key(account_key)
        try:
            amount = max(0.0, float(amount_usd))
        except (TypeError, ValueError):
            amount = 0.0
        try:
            tradable = max(0.0, float(tradable_usd))
        except (TypeError, ValueError):
            tradable = 0.0
        with self._lock:
            already = self._pending.get(key, 0.0)
            if already + amount > tradable:
                return False
            self._pending[key] = already + amount
            return True

    def release(self, account_key: Any, amount_usd: Any) -> None:
        key = self._key(account_key)
        try:
            amount = max(0.0, float(amount_usd))
        except (TypeError, ValueError):
            amount = 0.0
        with self._lock:
            self._pending[key] = max(0.0, self._pending.get(key, 0.0) - amount)

    def plan_wager(
        self,
        account_key: Any,
        tradable_usd: Any,
        other_active_alloc_pcts: dict[str, float] | None = None,
        *,
        auto_reserve: bool = False,
    ) -> WagerDecision:
        """Full pipeline: budget -> floor/ceiling -> (optional) atomic reserve.

        With ``auto_reserve=True`` the decision's amount is atomically reserved
        against the tradable pool, so concurrent callers cannot double-spend.
        """
        key = self._key(account_key)
        cfg = self.get_config(key)
        if not cfg.enabled:
            return WagerDecision(0.0, SKIP_DISABLED, "Kraken is OFF for this account")
        budget = compute_kraken_budget(
            tradable_usd=tradable_usd,
            kraken_alloc_pct=cfg.alloc_pct,
            other_active_alloc_pcts=other_active_alloc_pcts,
        )
        decision = decide_wager(budget, cfg)
        if auto_reserve and decision.disposition == PLACE:
            if not self.reserve(key, decision.amount_usd, tradable_usd):
                return WagerDecision(
                    0.0, SKIP_NO_BUDGET, "reservation rejected (tradable pool exhausted)"
                )
        return decision


# --------------------------------------------------------------------------- #
# Premium "Private Trading Desk" formatters
# --------------------------------------------------------------------------- #

def _side_label(side: Any) -> str:
    return "YES" if str(side or "yes").strip().lower() in ("yes", "up") else "NO"


def _ts_stamp(ts: Any = None) -> str:
    return time.strftime(
        "%Y-%m-%d %H:%M:%SZ", time.gmtime(float(ts) if ts else time.time())
    )


def format_premium_entry(
    *,
    ticker: str,
    side: str,
    entry_cents: int,
    tier: str,
    wager_usd: float,
    contracts: int,
    ts: Any = None,
) -> str:
    """Institutional "Private Trading Desk" entry alert for ``@btcpearlblk``."""
    return "\n".join([
        "🏦 PRIVATE TRADING DESK — HIGH-VALUE LIVE WHALE CALL",
        "──────────────────────────────",
        f"📊 Contract: {ticker}",
        f"🎯 Side: {_side_label(side)} | Entry: {entry_cents}¢",
        f"💎 Conviction Tier: {tier} | Size: ${wager_usd:,.2f} ({contracts} contracts)",
        f"🕒 {_ts_stamp(ts)}",
    ])


def format_premium_settlement(
    *,
    ticker: str,
    side: str,
    entry_cents: int,
    exit_cents: int,
    net_pnl_usd: float,
    won: bool,
    record: dict[str, Any] | None = None,
    ts: Any = None,
) -> str:
    """Institutional settlement alert: Win/Loss, Entry -> Exit, PnL, session record."""
    result = "WIN ✅" if won else "LOSS ❌"
    sign = "+" if net_pnl_usd >= 0 else "-"
    pnl = f"{sign}${abs(net_pnl_usd):,.2f}"
    rec = record or {}
    lines = [
        "🏦 PRIVATE TRADING DESK — SETTLEMENT",
        "──────────────────────────────",
        f"📊 Contract: {ticker} | {_side_label(side)}",
        f"🏁 Result: {result}",
        f"🔁 {entry_cents}¢ → {exit_cents}¢",
        f"💰 Net PnL: {pnl}",
    ]
    if "wins" in rec or "losses" in rec:
        wins = int(rec.get("wins", 0))
        losses = int(rec.get("losses", 0))
        net = rec.get("net_pnl", net_pnl_usd)
        nsign = "+" if net >= 0 else "-"
        lines.append(f"📈 Session: {wins}W / {losses}L | {nsign}${abs(float(net)):,.2f}")
    lines.append(f"🕒 {_ts_stamp(ts)}")
    return "\n".join(lines)


# --------------------------------------------------------------------------- #
# Dual-channel broadcaster (failure-isolated)
# --------------------------------------------------------------------------- #

class KrakenBroadcaster:
    """Posts a message to BOTH Kraken destinations with per-destination isolation.

    A Telegram API hiccup on one channel is caught and logged, never raised, and
    never blocks the other channel or the caller. ``send_fn`` is injectable so
    tests can assert payloads without any network.
    """

    def __init__(
        self,
        *,
        bot_token: str = "",
        destinations: list[dict[str, str]] | None = None,
        send_fn: Callable[..., Any] | None = None,
        timeout: float = 10.0,
    ) -> None:
        import os

        self.bot_token = bot_token or os.getenv("TELEGRAM_BOT_TOKEN", "").strip()
        self.timeout = timeout
        self.send_fn = send_fn
        self.destinations = destinations or [
            {"chat_id": os.getenv("KRAKEN_CHANNEL", DEST_CHANNEL), "thread_id": ""},
            {
                "chat_id": os.getenv("KRAKEN_TOPIC_CHAT_ID", DEST_TOPIC_CHAT),
                "thread_id": os.getenv("KRAKEN_TOPIC_THREAD_ID", DEST_TOPIC_THREAD),
            },
        ]

    async def _send_one(self, text: str, dest: dict[str, str], reply_to: str = "") -> Any:
        if self.send_fn is not None:
            return await self.send_fn(
                text,
                chat_id=dest["chat_id"],
                thread_id=dest.get("thread_id", ""),
                reply_to=reply_to or None,
            )
        import httpx

        if not self.bot_token:
            return None
        payload: dict[str, Any] = {
            "chat_id": dest["chat_id"],
            "text": text,
            "disable_web_page_preview": True,
        }
        thread_id = dest.get("thread_id", "")
        if thread_id:
            payload["message_thread_id"] = int(thread_id)
        if reply_to:
            payload["reply_to_message_id"] = int(reply_to)
        async with httpx.AsyncClient(timeout=self.timeout) as cli:
            resp = await cli.post(
                f"https://api.telegram.org/bot{self.bot_token}/sendMessage",
                json=payload,
            )
        return resp.json()

    async def broadcast(self, text: str, reply_to: str = "") -> list[str]:
        """Send to every destination; return per-destination status strings.

        Never raises — each destination is isolated in its own try/except.
        """
        results: list[str] = []
        for dest in self.destinations:
            try:
                await self._send_one(text, dest, reply_to=reply_to)
                results.append(f"ok:{dest['chat_id']}")
            except Exception as exc:  # noqa: BLE001 - broadcast must never crash execution
                logger.warning(
                    "kraken broadcast to %s failed: %s", dest.get("chat_id"), exc
                )
                results.append(f"failed:{dest['chat_id']}:{exc}")
        return results


__all__ = [
    "CLAMP_ABOVE_CEILING",
    "DEFAULT_KRAKEN_ALLOC_PCT",
    "DEFAULT_WAGER_CEILING_USD",
    "DEFAULT_WAGER_FLOOR_USD",
    "DEST_CHANNEL",
    "DEST_TOPIC_CHAT",
    "DEST_TOPIC_THREAD",
    "PLACE",
    "SKIP_BELOW_FLOOR",
    "SKIP_DISABLED",
    "SKIP_NO_BUDGET",
    "KrakenBroadcaster",
    "KrakenConfig",
    "KrakenControl",
    "WagerDecision",
    "clamp_wager_bounds",
    "compute_kraken_budget",
    "decide_wager",
    "format_premium_entry",
    "format_premium_settlement",
    "normalize_alloc_pct",
]
