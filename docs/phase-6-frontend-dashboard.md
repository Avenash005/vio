# Phase 6 — Frontend Dashboard Architecture

## Overview

Phase 6 implements the Violet Star dark-mode React + TypeScript dashboard (`frontend/`) integrated with the FastAPI REST and SSE endpoints.

## Stack & Structure

- **Framework & Build:** React 18, TypeScript (`strict: true`), Vite, Tailwind CSS
- **State & Data:** TanStack Query (server cache & polling), Zustand (`useAppStore` for client state), React Router v6, Recharts, Lucide React
- **Real-Time Updates:** `useOrchestratorStream` connects to `GET /api/v1/orchestrator/stream` (`EventSource`) with exponential-backoff reconnection and invalidates TanStack Query caches on task/agent events.
- **Directory Layout:** `components/`, `layouts/`, `pages/`, `hooks/`, `services/`, `stores/`, `types/`, `utils/`, `test/`

## Implemented Pages

1. **Multi-AI Command Space (`/`, Primary)** — Persistent project/conversation sidebar, shared conversation feed with Chief AI Coordinator and all 9 specialized agents, live SSE event updates (`task_accepted`, `work_started`, `progress`, `tool_execution`, `files_modified`, `handoff`, `approval_request`, `blocker`, `error`, `completion`), expandable task details & logs (pause/resume/cancel/reassign/approve), bottom recipient-targeted composer, and right-hand live editable Agent-to-Model Assignment panel.
2. **Overview (`/overview`)** — System health, backend status, RTX 4060 GPU VRAM & host telemetry, 5 execution slots, provider health, Recharts token usage, and recent activity feed.
3. **Agent Management (`/agents`)** — All 9 specialized agents, live execution states, assigned models/providers, permissions, permitted tools, and per-agent logs.
4. **Task Orchestrator (`/tasks`)** — Task submission with dependencies & worktree isolation, lifecycle filtering, approval/rejection/cancellation modals, task logs, and agent-to-agent messaging.
5. **Model Control Center (`/models`)** — Provider readiness (never exposing secrets), Ollama local models, interactive `ModelRouter` evaluator, live discovery, and Recharts latency chart.
6. **GitHub Engineering (`/github`)** — Auth status, repo discovery & analysis, PR & issue inspection, local branches & diffs, Conventional Commit proposal, and approval-gated commits (`github_write_enabled: false` preserved).
7. **Tool & MCP Center (`/tools`)** — Tool registry filtered by agent role, schema inspection, permission-checked runner with approval modals, MCP discovery, and audit logs.
8. **System Settings (`/settings`)** — Backend URL/polling settings, explicit Demo Mode toggle, credential readiness booleans, concurrency limits, and immutable security policy view.
