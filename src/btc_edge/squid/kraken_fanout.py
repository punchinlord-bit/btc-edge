"""Kraken copy-trade fanout — auto-wager paid users' wallets on the admin's
manual Kraken picks, at each user's configured % with a Barbossa receipt.

When the admin places a MANUAL Kalshi order (detected by :class:`SquidListener`),
every paid tenant whose 🐙 Kraken Copy Bot is ON gets an auto-wager sized at their
``kraken_alloc_pct`` of their bankroll, plus a personal Barbossa DM receipt.

All dependencies (``store`` / ``submit`` / ``send_dm`` / ``get_balance``) are
injectable so the fanout is unit-testable without a network or a tenant vault.
"""

from __future__ import annotations

import logging
from typing import Any, Callable

logger = logging.getLogger(__name__)

#: Order statuses that count as a successful submission (eligible for a receipt).
_SUCCESS_STATUSES = ("placed", "resting_new", "executed", "filled", "live")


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
_COPYBOT_TARGET_KEYS = ("PARTNER", "SHIPMATE", "KAIDONNO")


def enabled_tenant_accounts(store: Any) -> list[Any]:
    """Return wallet configs with Kraken copy-bot ON (tenants + static wallets).

    Includes ``USER_<id>`` full-tier tenants AND the static ``PARTNER`` /
    ``SHIPMATE`` / ``KAIDONNO`` wallets (never ``ADMIN``, which is the pick source).
    """
    out: list[Any] = []
    for cfg in store.list_all():
        key = str(getattr(cfg, "account_key", "") or "").strip().upper()
        if not getattr(cfg, "kraken_enabled", False):
            continue
        if key.startswith("USER_") or key in _COPYBOT_TARGET_KEYS:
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

    summary = _empty_summary()

    for cfg in enabled_tenant_accounts(store):
        account = getattr(cfg, "account_key", "")
        user_id = getattr(cfg, "telegram_user_id", None)
        username = getattr(cfg, "telegram_username", None)
        try:
            alloc_pct = float(getattr(cfg, "kraken_alloc_pct", 0.0) or 0.0)
        except (TypeError, ValueError):
            alloc_pct = 0.0

        summary["attempted"] += 1

        # Resolve bankroll (isolated per wallet).
        balance_usd: float | None = None
        balance_error = ""
        if get_balance is not None:
            try:
                balance_usd = await get_balance(account)
            except Exception as exc:  # noqa: BLE001 - fault isolation per wallet
                balance_error = str(exc)[:160]
                logger.warning("kraken fanout: balance failed for %s: %s", account, exc)

        # Compute the outcome for EVERY wallet (never skip the receipt).
        wager_usd = 0.0
        count = 0
        order_id: str | None = None
        if alloc_pct <= 0:
            status = "skipped"
            reason = "alloc_zero"
        elif balance_usd is None or balance_usd <= 0:
            status = "skipped"
            reason = balance_error or "no_balance"
        elif balance_usd < price:
            status = "skipped"
            reason = f"insufficient_balance ({balance_usd:.2f} < {price:.2f})"
        else:
            wager_usd = round(balance_usd * alloc_pct, 2)
            count = max(1, int(wager_usd / price))

            # Idempotency key: admin fill id + wallet id, so retries never double-order.
            wallet_uid = _tenant_id(account)
            signal_id = (
                f"kraken-{fill_id}-{wallet_uid}"
                if fill_id
                else f"kraken-{account}-{ticker}-{side}"
            )

            outcome: dict[str, Any] = {"status": "skipped", "reason": "no_submit"}
            if submit is not None:
                try:
                    outcome = await submit(
                        account, ticker, side, count, price, signal_id=signal_id
                    )
                except Exception as exc:  # noqa: BLE001 - fault isolation per wallet
                    outcome = {"status": "error", "reason": str(exc)[:160]}
                if not isinstance(outcome, dict):
                    outcome = {"status": "submitted", "reason": str(outcome)[:160]}
            status = str(outcome.get("status") or "skipped").lower()
            order_id = outcome.get("order_id")
            reason = outcome.get("reason", "")

        # Tally.
        if status in _SUCCESS_STATUSES:
            summary["succeeded"] += 1
        elif status == "error":
            summary["failed"] += 1
        else:
            summary["skipped"] += 1

        # ALWAYS generate a personalized receipt (filled / skipped / errored).
        receipt = format_barbossa_receipt(
            ticker=ticker,
            side=side,
            count=count,
            price_cents=price_cents,
            wager_usd=wager_usd,
            alloc_pct=alloc_pct,
            status=status,
            account=account,
            username=username,
            balance_usd=balance_usd,
            order_id=order_id,
            reason=reason,
        )

        # Send to the wallet even on a skip/error (a DM failure never rolls back).
        dm_status = "not_sent" if send_dm is None else "no_user_id"
        if send_dm is not None and user_id:
            try:
                await send_dm(user_id, receipt)
                dm_status = "sent"
            except Exception as exc:  # noqa: BLE001 - a DM failure must not block the fanout
                dm_status = f"failed:{str(exc)[:80]}"
                logger.warning("kraken fanout: dm failed for %s: %s", account, exc)

        # Mirror the personalized receipt to the operator for real-time verification.
        if notify_admin is not None:
            try:
                await notify_admin(
                    f"🐙 KRAKEN FANOUT [{account}]\n{receipt}\n📬 DM: {dm_status}"
                )
            except Exception as exc:  # noqa: BLE001 - admin mirror must not block the fanout
                logger.warning("kraken fanout: admin mirror failed for %s: %s", account, exc)

        summary["results"].append(
            {
                "account": account,
                "wager_usd": wager_usd,
                "count": count,
                "status": status,
                "reason": reason,
                "balance_usd": balance_usd,
                "order_id": order_id,
                "dm_status": dm_status,
                "receipt": receipt,
            }
        )

    return summary


__all__ = [
    "enabled_tenant_accounts",
    "fanout_kraken_play",
    "format_barbossa_receipt",
]
