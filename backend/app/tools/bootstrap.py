"""Default tool and MCP registration helper for Violet Orchestrator."""

from __future__ import annotations

import httpx

from app.core.config import AppSettings, CredentialResolver
from app.tools.browser import (
    BrowserBackend,
    BrowserClickTool,
    BrowserExtractTextTool,
    BrowserNavigateTool,
    BrowserScreenshotTool,
    PlaywrightBrowserBackend,
)
from app.tools.filesystem import DeleteFileTool, ListDirTool, ReadFileTool, WriteFileTool
from app.tools.git_tools import (
    GitDiffTool,
    GitHubGetRepoTool,
    GitHubListBranchesTool,
    GitHubListPullRequestsTool,
    GitLogTool,
    GitStatusTool,
)
from app.tools.mcp import MCPManager, MCPTransport
from app.tools.qa import QAReportResultTool
from app.tools.registry import ToolRegistry
from app.tools.terminal import TerminalRunTool


def build_default_tool_registry(
    settings: AppSettings,
    credential_resolver: CredentialResolver,
    *,
    browser_backend: BrowserBackend | None = None,
    github_transport: httpx.AsyncBaseTransport | None = None,
) -> ToolRegistry:
    """Create and populate the ToolRegistry with Phase 4 built-in tools."""
    registry = ToolRegistry()
    backend = browser_backend or PlaywrightBrowserBackend()

    for tool in (
        ReadFileTool(),
        ListDirTool(),
        WriteFileTool(),
        DeleteFileTool(),
        TerminalRunTool(),
        QAReportResultTool(),
        BrowserNavigateTool(backend),
        BrowserExtractTextTool(backend),
        BrowserClickTool(backend),
        BrowserScreenshotTool(backend),
        GitStatusTool(),
        GitDiffTool(),
        GitLogTool(),
        GitHubGetRepoTool(credential_resolver, transport=github_transport),
        GitHubListBranchesTool(credential_resolver, transport=github_transport),
        GitHubListPullRequestsTool(credential_resolver, transport=github_transport),
    ):
        registry.register(tool)

    return registry


def build_default_mcp_manager(
    settings: AppSettings,
    tool_registry: ToolRegistry,
    credential_resolver: CredentialResolver,
    *,
    transports: dict[str, MCPTransport] | None = None,
) -> MCPManager:
    """Create MCPManager from config/mcp.yaml."""
    mcp_path = settings.config_dir / "mcp.yaml"
    return MCPManager.from_yaml(
        mcp_path,
        tool_registry=tool_registry,
        credential_resolver=credential_resolver,
        project_root=settings.project_root,
        github_write_enabled=settings.security.github_write_enabled,
        transports=transports,
    )
