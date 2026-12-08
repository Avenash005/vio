"""Tool registry, permission-checked tool execution, audit logs, and MCP API endpoints."""

from __future__ import annotations

from fastapi import APIRouter, Depends, HTTPException, Query, status

from app.agents.registry import AgentRegistry
from app.api.dependencies import (
    get_agent_registry,
    get_app_settings,
    get_command_store,
    get_mcp_manager,
    get_tool_audit_store,
    get_tool_executor,
    get_tool_registry,
)
from app.core.config import AppSettings
from app.storage.store import CommandSpaceStore
from app.tools.audit import ToolAuditLogStore, _redact_string
from app.tools.errors import (
    ToolApprovalRequiredError,
    ToolError,
    ToolNotFoundError,
    ToolPermissionDeniedError,
    ToolTimeoutError,
    ToolValidationError,
)
from app.tools.executor import ToolExecutor
from app.tools.mcp import MCPManager
from app.tools.registry import ToolRegistry
from app.tools.schemas import (
    MCPDiscoverResponse,
    MCPServerListResponse,
    ToolAuditListResponse,
    ToolExecuteRequest,
    ToolExecutionResult,
    ToolListResponse,
    ToolMetadata,
)

router = APIRouter(prefix="/tools", tags=["tools"])
mcp_router = APIRouter(prefix="/mcp", tags=["mcp"])


@router.get("", response_model=ToolListResponse, summary="List registered tools")
def list_tools(
    agent_id: str | None = Query(default=None, description="Filter to tools permitted for agent"),
    category: str | None = Query(default=None, description="Optional tool category filter"),
    tool_registry: ToolRegistry = Depends(get_tool_registry),
    agent_registry: AgentRegistry = Depends(get_agent_registry),
) -> ToolListResponse:
    if agent_id is not None:
        agent = agent_registry.get_agent(agent_id)
        if agent is None:
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND, detail=f"Agent '{agent_id}' not found"
            )
        tools = tool_registry.list_tools_for_agent(agent, category=category)
    else:
        tools = tool_registry.list_tools(category=category)
    return ToolListResponse(count=len(tools), tools=tools)


@router.get(
    "/audit/logs",
    response_model=ToolAuditListResponse,
    summary="Query tool execution audit logs",
)
async def list_tool_audit_logs(
    tool_id: str | None = Query(default=None),
    agent_id: str | None = Query(default=None),
    task_id: str | None = Query(default=None),
    status_filter: str | None = Query(default=None, alias="status"),
    limit: int = Query(default=200, ge=1, le=2000),
    audit_store: ToolAuditLogStore = Depends(get_tool_audit_store),
) -> ToolAuditListResponse:
    logs = await audit_store.list_logs(
        tool_id=tool_id,
        agent_id=agent_id,
        task_id=task_id,
        status=status_filter,
        limit=limit,
    )
    return ToolAuditListResponse(count=len(logs), logs=logs)


@router.get("/{tool_id}", response_model=ToolMetadata, summary="Get tool schema and metadata")
def get_tool(
    tool_id: str,
    tool_registry: ToolRegistry = Depends(get_tool_registry),
) -> ToolMetadata:
    tool = tool_registry.get(tool_id)
    if tool is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND, detail=f"Tool '{tool_id}' not found"
        )
    return tool.to_metadata()


@router.post(
    "/{tool_id}/execute",
    response_model=ToolExecutionResult,
    summary="Execute a tool with agent permission checks and audit logging",
)
async def execute_tool(
    tool_id: str,
    request: ToolExecuteRequest,
    executor: ToolExecutor = Depends(get_tool_executor),
    settings: AppSettings = Depends(get_app_settings),
    command_store: CommandSpaceStore = Depends(get_command_store),
) -> ToolExecutionResult:
    from pathlib import Path

    for label, raw_dir in (
        ("project_repo_root", request.project_repo_root),
        ("working_dir", request.working_dir),
    ):
        if not raw_dir:
            continue
        cleaned_dir = raw_dir.strip()
        if "\x00" in cleaned_dir or cleaned_dir.startswith(("\\\\", "//")):
            raise HTTPException(
                status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
                detail=f"Invalid {label}: null bytes or UNC paths are not permitted",
            )
        if len(cleaned_dir) >= 2 and cleaned_dir[1] == ":" and not Path(cleaned_dir).is_absolute():
            raise HTTPException(
                status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
                detail=f"Drive-relative {label} is not permitted",
            )
        cand = Path(cleaned_dir).resolve()
        if not (
            cand.is_relative_to(settings.project_root.resolve())
            or cand.is_relative_to(settings.workspace_dir.resolve())
        ):
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail=f"{label} is outside permitted workspace boundaries",
            )

    # Never trust client-supplied self-approvals on the HTTP execution endpoint;
    # resolve only server-side approved actions from approval_records when task_id/approval_id is provided.
    verified_actions: list[str] = []
    matched_approval_ids: list[str] = []
    if request.approval_id:
        rec = await command_store.get_approval_record(request.approval_id)
        if rec is not None and rec.get("status") == "approved":
            task_ok = (request.task_id is None) or (rec.get("task_id") == request.task_id)
            req_by = rec.get("requested_by")
            agent_ok = (not req_by) or (req_by == request.agent_id)
            if task_ok and agent_ok:
                matched_approval_ids.append(str(rec["id"]))
                for act in str(rec.get("action") or "").split(","):
                    act_s = act.strip()
                    if act_s and act_s not in verified_actions:
                        verified_actions.append(act_s)
    elif request.task_id:
        records = await command_store.list_approval_records(
            task_id=request.task_id,
            status="approved",
            limit=50,
        )
        for rec in records:
            req_by = rec.get("requested_by")
            if req_by and req_by != request.agent_id:
                continue
            matched_approval_ids.append(str(rec["id"]))
            raw_act = str(rec.get("action") or "")
            for act in raw_act.split(","):
                act_s = act.strip()
                if act_s and act_s not in verified_actions:
                    verified_actions.append(act_s)

    sanitized_request = request.model_copy(update={"approved_actions": verified_actions})
    try:
        result = await executor.execute(tool_id, sanitized_request)
        if matched_approval_ids and (
            (tool := executor._tool_registry.get(tool_id)) is not None
            and (tool.requires_approval or tool.destructive or tool.approval_action)
        ):
            for aid in matched_approval_ids:
                await command_store.consume_approval_record(aid)
        return result
    except ToolNotFoundError as exc:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=_redact_string(str(exc))) from exc
    except ToolPermissionDeniedError as exc:
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail=_redact_string(str(exc))) from exc
    except ToolApprovalRequiredError as exc:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail={"message": _redact_string(str(exc)), "approval_action": exc.approval_action},
        ) from exc
    except ToolValidationError as exc:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_CONTENT, detail=_redact_string(str(exc))
        ) from exc
    except ToolTimeoutError as exc:
        raise HTTPException(status_code=status.HTTP_504_GATEWAY_TIMEOUT, detail=_redact_string(str(exc))) from exc
    except ToolError as exc:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=_redact_string(str(exc))) from exc


@mcp_router.get("/servers", response_model=MCPServerListResponse, summary="List MCP servers")
def list_mcp_servers(
    mcp_manager: MCPManager = Depends(get_mcp_manager),
) -> MCPServerListResponse:
    return mcp_manager.list_servers()


@mcp_router.post(
    "/servers/{server_id}/discover",
    response_model=MCPDiscoverResponse,
    summary="Discover and register tools from an MCP server",
)
async def discover_mcp_server(
    server_id: str,
    mcp_manager: MCPManager = Depends(get_mcp_manager),
) -> MCPDiscoverResponse:
    try:
        return await mcp_manager.discover_server(server_id)
    except KeyError as exc:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=str(exc)) from exc
