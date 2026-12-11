"""Failure-injection and audit tests for Workstream 4 terminal.run crash hardening."""

from __future__ import annotations

import sys
from pathlib import Path
from typing import Any

import pytest

from app.agents.registry import AgentRegistry
from app.core.config import AppSettings
from app.models.registry import ModelRegistry
from app.models.schemas import InferenceResponse
from app.orchestrator.runtime import compute_tool_execution_id
from app.orchestrator.schemas import (
    TaskApprovalRequest,
    TaskCreateRequest,
    TaskToolCall,
)
from app.orchestrator.state import TaskState
from app.storage.store import CommandSpaceStore
from app.tools.terminal import classify_terminal_command
from tests.test_workstream4_reliability import (
    _build_scheduler,
    _build_tool_stack,
    _seed_task_record,
)


def _stub_final_llm(runtime: Any, text: str = "Completed command verification.") -> None:
    async def _fake_generate(_req: Any) -> InferenceResponse:
        return InferenceResponse(
            content=text,
            model="test-model",
            model_profile_id="test-profile",
            provider_id="test",
            latency_ms=5.0,
            finish_reason="stop",
        )

    runtime._model_gateway.generate = _fake_generate


def test_terminal_command_classification_audit() -> None:
    safe_commands = [
        "pytest -q",
        "python -m pytest backend/tests -q",
        "python -m unittest discover",
        "python -m mypy backend/app",
        "git status",
        "git diff --stat",
        "git log -n 5",
        "git branch --list",
        "ruff check .",
        "ruff format --check .",
        "mypy backend/app",
        "npm test",
        "npm run test -- --run",
        "npm run lint",
        "node --check src/main.ts",
        "echo ready",
        "python --version",
    ]
    for cmd in safe_commands:
        cls = classify_terminal_command(cmd)
        assert cls.safe_idempotent is True, f"Expected '{cmd}' to be safe/idempotent: {cls}"

    unsafe_commands = [
        "python scripts/migrate.py",
        "py scripts/seed_db.py",
        "python -m http.server 9000",
        "node scripts/build_assets.js",
        "npx prisma migrate deploy",
        "npm install",
        "npm run build",
        "npm publish",
        "ruff check --fix .",
        "ruff format .",
        "git branch feature/new",
        "git branch -D stale",
        "git diff --output=patch.diff",
        "rm -rf workspace",
        "python -c 'print(1)'",
    ]
    for cmd in unsafe_commands:
        cls = classify_terminal_command(cmd)
        assert cls.safe_idempotent is False, f"Expected '{cmd}' to be non-idempotent/uncertain: {cls}"


async def test_terminal_crash_before_command_execution_recovers_automatically(
    test_settings: AppSettings,
    agent_registry: AgentRegistry,
    model_registry: ModelRegistry,
    tmp_path: Path,
) -> None:
    proj_ws = test_settings.workspace_dir / "projects" / "proj-term-pre"
    proj_ws.mkdir(parents=True, exist_ok=True)
    script_path = proj_ws / "apply_step.py"
    ledger_path = proj_ws / "ledger.txt"
    script_path.write_text(
        "from pathlib import Path\n"
        "with Path('ledger.txt').open('a', encoding='utf-8') as f:\n"
        "    f.write('executed\\n')\n",
        encoding="utf-8",
    )

    cmd = f'"{sys.executable}" apply_step.py'
    call_req = TaskToolCall(tool_id="terminal.run", arguments={"command": cmd, "cwd": "."})

    db_path = tmp_path / "term_pre_crash.db"
    store1 = CommandSpaceStore(db_path)
    t_task = _seed_task_record(
        task_id="task-term-prepared",
        title="Pre-invocation crash recovery",
        state=TaskState.RUNNING,
        assigned_agent_id="qa_engineer",
    )
    t_task.project_id = "proj-term-pre"
    t_task.project_repo_root = str(proj_ws)
    t_task.tool_calls = [call_req]
    await store1.upsert_task_snapshot(
        t_task.id,
        conversation_id=t_task.conversation_id,
        project_id=t_task.project_id,
        payload=t_task.model_dump(mode="json"),
    )

    exec_id = compute_tool_execution_id(
        t_task.id,
        scope="static",
        iteration=0,
        step_index=0,
        tool_id=call_req.tool_id,
        arguments=call_req.arguments,
    )
    # Persist 'prepared' (crash BEFORE subprocess invocation)
    await store1.start_tool_execution(
        execution_id=exec_id,
        task_id=t_task.id,
        agent_id="qa_engineer",
        tool_id=call_req.tool_id,
        scope="static",
        iteration=0,
        step_index=0,
        non_idempotent=True,
        external_side_effect=True,
        arguments=call_req.arguments,
        status="prepared",
    )
    store1.close()

    store2 = CommandSpaceStore(db_path)
    sched2, _, runtime2 = _build_scheduler(test_settings, agent_registry, model_registry, store2)
    _stub_final_llm(runtime2)
    await sched2.start()
    try:
        # Must recover to ASSIGNED (not quarantined) because command had not started yet
        pre = await sched2.get_task(t_task.id)
        assert pre is not None and pre.state == TaskState.ASSIGNED

        await sched2.run_until_idle(timeout_seconds=5.0)
        done = await sched2.get_task(t_task.id)
        assert done is not None and done.state == TaskState.COMPLETED
        assert ledger_path.read_text(encoding="utf-8").splitlines() == ["executed"]
        row = await store2.get_tool_execution(exec_id)
        assert row is not None and row["status"] == "completed"
    finally:
        await sched2.stop()
        store2.close()


async def test_terminal_crash_during_execution_quarantines_and_reconciles_retry(
    test_settings: AppSettings,
    agent_registry: AgentRegistry,
    model_registry: ModelRegistry,
    tmp_path: Path,
) -> None:
    proj_ws = test_settings.workspace_dir / "projects" / "proj-term-mid"
    proj_ws.mkdir(parents=True, exist_ok=True)
    script_path = proj_ws / "mutate_once.py"
    ledger_path = proj_ws / "ledger.txt"
    script_path.write_text(
        "from pathlib import Path\n"
        "with Path('ledger.txt').open('a', encoding='utf-8') as f:\n"
        "    f.write('retried\\n')\n",
        encoding="utf-8",
    )

    cmd = f'"{sys.executable}" mutate_once.py'
    call_req = TaskToolCall(tool_id="terminal.run", arguments={"command": cmd, "cwd": "."})

    db_path = tmp_path / "term_mid_crash.db"
    store1 = CommandSpaceStore(db_path)
    t_task = _seed_task_record(
        task_id="task-term-mid-started",
        title="Interrupted mutating script",
        state=TaskState.RUNNING,
        assigned_agent_id="qa_engineer",
    )
    t_task.project_id = "proj-term-mid"
    t_task.project_repo_root = str(proj_ws)
    t_task.tool_calls = [call_req]
    await store1.upsert_task_snapshot(
        t_task.id,
        conversation_id=t_task.conversation_id,
        project_id=t_task.project_id,
        payload=t_task.model_dump(mode="json"),
    )
    exec_id = compute_tool_execution_id(
        t_task.id,
        scope="static",
        iteration=0,
        step_index=0,
        tool_id=call_req.tool_id,
        arguments=call_req.arguments,
    )
    # Persist 'started' (crash DURING subprocess execution)
    await store1.start_tool_execution(
        execution_id=exec_id,
        task_id=t_task.id,
        agent_id="qa_engineer",
        tool_id=call_req.tool_id,
        scope="static",
        iteration=0,
        step_index=0,
        non_idempotent=True,
        external_side_effect=True,
        arguments=call_req.arguments,
        status="started",
    )
    store1.close()

    # Restart -> MUST quarantine immediately into WAITING_FOR_APPROVAL rather than blindly retrying
    store2 = CommandSpaceStore(db_path)
    sched2, _, runtime2 = _build_scheduler(test_settings, agent_registry, model_registry, store2)
    _stub_final_llm(runtime2)
    await sched2.start()
    try:
        quarantined = await sched2.get_task(t_task.id)
        assert quarantined is not None and quarantined.state == TaskState.WAITING_FOR_APPROVAL
        assert f"confirm_uncertain_tool:{exec_id}" in quarantined.requested_actions
        row_q = await store2.get_tool_execution(exec_id)
        assert row_q is not None and row_q["status"] == "uncertain"
        assert not ledger_path.exists()  # Zero blind re-execution!

        await sched2.run_until_idle(timeout_seconds=5.0)
        assert not ledger_path.exists()

        # Pending approval record created cleanly
        pending = await store2.list_approval_records(task_id=t_task.id, status="pending")
        assert len(pending) >= 1

        # Human confirms outcome didn't happen and explicitly approves retry
        await sched2.approve_task(
            t_task.id,
            TaskApprovalRequest(
                approved_by="operator",
                approve=True,
                reconcile_status="retry",
                reason="Verified ledger.txt absent; safe to run once",
            ),
        )
        await sched2.run_until_idle(timeout_seconds=5.0)

        done = await sched2.get_task(t_task.id)
        assert done is not None and done.state == TaskState.COMPLETED
        assert ledger_path.read_text(encoding="utf-8").splitlines() == ["retried"]
        row_done = await store2.get_tool_execution(exec_id)
        assert row_done is not None and row_done["status"] == "completed"
    finally:
        await sched2.stop()
        store2.close()


async def test_terminal_crash_after_completion_before_persistence_reconciles_without_duplicate(
    test_settings: AppSettings,
    agent_registry: AgentRegistry,
    model_registry: ModelRegistry,
    tmp_path: Path,
) -> None:
    proj_ws = test_settings.workspace_dir / "projects" / "proj-term-post"
    proj_ws.mkdir(parents=True, exist_ok=True)
    script_path = proj_ws / "append_ledger.py"
    ledger_path = proj_ws / "ledger.txt"
    script_path.write_text(
        "from pathlib import Path\n"
        "with Path('ledger.txt').open('a', encoding='utf-8') as f:\n"
        "    f.write('applied_once\\n')\n",
        encoding="utf-8",
    )

    cmd = f'"{sys.executable}" append_ledger.py'
    call_req = TaskToolCall(tool_id="terminal.run", arguments={"command": cmd, "cwd": "."})

    db_path = tmp_path / "term_post_crash.db"
    store1 = CommandSpaceStore(db_path)

    # Inject persistence crash right AFTER subprocess finishes and BEFORE result persists
    async def fail_complete_once(*args: Any, **kwargs: Any) -> Any:
        raise RuntimeError("Simulated DB crash after subprocess completion")

    orig_complete = store1.complete_tool_execution
    store1.complete_tool_execution = fail_complete_once  # type: ignore[method-assign]

    sched1, _, runtime1 = _build_scheduler(test_settings, agent_registry, model_registry, store1)
    _stub_final_llm(runtime1)
    await sched1.start()

    task = await sched1.submit_task(
        TaskCreateRequest(
            title="Append irreversible ledger entry",
            description="Run mutating script cleanly once",
            assigned_agent_id="qa_engineer",
            project_id="proj-term-post",
            project_repo_root=str(proj_ws),
            tool_calls=[call_req],
        ),
        _wake=False,
    )
    exec_id = compute_tool_execution_id(
        task.id,
        scope="static",
        iteration=0,
        step_index=0,
        tool_id=call_req.tool_id,
        arguments=call_req.arguments,
    )
    await sched1.run_until_idle(timeout_seconds=5.0)
    await sched1.stop()

    # Subprocess DID run on disk once, persistence crashed -> task MUST be WAITING_FOR_APPROVAL (never FAILED!)
    assert ledger_path.read_text(encoding="utf-8").splitlines() == ["applied_once"]
    after_crash = await sched1.get_task(task.id)
    assert after_crash is not None and after_crash.state == TaskState.WAITING_FOR_APPROVAL
    row_uncertain = await store1.get_tool_execution(exec_id)
    assert row_uncertain is not None and row_uncertain["status"] == "uncertain"
    store1.complete_tool_execution = orig_complete  # type: ignore[method-assign]
    store1.close()

    # Restart scheduler -> stays quarantined until operator reconciles
    store2 = CommandSpaceStore(db_path)
    sched2, _, runtime2 = _build_scheduler(test_settings, agent_registry, model_registry, store2)
    _stub_final_llm(runtime2)
    await sched2.start()
    try:
        await sched2.run_until_idle(timeout_seconds=5.0)
        still_quarantined = await sched2.get_task(task.id)
        assert (
            still_quarantined is not None
            and still_quarantined.state == TaskState.WAITING_FOR_APPROVAL
        )
        # Side effect MUST still have occurred only once!
        assert ledger_path.read_text(encoding="utf-8").splitlines() == ["applied_once"]

        # Human checks ledger.txt, sees effect already landed, reconciles with mark_completed
        await sched2.approve_task(
            task.id,
            TaskApprovalRequest(
                approved_by="operator",
                approve=True,
                reconcile_status="mark_completed",
                reason="Verified applied_once already present in ledger.txt; skip re-run",
            ),
        )
        await sched2.run_until_idle(timeout_seconds=5.0)

        done = await sched2.get_task(task.id)
        assert done is not None and done.state == TaskState.COMPLETED
        assert ledger_path.read_text(encoding="utf-8").splitlines() == ["applied_once"]
        row_done = await store2.get_tool_execution(exec_id)
        assert row_done is not None and row_done["status"] == "completed"
        assert row_done["output"]["reconciled"] is True
    finally:
        await sched2.stop()
        store2.close()


async def test_terminal_safe_command_automatic_recovery_after_crash(
    test_settings: AppSettings,
    agent_registry: AgentRegistry,
    model_registry: ModelRegistry,
    tmp_path: Path,
) -> None:
    proj_ws = test_settings.workspace_dir / "projects" / "proj-term-safe"
    proj_ws.mkdir(parents=True, exist_ok=True)
    call_req = TaskToolCall(tool_id="terminal.run", arguments={"command": "python --version", "cwd": "."})

    db_path = tmp_path / "term_safe_recovery.db"
    store1 = CommandSpaceStore(db_path)
    safe_task = _seed_task_record(
        task_id="task-term-safe-started",
        title="Safe command interrupted",
        state=TaskState.RUNNING,
        assigned_agent_id="qa_engineer",
    )
    safe_task.project_id = "proj-term-safe"
    safe_task.project_repo_root = str(proj_ws)
    safe_task.tool_calls = [call_req]
    await store1.upsert_task_snapshot(
        safe_task.id,
        conversation_id=safe_task.conversation_id,
        project_id=safe_task.project_id,
        payload=safe_task.model_dump(mode="json"),
    )

    exec_id = compute_tool_execution_id(
        safe_task.id,
        scope="static",
        iteration=0,
        step_index=0,
        tool_id=call_req.tool_id,
        arguments=call_req.arguments,
    )
    # Persist 'started' on a demonstrably safe/idempotent command (external_side_effect=False)
    await store1.start_tool_execution(
        execution_id=exec_id,
        task_id=safe_task.id,
        agent_id="qa_engineer",
        tool_id=call_req.tool_id,
        scope="static",
        iteration=0,
        step_index=0,
        non_idempotent=True,
        external_side_effect=False,
        arguments=call_req.arguments,
        status="started",
    )
    store1.close()

    store2 = CommandSpaceStore(db_path)
    sched2, _, runtime2 = _build_scheduler(test_settings, agent_registry, model_registry, store2)
    _stub_final_llm(runtime2)
    await sched2.start()
    try:
        # Must NOT block on WAITING_FOR_APPROVAL; automatically recovers to ASSIGNED -> runs -> COMPLETED
        pre = await sched2.get_task(safe_task.id)
        assert pre is not None and pre.state == TaskState.ASSIGNED

        await sched2.run_until_idle(timeout_seconds=5.0)
        done = await sched2.get_task(safe_task.id)
        assert done is not None and done.state == TaskState.COMPLETED
        row = await store2.get_tool_execution(exec_id)
        assert row is not None and row["status"] == "completed"
        assert row["output"]["exit_code"] == 0
    finally:
        await sched2.stop()
        store2.close()


async def test_terminal_uncertain_command_abort_and_duplicate_prevention(
    test_settings: AppSettings,
    agent_registry: AgentRegistry,
    model_registry: ModelRegistry,
    tmp_path: Path,
) -> None:
    proj_ws = test_settings.workspace_dir / "projects" / "proj-term-abort"
    proj_ws.mkdir(parents=True, exist_ok=True)
    script_path = proj_ws / "write_flag.py"
    flag_path = proj_ws / "flag.txt"
    script_path.write_text(
        "from pathlib import Path\nPath('flag.txt').write_text('ran', encoding='utf-8')\n",
        encoding="utf-8",
    )

    cmd = f'"{sys.executable}" write_flag.py'
    call_req = TaskToolCall(tool_id="terminal.run", arguments={"command": cmd, "cwd": "."})

    db_path = tmp_path / "term_abort.db"
    store1 = CommandSpaceStore(db_path)
    t_task = _seed_task_record(
        task_id="task-term-abort",
        title="Uncertain command to abort",
        state=TaskState.RUNNING,
        assigned_agent_id="qa_engineer",
    )
    t_task.project_id = "proj-term-abort"
    t_task.project_repo_root = str(proj_ws)
    t_task.tool_calls = [call_req]
    await store1.upsert_task_snapshot(
        t_task.id,
        conversation_id=t_task.conversation_id,
        project_id=t_task.project_id,
        payload=t_task.model_dump(mode="json"),
    )
    exec_id = compute_tool_execution_id(
        t_task.id,
        scope="static",
        iteration=0,
        step_index=0,
        tool_id=call_req.tool_id,
        arguments=call_req.arguments,
    )
    await store1.start_tool_execution(
        execution_id=exec_id,
        task_id=t_task.id,
        agent_id="qa_engineer",
        tool_id=call_req.tool_id,
        scope="static",
        iteration=0,
        step_index=0,
        non_idempotent=True,
        external_side_effect=True,
        arguments=call_req.arguments,
        status="started",
    )
    store1.close()

    store2 = CommandSpaceStore(db_path)
    sched2, _, runtime2 = _build_scheduler(test_settings, agent_registry, model_registry, store2)
    _stub_final_llm(runtime2)
    await sched2.start()
    try:
        assert (await sched2.get_task(t_task.id)).state == TaskState.WAITING_FOR_APPROVAL

        await sched2.approve_task(
            t_task.id,
            TaskApprovalRequest(
                approved_by="operator",
                approve=False,
                reconcile_status="abort",
                reason="Unsafe to re-run interrupted script",
            ),
        )
        await sched2.run_until_idle(timeout_seconds=5.0)
        cancelled = await sched2.get_task(t_task.id)
        assert cancelled is not None and cancelled.state == TaskState.CANCELLED
        assert not flag_path.exists()
        row = await store2.get_tool_execution(exec_id)
        assert row is not None and row["status"] == "aborted"
    finally:
        await sched2.stop()
        store2.close()
