"""Versioned SQLite database migrations for conversations, messages, projects, and assignments."""

from __future__ import annotations

import sqlite3
from dataclasses import dataclass


@dataclass(frozen=True)
class Migration:
    version: int
    name: str
    sql: str


MIGRATIONS: tuple[Migration, ...] = (
    Migration(
        version=1,
        name="initial_command_space",
        sql="""
        CREATE TABLE IF NOT EXISTS projects (
            id TEXT PRIMARY KEY,
            name TEXT NOT NULL,
            description TEXT NOT NULL DEFAULT '',
            repo_path TEXT NOT NULL DEFAULT '.',
            context_id TEXT NOT NULL,
            created_at_utc TEXT NOT NULL,
            updated_at_utc TEXT NOT NULL
        );

        CREATE TABLE IF NOT EXISTS conversations (
            id TEXT PRIMARY KEY,
            project_id TEXT NOT NULL,
            title TEXT NOT NULL,
            created_at_utc TEXT NOT NULL,
            updated_at_utc TEXT NOT NULL,
            FOREIGN KEY (project_id) REFERENCES projects(id) ON DELETE CASCADE
        );

        CREATE INDEX IF NOT EXISTS idx_conversations_project_id
            ON conversations(project_id, updated_at_utc);

        CREATE TABLE IF NOT EXISTS chat_messages (
            id TEXT PRIMARY KEY,
            conversation_id TEXT NOT NULL,
            project_id TEXT NOT NULL,
            sender_type TEXT NOT NULL,
            sender_id TEXT NOT NULL,
            sender_name TEXT NOT NULL,
            model_id TEXT,
            provider_id TEXT,
            message_kind TEXT NOT NULL,
            content TEXT NOT NULL,
            task_id TEXT,
            metadata_json TEXT NOT NULL DEFAULT '{}',
            created_at_utc TEXT NOT NULL,
            FOREIGN KEY (conversation_id) REFERENCES conversations(id) ON DELETE CASCADE
        );

        CREATE INDEX IF NOT EXISTS idx_chat_messages_conversation
            ON chat_messages(conversation_id, created_at_utc);

        CREATE TABLE IF NOT EXISTS agent_model_assignments (
            agent_id TEXT PRIMARY KEY,
            model_profile_id TEXT,
            provider_id TEXT,
            updated_at_utc TEXT NOT NULL
        );

        CREATE TABLE IF NOT EXISTS persisted_tasks (
            task_id TEXT PRIMARY KEY,
            conversation_id TEXT,
            project_id TEXT,
            payload_json TEXT NOT NULL,
            updated_at_utc TEXT NOT NULL
        );
        """,
    ),
    Migration(
        version=2,
        name="agent_model_fallback_pinning",
        sql="""
        ALTER TABLE agent_model_assignments
            ADD COLUMN allow_fallback INTEGER NOT NULL DEFAULT 1;
        """,
    ),
)


def apply_migrations(conn: sqlite3.Connection) -> list[int]:
    """Apply all pending SQLite schema migrations in order."""
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS schema_migrations (
            version INTEGER PRIMARY KEY,
            name TEXT NOT NULL,
            applied_at_utc TEXT NOT NULL DEFAULT (datetime('now'))
        );
        """
    )
    rows = conn.execute("SELECT version FROM schema_migrations").fetchall()
    applied = {int(row[0]) for row in rows}
    newly_applied: list[int] = []

    for migration in MIGRATIONS:
        if migration.version in applied:
            continue
        conn.executescript(migration.sql)
        conn.execute(
            "INSERT INTO schema_migrations (version, name) VALUES (?, ?)",
            (migration.version, migration.name),
        )
        conn.commit()
        newly_applied.append(migration.version)

    return newly_applied
