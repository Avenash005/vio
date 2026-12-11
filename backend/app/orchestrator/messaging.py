"""Persistent SQLite-backed async agent-to-agent messaging bus."""

from __future__ import annotations

import asyncio
from datetime import datetime, timezone
from typing import TYPE_CHECKING, Any, Literal
from uuid import uuid4

from app.agents.registry import AgentRegistry
from app.orchestrator.schemas import AgentMessage

if TYPE_CHECKING:
    from app.storage.store import CommandSpaceStore

_SYSTEM_ENDPOINTS = frozenset({"orchestrator", "broadcast"})


def _utc_now() -> str:
    return datetime.now(timezone.utc).isoformat()


class MessageBus:
    """Message broker connecting registered agents and the orchestrator with optional SQLite persistence."""

    def __init__(
        self,
        agent_registry: AgentRegistry,
        *,
        max_messages: int = 2000,
        command_store: CommandSpaceStore | None = None,
    ) -> None:
        self._agent_registry = agent_registry
        self._max_messages = max_messages
        self._command_store = command_store
        self._lock = asyncio.Lock()
        self._messages: list[AgentMessage] = []
        self._by_id: dict[str, AgentMessage] = {}
        self._idempotency_index: dict[str, str] = {}
        self._broadcast_read_by: dict[str, set[str]] = {}
        self._broadcast_acked_by: dict[str, set[str]] = {}

    def set_command_store(self, command_store: CommandSpaceStore | None) -> None:
        self._command_store = command_store

    def _validate_endpoint(self, endpoint_id: str, role_label: str) -> None:
        if endpoint_id in _SYSTEM_ENDPOINTS:
            return
        if self._agent_registry.get_agent(endpoint_id) is None:
            raise ValueError(f"Unknown {role_label} agent '{endpoint_id}'")

    def _index_message_unlocked(self, msg: AgentMessage) -> None:
        existing = self._by_id.get(msg.id)
        if existing is not None:
            idx = next((i for i, item in enumerate(self._messages) if item.id == msg.id), None)
            if idx is not None:
                self._messages[idx] = msg
        else:
            self._messages.append(msg)
        self._by_id[msg.id] = msg
        if msg.idempotency_key:
            self._idempotency_index[msg.idempotency_key] = msg.id
        if msg.read_by:
            self._broadcast_read_by[msg.id] = set(msg.read_by)
        if msg.acked_by:
            self._broadcast_acked_by[msg.id] = set(msg.acked_by)
        if len(self._messages) > self._max_messages:
            dropped = self._messages[: -self._max_messages]
            self._messages = self._messages[-self._max_messages :]
            for item in dropped:
                self._by_id.pop(item.id, None)
                if item.idempotency_key:
                    self._idempotency_index.pop(item.idempotency_key, None)
                self._broadcast_read_by.pop(item.id, None)
                self._broadcast_acked_by.pop(item.id, None)

    async def hydrate(self) -> int:
        """Load persisted inter-agent messages and delivery state from SQLite."""
        if self._command_store is None:
            return 0
        rows = await self._command_store.list_agent_messages(limit=self._max_messages)
        count = 0
        async with self._lock:
            self._messages.clear()
            self._by_id.clear()
            self._idempotency_index.clear()
            self._broadcast_read_by.clear()
            self._broadcast_acked_by.clear()
            for raw in rows:
                try:
                    msg = AgentMessage.model_validate(raw)
                except Exception:
                    continue
                self._index_message_unlocked(msg)
                count += 1
        return count

    async def send(
        self,
        *,
        from_agent_id: str,
        to_agent_id: str,
        content: str,
        task_id: str | None = None,
        context_id: str | None = None,
        idempotency_key: str | None = None,
        message_type: Literal["handoff", "question", "review", "status", "alert"] = "status",
        metadata: dict[str, Any] | None = None,
    ) -> AgentMessage:
        """Validate endpoints, enforce idempotency, persist to SQLite, and deliver."""
        self._validate_endpoint(from_agent_id, "sender")
        self._validate_endpoint(to_agent_id, "recipient")

        from app.tools.audit import _redact_string, sanitize_audit_value

        safe_meta = sanitize_audit_value(dict(metadata or {}))
        resolved_context_id = context_id or (
            str(safe_meta["context_id"]) if safe_meta.get("context_id") is not None else None
        )
        if resolved_context_id is not None and "context_id" not in safe_meta:
            safe_meta["context_id"] = resolved_context_id

        clean_idem = idempotency_key.strip() if isinstance(idempotency_key, str) and idempotency_key.strip() else None
        if clean_idem is not None:
            async with self._lock:
                existing_id = self._idempotency_index.get(clean_idem)
                if existing_id and existing_id in self._by_id:
                    return self._by_id[existing_id].model_copy()

        msg = AgentMessage(
            id=f"msg-{uuid4().hex[:12]}",
            from_agent_id=from_agent_id,
            to_agent_id=to_agent_id,
            task_id=task_id,
            context_id=resolved_context_id,
            idempotency_key=clean_idem,
            message_type=message_type,
            content=_redact_string(content),
            metadata=safe_meta,
            delivery_status="delivered",
            read=False,
            read_by=[],
            acked_by=[],
            acknowledged=False,
            created_at_utc=_utc_now(),
            acked_at_utc=None,
        )

        if self._command_store is not None:
            persisted_raw, _dedup = await self._command_store.insert_agent_message(msg.model_dump())
            msg = AgentMessage.model_validate(persisted_raw)

        async with self._lock:
            if clean_idem is not None:
                existing_id = self._idempotency_index.get(clean_idem)
                if existing_id and existing_id in self._by_id:
                    return self._by_id[existing_id].model_copy()
            self._index_message_unlocked(msg)
        return msg.model_copy()

    async def get_message(self, message_id: str) -> AgentMessage | None:
        async with self._lock:
            found = self._by_id.get(message_id)
            if found is not None:
                return found.model_copy()
        if self._command_store is not None:
            raw = await self._command_store.get_agent_message(message_id)
            if raw is not None:
                msg = AgentMessage.model_validate(raw)
                return msg.model_copy()
        return None

    async def acknowledge(
        self,
        message_id: str,
        *,
        agent_id: str | None = None,
    ) -> AgentMessage:
        """Mark a message as read and acknowledged by recipient/acting agent, persisting to SQLite."""
        async with self._lock:
            msg = self._by_id.get(message_id)
            if msg is None and self._command_store is not None:
                raw = await self._command_store.get_agent_message(message_id)
                if raw is not None:
                    msg = AgentMessage.model_validate(raw)
                    self._index_message_unlocked(msg)
            if msg is None:
                raise KeyError(f"Unknown message '{message_id}'")

            acting = (agent_id or "").strip() or (
                msg.to_agent_id if msg.to_agent_id != "broadcast" else ""
            )
            if not acting:
                raise ValueError("agent_id is required when acknowledging a broadcast message")
            self._validate_endpoint(acting, "acknowledging")
            if (
                msg.to_agent_id != "broadcast"
                and acting not in (msg.to_agent_id, "orchestrator")
            ):
                raise ValueError(
                    f"Agent '{acting}' is not a valid recipient for message '{message_id}' (intended for '{msg.to_agent_id}')"
                )

            if acting not in msg.read_by:
                msg.read_by.append(acting)
            if acting not in msg.acked_by:
                msg.acked_by.append(acting)
            self._broadcast_read_by.setdefault(msg.id, set()).add(acting)
            self._broadcast_acked_by.setdefault(msg.id, set()).add(acting)

            if msg.to_agent_id != "broadcast":
                msg.read = True
            msg.acknowledged = True
            msg.delivery_status = "acknowledged"
            if not msg.acked_at_utc:
                msg.acked_at_utc = _utc_now()
            snapshot = msg.model_copy()

        if self._command_store is not None:
            await self._command_store.update_agent_message_delivery(
                snapshot.id,
                read_flag=snapshot.read,
                read_by=snapshot.read_by,
                acked_by=snapshot.acked_by,
                delivery_status=snapshot.delivery_status,
                acked_at_utc=snapshot.acked_at_utc,
            )
        return snapshot

    async def list_messages(
        self,
        *,
        to_agent_id: str | None = None,
        task_id: str | None = None,
        context_id: str | None = None,
        include_unscoped: bool = True,
        unread_only: bool = False,
        mark_read: bool = False,
        unacked_only: bool = False,
        acked: bool | None = None,
        limit: int | None = None,
    ) -> list[AgentMessage]:
        """Query messages filtered by recipient, task, context, read, or ack state."""
        pending_updates: list[AgentMessage] = []
        async with self._lock:
            matched: list[AgentMessage] = []
            for msg in self._messages:
                if to_agent_id is not None and msg.to_agent_id not in (to_agent_id, "broadcast"):
                    continue
                if task_id is not None and msg.task_id != task_id:
                    continue
                if context_id is not None:
                    msg_ctx = msg.context_id or msg.metadata.get("context_id")
                    if include_unscoped:
                        if msg_ctx is not None and msg_ctx != context_id:
                            continue
                    elif msg_ctx != context_id:
                        continue

                if msg.to_agent_id == "broadcast" and to_agent_id is not None:
                    readers = self._broadcast_read_by.setdefault(msg.id, set(msg.read_by))
                    ackers = self._broadcast_acked_by.setdefault(msg.id, set(msg.acked_by))
                    already_read = to_agent_id in readers
                    already_acked = to_agent_id in ackers
                    if unread_only and already_read:
                        continue
                    if unacked_only and already_acked:
                        continue
                    if acked is not None and already_acked is not acked:
                        continue
                    if mark_read and not already_read:
                        readers.add(to_agent_id)
                        if to_agent_id not in msg.read_by:
                            msg.read_by.append(to_agent_id)
                        if msg.delivery_status == "delivered":
                            msg.delivery_status = "read"
                        pending_updates.append(msg.model_copy())
                    view = msg.model_copy()
                    view.read = to_agent_id in readers
                    view.acknowledged = to_agent_id in ackers
                    matched.append(view)
                else:
                    already_read = msg.read or (msg.to_agent_id in msg.read_by)
                    already_acked = msg.acknowledged or bool(msg.acked_by)
                    if unread_only and already_read:
                        continue
                    if unacked_only and already_acked:
                        continue
                    if acked is not None and already_acked is not acked:
                        continue
                    if mark_read and not already_read:
                        msg.read = True
                        if msg.to_agent_id not in msg.read_by:
                            msg.read_by.append(msg.to_agent_id)
                        if msg.delivery_status == "delivered":
                            msg.delivery_status = "read"
                        pending_updates.append(msg.model_copy())
                    matched.append(msg.model_copy())

            if limit is not None and limit >= 0:
                matched = matched[-limit:] if limit > 0 else []

        if pending_updates and self._command_store is not None:
            for snap in pending_updates:
                await self._command_store.update_agent_message_delivery(
                    snap.id,
                    read_flag=snap.read,
                    read_by=snap.read_by,
                    acked_by=snap.acked_by,
                    delivery_status=snap.delivery_status,
                    acked_at_utc=snap.acked_at_utc,
                )
        return matched
