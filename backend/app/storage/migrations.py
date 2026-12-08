"""Versioned SQLite database migrations for conversations, messages, projects, and assignments."""

from __future__ import annotations

import sqlite3
from dataclasses import dataclass


@dataclass(frozen=True)
class Migration:
    version: int
    name: str
    sql: str
    rollback_sql: str = ""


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
    Migration(
        version=3,
        name="full_orchestrator_persistence",
        sql="""
        ALTER TABLE persisted_tasks ADD COLUMN state TEXT;
        ALTER TABLE persisted_tasks ADD COLUMN idempotency_key TEXT;
        ALTER TABLE persisted_tasks ADD COLUMN parent_task_id TEXT;
        ALTER TABLE persisted_tasks ADD COLUMN agent_id TEXT;

        CREATE INDEX IF NOT EXISTS idx_persisted_tasks_conv
            ON persisted_tasks(conversation_id, updated_at_utc);
        CREATE INDEX IF NOT EXISTS idx_persisted_tasks_proj
            ON persisted_tasks(project_id, updated_at_utc);
        CREATE INDEX IF NOT EXISTS idx_persisted_tasks_state
            ON persisted_tasks(state);
        CREATE UNIQUE INDEX IF NOT EXISTS idx_persisted_tasks_idem
            ON persisted_tasks(idempotency_key) WHERE idempotency_key IS NOT NULL;

        CREATE INDEX IF NOT EXISTS idx_chat_messages_project
            ON chat_messages(project_id, created_at_utc);
        CREATE INDEX IF NOT EXISTS idx_chat_messages_task
            ON chat_messages(task_id);

        CREATE TABLE IF NOT EXISTS task_dependencies (
            task_id TEXT NOT NULL,
            depends_on_task_id TEXT NOT NULL,
            created_at_utc TEXT NOT NULL,
            PRIMARY KEY (task_id, depends_on_task_id),
            FOREIGN KEY (task_id) REFERENCES persisted_tasks(task_id) ON DELETE CASCADE
        );

        CREATE TABLE IF NOT EXISTS shared_context (
            context_id TEXT NOT NULL,
            key TEXT NOT NULL,
            value_json TEXT NOT NULL,
            author_agent_id TEXT,
            updated_at_utc TEXT NOT NULL,
            PRIMARY KEY (context_id, key)
        );

        CREATE TABLE IF NOT EXISTS agent_memory (
            agent_id TEXT NOT NULL,
            key TEXT NOT NULL,
            value_json TEXT NOT NULL,
            updated_at_utc TEXT NOT NULL,
            PRIMARY KEY (agent_id, key)
        );

        CREATE TABLE IF NOT EXISTS agent_sessions (
            session_id TEXT PRIMARY KEY,
            task_id TEXT NOT NULL,
            agent_id TEXT NOT NULL,
            conversation_id TEXT,
            project_id TEXT,
            state TEXT NOT NULL,
            model_id TEXT,
            provider_id TEXT,
            iteration INTEGER NOT NULL DEFAULT 0,
            checkpoint_json TEXT NOT NULL DEFAULT '{}',
            started_at_utc TEXT NOT NULL,
            updated_at_utc TEXT NOT NULL,
            ended_at_utc TEXT
        );
        CREATE INDEX IF NOT EXISTS idx_agent_sessions_task
            ON agent_sessions(task_id, updated_at_utc);

        CREATE TABLE IF NOT EXISTS agent_assignments (
            id TEXT PRIMARY KEY,
            task_id TEXT NOT NULL,
            agent_id TEXT NOT NULL,
            model_profile_id TEXT,
            assigned_by TEXT NOT NULL DEFAULT 'scheduler',
            reason TEXT NOT NULL DEFAULT '',
            created_at_utc TEXT NOT NULL
        );
        CREATE INDEX IF NOT EXISTS idx_agent_assignments_task
            ON agent_assignments(task_id, created_at_utc);

        CREATE TABLE IF NOT EXISTS model_usage_logs (
            id TEXT PRIMARY KEY,
            task_id TEXT,
            agent_id TEXT,
            provider_id TEXT NOT NULL,
            model_id TEXT NOT NULL,
            model_name TEXT NOT NULL DEFAULT '',
            prompt_tokens INTEGER NOT NULL DEFAULT 0,
            completion_tokens INTEGER NOT NULL DEFAULT 0,
            total_tokens INTEGER NOT NULL DEFAULT 0,
            latency_ms REAL NOT NULL DEFAULT 0.0,
            ttft_ms REAL,
            tokens_per_second REAL,
            load_duration_ms REAL,
            success INTEGER NOT NULL DEFAULT 1,
            error_category TEXT,
            error_message TEXT,
            created_at_utc TEXT NOT NULL
        );
        CREATE INDEX IF NOT EXISTS idx_model_usage_provider_model
            ON model_usage_logs(provider_id, model_id, created_at_utc);
        CREATE INDEX IF NOT EXISTS idx_model_usage_task
            ON model_usage_logs(task_id);

        CREATE TABLE IF NOT EXISTS execution_logs (
            id TEXT PRIMARY KEY,
            task_id TEXT NOT NULL,
            agent_id TEXT NOT NULL,
            event TEXT NOT NULL,
            detail TEXT NOT NULL DEFAULT '',
            level TEXT NOT NULL DEFAULT 'INFO',
            metadata_json TEXT NOT NULL DEFAULT '{}',
            timestamp_utc TEXT NOT NULL
        );
        CREATE INDEX IF NOT EXISTS idx_execution_logs_task
            ON execution_logs(task_id, timestamp_utc);
        CREATE INDEX IF NOT EXISTS idx_execution_logs_ts
            ON execution_logs(timestamp_utc);

        CREATE TABLE IF NOT EXISTS tool_calls (
            id TEXT PRIMARY KEY,
            task_id TEXT,
            agent_id TEXT NOT NULL,
            tool_id TEXT NOT NULL,
            category TEXT NOT NULL DEFAULT '',
            allowed INTEGER NOT NULL DEFAULT 1,
            requires_approval INTEGER NOT NULL DEFAULT 0,
            approved_by TEXT,
            success INTEGER NOT NULL DEFAULT 0,
            duration_ms REAL NOT NULL DEFAULT 0.0,
            arguments_json TEXT NOT NULL DEFAULT '{}',
            output_json TEXT NOT NULL DEFAULT '{}',
            error TEXT,
            timestamp_utc TEXT NOT NULL
        );
        CREATE INDEX IF NOT EXISTS idx_tool_calls_task
            ON tool_calls(task_id, timestamp_utc);
        CREATE INDEX IF NOT EXISTS idx_tool_calls_tool
            ON tool_calls(tool_id, timestamp_utc);

        CREATE TABLE IF NOT EXISTS qa_results (
            id TEXT PRIMARY KEY,
            task_id TEXT NOT NULL,
            project_id TEXT,
            passed INTEGER NOT NULL,
            passed_checks_json TEXT NOT NULL DEFAULT '[]',
            failed_checks_json TEXT NOT NULL DEFAULT '[]',
            warnings_json TEXT NOT NULL DEFAULT '[]',
            evidence_json TEXT NOT NULL DEFAULT '{}',
            suggested_corrections_json TEXT NOT NULL DEFAULT '[]',
            duration_ms REAL NOT NULL DEFAULT 0.0,
            created_at_utc TEXT NOT NULL
        );
        CREATE INDEX IF NOT EXISTS idx_qa_results_task
            ON qa_results(task_id, created_at_utc);

        CREATE TABLE IF NOT EXISTS approval_records (
            id TEXT PRIMARY KEY,
            task_id TEXT,
            action TEXT NOT NULL,
            requested_by TEXT NOT NULL,
            status TEXT NOT NULL DEFAULT 'pending',
            approved_by TEXT,
            comment TEXT,
            metadata_json TEXT NOT NULL DEFAULT '{}',
            created_at_utc TEXT NOT NULL,
            decided_at_utc TEXT
        );
        CREATE INDEX IF NOT EXISTS idx_approval_records_task
            ON approval_records(task_id, status);

        CREATE TABLE IF NOT EXISTS github_publications (
            id TEXT PRIMARY KEY,
            task_id TEXT,
            project_id TEXT,
            owner TEXT NOT NULL DEFAULT '',
            repo TEXT NOT NULL DEFAULT '',
            branch TEXT NOT NULL DEFAULT '',
            base_branch TEXT NOT NULL DEFAULT 'main',
            commit_sha TEXT,
            pr_number INTEGER,
            pr_url TEXT,
            status TEXT NOT NULL DEFAULT 'pending',
            error TEXT,
            created_at_utc TEXT NOT NULL,
            updated_at_utc TEXT NOT NULL
        );
        CREATE INDEX IF NOT EXISTS idx_github_publications_task
            ON github_publications(task_id, project_id);

        CREATE TABLE IF NOT EXISTS error_retries (
            id TEXT PRIMARY KEY,
            task_id TEXT NOT NULL,
            attempt INTEGER NOT NULL,
            failure_category TEXT NOT NULL,
            error_message TEXT NOT NULL DEFAULT '',
            retryable INTEGER NOT NULL DEFAULT 0,
            backoff_seconds REAL NOT NULL DEFAULT 0.0,
            created_at_utc TEXT NOT NULL
        );
        CREATE INDEX IF NOT EXISTS idx_error_retries_task
            ON error_retries(task_id, attempt);
        """,
    ),
    Migration(
        version=4,
        name="persistent_message_bus",
        sql="""
        CREATE TABLE IF NOT EXISTS agent_messages (
            id TEXT PRIMARY KEY,
            from_agent_id TEXT NOT NULL,
            to_agent_id TEXT NOT NULL,
            task_id TEXT,
            context_id TEXT,
            message_type TEXT NOT NULL,
            content TEXT NOT NULL,
            metadata_json TEXT NOT NULL DEFAULT '{}',
            idempotency_key TEXT,
            delivery_status TEXT NOT NULL DEFAULT 'delivered',
            read_flag INTEGER NOT NULL DEFAULT 0,
            read_by_json TEXT NOT NULL DEFAULT '[]',
            acked_by_json TEXT NOT NULL DEFAULT '[]',
            created_at_utc TEXT NOT NULL,
            updated_at_utc TEXT NOT NULL,
            acked_at_utc TEXT
        );
        CREATE INDEX IF NOT EXISTS idx_agent_messages_recipient
            ON agent_messages(to_agent_id, created_at_utc);
        CREATE INDEX IF NOT EXISTS idx_agent_messages_task
            ON agent_messages(task_id, created_at_utc);
        CREATE INDEX IF NOT EXISTS idx_agent_messages_context
            ON agent_messages(context_id, created_at_utc);
        CREATE UNIQUE INDEX IF NOT EXISTS idx_agent_messages_idem
            ON agent_messages(idempotency_key) WHERE idempotency_key IS NOT NULL;
        """,
        rollback_sql="""
        DROP INDEX IF EXISTS idx_agent_messages_idem;
        DROP INDEX IF EXISTS idx_agent_messages_context;
        DROP INDEX IF EXISTS idx_agent_messages_task;
        DROP INDEX IF EXISTS idx_agent_messages_recipient;
        DROP TABLE IF EXISTS agent_messages;
        """,
    ),
    Migration(
        version=5,
        name="persistent_tool_executions",
        sql="""
        CREATE TABLE IF NOT EXISTS tool_executions (
            execution_id TEXT PRIMARY KEY,
            task_id TEXT NOT NULL,
            agent_id TEXT NOT NULL,
            tool_id TEXT NOT NULL,
            scope TEXT NOT NULL DEFAULT 'static',
            iteration INTEGER NOT NULL DEFAULT 0,
            step_index INTEGER NOT NULL DEFAULT 0,
            non_idempotent INTEGER NOT NULL DEFAULT 0,
            external_side_effect INTEGER NOT NULL DEFAULT 0,
            status TEXT NOT NULL DEFAULT 'started',
            arguments_json TEXT NOT NULL DEFAULT '{}',
            output_json TEXT,
            audit_id TEXT,
            error TEXT,
            started_at_utc TEXT NOT NULL,
            completed_at_utc TEXT,
            updated_at_utc TEXT NOT NULL
        );
        CREATE INDEX IF NOT EXISTS idx_tool_executions_task_id
            ON tool_executions(task_id, started_at_utc);
        CREATE INDEX IF NOT EXISTS idx_tool_executions_status
            ON tool_executions(task_id, status);
        """,
        rollback_sql="""
        DROP INDEX IF EXISTS idx_tool_executions_status;
        DROP INDEX IF EXISTS idx_tool_executions_task_id;
        DROP TABLE IF EXISTS tool_executions;
        """,
    ),
    Migration(
        version=6,
        name="deep_code_reviews",
        sql="""
        CREATE TABLE IF NOT EXISTS review_reports (
            review_id TEXT PRIMARY KEY,
            task_id TEXT,
            conversation_id TEXT,
            project_id TEXT,
            reviewer_agent_id TEXT NOT NULL,
            status TEXT NOT NULL,
            workspace_root TEXT,
            fingerprint TEXT,
            inspected_files_json TEXT NOT NULL DEFAULT '[]',
            skipped_files_json TEXT NOT NULL DEFAULT '[]',
            checks_json TEXT NOT NULL DEFAULT '[]',
            model_id TEXT,
            provider_id TEXT,
            summary TEXT NOT NULL DEFAULT '',
            report_json TEXT NOT NULL,
            created_at_utc TEXT NOT NULL,
            updated_at_utc TEXT NOT NULL
        );
        CREATE INDEX IF NOT EXISTS idx_review_reports_task
            ON review_reports(task_id, created_at_utc);
        CREATE INDEX IF NOT EXISTS idx_review_reports_project
            ON review_reports(project_id, created_at_utc);
        CREATE INDEX IF NOT EXISTS idx_review_reports_conv
            ON review_reports(conversation_id, created_at_utc);
        CREATE UNIQUE INDEX IF NOT EXISTS idx_review_reports_fingerprint
            ON review_reports(fingerprint) WHERE fingerprint IS NOT NULL;

        CREATE TABLE IF NOT EXISTS review_findings (
            id TEXT PRIMARY KEY,
            review_id TEXT NOT NULL,
            finding_id TEXT NOT NULL,
            severity TEXT NOT NULL,
            category TEXT NOT NULL,
            file_path TEXT NOT NULL,
            start_line INTEGER NOT NULL,
            end_line INTEGER NOT NULL,
            description TEXT NOT NULL,
            technical_reasoning TEXT NOT NULL,
            reproduction TEXT NOT NULL,
            remediation TEXT NOT NULL,
            confidence REAL NOT NULL,
            source TEXT NOT NULL,
            evidence_excerpt TEXT NOT NULL DEFAULT '',
            created_at_utc TEXT NOT NULL,
            FOREIGN KEY (review_id) REFERENCES review_reports(review_id) ON DELETE CASCADE
        );
        CREATE INDEX IF NOT EXISTS idx_review_findings_review
            ON review_findings(review_id, severity);
        CREATE INDEX IF NOT EXISTS idx_review_findings_file
            ON review_findings(file_path, start_line);
        """,
        rollback_sql="""
        DROP INDEX IF EXISTS idx_review_findings_file;
        DROP INDEX IF EXISTS idx_review_findings_review;
        DROP TABLE IF EXISTS review_findings;
        DROP INDEX IF EXISTS idx_review_reports_fingerprint;
        DROP INDEX IF EXISTS idx_review_reports_conv;
        DROP INDEX IF EXISTS idx_review_reports_project;
        DROP INDEX IF EXISTS idx_review_reports_task;
        DROP TABLE IF EXISTS review_reports;
        """,
    ),
)


def _split_sql_statements(sql: str) -> list[str]:
    statements: list[str] = []
    current: list[str] = []
    for line in sql.splitlines():
        stripped = line.strip()
        if not stripped or stripped.startswith("--"):
            continue
        current.append(line)
        if stripped.endswith(";"):
            stmt = "\n".join(current).strip()
            if stmt:
                statements.append(stmt)
            current = []
    trailing = "\n".join(current).strip()
    if trailing:
        statements.append(trailing)
    return statements


def apply_migrations(conn: sqlite3.Connection) -> list[int]:
    """Apply all pending SQLite schema migrations atomically in order."""
    with conn:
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
        statements = _split_sql_statements(migration.sql)
        with conn:
            for stmt in statements:
                conn.execute(stmt)
            conn.execute(
                "INSERT INTO schema_migrations (version, name) VALUES (?, ?)",
                (migration.version, migration.name),
            )
        newly_applied.append(migration.version)

    return newly_applied


def rollback_migrations(conn: sqlite3.Connection, target_version: int) -> list[int]:
    """Roll back applied migrations strictly above target_version in reverse atomic order."""
    if target_version < 0:
        raise ValueError("target_version must be >= 0")
    row_check = conn.execute(
        "SELECT name FROM sqlite_master WHERE type='table' AND name='schema_migrations'"
    ).fetchone()
    if row_check is None:
        return []
    applied = {
        int(r[0]) for r in conn.execute("SELECT version FROM schema_migrations").fetchall()
    }
    by_version = {m.version: m for m in MIGRATIONS}
    rolled_back: list[int] = []

    target_versions = [v for v in sorted(applied, reverse=True) if v > target_version]
    for version in target_versions:
        migration = by_version.get(version)
        if migration is None or not migration.rollback_sql.strip():
            raise ValueError(f"Migration version {version} has no rollback SQL defined")

    for version in target_versions:
        migration = by_version[version]
        statements = _split_sql_statements(migration.rollback_sql)
        with conn:
            for stmt in statements:
                conn.execute(stmt)
            conn.execute("DELETE FROM schema_migrations WHERE version = ?", (version,))
        rolled_back.append(version)

    return rolled_back
