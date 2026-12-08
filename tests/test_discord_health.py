"""Tests for Discord telemetry exposure (mirror registry + engine health payload)."""

from __future__ import annotations

import pytest

from btc_edge.discord_mirror import (
    DeadLetterStore,
    DiscordMirror,
    MirroredMessageStore,
    mirror_telemetry,
    set_live_mirror,
)


class _WH:
    def __init__(self, url: str = "https://x/y") -> None:
        self._url = url

    def configured(self) -> bool:
        return bool(self._url)

    def url_for(self, key: str) -> str:
        return self._url


@pytest.fixture()
def mirror(tmp_path):
    store = MirroredMessageStore(str(tmp_path / "m.db"))
    dlq = DeadLetterStore(str(tmp_path / "d.db"))
    m = DiscordMirror(webhooks=_WH(), store=store, routing={"-100": "live_calls"},
                      dlq=dlq, channels={"live_calls": "123"})
    yield m
    set_live_mirror(None)
    store.close()
    dlq.close()


def test_mirror_telemetry_reports_not_running_by_default():
    set_live_mirror(None)
    assert mirror_telemetry() == {"running": False, "configured": False}


def test_mirror_telemetry_exposes_runtime_fields(mirror):
    set_live_mirror(mirror)
    tel = mirror_telemetry()
    assert tel["running"] is True
    assert tel["configured"] is True
    # the four observable signals the cockpit needs
    assert "breaker" in tel
    assert "counters" in tel
    assert "dlq_pending" in tel
    assert tel["mirrored_records"] == 0
    for key in ("bot_fallbacks", "retries_429", "retries_5xx", "circuit_open_skips"):
        assert key in tel["counters"]


def test_mirror_telemetry_counts_recorded_messages(mirror):
    set_live_mirror(mirror)
    mirror._store.record(-100, 1, "d1")  # noqa: SLF001 - exercising the counter
    assert mirror_telemetry()["mirrored_records"] == 1


def test_mirror_telemetry_never_raises_when_store_closed(mirror):
    set_live_mirror(mirror)
    mirror._store.close()  # noqa: SLF001 - simulate a half-shutdown store
    tel = mirror_telemetry()
    assert tel["running"] is True
    assert tel["mirrored_records"] == -1


def test_api_health_includes_discord_block_without_breaking_schema(monkeypatch):
    """``/api/health`` keeps its existing contract and ADDS the discord block."""
    set_live_mirror(None)
    from fastapi.testclient import TestClient

    from btc_edge.web.app import app

    client = TestClient(app)
    resp = client.get("/api/health")
    assert resp.status_code == 200
    body = resp.json()
    # pre-existing keys must survive (schema compatibility)
    assert body["status"] == "ok"
    assert "tunnel" in body
    assert "kraken_db" in body
    assert "squid_db" in body
    # additive telemetry
    assert "discord" in body
    assert body["discord"]["running"] is False


def test_api_health_reports_running_mirror(mirror):
    set_live_mirror(mirror)
    from fastapi.testclient import TestClient

    from btc_edge.web.app import app

    client = TestClient(app)
    body = client.get("/api/health").json()
    assert body["discord"]["running"] is True
    assert body["discord"]["configured"] is True
    assert "counters" in body["discord"]
