"""ROUGH_SEAS — autonomous volatility detector, pause warning, and admin endpoints.

Covers Part 1 (hysteresis-gated autonomous detection), Part 2 (debounced
pirate-themed paid-member warning), Part 3 (admin GET/POST + UI), plus the two
regression guards (Quartermaster ``PROFIT_LOCK_TP`` exit recording and the admin
copy-toggle suppression).
"""

from __future__ import annotations

from types import SimpleNamespace

from btc_edge.squid.rough_seas import (
    RoughSeasDetector,
    RoughSeasWarningGate,
    compute_rough_seas_score,
    format_rough_seas_warning,
    reset_rough_seas_state,
)


# --- Part 1: scoring ---------------------------------------------------------
def test_rough_seas_score_bounded_and_responsive():
    calm = compute_rough_seas_score(reversals=0, flip_count=0, spread_cents=1.0,
                                    book_gaps=0, reject_rate=0.0,
                                    recent_loss_cents=0.0, loss_spike_cents=0.0)
    rough = compute_rough_seas_score(reversals=6, flip_count=4, spread_cents=12.0,
                                     book_gaps=4, reject_rate=1.0,
                                     recent_loss_cents=500.0, loss_spike_cents=300.0)
    assert calm < 0.35
    assert rough >= 0.9
    assert 0.0 <= rough <= 1.0


def test_rough_seas_score_never_exceeds_one():
    s = compute_rough_seas_score(reversals=10_000, flip_count=10_000, spread_cents=10_000,
                                 book_gaps=10_000, reject_rate=99.0,
                                 recent_loss_cents=1e12, loss_spike_cents=1e12)
    assert s <= 1.0


# --- Part 1: hysteresis ------------------------------------------------------
def test_detector_enters_only_on_sustained_breach():
    d = RoughSeasDetector(enter_hold_sec=60.0)
    assert d.observe(ts=0.0, score=0.9) == ""
    assert not d.active
    assert d.observe(ts=60.0, score=0.9) == "entered"
    assert d.active
    assert d.episode == 1


def test_detector_ignores_a_single_spike_then_recovers():
    d = RoughSeasDetector(enter_hold_sec=60.0)
    assert d.observe(ts=0.0, score=0.9) == ""
    # Spike clears before the hold window -> breach counter resets, no flap.
    assert d.observe(ts=10.0, score=0.1) == ""
    assert not d.active
    assert d.observe(ts=20.0, score=0.9) == ""
    assert d.observe(ts=80.0, score=0.9) == "entered"  # 20->80 = 60s sustained
    assert d.active


def test_detector_exits_only_after_sustained_calm_and_cooldown():
    d = RoughSeasDetector(enter_hold_sec=60.0, clear_hold_sec=60.0, cooldown_sec=300.0)
    # Enter on sustained breach (0 -> 60 = 60s hold).
    assert d.observe(ts=0.0, score=0.9) == ""
    assert d.observe(ts=60.0, score=0.9) == "entered"  # entered_at = 60
    assert d.active
    # Calm inside the cooldown window (until ts=360) must NOT clear (no flap).
    assert d.observe(ts=100.0, score=0.1) == ""
    assert d.observe(ts=300.0, score=0.1) == ""
    assert d.active
    # After cooldown + sustained calm (clear_hold_sec=60), it clears.
    assert d.observe(ts=360.0, score=0.1) == ""
    assert d.observe(ts=420.0, score=0.1) == "exited"
    assert not d.active


# --- Part 2: pirate warning + dedup -----------------------------------------
def test_warning_is_pirate_and_tells_members_to_pause():
    text = format_rough_seas_warning(trigger="autonomous", score=0.8)
    assert "ROUGH SEAS" in text
    assert "PAUSE YOUR WALLETS" in text
    assert "Kalshi" in text
    assert "autonomous" in text


def test_warning_gate_fires_once_per_episode():
    g = RoughSeasWarningGate(cooldown_sec=300.0)
    assert g.should_fire(active=True, now=100.0) is True
    assert g.should_fire(active=True, now=101.0) is False  # still active, no re-fire
    assert g.should_fire(active=True, now=102.0) is False
    # Re-entry within cooldown does NOT re-fire.
    assert g.should_fire(active=False, now=200.0) is False
    assert g.should_fire(active=True, now=201.0) is False
    # A fresh episode after the cooldown fires again.
    assert g.should_fire(active=False, now=600.0) is False
    assert g.should_fire(active=True, now=601.0) is True



# --- Part 3: admin endpoints + UI --------------------------------------------
def test_rough_seas_endpoints_enforce_auth_and_toggle(monkeypatch, tmp_path):
    monkeypatch.setenv("DASHBOARD_API_KEY", "test-secret")
    monkeypatch.setenv("ROUGH_SEAS_PATH", str(tmp_path / "rough_seas_mode.json"))
    monkeypatch.delenv("ROUGH_SEAS_MODE", raising=False)
    reset_rough_seas_state()
    from fastapi.testclient import TestClient

    from btc_edge.web.app import app

    client = TestClient(app)
    # No key -> 401; wrong key -> 401.
    assert client.get("/api/admin/rough-seas").status_code == 401
    assert client.get("/api/admin/rough-seas", headers={"X-API-Key": "wrong"}).status_code == 401
    # Correct key -> 200, default inactive + no override.
    r = client.get("/api/admin/rough-seas", headers={"X-API-Key": "test-secret"})
    assert r.status_code == 200
    body = r.json()
    assert body["active"] is False
    assert body["override"] is None
    assert body["trigger"] == "none"
    # POST ON -> active + admin override, persisted across GET.
    r = client.post("/api/admin/rough-seas", headers={"X-API-Key": "test-secret"},
                    json={"enabled": True})
    assert r.status_code == 200
    assert r.json()["active"] is True
    assert r.json()["override"] is True
    assert client.get("/api/admin/rough-seas",
                      headers={"X-API-Key": "test-secret"}).json()["active"] is True
    # POST OFF -> inactive.
    r = client.post("/api/admin/rough-seas", headers={"X-API-Key": "test-secret"},
                    json={"enabled": False})
    assert r.status_code == 200
    assert r.json()["active"] is False
    assert r.json()["override"] is False
    # Clear override back to auto.
    r = client.post("/api/admin/rough-seas", headers={"X-API-Key": "test-secret"},
                    json={"enabled": None})
    assert r.json()["override"] is None


def test_dashboard_html_contains_rough_seas_toggle():
    from pathlib import Path

    html = Path("src/btc_edge/web/templates/index.html").read_text(encoding="utf-8")
    assert "roughSeasToggle" in html
    assert "ROUGH SEAS MODE" in html
    assert "roughSeasBadge" in html
    assert "/api/admin/rough-seas" in html


# --- Part 4: regression guards -----------------------------------------------
def test_quartermaster_profit_lock_exit_regression():
    """Quartermaster PROFIT_LOCK_TP exit recording + entry basis remains intact."""
    import asyncio

    from btc_edge.quartermaster.models import (
        DecisionKind,
        PositionRecord,
        QuartermasterState,
        WalletQuartermasterConfig,
    )
    from btc_edge.quartermaster.supervisor import Quartermaster

    class _CfgStore:
        def __init__(self, cfg):
            self._cfg = cfg

        def get(self, wallet_id):
            return self._cfg

    class _Store:
        def __init__(self):
            self.orders = []

        async def list_open_positions(self, wallet_id):
            return []

        def record_order(self, order):
            self.orders.append(order)
            return order

        def get_order_by_client_id(self, client_order_id):
            # Matches QuartermasterStateStore: exit-cid idempotency lookup.
            for o in getattr(self, 'orders', []):
                if getattr(o, 'client_order_id', None) == client_order_id:
                    return o
            return None

        def upsert_position(self, pos):
            return pos

    class _Kalshi:
        async def place_order(self, **kw):
            return {"order": {"order_id": "o1", "status": "executed",
                              "filled_count": kw.get("count", 0)}}

        async def cancel_order(self, order_id, ticker=None):
            return {}

    book = SimpleNamespace(best_bid=0.91, best_ask=0.92)

    async def book_source(ticker):
        return book, 10000

    store = _Store()
    cfg = WalletQuartermasterConfig(
        wallet_id="W", enabled=True, early_profit_lock_enabled=True,
        dead_money_bailout_enabled=False, early_take_profit_cents=90,
        bailout_min_hold_sec=0,
    )
    qm = Quartermaster(
        config_store=_CfgStore(cfg), state_store=store, kalshi_client=_Kalshi(),
        book_source=book_source, now_ms_fn=lambda: 10000,
        poll_interval_sec=0.01, book_staleness_ms=3000,
    )
    pos = PositionRecord(
        signal_id="s1", wallet_id="W", ticker="T", side="yes",
        state=QuartermasterState.ACTIVE_MANAGED, requested_qty=10, filled_qty=10,
        avg_entry_cents=50, filled_at_ms=1000, last_updated_ms=1000,
    )
    d = asyncio.run(qm._supervise_one(pos, cfg))
    assert d is not None and d.kind == DecisionKind.PROFIT_EXIT
    sells = [o for o in store.orders if o.action == "sell"]
    assert len(sells) == 1
    assert sells[0].reason_code == "PROFIT_LOCK_TP"
    assert sells[0].entry_price_cents == 50


def test_admin_copy_toggle_suppression_regression(monkeypatch):
    """The admin (source) account still renders NO Kraken copy controls."""
    from btc_edge.kings_picks import personal_dm_console as console
    from btc_edge.kings_picks.wallet_store import ADMIN_ACCOUNT_KEY, KAIDONNO_ACCOUNT_KEY

    admin_labels = [
        b["text"] for row in console.console_keyboard(ADMIN_ACCOUNT_KEY)["inline_keyboard"]
        for b in row
    ]
    member_labels = [
        b["text"] for row in console.console_keyboard(KAIDONNO_ACCOUNT_KEY)["inline_keyboard"]
        for b in row
    ]
    assert not any("Kraken Copy Bot" in label for label in admin_labels)
    assert any("Kraken Copy Bot" in label for label in member_labels)
