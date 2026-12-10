"""Kalshi KXBTC15M contract parsing and lifecycle management.

Verified against Kalshi's public documentation (Dec 2026):

* Each 15-minute window is its own market (``KXBTC15M-26OCT201215-15``) with
  ``open_time`` / ``close_time``; ``floor_strike`` carries the target price.
* Contract terms: YES if the simple average of the 60 seconds of BRTI before
  close is at least the simple average of the 60 seconds before open.
* REST ``status`` lifecycle: initialized → active (→ inactive) → closed →
  determined (→ disputed → amended) → finalized. ``result`` becomes yes/no once
  determined; ``expiration_value`` holds the official expiration value.

Market closure and official settlement are different events and are kept
separate: the terminal never infers an outcome from a spot price.
"""

from __future__ import annotations

from collections import OrderedDict, deque
from dataclasses import dataclass, field
from decimal import Decimal
from typing import Any

from btc_edge.dead_reckoning.models import (
    dec_str,
    iso_from_ms,
    now_ms,
    parse_iso_ms,
    to_decimal,
    validate_contract_price,
)

SERIES_TICKER = "KXBTC15M"
WINDOW_MS = 15 * 60 * 1000
FINAL_AVG_MS = 60 * 1000  # settlement observation: final 60 s before close

PHASE_UPCOMING = "UPCOMING"
PHASE_OPEN = "OPEN"
PHASE_PAUSED = "PAUSED"
PHASE_CLOSED = "CLOSED"  # past close_time, exchange has not yet reported 'closed'
PHASE_AWAITING = "AWAITING SETTLEMENT"  # status 'closed', no official result yet
PHASE_DETERMINED = "DETERMINED"  # official result known, payout pending
PHASE_DISPUTED = "DISPUTED"
PHASE_SETTLED = "SETTLED"  # 'finalized' — settlement complete

_CONTRACT_PRICE_FIELDS = (
    "yes_bid_dollars",
    "yes_ask_dollars",
    "no_bid_dollars",
    "no_ask_dollars",
    "last_price_dollars",
)


def _price(m: dict[str, Any], key: str) -> Decimal | None:
    v = to_decimal(m.get(key))
    return v if validate_contract_price(v) else None


@dataclass(slots=True)
class KalshiContract:
    ticker: str
    event_ticker: str | None
    title: str | None
    status: str
    open_ms: int | None
    close_ms: int | None
    expected_expiration_ms: int | None
    latest_expiration_ms: int | None
    strike: Decimal | None
    strike_type: str | None
    yes_bid: Decimal | None
    yes_ask: Decimal | None
    no_bid: Decimal | None
    no_ask: Decimal | None
    last_price: Decimal | None
    yes_bid_size: Decimal | None
    yes_ask_size: Decimal | None
    volume: Decimal | None
    open_interest: Decimal | None
    result: str | None
    expiration_value: Decimal | None
    settlement_value: Decimal | None
    settlement_ms: int | None
    rules_primary: str | None
    rules_secondary: str | None
    updated_ms: int | None
    fetched_ms: int

    @classmethod
    def from_api(cls, m: dict[str, Any], fetched_ms: int | None = None) -> KalshiContract | None:
        ticker = m.get("ticker")
        if not ticker or not isinstance(ticker, str):
            return None
        strike = to_decimal(m.get("floor_strike"))
        if strike is not None and strike <= 0:
            strike = None
        result = (m.get("result") or "").strip().lower() or None
        return cls(
            ticker=ticker,
            event_ticker=m.get("event_ticker"),
            title=m.get("title") or m.get("yes_sub_title"),
            status=str(m.get("status") or "").lower(),
            open_ms=parse_iso_ms(m.get("open_time")),
            close_ms=parse_iso_ms(m.get("close_time")),
            expected_expiration_ms=parse_iso_ms(m.get("expected_expiration_time")),
            latest_expiration_ms=parse_iso_ms(m.get("latest_expiration_time")),
            strike=strike,
            strike_type=m.get("strike_type"),
            yes_bid=_price(m, "yes_bid_dollars"),
            yes_ask=_price(m, "yes_ask_dollars"),
            no_bid=_price(m, "no_bid_dollars"),
            no_ask=_price(m, "no_ask_dollars"),
            last_price=_price(m, "last_price_dollars"),
            yes_bid_size=to_decimal(m.get("yes_bid_size_fp")),
            yes_ask_size=to_decimal(m.get("yes_ask_size_fp")),
            volume=to_decimal(m.get("volume_fp")),
            open_interest=to_decimal(m.get("open_interest_fp")),
            result=result,
            expiration_value=to_decimal(m.get("expiration_value")),
            settlement_value=to_decimal(m.get("settlement_value_dollars")),
            settlement_ms=parse_iso_ms(m.get("settlement_ts")),
            rules_primary=m.get("rules_primary"),
            rules_secondary=m.get("rules_secondary"),
            updated_ms=parse_iso_ms(m.get("updated_time")),
            fetched_ms=fetched_ms if fetched_ms is not None else now_ms(),
        )

    # -- lifecycle ---------------------------------------------------------
    def phase(self, now: int | None = None) -> str:
        now = now if now is not None else now_ms()
        s = self.status
        if s == "finalized":
            return PHASE_SETTLED
        if s in ("determined", "amended"):
            return PHASE_DETERMINED
        if s == "disputed":
            return PHASE_DISPUTED
        if s == "closed":
            return PHASE_AWAITING
        if self.close_ms is not None and now >= self.close_ms:
            return PHASE_CLOSED
        if s == "inactive":
            return PHASE_PAUSED
        if s == "initialized" or (self.open_ms is not None and now < self.open_ms):
            return PHASE_UPCOMING
        return PHASE_OPEN

    def is_tradeable_window(self, now: int) -> bool:
        return (
            self.open_ms is not None
            and self.close_ms is not None
            and self.open_ms <= now < self.close_ms
            and self.status in ("active", "inactive", "initialized", "")
        )

    def official_outcome(self) -> str | None:
        """'YES'/'NO' only when the exchange has determined the result."""
        if self.status in ("determined", "amended", "finalized") and self.result in ("yes", "no"):
            return self.result.upper()
        return None

    def final_window(self) -> dict[str, int] | None:
        """The verified settlement observation interval: the 60 s before close."""
        if self.close_ms is None:
            return None
        return {"start": self.close_ms - FINAL_AVG_MS, "end": self.close_ms}

    def strike_window(self) -> dict[str, int] | None:
        """The 60 s before open whose BRTI average forms the target price."""
        if self.open_ms is None:
            return None
        return {"start": self.open_ms - FINAL_AVG_MS, "end": self.open_ms}

    def to_json(self, now: int | None = None) -> dict[str, Any]:
        now = now if now is not None else now_ms()
        yb, ya = self.yes_bid, self.yes_ask
        mid = (yb + ya) / 2 if (yb is not None and ya is not None and ya >= yb) else None
        spread = (ya - yb) if (yb is not None and ya is not None) else None
        diff = None
        if self.expiration_value is not None and self.strike is not None:
            diff = self.expiration_value - self.strike
        return {
            "ticker": self.ticker,
            "eventTicker": self.event_ticker,
            "title": self.title,
            "status": self.status,
            "phase": self.phase(now),
            "openTs": self.open_ms,
            "closeTs": self.close_ms,
            "openIso": iso_from_ms(self.open_ms),
            "closeIso": iso_from_ms(self.close_ms),
            "expectedExpirationTs": self.expected_expiration_ms,
            "latestExpirationTs": self.latest_expiration_ms,
            "msToClose": (self.close_ms - now) if self.close_ms is not None else None,
            "strike": dec_str(self.strike),
            "strikeType": self.strike_type,
            "yesBid": dec_str(yb),
            "yesAsk": dec_str(ya),
            "noBid": dec_str(self.no_bid),
            "noAsk": dec_str(self.no_ask),
            "lastPrice": dec_str(self.last_price),
            "mid": dec_str(mid),
            "spread": dec_str(spread),
            "yesBidSize": dec_str(self.yes_bid_size),
            "yesAskSize": dec_str(self.yes_ask_size),
            "volume": dec_str(self.volume),
            "openInterest": dec_str(self.open_interest),
            "result": self.result,
            "officialOutcome": self.official_outcome(),
            "expirationValue": dec_str(self.expiration_value),
            "settlementValue": dec_str(self.settlement_value),
            "settlementTs": self.settlement_ms,
            "differenceFromStrike": dec_str(diff),
            "finalWindow": self.final_window(),
            "strikeWindow": self.strike_window(),
            "rulesPrimary": self.rules_primary,
            "rulesSecondary": self.rules_secondary,
            "fetchedTs": self.fetched_ms,
        }


@dataclass(slots=True)
class QuotePoint:
    t_ms: int
    yes_bid: Decimal | None
    yes_ask: Decimal | None
    no_bid: Decimal | None
    no_ask: Decimal | None
    last: Decimal | None
    volume: Decimal | None

    def to_json(self) -> dict[str, Any]:
        mid = None
        if self.yes_bid is not None and self.yes_ask is not None and self.yes_ask >= self.yes_bid:
            mid = (self.yes_bid + self.yes_ask) / 2
        return {
            "t": self.t_ms,
            "yesBid": dec_str(self.yes_bid),
            "yesAsk": dec_str(self.yes_ask),
            "noBid": dec_str(self.no_bid),
            "noAsk": dec_str(self.no_ask),
            "last": dec_str(self.last),
            "mid": dec_str(mid),
            "volume": dec_str(self.volume),
        }


@dataclass(slots=True)
class BookSnapshot:
    """Contract order book (YES bids and NO bids, dollars/contracts)."""

    t_ms: int
    yes_levels: list[tuple[Decimal, Decimal]] = field(default_factory=list)  # (price, size) desc
    no_levels: list[tuple[Decimal, Decimal]] = field(default_factory=list)

    @classmethod
    def from_api(cls, payload: dict[str, Any], t_ms: int) -> BookSnapshot:
        book = payload.get("orderbook_fp") or payload.get("orderbook") or payload or {}

        def levels(raw: Any) -> list[tuple[Decimal, Decimal]]:
            out = []
            for lvl in raw or []:
                if isinstance(lvl, (list, tuple)) and len(lvl) >= 2:
                    p, s = to_decimal(lvl[0]), to_decimal(lvl[1])
                    if validate_contract_price(p) and s is not None and s > 0:
                        out.append((p, s))
            out.sort(key=lambda x: x[0], reverse=True)
            return out

        return cls(t_ms, levels(book.get("yes_dollars")), levels(book.get("no_dollars")))

    def depth(self, levels: int = 5) -> tuple[Decimal, Decimal]:
        yes = sum((s for _, s in self.yes_levels[:levels]), Decimal(0))
        no = sum((s for _, s in self.no_levels[:levels]), Decimal(0))
        return yes, no

    def imbalance(self, levels: int = 5) -> Decimal | None:
        """(YES-bid depth − NO-bid depth) / total over the top N levels, in [-1, 1].

        Positive means more resting size bidding YES than bidding NO. It is a
        description of the visible book, not a prediction.
        """
        yes, no = self.depth(levels)
        total = yes + no
        if total == 0:
            return None
        return (yes - no) / total

    def to_json(self, levels: int = 8) -> dict[str, Any]:
        yes_depth, no_depth = self.depth(5)
        imb = self.imbalance(5)
        return {
            "t": self.t_ms,
            # A NO bid at p is equivalent to a YES ask at (1 - p).
            "yesBids": [[dec_str(p), dec_str(s)] for p, s in self.yes_levels[:levels]],
            "noBids": [[dec_str(p), dec_str(s)] for p, s in self.no_levels[:levels]],
            "yesAsksImplied": [[dec_str(Decimal(1) - p), dec_str(s)] for p, s in self.no_levels[:levels]],
            "yesDepth5": dec_str(yes_depth),
            "noDepth5": dec_str(no_depth),
            "imbalance5": dec_str(imb.quantize(Decimal("0.0001")) if imb is not None else None),
        }


class ContractStateManager:
    """Tracks the active contract, rollover, and per-contract isolated history."""

    def __init__(self, max_contracts: int = 400, max_quotes_per_contract: int = 2400) -> None:
        self.contracts: OrderedDict[str, KalshiContract] = OrderedDict()
        self.active_ticker: str | None = None
        self.quotes: dict[str, deque[QuotePoint]] = {}
        self.books: dict[str, BookSnapshot] = {}
        self.rollovers: deque[dict[str, Any]] = deque(maxlen=200)
        self.max_contracts = max_contracts
        self.max_quotes = max_quotes_per_contract

    # -- updates -----------------------------------------------------------
    def upsert(self, c: KalshiContract) -> KalshiContract:
        prev = self.contracts.get(c.ticker)
        if prev is not None and prev.fetched_ms > c.fetched_ms:
            return prev  # never let an older response overwrite a newer one
        # A settled/closed status never regresses to an earlier lifecycle stage
        if prev is not None and _status_rank(c.status) < _status_rank(prev.status):
            c.status = prev.status
            c.result = c.result or prev.result
            c.expiration_value = c.expiration_value or prev.expiration_value
        # The strike of a contract is fixed once published.
        if prev is not None and prev.strike is not None and c.strike is None:
            c.strike = prev.strike
        self.contracts[c.ticker] = c
        self.contracts.move_to_end(c.ticker)
        while len(self.contracts) > self.max_contracts:
            old, _ = self.contracts.popitem(last=False)
            self.quotes.pop(old, None)
            self.books.pop(old, None)
        return c

    def update_markets(self, markets: list[dict[str, Any]], now: int | None = None) -> dict[str, Any] | None:
        """Ingest a market listing; choose the active window; detect rollover.

        Returns a rollover event dict when the active contract changed.
        """
        now = now if now is not None else now_ms()
        parsed = [c for c in (KalshiContract.from_api(m, now) for m in markets) if c is not None]
        parsed = [c for c in parsed if c.ticker.startswith(SERIES_TICKER)]
        for c in parsed:
            self.upsert(c)
        return self.select_active(now)

    def select_active(self, now: int | None = None) -> dict[str, Any] | None:
        now = now if now is not None else now_ms()
        candidates = [c for c in self.contracts.values() if c.is_tradeable_window(now)]
        chosen: KalshiContract | None = None
        if candidates:
            chosen = max(candidates, key=lambda c: c.open_ms or 0)
        else:
            upcoming = [
                c
                for c in self.contracts.values()
                if c.open_ms is not None and c.open_ms > now and c.status in ("initialized", "active", "")
            ]
            if upcoming:
                chosen = min(upcoming, key=lambda c: c.open_ms or 0)
        new_ticker = chosen.ticker if chosen else None
        if new_ticker != self.active_ticker:
            event = {"from": self.active_ticker, "to": new_ticker, "t": now}
            self.active_ticker = new_ticker
            if event["from"] is not None or new_ticker is not None:
                self.rollovers.append(event)
            return event
        return None

    def record_quote(self, c: KalshiContract, t_ms: int | None = None) -> None:
        t_ms = t_ms if t_ms is not None else c.fetched_ms
        q = self.quotes.setdefault(c.ticker, deque(maxlen=self.max_quotes))
        point = QuotePoint(t_ms, c.yes_bid, c.yes_ask, c.no_bid, c.no_ask, c.last_price, c.volume)
        if q and q[-1].t_ms >= t_ms:
            return  # out-of-order or duplicate poll — keep history monotonic
        q.append(point)

    def record_book(self, ticker: str, book: BookSnapshot) -> None:
        prev = self.books.get(ticker)
        if prev is not None and prev.t_ms > book.t_ms:
            return
        self.books[ticker] = book

    # -- reads -------------------------------------------------------------
    @property
    def active(self) -> KalshiContract | None:
        return self.contracts.get(self.active_ticker) if self.active_ticker else None

    def pending_settlement(self, now: int | None = None) -> list[str]:
        """Tickers past close whose official outcome is not final yet."""
        now = now if now is not None else now_ms()
        out = []
        for c in self.contracts.values():
            if c.close_ms is not None and c.close_ms <= now and c.status != "finalized":
                out.append(c.ticker)
        return out[-12:]

    def quote_history(self, ticker: str) -> list[dict[str, Any]]:
        return [q.to_json() for q in self.quotes.get(ticker, ())]

    def ledger(self, now: int | None = None, limit: int = 48) -> list[dict[str, Any]]:
        now = now if now is not None else now_ms()
        closed = [c for c in self.contracts.values() if c.close_ms is not None and c.close_ms <= now]
        closed.sort(key=lambda c: c.close_ms or 0, reverse=True)
        return [c.to_json(now) for c in closed[:limit]]


_STATUS_ORDER = {
    "": 0,
    "initialized": 1,
    "active": 2,
    "inactive": 2,
    "closed": 3,
    "determined": 4,
    "disputed": 4,
    "amended": 5,
    "finalized": 6,
}


def _status_rank(status: str) -> int:
    return _STATUS_ORDER.get(status, 0)
