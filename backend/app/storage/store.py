"""Persistent repository for Command Space projects, conversations, messages, tasks, and model assignments."""

from __future__ import annotations

import asyncio
from concurrent.futures import Future
from functools import wraps
import json
import logging
import sqlite3
import threading
import weakref
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Literal
from uuid import uuid4

from pydantic import BaseModel, Field

from app.storage.migrations import apply_migrations

logger = logging.getLogger("violet.storage")


class _SQLiteWorker:
    """Own one SQLite connection on a dedicated event-loop thread."""

    def __init__(self) -> None:
        self._loop: asyncio.AbstractEventLoop | None = None
        self._ready = threading.Event()
        self._stopped = False
        self.connection: sqlite3.Connection | None = None
        self.thread_id: int | None = None
        self._thread = threading.Thread(
            target=self._run, name="violet-sqlite", daemon=True
        )
        self._thread.start()
        self._ready.wait()

    def _run(self) -> None:
        loop = asyncio.new_event_loop()
        asyncio.set_event_loop(loop)
        self._loop = loop
        self.thread_id = threading.get_ident()
        self._ready.set()
        loop.run_forever()
        pending = asyncio.all_tasks(loop)
        for task in pending:
            task.cancel()
        if pending:
            loop.run_until_complete(asyncio.gather(*pending, return_exceptions=True))
        loop.close()

    async def run(self, operation: Any) -> Any:
        if threading.get_ident() == self.thread_id:
            return await operation
        if self._stopped or self._loop is None:
            operation.close()
            raise RuntimeError("SQLite worker is closed")

        async def invoke() -> Any:
            return await operation

        future: Future[Any] = asyncio.run_coroutine_threadsafe(invoke(), self._loop)
        # SQLite transactions are synchronous and cannot be interrupted safely.
        # Shield the worker operation so cancellation stops the caller's wait but
        # lets an already-started transaction finish and commit/rollback normally.
        return await asyncio.shield(asyncio.wrap_future(future))

    def call(self, callback: Any) -> Any:
        if threading.get_ident() == self.thread_id:
            return callback()
        if self._stopped or self._loop is None:
            raise RuntimeError("SQLite worker is closed")

        async def invoke() -> Any:
            return callback()

        return asyncio.run_coroutine_threadsafe(invoke(), self._loop).result()

    def stop(self) -> None:
        if self._stopped:
            return
        self._stopped = True
        if self._loop is not None:
            self._loop.call_soon_threadsafe(self._loop.stop)
        if threading.current_thread() is not self._thread:
            self._thread.join()

    def shutdown(self) -> None:
        if self._stopped:
            return
        try:
            if self.connection is not None:
                self.call(self.connection.close)
        finally:
            self.stop()


def _shutdown_sqlite_worker(worker: _SQLiteWorker) -> None:
    worker.shutdown()


def _dispatch_database_methods(cls: type[Any]) -> type[Any]:
    """Run public async persistence methods on the store's single DB loop."""
    for name, method in tuple(vars(cls).items()):
        if (
            name.startswith("_")
            or name == "aclose"
            or not asyncio.iscoroutinefunction(method)
        ):
            continue

        @wraps(method)
        async def dispatch(self: Any, *args: Any, __method: Any = method, **kwargs: Any) -> Any:
            if self._closed:
                raise RuntimeError("CommandSpaceStore is closed")
            return await self._worker.run(__method(self, *args, **kwargs))

        setattr(cls, name, dispatch)
    return cls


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


@_dispatch_database_methods
class CommandSpaceStore:
    """SQLite-backed store whose connection is owned by a dedicated DB thread."""

    def __init__(self, db_path: Path) -> None:
        self._db_path = db_path.resolve()
        self._db_path.parent.mkdir(parents=True, exist_ok=True)
        self._closed = False
        self._worker = _SQLiteWorker()
        try:
            import os

            if os.name != "nt" and self._db_path.exists():
                os.chmod(self._db_path, 0o600)
        except OSError:
            pass
        try:
            self._worker.call(self._initialize_connection)
        except BaseException:
            self._worker.shutdown()
            raise
        self._conn = self._worker.connection
        self._finalizer = weakref.finalize(self, _shutdown_sqlite_worker, self._worker)

    def _initialize_connection(self) -> None:
        self._worker.connection = sqlite3.connect(str(self._db_path))
        self._conn = self._worker.connection
        try:
            self._conn.row_factory = sqlite3.Row
            self._conn.execute("PRAGMA busy_timeout = 5000;")
            self._conn.execute("PRAGMA foreign_keys = ON;")
            self._conn.execute("PRAGMA journal_mode = WAL;")
            apply_migrations(self._conn)
            self._lock = asyncio.Lock()
            self._ensure_defaults()
        except BaseException:
            self._conn.close()
            raise

    def close(self) -> None:
        if self._closed:
            return
        self._closed = True
        self._finalizer()

    async def aclose(self) -> None:
        """Close the connection and worker without blocking the application loop."""
        if self._closed:
            return
        self._closed = True
        await asyncio.to_thread(self._finalizer)

    def _ensure_defaults(self) -> None:
        row = self._conn.execute("SELECT id FROM projects LIMIT 1").fetchone()
        now = _utc_now()
        if row is None:
            with self._conn:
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
            conv_id = f"conv-{uuid4().hex[:8]}"
            with self._conn:
                self._conn.execute(
                    """
                    INSERT INTO projects (id, name, description, repo_path, context_id, created_at_utc, updated_at_utc)
                    VALUES (?, ?, ?, ?, ?, ?, ?)
                    """,
                    (proj_id, name, description, repo_path, ctx_id, now, now),
                )
                self._conn.execute(
                    """
                    INSERT INTO conversations (id, project_id, title, created_at_utc, updated_at_utc)
                    VALUES (?, ?, ?, ?, ?)
                    """,
                    (conv_id, proj_id, f"{name} — Command Space", now, now),
                )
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
            with self._conn:
                self._conn.execute(
                    """
                    INSERT INTO conversations (id, project_id, title, created_at_utc, updated_at_utc)
                    VALUES (?, ?, ?, ?, ?)
                    """,
                    (conv_id, project_id, title, now, now),
                )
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
            conv_row = self._conn.execute(
                "SELECT project_id FROM conversations WHERE id = ?",
                (conversation_id,),
            ).fetchone()
            if conv_row is None:
                raise KeyError(f"Unknown conversation '{conversation_id}'")
            effective_project_id = str(conv_row["project_id"])
            with self._conn:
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
                        effective_project_id,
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
        return CommandMessageRecord(
            id=msg_id,
            conversation_id=conversation_id,
            project_id=effective_project_id,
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

    async def list_messages(
        self, conversation_id: str, *, limit: int | None = None, offset: int = 0
    ) -> list[CommandMessageRecord]:
        async with self._lock:
            if limit is not None:
                rows = self._conn.execute(
                    "SELECT * FROM chat_messages WHERE conversation_id = ? ORDER BY created_at_utc ASC, rowid ASC LIMIT ? OFFSET ?",
                    (conversation_id, max(1, limit), max(0, offset)),
                ).fetchall()
            else:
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
                    logger.warning("Corrupt metadata_json on chat_message %s", data.get("id"))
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
            with self._conn:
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
        state = str(payload.get("state") or "") or None
        idempotency_key = payload.get("idempotency_key")
        if isinstance(idempotency_key, str) and not idempotency_key.strip():
            idempotency_key = None
        parent_task_id = payload.get("parent_task_id")
        agent_id = payload.get("agent_id")
        depends_on = payload.get("depends_on") or []

        async with self._lock:
            with self._conn:
                self._conn.execute(
                    """
                    INSERT INTO persisted_tasks (
                        task_id, conversation_id, project_id, payload_json, updated_at_utc,
                        state, idempotency_key, parent_task_id, agent_id
                    )
                    VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                    ON CONFLICT(task_id) DO UPDATE SET
                        conversation_id = excluded.conversation_id,
                        project_id = excluded.project_id,
                        payload_json = excluded.payload_json,
                        updated_at_utc = excluded.updated_at_utc,
                        state = excluded.state,
                        idempotency_key = excluded.idempotency_key,
                        parent_task_id = excluded.parent_task_id,
                        agent_id = excluded.agent_id
                    """,
                    (
                        task_id,
                        conversation_id,
                        project_id,
                        payload_json,
                        now,
                        state,
                        idempotency_key,
                        parent_task_id,
                        agent_id,
                    ),
                )
                self._conn.execute("DELETE FROM task_dependencies WHERE task_id = ?", (task_id,))
                for dep_id in depends_on:
                    if isinstance(dep_id, str) and dep_id.strip():
                        self._conn.execute(
                            """
                            INSERT OR IGNORE INTO task_dependencies (task_id, depends_on_task_id, created_at_utc)
                            VALUES (?, ?, ?)
                            """,
                            (task_id, dep_id, now),
                        )

    async def find_task_by_idempotency_key(self, idempotency_key: str) -> dict[str, Any] | None:
        async with self._lock:
            row = self._conn.execute(
                "SELECT payload_json FROM persisted_tasks WHERE idempotency_key = ?",
                (idempotency_key,),
            ).fetchone()
            if row is None:
                return None
            try:
                return json.loads(row["payload_json"])
            except ValueError:
                logger.warning("Corrupt payload_json for idempotency_key=%s", idempotency_key)
                return None

    async def list_tasks_for_conversation(
        self, conversation_id: str, *, limit: int | None = None
    ) -> list[dict[str, Any]]:
        async with self._lock:
            if limit is not None:
                rows = self._conn.execute(
                    "SELECT payload_json FROM persisted_tasks WHERE conversation_id = ? ORDER BY updated_at_utc DESC LIMIT ?",
                    (conversation_id, max(1, limit)),
                ).fetchall()
            else:
                rows = self._conn.execute(
                    "SELECT payload_json FROM persisted_tasks WHERE conversation_id = ? ORDER BY updated_at_utc DESC",
                    (conversation_id,),
                ).fetchall()
            results: list[dict[str, Any]] = []
            for r in rows:
                try:
                    results.append(json.loads(r["payload_json"]))
                except ValueError:
                    logger.warning("Corrupt payload_json in persisted_tasks for conversation %s", conversation_id)
                    continue
            return results

    async def list_all_persisted_tasks(self) -> list[dict[str, Any]]:
        async with self._lock:
            rows = self._conn.execute(
                "SELECT task_id, payload_json FROM persisted_tasks ORDER BY rowid ASC"
            ).fetchall()
            results: list[dict[str, Any]] = []
            for r in rows:
                try:
                    results.append(json.loads(r["payload_json"]))
                except ValueError:
                    logger.warning("Corrupt payload_json in persisted_tasks task_id=%s", r["task_id"])
                    continue
            return results

    # --- Shared Context & Agent Memory ---

    async def set_shared_context(
        self, context_id: str, key: str, value: Any, *, author_agent_id: str | None = None
    ) -> None:
        now = _utc_now()
        value_json = json.dumps(value)
        async with self._lock:
            with self._conn:
                self._conn.execute(
                    """
                    INSERT INTO shared_context (context_id, key, value_json, author_agent_id, updated_at_utc)
                    VALUES (?, ?, ?, ?, ?)
                    ON CONFLICT(context_id, key) DO UPDATE SET
                        value_json = excluded.value_json,
                        author_agent_id = excluded.author_agent_id,
                        updated_at_utc = excluded.updated_at_utc
                    """,
                    (context_id, key, value_json, author_agent_id, now),
                )

    async def delete_shared_context(self, context_id: str, key: str) -> None:
        async with self._lock:
            with self._conn:
                self._conn.execute(
                    "DELETE FROM shared_context WHERE context_id = ? AND key = ?",
                    (context_id, key),
                )

    async def list_all_shared_context(self) -> list[dict[str, Any]]:
        async with self._lock:
            rows = self._conn.execute("SELECT * FROM shared_context").fetchall()
            out: list[dict[str, Any]] = []
            for r in rows:
                try:
                    val = json.loads(r["value_json"])
                except ValueError:
                    val = None
                out.append(
                    {
                        "context_id": r["context_id"],
                        "key": r["key"],
                        "value": val,
                        "author_agent_id": r["author_agent_id"],
                        "updated_at_utc": r["updated_at_utc"],
                    }
                )
            return out

    async def set_agent_memory(self, agent_id: str, key: str, value: Any) -> None:
        now = _utc_now()
        value_json = json.dumps(value)
        async with self._lock:
            with self._conn:
                self._conn.execute(
                    """
                    INSERT INTO agent_memory (agent_id, key, value_json, updated_at_utc)
                    VALUES (?, ?, ?, ?)
                    ON CONFLICT(agent_id, key) DO UPDATE SET
                        value_json = excluded.value_json,
                        updated_at_utc = excluded.updated_at_utc
                    """,
                    (agent_id, key, value_json, now),
                )

    async def list_all_agent_memory(self) -> dict[str, dict[str, Any]]:
        async with self._lock:
            rows = self._conn.execute("SELECT * FROM agent_memory").fetchall()
            memory: dict[str, dict[str, Any]] = {}
            for r in rows:
                try:
                    val = json.loads(r["value_json"])
                except ValueError:
                    val = None
                memory.setdefault(r["agent_id"], {})[r["key"]] = val
            return memory

    # --- Agent Sessions & Assignments ---

    async def upsert_agent_session(
        self,
        *,
        session_id: str,
        task_id: str,
        agent_id: str,
        conversation_id: str | None,
        project_id: str | None,
        state: str,
        model_id: str | None = None,
        provider_id: str | None = None,
        iteration: int = 0,
        checkpoint: dict[str, Any] | None = None,
        ended_at_utc: str | None = None,
    ) -> None:
        now = _utc_now()
        checkpoint_json = json.dumps(checkpoint or {})
        async with self._lock:
            with self._conn:
                self._conn.execute(
                    """
                    INSERT INTO agent_sessions (
                        session_id, task_id, agent_id, conversation_id, project_id, state,
                        model_id, provider_id, iteration, checkpoint_json, started_at_utc, updated_at_utc, ended_at_utc
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    ON CONFLICT(session_id) DO UPDATE SET
                        agent_id = excluded.agent_id,
                        state = excluded.state,
                        model_id = excluded.model_id,
                        provider_id = excluded.provider_id,
                        iteration = excluded.iteration,
                        checkpoint_json = excluded.checkpoint_json,
                        updated_at_utc = excluded.updated_at_utc,
                        ended_at_utc = excluded.ended_at_utc
                    """,
                    (
                        session_id,
                        task_id,
                        agent_id,
                        conversation_id,
                        project_id,
                        state,
                        model_id,
                        provider_id,
                        iteration,
                        checkpoint_json,
                        now,
                        now,
                        ended_at_utc,
                    ),
                )

    async def list_agent_sessions(self, *, task_id: str | None = None, limit: int = 100) -> list[dict[str, Any]]:
        async with self._lock:
            if task_id:
                rows = self._conn.execute(
                    "SELECT * FROM agent_sessions WHERE task_id = ? ORDER BY updated_at_utc DESC LIMIT ?",
                    (task_id, max(1, limit)),
                ).fetchall()
            else:
                rows = self._conn.execute(
                    "SELECT * FROM agent_sessions ORDER BY updated_at_utc DESC LIMIT ?",
                    (max(1, limit),),
                ).fetchall()
            out: list[dict[str, Any]] = []
            for r in rows:
                d = dict(r)
                try:
                    d["checkpoint"] = json.loads(d.pop("checkpoint_json", "{}"))
                except ValueError:
                    d["checkpoint"] = {}
                out.append(d)
            return out

    async def record_agent_assignment(
        self,
        *,
        task_id: str,
        agent_id: str,
        model_profile_id: str | None = None,
        assigned_by: str = "scheduler",
        reason: str = "",
    ) -> None:
        now = _utc_now()
        assign_id = f"assign-{uuid4().hex[:10]}"
        async with self._lock:
            with self._conn:
                self._conn.execute(
                    """
                    INSERT INTO agent_assignments (id, task_id, agent_id, model_profile_id, assigned_by, reason, created_at_utc)
                    VALUES (?, ?, ?, ?, ?, ?, ?)
                    """,
                    (assign_id, task_id, agent_id, model_profile_id, assigned_by, reason, now),
                )

    # --- Model Usage, Execution Logs, Tool Calls, Errors ---

    async def record_model_usage(
        self,
        *,
        provider_id: str,
        model_id: str,
        model_name: str = "",
        task_id: str | None = None,
        agent_id: str | None = None,
        prompt_tokens: int = 0,
        completion_tokens: int = 0,
        total_tokens: int = 0,
        latency_ms: float = 0.0,
        ttft_ms: float | None = None,
        tokens_per_second: float | None = None,
        load_duration_ms: float | None = None,
        success: bool = True,
        error_category: str | None = None,
        error_message: str | None = None,
    ) -> None:
        now = _utc_now()
        row_id = f"mu-{uuid4().hex[:10]}"
        async with self._lock:
            with self._conn:
                self._conn.execute(
                    """
                    INSERT INTO model_usage_logs (
                        id, task_id, agent_id, provider_id, model_id, model_name,
                        prompt_tokens, completion_tokens, total_tokens, latency_ms,
                        ttft_ms, tokens_per_second, load_duration_ms, success,
                        error_category, error_message, created_at_utc
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        row_id,
                        task_id,
                        agent_id,
                        provider_id,
                        model_id,
                        model_name,
                        prompt_tokens,
                        completion_tokens,
                        total_tokens,
                        latency_ms,
                        ttft_ms,
                        tokens_per_second,
                        load_duration_ms,
                        1 if success else 0,
                        error_category,
                        error_message,
                        now,
                    ),
                )

    async def list_model_usage_logs(self, *, limit: int = 200) -> list[dict[str, Any]]:
        async with self._lock:
            rows = self._conn.execute(
                "SELECT * FROM model_usage_logs ORDER BY created_at_utc DESC, rowid DESC LIMIT ?",
                (max(1, limit),),
            ).fetchall()
            return [dict(r) for r in rows]

    async def record_execution_log(
        self,
        *,
        log_id: str,
        task_id: str,
        agent_id: str,
        event: str,
        detail: str = "",
        level: str = "INFO",
        metadata: dict[str, Any] | None = None,
        timestamp_utc: str | None = None,
    ) -> None:
        ts = timestamp_utc or _utc_now()
        meta_json = json.dumps(metadata or {})
        async with self._lock:
            with self._conn:
                self._conn.execute(
                    """
                    INSERT OR REPLACE INTO execution_logs (
                        id, task_id, agent_id, event, detail, level, metadata_json, timestamp_utc
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (log_id, task_id, agent_id, event, detail, level, meta_json, ts),
                )

    async def list_execution_logs(
        self, *, task_id: str | None = None, limit: int = 200
    ) -> list[dict[str, Any]]:
        async with self._lock:
            if task_id:
                rows = self._conn.execute(
                    "SELECT * FROM execution_logs WHERE task_id = ? ORDER BY timestamp_utc DESC, rowid DESC LIMIT ?",
                    (task_id, max(1, limit)),
                ).fetchall()
            else:
                rows = self._conn.execute(
                    "SELECT * FROM execution_logs ORDER BY timestamp_utc DESC, rowid DESC LIMIT ?",
                    (max(1, limit),),
                ).fetchall()
            out: list[dict[str, Any]] = []
            for r in rows:
                d = dict(r)
                try:
                    d["metadata"] = json.loads(d.pop("metadata_json", "{}"))
                except ValueError:
                    d["metadata"] = {}
                out.append(d)
            return list(reversed(out))

    async def record_tool_call(
        self,
        *,
        audit_id: str,
        task_id: str | None,
        agent_id: str,
        tool_id: str,
        category: str,
        allowed: bool,
        requires_approval: bool,
        approved_by: str | None,
        success: bool,
        duration_ms: float,
        arguments: dict[str, Any],
        output: Any = None,
        error: str | None = None,
        timestamp_utc: str | None = None,
    ) -> None:
        ts = timestamp_utc or _utc_now()
        args_json = json.dumps(arguments, default=str)
        out_json = json.dumps(output, default=str) if output is not None else "{}"
        async with self._lock:
            with self._conn:
                self._conn.execute(
                    """
                    INSERT OR REPLACE INTO tool_calls (
                        id, task_id, agent_id, tool_id, category, allowed, requires_approval,
                        approved_by, success, duration_ms, arguments_json, output_json, error, timestamp_utc
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        audit_id,
                        task_id,
                        agent_id,
                        tool_id,
                        category,
                        1 if allowed else 0,
                        1 if requires_approval else 0,
                        approved_by,
                        1 if success else 0,
                        duration_ms,
                        args_json,
                        out_json,
                        error,
                        ts,
                    ),
                )

    async def list_tool_calls(
        self, *, agent_id: str | None = None, task_id: str | None = None, limit: int = 100
    ) -> list[dict[str, Any]]:
        async with self._lock:
            clauses: list[str] = []
            params: list[Any] = []
            if agent_id:
                clauses.append("agent_id = ?")
                params.append(agent_id)
            if task_id:
                clauses.append("task_id = ?")
                params.append(task_id)
            where = f"WHERE {' AND '.join(clauses)}" if clauses else ""
            params.append(max(1, limit))
            rows = self._conn.execute(
                f"SELECT * FROM tool_calls {where} ORDER BY timestamp_utc DESC, rowid DESC LIMIT ?",
                tuple(params),
            ).fetchall()
            out: list[dict[str, Any]] = []
            for r in rows:
                d = dict(r)
                try:
                    d["arguments"] = json.loads(d.pop("arguments_json", "{}"))
                except ValueError:
                    d["arguments"] = {}
                try:
                    d["output"] = json.loads(d.pop("output_json", "{}"))
                except ValueError:
                    d["output"] = {}
                d["allowed"] = bool(d["allowed"])
                d["requires_approval"] = bool(d["requires_approval"])
                d["success"] = bool(d["success"])
                out.append(d)
            return out

    # --- QA Results, Approvals, GitHub Publications, Error Retries ---

    async def record_qa_result(
        self,
        *,
        task_id: str,
        project_id: str | None,
        passed: bool,
        passed_checks: list[str],
        failed_checks: list[str],
        warnings: list[str],
        evidence: dict[str, Any],
        suggested_corrections: list[str],
        duration_ms: float = 0.0,
    ) -> str:
        now = _utc_now()
        qa_id = f"qa-{uuid4().hex[:10]}"
        async with self._lock:
            with self._conn:
                self._conn.execute(
                    """
                    INSERT INTO qa_results (
                        id, task_id, project_id, passed, passed_checks_json, failed_checks_json,
                        warnings_json, evidence_json, suggested_corrections_json, duration_ms, created_at_utc
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        qa_id,
                        task_id,
                        project_id,
                        1 if passed else 0,
                        json.dumps(passed_checks),
                        json.dumps(failed_checks),
                        json.dumps(warnings),
                        json.dumps(evidence, default=str),
                        json.dumps(suggested_corrections),
                        duration_ms,
                        now,
                    ),
                )
        return qa_id

    async def list_qa_results(self, *, task_id: str | None = None, limit: int = 50) -> list[dict[str, Any]]:
        async with self._lock:
            if task_id:
                rows = self._conn.execute(
                    "SELECT * FROM qa_results WHERE task_id = ? ORDER BY created_at_utc DESC LIMIT ?",
                    (task_id, max(1, limit)),
                ).fetchall()
            else:
                rows = self._conn.execute(
                    "SELECT * FROM qa_results ORDER BY created_at_utc DESC LIMIT ?",
                    (max(1, limit),),
                ).fetchall()
            out: list[dict[str, Any]] = []
            for r in rows:
                out.append(
                    {
                        "id": r["id"],
                        "task_id": r["task_id"],
                        "project_id": r["project_id"],
                        "passed": bool(r["passed"]),
                        "passed_checks": json.loads(r["passed_checks_json"]),
                        "failed_checks": json.loads(r["failed_checks_json"]),
                        "warnings": json.loads(r["warnings_json"]),
                        "evidence": json.loads(r["evidence_json"]),
                        "suggested_corrections": json.loads(r["suggested_corrections_json"]),
                        "duration_ms": r["duration_ms"],
                        "created_at_utc": r["created_at_utc"],
                    }
                )
            return out

    async def create_approval_record(
        self,
        *,
        task_id: str | None,
        action: str,
        requested_by: str,
        metadata: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        now = _utc_now()
        approval_id = f"apr-{uuid4().hex[:10]}"
        meta_json = json.dumps(metadata or {}, default=str)
        async with self._lock:
            with self._conn:
                self._conn.execute(
                    """
                    INSERT INTO approval_records (
                        id, task_id, action, requested_by, status, metadata_json, created_at_utc
                    ) VALUES (?, ?, ?, ?, 'pending', ?, ?)
                    """,
                    (approval_id, task_id, action, requested_by, meta_json, now),
                )
        return {
            "id": approval_id,
            "task_id": task_id,
            "action": action,
            "requested_by": requested_by,
            "status": "pending",
            "approved_by": None,
            "comment": None,
            "metadata": dict(metadata or {}),
            "created_at_utc": now,
            "decided_at_utc": None,
        }

    async def decide_approval_record(
        self,
        approval_id: str,
        *,
        approved: bool,
        approved_by: str,
        comment: str | None = None,
    ) -> dict[str, Any] | None:
        now = _utc_now()
        status = "approved" if approved else "rejected"
        async with self._lock:
            row = self._conn.execute(
                "SELECT * FROM approval_records WHERE id = ?", (approval_id,)
            ).fetchone()
            if row is None:
                return None
            with self._conn:
                self._conn.execute(
                    """
                    UPDATE approval_records
                    SET status = ?, approved_by = ?, comment = ?, decided_at_utc = ?
                    WHERE id = ?
                    """,
                    (status, approved_by, comment, now, approval_id),
                )
            updated = self._conn.execute(
                "SELECT * FROM approval_records WHERE id = ?", (approval_id,)
            ).fetchone()
            d = dict(updated)
            d["metadata"] = json.loads(d.pop("metadata_json", "{}"))
            return d

    async def get_approval_record(self, approval_id: str) -> dict[str, Any] | None:
        async with self._lock:
            row = self._conn.execute(
                "SELECT * FROM approval_records WHERE id = ?", (approval_id,)
            ).fetchone()
            if row is None:
                return None
            d = dict(row)
            try:
                d["metadata"] = json.loads(d.pop("metadata_json", "{}"))
            except ValueError:
                d["metadata"] = {}
            return d

    async def consume_approval_record(self, approval_id: str) -> bool:
        """Atomically mark an approved record as consumed so HTTP approval_id cannot be replayed."""
        now = _utc_now()
        async with self._lock:
            with self._conn:
                cur = self._conn.execute(
                    """
                    UPDATE approval_records
                    SET status = 'consumed', decided_at_utc = COALESCE(decided_at_utc, ?)
                    WHERE id = ? AND status = 'approved'
                    """,
                    (now, approval_id),
                )
                return cur.rowcount > 0

    async def list_approval_records(
        self, *, task_id: str | None = None, status: str | None = None, limit: int = 100
    ) -> list[dict[str, Any]]:
        async with self._lock:
            clauses: list[str] = []
            params: list[Any] = []
            if task_id:
                clauses.append("task_id = ?")
                params.append(task_id)
            if status:
                clauses.append("status = ?")
                params.append(status)
            where = f"WHERE {' AND '.join(clauses)}" if clauses else ""
            params.append(max(1, limit))
            rows = self._conn.execute(
                f"SELECT * FROM approval_records {where} ORDER BY created_at_utc DESC LIMIT ?",
                tuple(params),
            ).fetchall()
            out: list[dict[str, Any]] = []
            for r in rows:
                d = dict(r)
                try:
                    d["metadata"] = json.loads(d.pop("metadata_json", "{}"))
                except ValueError:
                    d["metadata"] = {}
                out.append(d)
            return out

    async def upsert_github_publication(
        self,
        *,
        pub_id: str | None = None,
        task_id: str | None,
        project_id: str | None,
        owner: str = "",
        repo: str = "",
        branch: str = "",
        base_branch: str = "main",
        commit_sha: str | None = None,
        pr_number: int | None = None,
        pr_url: str | None = None,
        status: str = "pending",
        error: str | None = None,
    ) -> str:
        now = _utc_now()
        pid = pub_id or f"ghpub-{uuid4().hex[:10]}"
        async with self._lock:
            with self._conn:
                self._conn.execute(
                    """
                    INSERT INTO github_publications (
                        id, task_id, project_id, owner, repo, branch, base_branch,
                        commit_sha, pr_number, pr_url, status, error, created_at_utc, updated_at_utc
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    ON CONFLICT(id) DO UPDATE SET
                        owner = COALESCE(NULLIF(excluded.owner, ''), github_publications.owner),
                        repo = COALESCE(NULLIF(excluded.repo, ''), github_publications.repo),
                        branch = COALESCE(NULLIF(excluded.branch, ''), github_publications.branch),
                        commit_sha = COALESCE(excluded.commit_sha, github_publications.commit_sha),
                        pr_number = COALESCE(excluded.pr_number, github_publications.pr_number),
                        pr_url = COALESCE(excluded.pr_url, github_publications.pr_url),
                        status = excluded.status,
                        error = excluded.error,
                        updated_at_utc = excluded.updated_at_utc
                    """,
                    (
                        pid,
                        task_id,
                        project_id,
                        owner,
                        repo,
                        branch,
                        base_branch,
                        commit_sha,
                        pr_number,
                        pr_url,
                        status,
                        error,
                        now,
                        now,
                    ),
                )
        return pid

    async def list_github_publications(
        self, *, project_id: str | None = None, task_id: str | None = None, limit: int = 50
    ) -> list[dict[str, Any]]:
        async with self._lock:
            clauses: list[str] = []
            params: list[Any] = []
            if project_id:
                clauses.append("project_id = ?")
                params.append(project_id)
            if task_id:
                clauses.append("task_id = ?")
                params.append(task_id)
            where = f"WHERE {' AND '.join(clauses)}" if clauses else ""
            params.append(max(1, limit))
            rows = self._conn.execute(
                f"SELECT * FROM github_publications {where} ORDER BY updated_at_utc DESC LIMIT ?",
                tuple(params),
            ).fetchall()
            return [dict(r) for r in rows]

    async def record_error_retry(
        self,
        *,
        task_id: str,
        attempt: int,
        failure_category: str,
        error_message: str,
        retryable: bool,
        backoff_seconds: float,
    ) -> None:
        now = _utc_now()
        row_id = f"err-{uuid4().hex[:10]}"
        async with self._lock:
            with self._conn:
                self._conn.execute(
                    """
                    INSERT INTO error_retries (
                        id, task_id, attempt, failure_category, error_message, retryable, backoff_seconds, created_at_utc
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (row_id, task_id, attempt, failure_category, error_message, 1 if retryable else 0, backoff_seconds, now),
                )

    async def list_error_retries(self, *, task_id: str | None = None, limit: int = 100) -> list[dict[str, Any]]:
        async with self._lock:
            if task_id:
                rows = self._conn.execute(
                    "SELECT * FROM error_retries WHERE task_id = ? ORDER BY created_at_utc DESC LIMIT ?",
                    (task_id, max(1, limit)),
                ).fetchall()
            else:
                rows = self._conn.execute(
                    "SELECT * FROM error_retries ORDER BY created_at_utc DESC LIMIT ?",
                    (max(1, limit),),
                ).fetchall()
            return [dict(r) for r in rows]

    # --- Persistent Agent MessageBus ---

    @staticmethod
    def _row_to_agent_message(row: sqlite3.Row) -> dict[str, Any]:
        d = dict(row)
        try:
            metadata = json.loads(d.pop("metadata_json", "{}"))
        except ValueError:
            metadata = {}
        try:
            read_by = json.loads(d.pop("read_by_json", "[]"))
        except ValueError:
            read_by = []
        try:
            acked_by = json.loads(d.pop("acked_by_json", "[]"))
        except ValueError:
            acked_by = []
        d["metadata"] = metadata if isinstance(metadata, dict) else {}
        d["read_by"] = [str(x) for x in read_by] if isinstance(read_by, list) else []
        d["acked_by"] = [str(x) for x in acked_by] if isinstance(acked_by, list) else []
        d["read"] = bool(d.pop("read_flag", 0))
        d["acknowledged"] = d.get("delivery_status") == "acknowledged" or bool(d["acked_by"])
        return d

    async def insert_agent_message(self, message: dict[str, Any]) -> tuple[dict[str, Any], bool]:
        """Persist a message atomically, returning (record, deduplicated)."""
        idem_key = message.get("idempotency_key")
        meta_json = json.dumps(message.get("metadata") or {})
        read_by_json = json.dumps(message.get("read_by") or [])
        acked_by_json = json.dumps(message.get("acked_by") or [])
        created_at = str(message.get("created_at_utc") or _utc_now())
        updated_at = str(message.get("updated_at_utc") or created_at)

        async with self._lock:
            if idem_key:
                existing = self._conn.execute(
                    "SELECT * FROM agent_messages WHERE idempotency_key = ? LIMIT 1",
                    (idem_key,),
                ).fetchone()
                if existing is not None:
                    return self._row_to_agent_message(existing), True

            try:
                with self._conn:
                    self._conn.execute(
                        """
                        INSERT INTO agent_messages (
                            id, from_agent_id, to_agent_id, task_id, context_id,
                            message_type, content, metadata_json, idempotency_key,
                            delivery_status, read_flag, read_by_json, acked_by_json,
                            created_at_utc, updated_at_utc, acked_at_utc
                        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                        """,
                        (
                            message["id"],
                            message["from_agent_id"],
                            message["to_agent_id"],
                            message.get("task_id"),
                            message.get("context_id"),
                            message["message_type"],
                            message["content"],
                            meta_json,
                            idem_key,
                            message.get("delivery_status") or "delivered",
                            1 if message.get("read") else 0,
                            read_by_json,
                            acked_by_json,
                            created_at,
                            updated_at,
                            message.get("acked_at_utc"),
                        ),
                    )
            except sqlite3.IntegrityError:
                if idem_key:
                    existing = self._conn.execute(
                        "SELECT * FROM agent_messages WHERE idempotency_key = ? LIMIT 1",
                        (idem_key,),
                    ).fetchone()
                    if existing is not None:
                        return self._row_to_agent_message(existing), True
                raise

            saved = self._conn.execute(
                "SELECT * FROM agent_messages WHERE id = ?",
                (message["id"],),
            ).fetchone()
            assert saved is not None
            return self._row_to_agent_message(saved), False

    async def get_agent_message(self, message_id: str) -> dict[str, Any] | None:
        async with self._lock:
            row = self._conn.execute(
                "SELECT * FROM agent_messages WHERE id = ?",
                (message_id,),
            ).fetchone()
            return self._row_to_agent_message(row) if row is not None else None

    async def find_agent_message_by_idempotency_key(
        self, idempotency_key: str
    ) -> dict[str, Any] | None:
        async with self._lock:
            row = self._conn.execute(
                "SELECT * FROM agent_messages WHERE idempotency_key = ? LIMIT 1",
                (idempotency_key,),
            ).fetchone()
            return self._row_to_agent_message(row) if row is not None else None

    async def list_agent_messages(
        self,
        *,
        to_agent_id: str | None = None,
        task_id: str | None = None,
        context_id: str | None = None,
        limit: int = 2000,
    ) -> list[dict[str, Any]]:
        async with self._lock:
            clauses: list[str] = []
            params: list[Any] = []
            if to_agent_id is not None:
                clauses.append("to_agent_id IN (?, 'broadcast')")
                params.append(to_agent_id)
            if task_id is not None:
                clauses.append("task_id = ?")
                params.append(task_id)
            if context_id is not None:
                clauses.append("context_id = ?")
                params.append(context_id)
            where = f"WHERE {' AND '.join(clauses)}" if clauses else ""
            params.append(max(1, limit))
            rows = self._conn.execute(
                f"SELECT * FROM agent_messages {where} ORDER BY created_at_utc ASC, rowid ASC LIMIT ?",
                tuple(params),
            ).fetchall()
            return [self._row_to_agent_message(r) for r in rows]

    async def update_agent_message_delivery(
        self,
        message_id: str,
        *,
        read_flag: bool,
        read_by: list[str],
        acked_by: list[str],
        delivery_status: str,
        acked_at_utc: str | None,
    ) -> dict[str, Any] | None:
        now = _utc_now()
        async with self._lock:
            with self._conn:
                cur = self._conn.execute(
                    """
                    UPDATE agent_messages
                    SET read_flag = ?,
                        read_by_json = ?,
                        acked_by_json = ?,
                        delivery_status = ?,
                        acked_at_utc = ?,
                        updated_at_utc = ?
                    WHERE id = ?
                    """,
                    (
                        1 if read_flag else 0,
                        json.dumps(read_by),
                        json.dumps(acked_by),
                        delivery_status,
                        acked_at_utc,
                        now,
                        message_id,
                    ),
                )
                if cur.rowcount == 0:
                    return None
            row = self._conn.execute(
                "SELECT * FROM agent_messages WHERE id = ?",
                (message_id,),
            ).fetchone()
            return self._row_to_agent_message(row) if row is not None else None

    @staticmethod
    def _row_to_tool_execution(row: sqlite3.Row) -> dict[str, Any]:
        return {
            "execution_id": row["execution_id"],
            "task_id": row["task_id"],
            "agent_id": row["agent_id"],
            "tool_id": row["tool_id"],
            "scope": row["scope"],
            "iteration": int(row["iteration"]),
            "step_index": int(row["step_index"]),
            "non_idempotent": bool(row["non_idempotent"]),
            "external_side_effect": bool(row["external_side_effect"]),
            "status": row["status"],
            "arguments": json.loads(row["arguments_json"] or "{}"),
            "output": json.loads(row["output_json"]) if row["output_json"] is not None else None,
            "audit_id": row["audit_id"],
            "error": row["error"],
            "started_at_utc": row["started_at_utc"],
            "completed_at_utc": row["completed_at_utc"],
            "updated_at_utc": row["updated_at_utc"],
        }

    async def get_tool_execution(self, execution_id: str) -> dict[str, Any] | None:
        async with self._lock:
            row = self._conn.execute(
                "SELECT * FROM tool_executions WHERE execution_id = ?",
                (execution_id,),
            ).fetchone()
            return self._row_to_tool_execution(row) if row is not None else None

    async def list_tool_executions(
        self,
        *,
        task_id: str | None = None,
        status: str | None = None,
        limit: int = 200,
    ) -> list[dict[str, Any]]:
        clauses: list[str] = []
        params: list[Any] = []
        if task_id is not None:
            clauses.append("task_id = ?")
            params.append(task_id)
        if status is not None:
            clauses.append("status = ?")
            params.append(status)
        where_sql = f"WHERE {' AND '.join(clauses)}" if clauses else ""
        sql = f"SELECT * FROM tool_executions {where_sql} ORDER BY started_at_utc ASC LIMIT ?"
        params.append(max(1, limit))
        async with self._lock:
            rows = self._conn.execute(sql, tuple(params)).fetchall()
            return [self._row_to_tool_execution(r) for r in rows]

    async def start_tool_execution(
        self,
        *,
        execution_id: str,
        task_id: str,
        agent_id: str,
        tool_id: str,
        scope: str,
        iteration: int,
        step_index: int,
        non_idempotent: bool,
        external_side_effect: bool,
        arguments: dict[str, Any],
        status: str = "started",
    ) -> dict[str, Any]:
        now = _utc_now()
        args_json = json.dumps(arguments, sort_keys=True, default=str)
        async with self._lock:
            with self._conn:
                self._conn.execute(
                    """
                    INSERT INTO tool_executions (
                        execution_id, task_id, agent_id, tool_id, scope, iteration, step_index,
                        non_idempotent, external_side_effect, status, arguments_json,
                        output_json, audit_id, error, started_at_utc, completed_at_utc, updated_at_utc
                    )
                    VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, NULL, NULL, NULL, ?, NULL, ?)
                    ON CONFLICT(execution_id) DO UPDATE SET
                        non_idempotent = excluded.non_idempotent,
                        external_side_effect = excluded.external_side_effect,
                        status = excluded.status,
                        error = NULL,
                        started_at_utc = excluded.started_at_utc,
                        updated_at_utc = excluded.updated_at_utc
                    """,
                    (
                        execution_id,
                        task_id,
                        agent_id,
                        tool_id,
                        scope,
                        iteration,
                        step_index,
                        1 if non_idempotent else 0,
                        1 if external_side_effect else 0,
                        status,
                        args_json,
                        now,
                        now,
                    ),
                )
            row = self._conn.execute(
                "SELECT * FROM tool_executions WHERE execution_id = ?",
                (execution_id,),
            ).fetchone()
            assert row is not None
            return self._row_to_tool_execution(row)

    async def complete_tool_execution(
        self,
        execution_id: str,
        *,
        output: dict[str, Any],
        audit_id: str | None = None,
    ) -> dict[str, Any] | None:
        now = _utc_now()
        out_json = json.dumps(output, default=str)
        async with self._lock:
            with self._conn:
                cur = self._conn.execute(
                    """
                    UPDATE tool_executions
                    SET status = 'completed',
                        output_json = ?,
                        audit_id = ?,
                        error = NULL,
                        completed_at_utc = ?,
                        updated_at_utc = ?
                    WHERE execution_id = ?
                    """,
                    (out_json, audit_id, now, now, execution_id),
                )
                if cur.rowcount == 0:
                    return None
            row = self._conn.execute(
                "SELECT * FROM tool_executions WHERE execution_id = ?",
                (execution_id,),
            ).fetchone()
            return self._row_to_tool_execution(row) if row is not None else None

    async def fail_tool_execution(
        self,
        execution_id: str,
        *,
        error: str,
        status: str = "failed",
    ) -> dict[str, Any] | None:
        now = _utc_now()
        async with self._lock:
            with self._conn:
                cur = self._conn.execute(
                    """
                    UPDATE tool_executions
                    SET status = ?,
                        error = ?,
                        updated_at_utc = ?
                    WHERE execution_id = ?
                    """,
                    (status, error, now, execution_id),
                )
                if cur.rowcount == 0:
                    return None
            row = self._conn.execute(
                "SELECT * FROM tool_executions WHERE execution_id = ?",
                (execution_id,),
            ).fetchone()
            return self._row_to_tool_execution(row) if row is not None else None

    @staticmethod
    def _row_to_review_finding(row: sqlite3.Row) -> dict[str, Any]:
        return {
            "finding_id": row["finding_id"],
            "severity": row["severity"],
            "category": row["category"],
            "file_path": row["file_path"],
            "start_line": int(row["start_line"]),
            "end_line": int(row["end_line"]),
            "description": row["description"],
            "technical_reasoning": row["technical_reasoning"],
            "reproduction": row["reproduction"],
            "remediation": row["remediation"],
            "confidence": float(row["confidence"]),
            "source": row["source"],
            "evidence_excerpt": row["evidence_excerpt"],
        }

    def _row_to_review_report(self, row: sqlite3.Row) -> dict[str, Any]:
        report = json.loads(row["report_json"])
        finding_rows = self._conn.execute(
            "SELECT * FROM review_findings WHERE review_id = ? ORDER BY start_line ASC, finding_id ASC",
            (row["review_id"],),
        ).fetchall()
        if finding_rows:
            report["findings"] = [self._row_to_review_finding(fr) for fr in finding_rows]
        return report

    async def find_review_by_fingerprint(self, fingerprint: str) -> dict[str, Any] | None:
        if not fingerprint.strip():
            return None
        async with self._lock:
            row = self._conn.execute(
                "SELECT * FROM review_reports WHERE fingerprint = ? LIMIT 1",
                (fingerprint.strip(),),
            ).fetchone()
            return self._row_to_review_report(row) if row is not None else None

    async def get_review_report(self, review_id: str) -> dict[str, Any] | None:
        async with self._lock:
            row = self._conn.execute(
                "SELECT * FROM review_reports WHERE review_id = ?",
                (review_id,),
            ).fetchone()
            return self._row_to_review_report(row) if row is not None else None

    async def upsert_review_report(self, report: dict[str, Any]) -> dict[str, Any]:
        review_id = str(report["review_id"])
        fp = report.get("fingerprint")
        clean_fp = str(fp).strip() if isinstance(fp, str) and fp.strip() else None
        now = _utc_now()
        created = str(report.get("created_at_utc") or now)
        updated = str(report.get("updated_at_utc") or now)
        findings = list(report.get("findings") or [])

        async with self._lock:
            if clean_fp is not None:
                existing = self._conn.execute(
                    "SELECT * FROM review_reports WHERE fingerprint = ? LIMIT 1",
                    (clean_fp,),
                ).fetchone()
                if existing is not None:
                    return self._row_to_review_report(existing)

            with self._conn:
                self._conn.execute(
                    """
                    INSERT INTO review_reports (
                        review_id, task_id, conversation_id, project_id, reviewer_agent_id,
                        status, workspace_root, fingerprint, inspected_files_json,
                        skipped_files_json, checks_json, model_id, provider_id,
                        summary, report_json, created_at_utc, updated_at_utc
                    )
                    VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    ON CONFLICT(review_id) DO UPDATE SET
                        status = excluded.status,
                        inspected_files_json = excluded.inspected_files_json,
                        skipped_files_json = excluded.skipped_files_json,
                        checks_json = excluded.checks_json,
                        model_id = excluded.model_id,
                        provider_id = excluded.provider_id,
                        summary = excluded.summary,
                        report_json = excluded.report_json,
                        updated_at_utc = excluded.updated_at_utc
                    """,
                    (
                        review_id,
                        report.get("task_id"),
                        report.get("conversation_id"),
                        report.get("project_id"),
                        str(report.get("reviewer_agent_id") or "code_reviewer"),
                        str(report.get("status") or "BLOCKED"),
                        report.get("workspace_root"),
                        clean_fp,
                        json.dumps(report.get("inspected_files") or [], default=str),
                        json.dumps(report.get("skipped_files") or [], default=str),
                        json.dumps(report.get("checks") or [], default=str),
                        report.get("model_id"),
                        report.get("provider_id"),
                        str(report.get("summary") or ""),
                        json.dumps(report, default=str),
                        created,
                        updated,
                    ),
                )
                self._conn.execute(
                    "DELETE FROM review_findings WHERE review_id = ?",
                    (review_id,),
                )
                for f in findings:
                    fid = str(f["finding_id"])
                    self._conn.execute(
                        """
                        INSERT OR IGNORE INTO review_findings (
                            id, review_id, finding_id, severity, category, file_path,
                            start_line, end_line, description, technical_reasoning,
                            reproduction, remediation, confidence, source,
                            evidence_excerpt, created_at_utc
                        )
                        VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                        """,
                        (
                            f"{review_id}:{fid}",
                            review_id,
                            fid,
                            str(f["severity"]),
                            str(f["category"]),
                            str(f["file_path"]),
                            int(f["start_line"]),
                            int(f["end_line"]),
                            str(f["description"]),
                            str(f["technical_reasoning"]),
                            str(f["reproduction"]),
                            str(f["remediation"]),
                            float(f.get("confidence", 0.5)),
                            str(f.get("source") or "llm_validated"),
                            str(f.get("evidence_excerpt") or ""),
                            created,
                        ),
                    )
            row = self._conn.execute(
                "SELECT * FROM review_reports WHERE review_id = ?",
                (review_id,),
            ).fetchone()
            assert row is not None
            return self._row_to_review_report(row)

    async def list_review_reports(
        self,
        *,
        task_id: str | None = None,
        project_id: str | None = None,
        conversation_id: str | None = None,
        status: str | None = None,
        limit: int = 50,
    ) -> list[dict[str, Any]]:
        clauses: list[str] = []
        params: list[Any] = []
        if task_id is not None:
            clauses.append("task_id = ?")
            params.append(task_id)
        if project_id is not None:
            clauses.append("project_id = ?")
            params.append(project_id)
        if conversation_id is not None:
            clauses.append("conversation_id = ?")
            params.append(conversation_id)
        if status is not None:
            clauses.append("status = ?")
            params.append(status)
        where_sql = f"WHERE {' AND '.join(clauses)}" if clauses else ""
        sql = f"SELECT * FROM review_reports {where_sql} ORDER BY created_at_utc DESC LIMIT ?"
        params.append(max(1, limit))
        async with self._lock:
            rows = self._conn.execute(sql, tuple(params)).fetchall()
            return [self._row_to_review_report(r) for r in rows]
