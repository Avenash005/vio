"""MCP (Model Context Protocol) JSON-RPC 2.0 client, built-in server, and tool bridge."""

from __future__ import annotations

import asyncio
import ipaddress
import json
import os
import shutil
import socket
from abc import ABC, abstractmethod
from pathlib import Path
from typing import Any, Awaitable, Callable
from urllib.parse import urlparse

import httpx
import httpcore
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
_MCP_METADATA_HOSTS = frozenset(
    {
        "169.254.169.254",
        "169.254.170.2",
        "metadata.google.internal",
        "metadata.google",
        "metadata.goog",
        "fd00:ec2::254",
    }
)
_MCP_DNS_RESOLVER = Callable[[str, int, float], Awaitable[list[str]]]


def _is_public_mcp_ip(raw_ip: str) -> bool:
    """Fail closed unless an address is globally routable unicast."""
    try:
        address = ipaddress.ip_address(raw_ip.split("%", 1)[0])
    except ValueError:
        return False
    if isinstance(address, ipaddress.IPv6Address) and address.ipv4_mapped is not None:
        address = address.ipv4_mapped
    # is_global excludes loopback, private, link-local, unspecified, multicast,
    # reserved, and shared address space such as RFC 6598 CGNAT.
    return address.is_global and not address.is_multicast


def _parse_mcp_http_url(raw_url: str) -> tuple[str, str, int]:
    """Parse a strict HTTP(S) MCP URL and return (clean URL, hostname, port)."""
    cleaned = raw_url.strip()
    if not cleaned or any(ord(char) < 0x20 for char in cleaned):
        raise ToolValidationError("MCP URL is empty or contains control characters")
    try:
        parsed = urlparse(cleaned)
        scheme = parsed.scheme.lower()
        hostname = (parsed.hostname or "").rstrip(".").lower()
        if hostname:
            hostname = hostname.encode("idna").decode("ascii")
        explicit_port = parsed.port
        port = explicit_port if explicit_port is not None else (443 if scheme == "https" else 80)
    except (UnicodeError, ValueError) as exc:
        raise ToolValidationError("MCP URL is malformed or has an invalid port") from exc
    if scheme not in {"http", "https"} or not parsed.netloc or not hostname:
        raise ToolValidationError("MCP URL must use HTTP or HTTPS and include a valid host")
    if not 1 <= port <= 65535:
        raise ToolValidationError("MCP URL port must be between 1 and 65535")
    if parsed.username is not None or parsed.password is not None:
        raise ToolValidationError("Embedded credentials in MCP URL are forbidden")
    if parsed.fragment:
        raise ToolValidationError("Fragments are not permitted in MCP URLs")
    if hostname in _MCP_METADATA_HOSTS:
        raise ToolValidationError(f"Access to metadata host '{hostname}' in MCP URL is forbidden")
    # Reject non-canonical numeric IPv4 spellings accepted by some resolvers.
    try:
        ipaddress.ip_address(hostname)
    except ValueError:
        try:
            socket.inet_aton(hostname)
        except (OSError, OverflowError):
            pass
        else:
            raise ToolValidationError(f"Non-canonical numeric IP host '{hostname}' is forbidden")
    return cleaned, hostname, port


async def _resolve_mcp_host(hostname: str, port: int, timeout_seconds: float) -> list[str]:
    """Resolve a host asynchronously; return every unique address or fail closed."""
    try:
        literal = ipaddress.ip_address(hostname)
    except ValueError:
        literal = None
    if literal is not None:
        if isinstance(literal, ipaddress.IPv6Address) and literal.ipv4_mapped is not None:
            literal = literal.ipv4_mapped
        return [str(literal)]
    try:
        infos = await asyncio.wait_for(
            asyncio.get_running_loop().getaddrinfo(
                hostname, port, type=socket.SOCK_STREAM
            ),
            timeout=timeout_seconds,
        )
    except (OSError, TimeoutError) as exc:
        raise ToolValidationError(f"MCP destination DNS resolution failed for '{hostname}'") from exc
    addresses: list[str] = []
    for family, _socktype, _proto, _canonname, sockaddr in infos:
        if family not in (socket.AF_INET, socket.AF_INET6) or not sockaddr:
            continue
        raw_ip = str(sockaddr[0]).split("%", 1)[0]
        if raw_ip not in addresses:
            addresses.append(raw_ip)
    if not addresses:
        raise ToolValidationError(f"MCP destination '{hostname}' resolved to no IP addresses")
    return addresses


class _PinnedNetworkBackend:
    """Pin httpcore TCP connections to the validated address set for one request."""

    def __init__(self, delegate: Any, hostname: str, port: int, addresses: list[str]) -> None:
        if not addresses or any(not _is_public_mcp_ip(address) for address in addresses):
            raise ToolValidationError("MCP connection pins must all be public unicast addresses")
        self._delegate = delegate
        self._hostname = hostname.rstrip(".").lower()
        self._port = port
        self._addresses = tuple(addresses)

    async def connect_tcp(
        self,
        host: str,
        port: int,
        timeout: float | None = None,
        local_address: str | None = None,
        socket_options: Any = None,
    ) -> Any:
        if host.rstrip(".").lower() != self._hostname or port != self._port:
            raise httpcore.ConnectError("MCP connection origin changed after destination validation")
        # The request URL keeps the hostname, so HTTPX/httpcore still perform TLS
        # SNI and certificate hostname checks against that hostname. Only TCP's
        # peer address is replaced with the already validated numeric IP.
        return await self._delegate.connect_tcp(
            self._addresses[0],
            port,
            timeout=timeout,
            local_address=local_address,
            socket_options=socket_options,
        )

    async def connect_unix_socket(self, *args: Any, **kwargs: Any) -> Any:
        raise httpcore.ConnectError("Unix sockets are not permitted for HTTP MCP destinations")

    async def sleep(self, seconds: float) -> None:
        await self._delegate.sleep(seconds)


class _PinnedMCPHTTPTransport(httpx.AsyncHTTPTransport):
    """HTTPX transport that dials an operator-configured, prevalidated IP pin."""

    def __init__(self, hostname: str, port: int, addresses: list[str]) -> None:
        if not addresses or any(not _is_public_mcp_ip(address) for address in addresses):
            raise ToolValidationError("MCP HTTP transport requires validated public destination pins")
        super().__init__(verify=True, trust_env=False, proxy=None, retries=0)
        # httpx does not expose a public network-backend injection point. Replace
        # the fresh httpcore pool's backend before its first request; fail closed
        # if a future httpx/httpcore version removes the required hook.
        pool = getattr(self, "_pool", None)
        backend = getattr(pool, "_network_backend", None)
        if pool is None or backend is None:
            raise ToolExecutionError(
                "Installed HTTP client cannot enforce pinned MCP destinations"
            )
        pool._network_backend = _PinnedNetworkBackend(backend, hostname, port, addresses)


def _validate_mcp_http_url(raw_url: str) -> str:
    """Synchronous syntax validation retained for callers that validate at setup."""
    return _parse_mcp_http_url(raw_url)[0]


class HttpMCPTransport(MCPTransport):
    """HTTP JSON-RPC 2.0 MCP client transport."""

    def __init__(
        self,
        url: str,
        *,
        timeout_seconds: float = 15.0,
        transport: httpx.AsyncBaseTransport | None = None,
        resolver: _MCP_DNS_RESOLVER | None = None,
    ) -> None:
        self._url, self._hostname, self._port = _parse_mcp_http_url(url)
        self._timeout_seconds = timeout_seconds
        self._transport = transport
        self._resolver = resolver or _resolve_mcp_host
        self._seq = 0

    async def request(self, method: str, params: dict[str, Any] | None = None) -> Any:
        self._seq += 1
        payload = {
            "jsonrpc": "2.0",
            "id": self._seq,
            "method": method,
            "params": params or {},
        }
        try:
            addresses = await self._resolver(self._hostname, self._port, self._timeout_seconds)
            if not addresses or any(not _is_public_mcp_ip(address) for address in addresses):
                raise ToolValidationError(
                    f"MCP destination '{self._hostname}' resolved to an unauthorized address"
                )
            request_transport = self._transport or _PinnedMCPHTTPTransport(
                self._hostname, self._port, addresses
            )
            async with httpx.AsyncClient(
                timeout=self._timeout_seconds,
                follow_redirects=False,
                trust_env=False,
                transport=request_transport,
            ) as client:
                resp = await client.post(
                    self._url,
                    json=payload,
                    headers={"Content-Type": "application/json", "Accept": "application/json"},
                )
                if len(resp.content) > _MAX_MCP_HTTP_RESPONSE_BYTES:
                    raise ToolExecutionError("MCP HTTP response exceeds maximum allowed size (2 MiB)")
                if 300 <= resp.status_code < 400:
                    raise ToolExecutionError("MCP HTTP redirects are not permitted")
                if resp.status_code >= 400:
                    raise ToolExecutionError(f"MCP HTTP {resp.status_code}: {resp.text[:200]}")
                data = resp.json()
        except ToolValidationError:
            raise
        except (httpx.RequestError, httpcore.NetworkError) as exc:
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
                        "clientInfo": {"name": "violet-orchestrator", "version": "0.7.0"},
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
