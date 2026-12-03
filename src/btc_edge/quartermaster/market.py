"""Kalshi market math for the Quartermaster — bids-only conversion + staleness."""

from __future__ import annotations

from typing import Any


def side_quote(book: Any, side: str) -> tuple[int, int]:
    """Return ``(bid_cents, ask_cents)`` for the LONG side.

    ``book`` is a ``KalshiOrderBook`` (or any object exposing ``best_bid`` /
    ``best_ask`` in DOLLARS 0..1). Kalshi only publishes YES bids and NO bids; the
    YES ask is ``1 - NO bid`` (already folded into ``best_ask`` by
    ``parse_orderbook``). For ``side="no"`` we take the complement: NO bid =
    ``1 - YES ask``, NO ask = ``1 - YES bid``.

    An empty opposite side yields an ask of ``100`` (no liquidity) — callers must
    treat that as "no quote", never as a real 100c ask.
    """
    if book is None:
        return 0, 0
    try:
        yes_bid = float(book.best_bid)
        yes_ask = float(book.best_ask)
    except (TypeError, ValueError, AttributeError):
        return 0, 0
    if side == "yes":
        bid, ask = yes_bid, yes_ask
    elif side == "no":
        bid, ask = 1.0 - yes_ask, 1.0 - yes_bid
    else:
        raise ValueError(f"side must be 'yes' or 'no', got {side!r}")
    return int(round(bid * 100)), int(round(ask * 100))


def effective_ask(book: Any, side: str) -> int:
    """The effective ask in cents for ``side`` (0 when there is no quote)."""
    _bid, ask = side_quote(book, side)
    return ask if 0 < ask < 100 else 0


def effective_bid(book: Any, side: str) -> int:
    """The effective bid in cents for ``side`` (0 when there is no quote)."""
    bid, _ask = side_quote(book, side)
    return bid if 0 < bid < 100 else 0


def has_valid_quote(book: Any, side: str) -> bool:
    """True when the book has a real (1..99c) ask for ``side``."""
    return 0 < effective_ask(book, side) < 100


def book_stale(last_update_ms: int, now_ms: int, threshold_ms: int = 3000) -> bool:
    """True when the book hasn't ticked within ``threshold_ms`` (frozen/stale)."""
    if last_update_ms <= 0:
        return True
    return (now_ms - last_update_ms) > threshold_ms


__all__ = [
    "book_stale",
    "effective_ask",
    "effective_bid",
    "has_valid_quote",
    "side_quote",
]
