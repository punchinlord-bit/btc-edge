"""Regression tests: the KingsPicks whale-card parser against REAL Discord text.

The regression this module locks down: every live whale call came back with
``max_entry_price=None`` and ``ticker=None``, so the listener could never pin the
exact contract. 37 calls then died in the executor with "orderbook has no
quotes" (its ``fallback_price`` was 0 because the cap was None) and 2 were held
as ``ambiguous_strike``.

Two parser gaps caused it:

1. The real card renders the ticker on its OWN LINE with no backticks
   (``Market\\nKXBTC15M-26NOV081745-45``), but ``_TICKER`` required backticks.
2. The whale publishes a PRICE BAND (``Entry\\n70-75\\u00a2``), but ``_ENTRY`` only
   matched a single price.

Both are exercised below with the verbatim text captured from ``kings_signals``.
"""

from __future__ import annotations

from btc_edge.kings_picks.signal_parser import parse_kings_signal

# --- verbatim captures from data/kings_picks_audit.db (kings_signals.raw_text) --

HOURLY_CALL = (
    "@Knight\n\n Yes \u00b7 $74,300\n,\n Hourly market \u00b7 closes 6pm EST\n,\n"
    " Open on Kalshi\n,\n+$333-428\n,\nPotential profit on $1,000 at the King's "
    "70-75\u00a2 entry, before fees\nTap  once you're in!\n,\nEntry\n70-75\u00a2\n"
    "Closes\nin 6 minutes\nFilled\n5:54 PM\nFills\n2\nMarket\n"
    "KXBTCD-26NOV0818-T74299.99\n"
    "The King's fill price. Yours can and will often differ. Not investment advice."
)

DOWN_15M_CALL = (
    "@Knight\n\n Down\n,\n 15-minute market \u00b7 closes 5:45pm EST\n,\n"
    " Open on Kalshi\n,\n+$333-428\n,\nPotential profit on $1,000 at the King's "
    "70-75\u00a2 entry, before fees\nTap  once you're in!\n,\nEntry\n70-75\u00a2\n"
    "Closes\nin 14 minutes\nFilled\n5:31 PM\nMarket\nKXBTC15M-26NOV081745-45\n"
    "The King's fill price. Yours can and will often differ. Not investment advice."
)

FIFTY_FIVE_CALL = (
    "@Knight\n\n Down\n,\n 15-minute market \u00b7 closes 6am EST\n,\n"
    " Open on Kalshi\n,\n+$666-818\n,\nPotential profit on $1,000 at the King's "
    "55-60\u00a2 entry, before fees\nTap  once you're in!\n,\nEntry\n55-60\u00a2\n"
    "Closes\nin a minute\nFilled\n5:59 AM\nFills\n11\nMarket\nKXBTC15M-26NOV080600-00\n"
    "The King's fill price. Yours can and will often differ. Not investment advice."
)


def test_hourly_band_call_pins_ticker_and_cap():
    """The hourly card: band 70-75 -> cap 0.75, ticker on its own line."""
    sig = parse_kings_signal(HOURLY_CALL)
    assert sig.ticker == "KXBTCD-26NOV0818-T74299.99", sig.ticker
    assert sig.max_entry_price == 0.75, sig.max_entry_price
    assert sig.side == "yes", sig.side
    assert sig.contract_type == "60m", sig.contract_type


def test_down_15m_band_call_pins_ticker_and_cap():
    """The 15m DOWN card: band 70-75 -> cap 0.75, explicit 15m ticker."""
    sig = parse_kings_signal(DOWN_15M_CALL)
    assert sig.ticker == "KXBTC15M-26NOV081745-45", sig.ticker
    assert sig.max_entry_price == 0.75, sig.max_entry_price
    assert sig.side == "no", sig.side
    assert sig.contract_type == "15m", sig.contract_type


def test_55_60_band_call_pins_ticker_and_cap():
    """A 55-60 band resolves to the TOP of the band (0.60), never the bottom."""
    sig = parse_kings_signal(FIFTY_FIVE_CALL)
    assert sig.ticker == "KXBTC15M-26NOV080600-00", sig.ticker
    assert sig.max_entry_price == 0.60, sig.max_entry_price
    assert sig.side == "no", sig.side


def test_strike_not_scraped_from_window_length():
    """\"15-minute market\" must never be read as a $15 strike."""
    sig = parse_kings_signal(DOWN_15M_CALL)
    assert sig.strike_price is None or sig.strike_price > 1000, sig.strike_price


def test_backtick_ticker_form_still_works():
    """The legacy backtick-wrapped card form must keep parsing."""
    text = (
        "@Knight\n\n Up\n,\n 15-minute market \u00b7 closes soon\n,\n"
        "Market `KXBTC15M-26NOV0523-T75699.99`\nEntry **63.6\u00a2**"
    )
    sig = parse_kings_signal(text)
    assert sig.ticker == "KXBTC15M-26NOV0523-T75699.99", sig.ticker
    assert sig.max_entry_price == 0.636, sig.max_entry_price


def test_single_price_entry_still_works():
    """A single (non-band) entry price must still parse."""
    text = "Up\nMarket\nKXBTC15M-26NOV081745-45\nEntry\n72\u00a2"
    sig = parse_kings_signal(text)
    assert sig is not None
    assert sig.max_entry_price == 0.72, sig.max_entry_price
