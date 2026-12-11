"""Tests for AgentRuntime, dynamic ModelRouter assignment, and 5-slot TaskScheduler."""

from __future__ import annotations

import asyncio
import json
from pathlib import Path

import httpx

from app.agents.registry import AgentRegistry
from app.agents.schemas import AgentDefinition
from app.core.config import CredentialResolver, EnvSettings, build_app_settings
from app.core.system_info import GpuDeviceInfo, GpuStatus
from app.models.gateway import ModelGateway
from app.models.provider_manager import ProviderManager
from app.models.registry import ModelRegistry
from app.models.router import ModelRouter
from app.orchestrator.context import SharedContextStore
from app.orchestrator.logs import ExecutionLogStore
from app.orchestrator.messaging import MessageBus
from app.orchestrator.permissions import PermissionEnforcer
from app.orchestrator.runtime import AgentExecutionOutput, AgentRuntime, CustomAgentExecutor
from app.orchestrator.scheduler import TaskScheduler
from app.orchestrator.schemas import TaskApprovalRequest, TaskCreateRequest, TaskRecord
from app.orchestrator.state import TaskState
from app.orchestrator.worktrees import WorktreeManager
from tests.conftest import make_mock_ollama_client


def _build_scheduler_stack(
    project_root: Path,
    tmp_path: Path,
    *,
    custom_executor: CustomAgentExecutor | None = None,
) -> tuple[TaskScheduler, SharedContextStore, MessageBus, ExecutionLogStore]:
    env = EnvSettings(
        _env_file=None,
        violet_log_dir=tmp_path / "logs",
        violet_workspace_dir=tmp_path / "workspace",
        openai_api_key="sk-phase3-test-key",
    )
    settings = build_app_settings(project_root=project_root, env_settings=env)
    settings.orchestrator.max_retries = 1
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
                    "message": {"content": "Local agent output"},
                    "done": True,
                    "done_reason": "stop",
                    "prompt_eval_count": 8,
                    "eval_count": 4,
                },
            )
        return httpx.Response(404)

    def openai_handler(request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith("/chat/completions"):
            return httpx.Response(
                200,
                json={
                    "model": "gpt-4o",
                    "choices": [{"message": {"content": "Cloud agent output"}, "finish_reason": "stop"}],
                    "usage": {"prompt_tokens": 12, "completion_tokens": 6, "total_tokens": 18},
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
    ctx = SharedContextStore()
    bus = MessageBus(agent_registry)
    logs = ExecutionLogStore()
    wt = WorktreeManager(repo_root=tmp_path / "repo_empty", workspace_dir=settings.workspace_dir)
    perms = PermissionEnforcer(settings.security)
    runtime = AgentRuntime(
        agent_registry=agent_registry,
        model_gateway=gateway,
        model_router=router,
        context_store=ctx,
        message_bus=bus,
        log_store=logs,
        custom_executor=custom_executor,
    )
    scheduler = TaskScheduler(
        settings=settings,
        agent_registry=agent_registry,
        runtime=runtime,
        permission_enforcer=perms,
        worktree_manager=wt,
        log_store=logs,
        message_bus=bus,
        context_store=ctx,
    )
    return scheduler, ctx, bus, logs


async def test_all_nine_agents_execute_via_model_gateway_and_router(
    project_root: Path, tmp_path: Path
) -> None:
    scheduler, ctx, bus, logs = _build_scheduler_stack(project_root, tmp_path)
    agent_ids = [
        "chief_coordinator",
        "chief_architect",
        "planner",
        "frontend_engineer",
        "backend_engineer",
        "database_engineer",
        "ui_ux_designer",
        "qa_engineer",
        "security_reviewer",
        "code_reviewer",
        "devops_engineer",
        "git_manager",
        "research_agent",
    ]

    await bus.send(
        from_agent_id="chief_architect",
        to_agent_id="backend_engineer",
        content="Follow REST v1 naming conventions.",
    )

    submitted_ids: list[str] = []
    for aid in agent_ids:
        rec = await scheduler.submit_task(
            TaskCreateRequest(
                title=f"Run {aid}",
                description=f"Execute role task for {aid}",
                assigned_agent_id=aid,
                context_id="all-9",
            )
        )
        submitted_ids.append(rec.id)

    await scheduler.run_until_idle(timeout_seconds=10.0)

    for tid in submitted_ids:
        t = await scheduler.get_task(tid)
        assert t is not None
        assert t.state == TaskState.COMPLETED
        assert t.assigned_model_id is not None

    snap = await ctx.snapshot("all-9")
    assert len(snap.artifacts) == 13
    agent_status_resp = await scheduler.get_agent_statuses()
    assert agent_status_resp.count == 13
    assert all(a.tasks_completed == 1 for a in agent_status_resp.agents)
    assert len(await logs.list_logs()) >= 18


async def test_five_concurrent_slots_and_file_conflict_prevention(
    project_root: Path, tmp_path: Path
) -> None:
    active_count = 0
    peak_active = 0
    same_file_active = 0
    same_file_peak = 0

    async def slow_exec(agent: AgentDefinition, task: TaskRecord) -> AgentExecutionOutput:
        nonlocal active_count, peak_active, same_file_active, same_file_peak
        active_count += 1
        peak_active = max(peak_active, active_count)
        if "shared.py" in task.target_paths:
            same_file_active += 1
            same_file_peak = max(same_file_peak, same_file_active)
        try:
            await asyncio.sleep(0.05)
            return AgentExecutionOutput(content=f"done:{task.id}", model_id="mock", provider_id="mock")
        finally:
            if "shared.py" in task.target_paths:
                same_file_active -= 1
            active_count -= 1

    scheduler, _, _, _ = _build_scheduler_stack(project_root, tmp_path, custom_executor=slow_exec)

    # 7 parallel tasks with disjoint paths -> peak concurrent slots must equal 5
    for i in range(7):
        await scheduler.submit_task(
            TaskCreateRequest(
                title=f"Parallel {i}",
                description="Parallel isolated task",
                assigned_agent_id="backend_engineer",
                target_paths=[f"backend/file_{i}.py"],
            )
        )
    await scheduler.run_until_idle(timeout_seconds=10.0)
    assert peak_active == 5

    # Two tasks targeting the exact same file must NEVER overlap in execution
    for i in range(2):
        await scheduler.submit_task(
            TaskCreateRequest(
                title=f"Shared {i}",
                description="Modify shared file",
                assigned_agent_id="backend_engineer",
                target_paths=["shared.py"],
            )
        )
    await scheduler.run_until_idle(timeout_seconds=10.0)
    assert same_file_peak == 1


async def test_dependencies_priority_timeout_retry_cancellation_and_approval(
    project_root: Path, tmp_path: Path
) -> None:
    attempts: dict[str, int] = {}

    async def custom_exec(agent: AgentDefinition, task: TaskRecord) -> AgentExecutionOutput:
        attempts[task.title] = attempts.get(task.title, 0) + 1
        if task.title == "flaky-timeout" and attempts[task.title] == 1:
            await asyncio.sleep(0.5)
        if task.title == "always-fail":
            raise RuntimeError("hard failure")
        if task.title == "cancellable":
            await asyncio.sleep(2.0)
        return AgentExecutionOutput(content=f"ok:{task.title}", model_id="mock", provider_id="mock")

    scheduler, _, _, _ = _build_scheduler_stack(project_root, tmp_path, custom_executor=custom_exec)

    # 1. Dependency chain + failure propagation -> blocked downstream task
    fail_task = await scheduler.submit_task(
        TaskCreateRequest(
            title="always-fail",
            description="Fails",
            assigned_agent_id="qa_engineer",
            max_retries=0,
        )
    )
    downstream = await scheduler.submit_task(
        TaskCreateRequest(
            title="blocked-child",
            description="Depends on always-fail",
            assigned_agent_id="code_reviewer",
            dependencies=[fail_task.id],
        )
    )

    # 2. Timeout + retry recovery
    flaky = await scheduler.submit_task(
        TaskCreateRequest(
            title="flaky-timeout",
            description="Times out once then succeeds",
            assigned_agent_id="backend_engineer",
            timeout_seconds=0.12,
            max_retries=1,
        )
    )

    # 3. Approval gate
    gated = await scheduler.submit_task(
        TaskCreateRequest(
            title="delete-old-file",
            description="Requires approval",
            assigned_agent_id="backend_engineer",
            requested_actions=["delete_files"],
        )
    )
    assert gated.state == TaskState.WAITING_FOR_APPROVAL

    await scheduler.run_until_idle(timeout_seconds=10.0)

    assert (await scheduler.get_task(fail_task.id)).state == TaskState.FAILED
    assert (await scheduler.get_task(downstream.id)).state == TaskState.BLOCKED
    flaky_done = await scheduler.get_task(flaky.id)
    assert flaky_done.state == TaskState.COMPLETED
    assert flaky_done.retry_count == 1
    assert (await scheduler.get_task(gated.id)).state == TaskState.WAITING_FOR_APPROVAL

    # Approve and run gated task
    await scheduler.approve_task(gated.id, TaskApprovalRequest(approved_by="lead", approve=True))
    await scheduler.run_until_idle(timeout_seconds=10.0)
    assert (await scheduler.get_task(gated.id)).state == TaskState.COMPLETED

    # 4. Cancellation of running task
    cancellable = await scheduler.submit_task(
        TaskCreateRequest(
            title="cancellable",
            description="Will be cancelled mid-flight",
            assigned_agent_id="frontend_engineer",
        )
    )
    await scheduler.dispatch_once()
    await asyncio.sleep(0.02)
    cancelled = await scheduler.cancel_task(cancellable.id)
    assert cancelled.state == TaskState.CANCELLED
