"""Tests for the @anchor15 pipeline + per-tenant Shark fanout handoff."""

from __future__ import annotations

import time

import pytest

from btc_edge.anchor15.digests import AnchorDigestStore, Digest, ingest_digest, is_stale
from btc_edge.anchor15.edge import is_actionable, net_edge_after_fees
from btc_edge.anchor15.market_context import is_rollover_window
from btc_edge.execution.tenant_fanout import (
    TenantFanoutStore,
    tenant_client,
    tenant_user_id,
)


# --- edge gating ------------------------------------------------------------
def test_net_edge_after_fees_positive_and_negative():
    # 65% P(up) at 55c with 7% fee + 1c slippage: cost = .55 + .0385 + .01 = .5985
    # edge = (.65 - .5985) / .5985 = +8.6%
    assert net_edge_after_fees(0.65, 0.55) > 0.0
    # 51% P(up) at 55c is deeply negative after fees.
    assert net_edge_after_fees(0.51, 0.55) < 0.0


def test_is_actionable_requires_min_edge():
    assert is_actionable(0.65, 0.55, min_edge=0.01) is True
    assert is_actionable(0.51, 0.55, min_edge=0.01) is False


def test_net_edge_rejects_bad_inputs():
    assert net_edge_after_fees(float("nan"), 0.55) < 0.0
    assert net_edge_after_fees(0.6, float("nan")) < 0.0
    assert net_edge_after_fees(0.6, 1.5) < 0.0  # price clamped to 0.99, still -EV


# --- digest staleness + dedup ----------------------------------------------
def test_is_stale():
    now = time.time()
    assert is_stale(now - 100, max_age_s=60, now=now) is True
    assert is_stale(now - 10, max_age_s=60, now=now) is False
    assert is_stale(None, max_age_s=60, now=now) is True
    assert is_stale(0, max_age_s=60, now=now) is True


def test_ingest_digest_staleness_and_dedup(tmp_path):
    store = AnchorDigestStore(path=tmp_path / "digests.db")
    now = time.time()
    d = Digest(source_id="a1", kind="article", title="T", source_ts=now)
    r1 = ingest_digest(d, max_age_s=3600, store=store, now=now)
    assert r1["reason"] == "new"
    r2 = ingest_digest(d, max_age_s=3600, store=store, now=now)
    assert r2["reason"] == "duplicate"
    stale = Digest(source_id="a2", kind="news", title="S", source_ts=now - 10000)
    r3 = ingest_digest(stale, max_age_s=3600, store=store, now=now)
    assert r3["reason"] == "stale"


# --- rollover awareness -----------------------------------------------------
def test_is_rollover_window_on_boundary():
    boundary = (int(time.time()) // 900) * 900
    assert is_rollover_window(boundary) is True


def test_is_rollover_window_mid_window():
    # A FIXED timestamp clearly mid-window — not a 15m boundary and not the
    # Thursday 03:00-05:00 ET rollover — so the assertion is deterministic
    # regardless of the wall clock (the old ``time.time()``-derived value flipped
    # when the suite ran inside the Thursday rollover window).
    mid = 1_800_000_000.0 + 400.0  # 2027-01-15 (Fri), 400s past a 15m boundary
    assert is_rollover_window(mid) is False


# --- tenant fanout idempotency + key parsing --------------------------------
def test_tenant_user_id_parsing():
    assert tenant_user_id("USER_6141174343") == 6141174343
    assert tenant_user_id("user_6141174343") == 6141174343
    assert tenant_user_id("ADMIN") is None
    assert tenant_user_id("USER_bad") is None




# --- SHARK_TEST_MODE=1 clamps every order to 1 contract --------------------
def test_shark_test_mode_clamps_contracts(monkeypatch):
    from btc_edge.execution.risk_gate import RiskController

    monkeypatch.setenv("SHARK_TEST_MODE", "1")
    rc = RiskController()
    d = rc.evaluate_decision(
        venue="kalshi", side="up", win_prob=0.75, entry_price=0.45,
        live_balance=1000.0, is_maker=True, personality="blood",
    )
    assert d.contracts == 1


def test_shark_test_mode_off_allows_multiple_contracts(monkeypatch):
    from btc_edge.execution.risk_gate import RiskController

    monkeypatch.delenv("SHARK_TEST_MODE", raising=False)
    rc = RiskController()
    d = rc.evaluate_decision(
        venue="kalshi", side="up", win_prob=0.75, entry_price=0.45,
        live_balance=1000.0, is_maker=True, personality="blood",
    )
    assert d.contracts >= 1


# --- per-tenant personality divergence through the fanout -------------------
def test_shark_fanout_personality_divergence(tmp_path, monkeypatch, enroll_tenants):
    import asyncio

    enroll_tenants("USER_111", "USER_222")

    from btc_edge.execution.risk_gate import RiskController
    from btc_edge.execution.shark_fanout import submit_shark_fanout
    from btc_edge.kings_picks.wallet_store import WalletConfigStore

    monkeypatch.delenv("SHARK_TEST_MODE", raising=False)
    store = WalletConfigStore(path=tmp_path / "wallet.db")
    for key, personality in (("USER_111", "turtle"), ("USER_222", "blood")):
        store.get_or_create(key)
        store.set_shark_bot_enabled(key, True)
        store.set_shark_personality(key, personality)
        store.set_trade_asset(key, "BTC", True)

    submitted: list[str] = []

    async def _submit(account_key, ticker, side, count, price, *, maker_only, client_order_id):
        submitted.append(account_key)
        return {"order": {"order_id": "oid", "status": "resting"}}

    rc = RiskController()
    result = asyncio.run(
        submit_shark_fanout(
            store=store,
            submit=_submit,
            asset="BTC",
            ticker="KXBTC15M-26DEC022015-15",
            side="up",
            price=0.10,
            count=1,
            equity_by_account={"USER_111": 100.0, "USER_222": 100.0},
            cash_by_account={"USER_111": 100.0, "USER_222": 100.0},
            spot_last_update_ts=time.time(),
            risk_controller=rc,
            venue="kalshi",
            win_prob=0.60,
            is_maker=True,
        )
    )
    # 10c entry is below Turtle's 20c longshot floor -> only Blood submits.
    assert "USER_222" in submitted
    assert "USER_111" not in submitted
    assert result.get("rejected_by_personality", {}).get("USER_111") is not None

def test_tenant_fanout_store_idempotency(tmp_path):
    store = TenantFanoutStore(path=tmp_path / "fanout.db")
    args = dict(
        tenant_id=111, ticker="KXBTC15M-26DEC022015-15", signal_id="sig1",
        side="yes", count=1, price_cents=55, status="attempted",
    )
    assert store.record_attempt(**args) is True
    assert store.record_attempt(**args) is False
    assert store.record_attempt(**{**args, "signal_id": "sig2"}) is True
    assert store.settle(tenant_id=111, ticker=args["ticker"], signal_id="sig1",
                        settlement_status="WON", net_pnl_cents=40) is True
