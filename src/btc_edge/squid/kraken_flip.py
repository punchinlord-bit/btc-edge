"""Kraken sell & flip — EXIT_ONLY and SELL_AND_FLIP intents across the
multi-tenant copy-execution pipeline.

Standardizes three order intents:

* ``INTENT_OPEN``          — open a new position (existing buy path).
* ``INTENT_EXIT_ONLY``     — flat-close the held side (no opposite leg).
* ``INTENT_SELL_AND_FLIP`` — close the held side, then open the opposite side.

The flip is TWO-STEP and VERIFIED, never a blind single leg:

* Step A (flatten) — cancel resting orders, then submit the closing leg with
  ``reduce_only=True`` sized to the tenant's ACTUAL held contracts.
* Step B (open opposite) — only after Step A confirms the fill / collateral
  release, sized by the tenant's copy-ratio / risk tier.

All dependencies are injectable so planning + fanout are unit-testable without a
network or a tenant vault.
"""

from __future__ import annotations

import logging
from typing import Any, Callable

logger = logging.getLogger(__name__)

#: Standardized order intents.
INTENT_OPEN = "open"
INTENT_EXIT_ONLY = "exit_only"
INTENT_SELL_AND_FLIP = "sell_and_flip"

#: Safe minimum seconds before market settlement to allow a NEW flip entry.
FLIP_SAFE_WINDOW_SEC = 90.0

#: Default flip-leg copy ratio (overridden per-tenant by ``kraken_alloc_pct``).
DEFAULT_FLIP_ALLOC_PCT = 0.10


def opposite_side(side: Any) -> str:
    """The opposite binary side of ``side`` (yes <-> no / up <-> down)."""
    return "no" if str(side or "yes").strip().lower() in ("yes", "up") else "yes"


def flip_group_id(signal_id: Any) -> str:
    """A stable group id linking a closed leg to its flipped opposite leg."""
    return f"flip-{signal_id}"


def plan_exit_only(play: dict[str, Any], held_contracts: int) -> dict[str, Any]:
    """Step A only — flatten the held position. No opposite leg."""
    side = str(play.get("side") or "yes")
    if held_contracts <= 0:
        return {"intent": INTENT_EXIT_ONLY, "action": "skip_flat", "count": 0, "side": side}
    return {
        "intent": INTENT_EXIT_ONLY,
        "action": "sell",
        "side": side,
        "count": int(held_contracts),
        "reduce_only": True,
    }


def plan_sell_and_flip(
    play: dict[str, Any],
    held_contracts: int,
    *,
    seconds_to_settlement: float | None,
    alloc_pct: float,
    balance_usd: float,
    price: float,
) -> dict[str, Any]:
    """Return the two-step flip plan (exit + opposite open), with guards.

    * ``held_contracts == 0`` -> skip Step A (already flat), still evaluate Step B.
    * near-expiry cutoff -> close in Step A but BLOCK the new opposite entry.
    * ``alloc_pct <= 0`` / no balance -> close in Step A, skip Step B (no capital).
    """
    side = str(play.get("side") or "yes")
    steps: list[dict[str, Any]] = []

    if held_contracts > 0:
        steps.append({
            "leg": "exit", "side": side, "action": "sell",
            "count": int(held_contracts), "reduce_only": True,
        })
    else:
        steps.append({"leg": "exit", "action": "skip_flat", "count": 0})

    if seconds_to_settlement is not None and seconds_to_settlement < FLIP_SAFE_WINDOW_SEC:
        steps.append({"leg": "flip_open", "action": "skip_expiry", "reason": "near_settlement"})
        return {"intent": INTENT_SELL_AND_FLIP, "steps": steps}

    if alloc_pct <= 0 or not balance_usd or balance_usd <= 0 or price <= 0:
        steps.append({"leg": "flip_open", "action": "skip_no_capital", "reason": "no_balance_or_alloc"})
        return {"intent": INTENT_SELL_AND_FLIP, "steps": steps}

    wager = balance_usd * alloc_pct
    flip_count = max(1, int(wager / price))
    steps.append({
        "leg": "flip_open", "side": opposite_side(side), "action": "buy",
        "count": flip_count, "price": float(price),
    })
    return {"intent": INTENT_SELL_AND_FLIP, "steps": steps}


def _retry_safe(remaining: int, retries: int, max_retries: int) -> bool:
    return remaining > 0 and retries < max_retries


async def fanout_sell_and_flip(
    play: dict[str, Any],
    *,
    store: Any,
    exit_fn: Callable[..., Any],
    open_fn: Callable[..., Any],
    get_position: Callable[..., Any],
    get_balance: Callable[..., Any] | None = None,
    seconds_to_settlement: Callable[[], float | None] | None = None,
    max_exit_retries: int = 2,
    claim: Callable[[str], bool] | None = None,
    release: Callable[[str], bool] | None = None,
) -> dict[str, Any]:
    """Fan a SELL_AND_FLIP out to every enabled tenant with two-step verification.

    Each tenant is isolated; one tenant's error/429/partial-fill never blocks the
    rest. Idempotency is enforced on TWO levels:

    * flip level — ``claim("flip:<tenant_id>:<flip_group_id>")`` (atomic) so a
      duplicate listener event / retry never re-runs the whole flip for a tenant.
    * leg level   — ``claim("<account>|<ticker>|<signal_id>|<leg>")`` so a partial
      reconnect never double-sells or double-buys a single leg.

    A claim is RELEASED (``release(key)``) when a leg/flip FAILS or is unconfirmed
    (network error / ``filled == 0`` / rejected), so a re-delivered signal can be
    retried — while a *completed* flip leg / accepted order stays claimed and is
    never double-executed.

    Step A (flatten) MUST fully verify before Step B (opposite open) runs: if the
    closing leg leaves ``remaining > 0`` after ``max_exit_retries``, Step B is
    ABORTED for that tenant (``status="aborted"`` / ``reason="unverified_exit"``) —
    we never open a simultaneous opposite-side position on an unverified exit.
    """
    results: dict[str, Any] = {"intent": INTENT_SELL_AND_FLIP, "results": []}
    ticker = play.get("ticker")
    side = play.get("side")
    flip_gid = str(play.get("flip_group_id") or play.get("signal_id") or "")
    try:
        price = float(play.get("price_cents", 0) or 0) / 100.0
    except (TypeError, ValueError):
        price = 0.0

    for cfg in store.list_all():
        account = getattr(cfg, "account_key", "")
        key = str(account or "").strip().upper()
        if not key.startswith("USER_"):
            continue
        if not getattr(cfg, "kraken_enabled", False):
            continue
        tenant_uid = key.split("_", 1)[1]
        alloc_pct = float(getattr(cfg, "kraken_alloc_pct", DEFAULT_FLIP_ALLOC_PCT) or 0.0)

        # Flip-level idempotency: (tenant_id, flip_group_id).
        flip_key = f"flip:{tenant_uid}:{flip_gid}" if flip_gid else ""
        flip_claimed = False
        if flip_key and claim is not None:
            if not claim(flip_key):
                results["results"].append({"account": account, "status": "duplicate"})
                continue
            flip_claimed = True

        # Balance (injected live reader wins over a config snapshot).
        balance_usd = float(getattr(cfg, "balance_usd", 0.0) or 0.0)
        if get_balance is not None:
            try:
                live = await get_balance(account)
                if live is not None:
                    balance_usd = float(live)
            except Exception as exc:  # noqa: BLE001 - fault isolation per tenant
                logger.warning("kraken flip: balance failed for %s: %s", account, exc)
                balance_usd = 0.0

        try:
            held = await get_position(account, ticker, side)
        except Exception as exc:  # noqa: BLE001
            logger.warning("kraken flip: position query failed for %s: %s", account, exc)
            results["results"].append({"account": account, "status": "error", "reason": str(exc)[:120]})
            continue

        tts = seconds_to_settlement() if seconds_to_settlement is not None else None
        plan = plan_sell_and_flip(
            play, held,
            seconds_to_settlement=tts, alloc_pct=alloc_pct,
            balance_usd=balance_usd, price=price,
        )

        outcome: dict[str, Any] = {"account": account, "steps": []}
        exit_ok = True  # Step A verification gate for Step B.
        flip_succeeded = False  # did at least one leg complete (claim stays sticky)?
        for step in plan["steps"]:
            leg = step["leg"]
            if step.get("action") in ("skip_flat", "skip_expiry", "skip_no_capital"):
                outcome["steps"].append({**step, "status": "skipped"})
                continue
            leg_key = f"{account}|{ticker}|{play.get('fill_id', '')}|{leg}"
            if claim is not None and not claim(leg_key):
                outcome["steps"].append({**step, "status": "duplicate"})
                continue

            if leg == "exit":
                remaining = int(step["count"])
                retries = 0
                filled_total = 0
                while _retry_safe(remaining, retries, max_exit_retries):
                    try:
                        resp = await exit_fn(account, ticker, side, remaining, price)
                    except Exception as exc:  # noqa: BLE001
                        logger.warning("kraken flip: exit failed for %s: %s", account, exc)
                        outcome["steps"].append({**step, "status": "error", "reason": str(exc)[:120]})
                        exit_ok = False
                        break
                    filled = int((resp or {}).get("filled_count", 0) or 0)
                    filled_total += filled
                    remaining -= filled
                    retries += 1
                    if filled <= 0:
                        break
                exit_ok = remaining <= 0
                outcome["steps"].append({
                    **step, "status": "done" if exit_ok else "partial",
                    "filled": filled_total, "remaining": max(0, remaining),
                })
                if exit_ok:
                    flip_succeeded = True
                elif release is not None:
                    # Unverified/partial exit: release the leg claim so a
                    # re-delivered signal can retry the flatten.
                    release(leg_key)
            elif leg == "flip_open":
                # VERIFIED two-step: never open the opposite side while the closing
                # leg still has unverified remaining contracts on the closing side.
                if not exit_ok:
                    logger.warning(
                        "kraken flip: aborting Step B for %s (unverified exit, %s)",
                        account, ticker,
                    )
                    outcome["steps"].append({**step, "status": "aborted", "reason": "unverified_exit"})
                    if release is not None:
                        release(leg_key)
                    continue
                try:
                    resp = await open_fn(account, ticker, step["side"], step["count"], step["price"])
                except Exception as exc:  # noqa: BLE001
                    logger.warning("kraken flip: open failed for %s: %s", account, exc)
                    outcome["steps"].append({**step, "status": "error", "reason": str(exc)[:120]})
                    if release is not None:
                        release(leg_key)
                    continue
                status = str((resp or {}).get("status", "")).lower() if isinstance(resp, dict) else ""
                if status in ("error", "skipped", "failed", "aborted"):
                    # Rejected / skipped open: release the claim so a retry can file.
                    if release is not None:
                        release(leg_key)
                else:
                    flip_succeeded = True
                outcome["steps"].append({**step, "status": "done", "resp": resp})

        # Release the flip-level claim if nothing actually completed, so a failed
        # flip can be retried by a re-delivered signal (completed flips stay claimed).
        if flip_claimed and not flip_succeeded and release is not None:
            release(flip_key)

        results["results"].append(outcome)

    return results


__all__ = [
    "DEFAULT_FLIP_ALLOC_PCT",
    "FLIP_SAFE_WINDOW_SEC",
    "INTENT_EXIT_ONLY",
    "INTENT_OPEN",
    "INTENT_SELL_AND_FLIP",
    "fanout_sell_and_flip",
    "flip_group_id",
    "opposite_side",
    "plan_exit_only",
    "plan_sell_and_flip",
]

