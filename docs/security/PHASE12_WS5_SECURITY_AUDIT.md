# Phase 12 — Workstream 5 Security Audit Report

**Project:** Violet Orchestrator (`D:\orch`)  
**Branch:** `phase-12/production-readiness`  
**Audit Scope:** Areas A–H across `backend/app/`, preserving Phase 11 hotfixes and WS1–WS4 (`security.github_write_enabled=false`)  
**Validation Suite:** [test_ws5_security_hardening.py](file:///d:/orch/backend/tests/test_ws5_security_hardening.py)

---

## Executive Summary

A full source-level defensive security audit across Authentication & Authorization (A), Command Execution (B), Workspace & Filesystem Isolation (C), Secrets & Sensitive Data (D), Model Provider & LLM Output Security (E), API & Network Security (F), Database & Persistence (G), and GitHub & External Integrations (H) identified **1 Critical**, **5 High**, **12 Medium**, and **6 Low** confirmed vulnerabilities, along with verified hardened controls and non-applicable surfaces (uploads, webhooks).

All **Critical**, **High**, and actionable **Medium**/**Low** vulnerabilities were fixed minimally without breaking WS1–WS4 behavior or weakening existing security gates, and covered by deterministic security regression tests. One architectural trade-off (single shared `VIOLET_API_TOKEN` scope without multi-tenant RBAC) is explicitly recorded below as an **Accepted Risk (Low)** for single-operator deployments.

---

## Summary Matrix

| Severity | Confirmed | Fixed | Accepted Risk | Unresolved |
| :--- | :---: | :---: | :---: | :---: |
| **Critical** | 1 | 1 | 0 | 0 |
| **High** | 5 | 5 | 0 | 0 |
| **Medium** | 12 | 12 | 0 | 0 |
| **Low** | 6 | 5 | 1 | 0 |
| **Total** | **24** | **23** | **1** | **0** |

---

## Detailed Findings

### Critical

#### [WS5-CRIT-01] Windows Case-Insensitive, Trailing-Dot/Space, and NTFS Alternate Data Stream (ADS) Bypass of Protected Paths
- **Severity:** `critical` | **Status:** `fixed`
- **Affected Component:** [filesystem.py](file:///d:/orch/backend/app/tools/filesystem.py#L14-L82), [qa_pipeline.py](file:///d:/orch/backend/app/orchestrator/qa_pipeline.py#L140-L150), [review_pipeline.py](file:///d:/orch/backend/app/orchestrator/review_pipeline.py#L191-L202), [git_ops.py](file:///d:/orch/backend/app/github/git_ops.py#L96-L115)
- **Attack Preconditions:** Backend running on Windows NTFS with an agent holding `repo:read` or `workspace:write*`.
- **Technical Explanation:** `resolve_workspace_path`, `QAPipeline.verify_workspace`, and `_is_secret_filename` checked protected names (`.git`, `.env`, `id_rsa`, `id_ed25519`, `.netrc`) case-sensitively and checked suffixes (`.pem`, `.db`) against raw filenames without stripping trailing `.` / whitespace or NTFS stream delimiters (`::$DATA`). Also `.db-journal` was omitted from `_PROTECTED_SUFFIXES`, and `.db-wal`/`.db-shm`/`.db-journal` were omitted from `_SENSITIVE_COMMIT_SUFFIXES`.
- **Impact:** Agents could read `.ENV` / `ID_RSA`, overwrite `.GIT/hooks/pre-commit` (leading to Git-triggered code execution), or overwrite/commit SQLite `.db` files via `secret.db.` or `secret.db::$DATA`.
- **Validation Procedure:** Passed `.GIT/hooks/pre-commit`, `.ENV`, `.Env.production`, `ID_RSA`, `secret.db.`, `secret.db `, `secret.db::$DATA`, `.env::$DATA`, `CON.txt`, `nul` to `resolve_workspace_path` and `.ENV` to `QAPipeline.verify_workspace`.
- **Remediation:** Normalized path component matching with `.lower()`, rejected components containing `:` (ADS/drive colon), trailing `.` / space, null bytes, and Windows reserved device names, re-verified post-resolve components, and added `.db-journal` / WAL / SHM protections across `filesystem.py`, `review_pipeline.py`, `qa_pipeline.py`, and `git_ops.py`.
- **Regression Test:** `test_workspace_isolation_windows_paths_symlinks_config_and_limits`

---

### High

#### [WS5-HIGH-01] Fail-Open API Authentication on Empty/Missing Token in Exposed Environments
- **Severity:** `high` | **Status:** `fixed`
- **Affected Component:** [config.py](file:///d:/orch/backend/app/core/config.py#L224-L315), [main.py](file:///d:/orch/backend/app/main.py#L200-L265)
- **Attack Preconditions:** `VIOLET_API_TOKEN` unset or whitespace-only when binding non-loopback (`0.0.0.0`), running with `environment=production`, or `security.require_api_auth=true`.
- **Technical Explanation:** `CredentialResolver.get_secret` stripped empty/whitespace tokens to `None`, and `api_token_auth_middleware` checked `if expected_token and ...`, silently skipping authentication whenever `expected_token` was falsy (`api_auth_enabled` was informational only).
- **Impact:** Unauthenticated remote callers could invoke all `/api/v1/*` execution, filesystem, task, and configuration endpoints if exposed beyond localhost or misconfigured with an empty token.
- **Validation Procedure:** Instantiated `build_app_settings` with `violet_host="0.0.0.0"`, `violet_env="production"`, `violet_require_api_auth=True`, and blank `SecretStr("   ")`; set blank `VIOLET_API_TOKEN="   "` in `os.environ` and probed `/api/v1/agents` via `TestClient`.
- **Remediation:** Enforced startup `ValueError` in `build_app_settings` when non-loopback, `production`, or `require_api_auth=True` lacks a non-empty token; enforced fail-closed `401 Unauthorized` in `api_token_auth_middleware` if `api_auth_required` is true or `VIOLET_API_TOKEN` is defined empty in env.
- **Regression Test:** `test_auth_fail_closed_cors_payload_limit_and_error_redaction`

#### [WS5-HIGH-02] Client-Controlled Self-Approval Bypass & Cross-Invocation Approval Reuse
- **Severity:** `high` | **Status:** `fixed`
- **Affected Component:** [tools.py](file:///d:/orch/backend/app/api/routes/tools.py#L98-L155), [schemas.py](file:///d:/orch/backend/app/tools/schemas.py#L35-L47), [runtime.py](file:///d:/orch/backend/app/orchestrator/runtime.py#L530-L545), [scheduler.py](file:///d:/orch/backend/app/orchestrator/scheduler.py#L1890-L1915)
- **Attack Preconditions:** Caller sends `approved_actions=["delete_files"]` in `POST /api/v1/tools/{tool_id}/execute`, OR an agent approves one destructive action in a multi-step task/reassigned task and attempts a second destructive action.
- **Technical Explanation:** `execute_tool` passed unverified `request.approved_actions` straight to `ToolExecutor.execute`. Within `AgentRuntime`, once a task received `"delete_files"` approval, `task.approved_actions` stayed populated for subsequent targets and across `reassign_task`.
- **Impact:** Complete bypass of human-in-the-loop approval gates via HTTP API and unauthorized reuse of a single file deletion/commit approval for different targets or reassigned agents.
- **Validation Procedure:** Posted `approved_actions=["delete_files"]` directly to `/api/v1/tools/fs.delete_file/execute` without an `approval_records` row; approved one `fs.delete_file` step in a 2-file task and reassigned a task via `reassign_task`.
- **Remediation:** Stripped client `approved_actions` in `/api/v1/tools/{tool_id}/execute`, resolving approvals exclusively from decided SQLite `approval_records` matching `task_id`/`approval_id`/`agent_id`; consumed single-use approval keys after `complete_tool_execution`; cleared `approved_actions`/`requested_actions` in `reassign_task`.
- **Regression Test:** `test_http_tool_self_approval_bypass_and_single_use_task_approvals`

#### [WS5-HIGH-03] SSRF Bypass via IPv4/IPv6 Ranges, Numeric Encodings, DNS Rebinding, and Redirects in Browser Automation
- **Severity:** `high` | **Status:** `fixed`
- **Affected Component:** [browser.py](file:///d:/orch/backend/app/tools/browser.py#L20-L145)
- **Attack Preconditions:** Agent (`qa_engineer`, `frontend_engineer`, `ui_ux_designer`) or API caller invokes `browser.navigate`, `browser.extract_text`, `browser.click`, or `browser.screenshot`.
- **Technical Explanation:** `validate_browser_url` only literal-matched `{"169.254.169.254", "metadata.google.internal"}`, permitting RFC1918 (`10.0.0.0/8`, `172.16.0.0/12`, `192.168.0.0/16`), AWS ECS/IPv6 IMDS (`169.254.170.2`, `fd00:ec2::254`), IPv6-mapped IPv4 (`[::ffff:169.254.169.254]`), decimal/hex/octal IPs (`2130706433`, `0x7f000001`), arbitrary loopback ports (`127.0.0.1:8010`, `localhost:11434`), HTTP Basic credentials, DNS-rebound hosts, and unchecked Playwright redirects.
- **Impact:** SSRF against cloud metadata services, host backend APIs, local Ollama, and internal network services.
- **Validation Procedure:** Verified rejection across cloud metadata, RFC1918, CGNAT, unspecified `0.0.0.0`, decimal/hex IPs, non-preview loopback ports (`8010`, `11434`), credentials in URL, and mocked DNS resolving to `10.20.30.40`, while keeping local UI preview port `127.0.0.1:5173` allowed.
- **Remediation:** Added `ipaddress`, non-canonical `socket.inet_aton`, DNS resolution (`socket.getaddrinfo`), embedded-credential, and port-restricted loopback checks in `validate_browser_url`, plus a Playwright `page.route("**/*", ...)` redirect/subresource guard in `PlaywrightBrowserBackend`.
- **Regression Test:** `test_llm_tool_validation_mcp_ssrf_and_github_write_guard`

#### [WS5-HIGH-04] Arbitrary Code Execution & File-Write Flags in `terminal.py`
- **Severity:** `high` | **Status:** `fixed`
- **Affected Component:** [terminal.py](file:///d:/orch/backend/app/tools/terminal.py#L64-L165)
- **Attack Preconditions:** Agent with `tests:run` invokes `terminal.run`.
- **Technical Explanation:** `validate_command` allowed `python -m http.server`/`pip`, `node -r/--import` module preloading, arbitrary `npm install`/`npx --package`, `ruff --fix`/`-o`/`format`, and `git diff/log/show --output`/`--exec-path`.
- **Impact:** Unauthorized package installation, arbitrary file overwrites bypassing `filesystem.py`, and preloaded script execution inside syntax checks.
- **Validation Procedure:** Tested blocked payloads (`python -m http.server`, `python -m pip`, `node -r ./evil.js`, `npm install`, `npx --package`, `ruff check --fix`, `ruff check -o out.txt`, `ruff format .`, `git diff --output=leak.txt`, `git --exec-path=/tmp`).
- **Remediation:** Enforced module allowlisting on `python -m`, blocked Node preload flags, restricted `npm` to `test`/`t`/`run <safe_script>`/`--version`, blocked `npx --package`, blocked mutating/output-writing `ruff` and `git` flags.
- **Regression Test:** `test_terminal_security_and_classification_bypass_attempts`

#### [WS5-HIGH-05] Unbounded Workspace Boundary (`workspace_dir.parent`), Unvalidated Review `project_id`, `browser.screenshot` Overwrite, and Config Mutation
- **Severity:** `high` | **Status:** `fixed`
- **Affected Component:** [orchestrator.py](file:///d:/orch/backend/app/api/routes/orchestrator.py#L440-L475), [executor.py](file:///d:/orch/backend/app/tools/executor.py#L57-L140), [tools.py](file:///d:/orch/backend/app/api/routes/tools.py#L105-L130), [command.py](file:///d:/orch/backend/app/api/routes/command.py#L80-L105), [scheduler.py](file:///d:/orch/backend/app/orchestrator/scheduler.py#L704-L775), [browser.py](file:///d:/orch/backend/app/tools/browser.py#L315-L360)
- **Attack Preconditions:** Caller passes traversal in `/orchestrator/reviews` `project_id`, sibling `project_repo_root` under `workspace_dir.parent`, drive-relative `D:foo`, `browser.screenshot` targeting `backend/*.py` or `config/settings.yaml`, or `fs.write_file` into `config/`.
- **Technical Explanation:** `run_code_review` resolved `workspace_dir / "projects" / request.project_id` without validating `project_id`; `executor.py`, `tools.py`, and `command.py` trusted `workspace_dir.parent`; `BrowserScreenshotTool` omitted `enforce_agent_write_scope` and image extension validation; `config_dir` could be targeted when operating on `project_root`.
- **Impact:** Arbitrary host directory inspection/test execution, sibling-directory access, overwrite of backend source or Violet `config/*.yaml`.
- **Validation Procedure:** Tested `project_id="../../outside"` on `/orchestrator/reviews`, sibling `project_repo_root`, `fs.write_file("config/settings.yaml")`, and `browser.screenshot(output_path="backend/app.py")`.
- **Remediation:** Enforced strict `project_id` regex + containment on `/orchestrator/reviews`; removed `workspace_dir.parent` trust from `executor.py`, `tools.py`, `command.py`, and `scheduler.py`; rejected drive-relative paths; protected `config_dir` in `executor.py`; enforced image suffixes + write-scope rules in `BrowserScreenshotTool`; validated `project_repo_root` in `submit_task` and `runtime.py`.
- **Regression Test:** `test_workspace_isolation_windows_paths_symlinks_config_and_limits`

---

### Medium

#### [WS5-MED-01] Path-Prefixed & Workspace-Local Binary Shadowing in `terminal.py`
- **Severity:** `medium` | **Status:** `fixed`
- **Affected Component:** [terminal.py](file:///d:/orch/backend/app/tools/terminal.py#L85-L115, #L320-L335)
- **Explanation:** `validate_command` only checked the basename of `argv[0]`, and `TerminalRunTool.run` accepted `shutil.which` results pointing inside workspace `cwd` (relevant on Windows where current directory precedes `PATH`).
- **Remediation:** Blocked path-prefixed `argv[0]` (except verified `sys.executable`), required non-`None` `shutil.which` result, and blocked resolved binaries inside `cwd_path`.
- **Regression Test:** `test_terminal_security_and_classification_bypass_attempts`

#### [WS5-MED-02] Quarantine Classification Bypass (`python evil.py -m pytest`, `node -c -r`, `git log --output`)
- **Severity:** `medium` | **Status:** `fixed`
- **Affected Component:** [terminal.py](file:///d:/orch/backend/app/tools/terminal.py#L220-L295)
- **Explanation:** `classify_terminal_command` checked `"-m" in args` anywhere after positional scripts, ignored preload flags in `node -c`, and treated `git log`/`show --output=...` as `safe_idempotent=True`.
- **Remediation:** Required `-m` to precede positional scripts, disallowed preload flags under `node -c`, and marked `--output` git commands non-idempotent.
- **Regression Test:** `test_terminal_security_and_classification_bypass_attempts`

#### [WS5-MED-03] Subprocess Env Secret Leakage & Missing Cancellation Cleanup in QA, Review & Git Wrappers
- **Severity:** `medium` | **Status:** `fixed`
- **Affected Component:** [qa_pipeline.py](file:///d:/orch/backend/app/orchestrator/qa_pipeline.py#L50-L78), [review_pipeline.py](file:///d:/orch/backend/app/orchestrator/review_pipeline.py#L270-L300), [git_ops.py](file:///d:/orch/backend/app/github/git_ops.py#L67-L98), [git_tools.py](file:///d:/orch/backend/app/tools/git_tools.py#L31-L55)
- **Explanation:** `_run_cmd` / `run_git` / `_run_git_ro` inherited full `os.environ` (including API keys/`GITHUB_TOKEN`) and omitted `CancelledError` process termination (`proc.kill()`).
- **Remediation:** Applied `_safe_subprocess_env()`, added `asyncio.CancelledError` `proc.kill()`, and applied `_redact_string` to outputs/errors.
- **Regression Test:** Verified across WS3 & WS5 suites.

#### [WS5-MED-04] Startup Quarantine `InvalidStateTransitionError` Crash on `PAUSED` Tasks
- **Severity:** `medium` | **Status:** `fixed`
- **Affected Component:** [state.py](file:///d:/orch/backend/app/orchestrator/state.py#L102-L112), [runtime.py](file:///d:/orch/backend/app/orchestrator/runtime.py#L480-L496)
- **Explanation:** `ALLOWED_TRANSITIONS[TaskState.PAUSED]` lacked `TaskState.WAITING_FOR_APPROVAL`, causing `TaskScheduler.start()` to crash when quarantining an unsettled tool call on a `PAUSED` task; `_run_single_tool` also failed to mark `CancelledError` as `uncertain`.
- **Remediation:** Added `TaskState.WAITING_FOR_APPROVAL` to `ALLOWED_TRANSITIONS[TaskState.PAUSED]` and handled `asyncio.CancelledError` cleanly in `_run_single_tool`.
- **Regression Test:** `test_terminal_security_and_classification_bypass_attempts`

#### [WS5-MED-05] Read-Only & GitHub Write Bypass via MCP Verb Blocklist & Missing Schema Validation
- **Severity:** `medium` | **Status:** `fixed`
- **Affected Component:** [mcp.py](file:///d:/orch/backend/app/tools/mcp.py#L285-L410)
- **Explanation:** `MCPProxyTool` relied on a partial mutating-verb substring blocklist (missing `close_*`, `comment_*`, `review_*`, etc.) and never validated `arguments` against `remote_input_schema` (`MCPProxyInput` accepted arbitrary dicts).
- **Remediation:** Replaced blocklist with explicit read-only prefix allowlist (`_READONLY_MCP_PREFIXES`, normalizing `-` to `_` for `query-docs` / `resolve-library-id`) and added `_validate_against_json_schema`.
- **Regression Test:** `test_llm_tool_validation_mcp_ssrf_and_github_write_guard`

#### [WS5-MED-06] Incomplete Secret Redaction Patterns & Unredacted Bus / Context / Provider Error Telemetry
- **Severity:** `medium` | **Status:** `fixed`
- **Affected Component:** [audit.py](file:///d:/orch/backend/app/tools/audit.py#L13-L55), [logging.py](file:///d:/orch/backend/app/core/logging.py#L1-L72), [logs.py](file:///d:/orch/backend/app/orchestrator/logs.py#L1-L65), [errors.py](file:///d:/orch/backend/app/models/errors.py#L6-L25), [base.py](file:///d:/orch/backend/app/models/providers/base.py#L130-L140), [ollama.py](file:///d:/orch/backend/app/models/ollama.py#L74-L115), [provider_manager.py](file:///d:/orch/backend/app/models/provider_manager.py#L315-L325), [gateway.py](file:///d:/orch/backend/app/models/gateway.py#L195-L220), [messaging.py](file:///d:/orch/backend/app/orchestrator/messaging.py#L114-L145), [context.py](file:///d:/orch/backend/app/orchestrator/context.py#L50-L140)
- **Explanation:** Shared regexes missed AWS `AKIA`/`ASIA`, PEM blocks, non-HTTP credentialed URIs (`postgres://user:pass@`), `Basic <b64>`, and `password=` key-value pairs; `MessageBus`, `SharedContextStore`, `ProviderError`, `ModelGateway`, and `ProviderManager` stored/propagated unredacted strings.
- **Remediation:** Unified expanded `_SECRET_PATTERNS` + `_SENSITIVE_KEY_SUBSTRINGS` (`private_key`, `credential`, `passwd`) in `audit.py` and wired redaction across logging, execution logs, provider errors, health cache, usage logs, `MessageBus.send`, `SharedContextStore`, and outbound prompts.
- **Regression Test:** `test_secret_redaction_across_logs_providers_bus_context_and_db`

#### [WS5-MED-07] Missing Prompt Injection Delimiters in `AgentRuntime` & `ChiefCoordinator`
- **Severity:** `medium` | **Status:** `fixed`
- **Affected Component:** [runtime.py](file:///d:/orch/backend/app/orchestrator/runtime.py#L940-L1025, #L1100-L1125), [coordinator.py](file:///d:/orch/backend/app/orchestrator/coordinator.py#L355-L385)
- **Explanation:** Shared context, incoming agent messages, tool results, and user history were concatenated directly into prompts without structural data delimiters.
- **Remediation:** Wrapped external/untrusted segments inside per-invocation nonce-tagged `<untrusted_data_{nonce}>` / `<untrusted_history_{nonce}>` tags with closing-tag escaping and explicit system instructions.
- **Regression Test:** `test_llm_tool_validation_mcp_ssrf_and_github_write_guard`

#### [WS5-MED-08] Missing Global HTTP Request Body Limit & Input Length Bounds
- **Severity:** `medium` | **Status:** `fixed`
- **Affected Component:** [main.py](file:///d:/orch/backend/app/main.py#L200-L220), [command.py](file:///d:/orch/backend/app/api/routes/command.py#L31-L65), [schemas.py](file:///d:/orch/backend/app/tools/schemas.py#L35-L47)
- **Explanation:** No ASGI payload size cap existed and request description/content fields were unbounded.
- **Remediation:** Added `request_size_limit_middleware` (`4 MiB` `413` enforcement) and `max_length` constraints on `ProjectCreateRequest`, `SendCommandMessageRequest`, and `ToolExecuteRequest`.
- **Regression Test:** `test_auth_fail_closed_cors_payload_limit_and_error_redaction`

#### [WS5-MED-09] Unbounded `fs.write_file` / `fs.read_file` Payloads
- **Severity:** `medium` | **Status:** `fixed`
- **Affected Component:** [filesystem.py](file:///d:/orch/backend/app/tools/filesystem.py#L28-L35, #L175-L185, #L250-L280)
- **Explanation:** `fs.write_file` and `fs.read_file` lacked byte size caps before buffering/writing.
- **Remediation:** Enforced `_MAX_WRITE_FILE_BYTES` (`2 MiB`) and `_MAX_READ_FILE_BYTES` (`5 MiB`) pre-stat check.
- **Regression Test:** `test_workspace_isolation_windows_paths_symlinks_config_and_limits`

#### [WS5-MED-10] Git Remote Name Leading-Hyphen Flag Injection
- **Severity:** `medium` | **Status:** `fixed`
- **Affected Component:** [git_ops.py](file:///d:/orch/backend/app/github/git_ops.py#L21, #L315-L385)
- **Explanation:** `_REMOTE_NAME_RE` allowed leading hyphens (`--force`, `-f`), and `ls-remote` / `push` omitted `--` end-of-options separation.
- **Remediation:** Prohibited leading hyphens in `_REMOTE_NAME_RE` + explicit `.startswith("-")` rejection, and added `--` before `remote` in `remote_branch_exists` and `push_branch`.
- **Regression Test:** `test_llm_tool_validation_mcp_ssrf_and_github_write_guard`

#### [WS5-MED-11] Unvalidated `org` Path Interpolation in `discover_repositories`
- **Severity:** `medium` | **Status:** `fixed`
- **Affected Component:** [engine.py](file:///d:/orch/backend/app/github/engine.py#L250-L265)
- **Explanation:** `org` was formatted directly into `/orgs/{org}/repos` without owner regex/traversal validation, allowing `/orgs/../user/emails/repos` requests with `GITHUB_TOKEN`.
- **Remediation:** Validated `org` via `self._api.validate_owner_repo(cleaned_org, "repo")` before path formatting.
- **Regression Test:** `test_llm_tool_validation_mcp_ssrf_and_github_write_guard`

#### [WS5-MED-12] Default SQLite DB Location Inside `workspace_dir` & Missing POSIX `0o600` Permissions
- **Severity:** `medium` | **Status:** `fixed`
- **Affected Component:** [config.py](file:///d:/orch/backend/app/core/config.py#L235-L240), [store.py](file:///d:/orch/backend/app/storage/store.py#L90-L105)
- **Explanation:** Default `db_path` lived at `workspace_dir / "violet_orchestrator.db"`, inside agent workspace trees accessible to allowlisted subprocesses; POSIX file mode defaulted to umask.
- **Remediation:** Relocated default `db_path` outside `workspace_dir` to `(workspace_dir.parent / "data" / "violet_orchestrator.db").resolve()` and applied POSIX `os.chmod(self._db_path, 0o600)`.
- **Regression Test:** `test_http_tool_self_approval_bypass_and_single_use_task_approvals`

---

### Low & Accepted Risk

| ID | Summary | Component | Status |
| :--- | :--- | :--- | :--- |
| **WS5-LOW-01** | `CORSMiddleware` registered before `api_token_auth_middleware`, causing `OPTIONS` preflight / `401` responses to omit CORS headers | [main.py](file:///d:/orch/backend/app/main.py#L255-L270) | **Fixed** (reordered middleware + exempted `OPTIONS`) |
| **WS5-LOW-02** | Malformed non-JSON-object `tool_calls` arguments from OpenAI/Ollama providers silently coerced to `{}` | [_openai_compat.py](file:///d:/orch/backend/app/models/providers/_openai_compat.py#L31-L48), [ollama.py](file:///d:/orch/backend/app/models/providers/ollama.py#L122-L215), [executor.py](file:///d:/orch/backend/app/tools/executor.py#L214-L220) | **Fixed** (sentinel rejected with `ToolValidationError`) |
| **WS5-LOW-03** | HTTP MCP client lacked URL scheme/metadata validation, explicit `follow_redirects=False`, and max response size cap; raw HTTP 400/502 error strings unredacted | [mcp.py](file:///d:/orch/backend/app/tools/mcp.py#L105-L165), [models.py](file:///d:/orch/backend/app/api/routes/models.py#L54-L66, #L185-L215), [github.py](file:///d:/orch/backend/app/api/routes/github.py#L51-L68) | **Initial controls fixed; HTTP MCP destination, DNS pinning, and proxy controls are strengthened and verified in Phase 12B (`PHASE12B_MCP_NETWORK_SECURITY.md`).** |
| **WS5-LOW-04** | Multi-version `rollback_migrations` to `< 3` dropped v6/v5/v4 before failing at v3; 4 `CommandSpaceStore` methods used manual `.commit()` without `with self._conn:` rollback scope | [migrations.py](file:///d:/orch/backend/app/storage/migrations.py#L495-L515), [store.py](file:///d:/orch/backend/app/storage/store.py#L105-L355) | **Fixed** (pre-validated all target rollbacks + `with self._conn:`) |
| **WS5-LOW-05** | `QAPipeline` `py_compile` target check lacked `is_relative_to(ws)`, and `paths_overlap` was case-sensitive on Windows | [qa_pipeline.py](file:///d:/orch/backend/app/orchestrator/qa_pipeline.py#L150-L162), [worktrees.py](file:///d:/orch/backend/app/orchestrator/worktrees.py#L45-L52) | **Fixed** |
| **WS5-LOW-06** | Single global `VIOLET_API_TOKEN` lacks per-user RBAC / project ownership scopes across operator endpoints | [main.py](file:///d:/orch/backend/app/main.py#L230-L265), [dependencies.py](file:///d:/orch/backend/app/api/dependencies.py) | **Accepted Risk** (Single-operator deployment model; direct `/tools/{id}/execute` self-approval closed server-side via `WS5-HIGH-02`) |

---

## Verified Hardened Controls & N/A Surfaces

- **No Dynamic Code Execution (`eval`/`exec`/`shell=True`):** Zero occurrences in `backend/app/`. Subprocesses strictly use `create_subprocess_exec` with argv arrays.
- **SQL Parameterization:** Every SQL query in `CommandSpaceStore` and Migrations v1–v6 binds caller values via `?` placeholders; dynamic `WHERE` builders append only fixed string literals.
- **GitHub Write Guard:** `security.github_write_enabled: false` verified in `config/settings.yaml` and enforced at runtime in `GitHubEngineeringEngine`, `ToolExecutor`, `PermissionEnforcer`, and `MCPProxyTool`.
- **N/A Attack Surfaces:** No file upload/download endpoints (`UploadFile` / `FileResponse`) and no inbound webhook endpoints exist in `backend/app/api/routes/*.py`.

---

## Verification Evidence

Recorded post-final-edit test and build verification results appear in the Workstream 5 final execution summary (`test_ws5_security_hardening.py`, WS1–WS4 targeted suites, full `backend/tests` suite, frontend `vitest run --run`, and frontend `tsc -b && vite build`).
