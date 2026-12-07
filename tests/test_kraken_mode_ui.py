"""Stage 2 — Kraken Mode dashboard UI + admin endpoint auth tests."""

from __future__ import annotations


def test_kraken_mode_endpoints_enforce_auth_and_persist(monkeypatch, tmp_path):
    monkeypatch.setenv("DASHBOARD_API_KEY", "test-secret")
    monkeypatch.setenv("KRAKEN_MODE_PATH", str(tmp_path / "kraken_mode.json"))
    from fastapi.testclient import TestClient

    from btc_edge.web.app import app

    client = TestClient(app)
    # No key -> 401.
    assert client.get("/api/admin/kraken-mode").status_code == 401
    # Wrong key -> 401.
    assert client.get("/api/admin/kraken-mode", headers={"X-API-Key": "wrong"}).status_code == 401
    # Correct key -> 200, default ON, no env override.
    r = client.get("/api/admin/kraken-mode", headers={"X-API-Key": "test-secret"})
    assert r.status_code == 200
    body = r.json()
    assert body["kraken_mode_enabled"] is True
    assert body["env_override"] is False
    # POST OFF -> persists across a subsequent GET.
    r = client.post("/api/admin/kraken-mode", headers={"X-API-Key": "test-secret"},
                    json={"enabled": False})
    assert r.status_code == 200
    assert r.json()["kraken_mode_enabled"] is False
    assert client.get("/api/admin/kraken-mode",
                      headers={"X-API-Key": "test-secret"}).json()["kraken_mode_enabled"] is False
    # Reset back ON so the persisted file is left in the default state.
    client.post("/api/admin/kraken-mode", headers={"X-API-Key": "test-secret"},
                json={"enabled": True})


def test_kraken_mode_env_override_is_reported(monkeypatch, tmp_path):
    monkeypatch.setenv("DASHBOARD_API_KEY", "test-secret")
    monkeypatch.setenv("KRAKEN_MODE_PATH", str(tmp_path / "kraken_mode.json"))
    monkeypatch.setenv("KRAKEN_MODE_ENABLED", "false")
    from fastapi.testclient import TestClient

    from btc_edge.web.app import app

    client = TestClient(app)
    r = client.get("/api/admin/kraken-mode", headers={"X-API-Key": "test-secret"})
    assert r.status_code == 200
    body = r.json()
    assert body["env_override"] is True
    assert body["kraken_mode_enabled"] is False  # env override wins


def test_dashboard_html_contains_kraken_toggle():
    from pathlib import Path

    html = Path("src/btc_edge/web/templates/index.html").read_text(encoding="utf-8")
    assert "krakenModeToggle" in html
    assert "KRAKEN MODE" in html
    assert "krakenModeBadge" in html
    assert "krakenModeOverride" in html
    assert "/api/admin/kraken-mode" in html
