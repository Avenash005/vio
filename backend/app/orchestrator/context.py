"""Shared task context and per-agent working memory store."""

from __future__ import annotations

import asyncio
from datetime import datetime, timezone
from typing import Any

from app.orchestrator.schemas import ContextEntry, SharedContextSnapshot


def _utc_now() -> str:
    return datetime.now(timezone.utc).isoformat()


class SharedContextStore:
    """Thread/async-safe shared context and agent memory store."""

    def __init__(self) -> None:
        self._lock = asyncio.Lock()
        self._contexts: dict[str, dict[str, ContextEntry]] = {}
        self._artifacts: dict[str, list[dict[str, Any]]] = {}
        self._agent_memory: dict[str, dict[str, Any]] = {}

    async def set(
        self,
        context_id: str,
        key: str,
        value: Any,
        *,
        author_agent_id: str = "orchestrator",
    ) -> ContextEntry:
        """Store or update a key inside a shared context namespace."""
        async with self._lock:
            ns = self._contexts.setdefault(context_id, {})
            entry = ContextEntry(
                key=key,
                value=value,
                author_agent_id=author_agent_id,
                updated_at_utc=_utc_now(),
            )
            ns[key] = entry
            return entry

    async def get(self, context_id: str, key: str) -> ContextEntry | None:
        async with self._lock:
            return self._contexts.get(context_id, {}).get(key)

    async def append_artifact(
        self,
        context_id: str,
        *,
        agent_id: str,
        task_id: str,
        summary: str,
        model_id: str | None = None,
    ) -> None:
        """Append an execution artifact summary to a shared context."""
        async with self._lock:
            items = self._artifacts.setdefault(context_id, [])
            items.append(
                {
                    "task_id": task_id,
                    "agent_id": agent_id,
                    "model_id": model_id,
                    "summary": summary,
                    "created_at_utc": _utc_now(),
                }
            )

    async def snapshot(self, context_id: str) -> SharedContextSnapshot:
        """Return an immutable snapshot of all entries and artifacts in a context."""
        async with self._lock:
            entries = {
                k: v.model_copy() for k, v in self._contexts.get(context_id, {}).items()
            }
            artifacts = [dict(item) for item in self._artifacts.get(context_id, [])]
            return SharedContextSnapshot(
                context_id=context_id,
                entries=entries,
                artifacts=artifacts,
            )

    async def set_agent_memory(self, agent_id: str, key: str, value: Any) -> None:
        """Store private working memory for a specific agent role."""
        async with self._lock:
            mem = self._agent_memory.setdefault(agent_id, {})
            mem[key] = value

    async def get_agent_memory(self, agent_id: str) -> dict[str, Any]:
        async with self._lock:
            return dict(self._agent_memory.get(agent_id, {}))
