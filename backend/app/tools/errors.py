"""Tool execution and permission exception hierarchy."""

from __future__ import annotations


class ToolError(Exception):
    """Base error for tool registration, validation, and execution."""


class ToolNotFoundError(ToolError):
    """Raised when a requested tool identifier is not registered."""


class ToolValidationError(ToolError):
    """Raised when tool arguments or workspace paths fail validation."""


class ToolPermissionDeniedError(PermissionError):
    """Raised when an agent is not permitted to invoke a tool or path/command."""


class ToolApprovalRequiredError(ToolError):
    """Raised when a tool invocation requires explicit user approval first."""

    def __init__(self, message: str, *, approval_action: str) -> None:
        super().__init__(message)
        self.approval_action = approval_action


class ToolTimeoutError(ToolError):
    """Raised when a tool execution exceeds its timeout budget."""


class ToolExecutionError(ToolError):
    """Raised when a tool fails during execution."""
