"""Kraken copy-trade fanout — auto-wager paid users' wallets on the admin's
manual Kraken picks, at each user's configured % with a Barbossa receipt.

When the admin places a MANUAL Kalshi order (detected by :class:`SquidListener`),
every paid tenant whose 🐙 Kraken Copy Bot is ON gets an auto-wager sized at their
``kraken_alloc_pct`` of their bankroll, plus a personal Barbossa DM receipt.

All dependencies (``store`` / ``submit`` / ``send_dm`` / ``get_balance``) are
injectable so the fanout is unit-testable without a network or a tenant vault.
"""

from __future__ import annotations

import asyncio
import logging
import math
import os
from typing import Any, Callable

logger = logging.getLogger(__name__)

#: Order statuses that count as a successful submission (eligible for a receipt).
_SUCCESS_STATUSES = ("placed", "resting_new", "executed", "filled", "live")

#: Default bounded concurrency for the wallet fan-out (env ``KRAKEN_FANOUT_CONCURRENCY``).
DEFAULT_FANOUT_CONCURRENCY = 6


def _tenant_id(account_key: Any) -> str:
    """Stable id used in the idempotency key (numeric tenant id, else the key)."""
    key = str(account_key or "").strip().upper()
    if key.startswith("USER_"):
        return key.split("_", 1)[1]
    return key


def format_barbossa_receipt(
    *,
    ticker: str,
    side: str,
    count: int,
    price_cents: int,
    wager_usd: float,
    alloc_pct: float,
    status: str,
    account: str = "",
    username: str = "",
    balance_usd: float | None = None,
    order_id: str | None = None,
    reason: str = "",
    dm_status: str = "",
) -> str:
    """Barbossa's personal auto-wager receipt for ONE wallet.

    Always generated — even on a skip/error — and always carries the wallet
    profile, the bankroll/wager math, the exact outcome + reason, and the DM send
    status so the operator can verify every fire in real time.
    """
    side_label = "GO UP" if str(side or "yes").strip().lower() in ("yes", "up") else "GO DOWN"
    status_upper = str(status or "skipped").strip().upper()
    try:
        alloc_label = f"{float(alloc_pct) * 100:.0f}%"
    except (TypeError, ValueError):
        alloc_label = "—"
    profile = str(account or "—").strip().upper()
    uname = str(username or "").strip().lstrip("@")
    if uname:
        profile = f"{profile} (@{uname})"
    bankroll = f"${float(balance_usd):,.2f}" if balance_usd is not None else "—"
    count_label = str(int(count)) if int(count or 0) > 0 else "0"
    try:
        wager_label = f"${float(wager_usd or 0):,.2f}"
    except (TypeError, ValueError):
        wager_label = "$0.00"
    lines = [
        "🏴‍☠️ BARBOSSA — AUTO WAGER RECEIPT",
        f"👤 Wallet: {profile}",
        f"🎯 KRAKEN PICK: {side_label} · {ticker}",
        f"💰 Bankroll: {bankroll} · Wager: {wager_label} "
        f"({count_label} cts @ {price_cents}¢) — {alloc_label}",
    ]
    if order_id:
        lines.append(f"🆔 Order: {order_id}")
    if status_upper in ("PLACED", "RESTING_NEW", "EXECUTED", "FILLED", "LIVE"):
        lines.append(f"✅ Outcome: {status_upper}")
    elif status_upper in ("ERROR", "FAILED"):
        suffix = f" — {reason}" if reason else ""
        lines.append(f"❌ Outcome: {status_upper}{suffix}")
    else:
        suffix = f" — {reason}" if reason else ""
        lines.append(f"⚠️ Outcome: {status_upper}{suffix}")
    if dm_status:
        lines.append(f"📬 DM: {dm_status}")
    return "\n".join(lines)


#: Static wallets (besides ADMIN) that may be Kraken copy-bot TARGETS. ADMIN is the
#: SOURCE of the manual pick, so it is never a copy target (copying to itself).
_COPYBOT_TARGET_KEYS = ("SHIPMATE", "KAIDONNO")


def enabled_tenant_accounts(store: Any) -> list[Any]:
    """Return wallet configs with Kraken copy-bot ON (tenants + static wallets).

    Includes ``USER_<id>`` full-tier tenants AND the static ``SHIPMATE`` /
    ``KAIDONNO`` wallets (never ``ADMIN``, which is the pick source). Every target
    must also be entitled to the Kraken lane in the unified tenant tree (active,
    auto-trade tier, wallet auth verified); anything else fails CLOSED.
    """
    try:
        from btc_edge.accounts.tenant_tree import LANE_KRAKEN, may_open_new_entry
    except Exception as exc:  # noqa: BLE001 - fail closed
        logger.error("kraken fanout: tenant tree unavailable (%s); no copy targets", exc)
        return []
    out: list[Any] = []
    for cfg in store.list_all():
        key = str(getattr(cfg, "account_key", "") or "").strip().upper()
        if not getattr(cfg, "kraken_enabled", False):
            continue
        if not (key.startswith("USER_") or key in _COPYBOT_TARGET_KEYS):
            continue
        ok, reason = may_open_new_entry(key, LANE_KRAKEN)
        if not ok:
            logger.info("kraken fanout: %s blocked by tenant tree: %s", key, reason)
            continue
        out.append(cfg)
    return out


def _empty_summary() -> dict[str, Any]:
    return {"attempted": 0, "succeeded": 0, "skipped": 0, "failed": 0, "results": []}


async def fanout_kraken_play(
    play: dict[str, Any],
    *,
    store: Any = None,
    submit: Callable[..., Any] | None = None,
    send_dm: Callable[..., Any] | None = None,
    get_balance: Callable[..., Any] | None = None,
    notify_admin: Callable[..., Any] | None = None,
    concurrency: int | None = None,
) -> dict[str, Any]:
    """Fan out ONE Kraken play to every enabled wallet. Never raises per-wallet.

    ``play`` carries ``ticker``, ``side``, ``price_cents`` and (optionally) the
    admin fill ``fill_id``/``order_id`` used to derive a per-wallet idempotency
    key. Each enabled wallet is sized at ``kraken_alloc_pct`` of its bankroll and
    submitted through ``submit``.

    A personalized Barbossa receipt is generated for **every** wallet — filled,
    skipped, or errored — with the wallet profile, bankroll/wager math, exact
    outcome + reason, and DM send status. The receipt is sent to the wallet via
    ``send_dm`` and mirrored to the operator via ``notify_admin`` (so the admin
    sees every fire in real time). Each wallet is isolated in its own try/except
    so one user's error/429/missing keys/blocked DM never affects the rest.

    Returns a structured summary: ``{attempted, succeeded, skipped, failed, results}``
    where each ``results`` entry also carries ``receipt`` and ``dm_status``.
    """
    if store is None:
        from btc_edge.kings_picks.wallet_store import get_wallet_config_store

        store = get_wallet_config_store()

    ticker = str(play.get("ticker") or play.get("market") or "").strip()
    side = str(play.get("side") or "yes").strip().lower()
    raw_price = play.get("price_cents", play.get("entry_cents"))
    fill_id = str(
        play.get("fill_id") or play.get("trade_id") or play.get("order_id") or ""
    )

    # Validate price up-front: an invalid/zero price makes every wager impossible.
    try:
        price_cents = int(raw_price)
    except (TypeError, ValueError):
        price_cents = 0
    if price_cents <= 0:
        logger.warning("kraken fanout: invalid price_cents=%r, skipping all", raw_price)
        return _empty_summary()
    price = price_cents / 100.0

    # PHASE 1 — ORDERS. Every wallet's balance read + submit runs concurrently,
    # bounded by a semaphore (no sequential queue, no 429 storm). Notifications
    # are NOT sent here, so a slow DM can never delay another wallet's fill.
    sem = asyncio.Semaphore(_fanout_concurrency(concurrency))
    configs = enabled_tenant_accounts(store)

    async def _place(cfg: Any) -> dict[str, Any]:
        async with sem:
            return await _place_one(
                cfg, ticker=ticker, side=side, price=price, fill_id=fill_id,
                submit=submit, get_balance=get_balance,
            )

    placed = await asyncio.gather(*(_place(cfg) for cfg in configs), return_exceptions=True)

    summary = _empty_summary()
    rows: list[dict[str, Any]] = []
    for cfg, outcome in zip(configs, placed):
        if isinstance(outcome, BaseException):
            # _place_one never raises; this is a last-resort isolation net.
            outcome = _wallet_row(cfg, status="error", reason=str(outcome)[:160])
        rows.append(outcome)
        summary["attempted"] += 1
        if outcome["status"] in _SUCCESS_STATUSES:
            summary["succeeded"] += 1
        elif outcome["status"] == "error":
            summary["failed"] += 1
        else:
            summary["skipped"] += 1

    # PHASE 2 — RECEIPTS. Only after every order is out: personalized DM + admin
    # mirror per wallet (concurrent, bounded, isolated).
    async def _notify(row: dict[str, Any]) -> dict[str, Any]:
        async with sem:
            return await _notify_one(
                row, ticker=ticker, side=side, price_cents=price_cents,
                send_dm=send_dm, notify_admin=notify_admin,
            )

    notified = await asyncio.gather(*(_notify(r) for r in rows), return_exceptions=True)
    for row, done in zip(rows, notified):
        if isinstance(done, BaseException):
            row.setdefault("receipt", "")
            row["dm_status"] = f"failed:{str(done)[:80]}"
        summary["results"].append(_public_result(row))
    return summary


def _fanout_concurrency(override: int | None = None) -> int:
    """Max wallets in flight at once (``KRAKEN_FANOUT_CONCURRENCY``, default 6, 1..16)."""
    raw: Any = override if override is not None else os.getenv(
        "KRAKEN_FANOUT_CONCURRENCY", DEFAULT_FANOUT_CONCURRENCY
    )
    try:
        value = int(raw)
    except (TypeError, ValueError):
        value = DEFAULT_FANOUT_CONCURRENCY
    return max(1, min(16, value))


def _wallet_row(cfg: Any, **fields: Any) -> dict[str, Any]:
    try:
        alloc_pct = float(getattr(cfg, "kraken_alloc_pct", 0.0) or 0.0)
    except (TypeError, ValueError):
        alloc_pct = 0.0
    row: dict[str, Any] = {
        "account": getattr(cfg, "account_key", ""),
        "user_id": getattr(cfg, "telegram_user_id", None),
        "username": getattr(cfg, "telegram_username", None),
        "alloc_pct": alloc_pct,
        "wager_usd": 0.0,
        "count": 0,
        "status": "skipped",
        "reason": "",
        "balance_usd": None,
        "order_id": None,
    }
    row.update(fields)
    return row


def contracts_for_allocation(wager_usd: float, price: float) -> int:
    """Whole contracts the allocation can afford — floored, NEVER forced to 1.

    Fail-closed: a wallet whose allocation is below one contract gets ``0`` and is
    skipped, instead of being over-staked above its configured ``kraken_alloc_pct``.
    """
    if price <= 0.0 or wager_usd <= 0.0:
        return 0
    # Round the ratio first so float noise (2.70 / 0.90 = 2.9999...) can't drop a
    # contract the allocation genuinely affords.
    return int(math.floor(round(wager_usd / price, 9)))


async def _place_one(
    cfg: Any, *, ticker: str, side: str, price: float, fill_id: str,
    submit: Callable[..., Any] | None, get_balance: Callable[..., Any] | None,
) -> dict[str, Any]:
    """Size + submit ONE wallet. Never raises (per-wallet fault isolation)."""
    row = _wallet_row(cfg)
    account = row["account"]
    alloc_pct = row["alloc_pct"]

    balance_error = ""
    if get_balance is not None:
        try:
            row["balance_usd"] = await get_balance(account)
        except Exception as exc:  # noqa: BLE001 - fault isolation per wallet
            balance_error = str(exc)[:160]
            logger.warning("kraken fanout: balance failed for %s: %s", account, exc)
    balance_usd = row["balance_usd"]

    if alloc_pct <= 0:
        row.update(status="skipped", reason="alloc_zero")
        return row
    if balance_usd is None or balance_usd <= 0:
        row.update(status="skipped", reason=balance_error or "no_balance")
        return row
    if balance_usd < price:
        row.update(status="skipped",
                   reason=f"insufficient_balance ({balance_usd:.2f} < {price:.2f})")
        return row

    wager_usd = round(balance_usd * alloc_pct, 2)
    count = contracts_for_allocation(wager_usd, price)
    row["wager_usd"] = wager_usd
    if count < 1:
        reason = (
            f"SKIP:below_min_contract_allocation "
            f"(alloc ${wager_usd:.2f} < 1 contract @ ${price:.2f})"
        )
        logger.info("kraken fanout: %s %s", account, reason)
        row.update(status="skipped", reason=reason, count=0)
        return row
    row["count"] = count

    # Idempotency key: admin fill id + wallet id, so retries never double-order.
    wallet_uid = _tenant_id(account)
    signal_id = (
        f"kraken-{fill_id}-{wallet_uid}" if fill_id else f"kraken-{account}-{ticker}-{side}"
    )
    outcome: dict[str, Any] = {"status": "skipped", "reason": "no_submit"}
    if submit is not None:
        try:
            outcome = await submit(account, ticker, side, count, price, signal_id=signal_id)
        except Exception as exc:  # noqa: BLE001 - fault isolation per wallet
            outcome = {"status": "error", "reason": str(exc)[:160]}
        if not isinstance(outcome, dict):
            outcome = {"status": "submitted", "reason": str(outcome)[:160]}
    row["status"] = str(outcome.get("status") or "skipped").lower()
    row["order_id"] = outcome.get("order_id")
    row["reason"] = outcome.get("reason", "")
    return row


async def _notify_one(
    row: dict[str, Any], *, ticker: str, side: str, price_cents: int,
    send_dm: Callable[..., Any] | None, notify_admin: Callable[..., Any] | None,
) -> dict[str, Any]:
    """Build + send ONE wallet's Barbossa receipt and admin mirror. Never raises."""
    account = row["account"]
    receipt = format_barbossa_receipt(
        ticker=ticker,
        side=side,
        count=row["count"],
        price_cents=price_cents,
        wager_usd=row["wager_usd"],
        alloc_pct=row["alloc_pct"],
        status=row["status"],
        account=account,
        username=row["username"],
        balance_usd=row["balance_usd"],
        order_id=row["order_id"],
        reason=row["reason"],
    )
    row["receipt"] = receipt

    # Send to the wallet even on a skip/error (a DM failure never rolls back).
    dm_status = "not_sent" if send_dm is None else "no_user_id"
    if send_dm is not None and row["user_id"]:
        try:
            await send_dm(row["user_id"], receipt)
            dm_status = "sent"
        except Exception as exc:  # noqa: BLE001 - a DM failure must not block the fanout
            dm_status = f"failed:{str(exc)[:80]}"
            logger.warning("kraken fanout: dm failed for %s: %s", account, exc)
    row["dm_status"] = dm_status

    # Mirror the personalized receipt to the operator for real-time verification.
    if notify_admin is not None:
        try:
            await notify_admin(f"🐙 KRAKEN FANOUT [{account}]\n{receipt}\n📬 DM: {dm_status}")
        except Exception as exc:  # noqa: BLE001 - admin mirror must not block the fanout
            logger.warning("kraken fanout: admin mirror failed for %s: %s", account, exc)
    return row


def _public_result(row: dict[str, Any]) -> dict[str, Any]:
    return {
        "account": row["account"],
        "wager_usd": row["wager_usd"],
        "count": row["count"],
        "status": row["status"],
        "reason": row["reason"],
        "balance_usd": row["balance_usd"],
        "order_id": row["order_id"],
        "dm_status": row.get("dm_status", "not_sent"),
        "receipt": row.get("receipt", ""),
    }


__all__ = [
    "DEFAULT_FANOUT_CONCURRENCY",
    "contracts_for_allocation",
    "enabled_tenant_accounts",
    "fanout_kraken_play",
    "format_barbossa_receipt",
]
