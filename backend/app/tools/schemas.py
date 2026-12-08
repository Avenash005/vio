"""Pydantic schemas for extensible tools, tool execution, audit logs, and MCP servers."""

from __future__ import annotations

from typing import Any, Literal

from pydantic import BaseModel, Field


class ToolMetadata(BaseModel):
    """Public descriptor and JSON schemas for a registered tool."""

    id: str = Field(min_length=1)
    name: str = Field(min_length=1)
    category: Literal["filesystem", "terminal", "browser", "git", "github", "mcp", "qa"]
    description: str = Field(min_length=1)
    input_schema: dict[str, Any]
    output_schema: dict[str, Any]
    required_permissions: list[str] = Field(default_factory=list)
    allowed_agent_ids: list[str] | None = None
    destructive: bool = False
    requires_approval: bool = False
    approval_action: str | None = None
    timeout_seconds: float = Field(default=30.0, gt=0.1, le=600.0)
    source: str = "builtin"


class ToolListResponse(BaseModel):
    """API response listing registered tools."""

    count: int = Field(ge=0)
    tools: list[ToolMetadata]


class ToolExecuteRequest(BaseModel):
    """API payload to invoke a registered tool under an agent's permissions."""

    agent_id: str = Field(min_length=1, max_length=80)
    arguments: dict[str, Any] = Field(default_factory=dict)
    task_id: str | None = Field(default=None, max_length=80)
    project_id: str | None = Field(default=None, max_length=80)
    project_repo_root: str | None = Field(default=None, max_length=500)
    approved_actions: list[str] = Field(default_factory=list, max_length=32)
    approval_id: str | None = Field(default=None, max_length=80)
    timeout_seconds: float | None = Field(default=None, gt=0.1, le=600.0)
    working_dir: str | None = Field(default=None, max_length=500)


class ToolExecutionContext(BaseModel):
    """Runtime execution context passed into a tool handler."""

    agent_id: str
    task_id: str | None = None
    project_id: str | None = None
    workspace_root: str
    repo_root: str
    agent_permissions: list[str] = Field(default_factory=list)


class ToolExecutionResult(BaseModel):
    """Normalized outcome of a tool invocation."""

    tool_id: str
    agent_id: str
    task_id: str | None = None
    success: bool
    output: dict[str, Any] = Field(default_factory=dict)
    duration_ms: float = Field(ge=0.0)
    audit_id: str


class ToolAuditEntry(BaseModel):
    """Immutable audit record for every tool execution attempt."""

    id: str
    timestamp_utc: str
    tool_id: str
    agent_id: str
    task_id: str | None = None
    status: Literal["succeeded", "denied", "approval_required", "timeout", "failed"]
    duration_ms: float = Field(ge=0.0)
    arguments: dict[str, Any] = Field(default_factory=dict)
    error: str | None = None


class ToolAuditListResponse(BaseModel):
    """API response for tool audit logs."""

    count: int = Field(ge=0)
    logs: list[ToolAuditEntry]


class MCPServerConfig(BaseModel):
    """Declarative configuration for an MCP server in config/mcp.yaml."""

    id: str = Field(min_length=1)
    name: str = Field(min_length=1)
    transport: Literal["stdio", "http", "in_memory"] = "stdio"
    command: str | None = None
    args: list[str] = Field(default_factory=list)
    url: str | None = None
    enabled: bool = True
    read_only: bool = True
    requires_approval: bool = False
    allowed_agents: list[str] | None = None
    required_env: list[str] = Field(default_factory=list)
    description: str = ""


class MCPServerStatus(BaseModel):
    """Runtime status of a configured MCP server."""

    id: str
    name: str
    transport: Literal["stdio", "http", "in_memory"]
    enabled: bool
    read_only: bool
    requires_approval: bool
    connected: bool
    discovered_tools: list[str] = Field(default_factory=list)
    missing_env: list[str] = Field(default_factory=list)
    error: str | None = None


class MCPServerListResponse(BaseModel):
    """API response listing configured MCP servers."""

    count: int = Field(ge=0)
    servers: list[MCPServerStatus]


class MCPDiscoverResponse(BaseModel):
    """API response after discovering tools on an MCP server."""

    server_id: str
    connected: bool
    registered_tool_ids: list[str] = Field(default_factory=list)
    error: str | None = None
