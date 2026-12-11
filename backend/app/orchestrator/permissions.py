"""Least-privilege permission and approval gate enforcement for agent tasks."""

from __future__ import annotations

from dataclasses import dataclass

from app.agents.schemas import AgentDefinition
from app.core.config import SecurityPolicyConfig


class PermissionDeniedError(PermissionError):
    """Raised when an agent requests an action outside its granted permissions or policy."""


@dataclass(frozen=True)
class PermissionCheckResult:
    """Outcome of evaluating an agent's requested actions."""

    allowed: bool
    requires_approval: bool = False
    pending_actions: tuple[str, ...] = ()
    reason: str | None = None


_ALWAYS_BLOCKED_WHEN_GITHUB_DISABLED = frozenset(
    {
        "github_write",
        "github_create_repo",
        "github_push",
        "github_create_pr",
        "github_submit_review",
        "github_create_issue",
        "push_protected_branch",
        "merge_pull_request",
        "publish_release",
    }
)


class PermissionEnforcer:
    """Validates agent actions against agent permissions and global security policy."""

    def __init__(self, security_policy: SecurityPolicyConfig) -> None:
        self._policy = security_policy

    def evaluate(
        self,
        agent: AgentDefinition,
        requested_actions: list[str],
        approved_actions: list[str] | None = None,
    ) -> PermissionCheckResult:
        """Evaluate requested actions, enforcing least privilege and approval gates."""
        if not requested_actions:
            return PermissionCheckResult(allowed=True)

        approved = set(approved_actions or [])
        agent_perms = set(agent.permissions)
        approval_gates = set(agent.approval_required_for) | set(self._policy.require_approval_for)

        pending_approval: list[str] = []

        for action in requested_actions:
            if action.startswith("confirm_uncertain_tool:"):
                if action not in approved:
                    pending_approval.append(action)
                continue

            if (
                not self._policy.github_write_enabled
                and action in _ALWAYS_BLOCKED_WHEN_GITHUB_DISABLED
            ):
                raise PermissionDeniedError(
                    f"Action '{action}' is blocked because github_write_enabled is False"
                )

            if action not in agent_perms:
                if action not in approval_gates:
                    raise PermissionDeniedError(
                        f"Agent '{agent.id}' lacks required permission '{action}'"
                    )
                # Global security gates (e.g., delete_files) only apply to agents that already hold
                # a write/mutating capability unless the action is explicitly in agent.approval_required_for.
                if action not in set(agent.approval_required_for) and not any(
                    p.startswith(("workspace:write", "git:branch", "git:commit", "git:push", "github:", "docs:write", "tests:run"))
                    for p in agent_perms
                ):
                    raise PermissionDeniedError(
                        f"Agent '{agent.id}' lacks required permission '{action}'"
                    )

            if action in approval_gates:
                if action not in approved:
                    pending_approval.append(action)
                continue

        if pending_approval:
            return PermissionCheckResult(
                allowed=False,
                requires_approval=True,
                pending_actions=tuple(pending_approval),
                reason=(
                    f"Explicit approval required for action(s): {', '.join(pending_approval)}"
                ),
            )

        return PermissionCheckResult(allowed=True)
