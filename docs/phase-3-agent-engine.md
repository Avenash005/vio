# Phase 3 — Multi-Agent Execution Engine

## Overview

Phase 3 implements the concurrent multi-agent execution engine across all 9 specialized agent roles, backed by `ModelRouter`, `ModelGateway`, isolated Git worktrees, least-privilege permissions, shared context, inter-agent messaging, and real-time status APIs.

## Architecture Components

- **Task State Machine (`backend/app/orchestrator/state.py`):** Enforces explicit lifecycle transitions (`PENDING -> PLANNED -> ASSIGNED -> RUNNING -> REVIEW/TESTING/COMPLETED`, plus `BLOCKED`, `WAITING_FOR_APPROVAL`, `FAILED`, `CANCELLED`).
- **5-Slot Concurrent Scheduler (`backend/app/orchestrator/scheduler.py`):** Dispatches prioritized, dependency-satisfied tasks across 5 concurrent execution slots (`slot_0`..`slot_4`) with timeout (`asyncio.wait_for`), retry, and mid-flight cancellation handling.
- **Agent Runtime (`backend/app/orchestrator/runtime.py`):** Dynamically assigns models via `ModelRouter`, pulls unread `MessageBus` messages and `SharedContextStore` snapshots, executes via `ModelGateway`, and records artifacts and working memory.
- **Worktree & Conflict Guard (`backend/app/orchestrator/worktrees.py`):** Provisions isolated Git worktrees under `workspace/` (`git worktree add -b violet/<task_id> ... HEAD`, falling back to isolated directories when a repo has no commits yet) and enforces exclusive repository-relative path locks so concurrent agents never overwrite each other.
- **Permissions & Approval Gates (`backend/app/orchestrator/permissions.py`):** Enforces per-agent permissions, blocks `github_write` / protected-branch pushes / PR merges when `github_write_enabled` is `false`, and pauses approval-gated actions (`delete_files`, etc.) in `WAITING_FOR_APPROVAL`.
- **Context, Messaging, & Logs (`context.py`, `messaging.py`, `logs.py`):** Async-safe shared key-value context and artifacts, validated inter-agent message bus, and secret-redacted execution log store.
