"""Whale Shark isolated Telegram integration (alerts, digests, commands).

This is a SEPARATE message stream: it reuses the platform's existing Bot API
transport (:func:`btc_edge.kings_picks.personal_dm_console.send_message` — a
pure HTTP wrapper with no bot-specific state) but NEVER imports Shark Bot /
Whale Bot card builders, routing tables, or wallet state. Every outbound string
is produced by :mod:`btc_edge.lanes.whale_shark.alerts`, which always carries
the ``[UNDER DEVELOPMENT — EXPERIMENTAL MODEL]`` / ``[PAPER MODE]`` badge.

Commands are gated by :func:`btc_edge.lanes.whale_shark.tenant_settings.is_admin`
so a non-admin user can inspect/toggle only THEIR OWN settings and can never
promote ``lane_status`` to LIVE.
"""

from __future__ import annotations

import logging
from typing import Any, Awaitable, Callable

from btc_edge.lanes.whale_shark import alerts
from btc_edge.lanes.whale_shark.config import WhaleSharkConfig, load_config
from btc_edge.lanes.whale_shark.ledger import WhaleSharkLedger
from btc_edge.lanes.whale_shark.tenant_settings import (
    WhaleSharkTenantStore,
    can_set_live,
    get_tenant_store,
    is_entitled,
)

logger = logging.getLogger(__name__)

#: Shown when a member without a current Tier-3 entitlement tries to opt in.
WHALE_SHARK_UPGRADE_PROMPT = (
    "🦈 Whale Shark is included with the Tier 3 Lifetime membership.\n"
    "Upgrade at blackpearlbtc.com to unlock it."
)

SendFn = Callable[..., Awaitable[Any]]


class WhaleSharkTelegram:
    """Isolated Telegram front-end for the Whale Shark lane.

    ``send`` is injected (defaults to the platform's generic Bot API
    ``send_message``), so this class never hard-wires a transport and stays
    trivially mockable/testable without any network access.
    """

    def __init__(
        self,
        *,
        send: SendFn | None = None,
        config_loader: Callable[[], WhaleSharkConfig] = load_config,
        ledger: WhaleSharkLedger | None = None,
        tenant_store: WhaleSharkTenantStore | None = None,
    ) -> None:
        self._send = send
        self._config_loader = config_loader
        self.ledger = ledger or WhaleSharkLedger()
        self.tenant_store = tenant_store or get_tenant_store()

    async def _resolve_send(self) -> SendFn:
        if self._send is not None:
            return self._send
        from btc_edge.kings_picks.personal_dm_console import send_message

        return send_message

    async def _dispatch(self, chat_id: Any, text: str) -> bool:
        send = await self._resolve_send()
        try:
            result = await send(chat_id, text, parse_mode=None)
            return result is not None
        except TypeError:
            # A sender that predates parse_mode kwargs.
            try:
                result = await send(chat_id, text)
                return result is not None
            except Exception as exc:  # noqa: BLE001 - alerts must never raise
                logger.warning("whale_shark telegram: send failed: %s", exc)
                return False
        except Exception as exc:  # noqa: BLE001
            logger.warning("whale_shark telegram: send failed: %s", exc)
            return False

    # -- outbound: digest channel (separate from Shark Bot / Whale Bot) -------
    async def post_digest(self, chat_id: Any) -> bool:
        """Post the paper-PnL digest to the dedicated Whale Shark channel."""
        config = self._config_loader()
        text = alerts.digest(config, paper_stats=self.ledger.paper_stats())
        return await self._dispatch(chat_id, text)

    async def post_telemetry(self, chat_id: Any, *, telemetry: dict[str, Any]) -> bool:
        """Post a loop-health telemetry digest."""
        config = self._config_loader()
        text = alerts.telemetry_digest(config, telemetry=telemetry)
        return await self._dispatch(chat_id, text)

    async def post_trade_alert(
        self, chat_id: Any, *, ticker: str, side: str, result: dict[str, Any]
    ) -> bool:
        """Post ONE trade alert (paper or live) — never merged with other bots."""
        config = self._config_loader()
        text = alerts.trade_alert(config, ticker=ticker, side=side, result=result)
        return await self._dispatch(chat_id, text)

    # -- personal DM menu card --------------------------------------------------
    async def send_menu_card(self, chat_id: Any, *, user_id: Any) -> bool:
        config = self._config_loader()
        settings = self.tenant_store.get_or_default(user_id)
        text = alerts.menu_card(config, user_settings=settings.to_dict(config))
        return await self._dispatch(chat_id, text)

    # -- commands: status / pnl (admin OR any opted-in user may read) ---------
    async def handle_status_command(self, chat_id: Any) -> bool:
        config = self._config_loader()
        return await self._dispatch(chat_id, alerts.status_reply(config))

    async def handle_pnl_command(self, chat_id: Any) -> bool:
        config = self._config_loader()
        text = alerts.paper_pnl_reply(config, paper_stats=self.ledger.paper_stats())
        return await self._dispatch(chat_id, text)

    async def handle_me_command(self, chat_id: Any, *, user_id: Any) -> bool:
        """``/whale_shark_me`` — a user's OWN settings only (never another user's)."""
        config = self._config_loader()
        settings = self.tenant_store.get_or_default(user_id)
        text = alerts.user_settings_reply(config, user_settings=settings.to_dict(config))
        return await self._dispatch(chat_id, text)

    # -- commands: per-user toggles (self-scoped; no admin needed) -------------
    async def handle_enable_command(self, chat_id: Any, *, user_id: Any, enabled: bool) -> bool:
        """Opt in/out. Opting OUT is always allowed; opting IN needs a current
        unified-tree entitlement (admin, or an active Tier-3 lifetime member)."""
        if enabled:
            entitled, reason = is_entitled(user_id)
            if not entitled:
                logger.info("whale_shark opt-in denied for user (reason=%s)", reason)
                return await self._dispatch(chat_id, WHALE_SHARK_UPGRADE_PROMPT)
        self.tenant_store.set_enabled(user_id, enabled)
        return await self.send_menu_card(chat_id, user_id=user_id)

    async def handle_risk_command(
        self, chat_id: Any, *, user_id: Any, wallet_risk_pct: float
    ) -> bool:
        config = self._config_loader()
        self.tenant_store.set_wallet_risk_pct(
            user_id, wallet_risk_pct, max_wallet_risk_pct=config.max_wallet_risk_pct
        )
        return await self.send_menu_card(chat_id, user_id=user_id)

    async def handle_paper_mode_command(
        self, chat_id: Any, *, user_id: Any, paper_mode: bool
    ) -> bool:
        """A user may only ever TURN paper_mode ON; turning it off (going live)
        for THEMSELVES still has zero effect while the lane is not LIVE — the
        config property ``effective_paper_mode`` enforces this regardless of
        what is stored here."""
        self.tenant_store.set_paper_mode(user_id, paper_mode)
        return await self.send_menu_card(chat_id, user_id=user_id)

    # -- commands: LIVE promotion (admin-only; always denied otherwise) -------
    async def handle_set_live_command(self, chat_id: Any, *, user_id: Any) -> bool:
        """Attempt to promote ``lane_status`` to LIVE. ALWAYS denied for a
        non-admin caller; even for the admin this method only reports the gate
        (actually flipping ``lane_status`` is a config-file edit, never a
        runtime Telegram action, by design)."""
        if not can_set_live(user_id):
            config = self._config_loader()
            return await self._dispatch(chat_id, alerts.live_promotion_denied_reply(config))
        config = self._config_loader()
        # Even the admin only gets a status readout here — flipping LIVE is a
        # deliberate config-file + paper_mode=False change, never a bot command.
        return await self._dispatch(chat_id, alerts.status_reply(config))


__all__ = ["SendFn", "WhaleSharkTelegram"]

