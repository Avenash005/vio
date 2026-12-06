"""Async agent-to-agent messaging bus."""

from __future__ import annotations

import asyncio
from datetime import datetime, timezone
from typing import Any, Literal
from uuid import uuid4

from app.agents.registry import AgentRegistry
from app.orchestrator.schemas import AgentMessage

_SYSTEM_ENDPOINTS = frozenset({"orchestrator", "broadcast"})


def _utc_now() -> str:
    return datetime.now(timezone.utc).isoformat()


class MessageBus:
    """In-memory message broker connecting registered agents and the orchestrator."""

    def __init__(self, agent_registry: AgentRegistry, *, max_messages: int = 2000) -> None:
        self._agent_registry = agent_registry
        self._max_messages = max_messages
        self._lock = asyncio.Lock()
        self._messages: list[AgentMessage] = []
        self._broadcast_read_by: dict[str, set[str]] = {}

    def _validate_endpoint(self, endpoint_id: str, role_label: str) -> None:
        if endpoint_id in _SYSTEM_ENDPOINTS:
            return
        if self._agent_registry.get_agent(endpoint_id) is None:
            raise ValueError(f"Unknown {role_label} agent '{endpoint_id}'")

    async def send(
        self,
        *,
        from_agent_id: str,
        to_agent_id: str,
        content: str,
        task_id: str | None = None,
        message_type: Literal["handoff", "question", "review", "status", "alert"] = "status",
        metadata: dict[str, Any] | None = None,
    ) -> AgentMessage:
        """Validate endpoints and deliver a message to the bus."""
        self._validate_endpoint(from_agent_id, "sender")
        self._validate_endpoint(to_agent_id, "recipient")

        msg = AgentMessage(
            id=f"msg-{uuid4().hex[:12]}",
            from_agent_id=from_agent_id,
            to_agent_id=to_agent_id,
            task_id=task_id,
            message_type=message_type,
            content=content,
            metadata=dict(metadata or {}),
            read=False,
            created_at_utc=_utc_now(),
        )
        async with self._lock:
            self._messages.append(msg)
            if len(self._messages) > self._max_messages:
                dropped = self._messages[:-self._max_messages]
                self._messages = self._messages[-self._max_messages :]
                for item in dropped:
                    self._broadcast_read_by.pop(item.id, None)
        return msg

    async def list_messages(
        self,
        *,
        to_agent_id: str | None = None,
        task_id: str | None = None,
        context_id: str | None = None,
        unread_only: bool = False,
        mark_read: bool = False,
    ) -> list[AgentMessage]:
        """Query messages filtered by recipient, task, context, or unread status."""
        async with self._lock:
            matched: list[AgentMessage] = []
            for msg in self._messages:
                if to_agent_id is not None and msg.to_agent_id not in (to_agent_id, "broadcast"):
                    continue
                if task_id is not None and msg.task_id != task_id:
                    continue
                if context_id is not None:
                    msg_ctx = msg.metadata.get("context_id")
                    if msg_ctx is not None and msg_ctx != context_id:
                        continue
                if msg.to_agent_id == "broadcast" and to_agent_id is not None:
                    readers = self._broadcast_read_by.setdefault(msg.id, set())
                    already_read = to_agent_id in readers
                    if unread_only and already_read:
                        continue
                    if mark_read and not already_read:
                        readers.add(to_agent_id)
                else:
                    if unread_only and msg.read:
                        continue
                    if mark_read and not msg.read:
                        msg.read = True
                matched.append(msg.model_copy())
            return matched
