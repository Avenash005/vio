"""Domain exceptions for GitHub and Git engineering operations."""

from __future__ import annotations


class GitHubEngineError(Exception):
    """Base exception for Phase 5 Git/GitHub operations."""


class GitHubWriteDisabledError(PermissionError):
    """Raised when a remote GitHub write operation is attempted while disabled."""


class ProtectedBranchError(PermissionError):
    """Raised when an operation attempts to push or modify a protected branch."""


class GitApprovalRequiredError(GitHubEngineError):
    """Raised when a Git/GitHub write operation lacks explicit user approval."""

    def __init__(self, message: str, *, action: str) -> None:
        super().__init__(message)
        self.action = action


class GitHubAuthError(GitHubEngineError):
    """Raised when GitHub authentication is missing or rejected."""


class GitHubApiError(GitHubEngineError):
    """Raised when the GitHub REST API returns an unexpected error."""
