"""Tests for MCP JSON-RPC 2.0 client/server bridge and GitHub write protection."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import httpx
import pytest

from app.agents.registry import AgentRegistry
from app.core.config import CredentialResolver, EnvSettings, build_app_settings
from app.tools.audit import ToolAuditLogStore
from app.tools.bootstrap import build_default_mcp_manager, build_default_tool_registry
from app.tools.errors import ToolPermissionDeniedError
from app.tools.executor import ToolExecutor
from app.tools.mcp import HttpMCPTransport, MCPTransport
from app.tools.schemas import MCPServerConfig, ToolExecuteRequest


async def _public_test_resolver(_host: str, _port: int, _timeout: float) -> list[str]:
    """Return a documentation-only public address without performing DNS/network I/O."""
    return ["93.184.216.34"]


class _MockGitHubMCPTransport(MCPTransport):
    async def request(self, method: str, params: dict[str, Any] | None = None) -> Any:
        if method == "initialize":
            return {"protocolVersion": "2024-11-05"}
        if method == "tools/list":
            return {
                "tools": [
                    {
                        "name": "get_issue",
                        "description": "Read an issue",
                        "inputSchema": {"type": "object", "properties": {"id": {"type": "integer"}}},
                    },
                    {
                        "name": "create_pull_request",
                        "description": "Create PR",
                        "inputSchema": {"type": "object", "properties": {"title": {"type": "string"}}},
                    },
                ]
            }
        if method == "tools/call":
            return {"content": [{"type": "text", "text": "issue #1"}], "isError": False}
        return {}


async def test_builtin_mcp_server_discovery_and_execution(
    project_root: Path, tmp_path: Path
) -> None:
    env = EnvSettings(_env_file=None, violet_log_dir=tmp_path / "logs")
    settings = build_app_settings(project_root=project_root, env_settings=env)
    agent_registry = AgentRegistry.from_yaml(settings.agents_config_path)
    resolver = CredentialResolver(env)
    tool_registry = build_default_tool_registry(settings, resolver)
    audit = ToolAuditLogStore()
    executor = ToolExecutor(settings, agent_registry, tool_registry, audit)
    mcp = build_default_mcp_manager(settings, tool_registry, resolver)

    discover = await mcp.discover_server("violet_builtin")
    assert discover.connected is True
    assert "mcp.violet_builtin.ping" in discover.registered_tool_ids
    assert "mcp.violet_builtin.workspace_summary" in discover.registered_tool_ids

    res = await executor.execute(
        "mcp.violet_builtin.ping",
        ToolExecuteRequest(agent_id="chief_architect", arguments={"echo": "violet"}),
    )
    assert res.output["content"][0]["text"] == "pong:violet"


async def test_http_mcp_transport_and_github_write_block(
    project_root: Path, tmp_path: Path
) -> None:
    def http_handler(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content.decode("utf-8"))
        method = body["method"]
        if method == "initialize":
            return httpx.Response(200, json={"jsonrpc": "2.0", "id": body["id"], "result": {}})
        if method == "tools/list":
            return httpx.Response(
                200,
                json={
                    "jsonrpc": "2.0",
                    "id": body["id"],
                    "result": {
                        "tools": [{"name": "query-docs", "description": "Docs", "inputSchema": {}}]
                    },
                },
            )
        if method == "tools/call":
            return httpx.Response(
                200,
                json={
                    "jsonrpc": "2.0",
                    "id": body["id"],
                    "result": {"content": [{"type": "text", "text": "FastAPI docs"}], "isError": False},
                },
            )
        return httpx.Response(404)

    env = EnvSettings(
        _env_file=None,
        violet_log_dir=tmp_path / "logs",
        github_token="ghp_test_token_1234567890",
    )
    settings = build_app_settings(project_root=project_root, env_settings=env)
    agent_registry = AgentRegistry.from_yaml(settings.agents_config_path)
    resolver = CredentialResolver(env)
    tool_registry = build_default_tool_registry(settings, resolver)
    audit = ToolAuditLogStore()
    executor = ToolExecutor(settings, agent_registry, tool_registry, audit)

    from app.tools.mcp import MCPManager

    servers = [
        MCPServerConfig(
            id="context7",
            name="Context7 MCP",
            transport="http",
            url="https://mcp.context7.com/mcp",
            enabled=True,
        ),
        MCPServerConfig(
            id="github",
            name="GitHub MCP",
            transport="stdio",
            enabled=True,
            allowed_agents=["git_manager", "chief_architect"],
            required_env=["GITHUB_TOKEN"],
        ),
    ]
    mcp = MCPManager(
        servers=servers,
        tool_registry=tool_registry,
        credential_resolver=resolver,
        project_root=project_root,
        github_write_enabled=False,
        transports={
            "context7": HttpMCPTransport(
                "https://mcp.context7.com/mcp",
                transport=httpx.MockTransport(http_handler),
                resolver=_public_test_resolver,
            ),
            "github": _MockGitHubMCPTransport(),
        },
    )

    c7 = await mcp.discover_server("context7")
    assert c7.connected is True
    c7_res = await executor.execute(
        "mcp.context7.query-docs",
        ToolExecuteRequest(agent_id="backend_engineer", arguments={"topic": "fastapi"}),
    )
    assert c7_res.output["content"][0]["text"] == "FastAPI docs"

    gh = await mcp.discover_server("github")
    assert gh.connected is True
    # Read tool allowed for git_manager
    issue_res = await executor.execute(
        "mcp.github.get_issue",
        ToolExecuteRequest(agent_id="git_manager", arguments={"id": 1}),
    )
    assert issue_res.output["content"][0]["text"] == "issue #1"

    # Write tool blocked while github_write_enabled=False
    with pytest.raises(ToolPermissionDeniedError, match="github_write_enabled is False"):
        await executor.execute(
            "mcp.github.create_pull_request",
            ToolExecuteRequest(agent_id="git_manager", arguments={"title": "PR"}),
        )
