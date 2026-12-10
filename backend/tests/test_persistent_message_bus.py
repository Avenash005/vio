"""Unit, integration, and restart-recovery tests for Phase 12 Workstream 1: Persistent MessageBus."""

from __future__ import annotations

import os
import sqlite3
import subprocess
import sys
import time
from pathlib import Path

import httpx
import pytest
from fastapi.testclient import TestClient

from app.agents.registry import AgentRegistry
from app.core.config import EnvSettings, build_app_settings
from app.main import create_app
from app.models.ollama import OllamaClient
from app.orchestrator.messaging import MessageBus
from app.storage.migrations import apply_migrations, rollback_migrations
from app.storage.store import CommandSpaceStore


def test_migration_v4_and_rollback_safety(tmp_path: Path) -> None:
    db_path = tmp_path / "mig_test.db"
    conn = sqlite3.connect(str(db_path))
    try:
        applied = apply_migrations(conn)
        assert {1, 2, 3, 4}.issubset(applied)
        tables = {
            r[0]
            for r in conn.execute(
                "SELECT name FROM sqlite_master WHERE type='table'"
            ).fetchall()
        }
        assert "agent_messages" in tables
        indexes = {
            r[0]
            for r in conn.execute(
                "SELECT name FROM sqlite_master WHERE type='index'"
            ).fetchall()
        }
        assert {
            "idx_agent_messages_recipient",
            "idx_agent_messages_task",
            "idx_agent_messages_context",
            "idx_agent_messages_idem",
        }.issubset(indexes)

        # Roll back v4 cleanly (plus any later versions) and re-apply
        rolled_back = rollback_migrations(conn, 3)
        assert 4 in rolled_back
        tables_after_rb = {
            r[0]
            for r in conn.execute(
                "SELECT name FROM sqlite_master WHERE type='table'"
            ).fetchall()
        }
        assert "agent_messages" not in tables_after_rb
        versions_after_rb = [
            r[0] for r in conn.execute("SELECT version FROM schema_migrations ORDER BY version").fetchall()
        ]
        assert versions_after_rb == [1, 2, 3]

        reapplied = apply_migrations(conn)
        assert 4 in reapplied
        tables_reapplied = {
            r[0]
            for r in conn.execute(
                "SELECT name FROM sqlite_master WHERE type='table'"
            ).fetchall()
        }
        assert "agent_messages" in tables_reapplied
    finally:
        conn.close()


async def test_persistent_message_bus_direct_broadcast_ack_and_dedup(
    agent_registry: AgentRegistry, tmp_path: Path
) -> None:
    db_path = tmp_path / "bus_unit.db"
    store = CommandSpaceStore(db_path)
    bus = MessageBus(agent_registry, command_store=store)

    try:
        # 1. Direct message send + idempotency deduplication
        m1 = await bus.send(
            from_agent_id="chief_architect",
            to_agent_id="backend_engineer",
            task_id="task-101",
            context_id="ctx-alpha",
            idempotency_key="handoff-task-101",
            message_type="handoff",
            content="Implement /api/v1/items endpoint",
        )
        m1_dup = await bus.send(
            from_agent_id="chief_architect",
            to_agent_id="backend_engineer",
            task_id="task-101",
            context_id="ctx-alpha",
            idempotency_key="handoff-task-101",
            message_type="handoff",
            content="Duplicate content should be ignored",
        )
        assert m1_dup.id == m1.id
        assert m1_dup.content == "Implement /api/v1/items endpoint"
        assert m1.delivery_status == "delivered"
        assert m1.acknowledged is False

        # 2. Broadcast message with independent per-recipient read & ack tracking
        b1 = await bus.send(
            from_agent_id="orchestrator",
            to_agent_id="broadcast",
            context_id="ctx-alpha",
            idempotency_key="broadcast-ctx-alpha",
            message_type="alert",
            content="Freeze schema changes before release.",
        )

        # Backend reads broadcast only; QA should still see broadcast as unread & unacked
        be_unread = await bus.list_messages(
            to_agent_id="backend_engineer",
            context_id="ctx-alpha",
            include_unscoped=False,
            unread_only=True,
            mark_read=True,
        )
        assert {m.id for m in be_unread} == {m1.id, b1.id}

        qa_unread = await bus.list_messages(
            to_agent_id="qa_engineer",
            context_id="ctx-alpha",
            include_unscoped=False,
            unread_only=True,
        )
        assert [m.id for m in qa_unread] == [b1.id]
        assert qa_unread[0].read is False
        assert qa_unread[0].acknowledged is False

        # Backend acknowledges m1 and b1
        acked_m1 = await bus.acknowledge(m1.id, agent_id="backend_engineer")
        assert acked_m1.acknowledged is True
        assert acked_m1.delivery_status == "acknowledged"
        assert "backend_engineer" in acked_m1.acked_by
        assert acked_m1.acked_at_utc is not None

        acked_b1_be = await bus.acknowledge(b1.id, agent_id="backend_engineer")
        assert acked_b1_be.acked_by == ["backend_engineer"]

        # Wrong agent cannot acknowledge a direct message
        with pytest.raises(ValueError, match="not a valid recipient"):
            await bus.acknowledge(m1.id, agent_id="qa_engineer")
        with pytest.raises(ValueError, match="agent_id is required"):
            await bus.acknowledge(b1.id)
        with pytest.raises(KeyError):
            await bus.acknowledge("msg-missing")

        # Broadcast ack filter per recipient
        assert (
            await bus.list_messages(
                to_agent_id="backend_engineer", context_id="ctx-alpha", unacked_only=True
            )
            == []
        )
        qa_unacked = await bus.list_messages(
            to_agent_id="qa_engineer", context_id="ctx-alpha", unacked_only=True
        )
        assert [m.id for m in qa_unacked] == [b1.id]
    finally:
        store.close()

    # 3. Simulate restart: fresh CommandSpaceStore + MessageBus hydrating from SQLite
    store2 = CommandSpaceStore(db_path)
    bus2 = MessageBus(agent_registry, command_store=store2)
    try:
        loaded = await bus2.hydrate()
        assert loaded == 2

        restored_m1 = await bus2.get_message(m1.id)
        assert restored_m1 is not None
        assert restored_m1.acknowledged is True
        assert restored_m1.delivery_status == "acknowledged"
        assert "backend_engineer" in restored_m1.acked_by
        assert restored_m1.acked_at_utc == acked_m1.acked_at_utc

        # Idempotency still prevents duplicate DB rows across restart
        m1_after_restart_dup = await bus2.send(
            from_agent_id="chief_architect",
            to_agent_id="backend_engineer",
            task_id="task-101",
            context_id="ctx-alpha",
            idempotency_key="handoff-task-101",
            message_type="handoff",
            content="Should deduplicate against hydrated SQLite row",
        )
        assert m1_after_restart_dup.id == m1.id
        all_rows = await store2.list_agent_messages()
        assert len(all_rows) == 2

        # QA still sees b1 as unread/unacked after restart until QA acks it
        qa_unread_after = await bus2.list_messages(
            to_agent_id="qa_engineer",
            context_id="ctx-alpha",
            include_unscoped=False,
            unread_only=True,
        )
        assert [m.id for m in qa_unread_after] == [b1.id]

        acked_b1_qa = await bus2.acknowledge(b1.id, agent_id="qa_engineer")
        assert set(acked_b1_qa.acked_by) == {"backend_engineer", "qa_engineer"}
    finally:
        store2.close()


def test_orchestrator_message_api_and_restart_survival(
    project_root: Path, tmp_path: Path
) -> None:
    env = EnvSettings(
        _env_file=None,
        violet_workspace_dir=tmp_path / "ws",
        violet_log_dir=tmp_path / "logs",
        violet_db_path=tmp_path / "api_restart.db",
    )
    settings = build_app_settings(project_root=project_root, env_settings=env)
    assert settings.security.github_write_enabled is False

    app1 = create_app(
        settings=settings,
        ollama_client=OllamaClient(base_url="http://127.0.0.1:19999", timeout_seconds=0.2),
    )
    with TestClient(app1) as client1:
        r_direct = client1.post(
            "/api/v1/orchestrator/messages",
            json={
                "from_agent_id": "chief_architect",
                "to_agent_id": "backend_engineer",
                "task_id": "task-api-1",
                "context_id": "ctx-api-1",
                "idempotency_key": "api-msg-1",
                "message_type": "handoff",
                "content": "Create API route /v1/health",
            },
        )
        assert r_direct.status_code == 201
        msg_direct = r_direct.json()

        # Duplicate POST with identical idempotency_key returns existing record
        r_dup = client1.post(
            "/api/v1/orchestrator/messages",
            json={
                "from_agent_id": "chief_architect",
                "to_agent_id": "backend_engineer",
                "task_id": "task-api-1",
                "context_id": "ctx-api-1",
                "idempotency_key": "api-msg-1",
                "message_type": "handoff",
                "content": "Duplicate retry payload",
            },
        )
        assert r_dup.status_code == 201
        assert r_dup.json()["id"] == msg_direct["id"]

        r_other_ctx = client1.post(
            "/api/v1/orchestrator/messages",
            json={
                "from_agent_id": "qa_engineer",
                "to_agent_id": "code_reviewer",
                "context_id": "ctx-other",
                "message_type": "review",
                "content": "Review unrelated context",
            },
        )
        assert r_other_ctx.status_code == 201

        # Ack direct message
        r_ack = client1.post(
            f"/api/v1/orchestrator/messages/{msg_direct['id']}/ack",
            json={"agent_id": "backend_engineer"},
        )
        assert r_ack.status_code == 200
        assert r_ack.json()["acknowledged"] is True
        assert r_ack.json()["delivery_status"] == "acknowledged"

        assert client1.post("/api/v1/orchestrator/messages/msg-nope/ack").status_code == 404
        assert (
            client1.post(
                f"/api/v1/orchestrator/messages/{msg_direct['id']}/ack",
                json={"agent_id": "qa_engineer"},
            ).status_code
            == 422
        )

    # Boot fresh FastAPI app against the exact same SQLite DB
    app2 = create_app(
        settings=settings,
        ollama_client=OllamaClient(base_url="http://127.0.0.1:19999", timeout_seconds=0.2),
    )
    with TestClient(app2) as client2:
        listed = client2.get(
            "/api/v1/orchestrator/messages",
            params={"context_id": "ctx-api-1", "acked": "true"},
        )
        assert listed.status_code == 200
        data = listed.json()
        assert data["count"] == 1
        assert data["messages"][0]["id"] == msg_direct["id"]
        assert data["messages"][0]["acknowledged"] is True
        assert data["messages"][0]["delivery_status"] == "acknowledged"
        assert "backend_engineer" in data["messages"][0]["acked_by"]

        unacked = client2.get(
            "/api/v1/orchestrator/messages",
            params={"unacked_only": "true"},
        )
        assert unacked.status_code == 200
        assert [m["context_id"] for m in unacked.json()["messages"]] == ["ctx-other"]


def test_live_uvicorn_restart_preserves_messages_and_acks(
    project_root: Path, tmp_path: Path
) -> None:
    db_path = tmp_path / "ws" / "uvicorn_msg_restart.db"
    (tmp_path / "ws").mkdir(parents=True, exist_ok=True)
    (tmp_path / "logs").mkdir(parents=True, exist_ok=True)

    env = os.environ.copy()
    env["VIOLET_PORT"] = "8012"
    env["VIOLET_DB_PATH"] = str(db_path)
    env["VIOLET_WORKSPACE_DIR"] = str(tmp_path / "ws")
    env["VIOLET_LOG_DIR"] = str(tmp_path / "logs")
    env["VIOLET_OLLAMA_BASE_URL"] = "http://127.0.0.1:19999"
    env["PYTHONPATH"] = os.pathsep.join(
        [str(project_root / "backend"), str(project_root / "backend" / "tests"), env.get("PYTHONPATH", "")]
    ).rstrip(os.pathsep)

    cmd = [
        sys.executable,
        "-m",
        "uvicorn",
        "isolated_server:app",
        "--app-dir",
        str(project_root / "backend" / "tests"),
        "--host",
        "127.0.0.1",
        "--port",
        "8012",
    ]
    base = "http://127.0.0.1:8012"

    def _wait_ready(proc: subprocess.Popen[str]) -> None:
        deadline = time.monotonic() + 20.0
        while time.monotonic() < deadline:
            if proc.poll() is not None:
                out, _ = proc.communicate()
                raise RuntimeError(f"uvicorn exited prematurely: {out}")
            try:
                resp = httpx.get(f"{base}/health", trust_env=False, timeout=1.5)
                if resp.status_code == 200:
                    return
            except Exception:
                pass
            time.sleep(0.25)
        raise RuntimeError("Timed out waiting for uvicorn 8012")

    proc1 = subprocess.Popen(
        cmd, cwd=str(project_root), env=env, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True
    )
    try:
        _wait_ready(proc1)
        with httpx.Client(base_url=base, trust_env=False, timeout=10.0) as c:
            r1 = c.post(
                "/api/v1/orchestrator/messages",
                json={
                    "from_agent_id": "chief_architect",
                    "to_agent_id": "backend_engineer",
                    "context_id": "ctx-live-1",
                    "idempotency_key": "live-restart-1",
                    "message_type": "handoff",
                    "content": "Persist across live uvicorn restart",
                },
            )
            assert r1.status_code == 201
            msg_id = r1.json()["id"]

            r_ack = c.post(
                f"/api/v1/orchestrator/messages/{msg_id}/ack",
                json={"agent_id": "backend_engineer"},
            )
            assert r_ack.status_code == 200
            assert r_ack.json()["acknowledged"] is True
    finally:
        if proc1.poll() is None:
            proc1.terminate()
            try:
                proc1.wait(timeout=5)
            except subprocess.TimeoutExpired:
                proc1.kill()

    proc2 = subprocess.Popen(
        cmd, cwd=str(project_root), env=env, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True
    )
    try:
        _wait_ready(proc2)
        with httpx.Client(base_url=base, trust_env=False, timeout=10.0) as c:
            res = c.get("/api/v1/orchestrator/messages", params={"context_id": "ctx-live-1"})
            assert res.status_code == 200
            msgs = res.json()["messages"]
            assert len(msgs) == 1
            assert msgs[0]["id"] == msg_id
            assert msgs[0]["content"] == "Persist across live uvicorn restart"
            assert msgs[0]["acknowledged"] is True
            assert msgs[0]["delivery_status"] == "acknowledged"
            assert "backend_engineer" in msgs[0]["acked_by"]

            # Post duplicate after live restart
            r_dup = c.post(
                "/api/v1/orchestrator/messages",
                json={
                    "from_agent_id": "chief_architect",
                    "to_agent_id": "backend_engineer",
                    "context_id": "ctx-live-1",
                    "idempotency_key": "live-restart-1",
                    "message_type": "handoff",
                    "content": "Should not duplicate after restart",
                },
            )
            assert r_dup.status_code == 201
            assert r_dup.json()["id"] == msg_id
    finally:
        if proc2.poll() is None:
            proc2.terminate()
            try:
                proc2.wait(timeout=5)
            except subprocess.TimeoutExpired:
                proc2.kill()
