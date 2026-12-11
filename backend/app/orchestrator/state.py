"""Foundational orchestrator state machine, transitions, and execution slot contracts."""

from __future__ import annotations

from enum import StrEnum

from pydantic import BaseModel, Field


class TaskState(StrEnum):
    """Explicit task lifecycle states defined by Violet Orchestrator architecture."""

    RECEIVED = "RECEIVED"
    PENDING = "PENDING"
    PLANNED = "PLANNED"
    QUEUED = "QUEUED"
    ASSIGNED = "ASSIGNED"
    RUNNING = "RUNNING"
    TESTING = "TESTING"
    REVIEW = "REVIEW"
    APPROVAL = "APPROVAL"
    WAITING_FOR_APPROVAL = "WAITING_FOR_APPROVAL"
    PUBLISHING = "PUBLISHING"
    COMPLETED = "COMPLETED"
    FAILED = "FAILED"
    CANCELLED = "CANCELLED"
    BLOCKED = "BLOCKED"
    PAUSED = "PAUSED"
    RETRYING = "RETRYING"


TERMINAL_STATES: frozenset[TaskState] = frozenset({TaskState.COMPLETED, TaskState.CANCELLED})

ALLOWED_TRANSITIONS: dict[TaskState, frozenset[TaskState]] = {
    TaskState.RECEIVED: frozenset(
        {
            TaskState.PLANNED,
            TaskState.QUEUED,
            TaskState.ASSIGNED,
            TaskState.BLOCKED,
            TaskState.FAILED,
            TaskState.CANCELLED,
        }
    ),
    TaskState.PENDING: frozenset(
        {
            TaskState.RECEIVED,
            TaskState.PLANNED,
            TaskState.QUEUED,
            TaskState.ASSIGNED,
            TaskState.BLOCKED,
            TaskState.FAILED,
            TaskState.CANCELLED,
        }
    ),
    TaskState.PLANNED: frozenset(
        {TaskState.QUEUED, TaskState.ASSIGNED, TaskState.BLOCKED, TaskState.FAILED, TaskState.CANCELLED}
    ),
    TaskState.QUEUED: frozenset(
        {
            TaskState.ASSIGNED,
            TaskState.RUNNING,
            TaskState.PAUSED,
            TaskState.APPROVAL,
            TaskState.WAITING_FOR_APPROVAL,
            TaskState.BLOCKED,
            TaskState.CANCELLED,
            TaskState.FAILED,
        }
    ),
    TaskState.ASSIGNED: frozenset(
        {
            TaskState.QUEUED,
            TaskState.RUNNING,
            TaskState.PAUSED,
            TaskState.APPROVAL,
            TaskState.WAITING_FOR_APPROVAL,
            TaskState.BLOCKED,
            TaskState.CANCELLED,
            TaskState.FAILED,
        }
    ),
    TaskState.RUNNING: frozenset(
        {
            TaskState.ASSIGNED,
            TaskState.REVIEW,
            TaskState.TESTING,
            TaskState.APPROVAL,
            TaskState.PUBLISHING,
            TaskState.COMPLETED,
            TaskState.FAILED,
            TaskState.RETRYING,
            TaskState.CANCELLED,
            TaskState.BLOCKED,
            TaskState.PAUSED,
            TaskState.WAITING_FOR_APPROVAL,
        }
    ),
    TaskState.RETRYING: frozenset(
        {TaskState.QUEUED, TaskState.ASSIGNED, TaskState.BLOCKED, TaskState.FAILED, TaskState.CANCELLED}
    ),
    TaskState.PAUSED: frozenset(
        {
            TaskState.QUEUED,
            TaskState.ASSIGNED,
            TaskState.BLOCKED,
            TaskState.FAILED,
            TaskState.CANCELLED,
            TaskState.WAITING_FOR_APPROVAL,
        }
    ),
    TaskState.REVIEW: frozenset(
        {
            TaskState.ASSIGNED,
            TaskState.TESTING,
            TaskState.APPROVAL,
            TaskState.PUBLISHING,
            TaskState.COMPLETED,
            TaskState.RUNNING,
            TaskState.BLOCKED,
            TaskState.FAILED,
            TaskState.CANCELLED,
            TaskState.WAITING_FOR_APPROVAL,
        }
    ),
    TaskState.TESTING: frozenset(
        {
            TaskState.ASSIGNED,
            TaskState.REVIEW,
            TaskState.APPROVAL,
            TaskState.PUBLISHING,
            TaskState.COMPLETED,
            TaskState.RUNNING,
            TaskState.BLOCKED,
            TaskState.FAILED,
            TaskState.CANCELLED,
            TaskState.WAITING_FOR_APPROVAL,
        }
    ),
    TaskState.BLOCKED: frozenset(
        {
            TaskState.PENDING,
            TaskState.PLANNED,
            TaskState.QUEUED,
            TaskState.ASSIGNED,
            TaskState.FAILED,
            TaskState.CANCELLED,
        }
    ),
    TaskState.APPROVAL: frozenset(
        {
            TaskState.PUBLISHING,
            TaskState.ASSIGNED,
            TaskState.RUNNING,
            TaskState.COMPLETED,
            TaskState.CANCELLED,
            TaskState.FAILED,
        }
    ),
    TaskState.WAITING_FOR_APPROVAL: frozenset(
        {
            TaskState.APPROVAL,
            TaskState.PUBLISHING,
            TaskState.ASSIGNED,
            TaskState.RUNNING,
            TaskState.COMPLETED,
            TaskState.CANCELLED,
            TaskState.FAILED,
        }
    ),
    TaskState.PUBLISHING: frozenset(
        {TaskState.ASSIGNED, TaskState.COMPLETED, TaskState.BLOCKED, TaskState.FAILED, TaskState.CANCELLED}
    ),
    TaskState.FAILED: frozenset(
        {TaskState.RETRYING, TaskState.QUEUED, TaskState.PENDING, TaskState.ASSIGNED, TaskState.CANCELLED}
    ),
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
