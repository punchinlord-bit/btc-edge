"""Verification (b): paper_mode=True PHYSICALLY blocks live Kalshi order calls."""
from __future__ import annotations

import asyncio

import pytest

from btc_edge.lanes.whale_shark.config import WhaleSharkConfig
from btc_edge.lanes.whale_shark.execution_adapter import (
    LiveExecutionBlocked,
    WhaleSharkExecutionAdapter,
    WhaleSharkOrder,
)
from btc_edge.lanes.whale_shark.lane_status import LaneStatus
from btc_edge.lanes.whale_shark.ledger import WhaleSharkLedger


class _ExplodingKalshiClient:
    """Any call to place_order means the paper guard FAILED — blow up loudly."""

    def __init__(self) -> None:
        self.called = False

    async def place_order(self, **kwargs):  # noqa: ANN003
        self.called = True
        raise AssertionError("LIVE place_order was reached under paper mode!")


def _adapter(tmp_path, *, lane_status, paper_mode, client):
    cfg = WhaleSharkConfig(lane_status=lane_status, paper_mode=paper_mode)
    ledger = WhaleSharkLedger(path=tmp_path / "ws_ledger.db")
    return WhaleSharkExecutionAdapter(cfg, ledger=ledger, kalshi_client=client)


def _order():
    # Marketable taker (lifts the real 60c ask) so the paper path books a fill;
    # a non-crossing post-only maker now RESTS until the book touches it.
    return WhaleSharkOrder(
        ticker="KXBTC15M-TEST", asset="BTC", side="yes", contracts=3,
        limit_price_cents=60, post_only=False,
        book_snapshot={"best_bid": 54, "best_ask": 60},
    )


def test_paper_mode_blocks_live_and_records_paper(tmp_path):
    client = _ExplodingKalshiClient()
    adapter = _adapter(tmp_path, lane_status=LaneStatus.UNDER_DEVELOPMENT, paper_mode=True, client=client)
    res = asyncio.run(adapter.submit(_order()))
    assert client.called is False, "paper mode must NEVER reach the live client"
    assert res["is_paper"] is True
    assert res["mode"] == "paper"
    # And a paper row was recorded (is_paper tagged).
    assert adapter.ledger.paper_stats()["n"] == 1
    assert adapter.ledger.live_stats()["n"] == 0


def test_lane_status_not_live_blocks_even_if_paper_false(tmp_path):
    """Both conditions required: paper_mode=False but PAPER_TESTING still blocks live."""
    client = _ExplodingKalshiClient()
    adapter = _adapter(tmp_path, lane_status=LaneStatus.PAPER_TESTING, paper_mode=False, client=client)
    res = asyncio.run(adapter.submit(_order()))
    assert client.called is False
    assert res["is_paper"] is True


def test_live_submit_tripwire_raises_under_paper(tmp_path):
    """Directly calling _live_submit under paper mode raises (not a silent pass)."""
    client = _ExplodingKalshiClient()
    adapter = _adapter(tmp_path, lane_status=LaneStatus.UNDER_DEVELOPMENT, paper_mode=True, client=client)
    with pytest.raises(LiveExecutionBlocked):
        asyncio.run(adapter._live_submit(_order()))
    assert client.called is False


def test_live_submit_without_client_fails_closed(tmp_path):
    """kalshi_client=None is allowed in paper mode; a live submit fails closed."""
    cfg = WhaleSharkConfig(lane_status=LaneStatus.LIVE, paper_mode=False)
    ledger = WhaleSharkLedger(path=tmp_path / "ws_ledger.db")
    adapter = WhaleSharkExecutionAdapter(cfg, ledger=ledger, kalshi_client=None)
    with pytest.raises(LiveExecutionBlocked):
        asyncio.run(adapter._live_submit(_order()))


def test_live_path_reachable_only_when_live_and_not_paper(tmp_path):
    """Sanity: with LIVE + paper_mode=False + a real-ish client, live path is taken."""
    calls = {}

    class _OkClient:
        async def place_order(self, **kwargs):  # noqa: ANN003
            calls.update(kwargs)
            return {"order": {"order_id": "ok-1", "status": "executed", "filled_count": 3}}

    cfg = WhaleSharkConfig(lane_status=LaneStatus.LIVE, paper_mode=False)
    ledger = WhaleSharkLedger(path=tmp_path / "ws_ledger.db")
    adapter = WhaleSharkExecutionAdapter(
        cfg, ledger=ledger, kalshi_client=_OkClient(), lease_path=tmp_path / "locks.db"
    )
    res = asyncio.run(adapter.submit(_order()))
    assert res["is_paper"] is False
    assert res["mode"] == "live"
    assert calls.get("lane") == "whale_shark"
    assert adapter.ledger.live_stats()["n"] == 1


# --- Shared cross-lane directional lease on the LIVE submit path ------------------

class _CountingClient:
    def __init__(self, filled: int = 3) -> None:
        self.calls = 0
        self.filled = filled

    async def place_order(self, **kwargs):  # noqa: ANN003
        self.calls += 1
        return {"order": {"order_id": f"o-{self.calls}", "status": "executed",
                          "fill_count_fp": f"{self.filled}.00"}}


def _live_adapter(tmp_path, client):
    cfg = WhaleSharkConfig(lane_status=LaneStatus.LIVE, paper_mode=False)
    ledger = WhaleSharkLedger(path=tmp_path / "ws_ledger.db")
    return WhaleSharkExecutionAdapter(
        cfg, ledger=ledger, kalshi_client=client, lease_path=tmp_path / "locks.db"
    )


def test_live_submit_blocked_by_opposite_side_lease_of_other_lane(tmp_path):
    from btc_edge.execution.exposure_lock import LANE_KINGS, acquire_directional_lease

    owner, _ = acquire_directional_lease(
        "ADMIN", "KXBTC15M-TEST", "no", LANE_KINGS, path=tmp_path / "locks.db"
    )
    assert owner
    client = _CountingClient()
    res = asyncio.run(_live_adapter(tmp_path, client).submit(_order()))  # side=yes
    assert res["status"] == "skipped"
    assert res["skip_reason"].startswith("SKIP:")
    assert client.calls == 0


def test_live_fill_holds_lease_and_records_fp_fill(tmp_path):
    from btc_edge.execution.exposure_lock import directional_leases

    client = _CountingClient(filled=3)
    res = asyncio.run(_live_adapter(tmp_path, client).submit(_order()))
    assert res["mode"] == "live" and res["filled_contracts"] == 3
    rows = directional_leases("ADMIN", "KXBTC15M-TEST", path=tmp_path / "locks.db")
    assert len(rows) == 1 and rows[0]["owner_lane"] == "whale_shark"


def test_paper_submit_never_touches_lease_store(tmp_path):
    from btc_edge.execution.exposure_lock import LANE_KINGS, acquire_directional_lease

    acquire_directional_lease(
        "ADMIN", "KXBTC15M-TEST", "no", LANE_KINGS, path=tmp_path / "locks.db"
    )
    cfg = WhaleSharkConfig(lane_status=LaneStatus.LIVE, paper_mode=True)
    adapter = WhaleSharkExecutionAdapter(
        cfg, ledger=WhaleSharkLedger(path=tmp_path / "l.db"),
        kalshi_client=_ExplodingKalshiClient(), lease_path=tmp_path / "locks.db",
    )
    res = asyncio.run(adapter.submit(_order()))
    assert res["is_paper"] is True  # paper path: no lease check, no live call
