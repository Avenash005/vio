# Violet Orchestrator — Threat Model

**Repository:** `D:\orch`  
**Branch:** `phase-12/production-readiness`  
**Scope:** Phase 12 Workstream 5 (Security Hardening & Threat Validation)

---

## 1. System Architecture & Trust Boundaries

Violet Orchestrator executes multi-agent software engineering workflows across local/cloud LLMs, workspace filesystems, Git repositories, and external APIs. Five primary trust boundaries govern security:

1. **TB-1: Network / HTTP API Boundary (`127.0.0.1:5173` / `:4173` Frontend → `backend/app/main.py` → `/api/v1/*`)**
   - Inbound requests traverse `CORSMiddleware` (outermost), `request_size_limit_middleware` (4 MiB payload cap), `api_token_auth_middleware` (`Authorization: Bearer` / `X-Violet-Token`), and Pydantic schema bounds.
   - Untrusted callers may attempt unauthenticated access, cross-origin attacks, oversized payload DoS, client-side self-approval spoofing, or path traversal via project/review IDs.
2. **TB-2: LLM Provider & Untrusted Content Boundary (`ModelGateway` / `AgentRuntime` / `CodeReviewPipeline` / `ChiefCoordinator`)**
   - Model outputs, tool call payloads, source repository files, terminal stdout/stderr, shared context entries, and fetched web pages are **untrusted data**.
   - Threats include indirect prompt injection inside source/web content, malformed/unregistered/unauthorized `tool_calls`, and credential exfiltration into outbound cloud model prompts.
3. **TB-3: Tool Execution & Subprocess Sandbox Boundary (`ToolExecutor` / `TerminalRunTool` / `MCPManager` / `PlaywrightBrowserBackend`)**
   - Agents operate under least-privilege `PermissionEnforcer` capabilities and `ToolRegistry` per-agent tool filters (`backend/app/tools/registry.py`, `config/agents.yaml`).
   - Threats include shell/flag injection, binary path shadowing in `cwd`, approval-gate reuse across targets, SSRF to cloud metadata/internal ports via Playwright or HTTP MCP, and host env secret leakage into subprocesses.
4. **TB-4: Workspace & Windows Host Filesystem Boundary (`filesystem.py` / `worktrees.py` / `review_pipeline.py` / `qa_pipeline.py`)**
   - Agent filesystem operations must remain confined to authorized project workspaces (`workspace/projects/<id>`) or explicitly scoped project repositories, isolated from host OS directories, Violet's `config/` YAML files, secrets (`.env`, `.pem`, `.netrc`), `.git/` internals, and SQLite databases (`data/violet_orchestrator.db`).
   - On Windows NTFS, additional vectors include drive-letter/drive-relative (`D:foo`), UNC (`\\server\share`), case-insensitive paths (`.GIT`, `.ENV`), trailing dots/spaces (`file.db.`), NTFS Alternate Data Streams (`file.db::$DATA`), reserved device names (`CON`, `NUL`), and symlinks/junctions.
5. **TB-5: Persistence & External GitHub Boundary (`CommandSpaceStore` / `migrations.py` / `GitHubEngineeringEngine` / `GitEngine`)**
   - SQLite state (`persisted_tasks`, `agent_messages`, `shared_context`, `execution_logs`, `tool_calls`, `tool_executions`, `review_reports`) must resist SQL injection, partial migration corruption, and plaintext secret storage.
   - Remote GitHub mutations must remain disabled when `security.github_write_enabled=false` across built-in API/engine tools, `ToolExecutor`, `PermissionEnforcer`, and GitHub MCP tools.

---

## 2. Critical Assets

| Asset | Location / Representation | Impact if Compromised |
| :--- | :--- | :--- |
| Host & Cloud Provider Credentials | `.env` / OS environment (`OPENAI_API_KEY`, `ANTHROPIC_API_KEY`, `GEMINI_API_KEY`, `OPENROUTER_API_KEY`, `GITHUB_TOKEN`, `VIOLET_API_TOKEN`, AWS/DB URIs) | Financial loss, unauthorized cloud inference, GitHub account compromise |
| Host Execution Context | Backend Python process & `CreateProcess` / POSIX subprocess privileges | Arbitrary code execution, host takeover, local file exfiltration |
| SQLite Orchestrator State | `data/violet_orchestrator.db` (`-wal`, `-shm`, `-journal`) | Forged approval records, conversation/secret disclosure, task corruption |
| Violet Policy & Agent Config | `config/settings.yaml`, `config/agents.yaml`, `config/models.yaml`, `config/mcp.yaml` | Disabling `github_write_enabled=false` or elevating agent permissions |
| User Repositories & `.git` State | Authorized Git repositories & isolated project workspaces | Destructive overwrites, `.git/hooks` RCE, unauthorized pushes/PRs |

---

## 3. Threat Actors

- **TA-1 (External / Local Untrusted HTTP Caller):** Unauthenticated local process, SSR/CSRF caller, or misconfigured network client attempting unauthenticated API invocation or approval spoofing.
- **TA-2 (Malicious Repository / Web Content — Indirect Prompt Injection):** Crafty `README.md`, source comments, test output, or fetched web page trying to hijack `AgentRuntime`, `ChiefCoordinator`, or `CodeReviewPipeline` tool execution.
- **TA-3 (Compromised or Over-Privileged Agent Output):** LLM emitting hallucinated tool names, malformed non-object tool arguments, path traversal arguments, SSRF URLs, or wrapper command flags.
- **TA-4 (Untrusted Workspace Tests / Scripts):** Workspace code executed by `pytest`, `npm test`, `terminal.run`, `qa_pipeline`, or `review_pipeline` attempting to read host secrets from `os.environ` or write outside workspace bounds.

---

## 4. Key Threats & Enforced Controls

| Attack Surface | Primary Threats | Enforced Countermeasures |
| :--- | :--- | :--- |
| **API Auth & CORS** | Missing/empty token fail-open; preflight failures; oversized payloads | Startup fail-closed check on non-loopback/`production`/`require_api_auth` + empty `VIOLET_API_TOKEN` `401` enforcement (`config.py`, `main.py`); `CORSMiddleware` registered outermost for explicit local Vite origins (`5173`/`4173`); 4 MiB request body cap (`413`). |
| **Approvals & Tool Dispatch** | HTTP self-approval spoofing; single approval reused for arbitrary targets; agent reassignment privilege inheritance | `/api/v1/tools/{id}/execute` strips client `approved_actions` and resolves only decided `approval_records` rows matching `task_id`/`approval_id`/`agent_id`; single-use approval consumption after `complete_tool_execution`; `reassign_task` clears prior `approved_actions`/`requested_actions`. |
| **Terminal & Subprocesses** | Binary shadowing in `cwd`; `python -m http.server`/`pip`; `node -r`; `ruff --fix/-o`; `git diff/log --output`; `python script.py -m pytest` classification bypass; host secret leakage to `pytest`/Git | Path-prefixed `argv[0]` restricted (only trusted `sys.executable`), workspace-local binary execution blocked, module/subcommand/output-flag allowlisting in `validate_command`, argument-order & preload verification in `classify_terminal_command`, `_safe_subprocess_env()` + `CancelledError` cleanup across `terminal.py`, `qa_pipeline.py`, `review_pipeline.py`, `git_ops.py`, `git_tools.py`. |
| **Workspace & Windows Paths** | `..`, `C:\...`, `D:foo`, UNC `\\server\share`, `.GIT`/`.ENV` case bypass, `.db.` trailing dots, `::$DATA` ADS, `NUL`/`CON`, symlinks, `browser.screenshot` arbitrary overwrite, `config/` modification, `/reviews` `project_id` traversal | Case-insensitive protected path/suffix enforcement + ADS/trailing-dot/null-byte/device-name guard in `filesystem.py`, `qa_pipeline.py`, `review_pipeline.py`, `git_ops.py`; `config_dir` write protection in `executor.py`; `browser.screenshot` image-suffix + write-scope checks; `project_id` regex + boundary enforcement; `5 MiB` read / `2 MiB` write caps; default `db_path` moved out of `workspace_dir` into `data/`. |
| **SSRF & MCP** | Cloud IMDS (`169.254.169.254`, `fd00:ec2::254`, `[::ffff:169.254.169.254]`), RFC1918, decimal/hex/octal IPs, DNS rebinding, redirects, unvalidated MCP schemas & GitHub MCP writes | `validate_browser_url` blocks credentials, private/link-local/CGNAT/reserved/multicast/unspecified IPs, non-canonical numeric/hex/octal IPs, loopback outside preview ports `5173`/`4173`, and bad DNS resolutions; Playwright `page.route("**/*", ...)` validates redirects & subresources; `HttpMCPTransport` disables redirects & caps responses (`2 MiB`); `MCPProxyTool` validates JSON Schema and enforces strict read-only prefix allowlisting (`get_`, `list_`, `query_`, etc.). |
| **Secrets & Persistence** | Secret leaks in logs, `MessageBus`, `SharedContext`, provider errors, telemetry, prompts; SQLite half-rollbacks & permissive POSIX mode | Unified `_SECRET_PATTERNS` (API keys, AWS `AKIA`/`ASIA`, PEM keys, `Basic`, credentialed URIs, key=val assignments) across `audit.py`, `logging.py` (+ sibling `violet`/`root` loggers), `logs.py`, `errors.py`, `base.py`, `ollama.py`, `provider_manager.py`, `gateway.py`, `messaging.py`, `context.py`, and outbound prompts; nonce-delimited `<untrusted_data_...>` tags in `runtime.py` & `coordinator.py`; atomic `with self._conn:` transactions, POSIX `0o600` DB chmod, and pre-validated `rollback_migrations`. |
| **GitHub & Git Ops** | `git remote --force` flag injection, `org` path traversal (`/orgs/../user/emails`), remote writes when disabled | Leading `-` banned in `_REMOTE_NAME_RE` + `--` option terminator in `git_ops.py`; `org` validated in `GitHubEngineeringEngine.discover_repositories`; runtime `github_write_enabled=false` enforced across engine, API, `ToolExecutor`, `PermissionEnforcer`, and `MCPProxyTool`. |

---

## 5. Unavailable / Non-Applicable Attack Surfaces

- **HTTP File Upload & Download Endpoints:** Not implemented in `backend/app/api/routes/*.py` (no `UploadFile` or `FileResponse` handlers). Marked N/A.
- **Inbound Webhooks / Webhook Signature Verification:** No webhook endpoints exist in `backend/app/api/routes/*.py`. Marked N/A.

---

## 6. Residual & Accepted Risks

- **Loopback Single-User Mode (`dev` default):** On localhost development (`violet_host=127.0.0.1`, `environment=development`) when `VIOLET_API_TOKEN` is intentionally unset, local processes on the same host can call `/api/v1/*` without a token; deployments on shared hosts or non-loopback interfaces **must** set `VIOLET_API_TOKEN` (enforced fail-closed at startup).
- **Single-Token API Scope & Per-Task Agent Trust:** When `VIOLET_API_TOKEN` is configured, all API endpoints share one operator bearer token rather than per-user RBAC (documented as Low/Accepted Risk in `PHASE12_WS5_SECURITY_AUDIT.md`, while direct `/api/v1/tools/{id}/execute` self-approval is closed server-side).
- **Live Playwright & Python Test Scripts:** Allowing `pytest`, `npm test`, and `python apply_step.py` inside a workspace necessarily permits workspace-scoped test execution; risk is mitigated by `create_subprocess_exec` (no `shell=True`), `_safe_subprocess_env()` stripping host API keys/tokens, timeouts, and uncertain crash-recovery quarantine.
