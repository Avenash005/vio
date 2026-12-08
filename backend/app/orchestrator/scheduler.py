"""Five-slot concurrent multi-agent task scheduler with dependencies, retries, and live events."""

from __future__ import annotations

import asyncio
import hashlib
import json
from collections.abc import AsyncIterator, Awaitable, Callable
from datetime import datetime, timezone
from pathlib import Path
from typing import Any
from uuid import uuid4

from app.agents.registry import AgentRegistry
from app.core.config import AppSettings
from app.models.errors import (
    ProviderAuthError,
    ProviderError,
    ProviderRateLimitError,
    ProviderTimeoutError,
    ProviderUnavailableError,
)
from app.orchestrator.context import SharedContextStore
from app.orchestrator.logs import ExecutionLogStore
from app.orchestrator.messaging import MessageBus
from app.orchestrator.permissions import PermissionDeniedError, PermissionEnforcer
from app.orchestrator.runtime import AgentExecutionOutput, AgentRuntime
from app.orchestrator.schemas import (
    AgentRuntimeStatus,
    AgentStatusListResponse,
    OrchestratorStatusResponse,
    SlotSnapshot,
    TaskApprovalRequest,
    TaskCreateRequest,
    TaskReassignRequest,
    TaskRecord,
)
from app.orchestrator.state import (
    TERMINAL_STATES,
    OrchestratorSlotStatus,
    TaskState,
    validate_transition,
)
from app.orchestrator.worktrees import FileConflictError, WorktreeManager, normalize_target_path
from app.storage.store import CommandSpaceStore, MessageKind
from app.tools.errors import ToolApprovalRequiredError, ToolPermissionDeniedError, ToolTimeoutError


def _utc_now() -> str:
    return datetime.now(timezone.utc).isoformat()


def _classify_failure(exc: BaseException | str) -> str:
    if isinstance(exc, (TimeoutError, ToolTimeoutError, ProviderTimeoutError)):
        return "timeout"
    if isinstance(exc, ProviderAuthError):
        return "provider_auth"
    if isinstance(exc, ProviderRateLimitError):
        return "rate_limit"
    if isinstance(exc, ProviderUnavailableError):
        return "provider_unavailable"
    if isinstance(exc, ProviderError):
        return "provider_error"
    if isinstance(exc, (PermissionDeniedError, ToolPermissionDeniedError)):
        return "permission_denied"
    msg = str(exc).lower()
    if "deadline" in msg:
        return "deadline_exceeded"
    if "qa" in msg:
        return "qa_failed"
    return "agent_crash"


_INACTIVE_DEDUP_STATES: frozenset[TaskState] = TERMINAL_STATES | frozenset(
    {TaskState.FAILED, TaskState.BLOCKED}
)


def _normalize_fingerprint_text(value: str) -> str:
    return " ".join(value.split()).strip().lower()


def compute_task_fingerprint(
    *,
    title: str,
    description: str,
    assigned_agent_id: str,
    context_id: str,
    project_id: str | None,
    conversation_id: str | None,
    parent_task_id: str | None,
    target_paths: list[str],
    dependencies: list[str],
    requested_actions: list[str],
    tool_calls: list[Any],
    post_completion_state: str,
    remediation_attempt: int,
) -> str:
    """Compute a deterministic normalized fingerprint for active-task deduplication."""
    payload = {
        "title": _normalize_fingerprint_text(title),
        "description": _normalize_fingerprint_text(description),
        "assigned_agent_id": assigned_agent_id.strip(),
        "context_id": context_id.strip(),
        "project_id": project_id or "",
        "conversation_id": conversation_id or "",
        "parent_task_id": parent_task_id or "",
        "target_paths": sorted(normalize_target_path(p) for p in target_paths),
        "dependencies": sorted(dependencies),
        "requested_actions": sorted(requested_actions),
        "tool_calls": [
            {
                "tool_id": tc.tool_id if hasattr(tc, "tool_id") else tc.get("tool_id"),
                "arguments": tc.arguments if hasattr(tc, "arguments") else tc.get("arguments", {}),
            }
            for tc in tool_calls
        ],
        "post_completion_state": post_completion_state,
        "remediation_attempt": remediation_attempt,
    }
    raw = json.dumps(payload, sort_keys=True, separators=(",", ":"), default=str)
    digest = hashlib.sha256(raw.encode("utf-8")).hexdigest()[:32]
    return f"fp:{digest}"


class TaskScheduler:
    """Manages task lifecycle, dependencies, priority queuing, and 5 concurrent slots."""

    def __init__(
        self,
        settings: AppSettings,
        agent_registry: AgentRegistry,
        runtime: AgentRuntime,
        permission_enforcer: PermissionEnforcer,
        worktree_manager: WorktreeManager,
        log_store: ExecutionLogStore,
        message_bus: MessageBus,
        context_store: SharedContextStore,
        *,
        command_store: CommandSpaceStore | None = None,
    ) -> None:
        self._settings = settings
        self._agent_registry = agent_registry
        self._runtime = runtime
        self._permissions = permission_enforcer
        self._worktrees = worktree_manager
        self._logs = log_store
        self._messages = message_bus
        self._context = context_store
        self._command_store = command_store

        self._runtime.set_event_publisher(self._publish_runtime_event)

        self._max_slots = settings.orchestrator.max_concurrent_slots
        self._slots: list[SlotSnapshot] = [
            SlotSnapshot(slot_id=f"slot_{i}", busy=False) for i in range(self._max_slots)
        ]
        self._running_futures: dict[str, asyncio.Task[None]] = {}
        self._cancelling_reasons: dict[str, str] = {}
        self._retry_timers: set[asyncio.Task[None]] = set()
        self._tasks: dict[str, TaskRecord] = {}
        self._lock = asyncio.Lock()
        self._dispatch_lock = asyncio.Lock()
        self._wake_event = asyncio.Event()
        self._loop_task: asyncio.Task[None] | None = None
        self._running = False
        self._subscribers: set[asyncio.Queue[dict[str, Any]]] = set()
        self._on_conversation_idle: Callable[[str], Awaitable[None]] | None = None

        self._agent_statuses: dict[str, AgentRuntimeStatus] = {
            agent.id: AgentRuntimeStatus(
                agent_id=agent.id,
                name=agent.name,
                role=agent.role,
                state="idle",
                assigned_model_id=agent.model_profile_id,
                allow_model_fallback=agent.allow_model_fallback,
            )
            for agent in agent_registry.list_agents()
        }

    def set_on_conversation_idle(
        self, callback: Callable[[str], Awaitable[None]] | None
    ) -> None:
        self._on_conversation_idle = callback

    async def start(self) -> None:
        """Hydrate persisted context, messages, assignments, and tasks, recover interrupted work, and start loop."""
        await self._context.hydrate()
        await self._messages.hydrate()
        recovered_tasks: list[TaskRecord] = []
        dangling_blocked_tasks: list[tuple[TaskRecord, list[str]]] = []
        cycle_failed_tasks: list[tuple[TaskRecord, list[str]]] = []
        upstream_blocked_tasks: list[TaskRecord] = []
        preserved_approval_tasks: list[TaskRecord] = []
        active_task_ids: set[str] = set()

        if self._command_store is not None:
            assignments = await self._command_store.list_agent_model_assignments()
            for item in assignments:
                if self._agent_registry.get_agent(item.agent_id) is not None:
                    self._agent_registry.set_model_assignment(
                        item.agent_id,
                        item.model_profile_id,
                        allow_model_fallback=item.allow_model_fallback,
                    )
                    status = self._agent_statuses.get(item.agent_id)
                    if status is not None:
                        status.assigned_model_id = item.model_profile_id
                        status.assigned_provider_id = item.provider_id
                        status.allow_model_fallback = item.allow_model_fallback

            persisted = await self._command_store.list_all_persisted_tasks()
        else:
            persisted = []

        async with self._lock:
            # Ensure fresh slot accounting and baseline agent status on startup
            for slot in self._slots:
                slot.busy = False
                slot.task_id = None
                slot.agent_id = None
                slot.started_at_utc = None
            for status in self._agent_statuses.values():
                if status.state == "running":
                    status.state = "idle"
                    status.current_task_id = None

            for raw_task in persisted:
                try:
                    rec = TaskRecord.model_validate(raw_task)
                except Exception:
                    continue
                if rec.id not in self._tasks:
                    if not rec.task_fingerprint:
                        rec.task_fingerprint = self._compute_record_fingerprint(rec)
                    self._tasks[rec.id] = rec

            # 1. Recover interrupted active execution states (preserving WAITING_FOR_APPROVAL & completed tasks)
            for rec in self._tasks.values():
                if rec.state in TERMINAL_STATES:
                    continue
                if rec.state in (TaskState.WAITING_FOR_APPROVAL, TaskState.APPROVAL):
                    rec.slot_id = None
                    preserved_approval_tasks.append(rec.model_copy())
                    self._set_agent_state_unlocked(
                        rec.assigned_agent_id,
                        state="waiting_for_approval",
                        current_task_id=rec.id,
                    )
                    continue

                prev_state = rec.state
                is_interrupted_stage = rec.state in (
                    TaskState.RUNNING,
                    TaskState.RETRYING,
                    TaskState.PUBLISHING,
                )
                if rec.state in (TaskState.TESTING, TaskState.REVIEW):
                    intentional_hold = (
                        rec.post_completion_state == rec.state.value
                        and rec.completed_at_utc is not None
                        and rec.slot_id is None
                    )
                    is_interrupted_stage = not intentional_hold

                if is_interrupted_stage:
                    self._transition_unlocked(rec, TaskState.ASSIGNED)
                    rec.slot_id = None
                    rec.started_at_utc = None
                    if not rec.error:
                        rec.error = (
                            f"Recovered from interrupted {prev_state.value} state after restart"
                        )
                    recovered_tasks.append(rec.model_copy())

            # 2. Validate dependency graph on startup: dangling references -> BLOCKED
            for rec in self._tasks.values():
                if rec.state in TERMINAL_STATES or rec.state in (
                    TaskState.WAITING_FOR_APPROVAL,
                    TaskState.APPROVAL,
                    TaskState.FAILED,
                    TaskState.BLOCKED,
                ):
                    continue
                missing = [dep_id for dep_id in rec.dependencies if dep_id not in self._tasks]
                if missing:
                    self._transition_unlocked(rec, TaskState.BLOCKED)
                    rec.slot_id = None
                    rec.failure_category = "dependency_failed"
                    rec.error = (
                        f"Blocked due to missing/dangling dependency task(s): {', '.join(missing)}"
                    )
                    dangling_blocked_tasks.append((rec.model_copy(), missing))

            # 3. Validate dependency graph on startup: cycle detection via 3-color DFS -> FAILED
            color: dict[str, int] = {}
            dfs_stack: list[str] = []
            cycle_paths: dict[str, list[str]] = {}

            def _visit_deps(tid: str) -> None:
                color[tid] = 1
                dfs_stack.append(tid)
                node = self._tasks.get(tid)
                if node is not None and node.state not in TERMINAL_STATES:
                    for dep_id in node.dependencies:
                        dep = self._tasks.get(dep_id)
                        if dep is None or dep.state in TERMINAL_STATES:
                            continue
                        dep_c = color.get(dep_id, 0)
                        if dep_c == 1:
                            idx = dfs_stack.index(dep_id)
                            cycle = [*dfs_stack[idx:], dep_id]
                            for member_id in dfs_stack[idx:]:
                                cycle_paths.setdefault(member_id, cycle)
                        elif dep_c == 0:
                            _visit_deps(dep_id)
                dfs_stack.pop()
                color[tid] = 2

            for tid, node in self._tasks.items():
                if node.state not in TERMINAL_STATES and color.get(tid, 0) == 0:
                    _visit_deps(tid)

            for member_id, cycle in cycle_paths.items():
                node = self._tasks.get(member_id)
                if node is None or node.state in TERMINAL_STATES or node.state == TaskState.FAILED:
                    continue
                if node.state in (TaskState.WAITING_FOR_APPROVAL, TaskState.APPROVAL):
                    continue
                self._transition_unlocked(node, TaskState.FAILED)
                node.slot_id = None
                node.failure_category = "dependency_cycle"
                node.error = f"Detected dependency cycle on startup: {' -> '.join(cycle)}"
                node.completed_at_utc = _utc_now()
                cycle_failed_tasks.append((node.model_copy(), cycle))

            # 4. Fixed-point propagation of failed/cancelled/blocked upstream dependencies
            while True:
                changed = False
                for rec in self._tasks.values():
                    if rec.state not in (
                        TaskState.RECEIVED,
                        TaskState.PENDING,
                        TaskState.PLANNED,
                        TaskState.QUEUED,
                        TaskState.ASSIGNED,
                    ):
                        continue
                    if self._check_dependencies_unlocked(rec) == "failed":
                        self._transition_unlocked(rec, TaskState.BLOCKED)
                        rec.slot_id = None
                        rec.failure_category = "dependency_failed"
                        rec.error = (
                            "Blocked because an upstream dependency failed, was cancelled, or was invalid"
                        )
                        upstream_blocked_tasks.append(rec.model_copy())
                        changed = True
                if not changed:
                    break

            recovered_by_id = {t.id for t in recovered_tasks}
            invalidated_ids = (
                {t.id for t, _ in dangling_blocked_tasks}
                | {t.id for t, _ in cycle_failed_tasks}
                | {t.id for t in upstream_blocked_tasks}
            )
            recovered_tasks = [t for t in recovered_tasks if t.id not in invalidated_ids]
            for tid, rec in self._tasks.items():
                if rec.state not in (TERMINAL_STATES | {TaskState.FAILED, TaskState.BLOCKED}):
                    active_task_ids.add(tid)

        # 1.5 Quarantine tasks with interrupted uncertain tool/command executions BEFORE dispatch
        uncertain_quarantined_tasks: list[TaskRecord] = []
        if self._command_store is not None:
            candidate_ids = [
                rec.id
                for rec in self._tasks.values()
                if rec.state
                not in (TERMINAL_STATES | {TaskState.FAILED, TaskState.BLOCKED, TaskState.CANCELLED})
            ]
            for tid in candidate_ids:
                live_snap = await self.get_task(tid)
                if live_snap is None:
                    continue
                exec_rows = await self._command_store.list_tool_executions(task_id=tid)
                unconfirmed = [
                    row
                    for row in exec_rows
                    if row.get("external_side_effect")
                    and row.get("status") in ("started", "uncertain")
                    and f"confirm_uncertain_tool:{row['execution_id']}"
                    not in live_snap.approved_actions
                ]
                if not unconfirmed:
                    continue
                reasons: list[str] = []
                actions_to_add: list[str] = []
                for row in unconfirmed:
                    eid = row["execution_id"]
                    actions_to_add.append(f"confirm_uncertain_tool:{eid}")
                    cmd = (row.get("arguments") or {}).get("command")
                    desc = (
                        f"{row['tool_id']} (`{cmd}`)"
                        if row["tool_id"] == "terminal.run" and cmd
                        else row["tool_id"]
                    )
                    reason_item = (
                        f"Interrupted execution {eid} of {desc} left outcome uncertain "
                        "(never assumed failed); verify side effects and approve reconciliation."
                    )
                    reasons.append(reason_item)
                    if row.get("status") == "started":
                        await self._command_store.fail_tool_execution(
                            eid, error=reason_item, status="uncertain"
                        )
                joined_reason = "; ".join(reasons)
                async with self._lock:
                    live = self._tasks.get(tid)
                    if live is not None and live.state not in (
                        TERMINAL_STATES | {TaskState.FAILED, TaskState.BLOCKED}
                    ):
                        for act in actions_to_add:
                            if act not in live.requested_actions:
                                live.requested_actions.append(act)
                        if live.state not in (TaskState.WAITING_FOR_APPROVAL, TaskState.APPROVAL):
                            self._transition_unlocked(live, TaskState.WAITING_FOR_APPROVAL)
                        live.slot_id = None
                        live.approval_reason = joined_reason
                        self._set_agent_state_unlocked(
                            live.assigned_agent_id,
                            state="waiting_for_approval",
                            current_task_id=live.id,
                        )
                        snap = live.model_copy()
                        uncertain_quarantined_tasks.append(snap)
                        preserved_approval_tasks = [
                            p for p in preserved_approval_tasks if p.id != tid
                        ]
                        preserved_approval_tasks.append(snap)
                        recovered_tasks = [r for r in recovered_tasks if r.id != tid]
                        active_task_ids.add(tid)

        # Ensure preserved WAITING_FOR_APPROVAL tasks retain pending approval records in SQLite
        if self._command_store is not None:
            for rec in preserved_approval_tasks:
                try:
                    existing_pending = await self._command_store.list_approval_records(
                        task_id=rec.id, status="pending", limit=5
                    )
                    if not existing_pending:
                        action = (
                            rec.requested_actions[-1]
                            if rec.requested_actions
                            else "manual_approval"
                        )
                        await self._command_store.create_approval_record(
                            task_id=rec.id,
                            action=action,
                            requested_by=rec.assigned_agent_id,
                            metadata={
                                "reason": rec.approval_reason or "Preserved pending approval across restart"
                            },
                        )
                except Exception:
                    pass

        for rec in uncertain_quarantined_tasks:
            await self._persist_task(rec)
            await self._logs.record(
                task_id=rec.id,
                agent_id=rec.assigned_agent_id,
                level="WARNING",
                event="task_quarantined_uncertain",
                detail=rec.approval_reason or "Quarantined interrupted uncertain execution",
            )

        for rec in recovered_tasks:
            await self._persist_task(rec)
            await self._logs.record(
                task_id=rec.id,
                agent_id=rec.assigned_agent_id,
                level="WARNING",
                event="task_recovered",
                detail=f"Recovered interrupted task '{rec.title}' back to ASSIGNED on startup",
            )

        for rec, missing in dangling_blocked_tasks:
            await self._persist_task(rec)
            await self._logs.record(
                task_id=rec.id,
                agent_id=rec.assigned_agent_id,
                level="ERROR",
                event="dependency_orphaned",
                detail=f"Dangling dependency references on startup: {', '.join(missing)}",
            )

        for rec, cycle in cycle_failed_tasks:
            await self._persist_task(rec)
            await self._logs.record(
                task_id=rec.id,
                agent_id=rec.assigned_agent_id,
                level="ERROR",
                event="dependency_cycle_detected",
                detail=f"Dependency cycle detected on startup: {' -> '.join(cycle)}",
            )

        for rec in upstream_blocked_tasks:
            await self._persist_task(rec)
            await self._logs.record(
                task_id=rec.id,
                agent_id=rec.assigned_agent_id,
                level="WARNING",
                event="task_blocked",
                detail=rec.error or "Blocked by failed upstream dependency on startup",
            )

        await self._worktrees.cleanup_orphaned_worktrees(active_task_ids)

        if self._running:
            return
        self._running = True
        self._loop_task = asyncio.create_task(self._scheduler_loop(), name="violet-scheduler")

    async def stop(self) -> None:
        """Stop the background scheduler loop and cancel active tasks cleanly."""
        self._running = False
        self._wake_event.set()
        if self._loop_task is not None:
            self._loop_task.cancel()
            try:
                await self._loop_task
            except asyncio.CancelledError:
                pass
            self._loop_task = None

        for timer in list(self._retry_timers):
            timer.cancel()
        self._retry_timers.clear()

        active_handles = list(self._running_futures.values())
        for handle in active_handles:
            handle.cancel()
        if active_handles:
            await asyncio.gather(*active_handles, return_exceptions=True)

    async def _scheduler_loop(self) -> None:
        import logging as _logging

        _sched_log = _logging.getLogger("violet_orchestrator.scheduler")
        while self._running:
            try:
                self._wake_event.clear()
                await self.dispatch_once()
                if not self._running:
                    break
                await self._wake_event.wait()
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                _sched_log.exception("Unhandled error in scheduler loop: %s", exc)
                await asyncio.sleep(0.5)

    def _notify_subscribers(self, event_type: str, payload: dict[str, Any]) -> None:
        event = {"type": event_type, "timestamp_utc": _utc_now(), **payload}
        for queue in list(self._subscribers):
            if not queue.full():
                queue.put_nowait(event)

    async def _persist_task(self, task: TaskRecord) -> None:
        if self._command_store is not None:
            await self._command_store.upsert_task_snapshot(
                task.id,
                conversation_id=task.conversation_id,
                project_id=task.project_id,
                payload=task.model_dump(),
            )

    async def _publish_task_chat_event(
        self,
        task: TaskRecord,
        kind: MessageKind,
        content: str,
        *,
        model_id: str | None = None,
        provider_id: str | None = None,
        metadata: dict[str, Any] | None = None,
    ) -> None:
        if self._command_store is None or not task.conversation_id:
            return
        agent = self._agent_registry.get_agent(task.assigned_agent_id)
        sender_name = agent.name if agent is not None else task.assigned_agent_id
        proj_id = task.project_id or "proj-default"
        record = await self._command_store.append_message(
            conversation_id=task.conversation_id,
            project_id=proj_id,
            sender_type="agent",
            sender_id=task.assigned_agent_id,
            sender_name=sender_name,
            message_kind=kind,
            content=content,
            model_id=model_id or task.assigned_model_id or (agent.model_profile_id if agent else None),
            provider_id=provider_id or task.assigned_provider_id,
            task_id=task.id,
            metadata=metadata,
        )
        self._notify_subscribers("command_message", {"message": record.model_dump()})

    async def _publish_runtime_event(
        self,
        task: TaskRecord,
        kind: MessageKind,
        content: str,
        model_id: str | None,
        provider_id: str | None,
        metadata: dict[str, Any] | None,
    ) -> None:
        tracked: TaskRecord | None = None
        if model_id or provider_id:
            async with self._lock:
                candidate = self._tasks.get(task.id)
                if candidate is not None and (
                    (model_id and candidate.assigned_model_id != model_id)
                    or (provider_id and candidate.assigned_provider_id != provider_id)
                ):
                    if model_id:
                        candidate.assigned_model_id = model_id
                    if provider_id:
                        candidate.assigned_provider_id = provider_id
                    candidate.updated_at_utc = _utc_now()
                    tracked = candidate.model_copy()
        if tracked is not None:
            await self._persist_task(tracked)
            self._notify_subscribers("task_updated", {"task": tracked.model_dump()})
        await self._publish_task_chat_event(
            task,
            kind,
            content,
            model_id=model_id,
            provider_id=provider_id,
            metadata=metadata,
        )

    async def subscribe_events(self) -> AsyncIterator[dict[str, Any]]:
        """Subscribe to real-time orchestrator task and agent status events."""
        queue: asyncio.Queue[dict[str, Any]] = asyncio.Queue(maxsize=200)
        self._subscribers.add(queue)
        try:
            snapshot = await self.get_status()
            yield {"type": "snapshot", "timestamp_utc": _utc_now(), "status": snapshot.model_dump()}
            while True:
                item = await queue.get()
                yield item
        finally:
            self._subscribers.discard(queue)

    async def update_agent_model_assignment(
        self,
        agent_id: str,
        model_profile_id: str | None,
        provider_id: str | None,
        *,
        allow_model_fallback: bool = True,
    ) -> AgentRuntimeStatus:
        """Persist and apply a live model assignment to an agent without restarting."""
        updated_agent = self._agent_registry.set_model_assignment(
            agent_id, model_profile_id, allow_model_fallback=allow_model_fallback
        )
        if self._command_store is not None:
            await self._command_store.set_agent_model_assignment(
                agent_id,
                model_profile_id,
                provider_id,
                allow_model_fallback=allow_model_fallback,
            )
        async with self._lock:
            status = self._agent_statuses.get(agent_id)
            if status is None:
                status = AgentRuntimeStatus(
                    agent_id=updated_agent.id,
                    name=updated_agent.name,
                    role=updated_agent.role,
                )
                self._agent_statuses[agent_id] = status
            status.assigned_model_id = model_profile_id
            status.assigned_provider_id = provider_id
            status.allow_model_fallback = allow_model_fallback
            status.model_fallback_used = False
            status.preferred_model_warning = None
            status.last_activity_utc = _utc_now()
            snapshot = status.model_copy()

        self._notify_subscribers(
            "agent_model_updated",
            {
                "agent_id": agent_id,
                "model_profile_id": model_profile_id,
                "provider_id": provider_id,
                "allow_model_fallback": allow_model_fallback,
            },
        )
        return snapshot

    async def _resolve_project_repo_root(self, project_id: str | None) -> Path | None:
        if project_id is None or self._command_store is None:
            return None
        project = await self._command_store.get_project(project_id)
        if project is None:
            return None
        raw = (project.repo_path if project.repo_path is not None else ".").strip()
        if raw in ("", "isolated"):
            return (self._settings.workspace_dir / "projects" / project_id).resolve()
        if raw == ".":
            return self._settings.project_root.resolve()
        if len(raw) >= 2 and raw[1] == ":" and not Path(raw).is_absolute():
            return None
        candidate = Path(raw)
        if candidate.is_absolute():
            resolved = candidate.resolve()
        else:
            resolved = (self._settings.project_root / candidate).resolve()
        default_root = self._settings.project_root.resolve()
        workspace_dir = self._settings.workspace_dir.resolve()
        if not (resolved.is_relative_to(default_root) or resolved.is_relative_to(workspace_dir)):
            return None
        return resolved

    async def cleanup_project_workspace(self, project_id: str) -> bool:
        proj_repo = await self._resolve_project_repo_root(project_id)
        return await self._worktrees.cleanup_project_workspace(
            project_id, project_repo_root=proj_repo
        )

    @staticmethod
    def _compute_record_fingerprint(rec: TaskRecord) -> str:
        return compute_task_fingerprint(
            title=rec.title,
            description=rec.description,
            assigned_agent_id=rec.assigned_agent_id,
            context_id=rec.context_id,
            project_id=rec.project_id,
            conversation_id=rec.conversation_id,
            parent_task_id=rec.parent_task_id,
            target_paths=list(rec.target_paths),
            dependencies=list(rec.dependencies),
            requested_actions=list(rec.requested_actions),
            tool_calls=list(rec.tool_calls),
            post_completion_state=rec.post_completion_state,
            remediation_attempt=rec.remediation_attempt,
        )

    async def submit_task(
        self, request: TaskCreateRequest, *, _wake: bool = True
    ) -> TaskRecord:
        """Validate, deduplicate by key or active fingerprint, register, and enqueue a new task."""
        agent = self._agent_registry.get_agent(request.assigned_agent_id)
        if agent is None:
            raise ValueError(f"Unknown agent '{request.assigned_agent_id}'")

        normalized_paths = [normalize_target_path(p) for p in request.target_paths]
        if request.project_repo_root:
            raw_rr = request.project_repo_root.strip()
            if len(raw_rr) >= 2 and raw_rr[1] == ":" and not Path(raw_rr).is_absolute():
                raise ValueError(f"Drive-relative project_repo_root is forbidden: '{request.project_repo_root}'")
            cand_rr = Path(raw_rr).resolve()
            default_rr = self._settings.project_root.resolve()
            ws_rr = self._settings.workspace_dir.resolve()
            if (
                cand_rr == cand_rr.parent
                or str(cand_rr).lower().startswith(("c:\\windows", "/etc", "/usr", "/bin"))
                or not (cand_rr.is_relative_to(default_rr) or cand_rr.is_relative_to(ws_rr))
            ):
                raise ValueError(
                    f"project_repo_root '{request.project_repo_root}' is outside permitted boundaries"
                )
        fingerprint = compute_task_fingerprint(
            title=request.title,
            description=request.description,
            assigned_agent_id=agent.id,
            context_id=request.context_id,
            project_id=request.project_id,
            conversation_id=request.conversation_id,
            parent_task_id=request.parent_task_id,
            target_paths=normalized_paths,
            dependencies=list(request.dependencies),
            requested_actions=list(request.requested_actions),
            tool_calls=list(request.tool_calls),
            post_completion_state=request.post_completion_state,
            remediation_attempt=request.remediation_attempt,
        )

        # 1. Explicit idempotent duplicate detection by idempotency_key (covers all states)
        if request.idempotency_key:
            async with self._lock:
                for existing in self._tasks.values():
                    if existing.idempotency_key == request.idempotency_key:
                        return existing.model_copy()
            if self._command_store is not None:
                raw_existing = await self._command_store.find_task_by_idempotency_key(
                    request.idempotency_key
                )
                if raw_existing is not None:
                    try:
                        rec = TaskRecord.model_validate(raw_existing)
                        async with self._lock:
                            self._tasks.setdefault(rec.id, rec)
                        return rec.model_copy()
                    except Exception:
                        pass

        # 2. Active task duplicate prevention using normalized task fingerprint (unless opted out)
        dedup_hit: TaskRecord | None = None
        async with self._lock:
            if not request.allow_duplicate:
                for existing in self._tasks.values():
                    if existing.state in _INACTIVE_DEDUP_STATES:
                        continue
                    existing_fp = existing.task_fingerprint or self._compute_record_fingerprint(
                        existing
                    )
                    if existing_fp == fingerprint:
                        dedup_hit = existing.model_copy()
                        break

            if dedup_hit is None:
                for dep_id in request.dependencies:
                    if dep_id not in self._tasks:
                        raise ValueError(f"Unknown dependency task_id '{dep_id}'")
                if len(set(request.dependencies)) != len(request.dependencies):
                    raise ValueError("Duplicate dependency task IDs are not permitted")

                perm_result = self._permissions.evaluate(agent, request.requested_actions)

                now = _utc_now()
                task_id = f"task-{uuid4().hex[:10]}"
                task = TaskRecord(
                    id=task_id,
                    title=request.title,
                    description=request.description,
                    assigned_agent_id=agent.id,
                    priority=request.priority,
                    complexity=request.complexity,
                    required_capabilities=list(request.required_capabilities),
                    requested_actions=list(request.requested_actions),
                    target_paths=normalized_paths,
                    dependencies=list(request.dependencies),
                    tool_calls=list(request.tool_calls),
                    context_id=request.context_id,
                    conversation_id=request.conversation_id,
                    project_id=request.project_id,
                    require_worktree=request.require_worktree,
                    timeout_seconds=request.timeout_seconds
                    or float(self._settings.orchestrator.default_timeout_seconds),
                    max_retries=(
                        request.max_retries
                        if request.max_retries is not None
                        else self._settings.orchestrator.max_retries
                    ),
                    prefer_local=request.prefer_local,
                    allow_cloud=request.allow_cloud,
                    preferred_model_id=request.preferred_model_id or agent.model_profile_id,
                    allow_model_fallback=(
                        request.allow_model_fallback
                        if request.allow_model_fallback is not None
                        else agent.allow_model_fallback
                    ),
                    max_tool_iterations=(
                        request.max_tool_iterations
                        if request.max_tool_iterations is not None
                        else self._settings.orchestrator.max_tool_iterations
                    ),
                    remediation_attempt=request.remediation_attempt,
                    max_remediation_attempts=(
                        request.max_remediation_attempts
                        if request.max_remediation_attempts is not None
                        else self._settings.orchestrator.max_remediation_attempts
                    ),
                    parent_task_id=request.parent_task_id,
                    project_repo_root=request.project_repo_root,
                    post_completion_state=request.post_completion_state,
                    idempotency_key=request.idempotency_key,
                    task_fingerprint=fingerprint,
                    deadline_utc=request.deadline_utc,
                    expected_outputs=list(request.expected_outputs),
                    expected_content=dict(request.expected_content),
                    state=TaskState.RECEIVED,
                    created_at_utc=now,
                    updated_at_utc=now,
                )

                self._transition_unlocked(task, TaskState.PLANNED)
                self._transition_unlocked(task, TaskState.QUEUED)
                self._transition_unlocked(task, TaskState.ASSIGNED)

                if perm_result.requires_approval:
                    self._transition_unlocked(task, TaskState.WAITING_FOR_APPROVAL)
                    task.approval_reason = perm_result.reason
                    self._set_agent_state_unlocked(
                        agent.id,
                        state="waiting_for_approval",
                        current_task_id=task.id,
                    )

                self._tasks[task.id] = task
                snapshot = task.model_copy()

        if dedup_hit is not None:
            await self._logs.record(
                task_id=dedup_hit.id,
                agent_id=dedup_hit.assigned_agent_id,
                event="task_deduplicated",
                detail=(
                    f"Returned existing active task '{dedup_hit.id}' "
                    f"(state={dedup_hit.state.value}, fingerprint={fingerprint})"
                ),
            )
            return dedup_hit

        await self._persist_task(snapshot)
        if self._command_store is not None:
            try:
                await self._command_store.record_agent_assignment(
                    task_id=snapshot.id,
                    agent_id=agent.id,
                    model_profile_id=snapshot.preferred_model_id,
                    assigned_by="scheduler",
                    reason="Initial task assignment",
                )
                if snapshot.state == TaskState.WAITING_FOR_APPROVAL:
                    await self._command_store.create_approval_record(
                        task_id=snapshot.id,
                        action=",".join(snapshot.requested_actions) or "task_execution",
                        requested_by=agent.id,
                        metadata={"reason": snapshot.approval_reason},
                    )
            except Exception:
                pass
        await self._logs.record(
            task_id=snapshot.id,
            agent_id=agent.id,
            event="task_submitted",
            detail=f"Submitted '{snapshot.title}' (state={snapshot.state.value}, priority={snapshot.priority})",
        )
        await self._publish_task_chat_event(
            snapshot,
            "approval_request" if snapshot.state == TaskState.WAITING_FOR_APPROVAL else "task_accepted",
            (
                f"Task `{snapshot.title}` requires explicit approval: {snapshot.approval_reason}"
                if snapshot.state == TaskState.WAITING_FOR_APPROVAL
                else f"Accepted task `{snapshot.title}` (priority P{snapshot.priority}, complexity {snapshot.complexity.value})."
            ),
            metadata={"state": snapshot.state.value},
        )
        self._notify_subscribers("task_submitted", {"task_id": snapshot.id, "state": snapshot.state.value})
        if _wake:
            self._wake_event.set()
        return snapshot

    def _transition_unlocked(self, task: TaskRecord, target: TaskState) -> None:
        validate_transition(task.state, target)
        task.state = target
        task.updated_at_utc = _utc_now()

    def _set_agent_state_unlocked(
        self,
        agent_id: str,
        *,
        state: str,
        current_task_id: str | None = None,
        model_id: str | None = None,
        provider_id: str | None = None,
        completed_delta: int = 0,
        failed_delta: int = 0,
    ) -> None:
        status = self._agent_statuses.get(agent_id)
        if status is None:
            return
        status.state = state  # type: ignore[assignment]
        status.current_task_id = current_task_id
        if model_id is not None:
            status.assigned_model_id = model_id
        if provider_id is not None:
            status.assigned_provider_id = provider_id
        status.tasks_completed += completed_delta
        status.tasks_failed += failed_delta
        status.last_activity_utc = _utc_now()

    async def _maybe_finalize_conversation(self, conversation_id: str | None) -> None:
        if not conversation_id or self._on_conversation_idle is None:
            return
        async with self._lock:
            conv_tasks = [
                t for t in self._tasks.values() if t.conversation_id == conversation_id
            ]
            if not conv_tasks:
                return
            done_states = {
                TaskState.COMPLETED,
                TaskState.FAILED,
                TaskState.CANCELLED,
                TaskState.BLOCKED,
            }
            if any(t.state not in done_states for t in conv_tasks):
                return
            if any(tid in self._running_futures for tid in (t.id for t in conv_tasks)):
                return
        await self._on_conversation_idle(conversation_id)

    async def dispatch_once(self) -> list[str]:
        """Serialize dispatch cycles so background loop and run_until_idle never race on slots."""
        async with self._dispatch_lock:
            return await self._dispatch_once_impl()

    async def _dispatch_once_impl(self) -> list[str]:
        """Dispatch highest-priority eligible tasks into available concurrent slots."""
        dispatched: list[str] = []
        started_snapshots: list[TaskRecord] = []
        blocked_snapshots: list[TaskRecord] = []
        failed_snapshots: list[TaskRecord] = []
        approval_snapshots: list[TaskRecord] = []

        async with self._lock:
            proj_ids = {
                t.project_id
                for t in self._tasks.values()
                if t.state in (TaskState.ASSIGNED, TaskState.QUEUED) and t.project_id is not None
            }
        project_repo_map: dict[str, Path | None] = {}
        for pid in proj_ids:
            project_repo_map[pid] = await self._resolve_project_repo_root(pid)

        # Phase 1: Under lock, evaluate eligibility and reserve slots without holding lock across git I/O
        reservations: list[tuple[TaskRecord, SlotSnapshot, bool, Path | None]] = []
        now_dt = datetime.now(timezone.utc)
        async with self._lock:
            free_slots = [slot for slot in self._slots if not slot.busy]
            if not free_slots:
                return dispatched

            # Transitive propagation pass: fail expired deadlines and block downstream dependencies to a fixed point
            while True:
                changed = False
                for task in self._tasks.values():
                    if task.state not in (TaskState.ASSIGNED, TaskState.QUEUED):
                        continue
                    if task.deadline_utc:
                        try:
                            dl = datetime.fromisoformat(task.deadline_utc)
                            if dl.tzinfo is None:
                                dl = dl.replace(tzinfo=timezone.utc)
                            if now_dt >= dl:
                                self._transition_unlocked(task, TaskState.FAILED)
                                task.error = f"Task deadline ({task.deadline_utc}) exceeded before execution"
                                task.failure_category = "deadline_exceeded"
                                task.completed_at_utc = _utc_now()
                                failed_snapshots.append(task.model_copy())
                                changed = True
                                continue
                        except ValueError:
                            pass
                    if self._check_dependencies_unlocked(task) == "failed":
                        self._transition_unlocked(task, TaskState.BLOCKED)
                        task.error = "Blocked because an upstream dependency failed or was cancelled"
                        task.failure_category = "dependency_failed"
                        blocked_snapshots.append(task.model_copy())
                        changed = True
                if not changed:
                    break

            candidates = [
                t for t in self._tasks.values() if t.state in (TaskState.ASSIGNED, TaskState.QUEUED)
            ]
            candidates.sort(key=lambda t: (-t.priority, t.created_at_utc))

            for task in candidates:
                if not free_slots:
                    break

                dep_status = self._check_dependencies_unlocked(task)
                if dep_status == "waiting":
                    continue

                agent = self._agent_registry.get_agent(task.assigned_agent_id)
                if agent is None:
                    self._transition_unlocked(task, TaskState.FAILED)
                    task.error = f"Assigned agent '{task.assigned_agent_id}' not found"
                    task.failure_category = "unknown_agent"
                    failed_snapshots.append(task.model_copy())
                    continue

                try:
                    perm = self._permissions.evaluate(
                        agent, task.requested_actions, task.approved_actions
                    )
                except PermissionDeniedError as exc:
                    self._transition_unlocked(task, TaskState.FAILED)
                    task.error = str(exc)
                    task.failure_category = "permission_denied"
                    failed_snapshots.append(task.model_copy())
                    continue

                if perm.requires_approval:
                    self._transition_unlocked(task, TaskState.WAITING_FOR_APPROVAL)
                    task.approval_reason = perm.reason
                    self._set_agent_state_unlocked(
                        agent.id, state="waiting_for_approval", current_task_id=task.id
                    )
                    approval_snapshots.append(task.model_copy())
                    continue

                slot = free_slots.pop(0)
                slot.busy = True
                slot.task_id = task.id
                slot.agent_id = agent.id
                slot.started_at_utc = _utc_now()

                is_readonly_reviewer = task.assigned_agent_id in ("code_reviewer", "security_reviewer")
                create_wt = (
                    task.require_worktree
                    if is_readonly_reviewer
                    else (task.require_worktree or bool(task.target_paths))
                )
                proj_repo = project_repo_map.get(task.project_id) if task.project_id else None
                if proj_repo is not None and not task.project_repo_root:
                    task.project_repo_root = str(proj_repo)
                reservations.append((task.model_copy(), slot, create_wt, proj_repo))

        # Phase 2: Acquire worktrees concurrently outside self._lock so API/status endpoints never stall
        async def _acquire_for_reservation(
            task_snap: TaskRecord, slot: SlotSnapshot, create_wt: bool, proj_repo: Path | None
        ) -> tuple[TaskRecord, SlotSnapshot, Any, str | None]:
            conflict = await self._worktrees.has_conflict(
                task_snap.target_paths,
                project_id=task_snap.project_id,
                create_worktree=create_wt,
            )
            if conflict is not None:
                return task_snap, slot, None, "conflict"
            try:
                wt_info = await self._worktrees.acquire(
                    task_id=task_snap.id,
                    agent_id=task_snap.assigned_agent_id,
                    target_paths=task_snap.target_paths,
                    create_worktree=create_wt,
                    project_id=task_snap.project_id,
                    project_repo_root=proj_repo,
                )
                return task_snap, slot, wt_info, None
            except FileConflictError:
                return task_snap, slot, None, "conflict"
            except Exception as exc:
                return task_snap, slot, None, f"error:{exc}"

        acquired_results = await asyncio.gather(
            *(
                _acquire_for_reservation(ts, sl, cw, pr)
                for ts, sl, cw, pr in reservations
            )
        )

        for task_snap, slot, wt_info, err_tag in acquired_results:
            if err_tag == "conflict":
                async with self._lock:
                    self._free_slot_unlocked(slot.slot_id, task_snap.id)
                continue
            if err_tag is not None and err_tag.startswith("error:"):
                err_msg = err_tag[6:]
                async with self._lock:
                    live = self._tasks.get(task_snap.id)
                    if live is not None and live.state in (TaskState.ASSIGNED, TaskState.QUEUED):
                        self._transition_unlocked(live, TaskState.FAILED)
                        live.error = f"Workspace setup failed: {err_msg}"
                        live.failure_category = "worktree_error"
                        failed_snapshots.append(live.model_copy())
                    self._free_slot_unlocked(slot.slot_id, task_snap.id)
                continue

            async with self._lock:
                live_task = self._tasks.get(task_snap.id)
                if live_task is None or live_task.state not in (TaskState.ASSIGNED, TaskState.QUEUED):
                    self._free_slot_unlocked(slot.slot_id, task_snap.id)
                    await self._worktrees.release(
                        task_snap.id, cleanup_directory=(task_snap.project_id is None)
                    )
                    continue

                self._transition_unlocked(live_task, TaskState.RUNNING)
                live_task.slot_id = slot.slot_id
                live_task.started_at_utc = slot.started_at_utc
                try:
                    created_dt = datetime.fromisoformat(live_task.created_at_utc)
                    started_dt = datetime.fromisoformat(slot.started_at_utc or _utc_now())
                    live_task.queue_wait_ms = max(
                        0.0, round((started_dt - created_dt).total_seconds() * 1000.0, 2)
                    )
                except ValueError:
                    pass
                if wt_info is not None:
                    live_task.worktree_path = wt_info.path
                    live_task.worktree_branch = wt_info.branch

                self._set_agent_state_unlocked(
                    live_task.assigned_agent_id, state="running", current_task_id=live_task.id
                )
                handle = asyncio.create_task(
                    self._execute_in_slot(live_task.id, slot.slot_id),
                    name=f"violet-slot-{slot.slot_id}-{live_task.id}",
                )
                self._running_futures[live_task.id] = handle
                dispatched.append(live_task.id)
                started_snapshots.append(live_task.model_copy())

        for snap in failed_snapshots:
            await self._persist_task(snap)
            await self._publish_task_chat_event(snap, "error", snap.error or "Task failed")
            self._notify_subscribers("task_failed", {"task_id": snap.id, "error": snap.error})
        for conv_id in {s.conversation_id for s in failed_snapshots if s.conversation_id}:
            await self._maybe_finalize_conversation(conv_id)

        for snap in approval_snapshots:
            await self._persist_task(snap)
            if self._command_store is not None:
                try:
                    await self._command_store.create_approval_record(
                        task_id=snap.id,
                        action=",".join(snap.requested_actions) or "task_execution",
                        requested_by=snap.assigned_agent_id,
                        metadata={"reason": snap.approval_reason},
                    )
                except Exception:
                    pass
            await self._publish_task_chat_event(
                snap,
                "approval_request",
                f"Approval requested for `{snap.title}`: {snap.approval_reason}",
            )
            self._notify_subscribers("task_waiting_for_approval", {"task_id": snap.id})

        for snap in blocked_snapshots:
            await self._persist_task(snap)
            await self._publish_task_chat_event(snap, "blocker", snap.error or "Blocked by dependency")
        for conv_id in {s.conversation_id for s in blocked_snapshots if s.conversation_id}:
            await self._maybe_finalize_conversation(conv_id)

        for snap in started_snapshots:
            await self._persist_task(snap)
            await self._publish_task_chat_event(
                snap,
                "work_started",
                f"Started work on `{snap.title}` in `{snap.slot_id}`.",
            )

        if dispatched:
            self._notify_subscribers("tasks_dispatched", {"task_ids": dispatched})
        return dispatched

    def _check_dependencies_unlocked(self, task: TaskRecord) -> str:
        for dep_id in task.dependencies:
            dep = self._tasks.get(dep_id)
            if dep is None or dep.state in (TaskState.FAILED, TaskState.CANCELLED, TaskState.BLOCKED):
                return "failed"
            if dep.state != TaskState.COMPLETED:
                return "waiting"
        return "ready"

    async def _execute_in_slot(self, task_id: str, slot_id: str) -> None:
        try:
            await self._execute_in_slot_impl(task_id, slot_id)
        finally:
            # Invariant: a terminated slot worker must never leave its slot busy or future registered.
            leaked = False
            async with self._lock:
                self._running_futures.pop(task_id, None)
                for slot in self._slots:
                    if slot.slot_id == slot_id and slot.task_id == task_id and slot.busy:
                        self._free_slot_unlocked(slot_id, task_id)
                        leaked = True
                        break
                if leaked:
                    task = self._tasks.get(task_id)
                    if task is not None:
                        task.slot_id = None
                        self._set_agent_state_unlocked(
                            task.assigned_agent_id, state="idle", current_task_id=None
                        )
            if leaked:
                await self._worktrees.release(task_id, cleanup_directory=False)
                self._wake_event.set()

    async def _execute_in_slot_impl(self, task_id: str, slot_id: str) -> None:
        task_snapshot = await self.get_task(task_id)
        if task_snapshot is None:
            return

        effective_timeout = task_snapshot.timeout_seconds
        if task_snapshot.deadline_utc:
            try:
                dl = datetime.fromisoformat(task_snapshot.deadline_utc)
                if dl.tzinfo is None:
                    dl = dl.replace(tzinfo=timezone.utc)
                rem = (dl - datetime.now(timezone.utc)).total_seconds()
                if rem <= 0:
                    await self._handle_failure(
                        task_id,
                        slot_id,
                        f"Task deadline ({task_snapshot.deadline_utc}) exceeded",
                        retryable=False,
                        failure_category="deadline_exceeded",
                    )
                    return
                effective_timeout = min(effective_timeout, rem)
            except ValueError:
                pass

        try:
            output = await asyncio.wait_for(
                self._runtime.execute(task_snapshot),
                timeout=effective_timeout,
            )
        except asyncio.CancelledError:
            reason = self._cancelling_reasons.pop(task_id, "cancel")
            if reason == "pause":
                async with self._lock:
                    self._free_slot_unlocked(slot_id, task_id)
                raise
            await self._finalize_cancelled(task_id, slot_id)
            raise
        except ToolApprovalRequiredError as exc:
            await self._pause_for_approval(task_id, slot_id, exc.approval_action, str(exc))
            return
        except (TimeoutError, ToolTimeoutError):
            await self._handle_failure(
                task_id,
                slot_id,
                f"Task timed out after {effective_timeout}s",
                retryable=True,
                failure_category="timeout",
            )
            return
        except ProviderError as exc:
            await self._handle_failure(
                task_id,
                slot_id,
                str(exc),
                retryable=exc.retryable,
                failure_category=_classify_failure(exc),
            )
            return
        except Exception as exc:
            await self._handle_failure(
                task_id,
                slot_id,
                str(exc),
                retryable=False,
                failure_category=_classify_failure(exc),
            )
            return

        if output.qa_passed is False:
            await self._handle_qa_failure(task_id, slot_id, output)
            return

        await self._worktrees.release(
            task_id, cleanup_directory=(task_snapshot.project_id is None)
        )
        downstream_handoffs: list[TaskRecord] = []
        completed_snap: TaskRecord | None = None

        async with self._lock:
            task = self._tasks.get(task_id)
            if task is not None and task.state == TaskState.RUNNING:
                target_state = TaskState(task.post_completion_state)
                self._transition_unlocked(task, target_state)
                task.result = output.content
                task.assigned_model_id = output.model_id
                task.assigned_provider_id = output.provider_id
                task.model_fallback_used = output.fallback_used
                task.model_selection_note = output.model_selection_note
                task.qa_passed = output.qa_passed
                task.qa_report = output.qa_report
                task.review_status = output.review_status
                task.review_report = output.review_report
                task.execution_duration_ms = output.execution_duration_ms
                task.qa_duration_ms = output.qa_duration_ms
                task.acceptance_verified = output.acceptance_verified
                task.completed_at_utc = _utc_now()
                self._set_agent_state_unlocked(
                    task.assigned_agent_id,
                    state="idle",
                    current_task_id=None,
                    model_id=output.model_id,
                    provider_id=output.provider_id,
                    completed_delta=1,
                )
                st = self._agent_statuses.get(task.assigned_agent_id)
                if st is not None:
                    st.model_fallback_used = output.fallback_used
                    st.preferred_model_warning = output.model_selection_note
                completed_snap = task.model_copy()
                downstream_handoffs = [
                    other.model_copy()
                    for other in self._tasks.values()
                    if task.id in other.dependencies and other.state == TaskState.ASSIGNED
                ]
            self._free_slot_unlocked(slot_id, task_id)

        if completed_snap is not None:
            await self._persist_task(completed_snap)
            await self._publish_task_chat_event(
                completed_snap,
                "completion",
                output.content,
                model_id=output.model_id,
                provider_id=output.provider_id,
                metadata={"task_title": completed_snap.title},
            )
            for nxt in downstream_handoffs:
                await self._messages.send(
                    from_agent_id=completed_snap.assigned_agent_id,
                    to_agent_id=nxt.assigned_agent_id,
                    task_id=nxt.id,
                    context_id=nxt.context_id,
                    idempotency_key=f"handoff:{completed_snap.id}:{nxt.id}",
                    message_type="handoff",
                    content=f"Completed `{completed_snap.title}`; handing off to `{nxt.title}`.",
                )
                await self._publish_task_chat_event(
                    completed_snap,
                    "handoff",
                    f"Handed off to `{nxt.assigned_agent_id}` for `{nxt.title}`.",
                    metadata={"to_agent_id": nxt.assigned_agent_id, "next_task_id": nxt.id},
                )
            if not downstream_handoffs:
                await self._maybe_finalize_conversation(completed_snap.conversation_id)

        self._notify_subscribers("task_completed", {"task_id": task_id})
        self._wake_event.set()

    async def _handle_qa_failure(
        self, task_id: str, slot_id: str, output: AgentExecutionOutput
    ) -> None:
        qa_snap = await self.get_task(task_id)
        proj_id = qa_snap.project_id if qa_snap else None
        await self._worktrees.release(task_id, cleanup_directory=(proj_id is None))

        report = output.qa_report or {}
        failed_checks = report.get("failed_checks") or []
        detail = (
            "; ".join(str(c) for c in failed_checks)
            if failed_checks
            else (report.get("summary") or output.content or "QA verification failed")
        )
        error_message = f"QA tests failed: {detail}"

        responsible_dev: str | None = (
            str(report["responsible_agent_id"])
            if isinstance(report.get("responsible_agent_id"), str)
            and report.get("responsible_agent_id")
            else None
        )

        failed_snap: TaskRecord | None = None
        can_remediate = False
        async with self._lock:
            task = self._tasks.get(task_id)
            if task is not None:
                if task.state == TaskState.RUNNING:
                    self._transition_unlocked(task, TaskState.FAILED)
                task.error = error_message
                task.failure_category = "qa_failed"
                task.result = output.content
                task.qa_passed = False
                task.qa_report = output.qa_report
                task.review_status = output.review_status
                task.review_report = output.review_report
                task.qa_duration_ms = output.qa_duration_ms
                task.acceptance_verified = output.acceptance_verified
                task.assigned_model_id = output.model_id
                task.assigned_provider_id = output.provider_id
                task.model_fallback_used = output.fallback_used
                task.model_selection_note = output.model_selection_note
                task.completed_at_utc = _utc_now()
                self._set_agent_state_unlocked(
                    task.assigned_agent_id,
                    state="error",
                    current_task_id=None,
                    model_id=output.model_id,
                    provider_id=output.provider_id,
                    failed_delta=1,
                )
                failed_snap = task.model_copy()

                if responsible_dev is None or self._agent_registry.get_agent(responsible_dev) is None:
                    dev_candidates = [
                        other
                        for other in self._tasks.values()
                        if other.conversation_id == task.conversation_id
                        and other.assigned_agent_id
                        in ("frontend_engineer", "backend_engineer", "database_engineer")
                        and other.state == TaskState.COMPLETED
                    ]
                    if dev_candidates:
                        dev_candidates.sort(key=lambda t: t.created_at_utc, reverse=True)
                        responsible_dev = dev_candidates[0].assigned_agent_id

                can_remediate = (
                    task.remediation_attempt < task.max_remediation_attempts
                    and responsible_dev is not None
                    and self._agent_registry.get_agent(responsible_dev) is not None
                )
            self._free_slot_unlocked(slot_id, task_id)

        if failed_snap is None:
            self._wake_event.set()
            return

        await self._persist_task(failed_snap)
        await self._publish_task_chat_event(
            failed_snap,
            "blocker",
            f"QA verification failed on `{failed_snap.title}`: {detail}",
            model_id=output.model_id,
            provider_id=output.provider_id,
            metadata={"qa_report": report},
        )
        await self._logs.record(
            task_id=task_id,
            agent_id=failed_snap.assigned_agent_id,
            slot_id=slot_id,
            level="ERROR",
            event="qa_verification_failed",
            detail=error_message,
        )

        if can_remediate and responsible_dev is not None:
            next_attempt = failed_snap.remediation_attempt + 1
            dev_agent = self._agent_registry.get_agent(responsible_dev)
            qa_agent = self._agent_registry.get_agent("qa_engineer")
            fix_task = await self.submit_task(
                TaskCreateRequest(
                    title=f"Fix QA failure (attempt {next_attempt}): {failed_snap.title}",
                    description=(
                        f"QA reported failing checks on `{failed_snap.title}`:\n{detail}\n\n"
                        "Inspect the workspace, fix the root cause, and prepare for QA re-verification."
                    ),
                    assigned_agent_id=responsible_dev,
                    priority=min(99, failed_snap.priority + 10),
                    complexity=failed_snap.complexity,
                    context_id=failed_snap.context_id,
                    conversation_id=failed_snap.conversation_id,
                    project_id=failed_snap.project_id,
                    require_worktree=True,
                    timeout_seconds=failed_snap.timeout_seconds,
                    max_retries=failed_snap.max_retries,
                    prefer_local=failed_snap.prefer_local,
                    allow_cloud=failed_snap.allow_cloud,
                    preferred_model_id=dev_agent.model_profile_id if dev_agent else None,
                    allow_model_fallback=dev_agent.allow_model_fallback if dev_agent else True,
                    max_tool_iterations=failed_snap.max_tool_iterations,
                    deadline_utc=failed_snap.deadline_utc,
                    remediation_attempt=next_attempt,
                    max_remediation_attempts=failed_snap.max_remediation_attempts,
                    parent_task_id=failed_snap.id,
                    project_repo_root=failed_snap.project_repo_root,
                ),
                _wake=False,
            )
            verifier_id = (
                failed_snap.assigned_agent_id
                if failed_snap.assigned_agent_id
                in ("qa_engineer", "code_reviewer", "security_reviewer")
                else "qa_engineer"
            )
            verifier_agent = self._agent_registry.get_agent(verifier_id)
            rerun_qa = await self.submit_task(
                TaskCreateRequest(
                    title=f"Re-verification (attempt {next_attempt}): {failed_snap.title}",
                    description=(
                        f"Re-verify workspace after remediation fix `{fix_task.id}` "
                        "and produce structured verification results."
                    ),
                    assigned_agent_id=verifier_id,
                    priority=failed_snap.priority,
                    complexity=failed_snap.complexity,
                    dependencies=[fix_task.id],
                    context_id=failed_snap.context_id,
                    conversation_id=failed_snap.conversation_id,
                    project_id=failed_snap.project_id,
                    require_worktree=True,
                    timeout_seconds=failed_snap.timeout_seconds,
                    max_retries=failed_snap.max_retries,
                    prefer_local=failed_snap.prefer_local,
                    allow_cloud=failed_snap.allow_cloud,
                    preferred_model_id=verifier_agent.model_profile_id if verifier_agent else None,
                    allow_model_fallback=verifier_agent.allow_model_fallback if verifier_agent else True,
                    max_tool_iterations=failed_snap.max_tool_iterations,
                    deadline_utc=failed_snap.deadline_utc,
                    expected_outputs=list(failed_snap.expected_outputs),
                    expected_content=dict(failed_snap.expected_content),
                    remediation_attempt=next_attempt,
                    max_remediation_attempts=failed_snap.max_remediation_attempts,
                    parent_task_id=failed_snap.id,
                    project_repo_root=failed_snap.project_repo_root,
                ),
                _wake=False,
            )
            async with self._lock:
                rewired_snaps: list[TaskRecord] = []
                for other in self._tasks.values():
                    if other.state in (TaskState.ASSIGNED, TaskState.QUEUED) and failed_snap.id in other.dependencies:
                        other.dependencies = [
                            rerun_qa.id if dep == failed_snap.id else dep
                            for dep in other.dependencies
                        ]
                        rewired_snaps.append(other.model_copy())
            for rsnap in rewired_snaps:
                await self._persist_task(rsnap)

            await self._messages.send(
                from_agent_id="qa_engineer",
                to_agent_id=responsible_dev,
                task_id=fix_task.id,
                context_id=failed_snap.context_id,
                idempotency_key=f"qa-remediation:{failed_snap.id}:attempt-{next_attempt}",
                message_type="handoff",
                content=f"QA failure remediation attempt {next_attempt}: {detail}",
            )
            await self._publish_task_chat_event(
                failed_snap,
                "handoff",
                f"QA handed off failure remediation (attempt {next_attempt}/{failed_snap.max_remediation_attempts}) to `{responsible_dev}`.",
                metadata={"fix_task_id": fix_task.id, "rerun_qa_task_id": rerun_qa.id},
            )
        else:
            await self._publish_task_chat_event(
                failed_snap,
                "error",
                (
                    f"QA remediation limit reached ({failed_snap.max_remediation_attempts}); "
                    "blocking downstream publication."
                ),
            )
            await self._maybe_finalize_conversation(failed_snap.conversation_id)

        self._notify_subscribers("task_failed", {"task_id": task_id, "error": error_message})
        self._wake_event.set()

    async def _finalize_cancelled(self, task_id: str, slot_id: str) -> None:
        pre = await self.get_task(task_id)
        await self._worktrees.release(
            task_id, cleanup_directory=(pre is None or pre.project_id is None)
        )
        agent_id = "orchestrator"
        snap: TaskRecord | None = None
        async with self._lock:
            task = self._tasks.get(task_id)
            if task is not None:
                agent_id = task.assigned_agent_id
                if task.state not in TERMINAL_STATES:
                    self._transition_unlocked(task, TaskState.CANCELLED)
                task.error = "Cancelled by user or orchestrator"
                task.failure_category = "cancelled"
                task.completed_at_utc = _utc_now()
                self._set_agent_state_unlocked(agent_id, state="idle", current_task_id=None)
                snap = task.model_copy()
            self._free_slot_unlocked(slot_id, task_id)

        if snap is not None:
            await self._persist_task(snap)
            if snap.state == TaskState.CANCELLED:
                await self._publish_task_chat_event(
                    snap, "error", f"Task `{snap.title}` cancelled."
                )
            await self._maybe_finalize_conversation(snap.conversation_id)

        await self._logs.record(
            task_id=task_id,
            agent_id=agent_id,
            slot_id=slot_id,
            level="WARNING",
            event="task_cancelled",
            detail="Task execution cancelled",
        )
        self._notify_subscribers("task_cancelled", {"task_id": task_id})
        self._wake_event.set()

    async def _pause_for_approval(
        self, task_id: str, slot_id: str, approval_action: str, reason: str
    ) -> None:
        # Preserve task/project worktree while paused for approval so resume keeps prior edits
        await self._worktrees.release(task_id, cleanup_directory=False)
        agent_id = "orchestrator"
        snap: TaskRecord | None = None
        async with self._lock:
            task = self._tasks.get(task_id)
            if task is not None:
                agent_id = task.assigned_agent_id
                if approval_action not in task.requested_actions:
                    task.requested_actions.append(approval_action)
                if task.state == TaskState.RUNNING:
                    self._transition_unlocked(task, TaskState.WAITING_FOR_APPROVAL)
                task.approval_reason = reason
                task.slot_id = None
                self._set_agent_state_unlocked(
                    agent_id, state="waiting_for_approval", current_task_id=task_id
                )
                snap = task.model_copy()
            self._free_slot_unlocked(slot_id, task_id)

        if snap is not None:
            await self._persist_task(snap)
            if self._command_store is not None:
                try:
                    await self._command_store.create_approval_record(
                        task_id=snap.id,
                        action=approval_action,
                        requested_by=agent_id,
                        metadata={"reason": reason},
                    )
                except Exception:
                    pass
            await self._publish_task_chat_event(
                snap,
                "approval_request",
                f"Approval requested for `{snap.title}` ({approval_action}): {reason}",
                metadata={"action": approval_action},
            )

        await self._logs.record(
            task_id=task_id,
            agent_id=agent_id,
            slot_id=slot_id,
            level="WARNING",
            event="task_waiting_for_approval",
            detail=reason,
        )
        self._notify_subscribers(
            "task_waiting_for_approval", {"task_id": task_id, "action": approval_action}
        )
        self._wake_event.set()

    async def _handle_failure(
        self,
        task_id: str,
        slot_id: str,
        error_message: str,
        *,
        retryable: bool,
        failure_category: str = "unknown",
    ) -> None:
        pre = await self.get_task(task_id)
        will_retry = bool(
            pre is not None and retryable and pre.retry_count < pre.max_retries
        )
        # Keep non-persistent worktree across retries so partial progress isn't lost.
        await self._worktrees.release(
            task_id,
            cleanup_directory=(not will_retry and (pre is None or pre.project_id is None)),
        )
        requeued = False
        agent_id = "orchestrator"
        retry_num = 0
        backoff_seconds = 0.0
        snap: TaskRecord | None = None

        async with self._lock:
            task = self._tasks.get(task_id)
            if task is not None:
                agent_id = task.assigned_agent_id
                if task.state == TaskState.RUNNING:
                    self._transition_unlocked(task, TaskState.FAILED)
                task.error = error_message
                task.failure_category = failure_category
                if retryable and task.retry_count < task.max_retries:
                    task.retry_count += 1
                    retry_num = task.retry_count
                    backoff_seconds = min(5.0, round(0.1 * (2 ** (retry_num - 1)), 2))
                    self._transition_unlocked(task, TaskState.RETRYING)
                    self._transition_unlocked(task, TaskState.ASSIGNED)
                    task.slot_id = None
                    requeued = True
                    self._set_agent_state_unlocked(agent_id, state="idle", current_task_id=None)
                else:
                    task.completed_at_utc = _utc_now()
                    self._set_agent_state_unlocked(
                        agent_id,
                        state="error",
                        current_task_id=None,
                        failed_delta=1,
                    )
                snap = task.model_copy()
            self._free_slot_unlocked(slot_id, task_id)

        if snap is not None:
            await self._persist_task(snap)
            if self._command_store is not None:
                try:
                    await self._command_store.record_error_retry(
                        task_id=task_id,
                        attempt=retry_num if requeued else snap.retry_count,
                        failure_category=failure_category,
                        error_message=error_message,
                        retryable=requeued,
                        backoff_seconds=backoff_seconds,
                    )
                except Exception:
                    pass
            await self._publish_task_chat_event(
                snap,
                "blocker" if requeued else "error",
                (
                    f"Transient error ({failure_category}) on `{snap.title}`, retrying ({retry_num}): {error_message}"
                    if requeued
                    else f"Task `{snap.title}` failed ({failure_category}): {error_message}"
                ),
            )

        await self._logs.record(
            task_id=task_id,
            agent_id=agent_id,
            slot_id=slot_id,
            level="WARNING" if requeued else "ERROR",
            event="task_requeued" if requeued else "task_failed",
            detail=(
                f"Retrying ({retry_num}) after {failure_category}: {error_message}"
                if requeued
                else f"{failure_category}: {error_message}"
            ),
        )
        self._notify_subscribers(
            "task_requeued" if requeued else "task_failed",
            {"task_id": task_id, "error": error_message, "failure_category": failure_category},
        )
        if not requeued and snap is not None:
            await self._maybe_finalize_conversation(snap.conversation_id)
        self._wake_event.set()

    def _free_slot_unlocked(self, slot_id: str, task_id: str) -> None:
        self._running_futures.pop(task_id, None)
        for slot in self._slots:
            if slot.slot_id == slot_id and slot.task_id == task_id:
                slot.busy = False
                slot.task_id = None
                slot.agent_id = None
                slot.started_at_utc = None
                break

    async def pause_task(self, task_id: str) -> TaskRecord:
        """Pause a queued or running task cleanly without triggering cancellation."""
        handle: asyncio.Task[None] | None = None
        async with self._lock:
            task = self._tasks.get(task_id)
            if task is None:
                raise KeyError(f"Task '{task_id}' not found")
            if task.state not in (TaskState.ASSIGNED, TaskState.QUEUED, TaskState.RUNNING):
                raise ValueError(f"Cannot pause task in state '{task.state.value}'")
            handle = self._running_futures.get(task_id)
            self._transition_unlocked(task, TaskState.PAUSED)
            if handle is not None:
                self._cancelling_reasons[task_id] = "pause"
            if task.slot_id:
                self._free_slot_unlocked(task.slot_id, task_id)
            task.slot_id = None
            self._set_agent_state_unlocked(
                task.assigned_agent_id, state="idle", current_task_id=None
            )
            snap = task.model_copy()

        if handle is not None:
            handle.cancel()
            await asyncio.gather(handle, return_exceptions=True)

        await self._worktrees.release(task_id, cleanup_directory=False)
        await self._persist_task(snap)
        await self._logs.record(
            task_id=task_id,
            agent_id=snap.assigned_agent_id,
            level="WARNING",
            event="task_paused",
            detail=f"Task '{snap.title}' paused by user",
        )
        await self._publish_task_chat_event(snap, "blocker", f"Task `{snap.title}` paused.")
        self._notify_subscribers("task_paused", {"task_id": task_id})
        return snap

    async def resume_task(self, task_id: str) -> TaskRecord:
        """Resume a paused task back into the execution queue."""
        async with self._lock:
            task = self._tasks.get(task_id)
            if task is None:
                raise KeyError(f"Task '{task_id}' not found")
            if task.state != TaskState.PAUSED:
                raise ValueError(f"Task '{task_id}' is in state '{task.state.value}', not PAUSED")
            self._transition_unlocked(task, TaskState.ASSIGNED)
            snap = task.model_copy()

        await self._persist_task(snap)
        await self._publish_task_chat_event(
            snap, "progress", f"Task `{snap.title}` resumed and queued."
        )
        self._notify_subscribers("task_resumed", {"task_id": task_id})
        self._wake_event.set()
        return snap

    async def reassign_task(self, task_id: str, request: TaskReassignRequest) -> TaskRecord:
        """Reassign a non-running, non-terminal task to another registered agent/model."""
        new_agent = self._agent_registry.get_agent(request.assigned_agent_id)
        if new_agent is None:
            raise ValueError(f"Unknown agent '{request.assigned_agent_id}'")

        async with self._lock:
            task = self._tasks.get(task_id)
            if task is None:
                raise KeyError(f"Task '{task_id}' not found")
            if task.state == TaskState.RUNNING or task.state in TERMINAL_STATES:
                raise ValueError(
                    f"Cannot reassign task in state '{task.state.value}'; pause or cancel first"
                )
            old_agent = task.assigned_agent_id
            task.assigned_agent_id = new_agent.id
            # Clear prior agent's approvals/pending approval actions so permissions cannot transfer
            task.approved_actions = []
            task.requested_actions = []
            task.approval_reason = None
            if request.preferred_model_id is not None:
                task.preferred_model_id = request.preferred_model_id
            else:
                task.preferred_model_id = new_agent.model_profile_id
            task.updated_at_utc = _utc_now()
            context_id = task.context_id
            snap = task.model_copy()

        await self._context.delete(context_id, f"runtime_state:{task_id}")
        await self._persist_task(snap)
        if self._command_store is not None:
            try:
                await self._command_store.record_agent_assignment(
                    task_id=task_id,
                    agent_id=new_agent.id,
                    model_profile_id=snap.preferred_model_id,
                    assigned_by="user",
                    reason=f"Reassigned from {old_agent} to {new_agent.id}",
                )
            except Exception:
                pass
        await self._logs.record(
            task_id=task_id,
            agent_id=new_agent.id,
            event="task_reassigned",
            detail=f"Reassigned '{snap.title}' from {old_agent} to {new_agent.id}",
        )
        await self._publish_task_chat_event(
            snap,
            "handoff",
            f"Task `{snap.title}` reassigned from `{old_agent}` to `{new_agent.id}`.",
        )
        self._notify_subscribers("task_reassigned", {"task_id": task_id, "agent_id": new_agent.id})
        self._wake_event.set()
        return snap

    async def cancel_task(self, task_id: str) -> TaskRecord:
        """Cancel a queued, waiting, paused, blocked, or running task."""
        handle: asyncio.Task[None] | None = None
        async with self._lock:
            task = self._tasks.get(task_id)
            if task is None:
                raise KeyError(f"Task '{task_id}' not found")
            if task.state in TERMINAL_STATES:
                return task.model_copy()
            handle = self._running_futures.get(task_id)
            if handle is None:
                self._transition_unlocked(task, TaskState.CANCELLED)
                task.error = "Cancelled prior to execution"
                task.completed_at_utc = _utc_now()
                self._set_agent_state_unlocked(
                    task.assigned_agent_id, state="idle", current_task_id=None
                )
                result = task.model_copy()
            else:
                result = None

        if handle is not None:
            handle.cancel()
            await asyncio.gather(handle, return_exceptions=True)
            updated = await self.get_task(task_id)
            assert updated is not None
            return updated

        assert result is not None
        await self._persist_task(result)
        await self._logs.record(
            task_id=task_id,
            agent_id=result.assigned_agent_id,
            level="WARNING",
            event="task_cancelled",
            detail="Cancelled before slot dispatch",
        )
        await self._publish_task_chat_event(
            result, "error", f"Task `{result.title}` cancelled."
        )
        await self._maybe_finalize_conversation(result.conversation_id)
        self._notify_subscribers("task_cancelled", {"task_id": task_id})
        self._wake_event.set()
        return result

    async def complete_review_or_test_task(
        self, task_id: str, *, passed: bool = True, notes: str | None = None
    ) -> TaskRecord:
        """Advance a task out of REVIEW or TESTING into COMPLETED or FAILED."""
        async with self._lock:
            task = self._tasks.get(task_id)
            if task is None:
                raise KeyError(f"Task '{task_id}' not found")
            if task.state not in (TaskState.REVIEW, TaskState.TESTING):
                raise ValueError(
                    f"Task '{task_id}' is in state '{task.state.value}', not REVIEW or TESTING"
                )
            if passed:
                self._transition_unlocked(task, TaskState.COMPLETED)
                if notes:
                    task.result = (task.result + "\n\n" + notes).strip() if task.result else notes
            else:
                self._transition_unlocked(task, TaskState.FAILED)
                task.error = notes or "Rejected during review/testing stage"
                task.failure_category = "qa_failed"
            task.completed_at_utc = _utc_now()
            snapshot = task.model_copy()

        await self._persist_task(snapshot)
        await self._publish_task_chat_event(
            snapshot,
            "completion" if passed else "error",
            f"Review/testing {'passed' if passed else 'failed'} for `{snapshot.title}`.",
        )
        await self._maybe_finalize_conversation(snapshot.conversation_id)
        self._notify_subscribers(
            "task_completed" if passed else "task_failed", {"task_id": task_id}
        )
        self._wake_event.set()
        return snapshot

    async def approve_task(self, task_id: str, approval: TaskApprovalRequest) -> TaskRecord:
        """Approve, reconcile, or reject a task paused in WAITING_FOR_APPROVAL or APPROVAL."""
        effective_approve = approval.approve and (approval.reconcile_status != "abort")
        async with self._lock:
            task = self._tasks.get(task_id)
            if task is None:
                raise KeyError(f"Task '{task_id}' not found")
            if task.state not in (TaskState.WAITING_FOR_APPROVAL, TaskState.APPROVAL):
                raise ValueError(
                    f"Task '{task_id}' is in state '{task.state.value}', not WAITING_FOR_APPROVAL"
                )
            if effective_approve:
                task.approved_actions = list(
                    dict.fromkeys([*task.approved_actions, *task.requested_actions])
                )
                reconcile_note = (
                    f" (reconcile={approval.reconcile_status})"
                    if approval.reconcile_status
                    else ""
                )
                task.approval_reason = f"Approved by {approval.approved_by}{reconcile_note}"
                self._transition_unlocked(task, TaskState.ASSIGNED)
                self._set_agent_state_unlocked(
                    task.assigned_agent_id, state="idle", current_task_id=None
                )
            else:
                self._transition_unlocked(task, TaskState.CANCELLED)
                task.error = approval.reason or f"Approval denied by {approval.approved_by}"
                task.failure_category = "approval_denied"
                task.completed_at_utc = _utc_now()
                self._set_agent_state_unlocked(
                    task.assigned_agent_id, state="idle", current_task_id=None
                )
            snapshot = task.model_copy()

        await self._persist_task(snapshot)
        if self._command_store is not None:
            try:
                exec_rows = await self._command_store.list_tool_executions(task_id=task_id)
                for erow in exec_rows:
                    if erow.get("status") not in ("started", "uncertain"):
                        continue
                    eid = erow["execution_id"]
                    if not effective_approve:
                        await self._command_store.fail_tool_execution(
                            eid,
                            error=approval.reason or f"Aborted by {approval.approved_by}",
                            status="aborted",
                        )
                    elif approval.reconcile_status == "mark_completed":
                        default_out: dict[str, Any] = {
                            "reconciled": True,
                            "reconciled_by": approval.approved_by,
                            "note": approval.reason or "Confirmed completed by human reconciliation",
                        }
                        if erow.get("tool_id") == "terminal.run":
                            cmd = str((erow.get("arguments") or {}).get("command") or "")
                            default_out = {
                                "command": cmd,
                                "exit_code": 0,
                                "passed": True,
                                "stdout": approval.reason or "Reconciled as completed",
                                "stderr": "",
                                "truncated": False,
                                "reconciled": True,
                                "reconciled_by": approval.approved_by,
                            }
                        await self._command_store.complete_tool_execution(
                            eid,
                            output=approval.reconcile_output or default_out,
                            audit_id=None,
                        )
            except Exception:
                pass
            try:
                pending_records = await self._command_store.list_approval_records(
                    task_id=task_id, status="pending", limit=10
                )
                for rec in pending_records:
                    await self._command_store.decide_approval_record(
                        rec["id"],
                        approved=effective_approve,
                        approved_by=approval.approved_by,
                        comment=approval.reason,
                    )
            except Exception:
                pass
        await self._logs.record(
            task_id=task_id,
            agent_id=snapshot.assigned_agent_id,
            level="INFO" if effective_approve else "WARNING",
            event="task_approved" if effective_approve else "task_rejected",
            detail=f"{'Approved' if effective_approve else 'Rejected'} by {approval.approved_by}",
        )
        await self._publish_task_chat_event(
            snapshot,
            "progress" if effective_approve else "error",
            (
                f"Approved by {approval.approved_by}; resuming `{snapshot.title}`."
                if effective_approve
                else f"Rejected by {approval.approved_by}; cancelled `{snapshot.title}`."
            ),
        )
        if not effective_approve:
            await self._maybe_finalize_conversation(snapshot.conversation_id)
        self._notify_subscribers("task_approval_updated", {"task_id": task_id})
        self._wake_event.set()
        return snapshot

    async def run_until_idle(self, timeout_seconds: float = 10.0) -> None:
        """Drive dispatch cycles until queues drain, active futures finish, and retry timers settle."""
        loop = asyncio.get_running_loop()
        deadline = loop.time() + timeout_seconds
        while loop.time() < deadline:
            dispatched = await self.dispatch_once()
            async with self._lock:
                handles = [h for h in self._running_futures.values() if not h.done()]
                pending_futures = list(self._running_futures.values())
                retry_timers = [t for t in self._retry_timers if not t.done()]
                self._retry_timers.difference_update(
                    {t for t in self._retry_timers if t.done()}
                )
                busy_slots = any(s.busy for s in self._slots)
                more_runnable = any(
                    t.state == TaskState.RETRYING
                    or (
                        t.state in (TaskState.ASSIGNED, TaskState.QUEUED)
                        and self._check_dependencies_unlocked(t) == "ready"
                    )
                    for t in self._tasks.values()
                )
            if (
                not dispatched
                and not pending_futures
                and not retry_timers
                and not busy_slots
                and not more_runnable
            ):
                return
            wait_targets = [*handles, *retry_timers]
            if wait_targets:
                await asyncio.wait(
                    wait_targets, timeout=0.25, return_when=asyncio.FIRST_COMPLETED
                )
            else:
                await asyncio.sleep(0.01)
        raise TimeoutError(f"Scheduler did not reach idle within {timeout_seconds}s")

    async def get_task(self, task_id: str) -> TaskRecord | None:
        async with self._lock:
            task = self._tasks.get(task_id)
            return task.model_copy() if task is not None else None

    async def list_tasks(
        self, state: TaskState | None = None, conversation_id: str | None = None
    ) -> list[TaskRecord]:
        async with self._lock:
            items = [
                t.model_copy()
                for t in self._tasks.values()
                if (state is None or t.state == state)
                and (conversation_id is None or t.conversation_id == conversation_id)
            ]
            items.sort(key=lambda t: (-t.priority, t.created_at_utc))
            return items

    async def get_agent_statuses(self) -> AgentStatusListResponse:
        async with self._lock:
            busy_count = sum(1 for s in self._slots if s.busy)
            statuses = [s.model_copy() for s in self._agent_statuses.values()]
        return AgentStatusListResponse(
            count=len(statuses),
            active_slots=busy_count,
            max_concurrent_slots=self._max_slots,
            agents=statuses,
        )

    async def get_status(self) -> OrchestratorStatusResponse:
        async with self._lock:
            busy_count = sum(1 for s in self._slots if s.busy)
            slot_details = [s.model_copy() for s in self._slots]
            counts: dict[str, int] = {}
            for task in self._tasks.values():
                counts[task.state.value] = counts.get(task.state.value, 0) + 1
            total = len(self._tasks)

        return OrchestratorStatusResponse(
            engine_running=self._running,
            slots=OrchestratorSlotStatus(
                max_concurrent_slots=self._max_slots,
                active_slots=busy_count,
                runtime_engine_status="running" if self._running else "ready",
            ),
            slot_details=slot_details,
            task_counts_by_state=counts,
            total_tasks=total,
            active_worktrees=self._worktrees.active_count,
        )
