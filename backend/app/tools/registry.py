"""Extensible tool registry with agent-level permission filtering."""

from __future__ import annotations

from app.agents.schemas import AgentDefinition
from app.tools.base import BaseTool
from app.tools.schemas import ToolMetadata


def agent_satisfies_permission(agent: AgentDefinition, required: str) -> bool:
    """Match exact permissions or scoped prefixes (e.g., workspace:write satisfies workspace:write_backend)."""
    perms = set(agent.permissions)
    if required in perms:
        return True
    if required == "workspace:write":
        return any(p.startswith("workspace:write") or p == "docs:write_specs" for p in perms)
    if required == "tests:run":
        return any(p.startswith("tests:run") for p in perms)
    if required == "repo:read":
        return "repo:read" in perms or "git:read" in perms
    return False


def agent_can_access_tool(agent: AgentDefinition, tool: BaseTool) -> bool:
    """Return True if an agent role satisfies the tool's allowlist and permissions."""
    if tool.allowed_agent_ids is not None and agent.id not in tool.allowed_agent_ids:
        return False
    return all(agent_satisfies_permission(agent, perm) for perm in tool.required_permissions)


class ToolRegistry:
    """In-memory registry for built-in and dynamically discovered MCP tools."""

    def __init__(self) -> None:
        self._tools: dict[str, BaseTool] = {}

    def register(self, tool: BaseTool, *, replace: bool = False) -> None:
        if tool.id in self._tools and not replace:
            raise ValueError(f"Duplicate tool id '{tool.id}' in ToolRegistry")
        self._tools[tool.id] = tool

    def unregister(self, tool_id: str) -> None:
        self._tools.pop(tool_id, None)

    def get(self, tool_id: str) -> BaseTool | None:
        return self._tools.get(tool_id)

    def list_tools(self, *, category: str | None = None) -> list[ToolMetadata]:
        items = [
            t.to_metadata()
            for t in self._tools.values()
            if category is None or t.category == category
        ]
        items.sort(key=lambda m: m.id)
        return items

    def list_tools_for_agent(
        self, agent: AgentDefinition, *, category: str | None = None
    ) -> list[ToolMetadata]:
        items = [
            t.to_metadata()
            for t in self._tools.values()
            if (category is None or t.category == category) and agent_can_access_tool(agent, t)
        ]
        items.sort(key=lambda m: m.id)
        return items

    @property
    def count(self) -> int:
        return len(self._tools)
