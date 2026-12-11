"""Tests for fee models, Kalshi signing, and Polymarket slug discovery."""

from __future__ import annotations

import base64

import pytest

from btc_edge.backtest import fee_models
from btc_edge.connectors.kalshi_client import (
    KalshiOrderBook,
    KalshiSigner,
    OrderBookLevel,
    TokenBucket,
    _strip_query,
    format_slippage_miss_diagnostic,
    parse_orderbook,
)
from btc_edge.connectors.poly_client import (
    _parse_json_list,
    compute_window_ts,
    slug_for,
)

# ---------------------------------------------------------------- fee models

def test_polymarket_taker_fee_formula():
    # 0.07 * shares * p * (1 - p)
    assert fee_models.polymarket_taker_fee(100.0, 0.5) == pytest.approx(100 * 0.07 * 0.5 * 0.5)
    assert fee_models.polymarket_taker_fee(10.0, 0.97) == pytest.approx(10 * 0.07 * 0.97 * 0.03)


def test_kalshi_taker_fee_rounding():
    # round_up_centicent(0.07 * C * p * (1-p)): Kalshi bills to $0.0001.
    assert fee_models.kalshi_taker_fee(10.0, 0.5) == pytest.approx(0.175)
    assert fee_models.kalshi_taker_fee(3.86, 0.78) == pytest.approx(0.0464)
    assert fee_models.kalshi_taker_fee(1, 0.5, multiplier=2) == pytest.approx(0.035)
    assert fee_models.kalshi_taker_fee_display_cents(1, 0.5) == 2  # conservative display


def test_kalshi_maker_fee_series_schedule():
    assert fee_models.kalshi_maker_fee(10, 0.5) == 0.0
    assert fee_models.kalshi_maker_fee(10, 0.5, maker_fee_series=True) == pytest.approx(0.0438)
    assert not fee_models.is_maker_fee_series("KXBTC15M-26DEC111800-00")


def test_maker_fees_zero():
    assert fee_models.polymarket_maker_fee(100, 0.5) == 0.0
    assert fee_models.kalshi_maker_fee(100, 0.5) == 0.0
    assert fee_models.maker_fee("polymarket", 10, 0.5) == 0.0


def test_min_order_size():
    assert fee_models.apply_min_order("polymarket", 4.0) == 0.0
    assert fee_models.apply_min_order("polymarket", 5.0) == 5.0
    assert fee_models.apply_min_order("kalshi", 1.0) == 1.0


def test_slippage_and_cap():
    assert fee_models.effective_fill_price(0.5, is_maker=True) == 0.5
    assert fee_models.effective_fill_price(0.5, is_maker=False) == pytest.approx(0.51)
    assert fee_models.cap_fill_size(100.0, 30.0) == 30.0


# ------------------------------------------------------------------ signing

def test_strip_query():
    assert _strip_query("/portfolio/balance?a=1&b=2") == "/portfolio/balance"
    assert _strip_query("/markets") == "/markets"


def test_ed25519_signing():
    from cryptography.hazmat.primitives import serialization
    from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

    key = Ed25519PrivateKey.generate()
    pem = key.private_bytes(
        serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8, serialization.NoEncryption()
    ).decode()

    signer = KalshiSigner("ACCESS_KEY_123", pem)
    assert signer.key_type == "ed25519"

    req = signer.sign("GET", "/portfolio/balance?currency=USD")
    assert req.headers["KALSHI-ACCESS-KEY"] == "ACCESS_KEY_123"
    assert req.headers["KALSHI-ACCESS-TIMESTAMP"].isdigit()
    sig = base64.b64decode(req.headers["KALSHI-ACCESS-SIGNATURE"])
    assert len(sig) == 64  # Ed25519 signature length


def test_rsa_pss_signing():
    from cryptography.hazmat.primitives import serialization
    from cryptography.hazmat.primitives.asymmetric import rsa

    key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    pem = key.private_bytes(
        serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8, serialization.NoEncryption()
    ).decode()

    signer = KalshiSigner("ACCESS_KEY_456", pem)
    assert signer.key_type == "rsa"
    req = signer.sign("POST", "/portfolio/orders")
    assert "KALSHI-ACCESS-SIGNATURE" in req.headers


def test_signing_uses_query_stripped_path():
    """Verify the signature payload excludes query params (critical rule)."""
    from cryptography.hazmat.primitives import serialization
    from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

    key = Ed25519PrivateKey.generate()
    pem = key.private_bytes(
        serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8, serialization.NoEncryption()
    ).decode()
    signer = KalshiSigner("K", pem)

    # Two paths differing only in query params must be treated identically.
    # We verify indirectly by checking that _strip_query is applied in sign().
    req = signer.sign("GET", "/portfolio/balance?foo=bar")
    # Reconstruct the signed message and confirm it matches the stripped path.
    ts = int(req.headers["KALSHI-ACCESS-TIMESTAMP"])
    message = f"{ts}GET/portfolio/balance".encode()
    key.public_key().verify(base64.b64decode(req.headers["KALSHI-ACCESS-SIGNATURE"]), message)


def test_token_bucket_rate_limit():
    import asyncio

    async def _run():
        bucket = TokenBucket(rate_per_sec=1.0)
        # First acquire is immediate; the second must wait ~1s.
        t0 = asyncio.get_event_loop().time()
        await bucket.acquire()
        await bucket.acquire()
        elapsed = asyncio.get_event_loop().time() - t0
        assert elapsed >= 0.9

    asyncio.run(_run())


# ------------------------------------------------------------ orderbook parse

def test_parse_orderbook_uses_fp_sizes():
    """LEGACY cents payload: prices normalize to dollars, fp sizes win."""
    payload = {
        "orderbook": {
            "yes_bid": [{"price": 60, "size": 100}, {"price": 59, "size": 50}],
            "yes_ask": [{"price": 62, "size": 80}, {"price": 63, "size": 40}],
            "yes_bid_size_fp": 100.5,
            "yes_ask_size_fp": 80.25,
        }
    }
    book = parse_orderbook(payload, "KXBTC15M")
    # KalshiOrderBook quotes DOLLARS (consumers do ``1.0 - best_bid``), so the
    # legacy integer-cents ladder is scaled down by 100 on the way in.
    assert book.best_bid == 0.60
    assert book.best_ask == 0.62
    # The flat *_size_fp fields are authoritative when present.
    assert book.best_bid_size == 100.5
    assert book.best_ask_size == 80.25


def test_parse_orderbook_v2_dollar_feed_derives_ask_from_no_side():
    """CURRENT v2 feed: ``[price, count]`` dollars; NO bid at p == YES ask 1-p."""
    payload = {
        "orderbook_fp": {
            "yes_dollars": [["0.8400", "175"], ["0.8300", "40"]],
            "no_dollars": [["0.1400", "120"], ["0.1300", "90"]],
        }
    }
    book = parse_orderbook(payload, "KXBTCD-26NOV0817-T75500")
    assert book.best_bid == 0.84
    assert round(book.best_ask, 2) == 0.86  # 1 - 0.14
    assert book.bids[0].size == 175.0
    assert len(book.bids) == 2
    assert len(book.asks) == 2


# ------------------------------------------------------------------ polymarket

def test_compute_window_ts():
    assert compute_window_ts(1700000123, 300) == (1700000123 // 300) * 300
    assert compute_window_ts(1700000123, 600) == (1700000123 // 600) * 600
    assert compute_window_ts(1700000123, 900) == (1700000123 // 900) * 900


def test_slug_for():
    assert slug_for(300, 1700000100) == "btc-updown-5m-1700000100"
    assert slug_for(600, 1700000100) == "btc-updown-10m-1700000100"
    assert slug_for(900, 1700000100) == "btc-updown-15m-1700000100"


def test_format_slippage_miss_diagnostic_reports_spread_and_depth():
    book = KalshiOrderBook(
        market_ticker="KXBTC15M-26DEC011315-15",
        best_bid=0.55,
        best_ask=0.62,
        best_bid_size=10.0,
        best_ask_size=3.0,
        bids=[OrderBookLevel(price=0.55, size=10.0)],
        asks=[
            OrderBookLevel(price=0.62, size=3.0),
            OrderBookLevel(price=0.64, size=5.0),
            OrderBookLevel(price=0.70, size=20.0),  # above the 9c ceiling -> excluded
        ],
    )
    text = format_slippage_miss_diagnostic(
        book, price=0.55, max_slippage_cents=9, lane="whale"
    )
    assert "spread=7.00c" in text  # 0.62 - 0.55
    assert "ask_depth<=0.64=8.00" in text  # 3.0 + 5.0 (0.70 is above the cap)
    assert "start=0.55" in text
    assert "cap=0.64" in text
    assert "lane=whale" in text


def test_format_slippage_miss_diagnostic_empty_book_does_not_raise():
    book = KalshiOrderBook(
        market_ticker="EMPTY",
        best_bid=0.0,
        best_ask=1.0,
        best_bid_size=0.0,
        best_ask_size=0.0,
        bids=[],
        asks=[],
    )
    text = format_slippage_miss_diagnostic(book, price=0.55, max_slippage_cents=9)
    assert "spread=100.00c" in text  # 1.0 - 0.0
    assert "ask_depth<=0.64=0.00" in text



def test_parse_json_list():
    assert _parse_json_list('["1", "2"]') == ["1", "2"]
    assert _parse_json_list(["1", "2"]) == ["1", "2"]
    assert _parse_json_list(None) == []


def test_to_hex_token_id():
    from btc_edge.connectors.poly_client import _to_hex_token_id

    dec = "199953880470488117229360737731391276089952954818769217407153549055696685812"
    hx = _to_hex_token_id(dec)
    assert hx.startswith("0x")
    assert len(hx) == 66  # 0x + 64 hex chars
    assert int(hx, 16) == int(dec)
    # already-hex and empty pass through
    assert _to_hex_token_id("0xabc") == "0xabc"
    assert _to_hex_token_id("") == ""


def test_resolve_market_extracts_tokens_and_reference():
    from btc_edge.connectors.poly_client import GammaClient

    dec_up = "19280415597419133848948530694569527170036591787642937419449001019633188405258"
    dec_down = "7409129072162577214573017420160737919475118396881107072651415705277073817048"

    class FakeGamma(GammaClient):
        def get_events(self, slug):
            return [{
                "markets": [{
                    "conditionId": "0xabc123",
                    "clobTokenIds": f'["{dec_up}", "{dec_down}"]',
                    "outcomes": '["Up", "Down"]',
                    "outcomePrices": '["0.695", "0.305"]',
                    "resolutionSource": "https://data.chain.link/streams/btc-usd-twap-60s-streams",
                    "endDate": "2026-11-01T09:00:00Z",
                    "question": "Bitcoin Up or Down",
                }]
            }]

    res = FakeGamma().resolve_market("btc-updown-15m-1793522700", 900, 1793522700)
    assert res is not None
    assert res.condition_id == "0xabc123"
    assert len(res.token_ids) == 2
    assert res.token_ids[0].startswith("0x") and len(res.token_ids[0]) == 66
    assert res.token_ids[1].startswith("0x") and len(res.token_ids[1]) == 66
    assert int(res.token_ids[0], 16) == int(dec_up)
    assert res.outcomes == ["Up", "Down"]
    assert res.outcome_prices == [0.695, 0.305]
    assert res.resolution_source == "https://data.chain.link/streams/btc-usd-twap-60s-streams"
    assert res.end_date == "2026-11-01T09:00:00Z"
    assert res.question == "Bitcoin Up or Down"
    assert res.up_token_id == res.token_ids[0]
    assert res.down_token_id == res.token_ids[1]
