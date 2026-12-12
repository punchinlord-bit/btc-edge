"""King's Conviction tiers wired into the isolated Whale Shark lane.

Covers config parsing, sizing (multiplier + max_wallet_risk_pct hard cap),
window-source ingress, the strategy loop (Bronze skip, side-mismatch -> UNKNOWN)
and the pirate-talk trade alert. Uses the real lane adapter/guards/ledger in
paper mode; the Kalshi client explodes if a live order is ever attempted.
"""
from __future__ import annotations

import asyncio
import ast
from datetime import datetime, timezone
from pathlib import Path

import pytest

from btc_edge.kings_picks.conviction import (
    CONVICTION_BADGE,
    CONVICTION_TIERS,
    conviction_badge_line,
)
from btc_edge.lanes.whale_shark import alerts
from btc_edge.lanes.whale_shark.config import (
    DEFAULT_CONFIG_PATH,
    WhaleSharkConfig,
    load_config,
)
from btc_edge.lanes.whale_shark.execution_adapter import WhaleSharkExecutionAdapter
from btc_edge.lanes.whale_shark.guards import WhaleSharkGuards
from btc_edge.lanes.whale_shark.lane_status import LaneStatus
from btc_edge.lanes.whale_shark.ledger import WhaleSharkLedger
from btc_edge.lanes.whale_shark.research.edges.base import EdgeAvailability, EdgeSignal
from btc_edge.lanes.whale_shark.sizing import SIZE_OK, size_position
from btc_edge.lanes.whale_shark.strategy_loop import WhaleSharkStrategyLoop
from btc_edge.lanes.whale_shark.window_source import (
    WINDOW_ROW_KEYS,
    WhaleSharkWindowSource,
    window_open_ts,
)

WS_DIR = Path(__file__).resolve().parents[1] / "src" / "btc_edge" / "lanes" / "whale_shark"


# -- helpers ------------------------------------------------------------------
class _SideEdge:
    def __init__(self, side: str | None = "yes") -> None:
        self.name = "conviction_test_edge"
        self.side = side

    def availability(self) -> EdgeAvailability:
        return EdgeAvailability(available=True)

    def generate(self, rows):
        r = rows[0]
        return [EdgeSignal(int(r["window_id"]), "BTC", float(r["ts"]), self.side,
                           float(r["market_mid"]), outcome=0)]


def _cfg(**kw) -> WhaleSharkConfig:
    base = dict(lane_status=LaneStatus.UNDER_DEVELOPMENT, paper_mode=True,
                wallet_risk_pct=2.0)
    base.update(kw)
    return WhaleSharkConfig(**base)


def _loop(tmp_path, cfg: WhaleSharkConfig, side: str | None = "yes"):
    class _Explode:
        async def place_order(self, **k):  # noqa: ANN003
            raise AssertionError("live order reached in paper mode!")

    ledger = WhaleSharkLedger(path=tmp_path / "ws.db")
    adapter = WhaleSharkExecutionAdapter(cfg, ledger=ledger, kalshi_client=_Explode())
    return WhaleSharkStrategyLoop(cfg, adapter=adapter, guards=WhaleSharkGuards(cfg),
                                  edge=_SideEdge(side))


def _row(conviction=None, whale_side="yes"):
    return {"window_id": 1, "asset": "BTC", "ts": 1.0, "market_mid": 0.45, "yes_bid": 0.44, "yes_ask": 0.46,
            "outcome": 0, "ticker": "KXBTC15M-T", "whale_side": whale_side,
            "whale_n": 1, "conviction": conviction}


def _run(loop, row, balance=500.0):
    return asyncio.run(loop.process_window(row, wallet_balance=balance,
                                           gross_edge_cents=8.0))


# -- shared-source guarantees -------------------------------------------------
def test_lane_imports_shared_conviction_module_and_duplicates_no_regex():
    importers = set()
    for path in WS_DIR.rglob("*.py"):
        src = path.read_text(encoding="utf-8")
        tree = ast.parse(src)
        for node in ast.walk(tree):
            if isinstance(node, ast.ImportFrom) and node.module == "btc_edge.kings_picks.conviction":
                importers.add(path.name)
        # No lane file re-implements the tier regex or the pirate badge text.
        assert "bronze|silver|gold|platinum" not in src.lower(), path.name
        for badge, _line in CONVICTION_BADGE.values():
            assert badge not in src, f"{path.name} duplicates badge {badge!r}"
    assert {"config.py", "window_source.py", "strategy_loop.py", "alerts.py"} <= importers


# -- config -------------------------------------------------------------------
def test_yaml_conviction_block_loads():
    cfg = load_config(DEFAULT_CONFIG_PATH)
    assert cfg.conviction_enabled is True
    assert cfg.conviction_skip_bronze is False
    assert cfg.conviction_multipliers == {
        "BRONZE": 0.50, "SILVER": 1.00, "GOLD": 1.15, "PLATINUM": 1.25, "UNKNOWN": 1.00,
    }
    assert set(cfg.conviction_multipliers) == set(CONVICTION_TIERS) | {"UNKNOWN"}


def test_from_dict_merges_drops_unknown_keys_and_floors_negative():
    cfg = WhaleSharkConfig.from_dict({"conviction": {
        "enabled": "yes", "skip_bronze": "true",
        "multipliers": {"gold": 1.4, "BOGUS": 9.0, "BRONZE": -3, "SILVER": "nan?"},
    }})
    assert cfg.conviction_enabled is True and cfg.conviction_skip_bronze is True
    assert cfg.conviction_multipliers["GOLD"] == 1.4
    assert cfg.conviction_multipliers["BRONZE"] == 0.0
    assert cfg.conviction_multipliers["SILVER"] == 1.0  # malformed -> default
    assert "BOGUS" not in cfg.conviction_multipliers


def test_missing_conviction_block_uses_defaults():
    cfg = WhaleSharkConfig.from_dict({})
    assert cfg.conviction_enabled is True
    assert cfg.conviction_multiplier_for("PLATINUM") == 1.25
    assert cfg.conviction_multiplier_for(None) == 1.0


@pytest.mark.parametrize("tier,mult", [
    ("BRONZE", 0.50), ("SILVER", 1.00), ("GOLD", 1.15), ("PLATINUM", 1.25),
    (None, 1.00), ("garbage", 1.00),
])
def test_multiplier_for_each_tier(tier, mult):
    assert _cfg().conviction_multiplier_for(tier) == mult


def test_disabled_conviction_is_neutral():
    cfg = _cfg(conviction_enabled=False, conviction_skip_bronze=True)
    for tier in (*CONVICTION_TIERS, None):
        assert cfg.conviction_multiplier_for(tier) == 1.0
        assert cfg.conviction_skips(tier) is False


def test_to_dict_exposes_conviction():
    d = _cfg().to_dict()["conviction"]
    assert d["enabled"] is True and d["multipliers"]["GOLD"] == 1.15


# -- sizing -------------------------------------------------------------------
def test_sizing_multiplier_scales_risk():
    cfg = _cfg()  # 2% of $500 = $10
    base = size_position(cfg, wallet_balance=500.0, contract_price=0.45, gross_edge_cents=8.0)
    plat = size_position(cfg, wallet_balance=500.0, contract_price=0.45, gross_edge_cents=8.0,
                         risk_multiplier=1.25)
    bronze = size_position(cfg, wallet_balance=500.0, contract_price=0.45, gross_edge_cents=8.0,
                           risk_multiplier=0.5)
    assert base.contracts == 22 and base.effective_risk_pct == 2.0
    assert plat.contracts == 27 and plat.effective_risk_pct == pytest.approx(2.5)
    assert bronze.contracts == 11 and bronze.effective_risk_pct == pytest.approx(1.0)


def test_sizing_hard_cap_never_exceeded():
    cfg = _cfg(wallet_risk_pct=4.5, max_wallet_risk_pct=5.0)
    res = size_position(cfg, wallet_balance=500.0, contract_price=0.45, gross_edge_cents=8.0,
                        risk_multiplier=1.25)  # 5.625% -> clamped to 5%
    assert res.effective_risk_pct == 5.0
    assert res.dollar_risk == pytest.approx(25.0)
    assert res.contracts == 55


def test_sizing_default_multiplier_is_legacy_identical():
    cfg = _cfg()
    a = size_position(cfg, wallet_balance=500.0, contract_price=0.45, gross_edge_cents=8.0)
    b = size_position(cfg, wallet_balance=500.0, contract_price=0.45, gross_edge_cents=8.0,
                      risk_multiplier=1.0)
    assert (a.status, a.contracts, a.fee_cents, a.dollar_risk) == (
        b.status, b.contracts, b.fee_cents, b.dollar_risk)
    assert a.status == SIZE_OK


# -- window source ingress ----------------------------------------------------
def _iso(ts: float) -> str:
    return datetime.fromtimestamp(ts, tz=timezone.utc).isoformat()


def _source(whale_provider, now=1_800_000_000.0):
    open_ts = float(window_open_ts(now))

    async def kp(_now):
        return {"ticker": "KXBTC15M-TEST", "open_time": _iso(open_ts),
                "close_time": _iso(open_ts + 900.0), "yes_bid_dollars": 0.44,
                "yes_ask_dollars": 0.46}

    return WhaleSharkWindowSource(kalshi_provider=kp, spot_provider=lambda: 61_000.0,
                                  whale_provider=whale_provider, now_fn=lambda: now)


def test_window_row_carries_conviction_of_latest_sided_signal():
    now = 1_800_000_000.0
    src = _source(lambda wid: [
        {"side": "no", "ts": now - 30, "conviction": "PLATINUM"},
        {"side": "yes", "ts": now - 5, "conviction": "Conviction: **Gold**"},
        {"side": None, "ts": now - 1, "conviction": "BRONZE"},  # unsided -> ignored
    ], now=now)
    row = asyncio.run(src(now))
    assert "conviction" in WINDOW_ROW_KEYS
    assert row["whale_side"] == "yes"
    assert row["conviction"] == "GOLD"


def test_window_row_conviction_none_when_missing_or_feed_down():
    now = 1_800_000_000.0
    row = asyncio.run(_source(lambda wid: [{"side": "yes", "ts": now}], now=now)(now))
    assert row["conviction"] is None
    row = asyncio.run(_source(lambda wid: None, now=now)(now))
    assert row["conviction"] is None and row["whale_n"] == 0


# -- strategy loop ------------------------------------------------------------
def test_loop_platinum_upsizes_and_tags_result(tmp_path):
    loop = _loop(tmp_path, _cfg())
    res = _run(loop, _row("PLATINUM"))
    assert res["action"] == "submitted"
    assert res["conviction"] == "PLATINUM"
    assert res["result"]["conviction_multiplier"] == 1.25
    assert res["result"]["effective_risk_pct"] == pytest.approx(2.5)


def test_loop_bronze_downsizes_by_default(tmp_path):
    loop = _loop(tmp_path, _cfg())
    res = _run(loop, _row("Conviction: BRONZE"))
    assert res["action"] == "submitted"
    assert res["result"]["conviction"] == "BRONZE"
    assert res["result"]["effective_risk_pct"] == pytest.approx(1.0)


def test_loop_skip_bronze_places_nothing(tmp_path):
    loop = _loop(tmp_path, _cfg(conviction_skip_bronze=True))
    res = _run(loop, _row("BRONZE"))
    assert res == {"action": "conviction_skip", "reason": "conviction_skip_bronze",
                   "conviction": "BRONZE", "submitted": False}
    assert loop.telemetry.conviction_skips == 1
    assert loop.telemetry.paper_fills == 0
    assert loop.telemetry.to_dict()["conviction_skips"] == 1


def test_loop_skip_bronze_does_not_touch_other_tiers(tmp_path):
    loop = _loop(tmp_path, _cfg(conviction_skip_bronze=True))
    assert _run(loop, _row("SILVER"))["action"] == "submitted"


def test_loop_side_mismatch_ignores_tier(tmp_path):
    # Edge trades NO while the PLATINUM whale call was YES -> UNKNOWN (1.0).
    loop = _loop(tmp_path, _cfg(), side="no")
    res = _run(loop, _row("PLATINUM", whale_side="yes"))
    assert res["conviction"] is None
    assert res["result"]["conviction_multiplier"] == 1.0
    assert res["result"]["effective_risk_pct"] == pytest.approx(2.0)


def test_loop_mismatched_bronze_is_not_skipped(tmp_path):
    loop = _loop(tmp_path, _cfg(conviction_skip_bronze=True), side="no")
    assert _run(loop, _row("BRONZE", whale_side="yes"))["action"] == "submitted"


def test_loop_no_conviction_is_legacy_sized(tmp_path):
    loop = _loop(tmp_path, _cfg())
    res = _run(loop, _row(None))
    assert res["conviction"] is None
    assert res["result"]["effective_risk_pct"] == pytest.approx(2.0)


# -- alerts -------------------------------------------------------------------
@pytest.mark.parametrize("tier", CONVICTION_TIERS)
def test_trade_alert_renders_shared_pirate_badge(tier):
    text = alerts.trade_alert(_cfg(), ticker="KXBTC15M-T", side="yes",
                              result={"conviction": tier, "conviction_multiplier": 1.0,
                                      "is_paper": True})
    assert conviction_badge_line(tier) in text
    assert f"Conviction: {tier}" in text
    assert "[PAPER MODE]" in text  # disclaimer badge still wraps it


def test_trade_alert_without_conviction_is_unchanged():
    result = {"is_paper": True, "filled_contracts": 2, "status": "filled"}
    plain = alerts.trade_alert(_cfg(), ticker="T", side="yes", result=result)
    with_none = alerts.trade_alert(_cfg(), ticker="T", side="yes",
                                   result={**result, "conviction": None})
    assert plain == with_none
    assert "Conviction" not in plain


def test_status_reply_shows_conviction_settings():
    text = alerts.status_reply(_cfg(conviction_skip_bronze=True))
    assert "Conviction sizing: ON (skip Bronze: True)" in text


# -- kings_signals audit DB: schema-safe, read-only ingress --------------------
import sqlite3  # noqa: E402

from btc_edge.lanes.whale_shark.window_source import (  # noqa: E402
    live_whale_provider,
    read_kings_signals,
)

_NOW = 1_800_000_450.0  # mid-window, so _NOW - 60 stays in the same 15m window
_WID = window_open_ts(_NOW)

# Mirrors the base CREATE TABLE in kings_picks/audit.py (pre-conviction migration).
_LEGACY_DDL = """
CREATE TABLE kings_signals (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    ts REAL NOT NULL, source TEXT NOT NULL, asset TEXT NOT NULL,
    contract_type TEXT NOT NULL, side TEXT NOT NULL, strike_price REAL,
    max_entry_price REAL, raw_text TEXT NOT NULL, outcome TEXT, order_id TEXT,
    filled INTEGER DEFAULT 0, error TEXT,
    call_tier TEXT NOT NULL DEFAULT 'STANDARD', discord_message_id TEXT
)"""


def _make_db(path: Path, *, with_conviction: bool) -> Path:
    conn = sqlite3.connect(path)
    conn.execute(_LEGACY_DDL)
    if with_conviction:
        conn.execute("ALTER TABLE kings_signals ADD COLUMN conviction TEXT")
    rows = [
        # (ts, asset, contract_type, side, raw_text, conviction)
        (_NOW - 60, "BTC", "15m", "UP", "BTC 15m UP Conviction: SILVER", "SILVER"),
        (_NOW - 10, "BTC", "15m", "UP", "BTC 15m UP Conviction: **Platinum**", None),
        (_NOW - 5, "ETH", "15m", "DOWN", "ETH 15m DOWN Conviction: GOLD", "GOLD"),
    ]
    for ts, asset, ctype, side, raw, conv in rows:
        if with_conviction:
            conn.execute(
                "INSERT INTO kings_signals (ts, source, asset, contract_type, side, raw_text,"
                " conviction) VALUES (?, 'discord', ?, ?, ?, ?, ?)",
                (ts, asset, ctype, side, raw, conv))
        else:
            conn.execute(
                "INSERT INTO kings_signals (ts, source, asset, contract_type, side, raw_text)"
                " VALUES (?, 'discord', ?, ?, ?, ?)", (ts, asset, ctype, side, raw))
    conn.commit()
    conn.close()
    return path


def _columns(path: Path) -> list[str]:
    conn = sqlite3.connect(path)
    try:
        return [r[1] for r in conn.execute("PRAGMA table_info(kings_signals)")]
    finally:
        conn.close()


def test_read_kings_signals_with_conviction_column(tmp_path):
    db = _make_db(tmp_path / "audit.db", with_conviction=True)
    rows = read_kings_signals(db)
    assert rows is not None and len(rows) == 3
    assert {"ts", "asset", "contract_type", "side", "conviction", "raw_text"} <= set(rows[0])
    assert rows[0]["asset"] == "ETH"  # newest first


def test_read_kings_signals_legacy_schema_no_conviction_column(tmp_path):
    db = _make_db(tmp_path / "legacy.db", with_conviction=False)
    before = _columns(db)
    rows = read_kings_signals(db)  # must NOT raise "no such column: conviction"
    assert rows is not None and len(rows) == 3
    assert "conviction" not in rows[0]
    assert rows[0]["raw_text"].startswith("ETH")
    assert _columns(db) == before  # read-only: the lane never migrates the audit DB


def test_provider_prefers_conviction_column_then_raw_text(tmp_path):
    db = _make_db(tmp_path / "audit.db", with_conviction=True)
    sigs = live_whale_provider("BTC", db_path=db)(_WID)
    # Newest BTC row has a NULL conviction column -> parsed from raw_text.
    by_ts = {s["ts"]: s for s in sigs}
    assert by_ts[_NOW - 10]["conviction"] == "PLATINUM"
    assert by_ts[_NOW - 60]["conviction"] == "SILVER"
    assert all(s["side"] == "yes" for s in sigs) and len(sigs) == 2  # ETH filtered


def test_provider_legacy_db_falls_back_to_raw_text(tmp_path):
    db = _make_db(tmp_path / "legacy.db", with_conviction=False)
    sigs = live_whale_provider("BTC", db_path=db)(_WID)
    assert sorted(s["conviction"] for s in sigs) == ["PLATINUM", "SILVER"]


@pytest.mark.parametrize("with_conviction", [True, False])
def test_window_source_end_to_end_on_both_schemas(tmp_path, with_conviction):
    db = _make_db(tmp_path / "audit.db", with_conviction=with_conviction)
    row = asyncio.run(_source(live_whale_provider("BTC", db_path=db), now=_NOW)(_NOW))
    assert row["whale_side"] == "yes" and row["whale_n"] == 2
    assert row["conviction"] == "PLATINUM"  # latest sided BTC signal


def test_read_kings_signals_missing_db_is_feed_down(tmp_path):
    missing = tmp_path / "nope.db"
    assert read_kings_signals(missing) is None
    assert not missing.exists()  # mode=ro never creates the file
    assert live_whale_provider("BTC", db_path=missing)(_WID) is None


def test_read_kings_signals_missing_required_column_is_feed_down(tmp_path):
    db = tmp_path / "broken.db"
    conn = sqlite3.connect(db)
    conn.execute("CREATE TABLE kings_signals (id INTEGER PRIMARY KEY, ts REAL, raw_text TEXT)")
    conn.commit()
    conn.close()
    assert read_kings_signals(db) is None


# --- live fill booking uses the shared V2 fill snapshot (avg price + exact fee)


def test_live_fill_books_avg_fill_price_and_exact_taker_fee(tmp_path):
    import asyncio

    from btc_edge.connectors.kalshi_client import kalshi_taker_fee_cents
    from btc_edge.lanes.whale_shark.config import WhaleSharkConfig
    from btc_edge.lanes.whale_shark.execution_adapter import (
        WhaleSharkExecutionAdapter,
        WhaleSharkOrder,
    )
    from btc_edge.lanes.whale_shark.ledger import WhaleSharkLedger

    cfg = WhaleSharkConfig.from_dict({"lane_status": "LIVE", "paper_mode": False})

    class _Client:
        async def place_order(self, **kw):
            # V2 ack: fixed-point count + fill cost (avg 0.52 vs limit 0.55).
            return {"order": {"order_id": "o1", "status": "executed",
                              "fill_count_fp": "10.00", "remaining_count_fp": "0.00",
                              "taker_fill_cost_dollars": "5.2000"}}

    ledger = WhaleSharkLedger(tmp_path / "ws.db")
    adapter = WhaleSharkExecutionAdapter(cfg, ledger=ledger, kalshi_client=_Client(),
                                         wallet_id="ADMIN", lease_path=tmp_path / "locks.db")
    order = WhaleSharkOrder(ticker="KXBTC15M-T", asset="BTC", side="yes", contracts=10,
                            limit_price_cents=55, post_only=False)
    out = asyncio.run(adapter.submit(order))
    assert out["filled_contracts"] == 10 and out["order_id"] == "o1"
    import sqlite3

    row = sqlite3.connect(tmp_path / "ws.db").execute(
        "SELECT entry_price_cents, fee_cents FROM whale_shark_fills").fetchone()
    assert row == (52, kalshi_taker_fee_cents(10, 0.52))
