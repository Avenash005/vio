"""Persistent repository for Command Space projects, conversations, messages, tasks, and model assignments."""

from __future__ import annotations

import asyncio
import json
import sqlite3
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Literal
from uuid import uuid4

from pydantic import BaseModel, Field

from app.storage.migrations import apply_migrations


def _utc_now() -> str:
    return datetime.now(timezone.utc).isoformat()


MessageSenderType = Literal["user", "coordinator", "agent", "system"]
MessageKind = Literal[
    "instruction",
    "plan",
    "task_accepted",
    "work_started",
    "progress",
    "files_modified",
    "tool_execution",
    "test_result",
    "question",
    "blocker",
    "completion",
    "handoff",
    "error",
    "approval_request",
    "user_reply",
]


class ProjectRecord(BaseModel):
    id: str
    name: str
    description: str = ""
    repo_path: str = "."
    context_id: str
    created_at_utc: str
    updated_at_utc: str


class ConversationRecord(BaseModel):
    id: str
    project_id: str
    title: str
    created_at_utc: str
    updated_at_utc: str


class CommandMessageRecord(BaseModel):
    id: str
    conversation_id: str
    project_id: str
    sender_type: MessageSenderType
    sender_id: str
    sender_name: str
    model_id: str | None = None
    provider_id: str | None = None
    message_kind: MessageKind = "progress"
    content: str
    task_id: str | None = None
    metadata: dict[str, Any] = Field(default_factory=dict)
    created_at_utc: str


class AgentModelAssignmentRecord(BaseModel):
    agent_id: str
    model_profile_id: str | None = None
    provider_id: str | None = None
    allow_model_fallback: bool = True
    updated_at_utc: str


class CommandSpaceStore:
    """Async-safe SQLite-backed store for multi-AI Command Space persistence."""

    def __init__(self, db_path: Path) -> None:
        self._db_path = db_path.resolve()
        self._db_path.parent.mkdir(parents=True, exist_ok=True)
        self._lock = asyncio.Lock()
        self._conn = sqlite3.connect(str(self._db_path), check_same_thread=False)
        self._conn.row_factory = sqlite3.Row
        self._conn.execute("PRAGMA foreign_keys = ON;")
        self._conn.execute("PRAGMA journal_mode = WAL;")
        apply_migrations(self._conn)
        self._ensure_defaults()

    def close(self) -> None:
        self._conn.close()

    def _ensure_defaults(self) -> None:
        row = self._conn.execute("SELECT id FROM projects LIMIT 1").fetchone()
        now = _utc_now()
        if row is None:
            self._conn.execute(
                """
                INSERT INTO projects (id, name, description, repo_path, context_id, created_at_utc, updated_at_utc)
                VALUES (?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    "proj-default",
                    "Violet Workspace",
                    "Primary multi-agent engineering workspace",
                    ".",
                    "ctx-proj-default",
                    now,
                    now,
                ),
            )
            self._conn.execute(
                """
                INSERT INTO conversations (id, project_id, title, created_at_utc, updated_at_utc)
                VALUES (?, ?, ?, ?, ?)
                """,
                ("conv-default", "proj-default", "Main Command Space", now, now),
            )
            self._conn.commit()

    async def list_projects(self) -> list[ProjectRecord]:
        async with self._lock:
            rows = self._conn.execute(
                "SELECT * FROM projects ORDER BY updated_at_utc DESC"
            ).fetchall()
            return [ProjectRecord(**dict(r)) for r in rows]

    async def get_project(self, project_id: str) -> ProjectRecord | None:
        async with self._lock:
            row = self._conn.execute(
                "SELECT * FROM projects WHERE id = ?", (project_id,)
            ).fetchone()
            return ProjectRecord(**dict(row)) if row is not None else None

    async def create_project(
        self, *, name: str, description: str = "", repo_path: str = "."
    ) -> ProjectRecord:
        now = _utc_now()
        proj_id = f"proj-{uuid4().hex[:8]}"
        ctx_id = f"ctx-{proj_id}"
        async with self._lock:
            self._conn.execute(
                """
                INSERT INTO projects (id, name, description, repo_path, context_id, created_at_utc, updated_at_utc)
                VALUES (?, ?, ?, ?, ?, ?, ?)
                """,
                (proj_id, name, description, repo_path, ctx_id, now, now),
            )
            conv_id = f"conv-{uuid4().hex[:8]}"
            self._conn.execute(
                """
                INSERT INTO conversations (id, project_id, title, created_at_utc, updated_at_utc)
                VALUES (?, ?, ?, ?, ?)
                """,
                (conv_id, proj_id, f"{name} — Command Space", now, now),
            )
            self._conn.commit()
        return ProjectRecord(
            id=proj_id,
            name=name,
            description=description,
            repo_path=repo_path,
            context_id=ctx_id,
            created_at_utc=now,
            updated_at_utc=now,
        )

    async def list_conversations(self, project_id: str | None = None) -> list[ConversationRecord]:
        async with self._lock:
            if project_id:
                rows = self._conn.execute(
                    "SELECT * FROM conversations WHERE project_id = ? ORDER BY updated_at_utc DESC",
                    (project_id,),
                ).fetchall()
            else:
                rows = self._conn.execute(
                    "SELECT * FROM conversations ORDER BY updated_at_utc DESC"
                ).fetchall()
            return [ConversationRecord(**dict(r)) for r in rows]

    async def get_conversation(self, conversation_id: str) -> ConversationRecord | None:
        async with self._lock:
            row = self._conn.execute(
                "SELECT * FROM conversations WHERE id = ?", (conversation_id,)
            ).fetchone()
            return ConversationRecord(**dict(row)) if row is not None else None

    async def create_conversation(self, *, project_id: str, title: str) -> ConversationRecord:
        now = _utc_now()
        conv_id = f"conv-{uuid4().hex[:8]}"
        async with self._lock:
            proj = self._conn.execute(
                "SELECT id FROM projects WHERE id = ?", (project_id,)
            ).fetchone()
            if proj is None:
                raise KeyError(f"Unknown project '{project_id}'")
            self._conn.execute(
                """
                INSERT INTO conversations (id, project_id, title, created_at_utc, updated_at_utc)
                VALUES (?, ?, ?, ?, ?)
                """,
                (conv_id, project_id, title, now, now),
            )
            self._conn.commit()
        return ConversationRecord(
            id=conv_id,
            project_id=project_id,
            title=title,
            created_at_utc=now,
            updated_at_utc=now,
        )

    async def append_message(
        self,
        *,
        conversation_id: str,
        project_id: str,
        sender_type: MessageSenderType,
        sender_id: str,
        sender_name: str,
        message_kind: MessageKind,
        content: str,
        model_id: str | None = None,
        provider_id: str | None = None,
        task_id: str | None = None,
        metadata: dict[str, Any] | None = None,
    ) -> CommandMessageRecord:
        now = _utc_now()
        msg_id = f"cmsg-{uuid4().hex[:10]}"
        meta_json = json.dumps(metadata or {})
        async with self._lock:
            self._conn.execute(
                """
                INSERT INTO chat_messages (
                    id, conversation_id, project_id, sender_type, sender_id, sender_name,
                    model_id, provider_id, message_kind, content, task_id, metadata_json, created_at_utc
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    msg_id,
                    conversation_id,
                    project_id,
                    sender_type,
                    sender_id,
                    sender_name,
                    model_id,
                    provider_id,
                    message_kind,
                    content,
                    task_id,
                    meta_json,
                    now,
                ),
            )
            self._conn.execute(
                "UPDATE conversations SET updated_at_utc = ? WHERE id = ?",
                (now, conversation_id),
            )
            self._conn.commit()
        return CommandMessageRecord(
            id=msg_id,
            conversation_id=conversation_id,
            project_id=project_id,
            sender_type=sender_type,
            sender_id=sender_id,
            sender_name=sender_name,
            model_id=model_id,
            provider_id=provider_id,
            message_kind=message_kind,
            content=content,
            task_id=task_id,
            metadata=dict(metadata or {}),
            created_at_utc=now,
        )

    async def list_messages(self, conversation_id: str) -> list[CommandMessageRecord]:
        async with self._lock:
            rows = self._conn.execute(
                "SELECT * FROM chat_messages WHERE conversation_id = ? ORDER BY created_at_utc ASC, rowid ASC",
                (conversation_id,),
            ).fetchall()
            records: list[CommandMessageRecord] = []
            for r in rows:
                data = dict(r)
                raw_meta = data.pop("metadata_json", "{}")
                try:
                    meta = json.loads(raw_meta) if isinstance(raw_meta, str) else {}
                except ValueError:
                    meta = {}
                records.append(CommandMessageRecord(**data, metadata=meta))
            return records

    async def set_agent_model_assignment(
        self,
        agent_id: str,
        model_profile_id: str | None,
        provider_id: str | None,
        *,
        allow_model_fallback: bool = True,
    ) -> AgentModelAssignmentRecord:
        now = _utc_now()
        allow_int = 1 if allow_model_fallback else 0
        async with self._lock:
            self._conn.execute(
                """
                INSERT INTO agent_model_assignments (agent_id, model_profile_id, provider_id, allow_fallback, updated_at_utc)
                VALUES (?, ?, ?, ?, ?)
                ON CONFLICT(agent_id) DO UPDATE SET
                    model_profile_id = excluded.model_profile_id,
                    provider_id = excluded.provider_id,
                    allow_fallback = excluded.allow_fallback,
                    updated_at_utc = excluded.updated_at_utc
                """,
                (agent_id, model_profile_id, provider_id, allow_int, now),
            )
            self._conn.commit()
        return AgentModelAssignmentRecord(
            agent_id=agent_id,
            model_profile_id=model_profile_id,
            provider_id=provider_id,
            allow_model_fallback=allow_model_fallback,
            updated_at_utc=now,
        )

    async def list_agent_model_assignments(self) -> list[AgentModelAssignmentRecord]:
        async with self._lock:
            rows = self._conn.execute("SELECT * FROM agent_model_assignments").fetchall()
            records: list[AgentModelAssignmentRecord] = []
            for r in rows:
                data = dict(r)
                allow_val = data.pop("allow_fallback", 1)
                records.append(
                    AgentModelAssignmentRecord(
                        **data, allow_model_fallback=bool(allow_val)
                    )
                )
            return records

    async def upsert_task_snapshot(
        self,
        task_id: str,
        *,
        conversation_id: str | None,
        project_id: str | None,
        payload: dict[str, Any],
    ) -> None:
        now = _utc_now()
        payload_json = json.dumps(payload)
        async with self._lock:
            self._conn.execute(
                """
                INSERT INTO persisted_tasks (task_id, conversation_id, project_id, payload_json, updated_at_utc)
                VALUES (?, ?, ?, ?, ?)
                ON CONFLICT(task_id) DO UPDATE SET
                    conversation_id = excluded.conversation_id,
                    project_id = excluded.project_id,
                    payload_json = excluded.payload_json,
                    updated_at_utc = excluded.updated_at_utc
                """,
                (task_id, conversation_id, project_id, payload_json, now),
            )
            self._conn.commit()

    async def list_tasks_for_conversation(self, conversation_id: str) -> list[dict[str, Any]]:
        async with self._lock:
            rows = self._conn.execute(
                "SELECT payload_json FROM persisted_tasks WHERE conversation_id = ? ORDER BY updated_at_utc DESC",
                (conversation_id,),
            ).fetchall()
            results: list[dict[str, Any]] = []
            for r in rows:
                try:
                    results.append(json.loads(r["payload_json"]))
                except ValueError:
                    continue
            return results

    async def list_all_persisted_tasks(self) -> list[dict[str, Any]]:
        async with self._lock:
            rows = self._conn.execute(
                "SELECT payload_json FROM persisted_tasks ORDER BY rowid ASC"
            ).fetchall()
            results: list[dict[str, Any]] = []
            for r in rows:
                try:
                    results.append(json.loads(r["payload_json"]))
                except ValueError:
                    continue
            return results
