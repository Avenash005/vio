"""Phase 6.1 tests: autonomous LLM tool calling, persistent workspaces, GitHub repo creation, QA remediation, model pinning, and full E2E Todo workflow."""

from __future__ import annotations

import json
import subprocess
import time
from pathlib import Path
from typing import Any

import httpx
import pytest
from fastapi.testclient import TestClient

from app.agents.registry import AgentRegistry
from app.core.config import CredentialResolver, EnvSettings, SecurityPolicyConfig, build_app_settings
from app.github.client import GitHubApiClient
from app.github.engine import GitHubEngineeringEngine
from app.github.errors import (
    GitApprovalRequiredError,
    GitHubApiError,
    GitHubWriteDisabledError,
    ProtectedBranchError,
)
from app.github.git_ops import GitEngine, validate_remote_url
from app.github.schemas import GitCommitRequest, GitHubRepoCreateRequest, GitPushRequest
from app.main import create_app
from app.models.errors import NoEligibleModelError
from app.models.gateway import ModelGateway
from app.models.provider_manager import ProviderManager
from app.models.registry import ModelRegistry
from app.models.router import ModelRouter
from app.models.schemas import (
    ChatMessage,
    InferenceRequest,
    RoutingRequest,
    TaskComplexity,
    ToolDefinitionSpec,
)
from app.orchestrator.context import SharedContextStore
from app.orchestrator.logs import ExecutionLogStore
from app.orchestrator.messaging import MessageBus
from app.orchestrator.permissions import PermissionEnforcer
from app.orchestrator.runtime import AgentRuntime
from app.orchestrator.scheduler import TaskScheduler
from app.orchestrator.schemas import TaskCreateRequest, TaskToolCall
from app.orchestrator.worktrees import WorktreeManager
from app.storage.store import CommandSpaceStore
from app.tools.audit import ToolAuditLogStore
from app.tools.bootstrap import build_default_tool_registry
from app.tools.errors import ToolPermissionDeniedError
from app.tools.executor import ToolExecutor
from app.tools.schemas import ToolExecuteRequest
from tests.conftest import make_mock_ollama_client


async def test_autonomous_tool_loop_iterations_prose_safety_and_providers(
    project_root: Path, tmp_path: Path
) -> None:
    """Verify structured provider tool calling, prose safety, and bounded max_iterations."""
    ws_dir = tmp_path / "ws"
    env = EnvSettings(
        _env_file=None,
        violet_workspace_dir=ws_dir,
        violet_log_dir=tmp_path / "logs",
        openai_api_key="sk-test",
        anthropic_api_key="ant-test",
        gemini_api_key="gem-test",
    )
    settings = build_app_settings(project_root=project_root, env_settings=env)
    models = ModelRegistry.from_yaml(settings.models_config_path)
    creds = CredentialResolver(env)

    # 1. Verify OpenAI, Anthropic, Gemini, and Ollama wire formats carry tools & parse tool_calls
    seen_payloads: dict[str, dict[str, Any]] = {}

    def openai_h(req: httpx.Request) -> httpx.Response:
        if req.url.path.endswith("/chat/completions"):
            body = json.loads(req.content)
            seen_payloads["openai"] = body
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
                                        "id": "call_1",
                                        "type": "function",
                                        "function": {
                                            "name": "fs__read_file",
                                            "arguments": json.dumps({"path": "README.md"}),
                                        },
                                    }
                                ],
                            },
                            "finish_reason": "tool_calls",
                        }
                    ],
                },
            )
        return httpx.Response(404)

    def anth_h(req: httpx.Request) -> httpx.Response:
        if req.url.path == "/v1/messages":
            body = json.loads(req.content)
            seen_payloads["anthropic"] = body
            return httpx.Response(
                200,
                json={
                    "model": "claude-sonnet-4-5",
                    "content": [
                        {
                            "type": "tool_use",
                            "id": "tu_1",
                            "name": "fs__read_file",
                            "input": {"path": "README.md"},
                        }
                    ],
                    "stop_reason": "tool_use",
                },
            )
        return httpx.Response(404)

    def gem_h(req: httpx.Request) -> httpx.Response:
        if req.url.path == "/v1beta/interactions":
            body = json.loads(req.content)
            seen_payloads["gemini"] = body
            return httpx.Response(
                200,
                json={
                    "status": "requires_action",
                    "outputs": [
                        {
                            "type": "function_call",
                            "id": "gc_1",
                            "name": "fs__read_file",
                            "arguments": {"path": "README.md"},
                        }
                    ],
                },
            )
        return httpx.Response(404)

    def oll_h(req: httpx.Request) -> httpx.Response:
        if req.url.path == "/api/chat":
            body = json.loads(req.content)
            seen_payloads["ollama"] = body
            return httpx.Response(
                200,
                json={
                    "model": body["model"],
                    "message": {
                        "role": "assistant",
                        "content": "",
                        "tool_calls": [
                            {
                                "id": "oc_1",
                                "function": {
                                    "name": "fs__read_file",
                                    "arguments": {"path": "README.md"},
                                },
                            }
                        ],
                    },
                    "done": True,
                },
            )
        return httpx.Response(404)

    pm = ProviderManager(
        models,
        settings,
        creds,
        transports={
            "openai": httpx.MockTransport(openai_h),
            "anthropic": httpx.MockTransport(anth_h),
            "gemini": httpx.MockTransport(gem_h),
            "ollama": httpx.MockTransport(oll_h),
        },
        retry_base_delay=0.0,
    )
    tool_spec = [
        ToolDefinitionSpec(
            name="fs__read_file",
            description="Read file",
            parameters={"type": "object", "properties": {"path": {"type": "string"}}},
        )
    ]
    inf = InferenceRequest(
        model="m",
        messages=[ChatMessage(role="user", content="Read README.md")],
        tools=tool_spec,
    )
    for pid in ("openai", "anthropic", "gemini", "ollama"):
        resp = await pm.get_provider(pid).generate(inf)  # type: ignore[union-attr]
        assert len(resp.tool_calls) == 1
        assert resp.tool_calls[0].name == "fs__read_file"
        assert resp.tool_calls[0].arguments == {"path": "README.md"}
        assert "tools" in seen_payloads[pid]

    # 2. Verify AgentRuntime prose safety (never executes tools from plain text) + max_iterations cap
    agents = AgentRegistry.from_yaml(settings.agents_config_path)
    agents.set_model_assignment("frontend_engineer", "cloud-openai-reasoning")
    agents.set_model_assignment("backend_engineer", "cloud-openai-reasoning")
    audit = ToolAuditLogStore()
    tool_reg = build_default_tool_registry(settings, creds)
    tool_exec = ToolExecutor(settings, agents, tool_reg, audit)

    loop_mode = "prose"

    def runtime_openai_h(req: httpx.Request) -> httpx.Response:
        if loop_mode == "prose":
            # Prose mentions a tool name + JSON args, WITHOUT structured tool_calls
            return httpx.Response(
                200,
                json={
                    "model": "gpt-4o",
                    "choices": [
                        {
                            "message": {
                                "role": "assistant",
                                "content": 'Please run fs.write_file({"path": "frontend/hack.txt", "content": "nope"})',
                            },
                            "finish_reason": "stop",
                        }
                    ],
                },
            )
        # Infinite loop: always asks for list_dir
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
                                    "id": "loop_call",
                                    "type": "function",
                                    "function": {"name": "fs__list_dir", "arguments": '{"path": "."}'},
                                }
                            ],
                        },
                        "finish_reason": "tool_calls",
                    }
                ],
            },
        )

    pm2 = ProviderManager(
        models,
        settings,
        creds,
        transports={"openai": httpx.MockTransport(runtime_openai_h)},
        retry_base_delay=0.0,
    )
    router = ModelRouter(models, settings, make_mock_ollama_client(connected=False))
    gw = ModelGateway(models, pm2, router)
    ctx = SharedContextStore()
    rt = AgentRuntime(
        agents,
        gw,
        router,
        ctx,
        MessageBus(agents),
        ExecutionLogStore(),
        tool_registry=tool_reg,
        tool_executor=tool_exec,
    )

    prose_task = TaskCreateRequest(
        title="Prose Only",
        description="Respond in prose",
        assigned_agent_id="frontend_engineer",
    )
    from app.orchestrator.schemas import TaskRecord
    from app.orchestrator.state import TaskState

    rec = TaskRecord(
        id="t-prose",
        title=prose_task.title,
        description=prose_task.description,
        assigned_agent_id="frontend_engineer",
        priority=50,
        complexity=TaskComplexity.MEDIUM,
        timeout_seconds=10.0,
        max_retries=0,
        max_tool_iterations=2,
        created_at_utc="2026-01-01T00:00:00Z",
        updated_at_utc="2026-01-01T00:00:00Z",
        state=TaskState.RUNNING,
    )
    out = await rt.execute(rec)
    assert "fs.write_file" in out.content
    assert not (ws_dir / "frontend" / "hack.txt").exists()
    assert await audit.list_logs(task_id="t-prose") == []

    loop_mode = "infinite"
    rec_loop = rec.model_copy(update={"id": "t-loop", "max_tool_iterations": 2})
    with pytest.raises(RuntimeError, match="maximum tool-calling iterations"):
        await rt.execute(rec_loop)


async def test_model_pinning_fallback_config_and_unavailable_reporting(
    project_root: Path, tmp_path: Path
) -> None:
    """Verify strict model pinning vs reported fallback (never misreporting model used)."""
    # Only OpenAI is configured; Gemini & Anthropic keys are missing
    env = EnvSettings(
        _env_file=None,
        violet_workspace_dir=tmp_path / "ws",
        violet_log_dir=tmp_path / "logs",
        openai_api_key="sk-pinned-test",
    )
    settings = build_app_settings(project_root=project_root, env_settings=env)
    models = ModelRegistry.from_yaml(settings.models_config_path)
    agents = AgentRegistry.from_yaml(settings.agents_config_path)
    creds = CredentialResolver(env)
    ollama = make_mock_ollama_client(connected=False)
    router = ModelRouter(models, settings, ollama)

    # Strict pinning (allow_fallback=False) fails fast when pinned model is unavailable
    with pytest.raises(NoEligibleModelError, match="Pinned model 'cloud-gemini-reasoning' is unavailable"):
        await router.route(
            RoutingRequest(
                preferred_model_id="cloud-gemini-reasoning",
                allow_fallback=False,
            )
        )

    # Configurable fallback reports preferred unavailable + actual fallback selected
    dec = await router.route(
        RoutingRequest(
            preferred_model_id="cloud-gemini-reasoning",
            allow_fallback=True,
        )
    )
    assert dec.preferred_model_id == "cloud-gemini-reasoning"
    assert dec.preferred_model_available is False
    assert dec.fallback_used is True
    assert dec.selected_model.id != "cloud-gemini-reasoning"
    assert dec.selected_provider_id == "openai"

    # End-to-end in Scheduler + CommandSpaceStore: unavailable preferred model emits notice & uses real model
    cmd = CommandSpaceStore(tmp_path / "cmd.db")
    try:
        def openai_h(req: httpx.Request) -> httpx.Response:
            return httpx.Response(
                200,
                json={"model": "gpt-4o", "choices": [{"message": {"content": "Actual GPT-4o reply"}, "finish_reason": "stop"}]},
            )

        pm = ProviderManager(
            models, settings, creds, transports={"openai": httpx.MockTransport(openai_h)}, retry_base_delay=0.0
        )
        gw = ModelGateway(models, pm, router)
        ctx = SharedContextStore()
        bus = MessageBus(agents)
        logs = ExecutionLogStore()
        rt = AgentRuntime(agents, gw, router, ctx, bus, logs)
        sched = TaskScheduler(
            settings,
            agents,
            rt,
            PermissionEnforcer(settings.security),
            WorktreeManager(project_root, settings.workspace_dir),
            logs,
            bus,
            ctx,
            command_store=cmd,
        )
        await sched.update_agent_model_assignment(
            "frontend_engineer",
            "cloud-gemini-reasoning",
            "gemini",
            allow_model_fallback=True,
        )
        proj = await cmd.create_project(name="Fallback Audit", repo_path=".")
        conv = await cmd.create_conversation(project_id=proj.id, title="Run")
        t = await sched.submit_task(
            TaskCreateRequest(
                title="Test fallback telemetry",
                description="Explain work",
                assigned_agent_id="frontend_engineer",
                context_id=proj.context_id,
                conversation_id=conv.id,
                project_id=proj.id,
            )
        )
        await sched.run_until_idle(timeout_seconds=10.0)
        done = await sched.get_task(t.id)
        assert done is not None
        assert done.assigned_model_id == "cloud-openai-reasoning"
        assert done.assigned_provider_id == "openai"
        assert done.model_fallback_used is True
        assert done.model_selection_note and "cloud-gemini-reasoning" in done.model_selection_note

        msgs = await cmd.list_messages(conv.id)
        completion_msgs = [m for m in msgs if m.message_kind == "completion"]
        assert completion_msgs
        assert completion_msgs[-1].model_id == "cloud-openai-reasoning"
        assert completion_msgs[-1].provider_id == "openai"
        assert any(
            m.message_kind == "blocker" and "cloud-gemini-reasoning" in m.content for m in msgs
        )
    finally:
        cmd.close()


async def test_persistent_project_workspace_isolation_and_permissions(
    project_root: Path, tmp_path: Path
) -> None:
    """Verify cross-project file boundaries, frontend root files, and persistent workspace cleanup."""
    ws_dir = tmp_path / "ws"
    repo_a = tmp_path / "repo_a"
    repo_b = tmp_path / "repo_b"
    repo_a.mkdir()
    repo_b.mkdir()

    env = EnvSettings(
        _env_file=None,
        violet_workspace_dir=ws_dir,
        violet_log_dir=tmp_path / "logs",
    )
    settings = build_app_settings(project_root=project_root, env_settings=env)
    settings.project_root = repo_a
    agents = AgentRegistry.from_yaml(settings.agents_config_path)
    creds = CredentialResolver(env)
    reg = build_default_tool_registry(settings, creds)
    executor = ToolExecutor(settings, agents, reg, ToolAuditLogStore())

    # Frontend engineer can write root project files in proj-a workspace
    res_pkg = await executor.execute(
        "fs.write_file",
        ToolExecuteRequest(
            agent_id="frontend_engineer",
            project_id="proj-a",
            project_repo_root=str(repo_a),
            arguments={"path": "package.json", "content": '{"name": "to"}'},
        ),
    )
    assert res_pkg.output["bytes_written"] > 0
    assert (ws_dir / "projects" / "proj-a" / "package.json").exists()

    # Frontend engineer still blocked from writing backend code even in proj-a
    with pytest.raises(ToolPermissionDeniedError):
        await executor.execute(
            "fs.write_file",
            ToolExecuteRequest(
                agent_id="frontend_engineer",
                project_id="proj-a",
                project_repo_root=str(repo_a),
                arguments={"path": "backend/secret.py", "content": "x = 1"},
            ),
        )

    # Cross-project access (proj-a trying to use or traverse into proj-b) is denied
    (ws_dir / "projects" / "proj-b").mkdir(parents=True, exist_ok=True)
    with pytest.raises(ToolPermissionDeniedError, match="Cross-project"):
        await executor.execute(
            "fs.read_file",
            ToolExecuteRequest(
                agent_id="frontend_engineer",
                project_id="proj-a",
                project_repo_root=str(repo_a),
                working_dir=str(ws_dir / "projects" / "proj-b"),
                arguments={"path": "package.json"},
            ),
        )

    # WorktreeManager preserves project workspace on task release and deletes only on explicit cleanup
    wt = WorktreeManager(repo_a, ws_dir)
    info = await wt.acquire(
        task_id="t1",
        agent_id="frontend_engineer",
        target_paths=["src/App.tsx"],
        create_worktree=True,
        project_id="proj-a",
        project_repo_root=repo_a,
    )
    assert info is not None and info.persistent is True
    await wt.release("t1", cleanup_directory=True)
    assert Path(info.path).exists()
    assert await wt.cleanup_project_workspace("proj-a", project_repo_root=repo_a) is True
    assert not Path(info.path).exists()


async def test_github_create_repo_and_git_operations_security_gates(
    project_root: Path, tmp_path: Path
) -> None:
    """Verify repo creation endpoint/engine/tool, remote URL safety, and initial push protection."""
    # 1. Default settings keep github_write_enabled=False and block creation & push
    repo_local = tmp_path / "todo_repo"
    bare_remote = tmp_path / "remote.git"
    subprocess.run(["git", "init", "--bare", str(bare_remote)], check=True, capture_output=True)

    env = EnvSettings(
        _env_file=None,
        violet_workspace_dir=tmp_path / "ws",
        violet_log_dir=tmp_path / "logs",
        github_token="ghp_audit_secret_token",
    )
    disabled_settings = build_app_settings(project_root=project_root, env_settings=env).model_copy(
        update={"project_root": repo_local}
    )
    assert disabled_settings.security.github_write_enabled is False

    def gh_mock(req: httpx.Request) -> httpx.Response:
        if req.method == "POST" and req.url.path == "/user/repos":
            body = json.loads(req.content)
            if body["name"] == "conflict-repo":
                return httpx.Response(422, json={"message": "name already exists on this account"})
            if body["name"] == "forbidden-repo":
                return httpx.Response(403, json={"message": "Resource not accessible by integration"})
            return httpx.Response(
                201,
                json={
                    "name": body["name"],
                    "full_name": f"octocat/{body['name']}",
                    "owner": {"login": "octocat"},
                    "private": body["private"],
                    "default_branch": "main",
                    "html_url": f"https://github.com/octocat/{body['name']}",
                    "clone_url": f"https://github.com/octocat/{body['name']}.git",
                    "ssh_url": f"git@github.com:octocat/{body['name']}.git",
                },
            )
        if req.url.path == "/user":
            return httpx.Response(200, json={"login": "octocat"}, headers={"x-oauth-scopes": "repo"})
        return httpx.Response(404)

    git_engine = GitEngine()
    wt_mgr = WorktreeManager(repo_local, disabled_settings.workspace_dir)
    audit = ToolAuditLogStore()
    disabled_gh = GitHubEngineeringEngine(
        disabled_settings,
        GitHubApiClient(CredentialResolver(env), transport=httpx.MockTransport(gh_mock)),
        git_engine,
        wt_mgr,
        audit,
    )
    with pytest.raises(GitHubWriteDisabledError):
        await disabled_gh.create_repository(
            GitHubRepoCreateRequest(name="to", approved=True, approved_by="tester")
        )

    # Embedded credential remote URLs rejected
    with pytest.raises(Exception, match="Embedded credentials"):
        validate_remote_url("https://user:secret@github.com/octocat/to.git")

    # 2. Enable github_write_enabled in test instance to verify approval gates + REST route
    enabled_settings = disabled_settings.model_copy(
        update={
            "security": SecurityPolicyConfig(
                github_write_enabled=True,
                require_approval_for=disabled_settings.security.require_approval_for,
            )
        }
    )
    enabled_gh = GitHubEngineeringEngine(
        enabled_settings,
        GitHubApiClient(CredentialResolver(env), transport=httpx.MockTransport(gh_mock)),
        git_engine,
        wt_mgr,
        audit,
    )
    with pytest.raises(GitApprovalRequiredError):
        await enabled_gh.create_repository(GitHubRepoCreateRequest(name="to", approved=False))

    created = await enabled_gh.create_repository(
        GitHubRepoCreateRequest(name="to", description="Todo app", approved=True, approved_by="tester")
    )
    assert created.html_url == "https://github.com/octocat/to"
    assert created.clone_url == "https://github.com/octocat/to.git"

    with pytest.raises(GitHubApiError, match="422"):
        await enabled_gh.create_repository(
            GitHubRepoCreateRequest(name="conflict-repo", approved=True, approved_by="tester")
        )

    # Verify REST POST /api/v1/github/repos and git init/remote/initial push + existing protected branch block
    app = create_app(settings=enabled_settings, github_engine=enabled_gh, credential_resolver=CredentialResolver(env))
    with TestClient(app) as client:
        r_no_app = client.post("/api/v1/github/repos", json={"name": "to", "approved": False})
        assert r_no_app.status_code == 409
        r_ok = client.post(
            "/api/v1/github/repos",
            json={"name": "to", "approved": True, "approved_by": "tester"},
        )
        assert r_ok.status_code == 201
        assert r_ok.json()["html_url"] == "https://github.com/octocat/to"

    await enabled_gh.init_repository(
        # Init standalone local repo
        request=type("Req", (), {"default_branch": "main", "task_id": None, "working_dir": str(repo_local), "agent_id": "git_manager"})()  # type: ignore[arg-type]
    ) if False else None
    await git_engine.init_repository(repo_local, default_branch="main")
    (repo_local / "index.html").write_text("<h1>Todo</h1>", encoding="utf-8")
    await enabled_gh.commit_changes(
        GitCommitRequest(message="feat: initial todo", approved=True, approved_by="tester")
    )
    await git_engine.configure_remote(repo_local, remote="origin", url=str(bare_remote))

    # Normal push to main without initial_publication=True is strictly forbidden
    with pytest.raises(ProtectedBranchError):
        await enabled_gh.push_branch(
            GitPushRequest(branch_name="main", initial_publication=False, approved=True, approved_by="tester")
        )

    # Initial publication to brand-new remote without existing main succeeds
    pushed = await enabled_gh.push_branch(
        GitPushRequest(branch_name="main", initial_publication=True, approved=True, approved_by="tester")
    )
    assert pushed.pushed is True
    assert pushed.branch_name == "main"

    # Subsequent push to main NOW fails because remote main already exists!
    (repo_local / "second.txt").write_text("x", encoding="utf-8")
    await enabled_gh.commit_changes(
        GitCommitRequest(message="chore: update", approved=True, approved_by="tester")
    )
    with pytest.raises(ProtectedBranchError, match="already exists"):
        await enabled_gh.push_branch(
            GitPushRequest(branch_name="main", initial_publication=True, approved=True, approved_by="tester")
        )


def test_qa_remediation_retry_limit_blocks_infinite_loops(
    project_root: Path, tmp_path: Path
) -> None:
    """Verify QA failure triggers bounded remediation and blocks publication when exhausted."""
    ws_dir = tmp_path / "ws"
    repo_dir = tmp_path / "repo"
    repo_dir.mkdir()

    env = EnvSettings(
        _env_file=None,
        violet_workspace_dir=ws_dir,
        violet_log_dir=tmp_path / "logs",
        violet_db_path=tmp_path / "cmd.db",
        openai_api_key="sk-qa-limit",
    )
    settings = build_app_settings(project_root=project_root, env_settings=env).model_copy(
        update={"project_root": repo_dir}
    )
    settings.orchestrator.max_remediation_attempts = 1
    agents = AgentRegistry.from_yaml(settings.agents_config_path)
    models = ModelRegistry.from_yaml(settings.models_config_path)
    creds = CredentialResolver(env)

    qa_runs = 0

    def openai_h(req: httpx.Request) -> httpx.Response:
        nonlocal qa_runs
        body = json.loads(req.content)
        msgs = body["messages"]
        last = msgs[-1]
        if any("You are the QA Engineer" in m.get("content", "") for m in msgs if m["role"] == "system"):
            if last["role"] == "user":
                qa_runs += 1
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
                                            "id": f"qa_{qa_runs}",
                                            "type": "function",
                                            "function": {
                                                "name": "terminal__run",
                                                "arguments": json.dumps({"command": "python -m nonexistent_check"}),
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
                json={"model": "gpt-4o", "choices": [{"message": {"content": "Still failing"}, "finish_reason": "stop"}]},
            )
        if any("Analyze the user instruction" in m.get("content", "") for m in msgs):
            plan = {
                "summary": "Build and verify Todo app then publish",
                "tasks": [
                    {"title": "Implement UI", "description": "Build app", "assigned_agent_id": "frontend_engineer", "priority": 90, "complexity": "medium", "depends_on_indices": [], "require_worktree": True},
                    {"title": "Verify QA", "description": "Run tests", "assigned_agent_id": "qa_engineer", "priority": 80, "complexity": "medium", "depends_on_indices": [0], "require_worktree": True},
                    {"title": "Publish Repo", "description": "Push repo", "assigned_agent_id": "git_manager", "priority": 70, "complexity": "low", "depends_on_indices": [1], "require_worktree": True},
                ],
            }
            return httpx.Response(200, json={"model": "gpt-4o", "choices": [{"message": {"content": json.dumps(plan)}, "finish_reason": "stop"}]})
        return httpx.Response(200, json={"model": "gpt-4o", "choices": [{"message": {"content": "Attempted fix"}, "finish_reason": "stop"}]})

    pm = ProviderManager(models, settings, creds, transports={"openai": httpx.MockTransport(openai_h)}, retry_base_delay=0.0)
    app = create_app(
        settings=settings,
        agent_registry=agents,
        model_registry=models,
        credential_resolver=creds,
        ollama_client=make_mock_ollama_client(connected=False),
        provider_manager=pm,
    )
    with TestClient(app) as client:
        client.put("/api/v1/agents/chief_architect/model", json={"model_profile_id": "cloud-openai-reasoning"})
        client.put("/api/v1/agents/frontend_engineer/model", json={"model_profile_id": "cloud-openai-reasoning"})
        client.put("/api/v1/agents/qa_engineer/model", json={"model_profile_id": "cloud-openai-reasoning"})
        client.put("/api/v1/agents/git_manager/model", json={"model_profile_id": "cloud-openai-reasoning"})

        turn = client.post(
            "/api/v1/command/conversations/conv-default/messages",
            json={"content": "Create a React TypeScript Todo app, test it, and push to GitHub."},
        )
        assert turn.status_code == 201

        detail = None
        for _ in range(80):
            detail = client.get("/api/v1/command/conversations/conv-default").json()
            msgs = detail["messages"]
            if any(m.get("metadata", {}).get("final_summary") for m in msgs):
                break
            time.sleep(0.05)

        assert detail is not None
        tasks = detail["tasks"]
        qa_tasks = [t for t in tasks if t["assigned_agent_id"] == "qa_engineer"]
        git_tasks = [t for t in tasks if t["assigned_agent_id"] == "git_manager"]
        # Bounded to initial QA + 1 remediation rerun (max_remediation_attempts=1)
        assert len(qa_tasks) == 2
        assert all(t["state"] == "FAILED" for t in qa_tasks)
        assert len(git_tasks) == 1 and git_tasks[0]["state"] == "BLOCKED"
        final_msgs = [m for m in detail["messages"] if m.get("metadata", {}).get("final_summary")]
        assert final_msgs
        assert final_msgs[-1]["metadata"]["published"] is False
        assert "Not published" in final_msgs[-1]["content"]


def test_end_to_end_todo_app_autonomous_workflow(project_root: Path, tmp_path: Path) -> None:
    """Full end-to-end mocked simulation of the Todo React+TS build, QA remediation, repo creation, and approved push."""
    ws_dir = tmp_path / "ws"
    repo_dir = tmp_path / "base_empty"
    bare_remote = tmp_path / "remote_to.git"
    repo_dir.mkdir()
    subprocess.run(["git", "init", "--bare", str(bare_remote)], check=True, capture_output=True)

    env = EnvSettings(
        _env_file=None,
        violet_workspace_dir=ws_dir,
        violet_log_dir=tmp_path / "logs",
        violet_db_path=tmp_path / "cmd.db",
        openai_api_key="sk-e2e-openai",
        anthropic_api_key="ant-e2e-anthropic",
        gemini_api_key="gem-e2e-gemini",
        github_token="ghp_e2e_secret_123456",
    )
    base_settings = build_app_settings(project_root=project_root, env_settings=env)
    # Test instance enables github_write_enabled ONLY in isolated temp app settings while keeping approval gates strict
    settings = base_settings.model_copy(
        update={
            "project_root": repo_dir,
            "security": SecurityPolicyConfig(
                github_write_enabled=True,
                require_approval_for=base_settings.security.require_approval_for,
            ),
        }
    )
    agents = AgentRegistry.from_yaml(settings.agents_config_path)
    models = ModelRegistry.from_yaml(settings.models_config_path)
    creds = CredentialResolver(env)

    # Scripted realistic provider handlers simulating autonomous tool calling per agent role
    def openai_h(req: httpx.Request) -> httpx.Response:
        if req.url.path.endswith("/chat/completions"):
            body = json.loads(req.content)
            msgs = body["messages"]
            sys_prompt = msgs[0]["content"]
            last = msgs[-1]

            if "Analyze the user instruction" in last.get("content", ""):
                plan = {
                    "summary": "Decomposed Todo React+TS build, QA test & remediation, and GitHub publish.",
                    "tasks": [
                        {
                            "title": "Build Responsive React + TS Todo App",
                            "description": "Create package.json, index.html, and src/App.tsx for responsive Todo app.",
                            "assigned_agent_id": "frontend_engineer",
                            "priority": 90,
                            "complexity": "medium",
                            "depends_on_indices": [],
                            "require_worktree": True,
                        },
                        {
                            "title": "Verify Todo App via QA Suite",
                            "description": "Run automated verification and report structured results.",
                            "assigned_agent_id": "qa_engineer",
                            "priority": 80,
                            "complexity": "medium",
                            "depends_on_indices": [0],
                            "require_worktree": True,
                        },
                        {
                            "title": "Create GitHub Repo 'to' and Publish",
                            "description": "Initialize git, create repo 'to', commit, and push initial main.",
                            "assigned_agent_id": "git_manager",
                            "priority": 70,
                            "complexity": "low",
                            "depends_on_indices": [1],
                            "require_worktree": True,
                        },
                    ],
                }
                return httpx.Response(
                    200,
                    json={"model": "gpt-4o", "choices": [{"message": {"content": json.dumps(plan)}, "finish_reason": "stop"}], "usage": {"prompt_tokens": 20, "completion_tokens": 30, "total_tokens": 50}},
                )

            if "QA Engineer" in sys_prompt:
                if last["role"] == "user":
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
                                                "id": "qa_run_cmd",
                                                "type": "function",
                                                "function": {
                                                    "name": "terminal__run",
                                                    "arguments": json.dumps({"command": "python src/check_todo.py"}),
                                                },
                                            }
                                        ],
                                    }
                                }
                            ],
                        },
                    )
                if last["role"] == "tool" and last.get("tool_call_id") == "qa_run_cmd":
                    tool_payload = json.loads(last["content"])
                    exit_code = tool_payload["output"]["exit_code"]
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
                                                            "passed": exit_code == 0,
                                                            "summary": "Todo check passed" if exit_code == 0 else "Missing toggleTodo handler in App.tsx",
                                                            "commands_run": ["python src/check_todo.py"],
                                                            "failed_checks": [] if exit_code == 0 else ["src/check_todo.py returned exit_code=1"],
                                                            "responsible_agent_id": "frontend_engineer",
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
                    json={"model": "gpt-4o", "choices": [{"message": {"content": "QA check finished."}, "finish_reason": "stop"}]},
                )

        return httpx.Response(404)

    fe_step_counter = {"fix": False}

    def gemini_h(req: httpx.Request) -> httpx.Response:
        if req.url.path == "/v1beta/interactions":
            body = json.loads(req.content)
            inp = body["input"]
            # Detect whether this is remediation fix or initial build
            inp_str = json.dumps(inp)
            tool_count = (
                sum(
                    1
                    for item in inp
                    if isinstance(item, dict)
                    and (
                        item.get("type") == "function_result"
                        or (item.get("role") == "user" and isinstance(item.get("content"), list))
                    )
                )
                if isinstance(inp, list)
                else 0
            )
            if "Fix QA failure" in inp_str:
                if tool_count == 0:
                    return httpx.Response(
                        200,
                        json={
                            "status": "requires_action",
                            "outputs": [
                                {
                                    "type": "function_call",
                                    "id": "fe_fix_1",
                                    "name": "fs__write_file",
                                    "arguments": {
                                        "path": "src/App.tsx",
                                        "content": "export const App = () => <main className='responsive-todo'>Todo toggleTodo</main>;\n",
                                    },
                                }
                            ],
                        },
                    )
                return httpx.Response(
                    200,
                    json={"status": "completed", "outputs": [{"type": "text", "text": "Fixed toggleTodo in src/App.tsx."}]},
                )

            # Initial build creates package.json, index.html, buggy src/App.tsx, and verification script
            if tool_count == 0:
                return httpx.Response(
                    200,
                    json={
                        "status": "requires_action",
                        "outputs": [
                            {
                                "type": "function_call",
                                "id": "fe_1",
                                "name": "fs__write_file",
                                "arguments": {"path": "package.json", "content": '{"name": "to", "private": true}'},
                            },
                            {
                                "type": "function_call",
                                "id": "fe_2",
                                "name": "fs__write_file",
                                "arguments": {"path": "index.html", "content": "<!doctype html><html><body><div id='root'></div></body></html>"},
                            },
                            {
                                "type": "function_call",
                                "id": "fe_3",
                                "name": "fs__write_file",
                                "arguments": {
                                    "path": "src/App.tsx",
                                    "content": "export const App = () => <main>Broken Todo</main>;\n",
                                },
                            },
                            {
                                "type": "function_call",
                                "id": "fe_4",
                                "name": "fs__write_file",
                                "arguments": {
                                    "path": "src/check_todo.py",
                                    "content": "import pathlib, sys\ntxt = pathlib.Path('src/App.tsx').read_text()\nsys.exit(0 if 'toggleTodo' in txt else 1)\n",
                                },
                            },
                        ],
                    },
                )
            return httpx.Response(
                200,
                json={"status": "completed", "outputs": [{"type": "text", "text": "Created responsive React+TS Todo workspace files."}]},
            )
        return httpx.Response(404)

    def anthropic_h(req: httpx.Request) -> httpx.Response:
        if req.url.path == "/v1/messages":
            body = json.loads(req.content)
            msgs = body["messages"]
            # Count prior tool results to step cleanly: init -> create_repo -> configure_remote -> commit -> push -> done
            tool_results_count = sum(
                1
                for m in msgs
                if m["role"] == "user"
                and isinstance(m.get("content"), list)
                and any(isinstance(b, dict) and b.get("type") == "tool_result" for b in m["content"])
            )
            if tool_results_count == 0:
                call = ("gm_1", "git__init_repository", {"default_branch": "main"})
            elif tool_results_count == 1:
                call = ("gm_2", "github__create_repository", {"name": "to", "description": "Responsive React+TS Todo app"})
            elif tool_results_count == 2:
                # Point git remote at isolated local bare repo so real git push works cleanly offline!
                call = ("gm_3", "git__configure_remote", {"remote": "origin", "url": str(bare_remote)})
            elif tool_results_count == 3:
                call = ("gm_4", "git__commit_changes", {"message": "feat: build responsive React + TypeScript Todo app"})
            elif tool_results_count == 4:
                call = ("gm_5", "git__push_branch", {"branch_name": "main", "remote": "origin", "initial_publication": True})
            else:
                return httpx.Response(
                    200,
                    json={
                        "model": "claude-sonnet-4-5",
                        "content": [{"type": "text", "text": "Initialized git, created https://github.com/octocat/to, committed and pushed main."}],
                        "stop_reason": "end_turn",
                    },
                )
            return httpx.Response(
                200,
                json={
                    "model": "claude-sonnet-4-5",
                    "content": [{"type": "tool_use", "id": call[0], "name": call[1], "input": call[2]}],
                    "stop_reason": "tool_use",
                },
            )
        return httpx.Response(404)

    def github_api_h(req: httpx.Request) -> httpx.Response:
        assert req.headers["authorization"] == "Bearer ghp_e2e_secret_123456"
        if req.method == "POST" and req.url.path == "/user/repos":
            body = json.loads(req.content)
            return httpx.Response(
                201,
                json={
                    "name": body["name"],
                    "full_name": f"octocat/{body['name']}",
                    "owner": {"login": "octocat"},
                    "private": body["private"],
                    "default_branch": "main",
                    "html_url": f"https://github.com/octocat/{body['name']}",
                    "clone_url": f"https://github.com/octocat/{body['name']}.git",
                    "ssh_url": f"git@github.com:octocat/{body['name']}.git",
                },
            )
        return httpx.Response(404)

    pm = ProviderManager(
        models,
        settings,
        creds,
        transports={
            "openai": httpx.MockTransport(openai_h),
            "gemini": httpx.MockTransport(gemini_h),
            "anthropic": httpx.MockTransport(anthropic_h),
        },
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
        # Configure per-agent pinned models
        assert client.put("/api/v1/agents/chief_architect/model", json={"model_profile_id": "cloud-openai-reasoning", "allow_model_fallback": False}).status_code == 200
        assert client.put("/api/v1/agents/frontend_engineer/model", json={"model_profile_id": "cloud-gemini-reasoning", "allow_model_fallback": False}).status_code == 200
        assert client.put("/api/v1/agents/qa_engineer/model", json={"model_profile_id": "cloud-openai-reasoning", "allow_model_fallback": False}).status_code == 200
        assert client.put("/api/v1/agents/git_manager/model", json={"model_profile_id": "cloud-anthropic-coding", "allow_model_fallback": False}).status_code == 200

        proj = client.post(
            "/api/v1/command/projects",
            json={"name": "Todo E2E", "repo_path": str(repo_dir)},
        ).json()
        convs = client.get(f"/api/v1/command/conversations?project_id={proj['id']}").json()
        conv_id = convs["conversations"][0]["id"]

        prompt = "Create a responsive React + TypeScript Todo application, create a GitHub repository named to, test it, and push the completed project."
        turn = client.post(
            f"/api/v1/command/conversations/{conv_id}/messages",
            json={"content": prompt},
        )
        assert turn.status_code == 201

        # Wait through QA failure -> Frontend remediation -> QA pass -> Git Manager approval pause (3 sequential approvals: github_create_repo, git_commit, github_push)
        approved_seq: list[str] = []
        final_detail = None
        for _ in range(150):
            detail = client.get(f"/api/v1/command/conversations/{conv_id}").json()
            for t in detail["tasks"]:
                if t["state"] == "WAITING_FOR_APPROVAL":
                    action = t["requested_actions"][-1] if t["requested_actions"] else "unknown"
                    approved_seq.append(action)
                    client.post(
                        f"/api/v1/orchestrator/tasks/{t['id']}/approve",
                        json={"approved_by": "project_owner", "approve": True},
                    )
            if any(m.get("metadata", {}).get("final_summary") for m in detail["messages"]):
                final_detail = detail
                break
            time.sleep(0.05)

        assert final_detail is not None, "Workflow did not reach final summary in time"
        tasks = final_detail["tasks"]
        msgs = final_detail["messages"]

        # 1. Verify persistent workspace contains real created & fixed React+TS Todo files
        proj_ws = ws_dir / "projects" / proj["id"]
        assert proj_ws.exists()
        assert (proj_ws / "package.json").exists()
        assert "toggleTodo" in (proj_ws / "src" / "App.tsx").read_text(encoding="utf-8")

        # 2. Verify QA failed first, remediated via Frontend Engineer, and passed on rerun
        qa_tasks = [t for t in tasks if t["assigned_agent_id"] == "qa_engineer"]
        fe_tasks = [t for t in tasks if t["assigned_agent_id"] == "frontend_engineer"]
        gm_tasks = [t for t in tasks if t["assigned_agent_id"] == "git_manager"]
        assert len(qa_tasks) == 2
        assert qa_tasks[0]["qa_passed"] is False and qa_tasks[0]["state"] == "FAILED"
        assert qa_tasks[1]["qa_passed"] is True and qa_tasks[1]["state"] == "COMPLETED"
        assert len(fe_tasks) == 2 and all(t["state"] == "COMPLETED" for t in fe_tasks)
        assert len(gm_tasks) == 1 and gm_tasks[0]["state"] == "COMPLETED"

        # 3. Verify distinct configured models were actually used per agent
        assert fe_tasks[0]["assigned_model_id"] == "cloud-gemini-reasoning"
        assert qa_tasks[0]["assigned_model_id"] == "cloud-openai-reasoning"
        assert gm_tasks[0]["assigned_model_id"] == "cloud-anthropic-coding"

        # 4. Verify all 3 explicit approvals were required in sequence
        assert approved_seq == ["github_create_repo", "git_commit", "github_push"]

        # 5. Verify local bare remote actually received committed Todo app on main!
        remote_log = subprocess.run(
            ["git", "-C", str(bare_remote), "log", "--oneline", "main"],
            capture_output=True,
            text=True,
            check=True,
        ).stdout
        assert "feat: build responsive React + TypeScript Todo app" in remote_log

        # 6. Verify Command Space final summary includes verified repo URL & no token leak
        final_summary = [m for m in msgs if m.get("metadata", {}).get("final_summary")][-1]
        assert final_summary["metadata"]["published"] is True
        assert final_summary["metadata"]["repository_url"] == "https://github.com/octocat/to"
        assert "https://github.com/octocat/to" in final_summary["content"]
        assert "ghp_e2e_secret_123456" not in json.dumps(final_detail)

        # 7. Explicit workspace cleanup works cleanly after completion
        ws_cleanup = client.post(f"/api/v1/orchestrator/projects/{proj['id']}/workspace/cleanup")
        assert ws_cleanup.status_code == 200
        assert ws_cleanup.json()["cleaned"] is True
        assert not proj_ws.exists()
