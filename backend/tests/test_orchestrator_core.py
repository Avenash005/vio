"""Unit tests for Phase 3 state machine, permissions, context, messaging, logs, and worktrees."""

from __future__ import annotations

import subprocess
from pathlib import Path

import pytest

from app.agents.registry import AgentRegistry
from app.core.config import SecurityPolicyConfig
from app.orchestrator.context import SharedContextStore
from app.orchestrator.logs import ExecutionLogStore
from app.orchestrator.messaging import MessageBus
from app.orchestrator.permissions import PermissionDeniedError, PermissionEnforcer
from app.orchestrator.state import InvalidStateTransitionError, TaskState, validate_transition
from app.orchestrator.worktrees import FileConflictError, WorktreeManager, normalize_target_path


def test_state_machine_transitions() -> None:
    validate_transition(TaskState.PENDING, TaskState.PLANNED)
    validate_transition(TaskState.PLANNED, TaskState.ASSIGNED)
    validate_transition(TaskState.ASSIGNED, TaskState.WAITING_FOR_APPROVAL)
    validate_transition(TaskState.WAITING_FOR_APPROVAL, TaskState.ASSIGNED)
    validate_transition(TaskState.ASSIGNED, TaskState.RUNNING)
    validate_transition(TaskState.RUNNING, TaskState.COMPLETED)

    with pytest.raises(InvalidStateTransitionError):
        validate_transition(TaskState.COMPLETED, TaskState.RUNNING)
    with pytest.raises(InvalidStateTransitionError):
        validate_transition(TaskState.PENDING, TaskState.COMPLETED)


def test_permission_enforcer_least_privilege_and_approval_gates(
    agent_registry: AgentRegistry,
) -> None:
    policy = SecurityPolicyConfig(
        github_write_enabled=False,
        require_approval_for=["delete_files", "push_protected_branch", "merge_pull_request"],
    )
    enforcer = PermissionEnforcer(policy)

    backend = agent_registry.get_agent("backend_engineer")
    frontend = agent_registry.get_agent("frontend_engineer")
    git_mgr = agent_registry.get_agent("git_manager")
    assert backend is not None and frontend is not None and git_mgr is not None

    assert enforcer.evaluate(backend, ["workspace:write_backend", "tests:run_backend"]).allowed is True

    with pytest.raises(PermissionDeniedError):
        enforcer.evaluate(frontend, ["workspace:write_backend"])

    with pytest.raises(PermissionDeniedError, match="github_write_enabled is False"):
        enforcer.evaluate(git_mgr, ["github_write"])

    gated = enforcer.evaluate(backend, ["workspace:write_backend", "delete_files"])
    assert gated.allowed is False
    assert gated.requires_approval is True
    assert "delete_files" in gated.pending_actions

    approved = enforcer.evaluate(
        backend, ["workspace:write_backend", "delete_files"], approved_actions=["delete_files"]
    )
    assert approved.allowed is True


async def test_context_messaging_and_redacted_logs(agent_registry: AgentRegistry) -> None:
    ctx = SharedContextStore()
    await ctx.set("wf-1", "architecture", "modular-fastapi", author_agent_id="chief_architect")
    await ctx.set_agent_memory("backend_engineer", "last_port", 8000)
    snap = await ctx.snapshot("wf-1")
    assert snap.entries["architecture"].value == "modular-fastapi"
    assert (await ctx.get_agent_memory("backend_engineer"))["last_port"] == 8000

    bus = MessageBus(agent_registry)
    await bus.send(
        from_agent_id="chief_architect",
        to_agent_id="backend_engineer",
        task_id="task-1",
        message_type="handoff",
        content="Implement /api/v1/tasks",
    )
    unread = await bus.list_messages(to_agent_id="backend_engineer", unread_only=True, mark_read=True)
    assert len(unread) == 1
    assert await bus.list_messages(to_agent_id="backend_engineer", unread_only=True) == []

    with pytest.raises(ValueError, match="Unknown recipient"):
        await bus.send(from_agent_id="chief_architect", to_agent_id="ghost_agent", content="hi")

    logs = ExecutionLogStore()
    await logs.record(
        task_id="task-1",
        agent_id="backend_engineer",
        event="error",
        detail="Rejected token sk-secret1234567890abcdef",
    )
    entries = await logs.list_logs(task_id="task-1")
    assert len(entries) == 1
    assert "sk-secret1234567890abcdef" not in entries[0].detail
    assert "[REDACTED]" in entries[0].detail


async def test_worktree_manager_git_isolation_and_path_conflicts(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    repo.mkdir()
    subprocess.run(["git", "init", "-b", "main"], cwd=repo, check=True, capture_output=True)
    subprocess.run(["git", "config", "user.email", "test@violet.local"], cwd=repo, check=True)
    subprocess.run(["git", "config", "user.name", "Violet Test"], cwd=repo, check=True)
    (repo / "README.md").write_text("init\n", encoding="utf-8")
    subprocess.run(["git", "add", "README.md"], cwd=repo, check=True)
    subprocess.run(["git", "commit", "-m", "init"], cwd=repo, check=True, capture_output=True)

    workspace = tmp_path / "workspace"
    wt_mgr = WorktreeManager(repo_root=repo, workspace_dir=workspace)

    with pytest.raises(ValueError, match="traversal"):
        normalize_target_path("../secrets.txt")

    wt1 = await wt_mgr.acquire(
        task_id="t1",
        agent_id="backend_engineer",
        target_paths=["backend/app/main.py"],
        create_worktree=True,
    )
    assert wt1 is not None
    assert wt1.mode == "git_worktree"
    assert wt1.branch == "violet/t1"
    assert Path(wt1.path).exists()

    # Overlapping directory/file path must conflict
    assert await wt_mgr.has_conflict(["backend/app"]) is not None
    with pytest.raises(FileConflictError):
        await wt_mgr.acquire(
            task_id="t2",
            agent_id="qa_engineer",
            target_paths=["backend/app/main.py"],
            create_worktree=True,
        )

    # Disjoint path runs safely in a separate worktree
    wt3 = await wt_mgr.acquire(
        task_id="t3",
        agent_id="frontend_engineer",
        target_paths=["frontend/src/App.tsx"],
        create_worktree=True,
    )
    assert wt3 is not None
    assert Path(wt3.path).exists()
    assert wt_mgr.active_count == 2

    await wt_mgr.release("t1")
    await wt_mgr.release("t3")
    assert wt_mgr.active_count == 0
    assert not Path(wt1.path).exists()
