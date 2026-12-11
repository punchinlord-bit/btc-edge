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

    # --- Reset process-wide singletons so they rebuild against tmp_path. ------
    _reset_singletons()

    yield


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
    }
    for module_name, attr in redirects:
        try:
            module = __import__(module_name, fromlist=[attr])
            monkeypatch.setattr(module, attr, str(tmp_path / f"{attr.lower()}.db"))
        except Exception:  # noqa: BLE001 - an optional module must not break the fixture
            continue


def _reset_singletons() -> None:
    for module_name, reset in (
        ("btc_edge.kings_picks.wager_grader", "reset_wager_grader"),
        ("btc_edge.kings_picks.whale_grader", "reset_grader_store"),
        ("btc_edge.anchor15.digests", "reset_digest_store"),
        ("btc_edge.grader_scorecard", "reset_grader_scorecard_dedup"),
        ("btc_edge.kings_picks.wallet_store", "reset_wallet_stores"),
    ):
        try:
            module = __import__(module_name, fromlist=[reset])
            fn = getattr(module, reset, None)
            if callable(fn):
                fn()
        except Exception:  # noqa: BLE001 - an optional module must not break the fixture
            continue


@pytest.fixture(autouse=True)
def _reset_calibration_singleton() -> None:
    """Reset the autonomous-calibration singleton before each test (isolation)."""
    from btc_edge.autonomous_calibration import reset_calibration_engine

    reset_calibration_engine()
    yield

