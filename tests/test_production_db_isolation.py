"""Live-wallet stores must resolve their default path at CALL time so the suite's
isolation fixture keeps every test away from data/*.db (production state)."""

from __future__ import annotations

from pathlib import Path

PROD = (Path(__file__).resolve().parents[1] / "data").resolve()


def _under_prod(p) -> bool:
    try:
        Path(p).resolve().relative_to(PROD)
        return True
    except ValueError:
        return False


def test_position_ledger_default_is_redirected():
    from btc_edge.execution.position_ledger import PositionLedger

    assert not _under_prod(PositionLedger()._path)


def test_lock_store_default_is_redirected():
    from btc_edge.execution.exposure_lock import StateCoordinator

    assert not _under_prod(StateCoordinator().path)


def test_kings_audit_and_bridge_defaults_are_redirected():
    from btc_edge.kings_picks.audit import WhaleAlphaLogger
    from btc_edge.kings_picks.bridge_seen import SeenIdStore

    assert not _under_prod(WhaleAlphaLogger().path)
    assert not _under_prod(SeenIdStore().path)


def test_explicit_path_still_honoured(tmp_path):
    from btc_edge.execution.position_ledger import PositionLedger

    assert PositionLedger(tmp_path / "x.db")._path == tmp_path / "x.db"


def test_writable_sqlite_open_of_production_data_dir_is_redirected(tmp_path):
    """A store that bakes ``data/<x>.db`` into a default arg can't touch prod."""
    import sqlite3

    repo_data = Path(__file__).resolve().parents[1] / "data"
    probe = repo_data / "__isolation_probe__.db"
    conn = sqlite3.connect(str(probe))
    try:
        conn.execute("CREATE TABLE IF NOT EXISTS t (x INTEGER)")
        conn.execute("INSERT INTO t VALUES (1)")
        conn.commit()
    finally:
        conn.close()
    assert not probe.exists(), "test write leaked into the production data/ dir"
    assert (tmp_path / "_prod_sqlite_redirect" / "__isolation_probe__.db").exists()

    relative = sqlite3.connect("data/__isolation_probe_rel__.db")
    relative.execute("CREATE TABLE IF NOT EXISTS t (x INTEGER)")
    relative.close()
    assert not (repo_data / "__isolation_probe_rel__.db").exists() or Path.cwd() != repo_data.parent
