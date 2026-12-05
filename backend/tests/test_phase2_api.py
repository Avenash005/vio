"""API integration tests for Phase 2 Model Infrastructure endpoints."""

from __future__ import annotations

import json
from pathlib import Path

import httpx
from fastapi.testclient import TestClient

from app.agents.registry import AgentRegistry
from app.core.config import CredentialResolver, EnvSettings, build_app_settings
from app.core.system_info import GpuDeviceInfo, GpuStatus
from app.main import create_app
from app.models.gateway import ModelGateway
from app.models.provider_manager import ProviderManager
from app.models.registry import ModelRegistry
from app.models.router import ModelRouter
from tests.conftest import make_mock_ollama_client


def _build_phase2_client(project_root: Path, tmp_path: Path) -> TestClient:
    env = EnvSettings(
        _env_file=None,
        violet_log_dir=tmp_path / "logs",
        openai_api_key="sk-phase2-secret-never-expose",
    )
    settings = build_app_settings(project_root=project_root, env_settings=env)
    settings.orchestrator.max_retries = 0
    agent_registry = AgentRegistry.from_yaml(settings.agents_config_path)
    model_registry = ModelRegistry.from_yaml(settings.models_config_path)
    resolver = CredentialResolver(env)
    ollama_client = make_mock_ollama_client(
        connected=True, installed_names=["qwen2.5-coder:7b", "llama3.2:3b"]
    )

    def ollama_handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/api/tags":
            return httpx.Response(
                200,
                json={"models": [{"name": "qwen2.5-coder:7b"}, {"name": "llama3.2:3b"}]},
            )
        if request.url.path == "/api/version":
            return httpx.Response(200, json={"version": "0.40.16"})
        if request.url.path == "/api/chat":
            body = json.loads(request.content.decode("utf-8"))
            if body.get("stream"):
                ndjson = "\n".join(
                    [
                        json.dumps({"model": body["model"], "message": {"content": "Hello "}, "done": False}),
                        json.dumps(
                            {
                                "model": body["model"],
                                "message": {"content": "Violet"},
                                "done": True,
                                "done_reason": "stop",
                                "prompt_eval_count": 6,
                                "eval_count": 2,
                            }
                        ),
                    ]
                )
                return httpx.Response(200, text=ndjson)
            return httpx.Response(
                200,
                json={
                    "model": body["model"],
                    "message": {"content": "Local response"},
                    "done": True,
                    "done_reason": "stop",
                    "prompt_eval_count": 10,
                    "eval_count": 4,
                },
            )
        return httpx.Response(404)

    def openai_handler(request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith("/models"):
            return httpx.Response(200, json={"data": [{"id": "gpt-4o"}]})
        if request.url.path.endswith("/chat/completions"):
            return httpx.Response(
                200,
                json={
                    "model": "gpt-4o",
                    "choices": [{"message": {"content": "Cloud response"}, "finish_reason": "stop"}],
                    "usage": {"prompt_tokens": 11, "completion_tokens": 5, "total_tokens": 16},
                },
            )
        return httpx.Response(404)

    manager = ProviderManager(
        model_registry=model_registry,
        settings=settings,
        credential_resolver=resolver,
        transports={
            "ollama": httpx.MockTransport(ollama_handler),
            "openai": httpx.MockTransport(openai_handler),
        },
        retry_base_delay=0.0,
    )
    router = ModelRouter(
        model_registry=model_registry,
        settings=settings,
        ollama_client=ollama_client,
        gpu_probe=lambda: GpuStatus(
            available=True,
            probe_method="mock",
            devices=[
                GpuDeviceInfo(
                    name="NVIDIA GeForce RTX 4060 Laptop GPU",
                    total_vram_mb=8188,
                    free_vram_mb=7500,
                )
            ],
        ),
    )
    gateway = ModelGateway(
        model_registry=model_registry,
        provider_manager=manager,
        router=router,
    )

    app = create_app(
        settings=settings,
        agent_registry=agent_registry,
        model_registry=model_registry,
        ollama_client=ollama_client,
        credential_resolver=resolver,
        provider_manager=manager,
        model_router=router,
        model_gateway=gateway,
    )
    return TestClient(app)


def test_phase2_health_and_discovery_endpoints(project_root: Path, tmp_path: Path) -> None:
    client = _build_phase2_client(project_root, tmp_path)

    health_resp = client.get("/api/v1/models/providers/health")
    assert health_resp.status_code == 200
    assert "sk-phase2-secret-never-expose" not in health_resp.text
    health_data = health_resp.json()
    assert health_data["count"] == 5
    assert health_data["healthy_count"] == 2
    by_id = {p["provider_id"]: p for p in health_data["providers"]}
    assert by_id["ollama"]["status"] == "healthy"
    assert by_id["openai"]["status"] == "healthy"
    assert by_id["anthropic"]["status"] == "unconfigured"

    disc_resp = client.get("/api/v1/models/discover")
    assert disc_resp.status_code == 200
    disc_data = disc_resp.json()
    assert disc_data["total_discovered"] == 3
    disc_map = {p["provider_id"]: p for p in disc_data["providers"]}
    assert disc_map["ollama"]["status"] == "ok"
    assert disc_map["openai"]["status"] == "ok"
    assert disc_map["anthropic"]["status"] == "skipped"


def test_phase2_route_generate_stream_and_usage_endpoints(
    project_root: Path, tmp_path: Path
) -> None:
    client = _build_phase2_client(project_root, tmp_path)

    route_resp = client.post(
        "/api/v1/models/route",
        json={"task_complexity": "high", "required_capabilities": ["reasoning", "coding"]},
    )
    assert route_resp.status_code == 200
    assert route_resp.json()["selected_model"]["id"] == "cloud-openai-reasoning"

    gen_resp = client.post(
        "/api/v1/models/generate",
        json={
            "messages": [{"role": "user", "content": "Hello"}],
            "routing": {"task_complexity": "medium", "required_capabilities": ["coding"]},
        },
    )
    assert gen_resp.status_code == 200
    assert gen_resp.json()["provider_id"] == "ollama"
    assert gen_resp.json()["content"] == "Local response"

    with client.stream(
        "POST",
        "/api/v1/models/stream",
        json={
            "model_id": "local-coder-light",
            "messages": [{"role": "user", "content": "Stream test"}],
        },
    ) as stream_resp:
        assert stream_resp.status_code == 200
        body = "".join(stream_resp.iter_text())
        assert "Hello " in body
        assert "Violet" in body

    usage_resp = client.get("/api/v1/models/usage")
    assert usage_resp.status_code == 200
    assert usage_resp.json()["total_requests"] == 2
