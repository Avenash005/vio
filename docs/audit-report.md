# Violet Orchestrator — Pre-Upgrade System Audit Report

**Audit Date:** 2026-12-06  
**Baseline Version:** `0.6.0` (Phase 6)  
**Baseline Verification:** `53/53` backend pytest tests passing (all LLM/GitHub/browser calls mocked); `7/7` frontend vitest tests passing (all `fetch`/SSE mocked).  
**Target Host Hardware:** NVIDIA RTX 4060 Laptop GPU (8188 MiB VRAM), Intel i7-14650HX, 32 GB RAM, Windows 11, local Ollama (`127.0.0.1:11434`).

---

## 1. Fully Implemented Features

- **Configuration & Credential Hygiene (`backend/app/core/config.py`)**:
  - `EnvSettings` uses `pydantic.SecretStr` for `OPENAI_API_KEY`, `ANTHROPIC_API_KEY`, `GEMINI_API_KEY`, `OPENROUTER_API_KEY`, and `GITHUB_TOKEN`.
  - `CredentialResolver` resolves secrets at call time without exposing plaintext on `AppSettings`.
- **Registries (`backend/app/agents/registry.py`, `backend/app/models/registry.py`, `backend/app/tools/registry.py`)**:
  - YAML-backed `AgentRegistry` (9 baseline agents) and `ModelRegistry` (5 providers, 6 model profiles).
  - `ToolRegistry` supporting `fs.*`, `terminal.run`, `browser.*`, `git.*`, `github.*`, `qa.report_result`, and `mcp.*` proxy tools.
- **SQLite Command Space Persistence (`backend/app/storage/store.py`, `migrations.py`)**:
  - Persistent `projects`, `conversations`, `chat_messages`, `agent_model_assignments`, and `persisted_tasks` tables with `WAL` mode and `PRAGMA foreign_keys = ON`.
- **GitHub API & Git CLI Foundations (`backend/app/github/client.py`, `git_ops.py`)**:
  - `GitHubApiClient` with token sanitization on errors, `GitOps` for local branch/diff/commit/push, and `WorktreeManager` for standalone `git worktree` isolation.
- **React + Vite Dashboard (`frontend/src/*`)**:
  - 7 dashboard pages (`CommandSpacePage`, `OverviewPage`, `AgentsPage`, `TasksPage`, `ModelsPage`, `ToolsPage`, `GitHubPage`, `SettingsPage`), TanStack Query + Zustand state, and native `EventSource` SSE listener (`demoMode` defaults to `false`).

---

## 2. Partially Implemented Features

- **Task Lifecycle (`backend/app/orchestrator/state.py`, `scheduler.py`)**:
  - Supports `PENDING`, `PLANNED`, `ASSIGNED`, `RUNNING`, `REVIEW`, `TESTING`, `COMPLETED`, `FAILED`, `CANCELLED`, `BLOCKED`, `PAUSED`, `WAITING_FOR_APPROVAL`.
  - Missing `RECEIVED`, `QUEUED`, `APPROVAL`, `PUBLISHING`, `RETRYING`.
  - Tasks transitioned to `REVIEW` or `TESTING` via `post_completion_state` have no automated progression or completion path (dead-end state).
- **Model Routing & Telemetry (`backend/app/models/router.py`, `gateway.py`, `providers/*.py`)**:
  - Tracks request counts and token totals in memory only (`ModelGateway._usage`); lost on restart.
  - Non-streaming `generate()` retries with basic exponential backoff (no jitter, no `Retry-After`); `stream()` has zero retries, zero fallback, and logs `latency_ms = 0.0`.
  - No TTFT, tokens-per-second, load duration, `keep_alive`, or `/api/ps` load/unload management.
- **QA & Verification (`backend/app/orchestrator/runtime.py`, `backend/app/tools/qa.py`)**:
  - `qa.report_result` is a pass-through echo stub.
  - `_evaluate_qa_outcome()` marks a task failed if *any* historical `terminal.run` had `exit_code != 0` even after subsequent fixes, while passing a `qa_engineer` task that ran zero checks.
- **Database Persistence (`backend/app/storage/migrations.py`, `store.py`)**:
  - `SharedContextStore`, `MessageBus`, `ExecutionLogStore`, `ToolAuditLogStore`, `ModelGateway` usage, QA reports, approval records, and GitHub publication records exist only in memory and are wiped on backend restart.

---

## 3. Missing Features

- **API Authentication & Server-Side Approval Enforcement**: Zero auth middleware on `/api/v1/*`; approval endpoints trust client-supplied `approved=True` / `approved_by` strings.
- **Idempotency & Content-Based Duplicate Task Detection**: `TaskScheduler.submit_task()` always generates a new `task-*` ID; no `idempotency_key` support.
- **Task Deadlines & Failure Classification**: No `deadline_utc` enforcement or structured `failure_category`.
- **Independent QA Pipeline**: No automated verification of expected files/content, lint/typecheck/build, or static security scanning producing persisted structured `QAReport`s.
- **Full 12-Role Agent Roster**: Missing `chief_coordinator`, `planner`, `devops_engineer`, and `research_agent` in `config/agents.yaml`.
- **Ollama Lifecycle & Inference Metrics**: No `/api/ps`, load/unload controls, `keep_alive`, `num_ctx` VRAM tuning, TTFT, or TPS tracking.
- **Persistent Recovery of Runtime State**: `SharedContextStore` (`runtime_state:{task_id}`, `github_publication:*`, `final_summary:*`) is not persisted to SQLite.

---

## 4. Broken Integrations

1. **Ollama 5.0s Inference Timeout (`config/settings.yaml:23`, `provider_manager.py:79-81`)**: `ProviderManager` sets Ollama's `default_timeout_seconds = 5.0`, causing `/api/chat` requests to fail during cold model loads or >5s generations on the RTX 4060 8GB GPU.
2. **Invalid Gemini Default Model (`config/models.yaml:115`, `providers/gemini.py:31`)**: Configured `gemini-3.8-flash` returns HTTP 404 from Google's Gemini API (live API supports `gemini-3-flash-preview`, `gemini-2.5-pro`, etc. on `/v1beta/interactions`).
3. **Local Ollama Profile Mismatch (`config/models.yaml:71`)**: `local-reasoning-light` references `llama3.2:3b`, whereas local Ollama has `llama3.2:latest`, `qwen3:4b`, `qwen3:4b-16k`, `qwen2.5:7b`, and `qwen2.5-coder:7b` installed.
4. **Frontend Vite Proxy Port Mismatch (`frontend/vite.config.ts:11,15`)**: Proxies `/api` and `/health` to `127.0.0.1:8001` while backend defaults to port `8000`.
5. **Frontend `QueryClient` Re-creation (`frontend/src/App.tsx:44`)**: Calls `createAppQueryClient()` on every render of `App()`, clearing TanStack Query cache on re-renders.
6. **Startup MCP Discovery (`backend/app/main.py:167`)**: Only discovers `violet_builtin`; `StdioMCPTransport` writes `initialize` and target request without awaiting `initialize` response or sending `notifications/initialized`.
7. **Ollama HTTP 200 `{"error": ...}` & Streaming Tool Calls (`providers/ollama.py`)**: HTTP 200 error bodies silently produce empty success responses; streaming drops `tool_calls`; `role="tool"` omits `tool_name`.
8. **Anthropic Consecutive Tool-Result Messages (`providers/anthropic.py:48-60`)**: Emits multiple consecutive `user` turns for parallel tool results instead of merging them into one `user` turn.

---

## 5. Architectural Weaknesses & Concurrency Bugs

1. **`pause_task()` Cancels & Corrupts DB State (`scheduler.py:1038-1072, 877-912`)**: Cancelling the `asyncio.Task` triggers `_finalize_cancelled()`, which transitions `PAUSED -> CANCELLED` in memory while `pause_task()` overwrites SQLite with `PAUSED`.
2. **`_free_slot_unlocked()` Slot Clobbering (`scheduler.py:1028-1036`)**: Clears `slot.busy` without checking `slot.task_id == task_id`.
3. **Lost Wakeup & Unprotected `_scheduler_loop()` (`scheduler.py:157-163`)**: `self._wake_event.clear()` runs *after* `dispatch_once()`, dropping wakeups triggered during dispatch; unhandled exceptions kill `_loop_task` silently.
4. **`self._lock` Held Across Git/Worktree Subprocesses (`scheduler.py:525-547`)**: Blocks all scheduler API operations during `git worktree` I/O.
5. **QA Remediation Race (`scheduler.py:795-849`)**: Submits remediation tasks and wakes scheduler before rewiring downstream `depends_on`, risking premature `BLOCKED` states.
6. **Parallel Tasks in Same Project Share Working Directory (`worktrees.py:95-139`)**: `workspace/projects/<project_id>` allows concurrent agents in the same project to collide on files and `.git/index.lock`.
7. **Synchronous `nvidia-smi` Blocking Event Loop (`system_info.py:76`, `router.py:65`)**: `subprocess.run(..., timeout=2.0)` executes synchronously inside `async def route()`.
8. **ModelGateway VRAM Reservation Race (`gateway.py:60-80, 135-158`)**: Reads `_active_local_vram_mb` and `_active_local_large_models` outside `self._lock`, allowing concurrent requests to overload 8GB VRAM.
9. **MessageBus Broadcast Starvation & Cross-Project Leak (`messaging.py:63-84`, `runtime.py:424-428`)**: `list_messages(unread_only=True, mark_read=True)` is not scoped by `task_id`/`project_id`.
10. **Non-Atomic SQLite Migrations (`migrations.py:108-113`)**: `conn.executescript()` commits outside the `schema_migrations` insert transaction.

---

## 6. Security Risks

1. **Unauthenticated API & Self-Asserted Approvals**: No bearer/API token on endpoints; `/approve`, `/tools/{id}/execute`, and `/github/git/commit` accept client-supplied `approved=True` / `approved_actions`.
2. **`ToolExecutor` Sandbox Bypass (`tools/executor.py:54-58`)**: Caller-supplied `project_repo_root` and `working_dir` are resolved without containment checks against `workspace_dir` / `project_root`.
3. **Path Traversal via `project_id` (`worktrees.py:111, 265`, `executor.py:61`)**: Unvalidated `project_id` allows `../` escape, including destructive `shutil.rmtree` in `cleanup_project_workspace`.
4. **`TerminalRunTool` Code Execution Bypasses (`tools/terminal.py:20-89`)**: `python -u -c`, `node -e`, `npx -y`, and out-of-workspace script arguments bypass the `python -c` check; full host `os.environ` (including API keys) is inherited by child processes and MCP stdio servers (`tools/mcp.py:171`).
5. **`PermissionEnforcer` Bypass (`orchestrator/permissions.py:71-79`)**: Actions in `require_approval_for` skip the `action in agent.permissions` check.
6. **`MCPServerConfig.read_only` Not Enforced (`tools/mcp.py`)**: Mutating tools on `filesystem`/`github`/`git` MCP servers are exposed to `repo:read` agents if discovered.
7. **Sensitive File Gaps & Secret Redaction (`filesystem.py`, `logging.py`, `audit.py`)**: SQLite DB (`violet_orchestrator.db`), YAML configs, and SSH/PKCS12 keys are readable; `SecretRedactionFilter` misses `github_pat_`, `gho_`/`ghu_` tokens, and `exc_info` tracebacks; tool outputs from `fs.read_file` are not secret-redacted.
8. **GitHub Path/Branch Gaps (`git_ops.py`, `client.py`)**: `commit_changes()` permits local commits on `main`/`master` and `git add -A`; `validate_owner_repo()` allows `".."`.

---

## 7. Performance Bottlenecks

- **Per-Request `httpx.AsyncClient` Instantiation (`providers/base.py:71-80`)**: No HTTP connection pooling.
- **Double Model Routing per Loop Iteration (`runtime.py:369`, `gateway.py:131`)**: Runs `route()` and synchronous `nvidia-smi` twice per agent turn.
- **Unbounded `SharedContextStore` Prompt Injection (`runtime.py:444-451`)**: Dumps entire project context into every new task prompt.
- **Synchronous SQLite Queries Without Indexes (`storage/store.py`, `migrations.py`)**: `persisted_tasks` lacks indexes on `conversation_id` and `project_id`.
- **`ModelRegistry.list_models()` Drops `latency_tier` (`models/registry.py:118-131`)**: All models default to `"balanced"`, skewing routing scores.

---

## 8. Technical Debt

- **TypeScript Schema Drift (`frontend/src/types/api.ts`)**: Missing `"test_result"`, `"qa"`, `TaskRecord` QA/fallback/remediation fields, `WorktreeInfo` persistence fields, and `TasksPage.tsx` state filters.
- **Documentation Drift (`docs/*.md`, `.env.example`)**: Claims Phase 1/incorrect SSE top-level event types and documents port `8000` while Vite proxies `8001`.
- **Mock-Only Test Suite**: Zero tests exercise live Ollama/LLM inference, crash recovery of `RUNNING` tasks, `StdioMCPTransport`, or Playwright browser checks.
