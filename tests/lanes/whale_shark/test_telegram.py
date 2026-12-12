"""Verification: Whale Shark Telegram formatter + command gating.

Proves (1) EVERY outbound formatter carries ``[UNDER DEVELOPMENT — EXPERIMENTAL
MODEL]`` (and ``[PAPER MODE]`` while paper), (2) command handlers dispatch
through the injected ``send`` transport only (no network), and (3) a non-admin
user's attempt to promote ``lane_status`` to LIVE is ALWAYS denied.
"""
from __future__ import annotations

import asyncio

from btc_edge.lanes.whale_shark import alerts
from btc_edge.lanes.whale_shark.config import WhaleSharkConfig
from btc_edge.lanes.whale_shark.labels import PAPER_MODE_BADGE, UNDER_DEVELOPMENT_BADGE
from btc_edge.lanes.whale_shark.ledger import WhaleSharkLedger
from btc_edge.lanes.whale_shark.lane_status import LaneStatus
from btc_edge.lanes.whale_shark.telegram import WhaleSharkTelegram
from btc_edge.lanes.whale_shark.tenant_settings import ADMIN_USER_ID, WhaleSharkTenantStore

NON_ADMIN_USER = 6141174343


def _telegram(tmp_path):
    sent: list[tuple] = []

    async def _send(chat_id, text, **kwargs):
        sent.append((chat_id, text))
        return {"message_id": len(sent)}

    cfg = WhaleSharkConfig(lane_status=LaneStatus.UNDER_DEVELOPMENT, paper_mode=True)
    tg = WhaleSharkTelegram(
        send=_send,
        config_loader=lambda: cfg,
        ledger=WhaleSharkLedger(path=tmp_path / "ws_ledger.db"),
        tenant_store=WhaleSharkTenantStore(path=tmp_path / "ws_tenants.db"),
    )
    return tg, sent


# ---- every formatter carries the badge -------------------------------------
def test_every_registered_formatter_renders_badge():
    cfg = WhaleSharkConfig(lane_status=LaneStatus.UNDER_DEVELOPMENT, paper_mode=True)
    sample_kwargs = {
        alerts.trade_alert: dict(ticker="KXBTC15M-T", side="yes",
                                  result={"is_paper": True, "filled_contracts": 1,
                                          "fill_price_cents": 50, "fee_cents": 1, "status": "filled"}),
        alerts.promo_ad: dict(headline="hi"),
        alerts.digest: dict(paper_stats={"n": 1, "wins": 1, "losses": 0, "pnl_cents": 10}),
        alerts.telemetry_digest: dict(telemetry={"ticks": 1}),
        alerts.status_reply: {},
        alerts.paper_pnl_reply: dict(paper_stats={"n": 0, "wins": 0, "losses": 0, "pnl_cents": 0}),
        alerts.user_settings_reply: dict(user_settings={"enabled": True}),
        alerts.menu_card: dict(user_settings={"enabled": True, "clamped_wallet_risk_pct": 2.0}),
        alerts.live_promotion_denied_reply: {},
    }
    for fn in alerts.BADGE_WRAPPED_FORMATTERS:
        out = fn(cfg, **sample_kwargs[fn])
        assert UNDER_DEVELOPMENT_BADGE in out, f"{fn.__name__} missing experimental badge"
        assert PAPER_MODE_BADGE in out, f"{fn.__name__} missing paper-mode badge"


def test_badge_absent_only_when_truly_live_and_not_paper():
    live_cfg = WhaleSharkConfig(lane_status=LaneStatus.LIVE, paper_mode=False)
    out = alerts.status_reply(live_cfg)
    assert UNDER_DEVELOPMENT_BADGE not in out
    assert PAPER_MODE_BADGE not in out


# ---- command dispatch via injected transport (zero network) ---------------
def test_status_command_dispatches_badged_text(tmp_path):
    tg, sent = _telegram(tmp_path)
    ok = asyncio.run(tg.handle_status_command("chat-1"))
    assert ok is True
    assert sent and UNDER_DEVELOPMENT_BADGE in sent[0][1]


def test_me_command_is_scoped_to_caller_only(tmp_path):
    tg, sent = _telegram(tmp_path)
    tg.tenant_store.set_wallet_risk_pct(NON_ADMIN_USER, 3.0)
    asyncio.run(tg.handle_me_command("chat-1", user_id=NON_ADMIN_USER))
    text = sent[-1][1]
    assert "3.0%" in text
    assert UNDER_DEVELOPMENT_BADGE in text


def test_enable_and_risk_commands_update_own_settings_only(tmp_path, enroll_tenants):
    # Opting in needs a CURRENT Tier-3 entitlement in the unified tenant tree.
    enroll_tenants(f"USER_{NON_ADMIN_USER}", tier="tier_3_lifetime")
    tg, sent = _telegram(tmp_path)
    asyncio.run(tg.handle_enable_command("chat-1", user_id=NON_ADMIN_USER, enabled=True))
    asyncio.run(tg.handle_risk_command("chat-1", user_id=NON_ADMIN_USER, wallet_risk_pct=4.5))
    row = tg.tenant_store.get(NON_ADMIN_USER)
    assert row.enabled is True
    assert row.wallet_risk_pct == 4.5
    # the menu card reply was badge-wrapped
    assert UNDER_DEVELOPMENT_BADGE in sent[-1][1]


# ---- non-admin can NEVER promote to LIVE -----------------------------------
def test_non_admin_cannot_set_live(tmp_path):
    tg, sent = _telegram(tmp_path)
    ok = asyncio.run(tg.handle_set_live_command("chat-1", user_id=NON_ADMIN_USER))
    assert ok is True
    text = sent[-1][1]
    assert "Only the Whale Shark admin" in text
    assert UNDER_DEVELOPMENT_BADGE in text


def test_admin_set_live_command_still_only_reports_status(tmp_path):
    """Even the admin cannot flip LIVE via a Telegram command — it only reports
    status; promotion is a deliberate config-file + paper_mode=False change."""
    tg, sent = _telegram(tmp_path)
    asyncio.run(tg.handle_set_live_command("chat-1", user_id=ADMIN_USER_ID))
    text = sent[-1][1]
    assert "Lane status" in text
    assert "UNDER_DEVELOPMENT" in text
    # the lane config itself was never mutated by the command.
    assert tg._config_loader().lane_status == LaneStatus.UNDER_DEVELOPMENT


def test_digest_goes_to_dedicated_channel_not_shark_bot_group():
    assert alerts.WHALE_SHARK_DIGEST_CHAT_ID == "-5462613076"


def test_trade_alert_never_merges_with_other_bot_streams(tmp_path):
    """The trade-alert formatter never references Shark Bot / Whale Bot card text."""
    cfg = WhaleSharkConfig(lane_status=LaneStatus.UNDER_DEVELOPMENT, paper_mode=True)
    text = alerts.trade_alert(cfg, ticker="KXBTC15M-T", side="yes",
                               result={"is_paper": True, "filled_contracts": 1,
                                       "fill_price_cents": 50, "fee_cents": 1, "status": "filled"})
    assert "WAGER GRADED" not in text  # the legacy wager_grader card headline
    assert "THE BLACK PEARL" not in text  # the legacy kings_picks branding
