"""Secret-redacted audit log store for all tool execution attempts."""

from __future__ import annotations

import asyncio
import re
from datetime import datetime, timezone
from typing import Any, Literal
from uuid import uuid4

from app.tools.schemas import ToolAuditEntry

_SECRET_PATTERNS: tuple[re.Pattern[str], ...] = (
    re.compile(r"(sk-[A-Za-z0-9_\-]{12,256})"),
    re.compile(r"(gh[pousr]_[A-Za-z0-9_]{16,256})"),
    re.compile(r"(github_pat_[A-Za-z0-9_]{16,256})"),
    re.compile(r"(AIza[0-9A-Za-z\-_]{20,128})"),
    re.compile(r"((?:AKIA|ASIA)[0-9A-Z]{16})"),
    re.compile(r"(-----BEGIN [A-Z0-9 ]{1,32}PRIVATE KEY-----[\s\S]{1,8192}?-----END [A-Z0-9 ]{1,32}PRIVATE KEY-----)"),
    re.compile(r"(-----BEGIN [A-Z0-9 ]{1,32}PRIVATE KEY-----)"),
    re.compile(r"(\b[a-z][a-z0-9+.-]{1,16}://[^:\s/]{1,128}:[^@\s/]{1,256}@)", re.IGNORECASE),
    re.compile(r"(Bearer[ \t]+[A-Za-z0-9\-._~+/]{4,512}={0,4})", re.IGNORECASE),
    re.compile(r"(Basic[ \t]+[A-Za-z0-9+/]{8,512}={0,4})", re.IGNORECASE),
    re.compile(
        r"(\b(?:api_key|apikey|secret|password|passwd|access_token|auth_token|private_key)[ \t]*[:=][ \t]*['\"]?[^\s'\";,}{]{6,256})",
        re.IGNORECASE,
    ),
)

_SENSITIVE_KEY_SUBSTRINGS = (
    "token",
    "secret",
    "password",
    "passwd",
    "api_key",
    "authorization",
    "private_key",
    "credential",
)


def _redact_string(value: str) -> str:
    redacted = value
    for pattern in _SECRET_PATTERNS:
        redacted = pattern.sub("[REDACTED]", redacted)
    return redacted


def sanitize_audit_value(value: Any, key_hint: str = "") -> Any:
    """Recursively redact sensitive keys and token patterns before audit logging."""
    if any(s in key_hint.lower() for s in _SENSITIVE_KEY_SUBSTRINGS):
        return "[REDACTED]"
    if isinstance(value, str):
        return _redact_string(value)
    if isinstance(value, dict):
        return {
            _redact_string(str(k)): sanitize_audit_value(v, key_hint=str(k))
            for k, v in value.items()
        }
    if isinstance(value, list):
        return [sanitize_audit_value(v, key_hint=key_hint) for v in value]
    if isinstance(value, tuple):
        return [sanitize_audit_value(v, key_hint=key_hint) for v in value]
    return value


class ToolAuditLogStore:
    """Async-safe bounded audit store for tool executions with optional SQLite persistence."""

    def __init__(self, max_entries: int = 5000, *, command_store: Any | None = None) -> None:
        self._max_entries = max_entries
        self._command_store = command_store
        self._lock = asyncio.Lock()
        self._entries: list[ToolAuditEntry] = []

    def set_command_store(self, command_store: Any) -> None:
        self._command_store = command_store

    async def record(
        self,
        *,
        tool_id: str,
        agent_id: str,
        task_id: str | None,
        status: Literal["succeeded", "denied", "approval_required", "timeout", "failed"],
        duration_ms: float,
        arguments: dict[str, Any],
        error: str | None = None,
        category: str = "",
        requires_approval: bool = False,
        approved_by: str | None = None,
        output: Any = None,
    ) -> ToolAuditEntry:
        entry = ToolAuditEntry(
            id=f"audit-{uuid4().hex[:12]}",
            timestamp_utc=datetime.now(timezone.utc).isoformat(),
            tool_id=tool_id,
            agent_id=agent_id,
            task_id=task_id,
            status=status,
            duration_ms=round(duration_ms, 2),
            arguments=sanitize_audit_value(arguments),
            error=_redact_string(error) if error else None,
        )
        async with self._lock:
            self._entries.append(entry)
            if len(self._entries) > self._max_entries:
                self._entries = self._entries[-self._max_entries :]
        if self._command_store is not None:
            try:
                await self._command_store.record_tool_call(
                    audit_id=entry.id,
                    task_id=task_id,
                    agent_id=agent_id,
                    tool_id=tool_id,
                    category=category,
                    allowed=(status != "denied"),
                    requires_approval=requires_approval,
                    approved_by=approved_by,
                    success=(status == "succeeded"),
                    duration_ms=entry.duration_ms,
                    arguments=entry.arguments,
                    output=sanitize_audit_value(output) if output is not None else None,
                    error=entry.error,
                    timestamp_utc=entry.timestamp_utc,
                )
            except Exception:
                pass
        return entry

    async def list_logs(
        self,
        *,
        tool_id: str | None = None,
        agent_id: str | None = None,
        task_id: str | None = None,
        status: str | None = None,
        limit: int = 200,
    ) -> list[ToolAuditEntry]:
        async with self._lock:
            filtered = [
                e
                for e in self._entries
                if (tool_id is None or e.tool_id == tool_id)
                and (agent_id is None or e.agent_id == agent_id)
                and (task_id is None or e.task_id == task_id)
                and (status is None or e.status == status)
            ]
            if limit > 0:
                filtered = filtered[-limit:]
            return [e.model_copy() for e in filtered]
