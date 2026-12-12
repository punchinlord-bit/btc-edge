"""Pytest fixtures shared across the test suite.

Two hard isolation guarantees so a test can NEVER leak into production:

1. **No outbound network.** Any ``httpx.AsyncClient`` constructed WITHOUT an
   explicit ``transport`` (i.e. a real network client) raises immediately, so a
   test that forgets to mock a Telegram/Discord/Kalshi call fails loudly instead
   of silently hitting production.
2. **No production DB files.** The known store default paths are redirected to an
   isolated ``tmp_path`` and the process-wide singletons are reset, so a test that
   builds a default store never touches ``data/*.db``.
"""

from __future__ import annotations

from pathlib import Path

import httpx
import pytest


@pytest.fixture(autouse=True)
def _hard_test_isolation(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    # Belt-and-suspenders: the broadcasters' ``is_test_env()`` guard also reads
    # ``PYTEST_CURRENT_TEST``, but set ``TESTING=1`` explicitly for any code path
    # that only checks the TESTING flag.
    monkeypatch.setenv("TESTING", "1")

    # --- Block real outbound HTTP at the TRANSPORT layer (raise, don't skip). --
    # We patch the default network transport's request handler rather than
    # ``httpx.AsyncClient`` itself, so tests that mock ``httpx.AsyncClient.post``
    # (the common pattern) still work, while any UNMOCKED real network request
    # raises immediately. ``MockTransport``/``ASGITransport`` are unaffected.
    _real_handle = httpx.AsyncHTTPTransport.handle_async_request

    def _blocked_handle(self, request):  # noqa: ANN001 - match httpx signature
        raise RuntimeError(
            "Test attempted a REAL outbound HTTP request. Telegram/Discord/Kalshi "
            "calls are forbidden under pytest — mock httpx.AsyncClient.post or "
            "inject a MockTransport."
        )

    monkeypatch.setattr(httpx.AsyncHTTPTransport, "handle_async_request", _blocked_handle)

    # --- Redirect known production DB defaults to tmp_path. -------------------
    _redirect_db_defaults(monkeypatch, tmp_path)

    # --- HARD GUARD: no writable SQLite connection reaches the repo's data/ dir.
    # A leaked test lease / ledger row is acted on by the LIVE engine.
    _guard_production_sqlite(monkeypatch, tmp_path)

    # --- Reset process-wide singletons so they rebuild against tmp_path. ------
    _reset_singletons()

    # --- Seed the tmp tenant tree with the static wallets tests configure. ----
    _seed_tenant_tree()

    yield


_PROD_DATA_DIR = (Path(__file__).resolve().parents[1] / "data").resolve()


def _guard_production_sqlite(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    """Route any WRITABLE SQLite open of the repo's ``data/`` dir into tmp_path.

    Many stores bake ``"data/<name>.db"`` into a default argument at import time,
    which no attribute monkeypatch can reach. Redirecting at ``sqlite3.connect``
    is the one choke point that guarantees a test can never write a row the
    live engine will act on. Read-only URIs (``mode=ro``) pass through.
    """
    import sqlite3

    real_connect = sqlite3.connect
    sandbox = tmp_path / "_prod_sqlite_redirect"

    def _guarded(database, *args, **kwargs):  # noqa: ANN001, ANN002, ANN003
        if isinstance(database, (str, Path)):
            raw = str(database)
            read_only = bool(kwargs.get("uri")) and "mode=ro" in raw
            path_part = raw[5:].split("?", 1)[0] if raw.startswith("file:") else raw
            if path_part and path_part != ":memory:" and not read_only:
                resolved = Path(path_part).resolve()
                if resolved == _PROD_DATA_DIR or _PROD_DATA_DIR in resolved.parents:
                    target = sandbox / resolved.relative_to(_PROD_DATA_DIR)
                    target.parent.mkdir(parents=True, exist_ok=True)
                    if raw.startswith("file:"):
                        query = raw.split("?", 1)[1] if "?" in raw else ""
                        database = f"file:{target.as_posix()}" + (f"?{query}" if query else "")
                    else:
                        database = str(target)
        return real_connect(database, *args, **kwargs)

    monkeypatch.setattr(sqlite3, "connect", _guarded)


def _redirect_db_defaults(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    redirects = {
        ("btc_edge.kings_picks.wager_grader", "DEFAULT_WAGER_GRADE_DB"),
        ("btc_edge.kings_picks.wallet_store", "DEFAULT_WALLET_DB_PATH"),
        ("btc_edge.anchor15.digests", "DEFAULT_DIGEST_DB"),
        ("btc_edge.anchor15.collectors.base", "DEFAULT_HEALTH_DB"),
        ("btc_edge.grader_scorecard", "DEFAULT_DEDUP_DB"),
        # Live-wallet state: a leaked write here plants FAKE ADMIN positions /
        # directional leases that the running engine then acts on.
        ("btc_edge.execution.position_ledger", "DEFAULT_LEDGER_PATH"),
        ("btc_edge.execution.exposure_lock", "DEFAULT_LOCK_DB"),
        ("btc_edge.kings_picks.audit", "DEFAULT_DB_PATH"),
        ("btc_edge.kings_picks.bridge_seen", "DEFAULT_DB_PATH"),
        ("btc_edge.accounts.tenant_tree", "DEFAULT_TREE_DB"),
    }
    for module_name, attr in redirects:
        try:
            module = __import__(module_name, fromlist=[attr])
            monkeypatch.setattr(module, attr, str(tmp_path / f"{attr.lower()}.db"))
        except Exception:  # noqa: BLE001 - an optional module must not break the fixture
            continue


def _seed_tenant_tree() -> None:
    """Mirror the production migration for the static ``.env`` wallets.

    Tests that wire SHIPMATE / KAIDONNO clients model a deployment where those
    wallets' credentials are configured and verified, i.e. ACTIVE tier-2 nodes
    in the unified tree. Vault tenants are NOT seeded: they enter the tree
    through the real registry sync (register -> verified credentials).
    """
    from btc_edge.accounts import tenant_tree as tt

    store = tt.get_tenant_tree()
    store.insert_if_absent(
        tenant_id=tt.ADMIN_TENANT_ID, role=tt.ROLE_ADMIN, tier=tt.TIER_ADMIN_ROOT,
        status=tt.STATUS_ACTIVE, telegram_user_id=tt.ADMIN_TELEGRAM_ID,
        parent_account_id=None, trading_enabled=True, wallet_auth_ok=True,
        credential_source=tt.CRED_ENV_STATIC,
    )
    for key in ("SHIPMATE", "KAIDONNO"):
        store.insert_if_absent(
            tenant_id=key, role=tt.ROLE_PARTNER, tier=tt.TIER_2_AUTOMATION,
            status=tt.STATUS_ACTIVE, trading_enabled=True, wallet_auth_ok=True,
            credential_source=tt.CRED_ENV_STATIC,
        )


@pytest.fixture()
def enroll_tenants():
    """Enroll synthetic accounts as ACTIVE, auto-trading nodes in the tenant tree.

    ``enroll_tenants("USER_111", "USER_222", tier="tier_2_automation")`` models
    paying members whose wallet auth passed, so fan-out tests exercise the real
    tree gate instead of bypassing it. ``USER_<id>`` keys bind that Telegram id;
    pass ``telegram_ids={key: id}`` for any other key (e.g. a Tier-3 pool member).
    """
    from btc_edge.accounts import tenant_tree as tt

    def _enroll(*keys: str, tier: str = tt.TIER_3_LIFETIME,
                telegram_ids: dict[str, int] | None = None) -> None:
        store = tt.get_tenant_tree()
        for key in keys:
            tid = (telegram_ids or {}).get(key)
            if tid is None and str(key).upper().startswith("USER_"):
                suffix = str(key).split("_", 1)[1]
                tid = int(suffix) if suffix.isdigit() else None
            store.insert_if_absent(
                tenant_id=key, role=tt.ROLE_PARTNER, tier=tier,
                status=tt.STATUS_ACTIVE, telegram_user_id=tid,
                parent_account_id=tt.ADMIN_TENANT_ID, trading_enabled=True,
                wallet_auth_ok=True, credential_source=tt.CRED_TENANT_VAULT,
            )

    return _enroll


def _reset_singletons() -> None:
    for module_name, reset in (
        ("btc_edge.kings_picks.wager_grader", "reset_wager_grader"),
        ("btc_edge.kings_picks.whale_grader", "reset_grader_store"),
        ("btc_edge.anchor15.digests", "reset_digest_store"),
        ("btc_edge.grader_scorecard", "reset_grader_scorecard_dedup"),
        ("btc_edge.kings_picks.wallet_store", "reset_wallet_stores"),
        ("btc_edge.accounts.tenant_tree", "reset_tenant_tree"),
        ("btc_edge.kings_picks.barbossa_sync", "reset_state_stores"),
    ):
        try:
            module = __import__(module_name, fromlist=[reset])
            fn = getattr(module, reset, None)
            if callable(fn):
                fn()
        except Exception:  # noqa: BLE001 - an optional module must not break the fixture
            continue


@pytest.fixture(autouse=True)
def _reset_shared_balance_limiters(monkeypatch: pytest.MonkeyPatch) -> None:
    """Per-API-key balance limiters are process-global: isolate them per test and
    disable the 1.2s production spacing (tests that exercise pacing set it)."""
    from btc_edge.connectors import kalshi_client as _kc

    monkeypatch.setattr(_kc, "BALANCE_MIN_SPACING_S", 0.0)
    _kc.reset_shared_balance_limiters()
    yield
    _kc.reset_shared_balance_limiters()


@pytest.fixture(autouse=True)
def _reset_calibration_singleton() -> None:
    """Reset the autonomous-calibration singleton before each test (isolation)."""
    from btc_edge.autonomous_calibration import reset_calibration_engine

    reset_calibration_engine()
    yield

