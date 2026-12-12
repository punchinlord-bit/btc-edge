"""Shark Bot per-account guardrail fan-out.

Single choke point for the Shark Bot's OWN algorithmic order path: before any
order hits Kalshi, apply the spot-freshness gate, evaluate each armed account's
``WalletConfig`` guardrails (``fanout_plan_for_asset``), submit with ``maker_only``
+ ``idempotent_client_order_id``, and register confirmed ``resting`` orders in the
shared ``RestingMakerTracker`` so ``run_engine._maker_sweeper_loop`` cancels them
automatically on expiry / signal-flip / account-disable.

Call this from the Shark decision path (``trading_loop``) in place of the raw
``router.place_order_async`` / ``kalshi_client.submit_guaranteed_order`` call.
"""

from __future__ import annotations

import asyncio
import logging
import time
from typing import Any, Awaitable, Callable

from btc_edge.connectors.kalshi_client import idempotent_client_order_id
from btc_edge.kings_picks.account_guards import (
    SPOT_FEED_MAX_AGE_SEC,
    RestingMakerTracker,
    fanout_plan_for_asset,
    get_resting_maker_tracker,
    spot_feed_fresh,
)
from btc_edge.kings_picks.wallet_store import WalletConfigStore

logger = logging.getLogger(__name__)

#: ``submit(account_key, ticker, side, count, price, *, maker_only, client_order_id)``
SubmitFn = Callable[..., Awaitable[dict[str, Any]]]


def _filter_allowed_by_tenant_tree(
    allowed: dict[str, dict[str, Any]],
) -> tuple[dict[str, dict[str, Any]], dict[str, str]]:
    """Drop accounts the unified tenant tree does not entitle to a Shark entry."""
    try:
        from btc_edge.accounts.tenant_tree import LANE_SHARK, may_open_new_entry
    except Exception as exc:  # noqa: BLE001 - fail closed for members
        logger.error("shark fanout: tenant tree unavailable (%s); ADMIN only", exc)
        kept = {k: v for k, v in allowed.items() if str(k).upper() == "ADMIN"}
        return kept, {k: "tenant_tree_unavailable" for k in allowed if k not in kept}
    kept: dict[str, dict[str, Any]] = {}
    rejected: dict[str, str] = {}
    for key, verdict in allowed.items():
        ok, reason = may_open_new_entry(key, LANE_SHARK)
        if ok:
            kept[key] = verdict
        else:
            rejected[key] = reason
    return kept, rejected


async def submit_shark_fanout(
    *,
    store: WalletConfigStore,
    submit: SubmitFn,
    asset: str,
    ticker: str,
    side: str,
    price: float,
    count: int,
    equity_by_account: dict[str, float],
    cash_by_account: dict[str, float],
    spot_last_update_ts: float,
    now: float | None = None,
    window_epoch: Any = "",
    tracker: RestingMakerTracker | None = None,
    risk_controller: Any = None,
    venue: str = "kalshi",
    win_prob: float | None = None,
    is_maker: bool = False,
) -> dict[str, Any]:
    """Apply guardrails and submit a Shark order for every allowed account.

    Returns a summary carrying per-account outcomes (each tagged
    ``[SHARK | ASSET | MAKER]`` or ``[SHARK | ASSET | TAKER]``). Never raises: a
    per-account error is isolated via ``asyncio.gather(return_exceptions=True)``.
    """
    now = time.time() if now is None else now

    # 1) Stale-feed gate: a spot tick older than 3s blocks EVERY account.
    if not spot_feed_fresh(spot_last_update_ts, now, max_age_sec=SPOT_FEED_MAX_AGE_SEC):
        logger.warning("shark fanout: stale spot feed for %s; blocking submission", asset)
        return {"status": "blocked", "reason": "stale_feed", "asset": asset}

    price_cents = max(1, min(99, int(round(float(price) * 100))))

    # 2) Per-account guardrail verdicts (trade_<asset>, strict band, reserve, etc.).
    verdicts = fanout_plan_for_asset(
        store,
        asset=asset,
        price_cents=price_cents,
        equity_by_account=equity_by_account,
        cash_by_account=cash_by_account,
    )
    allowed = {key: v for key, v in verdicts.items() if v.get("status") == "allowed"}
    # 2b) Unified tenant tree: only accounts entitled to the Shark lane (active,
    #     auto-trade tier, wallet auth verified) may open a NEW Shark entry. ADMIN
    #     always passes; an account missing from the tree fails CLOSED.
    allowed, rejected_by_tree = _filter_allowed_by_tenant_tree(allowed)
    for key, reason in rejected_by_tree.items():
        verdicts[key] = {**verdicts.get(key, {}), "status": "blocked", "reason": reason}
    # Per-account personality risk: each armed account applies ITS OWN thresholds
    # (edge floor, longshot floor) before submission. A Turtle account and a Blood
    # account therefore receive DIFFERENT approvals for the same opportunity — one
    # user's personality never leaks into another.
    rejected_by_personality: dict[str, str] = {}
    if risk_controller is not None and win_prob is not None:
        per_account = personality_risk_for_accounts(
            risk_controller, store, asset=asset, venue=venue, side=side,
            win_prob=win_prob, entry_price=price, live_balance=100.0, is_maker=is_maker,
        )
        rejected_by_personality = {
            key: per_account[key].reason
            for key in allowed
            if per_account.get(key) is not None and not per_account[key].approved
        }
        allowed = {
            key: v for key, v in allowed.items()
            if per_account.get(key) is not None and per_account[key].approved
        }
    if not allowed:
        logger.info("shark fanout: no allowed accounts for %s (%s)", asset, verdicts)
        return {
            "status": "skipped", "reason": "no_allowed_accounts", "asset": asset,
            "rejected_by_personality": rejected_by_personality,
        }

    tracker = tracker or get_resting_maker_tracker()

    async def _submit_one(account_key: str, verdict: dict[str, Any]) -> dict[str, Any]:
        maker_only = bool(verdict.get("post_only"))
        cid = idempotent_client_order_id(
            account_key, ticker, str(window_epoch or ticker), side, price_cents
        )
        try:
            resp = await submit(
                account_key, ticker, side, count, price,
                maker_only=maker_only, client_order_id=cid,
            )
        except Exception as exc:  # noqa: BLE001 - fault isolation
            return {"account": account_key, "status": "error", "error": str(exc)[:160]}
        order = (resp.get("order") or resp) if isinstance(resp, dict) else {}
        order_id = order.get("order_id")
        status = str(order.get("status") or "").lower()
        if order_id and status == "resting":
            tracker.add(account_key, ticker, str(order_id))
        return {
            "account": account_key,
            "status": status or "placed",
            "order_id": order_id,
            "tag": f"[SHARK | {asset} | {'MAKER' if maker_only else 'TAKER'}]",
            "maker_only": maker_only,
        }

    gathered = await asyncio.gather(
        *(_submit_one(key, verdicts[key]) for key in allowed),
        return_exceptions=True,
    )
    outcomes = [
        (r if isinstance(r, dict) else {"status": "error", "error": str(r)[:160]})
        for r in gathered
    ]
    return {
        "status": "fanout",
        "asset": asset,
        "ticker": ticker,
        "outcomes": outcomes,
        "skipped": {
            key: v.get("reason") for key, v in verdicts.items() if key not in allowed
        },
        "rejected_by_personality": rejected_by_personality,
    }
def personality_risk_for_accounts(
    risk_controller: Any,
    store: WalletConfigStore,
    *,
    asset: str,
    venue: str,
    side: str,
    win_prob: float,
    entry_price: float,
    live_balance: float,
    is_maker: bool = False,
) -> dict[str, Any]:
    """Evaluate the risk decision PER-ARMED-ACCOUNT, each with its OWN personality.

    This is the multi-user isolation boundary: a Turtle account and a Blood account
    receive DIFFERENT ``RiskDecision`` objects for the SAME opportunity because each
    applies its own thresholds (edge floor, longshot floor, Kelly, bankroll cap).

    Returns ``{account_key: RiskDecision}``. Pure and side-effect free — it never
    submits an order, so tests can drive it with paper balances.
    """
    from btc_edge.kings_picks.account_guards import filter_accounts_for_asset

    out: dict[str, Any] = {}
    for cfg in filter_accounts_for_asset(store, asset):
        key = str(cfg.account_key).strip().upper()
        personality = store.get_shark_personality(key)
        out[key] = risk_controller.evaluate_decision(
            venue=venue, side=side, win_prob=win_prob, entry_price=entry_price,
            live_balance=live_balance, is_maker=is_maker, personality=personality,
        )
    return out

