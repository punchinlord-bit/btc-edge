"""Wave 2 (P1-8): shared per-(wallet, ticker) directional exposure lock.

The lock store is the REAL ``StateCoordinator`` on a temp SQLite file; the lane
entry points are the REAL ``tenant_submit`` (Kraken/Shark tenant wallets), the
REAL Kings wallet executor submit (``KaidonnoWalletExecutor`` / ``USER_*``), the
REAL Kings ADMIN ``_submit_primary`` refusal path and the REAL Shark maker-entry
wrapper. Only the Kalshi exchange clients are test doubles.
"""
from __future__ import annotations

import asyncio
import os
import sqlite3
import time
import types
from pathlib import Path
from typing import Any

import pytest

from btc_edge.execution import exposure_lock as el
from btc_edge.execution.exposure_lock import (
    LANE_KINGS,
    LANE_KRAKEN,
    LANE_SHARK,
    PAPER_LEASE_TOKEN,
    SKIP_DIRECTIONAL_LOCK_UNAVAILABLE,
    SKIP_OPPOSITE_SIDE_LOCK,
    SKIP_SAME_SIDE_OTHER_LANE,
    StateCoordinator,
    acquire_directional_lease,
    directional_leases,
    directional_ttl_for,
    is_confirmed_rejection,
    order_confirmed_unfilled,
    release_directional_lease_if_unfilled,
)

T15 = "KXBTC15M-26DEC111215-15"
T1H = "KXBTCD-26DEC1112-T95000"


@pytest.fixture(autouse=True)
def _tenants_enrolled_in_tree(enroll_tenants):
    """``USER_42`` / ``USER_43`` model active, wallet-verified paying members, so
    these lease tests exercise the lease logic behind the tenant-tree gate."""
    enroll_tenants("USER_42", "USER_43", tier="tier_2_automation")


@pytest.fixture()
def lockdb(tmp_path, monkeypatch):
    """Every default ``StateCoordinator()`` resolves to ``tmp/data/state_locks.db``."""
    monkeypatch.chdir(tmp_path)
    # conftest redirects the default to an isolated file; pin it back to the
    # RELATIVE production layout so this test still exercises ``data/state_locks.db``
    # (resolved under the chdir'd tmp_path, never the real repo).
    from btc_edge.execution import exposure_lock

    monkeypatch.setattr(exposure_lock, "DEFAULT_LOCK_DB", Path("data/state_locks.db"))
    return tmp_path / "data" / "state_locks.db"


def _acq(wallet, ticker, side, lane, **kw):
    return acquire_directional_lease(wallet, ticker, side, lane, **kw)


# --- core policy ---------------------------------------------------------------


@pytest.mark.parametrize("blocked_lane", [LANE_KRAKEN, LANE_KINGS])
def test_shark_yes_blocks_opposite_no_from_other_lanes(lockdb, blocked_lane):
    tok, why = _acq("ADMIN", T15, "up", LANE_SHARK)
    assert tok and why == ""
    tok2, why2 = _acq("ADMIN", T15, "no", blocked_lane)
    assert tok2 is None and why2 == SKIP_OPPOSITE_SIDE_LOCK


@pytest.mark.parametrize("first_lane", [LANE_KINGS, LANE_KRAKEN])
def test_whale_or_kraken_first_blocks_shark_opposite(lockdb, first_lane):
    assert _acq("ADMIN", T15, "no", first_lane)[0]
    assert _acq("ADMIN", T15, "yes", LANE_SHARK) == (None, SKIP_OPPOSITE_SIDE_LOCK)


def test_different_wallets_never_block_each_other(lockdb):
    assert _acq("ADMIN", T15, "yes", LANE_SHARK)[0]
    assert _acq("PARTNER", T15, "no", LANE_KINGS)[0]
    assert _acq("USER_42", T15, "no", LANE_KRAKEN)[0]
    assert _acq("USER_43", T15, "yes", LANE_KRAKEN)[0]


def test_same_side_cross_lane_policy(lockdb):
    assert _acq("ADMIN", T15, "yes", LANE_SHARK)[0]
    # Kings may stack on a same-side Shark leg (whale priority).
    assert _acq("ADMIN", T15, "yes", LANE_KINGS)[0]
    # Kraken may not stack on another lane's same-side leg.
    assert _acq("ADMIN", T15, "yes", LANE_KRAKEN) == (None, SKIP_SAME_SIDE_OTHER_LANE)
    assert _acq("PARTNER", T15, "yes", LANE_KINGS)[0]
    assert _acq("PARTNER", T15, "yes", LANE_SHARK) == (None, SKIP_SAME_SIDE_OTHER_LANE)


def test_same_lane_same_side_scale_in_allowed(lockdb):
    a, _ = _acq("ADMIN", T15, "yes", LANE_SHARK)
    b, _ = _acq("ADMIN", T15, "up", LANE_SHARK)
    assert a and b and a != b
    assert len(directional_leases("ADMIN", T15)) == 2


def test_same_lane_opposite_blocked_unless_verified_flip(lockdb):
    assert _acq("ADMIN", T15, "yes", LANE_KINGS)[0]
    assert _acq("ADMIN", T15, "no", LANE_KINGS) == (None, SKIP_OPPOSITE_SIDE_LOCK)
    tok, _ = _acq("ADMIN", T15, "no", LANE_KINGS, flip=True)
    assert tok
    sides = {r["side"] for r in directional_leases("ADMIN", T15)}
    assert sides == {"no"}  # own pre-flip leg replaced


def test_flip_never_overrides_another_lanes_opposite_leg(lockdb):
    assert _acq("ADMIN", T15, "yes", LANE_SHARK)[0]
    assert _acq("ADMIN", T15, "no", LANE_KINGS, flip=True) == (None, SKIP_OPPOSITE_SIDE_LOCK)


def test_paper_never_blocks_live_and_never_writes(lockdb):
    tok, why = _acq("ADMIN", T15, "no", el.LANE_WHALE_SHARK, paper=True)
    assert tok == PAPER_LEASE_TOKEN and why == ""
    assert directional_leases("ADMIN", T15) == []
    assert _acq("ADMIN", T15, "yes", LANE_SHARK)[0]  # live is unaffected
    # ...and a live lease never blocks paper either.
    assert _acq("ADMIN", T15, "no", el.LANE_WHALE_SHARK, paper=True)[0] == PAPER_LEASE_TOKEN
    assert not el.release_directional_lease("ADMIN", T15, PAPER_LEASE_TOKEN)


def test_expired_lease_frees_but_dead_owner_does_not(lockdb):
    coord = StateCoordinator()
    now = time.time()
    with coord.transaction() as conn:
        conn.execute(
            "INSERT INTO directional_leases VALUES (?,?,?,?,?,?,?)",
            ("ADMIN", T15, "yes", LANE_SHARK, "999999999:dead", now + 600, now),
        )
        conn.execute(
            "INSERT INTO directional_leases VALUES (?,?,?,?,?,?,?)",
            ("PARTNER", T15, "yes", LANE_KRAKEN, f"{os.getpid()}:old", now - 1, now - 900),
        )
    # A dead process still owns a POSITION: its lease keeps blocking.
    assert _acq("ADMIN", T15, "no", LANE_KINGS) == (None, SKIP_OPPOSITE_SIDE_LOCK)
    # An expired lease is reclaimed.
    assert _acq("PARTNER", T15, "no", LANE_KINGS)[0]


def test_release_only_drops_own_row(lockdb):
    a, _ = _acq("ADMIN", T15, "yes", LANE_SHARK)
    b, _ = _acq("ADMIN", T15, "yes", LANE_KINGS)
    assert el.release_directional_lease("ADMIN", T15, a)
    assert not el.release_directional_lease("ADMIN", T15, a)
    assert [r["owner"] for r in directional_leases("ADMIN", T15)] == [b]


def test_ttl_covers_market_window():
    assert directional_ttl_for(T15) == 900.0
    assert directional_ttl_for(T1H) == 3600.0


def test_store_failure_fails_closed(tmp_path):
    bad = tmp_path / "is_a_dir.db"
    bad.mkdir()
    assert _acq("ADMIN", T15, "yes", LANE_SHARK, path=bad) == (
        None, SKIP_DIRECTIONAL_LOCK_UNAVAILABLE,
    )


# --- confirmed-zero-fill release rules -------------------------------------------


class _HTTPError(Exception):
    def __init__(self, code: int | None) -> None:
        super().__init__(f"http {code}")
        self.response = types.SimpleNamespace(status_code=code)


@pytest.mark.parametrize(
    "resp, expected",
    [
        ({"order": {"status": "unfilled", "filled_count": 0}}, True),  # IOC no-fill
        ({"order": {"status": "canceled"}}, True),
        ({"order": {"status": "executed", "filled_count": 3}}, False),
        ({"order": {"status": "partially_filled", "filled_count": 1}}, False),
        ({"order": {"status": "resting", "filled_count": 0}}, False),  # may still fill
        ({"order": {"status": ""}}, False),
        (None, False),
    ],
)
def test_order_confirmed_unfilled(resp, expected):
    assert order_confirmed_unfilled(resp) is expected


@pytest.mark.parametrize(
    "exc, expected",
    [
        (_HTTPError(400), True),
        (_HTTPError(422), True),
        (_HTTPError(409), False),  # duplicate id: an order may exist
        (_HTTPError(429), False),
        (_HTTPError(502), False),  # 5xx: may have filled
        (TimeoutError("read timeout"), False),
        (_HTTPError(None), False),
    ],
)
def test_is_confirmed_rejection(exc, expected):
    assert is_confirmed_rejection(exc) is expected


def test_release_if_unfilled_keeps_lease_on_ambiguity(lockdb):
    tok, _ = _acq("ADMIN", T15, "yes", LANE_SHARK)
    assert not release_directional_lease_if_unfilled("ADMIN", T15, tok, exc=_HTTPError(503))
    assert not release_directional_lease_if_unfilled("ADMIN", T15, tok, exc=TimeoutError())
    assert not release_directional_lease_if_unfilled(
        "ADMIN", T15, tok, resp={"order": {"status": "executed", "filled_count": 1}}
    )
    assert len(directional_leases("ADMIN", T15)) == 1
    assert release_directional_lease_if_unfilled(
        "ADMIN", T15, tok, resp={"order": {"status": "unfilled", "filled_count": 0}}
    )
    assert directional_leases("ADMIN", T15) == []


# --- lane wiring: Kraken / Shark tenant path (tenant_submit) ----------------------


class _FakeKalshi:
    """Exchange double: records orders, returns a scripted envelope or raises."""

    def __init__(self, *, filled: int = 2, status: str = "executed", exc: Exception | None = None):
        self.filled, self.status, self.exc = filled, status, exc
        self.orders: list[dict[str, Any]] = []

    def _resp(self) -> dict[str, Any]:
        return {"order": {"order_id": "oid-1", "status": self.status, "filled_count": self.filled}}

    async def submit_guaranteed_order(self, **kw: Any) -> dict[str, Any]:
        self.orders.append(kw)
        if self.exc is not None:
            raise self.exc
        return self._resp()

    async def submit_instant_ioc_entry(self, **kw: Any) -> dict[str, Any]:
        self.orders.append(kw)
        if self.exc is not None:
            raise self.exc
        return self._resp()


def _patch_tenant_client(monkeypatch, client: _FakeKalshi) -> None:
    import btc_edge.execution.tenant_fanout as tf

    monkeypatch.setattr(tf, "tenant_client", lambda uid: (client, ""))


def test_tenant_kraken_blocked_by_kings_opposite_leg(lockdb, monkeypatch):
    from btc_edge.execution.tenant_fanout import tenant_submit

    client = _FakeKalshi()
    _patch_tenant_client(monkeypatch, client)
    assert _acq("USER_42", T15, "no", LANE_KINGS)[0]
    out = asyncio.run(tenant_submit("USER_42", T15, "up", 2, 0.5, owner_lane=LANE_KRAKEN))
    assert out["status"] == "skipped" and out["reason"] == SKIP_OPPOSITE_SIDE_LOCK
    assert client.orders == []
    # A different tenant on the same ticker is unaffected.
    out2 = asyncio.run(tenant_submit("USER_43", T15, "up", 2, 0.5, owner_lane=LANE_KRAKEN))
    assert out2["status"] == "executed" and len(client.orders) == 1


def test_tenant_fill_keeps_lease_and_blocks_kings_opposite(lockdb, monkeypatch):
    from btc_edge.execution.tenant_fanout import tenant_submit

    _patch_tenant_client(monkeypatch, _FakeKalshi(filled=2))
    out = asyncio.run(tenant_submit("USER_42", T15, "yes", 2, 0.5))  # Shark default lane
    assert out["filled_count"] == 2
    held = directional_leases("USER_42", T15)
    assert [(r["side"], r["owner_lane"]) for r in held] == [("yes", LANE_SHARK)]
    assert _acq("USER_42", T15, "no", LANE_KINGS) == (None, SKIP_OPPOSITE_SIDE_LOCK)


def test_tenant_confirmed_unfilled_releases_but_5xx_keeps(lockdb, monkeypatch):
    from btc_edge.execution.tenant_fanout import tenant_submit

    _patch_tenant_client(monkeypatch, _FakeKalshi(filled=0, status="canceled"))
    asyncio.run(tenant_submit("USER_42", T15, "yes", 2, 0.5, owner_lane=LANE_KRAKEN))
    assert directional_leases("USER_42", T15) == []

    _patch_tenant_client(monkeypatch, _FakeKalshi(exc=_HTTPError(502)))
    out = asyncio.run(tenant_submit("USER_42", T15, "yes", 2, 0.5, owner_lane=LANE_KRAKEN))
    assert out["status"] == "error"
    assert len(directional_leases("USER_42", T15)) == 1  # ambiguous -> kept


# --- lane wiring: Kings wallet executor (KAIDONNO / USER_* tenants) ----------------


def _kings_tenant_executor(client: _FakeKalshi, side: str, uid: int = 42):
    from btc_edge.kings_picks.skubycx_wallet import build_skubycx_executor

    ex = build_skubycx_executor(client=client, user_id=uid)

    async def _plan(*_a: Any, **_k: Any) -> dict[str, Any]:
        return {
            "status": "planned", "ticker": T15, "side": side, "contracts": 2,
            "price": 0.55, "wager_usd": 1.10, "alloc_pct": 0.10,
        }

    ex.plan_dunecalls_signal = _plan  # planning is not under test
    return ex


def _run_kings(ex) -> dict[str, Any]:
    sig = types.SimpleNamespace(target_close_ts=None, side="no")
    return asyncio.run(ex.execute_dunecalls_signal(sig, ticker=T15, price=0.55, tier="STANDARD"))


def test_kings_tenant_blocked_by_kraken_opposite_leg(lockdb):
    assert _acq("USER_42", T15, "yes", LANE_KRAKEN)[0]
    client = _FakeKalshi()
    out = _run_kings(_kings_tenant_executor(client, "no"))
    assert out["status"] == "skipped" and out["reason"] == SKIP_OPPOSITE_SIDE_LOCK
    assert client.orders == []
    # The ticker submission lease was released on the refusal path.
    with StateCoordinator().transaction() as conn:
        assert conn.execute("SELECT COUNT(*) FROM ticker_leases").fetchone()[0] == 0


def test_kings_tenant_fill_holds_lease_then_blocks_kraken(lockdb, monkeypatch):
    client = _FakeKalshi(filled=2)
    out = _run_kings(_kings_tenant_executor(client, "no"))
    assert out["status"] == "filled"
    from btc_edge.execution.tenant_fanout import tenant_submit

    _patch_tenant_client(monkeypatch, _FakeKalshi())
    k = asyncio.run(tenant_submit("USER_42", T15, "yes", 1, 0.45, owner_lane=LANE_KRAKEN))
    assert k["reason"] == SKIP_OPPOSITE_SIDE_LOCK


def test_kings_tenant_ioc_unfilled_releases_lease(lockdb):
    out = _run_kings(_kings_tenant_executor(_FakeKalshi(filled=0, status="unfilled"), "no"))
    assert out["status"] == "unfilled"
    assert directional_leases("USER_42", T15) == []


# --- lane wiring: Kings ADMIN primary refusal (dual_executor) ---------------------


def test_kings_admin_primary_refused_when_shark_holds_opposite(lockdb):
    from btc_edge.kings_picks.dual_executor import DualKalshiExecutor

    assert _acq("ADMIN", T15, "yes", LANE_SHARK)[0]
    client = _FakeKalshi()
    ex = DualKalshiExecutor.__new__(DualKalshiExecutor)
    plan = {"_client": client, "ticker": T15, "side": "no", "contracts": 2,
            "price": 0.55, "cash_usd": 50.0}
    out = asyncio.run(ex._submit_primary(plan))
    assert out["status"] == "skipped" and out["reason"] == SKIP_OPPOSITE_SIDE_LOCK
    assert client.orders == []
    with StateCoordinator().transaction() as conn:
        assert conn.execute("SELECT COUNT(*) FROM ticker_leases").fetchone()[0] == 0


# --- lane wiring: Shark ADMIN maker wrapper (trading_loop) -------------------------


def _shark_loop(unlocked_result: dict[str, Any]):
    from btc_edge.execution.trading_loop import TradingLoop

    loop = TradingLoop.__new__(TradingLoop)
    loop._drawdown_guard = types.SimpleNamespace(can_open=lambda venue, asset: (True, ""))
    loop._asset_for_venue = lambda venue: "BTC"
    loop._kalshi_ticker = lambda venue: T15
    loop._is_kalshi_venue = lambda venue: True
    calls: list[Any] = []

    async def _unlocked(venue, d, size):  # the exchange-touching body is the seam
        calls.append(d.side)
        return dict(unlocked_result)

    loop._place_maker_entry_unlocked = _unlocked
    return loop, calls


def test_shark_maker_refused_when_kings_holds_opposite(lockdb):
    assert _acq("ADMIN", T15, "no", LANE_KINGS)[0]
    loop, calls = _shark_loop({"mode": "maker_filled", "price": 0.5, "order_id": "x"})
    d = types.SimpleNamespace(side="up", price=0.5)
    out = asyncio.run(loop._place_maker_entry("kalshi_btc", d, 1.0))
    assert out["skip_reason"] == SKIP_OPPOSITE_SIDE_LOCK and calls == []


def test_shark_maker_fill_holds_lease_and_blocks_kings_opposite(lockdb):
    loop, _ = _shark_loop({"mode": "maker_filled", "price": 0.5, "order_id": "x"})
    d = types.SimpleNamespace(side="up", price=0.5)
    asyncio.run(loop._place_maker_entry("kalshi_btc", d, 1.0))
    assert _acq("ADMIN", T15, "no", LANE_KINGS) == (None, SKIP_OPPOSITE_SIDE_LOCK)


def test_shark_maker_confirmed_unfilled_releases_ambiguous_keeps(lockdb):
    d = types.SimpleNamespace(side="up", price=0.5)
    loop, _ = _shark_loop({"mode": "maker_ttl_canceled", "price": 0.5, "order_id": "x",
                           "confirmed_unfilled": True})
    asyncio.run(loop._place_maker_entry("kalshi_btc", d, 1.0))
    assert directional_leases("ADMIN", T15) == []
    loop, _ = _shark_loop({"mode": "maker_ttl_canceled", "price": 0.5, "order_id": "x",
                           "confirmed_unfilled": False})
    asyncio.run(loop._place_maker_entry("kalshi_btc", d, 1.0))
    assert len(directional_leases("ADMIN", T15)) == 1


def test_lock_table_is_created_alongside_existing_tables(lockdb):
    StateCoordinator()
    conn = sqlite3.connect(lockdb)
    try:
        names = {r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")}
    finally:
        conn.close()
    assert {"ticker_leases", "event_leases", "directional_leases"} <= names
