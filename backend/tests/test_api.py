"""API integration tests for all Phase 1 FastAPI endpoints."""

from __future__ import annotations

from fastapi.testclient import TestClient

from app.agents.registry import AgentRegistry
from app.core.config import AppSettings
from app.main import create_app
from app.models.ollama import _is_loopback_url
from app.models.registry import ModelRegistry
from tests.conftest import make_mock_ollama_client


def test_health_endpoints(
    test_settings: AppSettings,
    agent_registry: AgentRegistry,
    model_registry: ModelRegistry,
) -> None:
    app = create_app(
        settings=test_settings,
        agent_registry=agent_registry,
        model_registry=model_registry,
        ollama_client=make_mock_ollama_client(connected=False),
    )
    client = TestClient(app)

    for path in ("/health", "/api/v1/health"):
        response = client.get(path)
        assert response.status_code == 200
        data = response.json()
        assert data["status"] == "ok"
        assert data["service"] == "Violet Orchestrator"
        assert data["organization"] == "Violet Star"
        assert data["phase"] == 12
        assert data["agents_registered"] == 13
        assert data["providers_registered"] == 5
        assert data["models_configured"] == 9


def test_system_endpoint(
    test_settings: AppSettings,
    agent_registry: AgentRegistry,
    model_registry: ModelRegistry,
) -> None:
    app = create_app(
        settings=test_settings,
        agent_registry=agent_registry,
        model_registry=model_registry,
        ollama_client=make_mock_ollama_client(connected=False),
    )
    client = TestClient(app)

    response = client.get("/api/v1/system")
    assert response.status_code == 200
    data = response.json()
    assert data["host"]["memory"]["total_mb"] > 0
    assert data["orchestrator"]["max_concurrent_slots"] == 5
    assert data["orchestrator"]["active_slots"] == 0
    assert data["security_policy"]["github_write_enabled"] is False


def test_agents_endpoints(
    test_settings: AppSettings,
    agent_registry: AgentRegistry,
    model_registry: ModelRegistry,
) -> None:
    app = create_app(
        settings=test_settings,
        agent_registry=agent_registry,
        model_registry=model_registry,
        ollama_client=make_mock_ollama_client(connected=False),
    )
    client = TestClient(app)

    list_resp = client.get("/api/v1/agents")
    assert list_resp.status_code == 200
    assert list_resp.json()["count"] == 13

    filtered = client.get("/api/v1/agents", params={"capability": "pytest"})
    assert filtered.status_code == 200
    assert filtered.json()["count"] == 1
    assert filtered.json()["agents"][0]["id"] == "qa_engineer"

    detail = client.get("/api/v1/agents/chief_architect")
    assert detail.status_code == 200
    assert detail.json()["name"] == "Chief Architect"

    missing = client.get("/api/v1/agents/non_existent")
    assert missing.status_code == 404


def test_models_and_providers_never_leak_secrets(
    test_settings: AppSettings,
    agent_registry: AgentRegistry,
    model_registry: ModelRegistry,
) -> None:
    app = create_app(
        settings=test_settings,
        agent_registry=agent_registry,
        model_registry=model_registry,
        ollama_client=make_mock_ollama_client(connected=True, installed_names=["qwen2.5-coder:7b"]),
    )
    client = TestClient(app)

    providers_resp = client.get("/api/v1/models/providers")
    assert providers_resp.status_code == 200
    assert "sk-test-secret-value-1234567890" not in providers_resp.text
    providers_data = providers_resp.json()
    assert providers_data["count"] == 5

    models_resp = client.get("/api/v1/models")
    assert models_resp.status_code == 200
    models_data = models_resp.json()
    assert models_data["ollama_connected"] is True
    assert len(models_data["discovered_ollama_models"]) == 1
    by_id = {m["id"]: m for m in models_data["models"]}
    assert by_id["local-coder-light"]["available"] is True
    assert by_id["local-reasoning-light"]["available"] is False
    assert by_id["cloud-openai-reasoning"]["available"] is True


def test_ollama_connectivity_endpoint_states(
    test_settings: AppSettings,
    agent_registry: AgentRegistry,
    model_registry: ModelRegistry,
) -> None:
    online_app = create_app(
        settings=test_settings,
        agent_registry=agent_registry,
        model_registry=model_registry,
        ollama_client=make_mock_ollama_client(connected=True, installed_names=["llama3.2:3b"]),
    )
    online_resp = TestClient(online_app).get("/api/v1/models/ollama/status")
    assert online_resp.status_code == 200
    assert online_resp.json()["connected"] is True
    assert online_resp.json()["version"] == "0.40.16"
    assert online_resp.json()["installed_count"] == 1

    offline_app = create_app(
        settings=test_settings,
        agent_registry=agent_registry,
        model_registry=model_registry,
        ollama_client=make_mock_ollama_client(connected=False),
    )
    offline_resp = TestClient(offline_app).get("/api/v1/models/ollama/status")
    assert offline_resp.status_code == 200
    assert offline_resp.json()["connected"] is False
    assert offline_resp.json()["error"] is not None

    timeout_app = create_app(
        settings=test_settings,
        agent_registry=agent_registry,
        model_registry=model_registry,
        ollama_client=make_mock_ollama_client(timeout=True),
    )
    timeout_resp = TestClient(timeout_app).get("/api/v1/models/ollama/status")
    assert timeout_resp.status_code == 200
    assert timeout_resp.json()["connected"] is False
    assert "Timed out" in timeout_resp.json()["error"]


def test_loopback_url_detection() -> None:
    assert _is_loopback_url("http://127.0.0.1:11434") is True
    assert _is_loopback_url("http://localhost:11434") is True
    assert _is_loopback_url("http://10.0.0.5:11434") is False
