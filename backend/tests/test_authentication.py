"""Regression tests for browser sessions, CSRF and authenticated SSE."""

from __future__ import annotations

from contextlib import ExitStack
from pathlib import Path

from fastapi.testclient import TestClient
from pydantic import SecretStr
import pytest

from app.core.config import CredentialResolver, EnvSettings, build_app_settings
from app.core.sessions import OperatorSessionStore
from app.main import create_app
from tests.conftest import make_mock_ollama_client

ORIGIN = "http://127.0.0.1:5173"
TOKEN = "synthetic-phase12c-operator-credential"


def _client(project_root: Path, tmp_path: Path, *, production: bool = False) -> tuple[TestClient, ExitStack]:
    environment = EnvSettings(
        _env_file=None,
        violet_workspace_dir=tmp_path / "workspace",
        violet_log_dir=tmp_path / "logs",
        violet_db_path=tmp_path / "vio.db",
        violet_api_token=SecretStr(TOKEN),
        violet_require_api_auth=True,
        violet_env="production" if production else None,
        violet_public_origin="https://vio.example.test" if production else None,
    )
    settings = build_app_settings(project_root=project_root, env_settings=environment)
    app = create_app(
        settings=settings,
        credential_resolver=CredentialResolver(environment),
        ollama_client=make_mock_ollama_client(connected=False),
    )
    stack = ExitStack()
    client = stack.enter_context(TestClient(app))
    return client, stack


def test_browser_login_cookie_csrf_bearer_and_logout(
    project_root: Path, tmp_path: Path
) -> None:
    client, stack = _client(project_root, tmp_path)
    with stack:
        assert client.get("/api/v1/agents").status_code == 401
        assert client.get("/api/v1/orchestrator/stream").status_code == 401
        assert client.get("/api/v1/agents", headers={"Authorization": f"Bearer {TOKEN}"}).status_code == 200
        assert client.post("/api/v1/auth/login", json={"token": "wrong"}, headers={"Origin": ORIGIN}).status_code == 401

        login = client.post("/api/v1/auth/login", json={"token": TOKEN}, headers={"Origin": ORIGIN})
        assert login.status_code == 200
        csrf = login.json()["csrf_token"]
        cookie = client.cookies.get("violet_session")
        assert cookie and len(cookie) >= 40
        cookie_header = login.headers["set-cookie"].lower()
        assert "httponly" in cookie_header and "samesite=strict" in cookie_header
        assert "secure" not in cookie_header  # loopback development only
        assert client.get("/api/v1/auth/status").json()["authenticated"] is True
        assert client.get("/api/v1/orchestrator/stream?once=true").status_code == 200

        assert client.post("/api/v1/agents", json={}, headers={"Origin": ORIGIN}).status_code == 403
        assert client.post(
            "/api/v1/agents", json={}, headers={"Origin": ORIGIN, "X-Violet-CSRF": csrf}
        ).status_code in {404, 405, 422}
        assert client.post("/api/v1/auth/logout", headers={"Origin": ORIGIN}).status_code == 403
        assert client.post(
            "/api/v1/auth/logout", headers={"Origin": ORIGIN, "X-Violet-CSRF": csrf}
        ).status_code == 200
        assert client.get("/api/v1/auth/status").json()["authenticated"] is False
        assert client.get("/api/v1/agents").status_code == 401


def test_origin_restrictions_rate_limit_and_production_cookie(
    project_root: Path, tmp_path: Path
) -> None:
    client, stack = _client(project_root, tmp_path / "dev")
    with stack:
        assert client.post(
            "/api/v1/auth/login", json={"token": TOKEN}, headers={"Origin": "https://evil.example"}
        ).status_code == 403
        for _ in range(10):
            response = client.post("/api/v1/auth/login", json={"token": "wrong"}, headers={"Origin": ORIGIN})
            assert response.status_code == 401
        assert client.post("/api/v1/auth/login", json={"token": TOKEN}, headers={"Origin": ORIGIN}).status_code == 429

    production_client, production_stack = _client(project_root, tmp_path / "prod", production=True)
    with production_stack:
        response = production_client.post(
            "/api/v1/auth/login", json={"token": TOKEN}, headers={"Origin": "https://vio.example.test"}
        )
        assert response.status_code == 200
        assert "secure" in response.headers["set-cookie"].lower()
        assert response.headers.get("access-control-allow-origin") == "https://vio.example.test"
        assert production_client.get("/docs").status_code == 404

    for origin in (None, "http://vio.example.test", "https://vio.example.test/path"):
        kwargs = {"violet_public_origin": origin} if origin else {}
        environment = EnvSettings(
            _env_file=None,
            violet_workspace_dir=tmp_path / "invalid" / "workspace",
            violet_log_dir=tmp_path / "invalid" / "logs",
            violet_api_token=SecretStr(TOKEN),
            violet_env="production",
            **kwargs,
        )
        with pytest.raises(ValueError, match="VIOLET_PUBLIC_ORIGIN"):
            build_app_settings(project_root=project_root, env_settings=environment)


def test_revoked_session_is_rejected_for_new_sse_connection(
    project_root: Path, tmp_path: Path
) -> None:
    client, stack = _client(project_root, tmp_path)
    with stack:
        login = client.post("/api/v1/auth/login", json={"token": TOKEN}, headers={"Origin": ORIGIN})
        assert login.status_code == 200
        csrf = login.json()["csrf_token"]
        assert client.post("/api/v1/auth/logout", headers={"Origin": ORIGIN, "X-Violet-CSRF": csrf}).status_code == 200
        assert client.get("/api/v1/orchestrator/stream").status_code == 401


def test_active_sse_stream_closes_after_session_revocation(
    project_root: Path, tmp_path: Path
) -> None:
    client, stack = _client(project_root, tmp_path)
    with stack:
        login = client.post("/api/v1/auth/login", json={"token": TOKEN}, headers={"Origin": ORIGIN})
        assert login.status_code == 200
        csrf = login.json()["csrf_token"]
        with client.stream("GET", "/api/v1/orchestrator/stream") as response:
            assert response.status_code == 200
            lines = iter(response.iter_lines())
            assert next(lines).startswith("data:")
            logout = client.post(
                "/api/v1/auth/logout", headers={"Origin": ORIGIN, "X-Violet-CSRF": csrf}
            )
            assert logout.status_code == 200
            remaining = list(lines)
            assert ": keepalive" in remaining
            assert not any(line.startswith("data:") for line in remaining)


def test_session_store_expiry_and_revocation(monkeypatch) -> None:  # type: ignore[no-untyped-def]
    clock = [100.0]
    monkeypatch.setattr("app.core.sessions.time.monotonic", lambda: clock[0])
    store = OperatorSessionStore(ttl_seconds=5)
    session_id, _ = store.issue()
    assert store.get(session_id) is not None
    store.revoke(session_id)
    assert store.get(session_id) is None
    session_id, _ = store.issue()
    clock[0] = 106.0
    assert store.get(session_id) is None
