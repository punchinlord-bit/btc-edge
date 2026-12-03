"""The 1H hourly whale notice must reach the WHALE GROUP even with the lane OFF.

The operator reported that hourly whale calls "didn't post in" the group while
the 1H lane was disabled. The cause was NOT a missing send — it was the outbound
routing firewall: :func:`guard_outbound_chat` only releases a card to the
protected group when it carries the ``DUNECALLS`` brand AND a real
``https://kalshi.com/markets/...`` link. The old skip notice was a bare
"⏸️ Skipped Hourly Whale Call …" line with ``buttons = None``, so it carried
neither and was silently rerouted to the Admin DM.

The fix keeps the notice in the group (full DUNECALLS card + market link) and
attaches ONE deep-link button to the exact pick — with no one-tap bet callback,
because a disabled lane must never offer an automated order.
"""

from __future__ import annotations

from btc_edge.kings_picks.links import manual_pick_buttons, signal_summary
from btc_edge.kings_picks.opsec_formatter import sanitize_outbound_text
from btc_edge.kings_picks.signal_parser import KingsSignal
from btc_edge.telegram_routing import guard_outbound_chat

GROUP = "-1004487238478"
ADMIN = "8462870321"
TICKER = "KXBTC15M-26NOV101015-15"


def _signal(**kw) -> KingsSignal:
    base = {"contract_type": "60m", "side": "yes", "max_entry_price": 0.85, "ticker": TICKER}
    base.update(kw)
    return KingsSignal(**base)


def _hourly_off_card(signal: KingsSignal) -> tuple[str, dict]:
    """Exactly what the listener now composes for a blocked hourly call."""
    text = sanitize_outbound_text(
        f"{signal_summary(signal, TICKER, 76_000.0)}\n"
        "⏸️ 1H WHALE LANE OFF — NOT auto-traded, no order placed.\n"
        "👆 Tap below to open this exact contract and take it manually.",
        brand=True,
    )
    return text, manual_pick_buttons(TICKER, signal)


def _guard_content(text: str, buttons: dict) -> str:
    """Replicate TelegramAlerter: the guard also sees the inline-button URLs."""
    urls = [
        b["url"]
        for row in buttons["inline_keyboard"]
        for b in row
        if isinstance(b, dict) and b.get("url")
    ]
    return text + "\n" + "\n".join(urls)


def test_old_bare_skip_notice_was_rerouted_to_admin_dm():
    """Documents the bug: the old one-liner never reached the group."""
    old = sanitize_outbound_text(
        "⏸️ Skipped Hourly Whale Call (1H Whale Toggle is OFF)\n"
        f"📜 Contract: {TICKER}\n"
        "ℹ️ 15-minute KXBTC15M calls only."
    )
    assert guard_outbound_chat(GROUP, old, admin_id=ADMIN) == ADMIN


def test_hourly_off_card_reaches_the_whale_group():
    """The new card must be released to the GROUP, not bounced to the DM."""
    text, buttons = _hourly_off_card(_signal())
    assert guard_outbound_chat(GROUP, _guard_content(text, buttons), admin_id=ADMIN) == GROUP


def test_hourly_off_card_carries_one_deeplink_button_and_no_bet():
    """ONE button to the exact pick; never a one-tap automated order."""
    _, buttons = _hourly_off_card(_signal())
    rows = buttons["inline_keyboard"]
    assert len(rows) == 1
    assert len(rows[0]) == 1
    button = rows[0][0]
    assert button["url"].startswith("https://kalshi.com/markets/")
    # The Kalshi deep link uses the EVENT ticker (no trailing "-15" minute).
    assert TICKER.lower().rsplit("-", 1)[0] in button["url"]
    # A callback would let the group fire an order on a DISABLED lane.
    assert "callback_data" not in button
    for row in rows:
        for b in row:
            assert "callback_data" not in b


def test_button_prefers_the_url_the_discord_call_actually_gave():
    """'the specific pick the discord gave' wins over the derived ticker URL."""
    exact = "https://kalshi.com/markets/kxbtcd/kxbtcd-26nov1010-t74099-99"
    buttons = manual_pick_buttons(TICKER, _signal(url=exact))
    assert buttons["inline_keyboard"][0][0]["url"] == exact


def test_hourly_off_card_keeps_the_dunecalls_brand_and_the_contract_ticker():
    text, _ = _hourly_off_card(_signal())
    assert "THE BLACK PEARL" in text
    assert TICKER in text
    # The guard rejects a card that advertises the legacy brand.
    assert "kings" not in text.casefold()
