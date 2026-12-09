"""Shared builders for the order-engine / reconciliation tests (no pytest fixtures)."""
from __future__ import annotations

from pathlib import Path
from typing import Any

from btc_edge.features.strike_anchor import AnchorSource, ResolutionMode, StrikeAnchor
from btc_edge.lanes.whale_shark.audit_jsonl import AuditLog
from btc_edge.lanes.whale_shark.circuit_breakers import WhaleSharkCircuitBreakers
from btc_edge.lanes.whale_shark.config import WhaleSharkConfig
from btc_edge.lanes.whale_shark.execution_adapter import WhaleSharkExecutionAdapter
from btc_edge.lanes.whale_shark.guards import WhaleSharkGuards
from btc_edge.lanes.whale_shark.idempotency import IdempotencyStore
from btc_edge.lanes.whale_shark.ledger import WhaleSharkLedger
from btc_edge.lanes.whale_shark.order_engine import WhaleSharkOrderEngine
from btc_edge.lanes.whale_shark.research.edges.base import EdgeAvailability, EdgeSignal
from btc_edge.lanes.whale_shark.state_machine import PositionStateStore

NOW = 1_700_000_000.0
BALANCE = 1000.0


class StubEdge:
    """Always trades ``side`` at the row's ``market_mid`` (a YES-price mid)."""

    def __init__(self, side: str | None = "yes", is_maker: bool = False) -> None:
        self.name = "stub_edge"
        self.side = side
        self.is_maker = is_maker

    def availability(self) -> EdgeAvailability:
        return EdgeAvailability(available=True)

    def generate(self, rows: list[dict[str, Any]]) -> list[EdgeSignal]:
        r = rows[0]
        return [EdgeSignal(int(r["window_id"]), "BTC", float(r["ts"]), self.side,
                           float(r["market_mid"]), outcome=0, is_maker=self.is_maker)]


class BoomEdge(StubEdge):
    def generate(self, rows: list[dict[str, Any]]) -> list[EdgeSignal]:
        raise RuntimeError("edge exploded")


class FakeFeeds:
    def __init__(self, fresh: bool = True) -> None:
        self.fresh = fresh

    def feeds_fresh(self, now: float | None = None) -> bool:
        return self.fresh


def row(window_id: int = 1, mid: float = 0.50) -> dict[str, Any]:
    return {"window_id": window_id, "ts": NOW, "market_mid": mid, "asset": "BTC",
            "ticker": f"KXBTC15M-T{window_id}"}


def locked_anchor(window_id: int = 1, price: float = 60000.0) -> StrikeAnchor:
    return StrikeAnchor(
        window_id=f"KXBTC15M:{window_id}", t0=NOW, anchor_price=price, anchor_ts=NOW,
        source=AnchorSource.EXACT_TICK, resolution_mode=ResolutionMode.LOCKED,
        resolved_at=NOW, is_locked=True,
    )


def pending_anchor(window_id: int = 1) -> StrikeAnchor:
    return StrikeAnchor(
        window_id=f"KXBTC15M:{window_id}", t0=NOW, anchor_price=None, anchor_ts=None,
        source=None, resolution_mode=ResolutionMode.PENDING, resolved_at=NOW,
    )


class Rig:
    """One fully-wired engine over throwaway SQLite/JSONL files."""

    def __init__(self, tmp: Path, *, edge: Any | None = None, feeds: Any | None = None,
                 order_lookup: Any | None = None, min_net_edge_cents: float = 0.0,
                 config: WhaleSharkConfig | None = None) -> None:
        self.tmp = tmp
        self.config = config or WhaleSharkConfig(paper_mode=True)
        self.ledger = WhaleSharkLedger(tmp / "ledger.db")
        self.idem = IdempotencyStore(tmp / "idem.db")
        self.state = PositionStateStore(tmp / "state.db")
        self.audit = AuditLog(tmp / "audit.jsonl", fsync=False)
        self.feeds = feeds if feeds is not None else FakeFeeds(True)
        self.guards = WhaleSharkGuards(self.config)
        self.breakers = WhaleSharkCircuitBreakers(self.config, self.guards, state_store=self.state)
        self.adapter = WhaleSharkExecutionAdapter(self.config, ledger=self.ledger)
        self.engine = WhaleSharkOrderEngine(
            self.config, adapter=self.adapter, guards=self.guards, edge=edge or StubEdge(),
            breakers=self.breakers, idempotency=self.idem, state_store=self.state,
            audit=self.audit, live_feeds=self.feeds, order_lookup=order_lookup,
            min_net_edge_cents=min_net_edge_cents,
        )

    async def go(self, window_id: int = 1, *, mid: float = 0.50, gross: float | None = 10.0,
                 anchor: Any | None = "default", now: float = NOW) -> dict[str, Any]:
        anc = locked_anchor(window_id) if anchor == "default" else anchor
        return await self.engine.handle_window(
            row(window_id, mid), wallet_balance=BALANCE, gross_edge_cents=gross,
            anchor=anc, now=now,
        )

    def events(self) -> list[str]:
        return [r["event"] for r in self.audit.read_all()]

    def close(self) -> None:
        self.ledger.close()
        self.idem.close()
        self.state.close()
