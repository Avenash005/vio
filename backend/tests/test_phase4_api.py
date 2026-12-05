"""End-to-end Phase 4 tests integrating ToolExecutor, MCP, AgentRuntime, TaskScheduler, and APIs."""

from __future__ import annotations

import json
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
from tests.conftest import make_mock_ollama_client


def _build_phase4_app(project_root: Path, tmp_path: Path):
    ws_dir = tmp_path / "workspace"
    ws_dir.mkdir(parents=True, exist_ok=True)
    env = EnvSettings(
        _env_file=None,
        violet_log_dir=tmp_path / "logs",
        violet_workspace_dir=ws_dir,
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
                    "message": {"content": "Agent summarized tool outputs"},
                    "done": True,
                    "done_reason": "stop",
                    "prompt_eval_count": 10,
                    "eval_count": 5,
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


def test_phase4_tools_mcp_and_agent_runtime_integration(
    project_root: Path, tmp_path: Path
) -> None:
    app = _build_phase4_app(project_root, tmp_path)

    with TestClient(app) as client:
        # 1. Built-in MCP server discovered on startup
        mcp_servers = client.get("/api/v1/mcp/servers")
        assert mcp_servers.status_code == 200
        srv_map = {s["id"]: s for s in mcp_servers.json()["servers"]}
        assert srv_map["violet_builtin"]["connected"] is True
        assert "mcp.violet_builtin.ping" in srv_map["violet_builtin"]["discovered_tools"]

        # 2. Agent-specific tool filtering
        arch_tools = client.get("/api/v1/tools", params={"agent_id": "chief_architect"})
        assert arch_tools.status_code == 200
        arch_ids = {t["id"] for t in arch_tools.json()["tools"]}
        assert "fs.read_file" in arch_ids
        assert "fs.write_file" not in arch_ids

        # 3. Direct tool execution + audit log check
        write_resp = client.post(
            "/api/v1/tools/fs.write_file/execute",
            json={
                "agent_id": "backend_engineer",
                "arguments": {"path": "backend/temp_note.txt", "content": "hello"},
            },
        )
        assert write_resp.status_code == 200
        assert write_resp.json()["success"] is True

        # Unauthorized agent fails with 403
        denied_resp = client.post(
            "/api/v1/tools/terminal.run/execute",
            json={"agent_id": "chief_architect", "arguments": {"command": "python --version"}},
        )
        assert denied_resp.status_code == 403

        # 4. Task with tool_calls (fs.write_file + destructive fs.delete_file inside task worktree)
        # First runs fs.write_file, then hits fs.delete_file -> pauses in WAITING_FOR_APPROVAL!
        task_resp = client.post(
            "/api/v1/orchestrator/tasks",
            json={
                "title": "Write and cleanup temp file",
                "description": "Use tools inside isolated task workspace",
                "assigned_agent_id": "backend_engineer",
                "require_worktree": True,
                "tool_calls": [
                    {
                        "tool_id": "fs.write_file",
                        "arguments": {"path": "backend/scratch.py", "content": "x = 1"},
                    },
                    {
                        "tool_id": "fs.delete_file",
                        "arguments": {"path": "backend/scratch.py"},
                    },
                ],
            },
        )
        assert task_resp.status_code == 201
        task_id = task_resp.json()["id"]

        waiting = None
        for _ in range(30):
            r = client.get(f"/api/v1/orchestrator/tasks/{task_id}")
            waiting = r.json()
            if waiting["state"] == "WAITING_FOR_APPROVAL":
                break
            time.sleep(0.05)
        assert waiting is not None and waiting["state"] == "WAITING_FOR_APPROVAL"

        # Approve and let task complete
        approve = client.post(
            f"/api/v1/orchestrator/tasks/{task_id}/approve",
            json={"approved_by": "security_lead", "approve": True},
        )
        assert approve.status_code == 200

        done = None
        for _ in range(30):
            r = client.get(f"/api/v1/orchestrator/tasks/{task_id}")
            done = r.json()
            if done["state"] == "COMPLETED":
                break
            time.sleep(0.05)
        assert done is not None and done["state"] == "COMPLETED"
        assert done["result"] == "Agent summarized tool outputs"

        audit_resp = client.get("/api/v1/tools/audit/logs", params={"task_id": task_id})
        assert audit_resp.status_code == 200
        statuses = [entry["status"] for entry in audit_resp.json()["logs"]]
        assert "approval_required" in statuses
        assert "succeeded" in statuses
