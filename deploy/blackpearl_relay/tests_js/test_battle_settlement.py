"""Tests for the read-only settlement parser (stdlib only; no network).

Run: python -m pytest deploy/blackpearl_relay/tests_js/test_battle_settlement.py
"""
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from battle_settlement import parse_settlement, valid_ticker  # noqa: E402

TK = "KXBTC15M-26DEC100015-15"


def test_ticker_validation_blocks_injection():
    assert valid_ticker(TK)
    assert not valid_ticker("KXBTC15M-26DEC100015-15/../../portfolio")
    assert not valid_ticker("KXETH15M-26DEC100015-15")
    assert not valid_ticker("")


def test_official_only_when_final_yes_no():
    assert parse_settlement({"market": {"ticker": TK, "status": "finalized", "result": "yes"}}, TK)["official"] is True
    assert parse_settlement({"market": {"ticker": TK, "status": "settled", "result": "no"}}, TK)["result"] == "no"


def test_not_official_while_open_closed_or_mismatched():
    assert parse_settlement({"market": {"ticker": TK, "status": "active", "result": ""}}, TK)["official"] is False
    assert parse_settlement({"market": {"ticker": TK, "status": "closed", "result": "yes"}}, TK)["official"] is False
    assert parse_settlement({"market": {"ticker": "KXBTC15M-OTHER0000-00", "status": "finalized", "result": "yes"}}, TK)["official"] is False
    assert parse_settlement({}, TK)["official"] is False
    assert parse_settlement(None, TK)["result"] is None


if __name__ == "__main__":
    for name, fn in list(globals().items()):
        if name.startswith("test_"):
            fn()
            print("ok", name)
