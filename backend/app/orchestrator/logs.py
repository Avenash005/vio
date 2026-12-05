"""Structured, secret-redacted agent execution log store."""

from __future__ import annotations

import asyncio
import re
from datetime import datetime, timezone
from typing import Literal
from uuid import uuid4

from app.orchestrator.schemas import ExecutionLogEntry

_SECRET_PATTERNS: tuple[re.Pattern[str], ...] = (
    re.compile(r"(sk-[A-Za-z0-9_\-]{12,})"),
    re.compile(r"(ghp_[A-Za-z0-9]{16,})"),
    re.compile(r"(AIza[0-9A-Za-z\-_]{20,})"),
    re.compile(r"(Bearer\s+[A-Za-z0-9\-._~+/]+=*)", re.IGNORECASE),
)


def _redact(text: str) -> str:
    redacted = text
    for pattern in _SECRET_PATTERNS:
        redacted = pattern.sub("[REDACTED]", redacted)
    return redacted


class ExecutionLogStore:
    """In-memory bounded log store for task and agent execution events."""

    def __init__(self, max_entries: int = 5000) -> None:
        self._max_entries = max_entries
        self._lock = asyncio.Lock()
        self._entries: list[ExecutionLogEntry] = []

    async def record(
        self,
        *,
        task_id: str,
        agent_id: str,
        event: str,
        detail: str,
        slot_id: str | None = None,
        level: Literal["DEBUG", "INFO", "WARNING", "ERROR"] = "INFO",
    ) -> ExecutionLogEntry:
        """Append a secret-sanitized execution log entry."""
        entry = ExecutionLogEntry(
            id=f"log-{uuid4().hex[:12]}",
            timestamp_utc=datetime.now(timezone.utc).isoformat(),
            task_id=task_id,
            agent_id=agent_id,
            slot_id=slot_id,
            level=level,
            event=event,
            detail=_redact(detail),
        )
        async with self._lock:
            self._entries.append(entry)
            if len(self._entries) > self._max_entries:
                self._entries = self._entries[-self._max_entries :]
            return entry

    async def list_logs(
        self,
        *,
        task_id: str | None = None,
        agent_id: str | None = None,
        limit: int = 200,
    ) -> list[ExecutionLogEntry]:
        """Return matching execution logs in chronological order."""
        async with self._lock:
            filtered = [
                e
                for e in self._entries
                if (task_id is None or e.task_id == task_id)
                and (agent_id is None or e.agent_id == agent_id)
            ]
            if limit > 0:
                filtered = filtered[-limit:]
            return [e.model_copy() for e in filtered]
