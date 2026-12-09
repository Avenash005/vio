"""Multi-agent orchestrator, task scheduling, messaging, context, logs, and worktrees API."""

from __future__ import annotations

import asyncio
import json
import os
from collections.abc import AsyncIterator
from pathlib import Path, PurePosixPath, PureWindowsPath

from fastapi import APIRouter, Depends, HTTPException, Query, Request, status
from fastapi.responses import StreamingResponse
from pydantic import BaseModel

from app.api.dependencies import (
    get_app_settings,
    get_command_store,
    get_context_store,
    get_log_store,
    get_message_bus,
    get_review_pipeline,
    get_task_scheduler,
    get_worktree_manager,
)
from app.core.config import AppSettings
from app.storage.store import CommandSpaceStore
from app.orchestrator.context import SharedContextStore
from app.orchestrator.logs import ExecutionLogStore
from app.orchestrator.messaging import MessageBus
from app.orchestrator.permissions import PermissionDeniedError
from app.orchestrator.review_pipeline import CodeReviewPipeline, ReviewReport
from app.orchestrator.scheduler import TaskScheduler
from app.orchestrator.schemas import (
    AgentMessage,
    AgentMessageAckRequest,
    AgentMessageCreateRequest,
    AgentMessageListResponse,
    ContextEntry,
    ContextUpdateRequest,
    ExecutionLogListResponse,
    OrchestratorStatusResponse,
    ProjectWorkspaceCleanupResponse,
    SharedContextSnapshot,
    TaskApprovalRequest,
    TaskCreateRequest,
    TaskListResponse,
    TaskReassignRequest,
    TaskRecord,
    WorktreeInfo,
    WorktreeListResponse,
)
from app.orchestrator.state import TaskState
from app.orchestrator.worktrees import WorktreeManager

router = APIRouter(prefix="/orchestrator", tags=["orchestrator"])


@router.get(
    "/status",
    response_model=OrchestratorStatusResponse,
    summary="Get 5-slot orchestrator status and task queue counts",
)
async def get_orchestrator_status(
    scheduler: TaskScheduler = Depends(get_task_scheduler),
) -> OrchestratorStatusResponse:
    return await scheduler.get_status()


@router.post(
    "/tasks",
    response_model=TaskRecord,
    status_code=status.HTTP_201_CREATED,
    summary="Submit a task to the multi-agent scheduler",
)
async def submit_task(
    request: TaskCreateRequest,
    scheduler: TaskScheduler = Depends(get_task_scheduler),
) -> TaskRecord:
    try:
        return await scheduler.submit_task(request)
    except PermissionDeniedError as exc:
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail=str(exc)) from exc
    except ValueError as exc:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_CONTENT, detail=str(exc)
        ) from exc


@router.get("/tasks", response_model=TaskListResponse, summary="List tasks")
async def list_tasks(
    state: TaskState | None = Query(default=None, description="Optional state filter"),
    conversation_id: str | None = Query(default=None, description="Optional conversation filter"),
    scheduler: TaskScheduler = Depends(get_task_scheduler),
) -> TaskListResponse:
    tasks = await scheduler.list_tasks(state=state, conversation_id=conversation_id)
    return TaskListResponse(count=len(tasks), tasks=tasks)


@router.get("/tasks/{task_id}", response_model=TaskRecord, summary="Get task details")
async def get_task(
    task_id: str,
    scheduler: TaskScheduler = Depends(get_task_scheduler),
) -> TaskRecord:
    task = await scheduler.get_task(task_id)
    if task is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=f"Task '{task_id}' not found")
    return task


@router.post("/tasks/{task_id}/cancel", response_model=TaskRecord, summary="Cancel a task")
async def cancel_task(
    task_id: str,
    scheduler: TaskScheduler = Depends(get_task_scheduler),
) -> TaskRecord:
    try:
        return await scheduler.cancel_task(task_id)
    except KeyError as exc:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=str(exc)) from exc


@router.post("/tasks/{task_id}/pause", response_model=TaskRecord, summary="Pause a task")
async def pause_task(
    task_id: str,
    scheduler: TaskScheduler = Depends(get_task_scheduler),
) -> TaskRecord:
    try:
        return await scheduler.pause_task(task_id)
    except KeyError as exc:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=str(exc)) from exc
    except ValueError as exc:
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail=str(exc)) from exc


@router.post("/tasks/{task_id}/resume", response_model=TaskRecord, summary="Resume a paused task")
async def resume_task(
    task_id: str,
    scheduler: TaskScheduler = Depends(get_task_scheduler),
) -> TaskRecord:
    try:
        return await scheduler.resume_task(task_id)
    except KeyError as exc:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=str(exc)) from exc
    except ValueError as exc:
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail=str(exc)) from exc


@router.post(
    "/tasks/{task_id}/reassign",
    response_model=TaskRecord,
    summary="Reassign a queued or paused task to another agent/model",
)
async def reassign_task(
    task_id: str,
    request: TaskReassignRequest,
    scheduler: TaskScheduler = Depends(get_task_scheduler),
) -> TaskRecord:
    try:
        return await scheduler.reassign_task(task_id, request)
    except KeyError as exc:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=str(exc)) from exc
    except ValueError as exc:
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail=str(exc)) from exc


class ReviewCompletionRequest(BaseModel):
    passed: bool = True
    notes: str | None = None


@router.post(
    "/tasks/{task_id}/complete-review",
    response_model=TaskRecord,
    summary="Advance a task from REVIEW or TESTING to COMPLETED or FAILED",
)
async def complete_task_review(
    task_id: str,
    request: ReviewCompletionRequest,
    scheduler: TaskScheduler = Depends(get_task_scheduler),
) -> TaskRecord:
    try:
        return await scheduler.complete_review_or_test_task(
            task_id, passed=request.passed, notes=request.notes
        )
    except KeyError as exc:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=str(exc)) from exc
    except ValueError as exc:
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail=str(exc)) from exc


@router.post(
    "/tasks/{task_id}/approve",
    response_model=TaskRecord,
    summary="Approve or reject a task waiting for approval",
)
async def approve_task(
    task_id: str,
    request: TaskApprovalRequest,
    scheduler: TaskScheduler = Depends(get_task_scheduler),
) -> TaskRecord:
    try:
        return await scheduler.approve_task(task_id, request)
    except KeyError as exc:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=str(exc)) from exc
    except ValueError as exc:
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail=str(exc)) from exc


@router.get(
    "/tasks/{task_id}/logs",
    response_model=ExecutionLogListResponse,
    summary="Get execution logs for a specific task",
)
async def get_task_logs(
    task_id: str,
    limit: int = Query(default=200, ge=1, le=2000),
    log_store: ExecutionLogStore = Depends(get_log_store),
) -> ExecutionLogListResponse:
    logs = await log_store.list_logs(task_id=task_id, limit=limit)
    return ExecutionLogListResponse(count=len(logs), logs=logs)


@router.get("/logs", response_model=ExecutionLogListResponse, summary="Get recent agent execution logs")
async def list_execution_logs(
    agent_id: str | None = Query(default=None),
    limit: int = Query(default=200, ge=1, le=2000),
    log_store: ExecutionLogStore = Depends(get_log_store),
) -> ExecutionLogListResponse:
    logs = await log_store.list_logs(agent_id=agent_id, limit=limit)
    return ExecutionLogListResponse(count=len(logs), logs=logs)


@router.post(
    "/messages",
    response_model=AgentMessage,
    status_code=status.HTTP_201_CREATED,
    summary="Send an agent-to-agent message",
)
async def send_agent_message(
    request: AgentMessageCreateRequest,
    message_bus: MessageBus = Depends(get_message_bus),
) -> AgentMessage:
    try:
        return await message_bus.send(
            from_agent_id=request.from_agent_id,
            to_agent_id=request.to_agent_id,
            task_id=request.task_id,
            context_id=request.context_id,
            idempotency_key=request.idempotency_key,
            message_type=request.message_type,
            content=request.content,
            metadata=request.metadata,
        )
    except ValueError as exc:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_CONTENT, detail=str(exc)
        ) from exc


@router.get("/messages", response_model=AgentMessageListResponse, summary="List agent messages")
async def list_agent_messages(
    to_agent_id: str | None = Query(default=None),
    task_id: str | None = Query(default=None),
    context_id: str | None = Query(default=None),
    unread_only: bool = Query(default=False),
    unacked_only: bool = Query(default=False),
    acked: bool | None = Query(default=None),
    mark_read: bool = Query(default=False),
    limit: int | None = Query(default=None, ge=1, le=2000),
    message_bus: MessageBus = Depends(get_message_bus),
) -> AgentMessageListResponse:
    messages = await message_bus.list_messages(
        to_agent_id=to_agent_id,
        task_id=task_id,
        context_id=context_id,
        include_unscoped=False,
        unread_only=unread_only,
        mark_read=mark_read,
        unacked_only=unacked_only,
        acked=acked,
        limit=limit,
    )
    return AgentMessageListResponse(count=len(messages), messages=messages)


@router.post(
    "/messages/{message_id}/ack",
    response_model=AgentMessage,
    summary="Acknowledge receipt of an agent-to-agent message",
)
async def acknowledge_agent_message(
    message_id: str,
    request: AgentMessageAckRequest | None = None,
    message_bus: MessageBus = Depends(get_message_bus),
) -> AgentMessage:
    try:
        return await message_bus.acknowledge(
            message_id,
            agent_id=request.agent_id if request is not None else None,
        )
    except KeyError as exc:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=str(exc)) from exc
    except ValueError as exc:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_CONTENT, detail=str(exc)
        ) from exc


@router.get(
    "/context/{context_id}",
    response_model=SharedContextSnapshot,
    summary="Inspect shared task context snapshot",
)
async def get_shared_context(
    context_id: str,
    context_store: SharedContextStore = Depends(get_context_store),
) -> SharedContextSnapshot:
    return await context_store.snapshot(context_id)


@router.put(
    "/context/{context_id}",
    response_model=ContextEntry,
    summary="Update a key in shared task context",
)
async def update_shared_context(
    context_id: str,
    request: ContextUpdateRequest,
    context_store: SharedContextStore = Depends(get_context_store),
) -> ContextEntry:
    return await context_store.set(
        context_id,
        request.key,
        request.value,
        author_agent_id=request.author_agent_id,
    )


@router.get(
    "/worktrees",
    response_model=WorktreeListResponse,
    summary="List active isolated Git worktrees and path locks",
)
async def list_worktrees(
    worktree_manager: WorktreeManager = Depends(get_worktree_manager),
) -> WorktreeListResponse:
    worktrees = await worktree_manager.list_worktrees()
    return WorktreeListResponse(count=len(worktrees), worktrees=worktrees)


@router.get(
    "/projects/{project_id}/workspace",
    response_model=WorktreeInfo,
    summary="Inspect persistent workspace for a project",
)
async def get_project_workspace(
    project_id: str,
    worktree_manager: WorktreeManager = Depends(get_worktree_manager),
) -> WorktreeInfo:
    info = await worktree_manager.get_project_workspace(project_id)
    if info is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=f"No active workspace for project '{project_id}'",
        )
    return info


@router.post(
    "/projects/{project_id}/workspace/cleanup",
    response_model=ProjectWorkspaceCleanupResponse,
    summary="Explicitly clean up a persistent project workspace after completion or cancellation",
)
async def cleanup_project_workspace(
    project_id: str,
    scheduler: TaskScheduler = Depends(get_task_scheduler),
) -> ProjectWorkspaceCleanupResponse:
    cleaned = await scheduler.cleanup_project_workspace(project_id)
    return ProjectWorkspaceCleanupResponse(project_id=project_id, cleaned=cleaned)


@router.get("/qa/results", summary="List persisted independent QA verification reports")
async def list_qa_results(
    task_id: str | None = Query(default=None),
    limit: int = Query(default=50, ge=1, le=500),
    command_store: CommandSpaceStore = Depends(get_command_store),
) -> dict[str, object]:
    results = await command_store.list_qa_results(task_id=task_id, limit=limit)
    return {"count": len(results), "results": results}


@router.get("/approvals", summary="List persisted human approval records")
async def list_approvals(
    task_id: str | None = Query(default=None),
    status_filter: str | None = Query(default=None, alias="status"),
    limit: int = Query(default=100, ge=1, le=500),
    command_store: CommandSpaceStore = Depends(get_command_store),
) -> dict[str, object]:
    records = await command_store.list_approval_records(
        task_id=task_id, status=status_filter, limit=limit
    )
    return {"count": len(records), "approvals": records}


@router.get("/errors", summary="List persisted task retry and error diagnostics")
async def list_error_retries(
    task_id: str | None = Query(default=None),
    limit: int = Query(default=100, ge=1, le=500),
    command_store: CommandSpaceStore = Depends(get_command_store),
) -> dict[str, object]:
    errors = await command_store.list_error_retries(task_id=task_id, limit=limit)
    return {"count": len(errors), "errors": errors}


class ReviewRunRequest(BaseModel):
    project_id: str | None = None
    workspace_path: str | None = None
    task_id: str | None = None
    conversation_id: str | None = None
    context_id: str = "default"
    reviewer_agent_id: str = "code_reviewer"
    target_paths: list[str] = []
    preferred_model_id: str | None = None
    allow_fallback: bool = True
    run_tests: bool = True


def _is_foreign_absolute_path(raw_path: str, *, host_os: str | None = None) -> bool:
    """Reject absolute path syntax from another OS before native resolution.

    pathlib interprets a Windows drive path such as ``C:/work`` as a relative
    path on POSIX. If the process cwd is an allowed root, that can turn an
    unauthorized foreign path into an apparently authorized local path.
    """
    windows_path = PureWindowsPath(raw_path)
    host_os = host_os or os.name
    if host_os == "nt":
        if windows_path.drive and not windows_path.is_absolute():
            return True
        # A POSIX-rooted path has no drive and is not a Windows absolute path.
        return PurePosixPath(raw_path).is_absolute() and not windows_path.drive
    # Includes drive-qualified and UNC paths, including drive-relative forms.
    return bool(windows_path.drive)


@router.post(
    "/reviews",
    response_model=ReviewReport,
    status_code=status.HTTP_201_CREATED,
    summary="Run evidence-based Deep Code Review on an authorized workspace",
)
async def run_code_review(
    request: ReviewRunRequest,
    settings: AppSettings = Depends(get_app_settings),
    pipeline: CodeReviewPipeline = Depends(get_review_pipeline),
) -> ReviewReport:
    ws_root: Path | None = None
    if request.workspace_path:
        if _is_foreign_absolute_path(request.workspace_path):
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail="Requested workspace_path is outside permitted workspace/project boundaries",
            )
        candidate = Path(request.workspace_path).resolve()
        allowed_roots = (
            settings.workspace_dir.resolve(),
            settings.project_root.resolve(),
        )
        if not any(candidate.is_relative_to(r) for r in allowed_roots):
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail="Requested workspace_path is outside permitted workspace/project boundaries",
            )
        ws_root = candidate
    elif request.project_id:
        import re

        pid = request.project_id.strip()
        if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._-]{0,63}", pid) or ".." in pid:
            raise HTTPException(
                status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
                detail="Invalid project_id format",
            )
        projects_dir = (settings.workspace_dir / "projects").resolve()
        ws_root = (projects_dir / pid).resolve()
        if not ws_root.is_relative_to(projects_dir):
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail="project_id resolves outside projects workspace boundary",
            )
    else:
        ws_root = settings.workspace_dir.resolve()

    return await pipeline.review_workspace(
        ws_root,
        task_id=request.task_id,
        conversation_id=request.conversation_id,
        project_id=request.project_id,
        context_id=request.context_id,
        reviewer_agent_id=request.reviewer_agent_id,
        target_paths=list(request.target_paths),
        preferred_model_id=request.preferred_model_id,
        allow_fallback=request.allow_fallback,
        run_tests=request.run_tests,
    )


@router.get("/reviews", summary="List persisted Deep Code Review reports")
async def list_code_reviews(
    task_id: str | None = Query(default=None),
    project_id: str | None = Query(default=None),
    conversation_id: str | None = Query(default=None),
    status_filter: str | None = Query(default=None, alias="status"),
    limit: int = Query(default=50, ge=1, le=200),
    command_store: CommandSpaceStore = Depends(get_command_store),
) -> dict[str, object]:
    reports = await command_store.list_review_reports(
        task_id=task_id,
        project_id=project_id,
        conversation_id=conversation_id,
        status=status_filter,
        limit=limit,
    )
    return {"count": len(reports), "reviews": reports}


@router.get(
    "/reviews/{review_id}",
    response_model=ReviewReport,
    summary="Fetch a single persisted Deep Code Review report with findings",
)
async def get_code_review(
    review_id: str,
    command_store: CommandSpaceStore = Depends(get_command_store),
) -> ReviewReport:
    raw = await command_store.get_review_report(review_id)
    if raw is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=f"Review report '{review_id}' not found",
        )
    return ReviewReport.model_validate(raw)


@router.get(
    "/stream",
    summary="Stream real-time orchestrator and agent status events via SSE",
)
async def stream_orchestrator_events(
    request: Request,
    once: bool = Query(
        default=False,
        description="When true, emit the initial snapshot event and close the stream",
    ),
    scheduler: TaskScheduler = Depends(get_task_scheduler),
) -> StreamingResponse:
    cookie_session_id = request.cookies.get("violet_session")
    cookie_authenticated = bool(
        cookie_session_id
        and request.app.state.operator_sessions.get(cookie_session_id)
    )
    async def event_stream() -> AsyncIterator[str]:
        agen = scheduler.subscribe_events()
        try:
            while True:
                if cookie_authenticated and request.app.state.operator_sessions.get(cookie_session_id) is None:
                    return
                try:
                    event = await asyncio.wait_for(anext(agen), timeout=1.0)
                    yield f"data: {json.dumps(event)}\n\n"
                    if once:
                        return
                except TimeoutError:
                    yield ": keepalive\n\n"
                except StopAsyncIteration:
                    return
        finally:
            await agen.aclose()

    return StreamingResponse(
        event_stream(), media_type="text/event-stream",
        headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"},
    )
