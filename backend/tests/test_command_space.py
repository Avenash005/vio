"""End-to-end tests for Phase 6 Enhancement: Multi-AI Command Space backend."""

from __future__ import annotations

import json
import sqlite3
import time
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
from app.storage.store import CommandSpaceStore
from tests.conftest import make_mock_ollama_client


def _build_command_app(project_root: Path, tmp_path: Path):
    ws_dir = tmp_path / "workspace"
    ws_dir.mkdir(parents=True, exist_ok=True)
    db_path = tmp_path / "command_space.db"
    env = EnvSettings(
        _env_file=None,
        violet_log_dir=tmp_path / "logs",
        violet_workspace_dir=ws_dir,
        violet_db_path=db_path,
        openai_api_key="sk-cmd-test-openai",
        anthropic_api_key="sk-ant-cmd-test",
        gemini_api_key="AIza-cmd-test-gemini",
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
                    "message": {"content": "Qwen local agent completed task."},
                    "done": True,
                    "done_reason": "stop",
                    "prompt_eval_count": 10,
                    "eval_count": 5,
                },
            )
        return httpx.Response(404)

    def openai_handler(request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith("/chat/completions"):
            body = json.loads(request.content.decode("utf-8"))
            user_prompt = body["messages"][-1]["content"]
            if "return JSON matching" in user_prompt:
                plan_json = json.dumps(
                    {
                        "summary": "Planned backend API and QA verification.",
                        "tasks": [
                            {
                                "title": "Implement backend endpoint",
                                "description": "Build REST endpoint",
                                "assigned_agent_id": "backend_engineer",
                                "priority": 85,
                                "complexity": "medium",
                                "depends_on_indices": [],
                            },
                            {
                                "title": "Write QA tests",
                                "description": "Verify endpoint with pytest",
                                "assigned_agent_id": "qa_engineer",
                                "priority": 70,
                                "complexity": "medium",
                                "depends_on_indices": [0],
                            },
                        ],
                    }
                )
                return httpx.Response(
                    200,
                    json={"model": "gpt-4o", "choices": [{"message": {"content": plan_json}, "finish_reason": "stop"}]},
                )
            return httpx.Response(
                200,
                json={"model": "gpt-4o", "choices": [{"message": {"content": "GPT agent response."}, "finish_reason": "stop"}]},
            )
        return httpx.Response(404)

    def anthropic_handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/v1/messages":
            return httpx.Response(
                200,
                json={
                    "model": "claude-sonnet-4-5",
                    "content": [{"type": "text", "text": "Claude agent completed backend work."}],
                    "stop_reason": "end_turn",
                    "usage": {"input_tokens": 10, "output_tokens": 6},
                },
            )
        return httpx.Response(404)

    def gemini_handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/v1beta/interactions":
            return httpx.Response(
                200,
                json={
                    "id": "int-cmd-1",
                    "status": "completed",
                    "outputs": [{"type": "text", "text": "Gemini UI response."}],
                    "usage": {"total_input_tokens": 8, "total_output_tokens": 4, "total_tokens": 12},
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
            "anthropic": httpx.MockTransport(anthropic_handler),
            "gemini": httpx.MockTransport(gemini_handler),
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
    return (
        create_app(
            settings=settings,
            agent_registry=agent_registry,
            model_registry=model_registry,
            ollama_client=ollama_client,
            credential_resolver=resolver,
            provider_manager=manager,
            model_router=router,
            model_gateway=gateway,
        ),
        db_path,
    )


def test_command_space_persistence_model_assignment_coordinator_and_events(
    project_root: Path, tmp_path: Path
) -> None:
    app, db_path = _build_command_app(project_root, tmp_path)

    with TestClient(app) as client:
        # 1. Default project and conversation seeded persistently
        projs = client.get("/api/v1/command/projects")
        assert projs.status_code == 200
        assert projs.json()["count"] >= 1

        # Create custom project & conversation
        p_resp = client.post(
            "/api/v1/command/projects",
            json={"name": "Apollo App", "description": "Fullstack app"},
        )
        assert p_resp.status_code == 201
        proj_id = p_resp.json()["id"]

        convs = client.get("/api/v1/command/conversations", params={"project_id": proj_id})
        assert convs.status_code == 200
        conv_id = convs.json()["conversations"][0]["id"]

        # 2. Live agent-to-model assignment without restart
        assign_arch = client.put(
            "/api/v1/agents/chief_architect/model",
            json={"model_profile_id": "cloud-openai-reasoning"},
        )
        assert assign_arch.status_code == 200
        assert assign_arch.json()["assigned_model_id"] == "cloud-openai-reasoning"

        assign_be = client.put(
            "/api/v1/agents/backend_engineer/model",
            json={"model_profile_id": "cloud-anthropic-coding"},
        )
        assert assign_be.status_code == 200
        assert assign_be.json()["assigned_provider_id"] == "anthropic"

        bad_assign = client.put(
            "/api/v1/agents/qa_engineer/model",
            json={"model_profile_id": "non-existent-model"},
        )
        assert bad_assign.status_code == 422

        # 3. Send instruction to Chief AI Coordinator -> creates dependent tasks & runs them
        turn = client.post(
            f"/api/v1/command/conversations/{conv_id}/messages",
            json={
                "content": "Build the backend endpoint and verify with QA tests.",
                "target_agent_id": "coordinator",
            },
        )
        assert turn.status_code == 201
        created_tasks = turn.json()["created_tasks"]
        assert len(created_tasks) == 2
        assert created_tasks[0]["assigned_agent_id"] == "backend_engineer"
        assert created_tasks[1]["assigned_agent_id"] == "qa_engineer"
        assert created_tasks[0]["id"] in created_tasks[1]["dependencies"]

        # Wait for both coordinated tasks to finish
        detail_data = None
        for _ in range(40):
            r = client.get(f"/api/v1/command/conversations/{conv_id}")
            assert r.status_code == 200
            detail_data = r.json()
            if all(t["state"] == "COMPLETED" for t in detail_data["tasks"]):
                break
            time.sleep(0.05)

        assert detail_data is not None
        assert all(t["state"] == "COMPLETED" for t in detail_data["tasks"])
        be_task = next(t for t in detail_data["tasks"] if t["assigned_agent_id"] == "backend_engineer")
        assert be_task["assigned_model_id"] == "cloud-anthropic-coding"
        assert be_task["assigned_provider_id"] == "anthropic"

        # Verify shared conversation contains plan, task_accepted, work_started, progress, completion, handoff!
        kinds = {m["message_kind"] for m in detail_data["messages"]}
        assert "instruction" in kinds
        assert "plan" in kinds
        assert "task_accepted" in kinds
        assert "work_started" in kinds
        assert "progress" in kinds
        assert "completion" in kinds
        assert "handoff" in kinds

        # 4. Direct message to a specific agent (Database Engineer -> Qwen local)
        await_qwen = client.put(
            "/api/v1/agents/database_engineer/model",
            json={"model_profile_id": "local-coder-light"},
        )
        assert await_qwen.status_code == 200

        direct = client.post(
            f"/api/v1/command/conversations/{conv_id}/messages",
            json={
                "content": "Review schema indexes.",
                "target_agent_id": "database_engineer",
            },
        )
        assert direct.status_code == 201
        assert direct.json()["coordinator_message"] is None
        assert direct.json()["created_tasks"][0]["assigned_agent_id"] == "database_engineer"

        # 5. Pause, reassign, resume, and cancel controls (depend on a gated task so it stays ASSIGNED)
        gated_dep = client.post(
            "/api/v1/orchestrator/tasks",
            json={
                "title": "Gated dependency",
                "description": "Waits for approval",
                "assigned_agent_id": "backend_engineer",
                "requested_actions": ["delete_files"],
                "conversation_id": conv_id,
                "project_id": proj_id,
            },
        )
        assert gated_dep.status_code == 201
        assert gated_dep.json()["state"] == "WAITING_FOR_APPROVAL"

        slow_task_resp = client.post(
            "/api/v1/orchestrator/tasks",
            json={
                "title": "Blocked waiting task",
                "description": "Wait on gated dependency",
                "assigned_agent_id": "frontend_engineer",
                "dependencies": [gated_dep.json()["id"]],
                "conversation_id": conv_id,
                "project_id": proj_id,
            },
        )
        assert slow_task_resp.status_code == 201
        tid = slow_task_resp.json()["id"]

        paused = client.post(f"/api/v1/orchestrator/tasks/{tid}/pause")
        assert paused.status_code == 200
        assert paused.json()["state"] == "PAUSED"

        reassigned = client.post(
            f"/api/v1/orchestrator/tasks/{tid}/reassign",
            json={"assigned_agent_id": "ui_ux_designer", "preferred_model_id": "cloud-gemini-reasoning"},
        )
        assert reassigned.status_code == 200
        assert reassigned.json()["assigned_agent_id"] == "ui_ux_designer"

        resumed = client.post(f"/api/v1/orchestrator/tasks/{tid}/resume")
        assert resumed.status_code == 200
        assert resumed.json()["state"] == "ASSIGNED"

        cancelled = client.post(f"/api/v1/orchestrator/tasks/{tid}/cancel")
        assert cancelled.status_code == 200
        assert cancelled.json()["state"] == "CANCELLED"

    # 6. Verify SQLite persistence survives reopening a fresh CommandSpaceStore instance
    reopened = CommandSpaceStore(db_path)
    try:
        with sqlite3.connect(str(db_path)) as verify_conn:
            persisted_msgs = verify_conn.execute(
                "SELECT COUNT(*) FROM chat_messages WHERE conversation_id = ?", (conv_id,)
            ).fetchone()[0]
            assert persisted_msgs >= 8
            assignments = verify_conn.execute(
                "SELECT model_profile_id FROM agent_model_assignments WHERE agent_id = 'backend_engineer'"
            ).fetchone()
            assert assignments is not None
            assert assignments[0] == "cloud-anthropic-coding"
    finally:
        reopened.close()
