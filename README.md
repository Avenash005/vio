# Violet Orchestrator

**Organization:** Violet Star  
**Category:** Multi-Model, Multi-Agent AI Engineering Platform  
**Current Phase:** Phase 6 — Frontend Dashboard

Violet Orchestrator is an independent AI engineering platform designed to coordinate multiple local and cloud AI models alongside specialized engineering agents to plan, implement, test, review, and prepare software changes.

## Project Structure

```text
.
├── backend/
│   ├── app/
│   │   ├── api/            # FastAPI routers, dependencies, and REST endpoints
│   │   ├── agents/         # Agent schemas and YAML-backed AgentRegistry
│   │   ├── core/           # Config loader, secret-redacting logging, system/GPU telemetry
│   │   ├── github/         # GitHub API client, local GitOps, worktree PR workflow, approval gates
│   │   ├── models/         # Provider adapters, ModelRegistry, ModelRouter, ModelGateway
│   │   ├── orchestrator/   # Scheduler (5 slots), Chief Coordinator, runtime, context, messaging, worktrees
│   │   ├── storage/        # SQLite persistence and schema migrations (projects, chats, model assignments)
│   │   ├── tools/          # ToolRegistry, ToolExecutor, audit logs, FS/Terminal/Browser/Git/MCP tools
│   │   └── main.py         # FastAPI application factory
│   ├── tests/              # Pytest unit and API integration tests
│   ├── pytest.ini
│   └── requirements.txt
├── config/
│   ├── agents.yaml         # 9 specialized agent definitions & least-privilege policies
│   ├── mcp.yaml            # MCP server configurations (built-in, GitHub, Filesystem, Git, Playwright, etc.)
│   ├── models.yaml         # 5 model providers & configurable model profiles
│   └── settings.yaml       # Platform, concurrency, hardware budget, & security defaults
├── docs/
│   ├── phase-1-architecture.md
│   ├── phase-2-model-infrastructure.md
│   ├── phase-3-agent-engine.md
│   ├── phase-4-tools-and-mcp.md
│   ├── phase-5-github-engine.md
│   └── phase-6-frontend-dashboard.md
├── frontend/               # React + TypeScript + Vite + Tailwind Violet Star Dashboard
├── logs/                   # Runtime logs (gitignored)
├── workspace/              # Isolated agent worktrees (gitignored)
├── .env.example
└── .gitignore
```

## Quick Start (Backend)

1. Create or activate the Python virtual environment and install dependencies:

   ```powershell
   uv venv .venv --python 3.12
   uv pip install --python .\.venv\Scripts\python.exe -r backend\requirements.txt
   ```

2. Copy `.env.example` to `.env` if custom overrides or API keys are needed (never commit `.env`).

3. Start the FastAPI backend:

   ```powershell
   .\.venv\Scripts\python.exe -m uvicorn app.main:app --app-dir backend --host 127.0.0.1 --port 8000
   ```

4. Run the automated test suite:

   ```powershell
   .\.venv\Scripts\python.exe -m pytest backend\tests -c backend\pytest.ini -v
   ```

## Quick Start (Frontend Dashboard)

1. Install frontend dependencies:

   ```powershell
   cd frontend
   npm install
   ```

2. Optional environment configuration (`frontend/.env.example`):
   - Leave `VITE_API_BASE_URL` unset when running `npm run dev` (Vite proxies `/api` and `/health` to `http://127.0.0.1:8000`).
   - Set `VITE_API_BASE_URL=http://127.0.0.1:8000` when serving the production bundle separately.

3. Start the Vite development server (with the FastAPI backend running on port `8000`):

   ```powershell
   npm run dev
   ```

4. Run frontend tests and production build:

   ```powershell
   npm test
   npm run build
   ```

## API Endpoints (Phases 1–5)

- `GET /health` — Service health check and registry counts
- `GET /api/v1/health` — Versioned service health check
- `GET /api/v1/system` — Real host OS/CPU/RAM/GPU telemetry, live slot status, and security policy
- `GET /api/v1/agents` — List registered specialized agents (supports `?capability=...`)
- `GET /api/v1/agents/status` — Real-time execution state and counters for all 9 registered agents
- `GET /api/v1/agents/{agent_id}` — Retrieve a single agent definition
- `PUT /api/v1/agents/{agent_id}/model` — Assign a model profile to an agent at runtime without restart
- `GET /api/v1/command/projects` / `POST /api/v1/command/projects` — List and create persistent Command Space projects
- `GET /api/v1/command/conversations` / `POST /api/v1/command/conversations` — List and create project conversations
- `GET /api/v1/command/conversations/{conversation_id}` — Fetch full conversation messages, project metadata, and linked tasks
- `POST /api/v1/command/conversations/{conversation_id}/messages` — Send instructions to Chief AI Coordinator or direct messages to an agent
- `GET /api/v1/models` — List configured model profiles with real provider/Ollama availability
- `GET /api/v1/models/providers` — List registered providers and credential readiness booleans
- `GET /api/v1/models/providers/health` — Live health checks across all registered providers
- `GET /api/v1/models/discover` — Live model discovery across discovery-capable providers
- `GET /api/v1/models/ollama/status` — Live read-only connectivity and installed model check for Ollama (`http://127.0.0.1:11434`)
- `POST /api/v1/models/route` — Intelligent model routing based on complexity, capabilities, cost, and GPU VRAM
- `POST /api/v1/models/generate` — Unified non-streaming inference across local and cloud providers
- `POST /api/v1/models/stream` — Unified SSE streaming inference across local and cloud providers
- `GET /api/v1/models/usage` — Real in-memory per-provider/model request and token usage counters
- `GET /api/v1/orchestrator/status` — 5-slot scheduler status, queue counts, and active worktree count
- `POST /api/v1/orchestrator/tasks` / `GET /api/v1/orchestrator/tasks` / `GET /api/v1/orchestrator/tasks/{task_id}` — Submit and inspect agent tasks
- `POST /api/v1/orchestrator/tasks/{task_id}/cancel` / `POST /api/v1/orchestrator/tasks/{task_id}/pause` / `.../resume` / `.../reassign` / `.../approve` — Control task execution and approvals
- `GET /api/v1/orchestrator/tasks/{task_id}/logs` / `GET /api/v1/orchestrator/logs` — Inspect agent execution logs
- `POST /api/v1/orchestrator/messages` / `GET /api/v1/orchestrator/messages` — Send and inspect agent-to-agent messages
- `GET /api/v1/orchestrator/context/{context_id}` / `PUT /api/v1/orchestrator/context/{context_id}` — Inspect and update shared task context
- `GET /api/v1/orchestrator/worktrees` — List active isolated Git worktrees and path locks
- `GET /api/v1/orchestrator/stream` — Real-time SSE stream of orchestrator and agent status events
- `GET /api/v1/tools` / `GET /api/v1/tools/{tool_id}` — List registered tools (filterable by `?agent_id=...` or `?category=...`)
- `POST /api/v1/tools/{tool_id}/execute` — Execute a tool with permission checks, approval gates, timeout, and audit logging
- `GET /api/v1/tools/audit/logs` — Query secret-redacted tool audit logs
- `GET /api/v1/mcp/servers` / `POST /api/v1/mcp/servers/{server_id}/discover` — Inspect MCP servers and bridge their tools into `ToolRegistry`
- `GET /api/v1/github/auth/status` / `GET /api/v1/github/repos` — GitHub authentication check and repository discovery
- `GET /api/v1/github/repos/{owner}/{repo}/analyze` / `.../contents` — Repository analysis and file/directory browsing
- `GET /api/v1/github/git/branches` / `POST /api/v1/github/git/branches` / `GET /api/v1/github/git/diff` — Local/worktree branches and diff inspection
- `POST /api/v1/github/git/commit/propose` / `POST /api/v1/github/git/commit` / `POST /api/v1/github/git/push` — Conventional commit proposal and approval-gated commit/push
- `GET /api/v1/github/repos/{owner}/{repo}/pulls` / `.../{pull_number}` / `POST .../pulls` / `.../reviews` / `.../merge` — PR status, reviews, and approval-gated write flows
- `GET /api/v1/github/repos/{owner}/{repo}/issues` / `POST /api/v1/github/repos/{owner}/{repo}/issues` — GitHub issue listing and approval-gated creation
