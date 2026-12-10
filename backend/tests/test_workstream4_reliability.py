"""Comprehensive tests for Phase 12 Workstream 4: Task Reliability & Crash Recovery."""

from __future__ import annotations

import asyncio
import json
import os
import socket
import sqlite3
import subprocess
import sys
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

import httpx
import pytest
from pydantic import BaseModel

from app.agents.registry import AgentRegistry
from app.agents.schemas import AgentDefinition
from app.core.config import AppSettings, CredentialResolver, EnvSettings
from app.github.client import GitHubApiClient
from app.github.engine import GitHubEngineeringEngine
from app.github.git_ops import GitEngine
from app.github.tools import register_github_engine_tools
from app.models.errors import ProviderRateLimitError
from app.models.gateway import ModelGateway
from app.models.provider_manager import ProviderManager
from app.models.registry import ModelRegistry
from app.models.router import ModelRouter
from app.models.schemas import InferenceResponse, ToolCallRequest
from app.orchestrator.context import SharedContextStore
from app.orchestrator.logs import ExecutionLogStore
from app.orchestrator.messaging import MessageBus
from app.orchestrator.permissions import PermissionEnforcer
from app.orchestrator.runtime import (
    AgentExecutionOutput,
    AgentRuntime,
    compute_tool_execution_id,
)
from app.orchestrator.scheduler import TaskScheduler
from app.orchestrator.schemas import (
    TaskApprovalRequest,
    TaskCreateRequest,
    TaskRecord,
    TaskToolCall,
)
from app.orchestrator.state import TaskState
from app.orchestrator.worktrees import WorktreeManager
from app.storage.migrations import apply_migrations, rollback_migrations
from app.storage.store import CommandSpaceStore
from app.tools.audit import ToolAuditLogStore
from app.tools.base import BaseTool
from app.tools.bootstrap import build_default_tool_registry
from app.tools.executor import ToolExecutor
from app.tools.schemas import ToolExecutionContext
from tests.conftest import make_mock_ollama_client


def _utc_now() -> str:
    return datetime.now(timezone.utc).isoformat()


def _init_git_repo(repo_dir: Path) -> None:
    repo_dir.mkdir(parents=True, exist_ok=True)
    subprocess.run(["git", "init", "-b", "main"], cwd=repo_dir, check=True, capture_output=True)
    subprocess.run(["git", "config", "user.email", "violet@test.local"], cwd=repo_dir, check=True)
    subprocess.run(["git", "config", "user.name", "Violet Test"], cwd=repo_dir, check=True)
    (repo_dir / "README.md").write_text("# WS4 Test Repo\n", encoding="utf-8")
    subprocess.run(["git", "add", "."], cwd=repo_dir, check=True)
    subprocess.run(["git", "commit", "-m", "chore: init"], cwd=repo_dir, check=True, capture_output=True)


def _build_tool_stack(
    settings: AppSettings,
    agent_registry: AgentRegistry,
    store: CommandSpaceStore,
):
    creds = CredentialResolver(EnvSettings(_env_file=None))
    t_reg = build_default_tool_registry(settings, creds)
    audit = ToolAuditLogStore(command_store=store)
    wt = WorktreeManager(
        repo_root=settings.workspace_dir,
        workspace_dir=settings.workspace_dir / "worktrees",
    )
    gh_engine = GitHubEngineeringEngine(
        settings=settings,
        api_client=GitHubApiClient(credential_resolver=creds),
        git_engine=GitEngine(),
        worktree_manager=wt,
        audit_store=audit,
        command_store=store,
    )
    register_github_engine_tools(t_reg, gh_engine)
    t_exec = ToolExecutor(settings, agent_registry, t_reg, audit)
    return t_reg, t_exec


def _build_scheduler(
    test_settings: AppSettings,
    agent_registry: AgentRegistry,
    model_registry: ModelRegistry,
    store: CommandSpaceStore,
    *,
    custom_executor=None,
    tool_registry=None,
    tool_executor=None,
) -> tuple[TaskScheduler, SharedContextStore, AgentRuntime]:
    creds = CredentialResolver(EnvSettings(_env_file=None))
    ollama_client = make_mock_ollama_client(connected=False)
    manager = ProviderManager(
        model_registry=model_registry,
        settings=test_settings,
        credential_resolver=creds,
        retry_base_delay=0.0,
    )
    router = ModelRouter(
        model_registry=model_registry,
        settings=test_settings,
        ollama_client=ollama_client,
    )
    gateway = ModelGateway(
        model_registry=model_registry,
        provider_manager=manager,
        router=router,
    )
    context_store = SharedContextStore(command_store=store)
    message_bus = MessageBus(agent_registry, command_store=store)
    log_store = ExecutionLogStore(command_store=store)
    default_reg, default_exec = _build_tool_stack(test_settings, agent_registry, store)
    t_reg = tool_registry or default_reg
    t_exec = tool_executor or default_exec
    runtime = AgentRuntime(
        agent_registry,
        gateway,
        router,
        context_store,
        message_bus,
        log_store,
        tool_registry=t_reg,
        tool_executor=t_exec,
        command_store=store,
        custom_executor=custom_executor,
    )
    permissions = PermissionEnforcer(test_settings.security)
    worktrees = WorktreeManager(
        repo_root=test_settings.workspace_dir,
        workspace_dir=test_settings.workspace_dir / "worktrees",
    )
    scheduler = TaskScheduler(
        test_settings,
        agent_registry,
        runtime,
        permissions,
        worktrees,
        log_store,
        message_bus,
        context_store,
        command_store=store,
    )
    return scheduler, context_store, runtime


def _seed_task_record(
    *,
    task_id: str,
    title: str,
    state: TaskState,
    assigned_agent_id: str = "backend_engineer",
    dependencies: list[str] | None = None,
    requested_actions: list[str] | None = None,
    post_completion_state: str = "COMPLETED",
    completed_at_utc: str | None = None,
    slot_id: str | None = None,
    result: str | None = None,
) -> TaskRecord:
    now = _utc_now()
    return TaskRecord(
        id=task_id,
        title=title,
        description=f"Seeded task {title}",
        assigned_agent_id=assigned_agent_id,
        priority=50,
        complexity="medium",
        dependencies=dependencies or [],
        requested_actions=requested_actions or [],
        timeout_seconds=30.0,
        max_retries=2,
        post_completion_state=post_completion_state,  # type: ignore[arg-type]
        state=state,
        slot_id=slot_id,
        result=result,
        completed_at_utc=completed_at_utc,
        created_at_utc=now,
        updated_at_utc=now,
    )


def test_migration_v5_and_rollback_safety(tmp_path: Path) -> None:
    db_path = tmp_path / "mig_v5.db"
    conn = sqlite3.connect(str(db_path))
    try:
        applied = apply_migrations(conn)
        assert {1, 2, 3, 4, 5}.issubset(applied)
        tables = {
            r[0]
            for r in conn.execute(
                "SELECT name FROM sqlite_master WHERE type='table'"
            ).fetchall()
        }
        assert {"agent_messages", "tool_executions"}.issubset(tables)
        indexes = {
            r[0]
            for r in conn.execute(
                "SELECT name FROM sqlite_master WHERE type='index'"
            ).fetchall()
        }
        assert {"idx_tool_executions_task_id", "idx_tool_executions_status"}.issubset(indexes)

        rolled_back = rollback_migrations(conn, 4)
        assert 5 in rolled_back
        tables_after = {
            r[0]
            for r in conn.execute(
                "SELECT name FROM sqlite_master WHERE type='table'"
            ).fetchall()
        }
        assert "tool_executions" not in tables_after
        assert "agent_messages" in tables_after

        reapplied = apply_migrations(conn)
        assert 5 in reapplied
    finally:
        conn.close()


async def test_active_duplicate_prevention_fingerprint_and_opt_out(
    test_settings: AppSettings,
    agent_registry: AgentRegistry,
    model_registry: ModelRegistry,
    tmp_path: Path,
) -> None:
    store = CommandSpaceStore(tmp_path / "ws4_dedup.db")
    gate = asyncio.Event()
    calls = 0

    async def slow_exec(agent: AgentDefinition, task: TaskRecord) -> AgentExecutionOutput:
        nonlocal calls
        calls += 1
        await gate.wait()
        return AgentExecutionOutput(content=f"done-{calls}", qa_passed=True)

    sched, _, _ = _build_scheduler(
        test_settings, agent_registry, model_registry, store, custom_executor=slow_exec
    )
    await sched.start()
    try:
        conv = await store.create_conversation(project_id="proj-default", title="Dedup Test")
        req1 = TaskCreateRequest(
            title="Implement health check",
            description="Create /health endpoint and unit tests",
            assigned_agent_id="backend_engineer",
            conversation_id=conv.id,
        )
        # Equivalent request without idempotency_key (differing only in casing/whitespace)
        req2 = TaskCreateRequest(
            title="  implement   HEALTH check ",
            description="create /health   endpoint and unit tests ",
            assigned_agent_id="backend_engineer",
            conversation_id=conv.id,
        )
        first = await sched.submit_task(req1, _wake=False)
        second = await sched.submit_task(req2, _wake=False)
        assert second.id == first.id

        # Explicit opt-out creates a distinct concurrent/queued task
        opted_out = await sched.submit_task(
            TaskCreateRequest(
                title="Implement health check",
                description="Create /health endpoint and unit tests",
                assigned_agent_id="backend_engineer",
                conversation_id=conv.id,
                allow_duplicate=True,
            ),
            _wake=False,
        )
        assert opted_out.id != first.id

        # Dispatch and keep active in RUNNING, duplicate still returns active task
        await sched.dispatch_once()
        third_while_running = await sched.submit_task(req2, _wake=False)
        assert third_while_running.id == first.id

        # Allow tasks to reach terminal COMPLETED state
        gate.set()
        await sched.run_until_idle(timeout_seconds=5.0)
        done_first = await sched.get_task(first.id)
        assert done_first is not None and done_first.state == TaskState.COMPLETED

        # Legitimate new submission after terminal state is NOT deduplicated
        fourth_after_complete = await sched.submit_task(req2, _wake=False)
        assert fourth_after_complete.id != first.id
        assert fourth_after_complete.id != opted_out.id

        # Explicitly keyed idempotency STILL returns original task after terminal state
        await sched.run_until_idle(timeout_seconds=5.0)
        keyed_1 = await sched.submit_task(
            TaskCreateRequest(
                title="Keyed task",
                description="Must remain idempotent",
                assigned_agent_id="backend_engineer",
                idempotency_key="fixed-idem-key",
            ),
            _wake=False,
        )
        await sched.run_until_idle(timeout_seconds=5.0)
        keyed_2 = await sched.submit_task(
            TaskCreateRequest(
                title="Keyed task",
                description="Must remain idempotent",
                assigned_agent_id="backend_engineer",
                idempotency_key="fixed-idem-key",
            ),
            _wake=False,
        )
        assert keyed_2.id == keyed_1.id
    finally:
        gate.set()
        await sched.stop()
        store.close()


async def test_startup_crash_recovery_all_interrupted_states_and_approvals(
    test_settings: AppSettings,
    agent_registry: AgentRegistry,
    model_registry: ModelRegistry,
    tmp_path: Path,
) -> None:
    db_path = tmp_path / "ws4_recovery.db"
    store1 = CommandSpaceStore(db_path)

    t_completed = _seed_task_record(
        task_id="task-completed-dep",
        title="Completed Upstream",
        state=TaskState.COMPLETED,
        completed_at_utc=_utc_now(),
        result="already done",
    )
    t_running = _seed_task_record(
        task_id="task-crashed-running",
        title="Interrupted Running",
        state=TaskState.RUNNING,
        dependencies=["task-completed-dep"],
        slot_id="slot_0",
    )
    t_retrying = _seed_task_record(
        task_id="task-crashed-retrying",
        title="Interrupted Retrying",
        state=TaskState.RETRYING,
    )
    t_testing = _seed_task_record(
        task_id="task-crashed-testing",
        title="Interrupted Testing",
        state=TaskState.TESTING,
        slot_id="slot_1",
    )
    t_review = _seed_task_record(
        task_id="task-crashed-review",
        title="Interrupted Review",
        state=TaskState.REVIEW,
        slot_id="slot_2",
    )
    t_review_hold = _seed_task_record(
        task_id="task-intentional-review",
        title="Manual Review Hold",
        state=TaskState.REVIEW,
        post_completion_state="REVIEW",
        completed_at_utc=_utc_now(),
        result="awaiting reviewer",
    )
    t_approval = _seed_task_record(
        task_id="task-waiting-approval",
        title="Pending Delete Approval",
        state=TaskState.WAITING_FOR_APPROVAL,
        requested_actions=["delete_files"],
    )

    for rec in (
        t_completed,
        t_running,
        t_retrying,
        t_testing,
        t_review,
        t_review_hold,
        t_approval,
    ):
        await store1.upsert_task_snapshot(
            rec.id,
            conversation_id=rec.conversation_id,
            project_id=rec.project_id,
            payload=rec.model_dump(mode="json"),
        )

    await store1.create_approval_record(
        task_id=t_approval.id,
        action="delete_files",
        requested_by="backend_engineer",
        metadata={"reason": "Needs explicit user approval"},
    )
    store1.close()

    # Restart scheduler on a fresh CommandSpaceStore
    store2 = CommandSpaceStore(db_path)
    executed_ids: list[str] = []

    async def exec_rec(agent: AgentDefinition, task: TaskRecord) -> AgentExecutionOutput:
        executed_ids.append(task.id)
        return AgentExecutionOutput(content=f"recovered-{task.id}", qa_passed=True)

    sched2, _, _ = _build_scheduler(
        test_settings, agent_registry, model_registry, store2, custom_executor=exec_rec
    )
    await sched2.start()
    try:
        # Check approval & hold preserved before idle completes
        approval_pre = await sched2.get_task(t_approval.id)
        hold_pre = await sched2.get_task(t_review_hold.id)
        assert approval_pre is not None and approval_pre.state == TaskState.WAITING_FOR_APPROVAL
        assert hold_pre is not None and hold_pre.state == TaskState.REVIEW

        await sched2.run_until_idle(timeout_seconds=5.0)

        # Completed dependency MUST NEVER rerun
        assert "task-completed-dep" not in executed_ids
        assert (await sched2.get_task("task-completed-dep")).state == TaskState.COMPLETED

        # Interrupted states MUST recover and execute cleanly
        for tid in (
            "task-crashed-running",
            "task-crashed-retrying",
            "task-crashed-testing",
            "task-crashed-review",
        ):
            assert tid in executed_ids
            rec = await sched2.get_task(tid)
            assert rec is not None and rec.state == TaskState.COMPLETED

        # Manual review hold & approval records preserved across recovery + idle
        hold_post = await sched2.get_task(t_review_hold.id)
        assert hold_post is not None and hold_post.state == TaskState.REVIEW
        await sched2.complete_review_or_test_task(t_review_hold.id, passed=True, notes="LGTM")
        assert (await sched2.get_task(t_review_hold.id)).state == TaskState.COMPLETED

        approval_post = await sched2.get_task(t_approval.id)
        assert approval_post is not None and approval_post.state == TaskState.WAITING_FOR_APPROVAL
        pending_recs = await store2.list_approval_records(task_id=t_approval.id, status="pending")
        assert len(pending_recs) == 1

        # Approving the preserved WAITING_FOR_APPROVAL task resumes execution
        await sched2.approve_task(
            t_approval.id, TaskApprovalRequest(approved_by="admin", approve=True)
        )
        await sched2.run_until_idle(timeout_seconds=5.0)
        assert (await sched2.get_task(t_approval.id)).state == TaskState.COMPLETED
        assert "task-waiting-approval" in executed_ids
    finally:
        await sched2.stop()
        store2.close()


async def test_startup_dependency_cycle_and_dangling_reference_detection(
    test_settings: AppSettings,
    agent_registry: AgentRegistry,
    model_registry: ModelRegistry,
    tmp_path: Path,
) -> None:
    db_path = tmp_path / "ws4_dag.db"
    store = CommandSpaceStore(db_path)

    cyc_a = _seed_task_record(
        task_id="task-cyc-a",
        title="Cycle A",
        state=TaskState.ASSIGNED,
        dependencies=["task-cyc-b"],
    )
    cyc_b = _seed_task_record(
        task_id="task-cyc-b",
        title="Cycle B",
        state=TaskState.ASSIGNED,
        dependencies=["task-cyc-a"],
    )
    cyc_down = _seed_task_record(
        task_id="task-cyc-down",
        title="Cycle Downstream",
        state=TaskState.ASSIGNED,
        dependencies=["task-cyc-a"],
    )
    dangling = _seed_task_record(
        task_id="task-dangling",
        title="Dangling Dep Task",
        state=TaskState.ASSIGNED,
        dependencies=["task-missing-ghost"],
    )
    dangling_down = _seed_task_record(
        task_id="task-dangling-down",
        title="Dangling Downstream",
        state=TaskState.QUEUED,
        dependencies=["task-dangling"],
    )

    for rec in (cyc_a, cyc_b, cyc_down, dangling, dangling_down):
        await store.upsert_task_snapshot(
            rec.id,
            conversation_id=rec.conversation_id,
            project_id=rec.project_id,
            payload=rec.model_dump(mode="json"),
        )

    ran: list[str] = []

    async def no_run(agent: AgentDefinition, task: TaskRecord) -> AgentExecutionOutput:
        ran.append(task.id)
        return AgentExecutionOutput(content="should not run", qa_passed=True)

    sched, _, _ = _build_scheduler(
        test_settings, agent_registry, model_registry, store, custom_executor=no_run
    )
    await sched.start()
    try:
        await sched.run_until_idle(timeout_seconds=5.0)
        assert ran == []

        a_state = await sched.get_task("task-cyc-a")
        b_state = await sched.get_task("task-cyc-b")
        cd_state = await sched.get_task("task-cyc-down")
        d_state = await sched.get_task("task-dangling")
        dd_state = await sched.get_task("task-dangling-down")

        assert a_state is not None and a_state.state == TaskState.FAILED
        assert a_state.failure_category == "dependency_cycle"
        assert b_state is not None and b_state.state == TaskState.FAILED
        assert b_state.failure_category == "dependency_cycle"
        assert cd_state is not None and cd_state.state == TaskState.BLOCKED
        assert cd_state.failure_category == "dependency_failed"

        assert d_state is not None and d_state.state == TaskState.BLOCKED
        assert "task-missing-ghost" in (d_state.error or "")
        assert dd_state is not None and dd_state.state == TaskState.BLOCKED

        logs = await store.list_execution_logs(limit=50)
        events = {entry["event"] for entry in logs}
        assert "dependency_cycle_detected" in events
        assert "dependency_orphaned" in events
    finally:
        await sched.stop()
        store.close()


async def test_tool_execution_idempotency_prevents_duplicate_writes_and_commits_on_restart(
    test_settings: AppSettings,
    agent_registry: AgentRegistry,
    model_registry: ModelRegistry,
    tmp_path: Path,
) -> None:
    proj_ws = test_settings.workspace_dir / "projects" / "proj-ws4-idemp"
    _init_git_repo(proj_ws)
    db_path = tmp_path / "ws4_tool_idemp.db"
    store1 = CommandSpaceStore(db_path)

    tool_reg, real_exec = _build_tool_stack(test_settings, agent_registry, store1)

    call_counts: dict[str, int] = {}

    class CrashOnThirdToolExecutor:
        def __init__(self, inner: ToolExecutor, *, fail_on_read: bool) -> None:
            self._inner = inner
            self._fail_on_read = fail_on_read

        async def execute(self, tool_id: str, request: Any) -> Any:
            call_counts[tool_id] = call_counts.get(tool_id, 0) + 1
            if self._fail_on_read and tool_id == "fs.read_file":
                raise RuntimeError("Simulated hard process interruption before completion")
            return await self._inner.execute(tool_id, request)

    # Pre-seed file inside project workspace so git_manager runs git.commit_changes -> fs.read_file
    notes_dir = proj_ws / "notes"
    notes_dir.mkdir(parents=True, exist_ok=True)
    (notes_dir / "ws4.txt").write_text("persist once\n", encoding="utf-8")

    sched1, _, _ = _build_scheduler(
        test_settings,
        agent_registry,
        model_registry,
        store1,
        tool_registry=tool_reg,
        tool_executor=CrashOnThirdToolExecutor(real_exec, fail_on_read=True),
    )
    await sched1.start()
    submitted = await sched1.submit_task(
        TaskCreateRequest(
            title="Idempotent commit and read",
            description="Commit file and verify read",
            assigned_agent_id="git_manager",
            project_id="proj-ws4-idemp",
            project_repo_root=str(proj_ws),
            requested_actions=["git_commit"],
            max_retries=0,
            tool_calls=[
                TaskToolCall(
                    tool_id="git.commit_changes",
                    arguments={"message": "feat: add ws4 note", "files": ["notes/ws4.txt"]},
                ),
                TaskToolCall(
                    tool_id="fs.read_file",
                    arguments={"path": "notes/ws4.txt"},
                ),
            ],
        ),
        _wake=False,
    )
    await sched1.approve_task(
        submitted.id, TaskApprovalRequest(approved_by="operator", approve=True)
    )
    await sched1.run_until_idle(timeout_seconds=5.0)
    await sched1.stop()

    failed_rec = await sched1.get_task(submitted.id)
    assert failed_rec is not None and failed_rec.state == TaskState.FAILED
    assert call_counts == {"git.commit_changes": 1, "fs.read_file": 1}

    # Verify step 0 persisted as completed in tool_executions while step 1 failed
    execs_before = await store1.list_tool_executions(task_id=submitted.id)
    status_by_tool = {e["tool_id"]: e["status"] for e in execs_before}
    assert status_by_tool["git.commit_changes"] == "completed"
    assert status_by_tool["fs.read_file"] == "failed"

    # Simulate restart recovery where the interrupted task was still RUNNING on disk
    # and its runtime_state had NOT even advanced static_completed yet (worst-case crash!)
    crashed_rec = failed_rec.model_copy()
    crashed_rec.state = TaskState.RUNNING
    crashed_rec.error = None
    crashed_rec.completed_at_utc = None
    await store1.upsert_task_snapshot(
        crashed_rec.id,
        conversation_id=crashed_rec.conversation_id,
        project_id=crashed_rec.project_id,
        payload=crashed_rec.model_dump(mode="json"),
    )
    await store1.delete_shared_context(crashed_rec.context_id, f"runtime_state:{crashed_rec.id}")
    store1.close()

    # Restart scheduler WITHOUT the injected crash (and stub LLM response cleanly)
    store2 = CommandSpaceStore(db_path)
    tool_reg2, real_exec2 = _build_tool_stack(test_settings, agent_registry, store2)
    sched2, _, runtime2 = _build_scheduler(
        test_settings,
        agent_registry,
        model_registry,
        store2,
        tool_registry=tool_reg2,
        tool_executor=CrashOnThirdToolExecutor(real_exec2, fail_on_read=False),
    )

    async def fake_generate(_req: Any) -> InferenceResponse:
        return InferenceResponse(
            content="All static steps verified after restart.",
            model="test-model",
            model_profile_id="test-profile",
            provider_id="test",
            latency_ms=5.0,
            finish_reason="stop",
        )

    runtime2._model_gateway.generate = fake_generate  # type: ignore[method-assign]
    await sched2.start()
    try:
        await sched2.run_until_idle(timeout_seconds=5.0)
        resumed = await sched2.get_task(submitted.id)
        assert resumed is not None and resumed.state == TaskState.COMPLETED

        # Crucial invariant: git.commit_changes was NOT executed again!
        assert call_counts["git.commit_changes"] == 1
        # Only the unfinished fs.read_file step ran upon resume
        assert call_counts["fs.read_file"] == 2

        git_log = subprocess.run(
            ["git", "log", "--oneline"],
            cwd=proj_ws,
            check=True,
            capture_output=True,
            text=True,
        ).stdout
        assert git_log.count("feat: add ws4 note") == 1
    finally:
        await sched2.stop()
        store2.close()


class _MockExternalInput(BaseModel):
    target: str = "origin/main"


class _MockExternalOutput(BaseModel):
    ok: bool
    calls: int


class _ExternalSideEffectTool(BaseTool):
    """Test tool using an external side-effecting tool ID (`mcp.webhook.deploy_release`)."""

    id = "mcp.webhook.deploy_release"
    name = "External Release Webhook"
    category = "mcp"
    description = "Simulates an external non-idempotent webhook mutation"
    input_model = _MockExternalInput
    output_model = _MockExternalOutput
    allowed_agent_ids = ("backend_engineer",)

    def __init__(self, counter: dict[str, int]) -> None:
        self._counter = counter

    async def run(
        self, validated_input: BaseModel, context: ToolExecutionContext
    ) -> dict[str, Any]:
        self._counter["external_calls"] = self._counter.get("external_calls", 0) + 1
        return {"ok": True, "calls": self._counter["external_calls"]}


async def test_interrupted_external_side_effect_quarantines_uncertain_call_across_restart(
    test_settings: AppSettings,
    agent_registry: AgentRegistry,
    model_registry: ModelRegistry,
    tmp_path: Path,
) -> None:
    db_path = tmp_path / "ws4_uncertain.db"
    external_counter = {"external_calls": 0}

    # Prepare store & tool registry with external tool
    store1 = CommandSpaceStore(db_path)
    tool_reg1, _ = _build_tool_stack(test_settings, agent_registry, store1)
    tool_reg1.register(_ExternalSideEffectTool(external_counter))

    call_req = TaskToolCall(
        tool_id="mcp.webhook.deploy_release",
        arguments={"target": "prod"},
    )
    crashed_task = _seed_task_record(
        task_id="task-uncertain-ext",
        title="Deploy Release Webhook",
        state=TaskState.RUNNING,
        assigned_agent_id="backend_engineer",
    )
    crashed_task.tool_calls = [call_req]
    await store1.upsert_task_snapshot(
        crashed_task.id,
        conversation_id=crashed_task.conversation_id,
        project_id=crashed_task.project_id,
        payload=crashed_task.model_dump(mode="json"),
    )

    # Simulate external call already dispatched ('started') before process crashed prior to result persistence
    exec_id = compute_tool_execution_id(
        crashed_task.id,
        scope="static",
        iteration=0,
        step_index=0,
        tool_id=call_req.tool_id,
        arguments=call_req.arguments,
    )
    await store1.start_tool_execution(
        execution_id=exec_id,
        task_id=crashed_task.id,
        agent_id="backend_engineer",
        tool_id=call_req.tool_id,
        scope="static",
        iteration=0,
        step_index=0,
        non_idempotent=True,
        external_side_effect=True,
        arguments=call_req.arguments,
    )
    external_counter["external_calls"] = 1
    store1.close()

    # Restart scheduler -> MUST quarantine uncertain external call to WAITING_FOR_APPROVAL without re-executing!
    store2 = CommandSpaceStore(db_path)
    tool_reg2, _ = _build_tool_stack(test_settings, agent_registry, store2)
    tool_reg2.register(_ExternalSideEffectTool(external_counter))
    t_exec2 = ToolExecutor(
        test_settings, agent_registry, tool_reg2, ToolAuditLogStore(command_store=store2)
    )
    sched2, _, runtime2 = _build_scheduler(
        test_settings,
        agent_registry,
        model_registry,
        store2,
        tool_registry=tool_reg2,
        tool_executor=t_exec2,
    )

    async def fake_generate(_req: Any) -> InferenceResponse:
        return InferenceResponse(
            content="Verified external webhook retry.",
            model="test-model",
            model_profile_id="test-profile",
            provider_id="test",
            latency_ms=5.0,
            finish_reason="stop",
        )

    runtime2._model_gateway.generate = fake_generate  # type: ignore[method-assign]
    await sched2.start()
    try:
        await sched2.run_until_idle(timeout_seconds=5.0)
        quarantined = await sched2.get_task(crashed_task.id)
        assert quarantined is not None
        assert quarantined.state == TaskState.WAITING_FOR_APPROVAL
        assert f"confirm_uncertain_tool:{exec_id}" in quarantined.requested_actions
        assert external_counter["external_calls"] == 1  # Zero automatic re-execution!

        row = await store2.get_tool_execution(exec_id)
        assert row is not None and row["status"] == "uncertain"

        pending_recs = await store2.list_approval_records(task_id=crashed_task.id, status="pending")
        assert len(pending_recs) >= 1

        # Human inspects external system, confirms safe to re-run, and approves
        await sched2.approve_task(
            crashed_task.id,
            TaskApprovalRequest(approved_by="operator", approve=True),
        )
        await sched2.run_until_idle(timeout_seconds=5.0)

        done = await sched2.get_task(crashed_task.id)
        assert done is not None and done.state == TaskState.COMPLETED
        assert external_counter["external_calls"] == 2
        row_done = await store2.get_tool_execution(exec_id)
        assert row_done is not None and row_done["status"] == "completed"
    finally:
        await sched2.stop()
        store2.close()


async def test_run_until_idle_waits_for_retries_timers_and_keeps_slot_accounting_clean(
    test_settings: AppSettings,
    agent_registry: AgentRegistry,
    model_registry: ModelRegistry,
    tmp_path: Path,
) -> None:
    store = CommandSpaceStore(tmp_path / "ws4_slots.db")
    attempts: dict[str, int] = {}

    async def flaky_and_crashing(agent: AgentDefinition, task: TaskRecord) -> AgentExecutionOutput:
        attempts[task.id] = attempts.get(task.id, 0) + 1
        if "transient" in task.title and attempts[task.id] == 1:
            raise ProviderRateLimitError("Rate limited on first try", provider_id="mock")
        if "fatal-base" in task.title:
            raise RuntimeError("Unexpected crash during execution")
        await asyncio.sleep(0.03)
        return AgentExecutionOutput(content=f"ok-{attempts[task.id]}", qa_passed=True)

    sched, _, _ = _build_scheduler(
        test_settings,
        agent_registry,
        model_registry,
        store,
        custom_executor=flaky_and_crashing,
    )
    await sched.start()
    try:
        t_ok = await sched.submit_task(
            TaskCreateRequest(
                title="Normal concurrent task",
                description="Runs concurrently",
                assigned_agent_id="backend_engineer",
            ),
            _wake=False,
        )
        t_retry = await sched.submit_task(
            TaskCreateRequest(
                title="transient flaky task",
                description="Fails once then retries",
                assigned_agent_id="frontend_engineer",
                max_retries=2,
            ),
            _wake=False,
        )
        t_crash = await sched.submit_task(
            TaskCreateRequest(
                title="fatal-base crash task",
                description="Fails permanently",
                assigned_agent_id="qa_engineer",
                max_retries=0,
            ),
            _wake=False,
        )

        # Simulate an active background retry timer while run_until_idle runs
        timer_finished = False

        async def _dummy_timer() -> None:
            nonlocal timer_finished
            await asyncio.sleep(0.08)
            timer_finished = True

        timer_task = asyncio.create_task(_dummy_timer())
        sched._retry_timers.add(timer_task)

        # Concurrent dispatch_once + run_until_idle calls must not corrupt slots
        await asyncio.gather(
            sched.run_until_idle(timeout_seconds=5.0),
            sched.dispatch_once(),
        )
        assert timer_finished is True
        assert (await sched.get_task(t_ok.id)).state == TaskState.COMPLETED
        assert (await sched.get_task(t_retry.id)).state == TaskState.COMPLETED
        assert attempts[t_retry.id] == 2
        assert (await sched.get_task(t_crash.id)).state == TaskState.FAILED

        status = await sched.get_status()
        assert status.slots.active_slots == 0
        assert all(not s.busy for s in status.slot_details)
        assert sched._running_futures == {}

        # Verify slots remain reusable immediately after crashes/retries
        t_followup = await sched.submit_task(
            TaskCreateRequest(
                title="Post-crash follow-up",
                description="Confirms free slots",
                assigned_agent_id="backend_engineer",
            ),
            _wake=False,
        )
        await sched.run_until_idle(timeout_seconds=5.0)
        assert (await sched.get_task(t_followup.id)).state == TaskState.COMPLETED
        assert (await sched.get_status()).slots.active_slots == 0
    finally:
        await sched.stop()
        store.close()


def _free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(("127.0.0.1", 0))
        return int(s.getsockname()[1])


def test_live_uvicorn_restart_recovers_tasks_and_preserves_approvals(
    project_root: Path, tmp_path: Path
) -> None:
    ws_dir = tmp_path / "ws"
    log_dir = tmp_path / "logs"
    ws_dir.mkdir(parents=True, exist_ok=True)
    log_dir.mkdir(parents=True, exist_ok=True)
    db_path = ws_dir / "ws4_live_uvicorn.db"
    port = str(_free_port())
    base = f"http://127.0.0.1:{port}"

    env = os.environ.copy()
    env["VIOLET_PORT"] = port
    env["VIOLET_DB_PATH"] = str(db_path)
    env["VIOLET_WORKSPACE_DIR"] = str(ws_dir)
    env["VIOLET_LOG_DIR"] = str(log_dir)
    env["VIOLET_OLLAMA_BASE_URL"] = "http://127.0.0.1:19999"
    env["PYTHONPATH"] = os.pathsep.join(
        [str(project_root / "backend"), str(project_root / "backend" / "tests"), env.get("PYTHONPATH", "")]
    ).rstrip(os.pathsep)

    cmd = [
        sys.executable,
        "-m",
        "uvicorn",
        "isolated_server:app",
        "--app-dir",
        str(project_root / "backend" / "tests"),
        "--host",
        "127.0.0.1",
        "--port",
        port,
    ]

    def _wait_ready(proc: subprocess.Popen[str]) -> None:
        deadline = time.monotonic() + 20.0
        while time.monotonic() < deadline:
            if proc.poll() is not None:
                out, _ = proc.communicate()
                raise RuntimeError(f"uvicorn exited prematurely: {out}")
            try:
                resp = httpx.get(f"{base}/health", trust_env=False, timeout=1.5)
                if resp.status_code == 200:
                    return
            except Exception:
                pass
            time.sleep(0.25)
        raise RuntimeError("Timed out waiting for uvicorn")

    approval_task_id: str
    proc1 = subprocess.Popen(
        cmd, cwd=str(project_root), env=env, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True
    )
    try:
        _wait_ready(proc1)
        with httpx.Client(base_url=base, trust_env=False, timeout=10.0) as c:
            r_app = c.post(
                "/api/v1/orchestrator/tasks",
                json={
                    "title": "Live Approval Task",
                    "description": "Delete old artifact pending approval",
                    "assigned_agent_id": "backend_engineer",
                    "requested_actions": ["delete_files"],
                },
            )
            assert r_app.status_code == 201
            approval_task_id = r_app.json()["id"]
            assert r_app.json()["state"] == "WAITING_FOR_APPROVAL"

            # Verify active duplicate prevention over live HTTP API without idempotency_key
            r_dup = c.post(
                "/api/v1/orchestrator/tasks",
                json={
                    "title": "  live approval task ",
                    "description": "delete OLD artifact pending approval",
                    "assigned_agent_id": "backend_engineer",
                    "requested_actions": ["delete_files"],
                },
            )
            assert r_dup.status_code == 201
            assert r_dup.json()["id"] == approval_task_id
    finally:
        if proc1.poll() is None:
            proc1.terminate()
            try:
                proc1.wait(timeout=5)
            except subprocess.TimeoutExpired:
                proc1.kill()

    # Inject a simulated crashed RUNNING task + dangling dependency cleanly into the persisted SQLite DB
    crashed_payload = _seed_task_record(
        task_id="task-live-dangling",
        title="Live Dangling Crash",
        state=TaskState.RUNNING,
        dependencies=["task-never-existed"],
        slot_id="slot_0",
    ).model_dump(mode="json")
    inject_store = CommandSpaceStore(db_path)
    try:
        asyncio.run(
            inject_store.upsert_task_snapshot(
                "task-live-dangling",
                conversation_id=None,
                project_id=None,
                payload=crashed_payload,
            )
        )
    finally:
        inject_store.close()

    # Restart uvicorn against the persisted DB
    proc2 = subprocess.Popen(
        cmd, cwd=str(project_root), env=env, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True
    )
    try:
        _wait_ready(proc2)
        with httpx.Client(base_url=base, trust_env=False, timeout=10.0) as c:
            res_tasks = c.get("/api/v1/orchestrator/tasks")
            assert res_tasks.status_code == 200
            by_id = {t["id"]: t for t in res_tasks.json()["tasks"]}

            assert by_id[approval_task_id]["state"] == "WAITING_FOR_APPROVAL"
            assert by_id["task-live-dangling"]["state"] == "BLOCKED"
            assert by_id["task-live-dangling"]["failure_category"] == "dependency_failed"

            status = c.get("/api/v1/orchestrator/status").json()
            assert status["slots"]["active_slots"] == 0
    finally:
        if proc2.poll() is None:
            proc2.terminate()
            try:
                proc2.wait(timeout=5)
            except subprocess.TimeoutExpired:
                proc2.kill()


async def test_iterative_llm_batch_crash_recovery_skips_completed_write(
    test_settings: AppSettings,
    agent_registry: AgentRegistry,
    model_registry: ModelRegistry,
    tmp_path: Path,
) -> None:
    proj_ws = test_settings.workspace_dir / "projects" / "proj-ws4-iter"
    proj_ws.mkdir(parents=True, exist_ok=True)
    db_path = tmp_path / "ws4_iter_batch.db"
    store1 = CommandSpaceStore(db_path)
    tool_reg1, real_exec1 = _build_tool_stack(test_settings, agent_registry, store1)
    write_calls: list[str] = []

    class CrashSecondWriteExecutor:
        def __init__(self, inner: ToolExecutor, *, fail_second: bool) -> None:
            self._inner = inner
            self._fail_second = fail_second

        async def execute(self, tool_id: str, request: Any) -> Any:
            if tool_id == "fs.write_file":
                path_arg = str(request.arguments.get("path"))
                write_calls.append(path_arg)
                if self._fail_second and path_arg == "app/second.py":
                    raise RuntimeError("Hard crash during second tool call in LLM batch")
            return await self._inner.execute(tool_id, request)

    sched1, _, runtime1 = _build_scheduler(
        test_settings,
        agent_registry,
        model_registry,
        store1,
        tool_registry=tool_reg1,
        tool_executor=CrashSecondWriteExecutor(real_exec1, fail_second=True),
    )

    async def gen_batch_once(req: Any) -> InferenceResponse:
        if not any(m.role == "tool" for m in req.messages):
            return InferenceResponse(
                content="",
                model="test-model",
                model_profile_id="test-profile",
                provider_id="test",
                latency_ms=5.0,
                tool_calls=[
                    ToolCallRequest(
                        id="call_1",
                        name="fs__write_file",
                        arguments={"path": "app/first.py", "content": "FIRST = 1\n"},
                    ),
                    ToolCallRequest(
                        id="call_2",
                        name="fs__write_file",
                        arguments={"path": "app/second.py", "content": "SECOND = 2\n"},
                    ),
                ],
                finish_reason="tool_calls",
            )
        return InferenceResponse(
            content="Both files written cleanly.",
            model="test-model",
            model_profile_id="test-profile",
            provider_id="test",
            latency_ms=5.0,
            finish_reason="stop",
        )

    runtime1._model_gateway.generate = gen_batch_once  # type: ignore[method-assign]
    await sched1.start()
    task = await sched1.submit_task(
        TaskCreateRequest(
            title="Iterative multi-write batch",
            description="Write two files via LLM tool calls",
            assigned_agent_id="backend_engineer",
            project_id="proj-ws4-iter",
            project_repo_root=str(proj_ws),
            max_retries=0,
        ),
        _wake=False,
    )
    await sched1.run_until_idle(timeout_seconds=5.0)
    await sched1.stop()

    failed = await sched1.get_task(task.id)
    assert failed is not None and failed.state == TaskState.FAILED
    assert write_calls == ["app/first.py", "app/second.py"]

    # Simulate task interrupted in RUNNING at restart
    crashed = failed.model_copy()
    crashed.state = TaskState.RUNNING
    crashed.error = None
    crashed.completed_at_utc = None
    await store1.upsert_task_snapshot(
        crashed.id,
        conversation_id=crashed.conversation_id,
        project_id=crashed.project_id,
        payload=crashed.model_dump(mode="json"),
    )
    store1.close()

    # Restart without injected failure
    store2 = CommandSpaceStore(db_path)
    tool_reg2, real_exec2 = _build_tool_stack(test_settings, agent_registry, store2)
    sched2, _, runtime2 = _build_scheduler(
        test_settings,
        agent_registry,
        model_registry,
        store2,
        tool_registry=tool_reg2,
        tool_executor=CrashSecondWriteExecutor(real_exec2, fail_second=False),
    )
    runtime2._model_gateway.generate = gen_batch_once  # type: ignore[method-assign]
    await sched2.start()
    try:
        await sched2.run_until_idle(timeout_seconds=5.0)
        done = await sched2.get_task(task.id)
        assert done is not None and done.state == TaskState.COMPLETED
        # app/first.py was persisted as completed before crash -> NEVER re-written!
        assert write_calls == ["app/first.py", "app/second.py", "app/second.py"]
        assert (proj_ws / "app/first.py").read_text() == "FIRST = 1\n"
        assert (proj_ws / "app/second.py").read_text() == "SECOND = 2\n"
    finally:
        await sched2.stop()
        store2.close()

