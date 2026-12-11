"""Abstract base class for extensible tools."""

from __future__ import annotations

from abc import ABC, abstractmethod
from typing import Any, Literal

from pydantic import BaseModel

from app.tools.schemas import ToolExecutionContext, ToolMetadata


class BaseTool(ABC):
    """Base contract every built-in or MCP-bridged tool must implement."""

    id: str
    name: str
    category: Literal["filesystem", "terminal", "browser", "git", "github", "mcp", "qa"]
    description: str
    input_model: type[BaseModel]
    output_model: type[BaseModel]
    required_permissions: tuple[str, ...] = ()
    allowed_agent_ids: tuple[str, ...] | None = None
    destructive: bool = False
    requires_approval: bool = False
    approval_action: str | None = None
    default_timeout_seconds: float = 30.0
    source: str = "builtin"

    def input_schema(self) -> dict[str, Any]:
        return self.input_model.model_json_schema()

    def output_schema(self) -> dict[str, Any]:
        return self.output_model.model_json_schema()

    def to_metadata(self) -> ToolMetadata:
        return ToolMetadata(
            id=self.id,
            name=self.name,
            category=self.category,
            description=self.description,
            input_schema=self.input_schema(),
            output_schema=self.output_schema(),
            required_permissions=list(self.required_permissions),
            allowed_agent_ids=list(self.allowed_agent_ids)
            if self.allowed_agent_ids is not None
            else None,
            destructive=self.destructive,
            requires_approval=self.requires_approval or self.destructive,
            approval_action=self.approval_action,
            timeout_seconds=self.default_timeout_seconds,
            source=self.source,
        )

    @abstractmethod
    async def run(
        self, validated_input: BaseModel, context: ToolExecutionContext
    ) -> BaseModel | dict[str, Any]:
        """Execute the tool with validated arguments and execution context."""
