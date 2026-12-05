# Phase 4 — Tool Execution & MCP Integration

## Overview

Phase 4 adds a permission-enforced, audited tool execution layer and Model Context Protocol (MCP) bridge integrated directly into `AgentRuntime` and `TaskScheduler`.

## Implemented Components

- **Extensible Registry (`backend/app/tools/registry.py`, `base.py`, `schemas.py`):** Defines typed `BaseTool` contracts with Pydantic JSON input/output schemas, permission requirements, optional role allowlists (`allowed_agent_ids`), destructive/approval flags, and per-agent filtering (`list_tools_for_agent`).
- **Workspace-Restricted Filesystem Tools (`backend/app/tools/filesystem.py`):** `fs.read_file`, `fs.list_dir`, `fs.write_file`, and `fs.delete_file` strictly enforce workspace root containment, block traversal/`..`/`.env`/`.git`/`*.key`, enforce role-scoped write paths (`frontend/`, `backend/`, `tests/`, `migrations/`, `docs/`), and require approval for `fs.delete_file`.
- **Validated Terminal Execution (`backend/app/tools/terminal.py`):** `terminal.run` parses commands with `shlex.split`, rejects shell metacharacters and blocked binaries, uses `create_subprocess_exec` (`shell=False`), enforces timeouts, and redacts secrets in stdout/stderr.
- **Playwright Browser Automation (`backend/app/tools/browser.py`):** `browser.navigate`, `browser.extract_text`, `browser.click`, and `browser.screenshot` restricted to `qa_engineer`, `frontend_engineer`, and `ui_ux_designer` with HTTP/HTTPS URL validation and workspace-bounded screenshots.
- **Read-Only Git & GitHub Tools (`backend/app/tools/git_tools.py`):** `git.status`, `git.diff`, `git.log` plus read-only `github.get_repo`, `github.list_branches`, and `github.list_pull_requests`. GitHub write operations remain disabled.
- **MCP Integration (`backend/app/tools/mcp.py`, `config/mcp.yaml`):** JSON-RPC 2.0 `in_memory`, `http`, and `stdio` transports, an in-process `VioletLocalMCPServer`, and `MCPManager` bridging external/built-in MCP tools into `ToolRegistry` as `mcp.<server_id>.<tool>`.
- **Permission, Approval, & Audit Gateway (`backend/app/tools/executor.py`, `audit.py`):** Enforces least-privilege checks, approval gates (`ToolApprovalRequiredError` -> pauses scheduled tasks in `WAITING_FOR_APPROVAL`), `asyncio.wait_for` timeouts, and secret-redacted `ToolAuditLogStore` entries.
