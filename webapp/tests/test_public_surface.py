"""Superficie pública: esquema/consolas de API y registro abierto cerrados en producción."""

from __future__ import annotations

from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from webapp.app import create_app
from webapp.config import Settings

REPO_ROOT = Path(__file__).resolve().parents[2]
AXES_PATH = REPO_ROOT / "config" / "axes.json"
REGISTER = {
    "tenant_slug": "acme",
    "tenant_name": "Acme",
    "email": "owner@acme.test",
    "password": "a-strong-password-123",
}
DOC_PATHS = ("/openapi.json", "/docs", "/redoc", "/docs/oauth2-redirect")


def _client(tmp_path: Path, **overrides) -> TestClient:
    settings = Settings(data_root=tmp_path, sqlite_path=tmp_path / "eikon.db", **overrides)
    app = create_app(settings, output_root=tmp_path / "out", axes_config_path=AXES_PATH)
    return TestClient(app, base_url="https://testserver")


@pytest.mark.parametrize("env", ["production", "prod"])
def test_production_defaults_close_docs_and_registration(monkeypatch, env):
    monkeypatch.setenv("EIKON_ENV", env)
    monkeypatch.delenv("EIKON_PUBLIC_REGISTRATION", raising=False)
    monkeypatch.delenv("EIKON_API_DOCS", raising=False)
    settings = Settings()
    assert settings.public_registration is False
    assert settings.api_docs is False


def test_explicit_flags_override_environment(monkeypatch):
    monkeypatch.setenv("EIKON_ENV", "production")
    monkeypatch.setenv("EIKON_PUBLIC_REGISTRATION", "1")
    monkeypatch.setenv("EIKON_API_DOCS", "1")
    assert Settings().public_registration is True
    assert Settings().api_docs is True
    monkeypatch.setenv("EIKON_ENV", "development")
    monkeypatch.setenv("EIKON_PUBLIC_REGISTRATION", "0")
    monkeypatch.setenv("EIKON_API_DOCS", "0")
    assert Settings().public_registration is False
    assert Settings().api_docs is False


def test_closed_surface_returns_404_and_403(tmp_path):
    with _client(tmp_path, public_registration=False, api_docs=False) as client:
        for path in DOC_PATHS:
            response = client.get(path)
            assert response.status_code == 404, path
            assert "openapi" not in response.text.lower()
        response = client.post("/auth/register", json=REGISTER)
        assert response.status_code == 403
        assert "eikon_jwt" not in response.cookies
        for body in ({}, {"tenant_slug": "x"}):
            invalid = client.post("/auth/register", json=body)
            assert invalid.status_code == 403
            assert "string_too_short" not in invalid.text
        assert client.get("/health").status_code == 200


def test_closed_registration_keeps_login(tmp_path):
    from webapp.storage import create_tenant_user

    with _client(tmp_path, public_registration=False, api_docs=False) as client:
        create_tenant_user(
            client.app.state.settings.db_url,
            REGISTER["tenant_slug"],
            REGISTER["tenant_name"],
            REGISTER["email"],
            REGISTER["password"],
        )
        response = client.post(
            "/auth/login", json={"email": REGISTER["email"], "password": REGISTER["password"]}
        )
        assert response.status_code == 200
        assert client.get("/auth/me").status_code == 200


def test_open_surface_in_development(tmp_path):
    with _client(tmp_path, public_registration=True, api_docs=True) as client:
        assert client.get("/openapi.json").json()["info"]["title"] == "Eikon API"
        assert client.get("/docs").status_code == 200
        assert client.post("/auth/register", json=REGISTER).status_code == 201
