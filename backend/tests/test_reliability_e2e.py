"""End-to-end acceptance, resilience, security, and Ollama telemetry tests."""

from __future__ import annotations

import asyncio
import json
import os
import subprocess
import time
from pathlib import Path
from typing import Any

import httpx
import pytest
from fastapi.testclient import TestClient

from app.agents.registry import AgentRegistry
from app.agents.schemas import AgentDefinition
from app.core.config import CredentialResolver, EnvSettings, build_app_settings
from app.github.client import GitHubApiClient
from app.github.engine import GitHubEngineeringEngine
from app.github.git_ops import GitEngine
from app.github.tools import register_github_engine_tools
from app.main import create_app
from app.models.errors import ProviderTimeoutError, ProviderUnavailableError
from app.models.gateway import ModelGateway
from app.models.ollama import OllamaClient
from app.models.provider_manager import ProviderManager
from app.models.registry import ModelRegistry
from app.models.router import ModelRouter
from app.models.schemas import (
    ChatMessage,
    InferenceRequest,
    OllamaConnectivityStatus,
    OllamaInstalledModel,
    RoutingRequest,
    UnifiedGenerateRequest,
)
from app.orchestrator.context import SharedContextStore
from app.orchestrator.logs import ExecutionLogStore
from app.orchestrator.messaging import MessageBus
from app.orchestrator.permissions import PermissionDeniedError, PermissionEnforcer
from app.orchestrator.qa_pipeline import QAPipeline
from app.orchestrator.runtime import AgentExecutionOutput, AgentRuntime
from app.orchestrator.scheduler import TaskScheduler
from app.orchestrator.schemas import TaskCreateRequest, TaskRecord
from app.orchestrator.state import TaskState
from app.orchestrator.worktrees import WorktreeManager
from app.storage.store import CommandSpaceStore
from app.tools.audit import ToolAuditLogStore
from app.tools.bootstrap import build_default_tool_registry
from app.tools.errors import ToolPermissionDeniedError, ToolValidationError
from app.tools.executor import ToolExecutor
from app.tools.schemas import ToolExecuteRequest
from tests.conftest import make_mock_ollama_client


def _init_git_repo(repo_dir: Path, *, bare: bool = False) -> None:
    repo_dir.mkdir(parents=True, exist_ok=True)
    if bare:
        subprocess.run(["git", "init", "--bare", "-b", "main"], cwd=repo_dir, check=True, capture_output=True)
        return
    subprocess.run(["git", "init", "-b", "main"], cwd=repo_dir, check=True, capture_output=True)
    subprocess.run(["git", "config", "user.email", "test@violet.local"], cwd=repo_dir, check=True)
    subprocess.run(["git", "config", "user.name", "Violet Test"], cwd=repo_dir, check=True)
    (repo_dir / ".gitkeep").write_text("", encoding="utf-8")
    subprocess.run(["git", "add", ".gitkeep"], cwd=repo_dir, check=True)
    subprocess.run(["git", "commit", "-m", "init"], cwd=repo_dir, check=True, capture_output=True)


def _make_settings(
    project_root: Path,
    tmp_path: Path,
    *,
    github_write: bool = False,
    github_token: str | None = None,
    api_token: str | None = None,
    openai_key: str | None = "sk-test-1234567890abcdef",
) -> tuple[Any, EnvSettings, CredentialResolver]:
    ws_dir = tmp_path / "workspace"
    ws_dir.mkdir(parents=True, exist_ok=True)
    env = EnvSettings(
        _env_file=None,
        violet_log_dir=tmp_path / "logs",
        violet_workspace_dir=ws_dir,
        violet_db_path=tmp_path / "violet_test.db",
        openai_api_key=openai_key,
        github_token=github_token,
        violet_api_token=api_token,
    )
    settings = build_app_settings(project_root=project_root, env_settings=env)
    if github_write:
        settings.security.github_write_enabled = True
    return settings, env, CredentialResolver(env)


async def test_ollama_metrics_keepalive_error_detection_and_stream_fallback(
    project_root: Path, tmp_path: Path
) -> None:
    settings, _, creds = _make_settings(project_root, tmp_path)
    models = ModelRegistry.from_yaml(settings.models_config_path)

    captured_payloads: list[dict[str, Any]] = []

    def ollama_handler(req: httpx.Request) -> httpx.Response:
        if req.url.path == "/api/tags":
            return httpx.Response(
                200,
                json={"models": [{"name": "qwen2.5-coder:7b"}, {"name": "qwen3:4b-16k"}]},
            )
        if req.url.path == "/api/version":
            return httpx.Response(200, json={"version": "0.6.0"})
        if req.url.path == "/api/chat":
            body = json.loads(req.content)
            captured_payloads.append(body)
            if body.get("stream"):
                # Simulate HTTP 200 error body from Ollama -> must trigger fallback to cloud openai
                return httpx.Response(200, json={"error": "CUDA out of memory"})
            return httpx.Response(
                200,
                json={
                    "model": body["model"],
                    "message": {"role": "assistant", "content": "OK from Ollama"},
                    "done": True,
                    "done_reason": "stop",
                    "prompt_eval_count": 20,
                    "eval_count": 40,
                    "load_duration": 150_000_000,
                    "prompt_eval_duration": 50_000_000,
                    "eval_duration": 1_000_000_000,
                },
            )
        return httpx.Response(404)

    def openai_handler(req: httpx.Request) -> httpx.Response:
        if req.url.path.endswith("/chat/completions"):
            return httpx.Response(
                200,
                content=(
                    b'data: {"model":"gpt-4o","choices":[{"delta":{"content":"Fallback "}}]}\n\n'
                    b'data: {"model":"gpt-4o","choices":[{"delta":{"content":"ok"},"finish_reason":"stop"}],'
                    b'"usage":{"prompt_tokens":10,"completion_tokens":2,"total_tokens":12}}\n\n'
                    b"data: [DONE]\n\n"
                ),
                headers={"content-type": "text/event-stream"},
            )
        return httpx.Response(404)

    ollama_transport = httpx.MockTransport(ollama_handler)
    ollama_client = OllamaClient(base_url=settings.ollama.base_url, transport=ollama_transport)
    pm = ProviderManager(
        models,
        settings,
        creds,
        transports={
            "ollama": ollama_transport,
            "openai": httpx.MockTransport(openai_handler),
        },
        retry_base_delay=0.0,
    )
    router = ModelRouter(models, settings, ollama_client, gpu_probe=lambda: make_mock_ollama_client(False) and None)  # type: ignore[arg-type]
    from app.core.system_info import GpuDeviceInfo, GpuStatus

    router._gpu_probe = lambda: GpuStatus(
        available=True,
        probe_method="mock",
        devices=[GpuDeviceInfo(name="RTX 4060", total_vram_mb=8188, free_vram_mb=7200)],
    )
    store = CommandSpaceStore(settings.db_path)
    gateway = ModelGateway(models, pm, router, usage_store=store)

    try:
        resp = await gateway.generate(
            UnifiedGenerateRequest(
                model_id="local-coder-light",
                messages=[ChatMessage(role="user", content="Hello")],
            )
        )
        assert resp.content == "OK from Ollama"
        assert resp.load_duration_ms == 150.0
        assert resp.ttft_ms == 200.0
        assert resp.tokens_per_second == 40.0
        assert captured_payloads[0]["keep_alive"] == "5m"
        assert captured_payloads[0]["options"]["num_ctx"] == 8192

        # Stream error on local-qwen3-4b with routing fallback -> falls back cleanly to gpt-4o
        chunks = [
            c
            async for c in gateway.stream(
                UnifiedGenerateRequest(
                    model_id="local-qwen3-4b",
                    routing=RoutingRequest(),
                    messages=[ChatMessage(role="user", content="Stream test")],
                    allow_fallback=True,
                )
            )
        ]
        assert "".join(c.delta for c in chunks) == "Fallback ok"
        usage = gateway.get_usage_summary()
        assert usage.total_requests >= 2
        persisted_logs = await store.list_model_usage_logs()
        assert len(persisted_logs) >= 2
    finally:
        await pm.aclose()
        store.close()


async def test_e2e_readme_acceptance_workflow_with_qa_approval_and_pr(
    project_root: Path, tmp_path: Path
) -> None:
    """Section 11 acceptance test: 'Create a README.md file containing the sentence Hello from Violet Backend.'"""
    repo_dir = tmp_path / "repo"
    bare_remote = tmp_path / "remote.git"
    _init_git_repo(repo_dir)
    _init_git_repo(bare_remote, bare=True)

    token = "ghp_e2e_acceptance_token_123456"
    settings, _, creds = _make_settings(
        project_root,
        tmp_path,
        github_write=True,
        github_token=token,
    )
    settings.project_root = repo_dir

    agents = AgentRegistry.from_yaml(settings.agents_config_path)
    models = ModelRegistry.from_yaml(settings.models_config_path)

    def openai_handler(req: httpx.Request) -> httpx.Response:
        if not req.url.path.endswith("/chat/completions"):
            return httpx.Response(404)
        body = json.loads(req.content)
        msgs = body["messages"]
        sys_prompt = msgs[0]["content"]
        last = msgs[-1]

        # Coordinator / Chief Architect planning
        if "Analyze the user instruction and return JSON" in last.get("content", ""):
            plan = {
                "summary": "Plan README creation, independent QA verification, and PR publication.",
                "tasks": [
                    {
                        "title": "Create README.md",
                        "description": "Create README.md containing 'Hello from Violet Backend.'",
                        "assigned_agent_id": "backend_engineer",
                        "priority": 90,
                        "complexity": "medium",
                        "depends_on_indices": [],
                        "require_worktree": True,
                        "expected_outputs": ["README.md"],
                        "expected_content": {"README.md": "Hello from Violet Backend."},
                    },
                    {
                        "title": "Verify README.md QA",
                        "description": "Independently verify README.md exists and contains exact sentence.",
                        "assigned_agent_id": "qa_engineer",
                        "priority": 80,
                        "complexity": "low",
                        "depends_on_indices": [0],
                        "require_worktree": True,
                        "expected_outputs": ["README.md"],
                        "expected_content": {"README.md": "Hello from Violet Backend."},
                    },
                    {
                        "title": "Publish README PR",
                        "description": "Create branch, commit, push, and open PR for README.md.",
                        "assigned_agent_id": "git_manager",
                        "priority": 70,
                        "complexity": "low",
                        "depends_on_indices": [1],
                        "require_worktree": True,
                    },
                ],
            }
            return httpx.Response(200, json={"model": "gpt-4o", "choices": [{"message": {"content": json.dumps(plan)}}]})

        # Backend Engineer writes README.md
        if "Backend Engineer" in sys_prompt:
            if last["role"] != "tool":
                return httpx.Response(
                    200,
                    json={
                        "model": "gpt-4o",
                        "choices": [
                            {
                                "message": {
                                    "role": "assistant",
                                    "content": "",
                                    "tool_calls": [
                                        {
                                            "id": "be_write",
                                            "type": "function",
                                            "function": {
                                                "name": "fs__write_file",
                                                "arguments": json.dumps(
                                                    {
                                                        "path": "README.md",
                                                        "content": "# Violet Project\n\nHello from Violet Backend.\n",
                                                    }
                                                ),
                                            },
                                        }
                                    ],
                                }
                            }
                        ],
                    },
                )
            return httpx.Response(
                200,
                json={"model": "gpt-4o", "choices": [{"message": {"content": "Created README.md with requested text."}}]},
            )

        # QA Engineer reads README.md and reports structured result
        if "QA Engineer" in sys_prompt:
            tool_count = sum(1 for m in msgs if m["role"] == "tool")
            if tool_count == 0:
                return httpx.Response(
                    200,
                    json={
                        "model": "gpt-4o",
                        "choices": [
                            {
                                "message": {
                                    "role": "assistant",
                                    "content": "",
                                    "tool_calls": [
                                        {
                                            "id": "qa_read",
                                            "type": "function",
                                            "function": {
                                                "name": "fs__read_file",
                                                "arguments": json.dumps({"path": "README.md"}),
                                            },
                                        }
                                    ],
                                }
                            }
                        ],
                    },
                )
            if tool_count == 1:
                content = json.loads(last["content"])["output"]["content"]
                ok = "Hello from Violet Backend." in content
                return httpx.Response(
                    200,
                    json={
                        "model": "gpt-4o",
                        "choices": [
                            {
                                "message": {
                                    "role": "assistant",
                                    "content": "",
                                    "tool_calls": [
                                        {
                                            "id": "qa_rep",
                                            "type": "function",
                                            "function": {
                                                "name": "qa__report_result",
                                                "arguments": json.dumps(
                                                    {
                                                        "passed": ok,
                                                        "summary": "README.md verified" if ok else "Missing sentence",
                                                        "commands_run": ["fs.read_file(README.md)"],
                                                        "failed_checks": [] if ok else ["Missing sentence"],
                                                    }
                                                ),
                                            },
                                        }
                                    ],
                                }
                            }
                        ],
                    },
                )
            return httpx.Response(200, json={"model": "gpt-4o", "choices": [{"message": {"content": "QA passed."}}]})

        # Git Manager creates branch, configures remote, commits, pushes, opens PR
        if "Git Manager" in sys_prompt:
            tool_count = sum(1 for m in msgs if m["role"] == "tool")
            steps = [
                ("gm_1", "git__create_branch", {"branch_name": "feat/readme-hello"}),
                ("gm_2", "git__configure_remote", {"remote": "origin", "url": str(bare_remote)}),
                ("gm_3", "git__commit_changes", {"message": "docs: add README.md"}),
                ("gm_4", "git__push_branch", {"branch_name": "feat/readme-hello", "remote": "origin"}),
                (
                    "gm_5",
                    "github__create_pull_request",
                    {
                        "owner": "violetstar",
                        "repo": "demo",
                        "title": "docs: add README.md",
                        "head": "feat/readme-hello",
                        "base": "main",
                        "body": "Adds README.md verified by QA.",
                    },
                ),
            ]
            if tool_count < len(steps):
                cid, tname, targs = steps[tool_count]
                return httpx.Response(
                    200,
                    json={
                        "model": "gpt-4o",
                        "choices": [
                            {
                                "message": {
                                    "role": "assistant",
                                    "content": "",
                                    "tool_calls": [
                                        {
                                            "id": cid,
                                            "type": "function",
                                            "function": {"name": tname, "arguments": json.dumps(targs)},
                                        }
                                    ],
                                }
                            }
                        ],
                    },
                )
            return httpx.Response(
                200,
                json={"model": "gpt-4o", "choices": [{"message": {"content": "Opened PR #12 on violetstar/demo."}}]},
            )

        return httpx.Response(200, json={"model": "gpt-4o", "choices": [{"message": {"content": "Done"}}]})

    def github_api_h(req: httpx.Request) -> httpx.Response:
        if req.method == "POST" and req.url.path == "/repos/violetstar/demo/pulls":
            return httpx.Response(
                201,
                json={
                    "number": 12,
                    "title": "docs: add README.md",
                    "state": "open",
                    "draft": False,
                    "html_url": "https://github.com/violetstar/demo/pull/12",
                },
            )
        return httpx.Response(404)

    pm = ProviderManager(
        models,
        settings,
        creds,
        transports={"openai": httpx.MockTransport(openai_handler)},
        retry_base_delay=0.0,
    )
    wt_mgr = WorktreeManager(repo_dir, settings.workspace_dir)
    audit = ToolAuditLogStore()
    gh_engine = GitHubEngineeringEngine(
        settings,
        GitHubApiClient(creds, transport=httpx.MockTransport(github_api_h)),
        GitEngine(),
        wt_mgr,
        audit,
    )
    app = create_app(
        settings=settings,
        agent_registry=agents,
        model_registry=models,
        credential_resolver=creds,
        ollama_client=make_mock_ollama_client(connected=False),
        provider_manager=pm,
        github_engine=gh_engine,
    )

    with TestClient(app) as client:
        for aid in ("chief_architect", "backend_engineer", "qa_engineer", "git_manager"):
            client.put(
                f"/api/v1/agents/{aid}/model",
                json={"model_profile_id": "cloud-openai-reasoning", "allow_model_fallback": False},
            )
        proj = client.post("/api/v1/command/projects", json={"name": "Readme Proj", "repo_path": str(repo_dir)}).json()
        conv_id = client.get(f"/api/v1/command/conversations?project_id={proj['id']}").json()["conversations"][0]["id"]

        turn = client.post(
            f"/api/v1/command/conversations/{conv_id}/messages",
            json={"content": "Create a README.md file containing the sentence Hello from Violet Backend."},
        )
        assert turn.status_code == 201

        approved_actions: list[str] = []
        final_detail = None
        for _ in range(150):
            detail = client.get(f"/api/v1/command/conversations/{conv_id}").json()
            for t in detail["tasks"]:
                if t["state"] == "WAITING_FOR_APPROVAL":
                    act = t["requested_actions"][-1] if t["requested_actions"] else "unknown"
                    approved_actions.append(act)
                    client.post(
                        f"/api/v1/orchestrator/tasks/{t['id']}/approve",
                        json={"approved_by": "human_reviewer", "approve": True},
                    )
            if any(m.get("metadata", {}).get("final_summary") for m in detail["messages"]):
                final_detail = detail
                break
            time.sleep(0.05)

        assert final_detail is not None
        readme_path = settings.workspace_dir / "projects" / proj["id"] / "README.md"
        assert readme_path.exists()
        assert "Hello from Violet Backend." in readme_path.read_text(encoding="utf-8")
        assert approved_actions == ["git_commit", "github_push", "github_create_pr"]

        qa_res = client.get("/api/v1/orchestrator/qa/results").json()
        assert qa_res["count"] >= 1
        assert all(r["passed"] is True for r in qa_res["results"])

        pubs = client.get("/api/v1/github/publications").json()
        assert any(p["pr_url"] == "https://github.com/violetstar/demo/pull/12" for p in pubs["publications"])

        summary_msg = next(m for m in final_detail["messages"] if m.get("metadata", {}).get("final_summary"))
        assert "https://github.com/violetstar/demo/pull/12" in summary_msg["content"]
        assert summary_msg["metadata"]["published"] is True


async def test_pause_resume_idempotency_crash_recovery_and_failure_classification(
    project_root: Path, tmp_path: Path
) -> None:
    """Verify pause_task DB integrity, duplicate idempotency_key, crash recovery, and failure taxonomy."""
    settings, _, _ = _make_settings(project_root, tmp_path)
    agents = AgentRegistry.from_yaml(settings.agents_config_path)
    models = ModelRegistry.from_yaml(settings.models_config_path)
    ollama = make_mock_ollama_client(connected=False)
    from app.core.system_info import GpuStatus

    router = ModelRouter(models, settings, ollama, gpu_probe=lambda: GpuStatus(available=False, probe_method="mock"))
    pm = ProviderManager(models, settings, CredentialResolver(EnvSettings(_env_file=None)))
    gw = ModelGateway(models, pm, router)

    store = CommandSpaceStore(settings.db_path)
    ctx = SharedContextStore(command_store=store)
    bus = MessageBus(agents)
    logs = ExecutionLogStore(command_store=store)
    wt = WorktreeManager(project_root, settings.workspace_dir)

    gate = asyncio.Event()
    started = asyncio.Event()

    async def controllable_exec(agent: AgentDefinition, task: TaskRecord) -> AgentExecutionOutput:
        if "crash" in task.title.lower():
            raise RuntimeError("Simulated agent crash")
        if "timeout" in task.title.lower():
            raise ProviderTimeoutError("Simulated Ollama timeout", provider_id="ollama")
        if "pauseable" in task.title.lower():
            started.set()
            await gate.wait()
        return AgentExecutionOutput(content="ok", model_id="mock", provider_id="mock")

    runtime = AgentRuntime(agents, gw, router, ctx, bus, logs, custom_executor=controllable_exec)
    sched = TaskScheduler(
        settings,
        agents,
        runtime,
        PermissionEnforcer(settings.security),
        wt,
        logs,
        bus,
        ctx,
        command_store=store,
    )
    await sched.start()

    try:
        # 1. Duplicate idempotency_key returns existing task without creating a second one
        t1 = await sched.submit_task(
            TaskCreateRequest(
                title="Idempotent Task",
                description="Run once",
                assigned_agent_id="chief_architect",
                idempotency_key="req-abc-123",
            )
        )
        t1_dup = await sched.submit_task(
            TaskCreateRequest(
                title="Idempotent Task",
                description="Run once",
                assigned_agent_id="chief_architect",
                idempotency_key="req-abc-123",
            )
        )
        assert t1.id == t1_dup.id
        await sched.run_until_idle(timeout_seconds=5.0)

        # 2. Pause a running task -> stays PAUSED in both memory and SQLite (never CANCELLED!)
        p_task = await sched.submit_task(
            TaskCreateRequest(
                title="Pauseable Task",
                description="Wait for gate",
                assigned_agent_id="backend_engineer",
            )
        )
        await asyncio.wait_for(started.wait(), timeout=5.0)
        paused = await sched.pause_task(p_task.id)
        assert paused.state == TaskState.PAUSED
        persisted = await store.list_all_persisted_tasks()
        p_db = next(r for r in persisted if r["id"] == p_task.id)
        assert p_db["state"] == "PAUSED"
        gate.set()
        resumed = await sched.resume_task(p_task.id)
        assert resumed.state == TaskState.ASSIGNED
        await sched.run_until_idle(timeout_seconds=5.0)
        final_p = await sched.get_task(p_task.id)
        assert final_p is not None and final_p.state == TaskState.COMPLETED

        # 3. Crash & timeout failure classification
        crash_t = await sched.submit_task(
            TaskCreateRequest(
                title="Agent Crash Test",
                description="Should classify agent_crash",
                assigned_agent_id="backend_engineer",
            )
        )
        timeout_t = await sched.submit_task(
            TaskCreateRequest(
                title="Ollama Timeout Test",
                description="Should retry then classify timeout",
                assigned_agent_id="backend_engineer",
                max_retries=1,
            )
        )
        await sched.run_until_idle(timeout_seconds=5.0)
        c_rec = await sched.get_task(crash_t.id)
        to_rec = await sched.get_task(timeout_t.id)
        assert c_rec is not None and c_rec.state == TaskState.FAILED and c_rec.failure_category == "agent_crash"
        assert to_rec is not None and to_rec.state == TaskState.FAILED and to_rec.failure_category == "timeout"
        assert to_rec.retry_count == 1
        err_rows = await store.list_error_retries(task_id=timeout_t.id)
        assert len(err_rows) == 2

        # 4. Backend restart recovery: inject a persisted RUNNING task + shared context, restart scheduler
        await ctx.set("ctx-rec", "saved_key", {"step": 2}, author_agent_id="backend_engineer")
        interrupted_id = "task-interrupted01"
        await store.upsert_task_snapshot(
            interrupted_id,
            conversation_id=None,
            project_id=None,
            payload=TaskRecord(
                id=interrupted_id,
                title="Interrupted Task",
                description="Was running before crash",
                assigned_agent_id="chief_architect",
                priority=80,
                complexity="medium",
                timeout_seconds=30.0,
                max_retries=1,
                state=TaskState.RUNNING,
                slot_id="slot_0",
                created_at_utc="2026-12-06T00:00:00+00:00",
                updated_at_utc="2026-12-06T00:00:00+00:00",
            ).model_dump(),
        )
    finally:
        await sched.stop()

    # Recreate fresh context & scheduler against same SQLite DB
    ctx2 = SharedContextStore(command_store=store)
    sched2 = TaskScheduler(
        settings,
        agents,
        AgentRuntime(agents, gw, router, ctx2, bus, logs, custom_executor=controllable_exec),
        PermissionEnforcer(settings.security),
        wt,
        logs,
        bus,
        ctx2,
        command_store=store,
    )
    await sched2.start()
    try:
        restored_ctx = await ctx2.get("ctx-rec", "saved_key")
        assert restored_ctx is not None and restored_ctx.value == {"step": 2}
        await sched2.run_until_idle(timeout_seconds=5.0)
        recovered = await sched2.get_task(interrupted_id)
        assert recovered is not None and recovered.state == TaskState.COMPLETED
    finally:
        await sched2.stop()
        await pm.aclose()
        store.close()


async def test_qa_pipeline_catches_missing_file_and_wrong_content(tmp_path: Path) -> None:
    ws = tmp_path / "ws"
    ws.mkdir()
    (ws / "README.md").write_text("Wrong text\n", encoding="utf-8")
    task = TaskRecord(
        id="t-qa-fail",
        title="Verify README",
        description="Verify README",
        assigned_agent_id="backend_engineer",
        priority=50,
        complexity="low",
        timeout_seconds=30.0,
        max_retries=0,
        expected_outputs=["README.md", "MISSING.txt"],
        expected_content={"README.md": "Hello from Violet Backend."},
        created_at_utc="2026-12-06T00:00:00+00:00",
        updated_at_utc="2026-12-06T00:00:00+00:00",
    )
    qa = QAPipeline()
    report = await qa.verify_workspace(task, ws)
    assert report.passed is False
    assert any("MISSING.txt" in f for f in report.failed_checks)
    assert any("Content mismatch" in f for f in report.failed_checks)


async def test_security_hardening_auth_sandbox_terminal_and_permissions(
    project_root: Path, tmp_path: Path
) -> None:
    settings, _, creds = _make_settings(
        project_root, tmp_path, api_token="secret-violet-api-token-999"
    )
    agents = AgentRegistry.from_yaml(settings.agents_config_path)
    models = ModelRegistry.from_yaml(settings.models_config_path)

    # 1. API token auth middleware
    app = create_app(
        settings=settings,
        agent_registry=agents,
        model_registry=models,
        credential_resolver=creds,
        ollama_client=make_mock_ollama_client(connected=False),
    )
    with TestClient(app) as client:
        assert client.get("/health").status_code == 200
        assert client.get("/api/v1/agents").status_code == 401
        assert (
            client.get("/api/v1/agents", headers={"Authorization": "Bearer secret-violet-api-token-999"}).status_code
            == 200
        )

    # 2. ToolExecutor blocks external repo root & project_id traversal
    tools = build_default_tool_registry(settings, creds)
    executor = ToolExecutor(settings, agents, tools, ToolAuditLogStore())
    with pytest.raises(ToolPermissionDeniedError):
        await executor.execute(
            "fs.read_file",
            ToolExecuteRequest(
                agent_id="chief_architect",
                arguments={"path": "README.md"},
                project_repo_root=str(Path(project_root.anchor)),
            ),
        )
    with pytest.raises(ToolValidationError):
        await executor.execute(
            "fs.read_file",
            ToolExecuteRequest(
                agent_id="chief_architect",
                arguments={"path": "README.md"},
                project_id="../escape",
            ),
        )

    # 3. TerminalRunTool blocks python -u -c, node -e, npx -y
    for cmd in ("python -u -c print(1)", "node -e console.log(1)", "npx -y evil-pkg"):
        with pytest.raises(ToolPermissionDeniedError):
            await executor.execute(
                "terminal.run",
                ToolExecuteRequest(agent_id="qa_engineer", arguments={"command": cmd}),
            )

    # 4. PermissionEnforcer blocks unprivileged agent even for global approval-gated action
    enforcer = PermissionEnforcer(settings.security)
    research_agent = agents.get_agent("research_agent")
    assert research_agent is not None
    with pytest.raises(PermissionDeniedError):
        enforcer.evaluate(research_agent, ["delete_files"])
