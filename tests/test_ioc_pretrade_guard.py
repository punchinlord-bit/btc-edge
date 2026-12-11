"""IOC BUY pre-trade book guard + true-VWAP fill accounting."""

from __future__ import annotations

import asyncio

from btc_edge.connectors.kalshi_client import (
    KalshiClient,
    parse_orderbook,
    pretrade_ioc_book_check,
)


def _book(yes_bids, no_bids):
    return {"orderbook_fp": {"yes_dollars": [[f"{p:.4f}", f"{s:.2f}"] for p, s in yes_bids],
                             "no_dollars": [[f"{p:.4f}", f"{s:.2f}"] for p, s in no_bids]}}


def test_yes_side_depth_and_spread():
    book = parse_orderbook(_book([(0.60, 10)], [(0.38, 5), (0.36, 7)]), "T")  # asks .62/.64
    out = pretrade_ioc_book_check(book, "yes", 0.63)
    assert out["ok"] and out["best_ask"] == 0.62 and out["depth"] == 5 and out["spread_cents"] == 2.0


def test_no_side_reads_yes_bids_as_no_asks():
    book = parse_orderbook(_book([(0.30, 4), (0.25, 6)], [(0.65, 9)]), "T")  # NO asks .70/.75
    out = pretrade_ioc_book_check(book, "no", 0.72)
    assert out["ok"] and out["best_ask"] == 0.70 and out["depth"] == 4


def test_empty_side_is_thin_book():
    book = parse_orderbook(_book([(0.60, 10)], []), "T")
    out = pretrade_ioc_book_check(book, "yes", 0.90)
    assert not out["ok"] and out["reason"].startswith("thin_book: no yes asks")


def test_out_of_reach_is_thin_book():
    book = parse_orderbook(_book([(0.60, 10)], [(0.20, 5)]), "T")  # ask .80
    out = pretrade_ioc_book_check(book, "yes", 0.70)
    assert not out["ok"] and "thin_book: best yes ask 0.80 > ceiling 0.70" == out["reason"]


def test_crossed_book_is_invalid():
    book = parse_orderbook(_book([(0.70, 10)], [(0.40, 5)]), "T")  # bid .70 > ask .60
    out = pretrade_ioc_book_check(book, "yes", 0.90)
    assert not out["ok"] and out["reason"].startswith("invalid_book: crossed")


class _Fake(KalshiClient):
    def __init__(self, book_payload, fills):
        self._book_payload, self._fills, self.orders = book_payload, list(fills), []

    async def get_orderbook(self, ticker):
        if isinstance(self._book_payload, Exception):
            raise self._book_payload
        return self._book_payload

    async def place_order(self, **kw):
        self.orders.append(kw)
        return self._fills.pop(0)


def _run(client, **kw):
    return asyncio.run(client.submit_instant_ioc_entry(
        "KXBTC15M-X", "yes", "buy", 5, 0.60, max_dynamic_cents=65, base_delay_s=0, **kw))


def test_thin_book_skips_without_any_order_and_carries_reason():
    c = _Fake(_book([(0.50, 3)], [(0.20, 9)]), [])  # ask .80 > .65 ceiling
    res = _run(c)
    assert c.orders == [] and res["order"]["status"] == "unfilled" and res["filled_count"] == 0
    assert res["reason"].startswith("thin_book")


def test_fetch_failure_or_no_book_payload_proceeds():
    filled = {"order": {"order_id": "a", "fill_count_fp": "5.00", "remaining_count_fp": "0.00",
                        "taker_fill_cost_dollars": "2.9000"}}
    c = _Fake(RuntimeError("429"), [filled])
    assert _run(c)["filled_count"] == 5 and len(c.orders) == 1
    c = _Fake({"order": {}}, [dict(filled)])
    assert _run(c)["filled_count"] == 5


def test_avg_price_is_true_vwap_not_limit():
    fill = {"order": {"order_id": "a", "fill_count_fp": "5.00", "remaining_count_fp": "0.00",
                      "taker_fill_cost_dollars": "2.9000"}}  # 0.58 each, limit 0.60
    res = _run(_Fake(_book([(0.55, 3)], [(0.42, 9)]), [fill]))
    assert res["avg_price"] == 0.58
