"""Shared task context and per-agent working memory store with optional SQLite persistence."""

from __future__ import annotations

import asyncio
import copy
from datetime import datetime, timezone
from typing import Any

from app.orchestrator.schemas import ContextEntry, SharedContextSnapshot


def _utc_now() -> str:
    return datetime.now(timezone.utc).isoformat()


class SharedContextStore:
    """Thread/async-safe shared context and agent memory store."""

    def __init__(self, *, command_store: Any | None = None) -> None:
        self._lock = asyncio.Lock()
        self._command_store = command_store
        self._contexts: dict[str, dict[str, ContextEntry]] = {}
        self._artifacts: dict[str, list[dict[str, Any]]] = {}
        self._agent_memory: dict[str, dict[str, Any]] = {}

    def set_command_store(self, command_store: Any) -> None:
        self._command_store = command_store

    async def hydrate(self) -> None:
        """Restore persisted shared context and agent memory from SQLite after restart."""
        if self._command_store is None:
            return
        ctx_rows = await self._command_store.list_all_shared_context()
        mem_rows = await self._command_store.list_all_agent_memory()
        async with self._lock:
            for row in ctx_rows:
                ns = self._contexts.setdefault(row["context_id"], {})
                ns[row["key"]] = ContextEntry(
                    key=row["key"],
                    value=row["value"],
                    author_agent_id=row.get("author_agent_id") or "orchestrator",
                    updated_at_utc=row.get("updated_at_utc") or _utc_now(),
                )
            for agent_id, kv in mem_rows.items():
                self._agent_memory.setdefault(agent_id, {}).update(kv)

    async def set(
        self,
        context_id: str,
        key: str,
        value: Any,
        *,
        author_agent_id: str = "orchestrator",
    ) -> ContextEntry:
        """Store or update a key inside a shared context namespace."""
        from app.tools.audit import sanitize_audit_value

        stored_val = sanitize_audit_value(copy.deepcopy(value), key_hint=key)
        entry = ContextEntry(
            key=key,
            value=stored_val,
            author_agent_id=author_agent_id,
            updated_at_utc=_utc_now(),
        )
        async with self._lock:
            ns = self._contexts.setdefault(context_id, {})
            ns[key] = entry
        if self._command_store is not None:
            try:
                await self._command_store.set_shared_context(
                    context_id, key, stored_val, author_agent_id=author_agent_id
                )
            except Exception:
                pass
        return entry.model_copy(deep=True)

    async def delete(self, context_id: str, key: str) -> None:
        async with self._lock:
            ns = self._contexts.get(context_id)
            if ns is not None:
                ns.pop(key, None)
        if self._command_store is not None:
            try:
                await self._command_store.delete_shared_context(context_id, key)
            except Exception:
                pass

    async def get(self, context_id: str, key: str) -> ContextEntry | None:
        async with self._lock:
            entry = self._contexts.get(context_id, {}).get(key)
            return entry.model_copy(deep=True) if entry is not None else None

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
        from app.tools.audit import _redact_string

        async with self._lock:
            items = self._artifacts.setdefault(context_id, [])
            items.append(
                {
                    "task_id": task_id,
                    "agent_id": agent_id,
                    "model_id": model_id,
                    "summary": _redact_string(summary),
                    "created_at_utc": _utc_now(),
                }
            )
            if len(items) > 500:
                self._artifacts[context_id] = items[-500:]

    async def snapshot(self, context_id: str) -> SharedContextSnapshot:
        """Return an immutable snapshot of all entries and artifacts in a context."""
        async with self._lock:
            entries = {
                k: v.model_copy(deep=True)
                for k, v in self._contexts.get(context_id, {}).items()
            }
            artifacts = [copy.deepcopy(item) for item in self._artifacts.get(context_id, [])]
            return SharedContextSnapshot(
                context_id=context_id,
                entries=entries,
                artifacts=artifacts,
            )

    async def set_agent_memory(self, agent_id: str, key: str, value: Any) -> None:
        """Store private working memory for a specific agent role."""
        from app.tools.audit import sanitize_audit_value

        stored_val = sanitize_audit_value(copy.deepcopy(value), key_hint=key)
        async with self._lock:
            mem = self._agent_memory.setdefault(agent_id, {})
            mem[key] = stored_val
        if self._command_store is not None:
            try:
                await self._command_store.set_agent_memory(agent_id, key, stored_val)
            except Exception:
                pass

    async def get_agent_memory(self, agent_id: str) -> dict[str, Any]:
        async with self._lock:
            return copy.deepcopy(self._agent_memory.get(agent_id, {}))
