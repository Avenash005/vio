"""MCP (Model Context Protocol) JSON-RPC 2.0 client, built-in server, and tool bridge."""

from __future__ import annotations

import asyncio
import json
import os
import shutil
from abc import ABC, abstractmethod
from pathlib import Path
from typing import Any
from urllib.parse import urlparse

import httpx
from pydantic import BaseModel, Field

from app.core.config import CredentialResolver, load_yaml_file
from app.tools.base import BaseTool
from app.tools.errors import ToolExecutionError, ToolPermissionDeniedError, ToolValidationError
from app.tools.registry import ToolRegistry
from app.tools.schemas import (
    MCPDiscoverResponse,
    MCPServerConfig,
    MCPServerListResponse,
    MCPServerStatus,
    ToolExecutionContext,
)


class _McpYamlPayload(BaseModel):
    servers: list[MCPServerConfig] = Field(default_factory=list)


class MCPTransport(ABC):
    """Abstract JSON-RPC 2.0 transport for MCP servers."""

    @abstractmethod
    async def request(self, method: str, params: dict[str, Any] | None = None) -> Any:
        """Send a JSON-RPC 2.0 request and return the result payload."""


class VioletLocalMCPServer(MCPTransport):
    """In-process read-only MCP server implementing JSON-RPC 2.0 protocol methods."""

    def __init__(self, project_root: Path) -> None:
        self._project_root = project_root.resolve()

    async def request(self, method: str, params: dict[str, Any] | None = None) -> Any:
        p = params or {}
        if method == "initialize":
            return {
                "protocolVersion": "2024-11-05",
                "serverInfo": {"name": "violet-builtin-mcp", "version": "0.4.0"},
                "capabilities": {"tools": {}},
            }
        if method == "tools/list":
            return {
                "tools": [
                    {
                        "name": "workspace_summary",
                        "description": "Return top-level directory names in the Violet Orchestrator workspace.",
                        "inputSchema": {
                            "type": "object",
                            "properties": {},
                            "additionalProperties": False,
                        },
                    },
                    {
                        "name": "ping",
                        "description": "Verify MCP JSON-RPC 2.0 roundtrip connectivity.",
                        "inputSchema": {
                            "type": "object",
                            "properties": {"echo": {"type": "string"}},
                        },
                    },
                ]
            }
        if method == "tools/call":
            tool_name = str(p.get("name", ""))
            args = p.get("arguments") or {}
            if tool_name == "ping":
                return {
                    "content": [
                        {"type": "text", "text": f"pong:{args.get('echo', 'ok')}"}
                    ],
                    "isError": False,
                }
            if tool_name == "workspace_summary":
                dirs = sorted(
                    item.name
                    for item in self._project_root.iterdir()
                    if item.is_dir() and not item.name.startswith(".")
                )
                return {
                    "content": [{"type": "text", "text": json.dumps({"directories": dirs})}],
                    "isError": False,
                }
            raise ToolExecutionError(f"Unknown built-in MCP tool '{tool_name}'")
        raise ToolExecutionError(f"Unsupported MCP JSON-RPC method '{method}'")


_MAX_MCP_HTTP_RESPONSE_BYTES = 2 * 1024 * 1024  # 2 MiB


def _validate_mcp_http_url(raw_url: str) -> str:
    cleaned = raw_url.strip()
    parsed = urlparse(cleaned)
    if parsed.scheme.lower() not in {"http", "https"} or not parsed.netloc:
        raise ToolValidationError(f"Invalid MCP HTTP URL scheme/host: '{raw_url}'")
    if parsed.username is not None or parsed.password is not None:
        raise ToolValidationError("Embedded credentials in MCP URL are forbidden")
    host = (parsed.hostname or "").lower()
    if host in {"169.254.169.254", "169.254.170.2", "metadata.google.internal", "metadata.goog"}:
        raise ToolValidationError(f"Access to metadata host '{host}' in MCP URL is forbidden")
    return cleaned


class HttpMCPTransport(MCPTransport):
    """HTTP JSON-RPC 2.0 MCP client transport."""

    def __init__(
        self,
        url: str,
        *,
        timeout_seconds: float = 15.0,
        transport: httpx.AsyncBaseTransport | None = None,
    ) -> None:
        self._url = _validate_mcp_http_url(url)
        self._timeout_seconds = timeout_seconds
        self._transport = transport
        self._seq = 0

    async def request(self, method: str, params: dict[str, Any] | None = None) -> Any:
        self._seq += 1
        payload = {
            "jsonrpc": "2.0",
            "id": self._seq,
            "method": method,
            "params": params or {},
        }
        kwargs: dict[str, Any] = {
            "timeout": self._timeout_seconds,
            "follow_redirects": False,
        }
        if self._transport is not None:
            kwargs["transport"] = self._transport

        try:
            async with httpx.AsyncClient(**kwargs) as client:
                resp = await client.post(
                    self._url,
                    json=payload,
                    headers={"Content-Type": "application/json", "Accept": "application/json"},
                )
                if len(resp.content) > _MAX_MCP_HTTP_RESPONSE_BYTES:
                    raise ToolExecutionError("MCP HTTP response exceeds maximum allowed size (2 MiB)")
                if resp.status_code >= 400:
                    raise ToolExecutionError(f"MCP HTTP {resp.status_code}: {resp.text[:200]}")
                data = resp.json()
        except httpx.RequestError as exc:
            raise ToolExecutionError(f"MCP HTTP connection failed: {exc}") from exc

        if not isinstance(data, dict):
            raise ToolExecutionError("Invalid MCP JSON-RPC response")
        if "error" in data and data["error"] is not None:
            raise ToolExecutionError(f"MCP error: {data['error']}")
        return data.get("result")


_SAFE_MCP_ENV_KEYS = frozenset(
    {
        "PATH",
        "PATHEXT",
        "SYSTEMROOT",
        "COMSPEC",
        "WINDIR",
        "TEMP",
        "TMP",
        "HOME",
        "USERPROFILE",
        "HOMEDRIVE",
        "HOMEPATH",
        "APPDATA",
        "LOCALAPPDATA",
        "PROGRAMDATA",
        "NODE_PATH",
        "VIRTUAL_ENV",
    }
)


class StdioMCPTransport(MCPTransport):
    """Subprocess stdio JSON-RPC 2.0 MCP client transport (single-session request)."""

    def __init__(
        self,
        command: str,
        args: list[str],
        *,
        cwd: Path,
        env_overrides: dict[str, str] | None = None,
        timeout_seconds: float = 15.0,
    ) -> None:
        self._command = command
        self._args = args
        self._cwd = cwd
        self._env_overrides = env_overrides or {}
        self._timeout_seconds = timeout_seconds

    async def request(self, method: str, params: dict[str, Any] | None = None) -> Any:
        exe = shutil.which(self._command)
        if exe is None:
            raise ToolExecutionError(f"MCP executable '{self._command}' not found on PATH")

        # Never leak unrelated host API keys/tokens into external MCP stdio processes.
        env = {k: v for k, v in os.environ.items() if k.upper() in _SAFE_MCP_ENV_KEYS}
        env.update(self._env_overrides)
        proc = await asyncio.create_subprocess_exec(
            exe,
            *self._args,
            cwd=str(self._cwd),
            env=env,
            stdin=asyncio.subprocess.PIPE,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
        )
        try:
            init_req = json.dumps(
                {
                    "jsonrpc": "2.0",
                    "id": 1,
                    "method": "initialize",
                    "params": {
                        "protocolVersion": "2024-11-05",
                        "capabilities": {},
                        "clientInfo": {"name": "violet-orchestrator", "version": "0.6.0"},
                    },
                }
            )
            init_notif = json.dumps(
                {"jsonrpc": "2.0", "method": "notifications/initialized", "params": {}}
            )
            call_req = json.dumps(
                {"jsonrpc": "2.0", "id": 2, "method": method, "params": params or {}}
            )
            stdin_bytes = f"{init_req}\n{init_notif}\n{call_req}\n".encode("utf-8")
            stdout_b, stderr_b = await asyncio.wait_for(
                proc.communicate(input=stdin_bytes),
                timeout=self._timeout_seconds,
            )
        except TimeoutError as exc:
            proc.kill()
            await proc.communicate()
            raise ToolExecutionError(f"MCP stdio call timed out after {self._timeout_seconds}s") from exc
        except asyncio.CancelledError:
            proc.kill()
            await proc.communicate()
            raise

        lines = [line.strip() for line in stdout_b.decode("utf-8", errors="replace").splitlines() if line.strip()]
        for raw in reversed(lines):
            try:
                parsed = json.loads(raw)
            except ValueError:
                continue
            if isinstance(parsed, dict) and parsed.get("id") == 2:
                if "error" in parsed and parsed["error"] is not None:
                    raise ToolExecutionError(f"MCP stdio error: {parsed['error']}")
                return parsed.get("result")

        err_text = stderr_b.decode("utf-8", errors="replace").strip()
        raise ToolExecutionError(err_text or "No JSON-RPC response received from MCP stdio server")


class MCPProxyInput(BaseModel):
    arguments: dict[str, Any] = Field(default_factory=dict)


class MCPProxyOutput(BaseModel):
    server_id: str
    tool_name: str
    content: list[dict[str, Any]] = Field(default_factory=list)
    is_error: bool = False


_READONLY_MCP_PREFIXES = (
    "get_",
    "list_",
    "read_",
    "search_",
    "fetch_",
    "query_",
    "resolve_",
    "check_",
    "inspect_",
    "ping",
    "workspace_summary",
)


def _validate_against_json_schema(args: dict[str, Any], schema: dict[str, Any], tool_name: str) -> None:
    """Validate MCP argument dictionary against advertised remote JSON schema."""
    if not schema or schema.get("type") != "object":
        return
    props = schema.get("properties")
    required = schema.get("required") or []
    for req_key in required:
        if req_key not in args:
            raise ToolValidationError(
                f"Missing required argument '{req_key}' for MCP tool '{tool_name}'"
            )
    if schema.get("additionalProperties") is False and isinstance(props, dict):
        unknown = [k for k in args if k not in props]
        if unknown:
            raise ToolValidationError(
                f"Unexpected argument(s) {unknown} for MCP tool '{tool_name}'"
            )
    if isinstance(props, dict):
        type_map = {
            "string": str,
            "integer": int,
            "number": (int, float),
            "boolean": bool,
            "array": list,
            "object": dict,
        }
        for key, val in args.items():
            prop_schema = props.get(key)
            if not isinstance(prop_schema, dict):
                continue
            expected_type = prop_schema.get("type")
            py_type = type_map.get(expected_type) if isinstance(expected_type, str) else None
            if py_type is not None:
                if expected_type == "integer" and isinstance(val, bool):
                    raise ToolValidationError(f"Argument '{key}' for '{tool_name}' must be an integer")
                if expected_type == "number" and isinstance(val, bool):
                    raise ToolValidationError(f"Argument '{key}' for '{tool_name}' must be a number")
                if not isinstance(val, py_type):
                    raise ToolValidationError(
                        f"Argument '{key}' for '{tool_name}' must match JSON type '{expected_type}'"
                    )


class MCPProxyTool(BaseTool):
    """Bridges an external or built-in MCP server tool into Violet's ToolRegistry."""

    category = "mcp"
    input_model = MCPProxyInput
    output_model = MCPProxyOutput
    default_timeout_seconds = 30.0

    def __init__(
        self,
        *,
        server: MCPServerConfig,
        remote_name: str,
        description: str,
        remote_input_schema: dict[str, Any],
        transport: MCPTransport,
        github_write_enabled: bool,
    ) -> None:
        self.id = f"mcp.{server.id}.{remote_name}"
        self.name = f"MCP {server.name}: {remote_name}"
        self.description = description or f"MCP tool '{remote_name}' from '{server.id}'"
        self.source = f"mcp:{server.id}"
        self.required_permissions = ("repo:read",)
        self.allowed_agent_ids = (
            tuple(server.allowed_agents) if server.allowed_agents is not None else None
        )
        self.requires_approval = server.requires_approval
        self.approval_action = "mcp_external_exec" if server.requires_approval else None
        self.destructive = False
        self._server = server
        self._remote_name = remote_name
        self._remote_input_schema = remote_input_schema
        self._transport = transport
        self._github_write_enabled = github_write_enabled

    def input_schema(self) -> dict[str, Any]:
        return self._remote_input_schema or super().input_schema()

    async def run(
        self, validated_input: BaseModel, context: ToolExecutionContext
    ) -> MCPProxyOutput:
        assert isinstance(validated_input, MCPProxyInput)
        lowered_name = self._remote_name.lower()
        is_readonly_name = lowered_name.replace("-", "_").startswith(_READONLY_MCP_PREFIXES)
        if (
            self._server.id == "github"
            and not self._github_write_enabled
            and not is_readonly_name
        ):
            raise ToolPermissionDeniedError(
                f"GitHub MCP tool '{self._remote_name}' is blocked while github_write_enabled is False"
            )
        if self._server.read_only and not is_readonly_name:
            raise ToolPermissionDeniedError(
                f"MCP tool '{self._remote_name}' is blocked because server '{self._server.id}' is read_only"
            )
        _validate_against_json_schema(
            validated_input.arguments, self._remote_input_schema, self._remote_name
        )

        result = await self._transport.request(
            "tools/call",
            {"name": self._remote_name, "arguments": validated_input.arguments},
        )
        if not isinstance(result, dict):
            raise ToolExecutionError("Unexpected MCP tools/call response format")
        return MCPProxyOutput(
            server_id=self._server.id,
            tool_name=self._remote_name,
            content=list(result.get("content") or []),
            is_error=bool(result.get("isError", False)),
        )


class MCPManager:
    """Manages configured MCP servers and registers their tools into ToolRegistry."""

    def __init__(
        self,
        servers: list[MCPServerConfig],
        tool_registry: ToolRegistry,
        credential_resolver: CredentialResolver,
        *,
        project_root: Path,
        github_write_enabled: bool = False,
        transports: dict[str, MCPTransport] | None = None,
    ) -> None:
        self._servers: dict[str, MCPServerConfig] = {s.id: s for s in servers}
        self._tool_registry = tool_registry
        self._credentials = credential_resolver
        self._project_root = project_root.resolve()
        self._github_write_enabled = github_write_enabled
        self._transports: dict[str, MCPTransport] = dict(transports or {})
        self._discovered: dict[str, list[str]] = {}
        self._connected: dict[str, bool] = {}
        self._last_errors: dict[str, str | None] = {}

        if "violet_builtin" in self._servers and "violet_builtin" not in self._transports:
            self._transports["violet_builtin"] = VioletLocalMCPServer(self._project_root)

    @classmethod
    def from_yaml(
        cls,
        path: Path,
        tool_registry: ToolRegistry,
        credential_resolver: CredentialResolver,
        *,
        project_root: Path,
        github_write_enabled: bool = False,
        transports: dict[str, MCPTransport] | None = None,
    ) -> MCPManager:
        raw = load_yaml_file(path) if path.exists() else {}
        payload = _McpYamlPayload.model_validate(raw)
        return cls(
            servers=payload.servers,
            tool_registry=tool_registry,
            credential_resolver=credential_resolver,
            project_root=project_root,
            github_write_enabled=github_write_enabled,
            transports=transports,
        )

    def _resolve_transport(self, server: MCPServerConfig) -> MCPTransport:
        if server.id in self._transports:
            return self._transports[server.id]
        if server.transport == "http":
            if not server.url:
                raise ToolExecutionError(f"MCP server '{server.id}' missing URL")
            return HttpMCPTransport(server.url)
        if server.transport == "stdio":
            if not server.command:
                raise ToolExecutionError(f"MCP server '{server.id}' missing stdio command")
            env_map: dict[str, str] = {}
            for env_name in server.required_env:
                secret = self._credentials.get_secret(env_name)
                if secret:
                    env_map[env_name] = secret
            return StdioMCPTransport(
                server.command, server.args, cwd=self._project_root, env_overrides=env_map
            )
        raise ToolExecutionError(f"Unsupported MCP transport '{server.transport}'")

    def list_servers(self) -> MCPServerListResponse:
        statuses: list[MCPServerStatus] = []
        for server in self._servers.values():
            missing = [
                env for env in server.required_env if not self._credentials.has_secret(env)
            ]
            statuses.append(
                MCPServerStatus(
                    id=server.id,
                    name=server.name,
                    transport=server.transport,
                    enabled=server.enabled,
                    read_only=server.read_only,
                    requires_approval=server.requires_approval,
                    connected=self._connected.get(server.id, False),
                    discovered_tools=list(self._discovered.get(server.id, [])),
                    missing_env=missing,
                    error=self._last_errors.get(server.id),
                )
            )
        return MCPServerListResponse(count=len(statuses), servers=statuses)

    async def discover_server(self, server_id: str) -> MCPDiscoverResponse:
        server = self._servers.get(server_id)
        if server is None:
            raise KeyError(f"Unknown MCP server '{server_id}'")
        if not server.enabled:
            return MCPDiscoverResponse(
                server_id=server_id,
                connected=False,
                error="MCP server is disabled in configuration",
            )

        missing = [env for env in server.required_env if not self._credentials.has_secret(env)]
        if missing:
            err = f"Missing required environment variable(s): {', '.join(missing)}"
            self._connected[server_id] = False
            self._last_errors[server_id] = err
            return MCPDiscoverResponse(server_id=server_id, connected=False, error=err)

        try:
            transport = self._resolve_transport(server)
            await transport.request("initialize", {})
            res = await transport.request("tools/list", {})
            raw_tools = res.get("tools", []) if isinstance(res, dict) else []
            registered_ids: list[str] = []
            for item in raw_tools:
                if not isinstance(item, dict) or not isinstance(item.get("name"), str):
                    continue
                proxy = MCPProxyTool(
                    server=server,
                    remote_name=item["name"],
                    description=str(item.get("description") or ""),
                    remote_input_schema=dict(item.get("inputSchema") or {}),
                    transport=transport,
                    github_write_enabled=self._github_write_enabled,
                )
                self._tool_registry.register(proxy, replace=True)
                registered_ids.append(proxy.id)

            self._connected[server_id] = True
            self._discovered[server_id] = registered_ids
            self._last_errors[server_id] = None
            return MCPDiscoverResponse(
                server_id=server_id,
                connected=True,
                registered_tool_ids=registered_ids,
            )
        except Exception as exc:
            self._connected[server_id] = False
            self._last_errors[server_id] = str(exc)
            return MCPDiscoverResponse(
                server_id=server_id,
                connected=False,
                error=str(exc),
            )
