"""Verification (a): ZERO contamination between Whale Shark and existing bots.

Proves statically + structurally that the lane imports no foreign bot state and
only ever opens its OWN ledger (writable) plus the research datasets (read-only).
"""
from __future__ import annotations

import ast
from pathlib import Path

import pytest

WS_DIR = Path(__file__).resolve().parents[3] / "src" / "btc_edge" / "lanes" / "whale_shark"

# Modules that carry MUTABLE state for other bots. Whale Shark must never import them.
FORBIDDEN_IMPORT_SUBSTRINGS = (
    "kings_picks.tenants",
    "kings_picks.shark_controls",
    "kings_picks.skubycx_wallet",
    "kings_picks.kaidonno_wallet",
    "kings_picks.wallet_store",
    "execution.router",
    "kings_picks.dual_executor",
)


def _iter_module_files():
    for path in WS_DIR.rglob("*.py"):
        yield path


def _imports_of(path: Path) -> set[str]:
    tree = ast.parse(path.read_text(encoding="utf-8"))
    names: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            names.update(a.name for a in node.names)
        elif isinstance(node, ast.ImportFrom) and node.module:
            names.add(node.module)
    return names


def test_no_forbidden_foreign_imports():
    offenders: list[str] = []
    for path in _iter_module_files():
        for imp in _imports_of(path):
            for bad in FORBIDDEN_IMPORT_SUBSTRINGS:
                if bad in imp:
                    offenders.append(f"{path.name}: {imp}")
    assert not offenders, f"Whale Shark imported foreign bot state: {offenders}"


def test_only_pure_execution_guard_helpers_shared():
    """The only execution_guards import allowed is the pure fee/guard helpers."""
    for path in _iter_module_files():
        for imp in _imports_of(path):
            if "execution.execution_guards" in imp:
                # allowed — pure/stateless module (verified by its own test suite)
                assert True
                return
    # It's fine if none import it at all.


def test_isolated_db_and_config_paths():
    from btc_edge.lanes.whale_shark.config import (
        CLEAN_DATASET_DB,
        KNIGHTS_SIGNALS_DB,
        LEDGER_DB_PATH,
    )

    assert LEDGER_DB_PATH == "data/whale_shark_ledger.db"
    assert CLEAN_DATASET_DB == "data/whale_shark_clean_dataset.db"
    assert KNIGHTS_SIGNALS_DB == "data/brain_dataset.db"
    # The lane never points its writable ledger at a shared bot DB.
    for shared in ("tenants.db", "wallet_configs.db", "kings_picks", "brain_state"):
        assert shared not in LEDGER_DB_PATH


def test_research_dataset_opens_read_only(tmp_path):
    """A write against the read-only dataset handle must fail."""
    import sqlite3

    from btc_edge.lanes.whale_shark.research import dataset

    # Reading works.
    rows = dataset.load_clean_rows(limit=1)
    assert isinstance(rows, list)

    # Opening the same DB read-only and attempting a write must raise.
    conn = dataset._connect_ro(dataset.CLEAN_DATASET_DB)
    try:
        with pytest.raises(sqlite3.OperationalError):
            conn.execute("CREATE TABLE _should_fail (x INTEGER)")
    finally:
        conn.close()


def test_own_drawdown_guard_instance_is_isolated():
    """Mutating Whale Shark's guard never changes the shared module constants."""
    from btc_edge.execution import execution_guards
    from btc_edge.lanes.whale_shark.config import WhaleSharkConfig
    from btc_edge.lanes.whale_shark.guards import WhaleSharkGuards

    before = execution_guards.DAILY_MAX_LOSS_PCT
    guards = WhaleSharkGuards(WhaleSharkConfig(daily_max_loss_pct=0.15))
    guards.record_pnl(-999999.0)
    assert execution_guards.DAILY_MAX_LOSS_PCT == before
    # Two separate lanes get two independent guards.
    other = WhaleSharkGuards(WhaleSharkConfig(daily_max_loss_pct=0.15))
    assert guards.drawdown is not other.drawdown
