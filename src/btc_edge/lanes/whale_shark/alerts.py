"""Whale Shark outbound message formatters — ALL badge-wrapped.

Every public formatter here funnels through :func:`btc_edge.lanes.whale_shark.
labels.wrap`, so a trade alert, promo/ad, digest, or API status line can NEVER be
emitted without the ``[UNDER DEVELOPMENT — EXPERIMENTAL MODEL]`` (and, in paper
mode, ``[PAPER MODE]``) disclaimer. These formatters are isolated — they do not
call the live bots' card builders in ``kings_picks`` or ``grader_scorecard``.
"""

from __future__ import annotations

from typing import Any

from btc_edge.kings_picks.conviction import conviction_badge_line, parse_conviction
from btc_edge.lanes.whale_shark.config import WhaleSharkConfig
from btc_edge.lanes.whale_shark.labels import badge, wrap

#: Dedicated Whale Shark digest/alert channel — isolated from the Shark Bot /
#: Whale Bot supergroup and from any tenant's personal DM.
WHALE_SHARK_DIGEST_CHAT_ID = "-5462613076"


def trade_alert(config: WhaleSharkConfig, *, ticker: str, side: str, result: dict[str, Any]) -> str:
    """A single-trade alert (paper or live), always badge-wrapped."""
    mode = "PAPER" if result.get("is_paper", True) else "LIVE"
    body = (
        f"🦈 Whale Shark {mode} trade\n"
        f"🎯 {ticker} {str(side).upper()}\n"
        f"📊 {result.get('filled_contracts', 0)}x @ "
        f"{result.get('fill_price_cents', '?')}¢ (fee {result.get('fee_cents', 0)}¢)\n"
        f"Status: {result.get('status', 'unknown')}"
    )
    tier = parse_conviction(result.get("conviction"))
    if tier is not None:
        # Shared pirate-talk badge (single source of truth in kings_picks.conviction).
        body += f"\n{conviction_badge_line(tier)}\nConviction: {tier}"
        mult = result.get("conviction_multiplier")
        if mult is not None:
            body += f" · size ×{float(mult):.2f}"
    return wrap(body, config.lane_status, config.paper_mode)


def promo_ad(config: WhaleSharkConfig, *, headline: str) -> str:
    """A promo/ad message — badge-wrapped so no ad can omit the disclaimer."""
    return wrap(f"📣 {headline}", config.lane_status, config.paper_mode)


def digest(config: WhaleSharkConfig, *, paper_stats: dict[str, Any]) -> str:
    """A periodic digest of PAPER performance (explicitly labelled paper)."""
    body = (
        "🦈 Whale Shark digest (PAPER results only)\n"
        f"Trades: {paper_stats.get('n', 0)} | "
        f"W/L: {paper_stats.get('wins', 0)}/{paper_stats.get('losses', 0)} | "
        f"Paper PnL: {paper_stats.get('pnl_cents', 0)}¢"
    )
    return wrap(body, config.lane_status, config.paper_mode)
def telemetry_digest(config: WhaleSharkConfig, *, telemetry: dict[str, Any]) -> str:
    """A loop-health digest (ticks, stale blocks, size skips, fills)."""
    body = (
        "🦈 Whale Shark live-loop telemetry (PAPER)\n"
        f"Ticks: {telemetry.get('ticks', 0)} | "
        f"Stale-feed blocks: {telemetry.get('stale_feed_blocks', 0)}\n"
        f"Abstains: {telemetry.get('abstains', 0)} | "
        f"Size skips: {telemetry.get('size_skips', 0)} | "
        f"Guard blocks: {telemetry.get('guard_blocks', 0)}\n"
        f"Paper fills: {telemetry.get('paper_fills', 0)} | "
        f"Live fills: {telemetry.get('live_fills', 0)}"
    )
    return wrap(body, config.lane_status, config.paper_mode)


def status_reply(config: WhaleSharkConfig) -> str:
    """The ``/whale_shark_status`` command reply."""
    body = (
        "🦈 <b>Whale Shark Status</b>\n"
        f"Lane status: {config.lane_status.value}\n"
        f"Paper mode: {config.paper_mode}\n"
        f"Live execution allowed: {config.live_execution_allowed}\n"
        f"Max wallet risk: {config.max_wallet_risk_pct:.1f}%\n"
        f"Max spot staleness: {config.max_spot_staleness_ms}ms\n"
        f"Conviction sizing: {'ON' if config.conviction_enabled else 'OFF'}"
        f" (skip Bronze: {config.conviction_skip_bronze})"
    )
    return wrap(body, config.lane_status, config.paper_mode)


def paper_pnl_reply(config: WhaleSharkConfig, *, paper_stats: dict[str, Any]) -> str:
    """The ``/whale_shark_pnl`` reply — ``is_paper=True`` stats ONLY."""
    body = (
        "🦈 <b>Whale Shark Paper PnL</b> (is_paper=True only)\n"
        f"Trades: {paper_stats.get('n', 0)}\n"
        f"Wins: {paper_stats.get('wins', 0)} | Losses: {paper_stats.get('losses', 0)}\n"
        f"Net PnL: {paper_stats.get('pnl_cents', 0)}¢"
    )
    return wrap(body, config.lane_status, config.paper_mode)


def user_settings_reply(
    config: WhaleSharkConfig, *, user_settings: dict[str, Any]
) -> str:
    """The ``/whale_shark_me`` per-user settings inspection reply."""
    risk = user_settings.get(
        "clamped_wallet_risk_pct", user_settings.get("wallet_risk_pct", 2.0)
    )
    body = (
        "🦈 <b>Your Whale Shark Settings</b>\n"
        f"Enabled: {user_settings.get('enabled', False)}\n"
        f"Paper mode (yours): {user_settings.get('paper_mode', True)}\n"
        f"Paper mode (effective): {user_settings.get('effective_paper_mode', True)}\n"
        f"Wallet risk %: {risk:.1f}%"
    )
    return wrap(body, config.lane_status, config.paper_mode)




def menu_card(config: WhaleSharkConfig, *, user_settings: dict[str, Any]) -> str:
    """The personal-bot menu card for the Whale Shark opt-in option."""
    status_word = "ON" if user_settings.get("enabled") else "OFF"
    risk = user_settings.get("clamped_wallet_risk_pct", 2.0)
    body = (
        "🦈 <b>Whale Shark</b> — a separate, isolated experimental model\n"
        f"Your status: <b>{status_word}</b>\n"
        f"Wallet risk %: {risk:.1f}% (max 5.0%)\n"
        "Use /whale_shark_on, /whale_shark_off, or /whale_shark_risk <pct>."
    )
    return wrap(body, config.lane_status, config.paper_mode)


def live_promotion_denied_reply(config: WhaleSharkConfig) -> str:
    """Reply when a non-admin user attempts to flip ``lane_status`` to LIVE."""
    body = (
        "⛔ Only the Whale Shark admin may promote the lane to LIVE. "
        "Your own settings cannot bypass this gate."
    )
    return wrap(body, config.lane_status, config.paper_mode)


def api_status_block(config: WhaleSharkConfig) -> dict[str, Any]:
    """Status block for the UI/API, carrying the badge + lane state."""
    return {
        "lane": "whale_shark",
        "lane_status": config.lane_status.value,
        "paper_mode": config.paper_mode,
        "live_execution_allowed": config.live_execution_allowed,
        "badge": badge(config.lane_status, config.paper_mode),
    }


#: Public formatters that MUST render the badge (used by the verification test).
BADGE_WRAPPED_FORMATTERS = (
    trade_alert, promo_ad, digest, telemetry_digest, status_reply,
    paper_pnl_reply, user_settings_reply, menu_card, live_promotion_denied_reply,
)


__all__ = [
    "BADGE_WRAPPED_FORMATTERS",
    "WHALE_SHARK_DIGEST_CHAT_ID",
    "api_status_block",
    "digest",
    "live_promotion_denied_reply",
    "menu_card",
    "paper_pnl_reply",
    "promo_ad",
    "status_reply",
    "telemetry_digest",
    "trade_alert",
    "user_settings_reply",
]

