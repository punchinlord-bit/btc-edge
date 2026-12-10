"""Phase 3 tests: real Kalshi top-of-book wiring + Gate #2 Platt enforcement."""

from __future__ import annotations

import math

from btc_edge.connectors.kalshi_book_cache import book_to_quote
from btc_edge.connectors.kalshi_client import parse_orderbook
from btc_edge.ml.calibration import evaluate_calibrated_edge


def _platt(p: float, a: float = 0.406, b: float = -0.057) -> float:
    return 1.0 / (1.0 + math.exp(-(a * math.log(p / (1 - p)) + b)))


# --- real bids-only orderbook -> reciprocal asks + cents-to-dollars ----------
def test_parse_orderbook_derives_asks_from_no_bids():
    # Kalshi v2 orderbook_fp ships YES bids + NO bids only (dollar strings).
    payload = {"orderbook_fp": {
        "yes_dollars": [["0.63", "10"]],
        "no_dollars": [["0.36", "8"]],  # NO bid 0.36 -> YES ask 0.64
    }}
    book = parse_orderbook(payload, "KXBTC15M-26DEC09")
    assert abs(book.best_bid - 0.63) < 1e-9
    assert abs(book.best_ask - 0.64) < 1e-9


def test_book_to_quote_reciprocal():
    book = parse_orderbook({"orderbook_fp": {
        "yes_dollars": [["0.63", "10"]],
        "no_dollars": [["0.36", "8"]],
    }}, "T")
    q = book_to_quote(book)
    assert q is not None
    assert abs(q["yes_bid"] - 0.63) < 1e-9
    assert abs(q["yes_ask"] - 0.64) < 1e-9
    assert abs(q["no_bid"] - 0.36) < 1e-9   # 1 - yes_ask
    assert abs(q["no_ask"] - 0.37) < 1e-9   # 1 - yes_bid
    assert abs(q["spread_cents"] - 1.0) < 1e-9


def test_empty_opposite_side_returns_none():
    # YES bids present, NO bids empty -> ask ladder empty -> fail-closed None.
    book = parse_orderbook({"orderbook_fp": {
        "yes_dollars": [["0.63", "10"]],
        "no_dollars": [],
    }}, "T")
    assert book_to_quote(book) is None


def test_crossed_book_returns_none():
    book = parse_orderbook({"orderbook_fp": {
        "yes_dollars": [["0.66", "10"]],
        "no_dollars": [["0.35", "8"]],  # -> YES ask 0.65 < YES bid 0.66 (crossed)
    }}, "T")
    assert book_to_quote(book) is None


def test_legacy_cents_scaled_to_dollars():
    # Legacy payload quotes integer CENTS; _normalize scales by 0.01.
    book = parse_orderbook({"orderbook": {
        "yes_bid": [[63, 10]],
        "no": [[36, 8]],
    }}, "T")
    assert abs(book.best_bid - 0.63) < 1e-9
    assert abs(book.best_ask - 0.64) < 1e-9


# --- Gate #2 Platt enforcement -----------------------------------------------
def test_platt_compresses_below_gate2_min_edge():
    # Raw 0.90 clears min_edge=0.04 against a 0.78 ask; Platt compresses 0.90
    # below 0.78 + fee + 0.04, so Gate #2 must reject once calibrated.
    raw_edge = 0.90 - 0.78
    assert raw_edge >= 0.04  # raw passes
    fee = 0.07 * 0.78 * (1 - 0.78)
    calibrated = _platt(0.90)
    assert calibrated < 0.78 + fee + 0.04  # Platt now fails Gate #2


def test_gate5_skips_wbase_when_tail_calibrated():
    # tail_calibrated=True: calibrated_prob passes through unshrunken (no double
    # w_base shrink on top of Platt).
    d = evaluate_calibrated_edge(0.90, 0.64, 0.66, tail_calibrated=True)
    assert abs(d.calibrated_prob - 0.90) < 1e-9
