"""Per-account asset filtering + execution guardrails for the Shark fan-out.

These pure helpers are what the multi-wallet fan-out uses to (1) drop accounts
that have not armed an asset BEFORE any orderbook/model work, and (2) apply each
account's OWN risk guardrails independently so one account hitting its reserve
floor or price band can never block another account's fill.
"""

from __future__ import annotations

import threading
from typing import Any

from btc_edge.kings_picks.wallet_store import (
    HIGH_PRICE_BAND_MAX_CENTS,
    HIGH_PRICE_BAND_MIN_CENTS,
    WalletConfig,
    WalletConfigStore,
    asset_enabled,
)


def strict_price_band_ok(price_cents: Any) -> tuple[bool, str]:
    """Reject the 70c-90c fee-hostile band when ``strict_price_band`` is armed.

    Accepts a dollar fraction (``0.78``) or integer cents (``78``). Returns
    ``(allowed, reason)``.
    """
    try:
        raw = float(price_cents)
    except (TypeError, ValueError):
        return False, "invalid_price"
    cents = int(round(raw * 100)) if 0.0 < raw < 10.0 else int(round(raw))
    if HIGH_PRICE_BAND_MIN_CENTS <= cents <= HIGH_PRICE_BAND_MAX_CENTS:
        return False, "high_price_fee_erosion"
    return True, ""


def reserve_floor_ok(
    equity_usd: Any, cash_usd: Any, reserve_pct: Any
) -> tuple[bool, str]:
    """True when uninvested cash remains >= ``reserve_pct`` of equity.

    ``reserve_pct`` is the account's own reserve floor (``locked_reserve_pct``),
    so an account with a 0% floor (e.g. ADMIN) always passes while a 40% account
    blocks once cash drops below 40% of equity.
    """
    try:
        equity = float(equity_usd)
        cash = float(cash_usd)
        pct = float(reserve_pct)
    except (TypeError, ValueError):
        return False, "invalid_reserve_inputs"
    if equity <= 0:
        return False, "no_equity"
    if cash < equity * pct:
        return False, "reserve_floor_breached"
    return True, ""


def filter_accounts_for_asset(
    store: WalletConfigStore, asset: str
) -> list[WalletConfig]:
    """Accounts that are ARMED (``shark_bot_enabled``) and trade ``asset``."""
    return [
        cfg
        for cfg in store.list_all()
        if bool(cfg.shark_bot_enabled) and asset_enabled(cfg, asset)
    ]


def evaluate_account(
    cfg: WalletConfig,
    *,
    asset: str,
    price_cents: Any,
    equity_usd: Any,
    cash_usd: Any,
) -> dict[str, Any]:
    """Apply ONE account's guardrails to a candidate order (never raises).

    Order of checks: bot armed -> asset enabled -> strict price band -> reserve
    floor. Returns a verdict dict the fan-out can consume directly.
    """
    verdict: dict[str, Any] = {
        "account_key": cfg.account_key,
        "asset": asset,
        "asset_enabled": asset_enabled(cfg, asset),
        "bot_enabled": bool(cfg.shark_bot_enabled),
        "status": "skipped",
        "reason": "",
    }
    if not cfg.shark_bot_enabled:
        verdict["reason"] = "bot_disabled"
        return verdict
    if not asset_enabled(cfg, asset):
        verdict["reason"] = "asset_disabled"
        return verdict
    if cfg.strict_price_band:
        ok, reason = strict_price_band_ok(price_cents)
        if not ok:
            verdict["reason"] = reason
            return verdict
    ok, reason = reserve_floor_ok(equity_usd, cash_usd, cfg.locked_reserve_pct)
    if not ok:
        verdict["reason"] = reason
        return verdict
    verdict["status"] = "allowed"
    verdict["post_only"] = bool(cfg.maker_only_mode)
    return verdict


# ---------------------------------------------------------------------------
# Reliability safeguards (pure, testable)
# ---------------------------------------------------------------------------

SPOT_FEED_MAX_AGE_SEC = 3.0
RESTING_MAKER_MIN_SEC = 45.0


def spot_feed_fresh(
    last_update_ts: Any, now: Any, *, max_age_sec: float = SPOT_FEED_MAX_AGE_SEC
) -> bool:
    """True when the spot feed updated within ``max_age_sec`` (default 3s).

    A stale spot price (feed lag / socket death) must block order submission, or
    the engine sizes against a phantom price. Returns False on unparseable input.
    """
    try:
        age = float(now) - float(last_update_ts)
    except (TypeError, ValueError):
        return False
    return age < float(max_age_sec)


def maker_sweep_decision(
    *,
    time_to_expiry_sec: Any,
    signal_confident: bool,
    bot_enabled: bool,
    min_sec: float = RESTING_MAKER_MIN_SEC,
) -> tuple[bool, str]:
    """Whether a resting maker order must be cancelled, and why.

    Cancel when: (a) <= ``min_sec`` remain to expiry, (b) the signal flipped /
    dropped below confidence, or (c) the bot was toggled OFF.
    """
    try:
        tte = float(time_to_expiry_sec)
    except (TypeError, ValueError):
        return True, "unknown_expiry"
    if not bot_enabled:
        return True, "bot_disabled"
    if not signal_confident:
        return True, "signal_not_confident"
    if tte <= float(min_sec):
        return True, "near_expiry"
    return False, ""


class RestingMakerTracker:
    """Tracks resting post-only order ids per ``(account_id, ticker)``."""

    def __init__(self) -> None:
        self._orders: dict[tuple[str, str], str] = {}
        self._lock = threading.Lock()

    def add(self, account_id: str, ticker: str, order_id: str) -> None:
        with self._lock:
            self._orders[(str(account_id), str(ticker).upper())] = str(order_id)

    def get(self, account_id: str, ticker: str) -> str | None:
        with self._lock:
            return self._orders.get((str(account_id), str(ticker).upper()))

    def pop(self, account_id: str, ticker: str) -> str | None:
        with self._lock:
            return self._orders.pop((str(account_id), str(ticker).upper()), None)

    def __len__(self) -> int:
        with self._lock:
            return len(self._orders)

    def all_for_account(self, account_id: str) -> list[str]:
        with self._lock:
            return [
                oid
                for (acct, _ticker), oid in self._orders.items()
                if acct == str(account_id)
            ]

    def iter_account(self, account_id: str):
        """Yield ``(ticker, order_id)`` pairs for ``account_id`` (snapshot copy)."""
        with self._lock:
            items = [
                (ticker, oid)
                for (acct, ticker), oid in self._orders.items()
                if acct == str(account_id)
            ]
        for ticker, oid in items:
            yield ticker, oid


# Process-wide singleton so the dual executor (order placement) and the
# run_engine maker sweeper share ONE tracker.
_RESTING_TRACKER: RestingMakerTracker | None = None
_RESTING_TRACKER_LOCK = threading.Lock()


def get_resting_maker_tracker() -> RestingMakerTracker:
    global _RESTING_TRACKER
    if _RESTING_TRACKER is None:
        with _RESTING_TRACKER_LOCK:
            if _RESTING_TRACKER is None:
                _RESTING_TRACKER = RestingMakerTracker()
    return _RESTING_TRACKER


def reset_resting_maker_tracker() -> None:
    global _RESTING_TRACKER
    _RESTING_TRACKER = None

    def __len__(self) -> int:
        with self._lock:
            return len(self._orders)


def fanout_plan_for_asset(
    store: WalletConfigStore,
    *,
    asset: str,
    price_cents: Any,
    equity_by_account: dict[str, float] | None = None,
    cash_by_account: dict[str, float] | None = None,
) -> dict[str, dict[str, Any]]:
    """Evaluate every ARMED account that trades ``asset`` and return verdicts.

    Returns ``{account_key: verdict}`` from :func:`evaluate_account`. Accounts
    whose equity/cash is not supplied fall back to ``0.0``, which fails the
    reserve check CLOSED — a caller that cannot prove liquidity never fills.
    """
    equity_by_account = equity_by_account or {}
    cash_by_account = cash_by_account or {}
    verdicts: dict[str, dict[str, Any]] = {}
    for cfg in filter_accounts_for_asset(store, asset):
        equity = float(equity_by_account.get(cfg.account_key, 0.0))
        cash = float(cash_by_account.get(cfg.account_key, 0.0))
        verdicts[cfg.account_key] = evaluate_account(
            cfg, asset=asset, price_cents=price_cents, equity_usd=equity, cash_usd=cash
        )
    return verdicts


def kings_flip_active() -> bool:
    """True while ``DualKalshiExecutor.execute_whale_flip`` places its opposite leg.

    ``execute_whale_flip`` arms the task-local ``_FLIP_WAGER_CAP`` contextvar ONLY
    after verifying the exit actually sold, so every Kings wallet executor can
    pass ``flip=True`` to the shared directional lease (replacing the Kings
    lane's OWN pre-flip leg) without threading a new argument through the
    planner. Any import/lookup failure returns False (no flip -> stricter lock).
    """
    try:
        from btc_edge.kings_picks.dual_executor import _FLIP_WAGER_CAP
    except Exception:  # noqa: BLE001 - an import failure must never loosen the lock
        return False
    try:
        return _FLIP_WAGER_CAP.get() is not None
    except LookupError:
        return False
