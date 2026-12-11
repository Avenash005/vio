"""API integration tests for Phase 3 multi-agent orchestrator endpoints."""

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


def _build_phase3_app(project_root: Path, tmp_path: Path):
    env = EnvSettings(
        _env_file=None,
        violet_log_dir=tmp_path / "logs",
        violet_workspace_dir=tmp_path / "workspace",
    )
    settings = build_app_settings(project_root=project_root, env_settings=env)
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
            return httpx.Response(
                200,
                json={
                    "model": body["model"],
                    "message": {"content": "API task completed"},
                    "done": True,
                    "done_reason": "stop",
                    "prompt_eval_count": 6,
                    "eval_count": 3,
                },
            )
        return httpx.Response(404)

    manager = ProviderManager(
        model_registry=model_registry,
        settings=settings,
        credential_resolver=resolver,
        transports={"ollama": httpx.MockTransport(ollama_handler)},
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
    return create_app(
        settings=settings,
        agent_registry=agent_registry,
        model_registry=model_registry,
        ollama_client=ollama_client,
        credential_resolver=resolver,
        provider_manager=manager,
        model_router=router,
        model_gateway=gateway,
    )


def test_phase3_orchestrator_endpoints_end_to_end(project_root: Path, tmp_path: Path) -> None:
    app = _build_phase3_app(project_root, tmp_path)

    with TestClient(app) as client:
        # 1. Agent real-time status and orchestrator slot status
        agents_status = client.get("/api/v1/agents/status")
        assert agents_status.status_code == 200
        assert agents_status.json()["count"] == 13
        assert agents_status.json()["max_concurrent_slots"] == 5

        orch_status = client.get("/api/v1/orchestrator/status")
        assert orch_status.status_code == 200
        assert orch_status.json()["engine_running"] is True
        assert len(orch_status.json()["slot_details"]) == 5

        # 2. GitHub write operations are strictly blocked (403)
        blocked_resp = client.post(
            "/api/v1/orchestrator/tasks",
            json={
                "title": "Illegal push",
                "description": "Try github write",
                "assigned_agent_id": "git_manager",
                "requested_actions": ["github_write"],
            },
        )
        assert blocked_resp.status_code == 403

        # 3. Context & agent-to-agent messaging APIs
        ctx_put = client.put(
            "/api/v1/orchestrator/context/sprint-1",
            json={"key": "api_prefix", "value": "/api/v1", "author_agent_id": "chief_architect"},
        )
        assert ctx_put.status_code == 200
        assert client.get("/api/v1/orchestrator/context/sprint-1").json()["entries"]["api_prefix"]["value"] == "/api/v1"

        msg_post = client.post(
            "/api/v1/orchestrator/messages",
            json={
                "from_agent_id": "chief_architect",
                "to_agent_id": "backend_engineer",
                "message_type": "handoff",
                "content": "Build health endpoint",
            },
        )
        assert msg_post.status_code == 201
        assert client.get("/api/v1/orchestrator/messages", params={"to_agent_id": "backend_engineer"}).json()["count"] == 1

        # 4. Submit gated task -> approve -> verify execution and logs
        gated_resp = client.post(
            "/api/v1/orchestrator/tasks",
            json={
                "title": "Cleanup legacy file",
                "description": "Delete obsolete file after approval",
                "assigned_agent_id": "backend_engineer",
                "requested_actions": ["delete_files"],
                "context_id": "sprint-1",
            },
        )
        assert gated_resp.status_code == 201
        task_id = gated_resp.json()["id"]
        assert gated_resp.json()["state"] == "WAITING_FOR_APPROVAL"

        approve_resp = client.post(
            f"/api/v1/orchestrator/tasks/{task_id}/approve",
            json={"approved_by": "principal", "approve": True},
        )
        assert approve_resp.status_code == 200

        # Wait briefly for scheduler background loop to execute task
        import time

        final_task = None
        for _ in range(30):
            r = client.get(f"/api/v1/orchestrator/tasks/{task_id}")
            assert r.status_code == 200
            final_task = r.json()
            if final_task["state"] == "COMPLETED":
                break
            time.sleep(0.05)

        assert final_task is not None
        assert final_task["state"] == "COMPLETED"
        assert final_task["result"] == "API task completed"

        logs_resp = client.get(f"/api/v1/orchestrator/tasks/{task_id}/logs")
        assert logs_resp.status_code == 200
        assert logs_resp.json()["count"] >= 3

        wt_resp = client.get("/api/v1/orchestrator/worktrees")
        assert wt_resp.status_code == 200

        # 5. Real-time SSE snapshot endpoint
        with client.stream("GET", "/api/v1/orchestrator/stream", params={"once": "true"}) as sse:
            assert sse.status_code == 200
            text = "".join(sse.iter_text())
            assert '"type": "snapshot"' in text
