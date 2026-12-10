"""Shared pytest fixtures for Violet Orchestrator backend tests."""

from __future__ import annotations

import json
import os
import tempfile
from pathlib import Path

import httpx
import pytest

from app.agents.registry import AgentRegistry
from app.core.config import AppSettings, EnvSettings, build_app_settings
from app.models.ollama import OllamaClient
from app.models.registry import ModelRegistry
from tests.runtime_isolation import isolated_test_environment


_ISOLATED_ENV_NAMES = tuple(field_name.upper() for field_name in EnvSettings.model_fields)


def pytest_sessionstart(session: pytest.Session) -> None:
    """Prevent checkout dotenv and inherited VIO credentials from reaching tests.

    This hook runs before test modules are imported, including the module-level
    ``app = create_app()`` construction in ``app.main``. Live-server tests also
    disable dotenv explicitly before importing the application module.
    """
    EnvSettings.model_config = {**EnvSettings.model_config, "env_file": None}
    for env_name in _ISOLATED_ENV_NAMES:
        os.environ.pop(env_name, None)

    # app.main constructs a module-level app during test collection. Point its
    # SQLite, workspace, and log paths at a unique OS temp root before imports.
    bootstrap_root = Path(tempfile.mkdtemp(prefix="vio-pytest-bootstrap-")).resolve()
    checkout_root = Path(__file__).resolve().parents[2]
    os.environ.update(isolated_test_environment(checkout_root, bootstrap_root))


@pytest.fixture(autouse=True)
def isolate_external_configuration(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """Clear workstation settings and give implicit runtime paths per-test roots."""
    for env_name in _ISOLATED_ENV_NAMES:
        monkeypatch.delenv(env_name, raising=False)
    monkeypatch.setenv("VIOLET_WORKSPACE_DIR", str(tmp_path / "default-workspace"))
    monkeypatch.setenv("VIOLET_LOG_DIR", str(tmp_path / "default-logs"))
    monkeypatch.setenv("VIOLET_DB_PATH", str(tmp_path / "default-data" / "violet-test.db"))


@pytest.fixture(scope="session")
def project_root() -> Path:
    return Path(__file__).resolve().parents[2]


@pytest.fixture()
def test_settings(project_root: Path, tmp_path: Path) -> AppSettings:
    env = EnvSettings(
        _env_file=None,
        violet_log_dir=tmp_path / "logs",
        violet_workspace_dir=tmp_path / "workspace",
        openai_api_key="sk-test-secret-value-1234567890",
    )
    return build_app_settings(project_root=project_root, env_settings=env)


@pytest.fixture()
def agent_registry(test_settings: AppSettings) -> AgentRegistry:
    return AgentRegistry.from_yaml(test_settings.agents_config_path)


@pytest.fixture()
def model_registry(test_settings: AppSettings) -> ModelRegistry:
    return ModelRegistry.from_yaml(test_settings.models_config_path)


def make_mock_ollama_client(
    connected: bool = True,
    installed_names: list[str] | None = None,
    timeout: bool = False,
) -> OllamaClient:
    """Create an OllamaClient backed by an in-memory httpx.MockTransport."""
    names = installed_names if installed_names is not None else ["qwen2.5-coder:7b"]

    def handler(request: httpx.Request) -> httpx.Response:
        if timeout:
            raise httpx.ReadTimeout("simulated timeout", request=request)
        if not connected:
            raise httpx.ConnectError("simulated connection refused", request=request)
        if request.url.path == "/api/tags":
            payload = {
                "models": [
                    {
                        "name": name,
                        "model": name,
                        "size": 4_500_000_000,
                        "digest": "sha256:abc123",
                        "details": {
                            "parameter_size": "7.6B",
                            "quantization_level": "Q4_K_M",
                        },
                    }
                    for name in names
                ]
            }
            return httpx.Response(200, content=json.dumps(payload))
        if request.url.path == "/api/version":
            return httpx.Response(200, json={"version": "0.40.16"})
        return httpx.Response(404, json={"error": "not found"})

    return OllamaClient(
        base_url="http://127.0.0.1:11434",
        timeout_seconds=2.0,
        transport=httpx.MockTransport(handler),
    )
