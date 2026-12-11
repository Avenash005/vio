"""Pydantic schemas for multi-agent tasks, slots, messaging, context, logs, and worktrees."""

from __future__ import annotations

from typing import Any, Literal

from pydantic import BaseModel, Field

from app.models.schemas import TaskComplexity
from app.orchestrator.state import OrchestratorSlotStatus, TaskState


class TaskToolCall(BaseModel):
    """Structured tool invocation attached to a multi-agent task."""

    tool_id: str = Field(min_length=1)
    arguments: dict[str, Any] = Field(default_factory=dict)


class TaskCreateRequest(BaseModel):
    """Request payload to create and schedule an agent task."""

    title: str = Field(min_length=1, max_length=200)
    description: str = Field(min_length=1)
    assigned_agent_id: str = Field(min_length=1)
    priority: int = Field(default=50, ge=1, le=100)
    complexity: TaskComplexity = TaskComplexity.MEDIUM
    required_capabilities: list[str] = Field(default_factory=list)
    requested_actions: list[str] = Field(default_factory=list)
    target_paths: list[str] = Field(default_factory=list)
    dependencies: list[str] = Field(default_factory=list)
    tool_calls: list[TaskToolCall] = Field(default_factory=list)
    context_id: str = Field(default="default", min_length=1)
    conversation_id: str | None = None
    project_id: str | None = None
    require_worktree: bool = False
    timeout_seconds: float | None = Field(default=None, gt=0.1, le=3600.0)
    max_retries: int | None = Field(default=None, ge=0, le=10)
    prefer_local: bool | None = None
    allow_cloud: bool = True
    preferred_model_id: str | None = None
    allow_model_fallback: bool | None = None
    max_tool_iterations: int | None = Field(default=None, ge=1, le=50)
    remediation_attempt: int = Field(default=0, ge=0, le=20)
    max_remediation_attempts: int | None = Field(default=None, ge=0, le=10)
    parent_task_id: str | None = None
    project_repo_root: str | None = None
    post_completion_state: Literal["COMPLETED", "REVIEW", "TESTING"] = "COMPLETED"
    idempotency_key: str | None = None
    deadline_utc: str | None = None
    expected_outputs: list[str] = Field(default_factory=list)
    expected_content: dict[str, str] = Field(default_factory=dict)
    allow_duplicate: bool = False


class TaskApprovalRequest(BaseModel):
    """Explicit approval payload for a task in WAITING_FOR_APPROVAL state."""

    approved_by: str = Field(default="user", min_length=1)
    approve: bool = True
    reason: str | None = None
    reconcile_status: Literal["retry", "mark_completed", "abort"] | None = None
    reconcile_output: dict[str, Any] | None = None


class TaskReassignRequest(BaseModel):
    """Payload to reassign a queued or paused task to another agent/model."""

    assigned_agent_id: str = Field(min_length=1)
    preferred_model_id: str | None = None


class AgentModelAssignmentRequest(BaseModel):
    """Payload to assign a specific model profile to an agent at runtime."""

    model_profile_id: str | None = None
    allow_model_fallback: bool = True


class TaskRecord(BaseModel):
    """Full lifecycle record for a task managed by the orchestrator."""

    id: str
    title: str
    description: str
    assigned_agent_id: str
    priority: int
    complexity: TaskComplexity
    required_capabilities: list[str] = Field(default_factory=list)
    requested_actions: list[str] = Field(default_factory=list)
    approved_actions: list[str] = Field(default_factory=list)
    target_paths: list[str] = Field(default_factory=list)
    dependencies: list[str] = Field(default_factory=list)
    tool_calls: list[TaskToolCall] = Field(default_factory=list)
    context_id: str = "default"
    conversation_id: str | None = None
    project_id: str | None = None
    require_worktree: bool = False
    timeout_seconds: float
    max_retries: int
    retry_count: int = 0
    prefer_local: bool | None = None
    allow_cloud: bool = True
    preferred_model_id: str | None = None
    allow_model_fallback: bool | None = None
    model_fallback_used: bool = False
    model_selection_note: str | None = None
    max_tool_iterations: int = 12
    remediation_attempt: int = 0
    max_remediation_attempts: int = 2
    parent_task_id: str | None = None
    project_repo_root: str | None = None
    qa_passed: bool | None = None
    qa_report: dict[str, Any] | None = None
    review_status: Literal["PASS", "PASS_WITH_WARNINGS", "NEEDS_CHANGES", "BLOCKED"] | None = None
    review_report: dict[str, Any] | None = None
    post_completion_state: Literal["COMPLETED", "REVIEW", "TESTING"] = "COMPLETED"
    idempotency_key: str | None = None
    task_fingerprint: str | None = None
    deadline_utc: str | None = None
    expected_outputs: list[str] = Field(default_factory=list)
    expected_content: dict[str, str] = Field(default_factory=dict)
    failure_category: str | None = None
    queue_wait_ms: float | None = None
    execution_duration_ms: float | None = None
    qa_duration_ms: float | None = None
    acceptance_verified: bool | None = None

    state: TaskState = TaskState.ASSIGNED
    assigned_model_id: str | None = None
    assigned_provider_id: str | None = None
    slot_id: str | None = None
    worktree_path: str | None = None
    worktree_branch: str | None = None
    result: str | None = None
    error: str | None = None
    approval_reason: str | None = None
    created_at_utc: str
    updated_at_utc: str
    started_at_utc: str | None = None
    completed_at_utc: str | None = None


class TaskListResponse(BaseModel):
    """API response for listing tasks."""

    count: int = Field(ge=0)
    tasks: list[TaskRecord]


class SlotSnapshot(BaseModel):
    """Live state of a single concurrent execution slot."""

    slot_id: str
    busy: bool
    task_id: str | None = None
    agent_id: str | None = None
    started_at_utc: str | None = None


class AgentRuntimeStatus(BaseModel):
    """Live runtime status of a registered specialized agent."""

    agent_id: str
    name: str
    role: str
    state: Literal["idle", "running", "waiting_for_approval", "error"] = "idle"
    current_task_id: str | None = None
    assigned_model_id: str | None = None
    assigned_provider_id: str | None = None
    allow_model_fallback: bool = True
    model_fallback_used: bool = False
    preferred_model_warning: str | None = None
    tasks_completed: int = Field(default=0, ge=0)
    tasks_failed: int = Field(default=0, ge=0)
    last_activity_utc: str | None = None


class AgentStatusListResponse(BaseModel):
    """API response for real-time status of all registered agents."""

    count: int = Field(ge=0)
    active_slots: int = Field(ge=0)
    max_concurrent_slots: int = Field(ge=1)
    agents: list[AgentRuntimeStatus]


class OrchestratorStatusResponse(BaseModel):
    """Overall status of the multi-agent scheduler and slot pool."""

    engine_running: bool
    slots: OrchestratorSlotStatus
    slot_details: list[SlotSnapshot]
    task_counts_by_state: dict[str, int]
    total_tasks: int = Field(ge=0)
    active_worktrees: int = Field(ge=0)


class AgentMessageCreateRequest(BaseModel):
    """Payload to send a message between agents or from the orchestrator."""

    from_agent_id: str = Field(min_length=1)
    to_agent_id: str = Field(min_length=1)
    task_id: str | None = None
    context_id: str | None = None
    idempotency_key: str | None = None
    message_type: Literal["handoff", "question", "review", "status", "alert"] = "status"
    content: str = Field(min_length=1)
    metadata: dict[str, Any] = Field(default_factory=dict)


class AgentMessageAckRequest(BaseModel):
    """Payload to acknowledge receipt/processing of a direct or broadcast message."""

    agent_id: str | None = Field(default=None, min_length=1)


class AgentMessage(BaseModel):
    """Stored inter-agent message with delivery, read, and acknowledgement state."""

    id: str
    from_agent_id: str
    to_agent_id: str
    task_id: str | None = None
    context_id: str | None = None
    idempotency_key: str | None = None
    message_type: Literal["handoff", "question", "review", "status", "alert"]
    content: str
    metadata: dict[str, Any] = Field(default_factory=dict)
    delivery_status: Literal["pending", "delivered", "read", "acknowledged"] = "delivered"
    read: bool = False
    read_by: list[str] = Field(default_factory=list)
    acked_by: list[str] = Field(default_factory=list)
    acknowledged: bool = False
    created_at_utc: str
    acked_at_utc: str | None = None


class AgentMessageListResponse(BaseModel):
    """API response for agent-to-agent messages."""

    count: int = Field(ge=0)
    messages: list[AgentMessage]


class ContextUpdateRequest(BaseModel):
    """Update shared task context key-value pairs."""

    key: str = Field(min_length=1)
    value: Any
    author_agent_id: str = Field(default="orchestrator", min_length=1)


class ContextEntry(BaseModel):
    """Single shared context entry."""

    key: str
    value: Any
    author_agent_id: str
    updated_at_utc: str


class SharedContextSnapshot(BaseModel):
    """Snapshot of a shared context namespace."""

    context_id: str
    entries: dict[str, ContextEntry] = Field(default_factory=dict)
    artifacts: list[dict[str, Any]] = Field(default_factory=list)


class ExecutionLogEntry(BaseModel):
    """Structured execution log event for an agent task."""

    id: str
    timestamp_utc: str
    task_id: str
    agent_id: str
    slot_id: str | None = None
    level: Literal["DEBUG", "INFO", "WARNING", "ERROR"] = "INFO"
    event: str
    detail: str


class ExecutionLogListResponse(BaseModel):
    """API response for execution logs."""

    count: int = Field(ge=0)
    logs: list[ExecutionLogEntry]


class WorktreeInfo(BaseModel):
    """Metadata describing an isolated task worktree or persistent project workspace."""

    task_id: str
    agent_id: str
    project_id: str | None = None
    persistent: bool = False
    path: str
    branch: str | None = None
    mode: Literal["git_worktree", "isolated_dir"]
    locked_paths: list[str] = Field(default_factory=list)
    created_at_utc: str


class WorktreeListResponse(BaseModel):
    """API response listing active task worktrees and path locks."""

    count: int = Field(ge=0)
    worktrees: list[WorktreeInfo]


class ProjectWorkspaceCleanupResponse(BaseModel):
    """Result of explicitly cleaning up a persistent project workspace."""

    project_id: str
    cleaned: bool
