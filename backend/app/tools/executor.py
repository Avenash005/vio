"""Permission-enforcing, timeout-bounded, audited tool execution gateway."""

from __future__ import annotations

import asyncio
import re
import time
from pathlib import Path
from typing import Any

from pydantic import BaseModel, ValidationError

from app.agents.registry import AgentRegistry
from app.core.config import AppSettings
from app.tools.audit import ToolAuditLogStore, sanitize_audit_value
from app.tools.errors import (
    ToolApprovalRequiredError,
    ToolError,
    ToolExecutionError,
    ToolNotFoundError,
    ToolPermissionDeniedError,
    ToolTimeoutError,
    ToolValidationError,
)
from app.tools.mcp import MCPProxyInput
from app.tools.registry import ToolRegistry, agent_can_access_tool
from app.tools.schemas import ToolExecuteRequest, ToolExecutionContext, ToolExecutionResult


_SAFE_PROJECT_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,63}$")


def _validate_project_id(project_id: str | None) -> str | None:
    if project_id is None:
        return None
    cleaned = project_id.strip()
    if not cleaned or ".." in cleaned or not _SAFE_PROJECT_ID_RE.match(cleaned):
        raise ToolValidationError(f"Invalid project_id '{project_id}'")
    return cleaned


class ToolExecutor:
    """Executes registered tools with least-privilege permissions, approvals, and auditing."""

    def __init__(
        self,
        settings: AppSettings,
        agent_registry: AgentRegistry,
        tool_registry: ToolRegistry,
        audit_store: ToolAuditLogStore,
    ) -> None:
        self._settings = settings
        self._agent_registry = agent_registry
        self._tool_registry = tool_registry
        self._audit_store = audit_store

    def _validate_repo_root(self, project_repo_root: str | None) -> Path:
        default_root = self._settings.project_root.resolve()
        if not project_repo_root:
            return default_root
        cleaned = project_repo_root.strip()
        if "\x00" in cleaned or cleaned.startswith(("\\\\", "//")):
            raise ToolValidationError(f"Invalid repository root '{project_repo_root}'")
        if len(cleaned) >= 2 and cleaned[1] == ":" and not Path(cleaned).is_absolute():
            raise ToolValidationError(f"Drive-relative repository root '{project_repo_root}' is forbidden")
        candidate = Path(cleaned).resolve()
        # Reject filesystem roots and OS directories outright.
        if candidate == candidate.parent or str(candidate).lower().startswith(("c:\\windows", "/etc", "/usr", "/bin")):
            raise ToolPermissionDeniedError(f"Forbidden repository root '{project_repo_root}'")
        workspace_dir = self._settings.workspace_dir.resolve()
        if not (
            candidate.is_relative_to(default_root)
            or candidate.is_relative_to(workspace_dir)
        ):
            raise ToolPermissionDeniedError(
                f"Repository root '{project_repo_root}' is outside permitted boundaries"
            )
        return candidate

    def _resolve_working_dir(
        self,
        tool_category: str,
        destructive: bool,
        tool_id: str,
        requested_dir: str | None,
        *,
        project_id: str | None = None,
        project_repo_root: str | None = None,
    ) -> tuple[Path, Path]:
        safe_project_id = _validate_project_id(project_id)
        default_root = self._settings.project_root.resolve()
        repo_root = self._validate_repo_root(project_repo_root)
        workspace_dir = self._settings.workspace_dir.resolve()
        projects_root = (workspace_dir / "projects").resolve()
        allowed_project_ws = (projects_root / safe_project_id).resolve() if safe_project_id else None

        if requested_dir is not None:
            cleaned_req = requested_dir.strip()
            if "\x00" in cleaned_req or cleaned_req.startswith(("\\\\", "//")):
                raise ToolValidationError(f"Invalid working directory '{requested_dir}'")
            if len(cleaned_req) >= 2 and cleaned_req[1] == ":" and not Path(cleaned_req).is_absolute():
                raise ToolValidationError(f"Drive-relative working directory '{requested_dir}' is forbidden")
            candidate = Path(cleaned_req).resolve()
            if safe_project_id is not None and allowed_project_ws is not None:
                # Strict cross-project boundary: never allow entering another project's workspace
                if candidate.is_relative_to(projects_root) and not candidate.is_relative_to(
                    allowed_project_ws
                ):
                    raise ToolPermissionDeniedError(
                        f"Cross-project workspace access denied for project '{safe_project_id}'"
                    )
                if not (
                    candidate.is_relative_to(allowed_project_ws)
                    or candidate.is_relative_to(repo_root)
                ):
                    raise ToolValidationError(
                        f"Working directory '{requested_dir}' is outside permitted repository/workspace for project '{safe_project_id}'"
                    )
                if candidate == default_root and allowed_project_ws.exists() and (
                    tool_id in ("fs.write_file", "fs.delete_file", "browser.screenshot") or destructive
                ):
                    raise ToolPermissionDeniedError(
                        f"Project-scoped write '{tool_id}' cannot target host repository root directly"
                    )
                return candidate, repo_root

            if not (candidate.is_relative_to(workspace_dir) or candidate.is_relative_to(repo_root)):
                raise ToolValidationError(
                    f"Working directory '{requested_dir}' is outside permitted repository/workspace"
                )
            return candidate, repo_root

        if safe_project_id is not None and allowed_project_ws is not None:
            if tool_id in ("fs.write_file", "fs.delete_file", "browser.screenshot") or destructive:
                allowed_project_ws.mkdir(parents=True, exist_ok=True)
                return allowed_project_ws, repo_root
            if allowed_project_ws.exists():
                return allowed_project_ws, repo_root
            return repo_root, repo_root

        if tool_id in ("fs.write_file", "fs.delete_file", "browser.screenshot") or destructive:
            workspace_dir.mkdir(parents=True, exist_ok=True)
            return workspace_dir, repo_root
        return repo_root, repo_root

    async def execute(self, tool_id: str, request: ToolExecuteRequest) -> ToolExecutionResult:
        """Validate permissions, approvals, schema, and timeout, then execute and audit."""
        start = time.perf_counter()
        tool = self._tool_registry.get(tool_id)
        if tool is None:
            raise ToolNotFoundError(f"Tool '{tool_id}' is not registered")

        agent = self._agent_registry.get_agent(request.agent_id)
        if agent is None:
            await self._audit_store.record(
                tool_id=tool_id,
                agent_id=request.agent_id,
                task_id=request.task_id,
                status="denied",
                duration_ms=0.0,
                arguments=request.arguments,
                error=f"Unknown agent '{request.agent_id}'",
            )
            raise ToolPermissionDeniedError(f"Unknown agent '{request.agent_id}'")

        if not agent_can_access_tool(agent, tool):
            msg = f"Agent '{agent.id}' is not permitted to use tool '{tool_id}'"
            await self._audit_store.record(
                tool_id=tool_id,
                agent_id=agent.id,
                task_id=request.task_id,
                status="denied",
                duration_ms=(time.perf_counter() - start) * 1000.0,
                arguments=request.arguments,
                error=msg,
            )
            raise ToolPermissionDeniedError(msg)

        if (
            (tool.id.startswith("github.") or tool.id == "git.push_branch")
            and tool.requires_approval
            and not self._settings.security.github_write_enabled
        ):
            msg = f"GitHub write tool '{tool_id}' blocked: github_write_enabled is False"
            await self._audit_store.record(
                tool_id=tool_id,
                agent_id=agent.id,
                task_id=request.task_id,
                status="denied",
                duration_ms=(time.perf_counter() - start) * 1000.0,
                arguments=request.arguments,
                error=msg,
            )
            raise ToolPermissionDeniedError(msg)

        approval_action = tool.approval_action or ("delete_files" if tool.destructive else None)
        approval_gates = set(agent.approval_required_for) | set(
            self._settings.security.require_approval_for
        )
        needs_approval = tool.requires_approval or tool.destructive or (
            approval_action is not None and approval_action in approval_gates
        )
        if needs_approval:
            gate_key = approval_action or tool.id
            if gate_key not in set(request.approved_actions):
                msg = f"Explicit approval required for '{gate_key}' before running '{tool_id}'"
                await self._audit_store.record(
                    tool_id=tool_id,
                    agent_id=agent.id,
                    task_id=request.task_id,
                    status="approval_required",
                    duration_ms=(time.perf_counter() - start) * 1000.0,
                    arguments=request.arguments,
                    error=msg,
                )
                raise ToolApprovalRequiredError(msg, approval_action=gate_key)

        try:
            raw_args = request.arguments
            if not isinstance(raw_args, dict):
                raise ToolValidationError(f"Tool '{tool_id}' arguments must be a JSON object")
            if "__malformed_arguments_error__" in raw_args:
                raise ToolValidationError(str(raw_args["__malformed_arguments_error__"]))
            if tool.input_model is MCPProxyInput and "arguments" not in raw_args:
                raw_args = {"arguments": raw_args}
            validated = tool.input_model.model_validate(raw_args)
            working_dir, effective_repo_root = self._resolve_working_dir(
                tool.category,
                tool.destructive,
                tool.id,
                request.working_dir,
                project_id=request.project_id,
                project_repo_root=request.project_repo_root,
            )
            if (
                raw_val := (
                    raw_args.get("output_path")
                    if tool_id == "browser.screenshot"
                    else raw_args.get("path")
                    if tool_id in ("fs.write_file", "fs.delete_file")
                    else None
                )
            ):
                # Protect Violet's own YAML configuration files when operating against project_root
                cfg_dir = self._settings.config_dir.resolve()
                cand_cfg = (working_dir / str(raw_val)).resolve()
                if cand_cfg.is_relative_to(cfg_dir):
                    raise ToolPermissionDeniedError(
                        f"Direct modification of configuration directory '{cfg_dir.name}/' is forbidden"
                    )
            # Prevent relative target arguments from crossing into another project's workspace
            if request.project_id is not None:
                safe_pid = _validate_project_id(request.project_id)
                assert safe_pid is not None
                projects_root = (self._settings.workspace_dir / "projects").resolve()
                allowed_proj = (projects_root / safe_pid).resolve()
                for arg_key in ("path", "cwd", "output_path"):
                    raw_val = raw_args.get(arg_key)
                    if isinstance(raw_val, str) and raw_val.strip():
                        raw_path_target = (working_dir / raw_val).resolve()
                        if raw_path_target.is_relative_to(projects_root) and not raw_path_target.is_relative_to(allowed_proj):
                            raise ToolPermissionDeniedError(
                                f"Cross-project file access denied for project '{safe_pid}'"
                            )
        except ValidationError as exc:
            msg = f"Invalid arguments for '{tool_id}': {exc}"
            await self._audit_store.record(
                tool_id=tool_id,
                agent_id=agent.id,
                task_id=request.task_id,
                status="failed",
                duration_ms=(time.perf_counter() - start) * 1000.0,
                arguments=request.arguments,
                error=msg,
            )
            raise ToolValidationError(msg) from exc
        except ToolError as exc:
            await self._audit_store.record(
                tool_id=tool_id,
                agent_id=agent.id,
                task_id=request.task_id,
                status="failed",
                duration_ms=(time.perf_counter() - start) * 1000.0,
                arguments=request.arguments,
                error=str(exc),
            )
            raise

        context = ToolExecutionContext(
            agent_id=agent.id,
            task_id=request.task_id,
            project_id=request.project_id,
            workspace_root=str(working_dir),
            repo_root=str(effective_repo_root),
            agent_permissions=list(agent.permissions),
        )
        timeout = request.timeout_seconds or tool.default_timeout_seconds

        try:
            raw_out = await asyncio.wait_for(tool.run(validated, context), timeout=timeout)
            raw_dict = raw_out.model_dump() if isinstance(raw_out, BaseModel) else dict(raw_out)
            output_dict = sanitize_audit_value(raw_dict)
        except (TimeoutError, ToolTimeoutError) as exc:
            duration = (time.perf_counter() - start) * 1000.0
            msg = f"Tool '{tool_id}' timed out after {timeout}s"
            await self._audit_store.record(
                tool_id=tool_id,
                agent_id=agent.id,
                task_id=request.task_id,
                status="timeout",
                duration_ms=duration,
                arguments=request.arguments,
                error=msg,
            )
            raise ToolTimeoutError(msg) from exc
        except ToolPermissionDeniedError as exc:
            duration = (time.perf_counter() - start) * 1000.0
            await self._audit_store.record(
                tool_id=tool_id,
                agent_id=agent.id,
                task_id=request.task_id,
                status="denied",
                duration_ms=duration,
                arguments=request.arguments,
                error=str(exc),
            )
            raise
        except ToolError as exc:
            duration = (time.perf_counter() - start) * 1000.0
            await self._audit_store.record(
                tool_id=tool_id,
                agent_id=agent.id,
                task_id=request.task_id,
                status="failed",
                duration_ms=duration,
                arguments=request.arguments,
                error=str(exc),
            )
            raise
        except Exception as exc:
            duration = (time.perf_counter() - start) * 1000.0
            await self._audit_store.record(
                tool_id=tool_id,
                agent_id=agent.id,
                task_id=request.task_id,
                status="failed",
                duration_ms=duration,
                arguments=request.arguments,
                error=str(exc),
            )
            raise ToolExecutionError(f"Tool '{tool_id}' failed: {exc}") from exc

        duration = (time.perf_counter() - start) * 1000.0
        audit_entry = await self._audit_store.record(
            tool_id=tool_id,
            agent_id=agent.id,
            task_id=request.task_id,
            status="succeeded",
            duration_ms=duration,
            arguments=request.arguments,
            category=tool.category,
            requires_approval=needs_approval,
            output=output_dict,
        )
        return ToolExecutionResult(
            tool_id=tool_id,
            agent_id=agent.id,
            task_id=request.task_id,
            success=True,
            output=output_dict,
            duration_ms=round(duration, 2),
            audit_id=audit_entry.id,
        )
