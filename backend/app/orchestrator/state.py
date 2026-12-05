"""Foundational orchestrator state machine, transitions, and execution slot contracts."""

from __future__ import annotations

from enum import StrEnum

from pydantic import BaseModel, Field


class TaskState(StrEnum):
    """Explicit task lifecycle states defined by Violet Orchestrator architecture."""

    PENDING = "PENDING"
    PLANNED = "PLANNED"
    ASSIGNED = "ASSIGNED"
    RUNNING = "RUNNING"
    REVIEW = "REVIEW"
    TESTING = "TESTING"
    COMPLETED = "COMPLETED"
    FAILED = "FAILED"
    CANCELLED = "CANCELLED"
    BLOCKED = "BLOCKED"
    PAUSED = "PAUSED"
    WAITING_FOR_APPROVAL = "WAITING_FOR_APPROVAL"


TERMINAL_STATES: frozenset[TaskState] = frozenset({TaskState.COMPLETED, TaskState.CANCELLED})

ALLOWED_TRANSITIONS: dict[TaskState, frozenset[TaskState]] = {
    TaskState.PENDING: frozenset(
        {TaskState.PLANNED, TaskState.ASSIGNED, TaskState.BLOCKED, TaskState.CANCELLED}
    ),
    TaskState.PLANNED: frozenset({TaskState.ASSIGNED, TaskState.BLOCKED, TaskState.CANCELLED}),
    TaskState.ASSIGNED: frozenset(
        {
            TaskState.RUNNING,
            TaskState.PAUSED,
            TaskState.WAITING_FOR_APPROVAL,
            TaskState.BLOCKED,
            TaskState.CANCELLED,
            TaskState.FAILED,
        }
    ),
    TaskState.RUNNING: frozenset(
        {
            TaskState.REVIEW,
            TaskState.TESTING,
            TaskState.COMPLETED,
            TaskState.FAILED,
            TaskState.CANCELLED,
            TaskState.BLOCKED,
            TaskState.PAUSED,
            TaskState.WAITING_FOR_APPROVAL,
        }
    ),
    TaskState.PAUSED: frozenset({TaskState.ASSIGNED, TaskState.CANCELLED}),
    TaskState.REVIEW: frozenset(
        {
            TaskState.TESTING,
            TaskState.COMPLETED,
            TaskState.RUNNING,
            TaskState.FAILED,
            TaskState.CANCELLED,
            TaskState.WAITING_FOR_APPROVAL,
        }
    ),
    TaskState.TESTING: frozenset(
        {TaskState.COMPLETED, TaskState.RUNNING, TaskState.FAILED, TaskState.CANCELLED}
    ),
    TaskState.BLOCKED: frozenset(
        {TaskState.PENDING, TaskState.PLANNED, TaskState.ASSIGNED, TaskState.CANCELLED}
    ),
    TaskState.WAITING_FOR_APPROVAL: frozenset(
        {TaskState.ASSIGNED, TaskState.RUNNING, TaskState.CANCELLED, TaskState.FAILED}
    ),
    TaskState.FAILED: frozenset({TaskState.PENDING, TaskState.ASSIGNED, TaskState.CANCELLED}),
    TaskState.COMPLETED: frozenset(),
    TaskState.CANCELLED: frozenset(),
}


class InvalidStateTransitionError(ValueError):
    """Raised when an invalid task lifecycle state transition is requested."""


def validate_transition(current: TaskState, target: TaskState) -> None:
    """Validate a TaskState transition against ALLOWED_TRANSITIONS."""
    if current == target:
        return
    allowed = ALLOWED_TRANSITIONS.get(current, frozenset())
    if target not in allowed:
        raise InvalidStateTransitionError(
            f"Invalid task state transition: {current.value} -> {target.value}"
        )


class OrchestratorSlotStatus(BaseModel):
    """Snapshot of configured concurrent execution slots."""

    max_concurrent_slots: int = Field(ge=1)
    active_slots: int = Field(default=0, ge=0)
    runtime_engine_status: str = "ready"
