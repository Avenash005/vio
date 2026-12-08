"""Regression coverage for the dedicated SQLite worker and transaction safety."""

from __future__ import annotations

import asyncio
import sqlite3
import threading
from pathlib import Path

import pytest

from app.storage.store import CommandSpaceStore


@pytest.mark.asyncio
async def test_sqlite_work_runs_off_loop_and_serializes_concurrent_writes(
    tmp_path: Path,
) -> None:
    store = CommandSpaceStore(tmp_path / "worker.sqlite3")
    try:
        assert store._worker.thread_id is not None
        assert store._worker.thread_id != threading.get_ident()
        assert store._worker.connection is store._conn
        with pytest.raises(sqlite3.ProgrammingError):
            store._conn.execute("SELECT 1")

        entered = threading.Event()
        release = threading.Event()

        def pause_insert() -> int:
            entered.set()
            release.wait(timeout=2)
            return 0

        def install_delay_trigger() -> None:
            store._conn.create_function("phase12d_pause", 0, pause_insert)
            store._conn.executescript(
                """
                CREATE TEMP TRIGGER phase12d_pause_insert
                BEFORE INSERT ON chat_messages
                BEGIN SELECT phase12d_pause(); END;
                """
            )

        store._worker.call(install_delay_trigger)
        project = (await store.list_projects())[0]
        conversation = (await store.list_conversations(project.id))[0]
        loop = asyncio.get_running_loop()
        loop_responsive = loop.create_future()
        loop.call_soon(lambda: loop_responsive.set_result(not release.is_set()))
        write = asyncio.create_task(
            store.append_message(
                conversation_id=conversation.id,
                project_id=project.id,
                sender_type="agent",
                sender_id="performance-test",
                sender_name="Performance Test",
                message_kind="progress",
                content="blocked sqlite callback",
            )
        )
        watchdog = threading.Timer(2, release.set)
        watchdog.start()
        assert await asyncio.to_thread(entered.wait, 1)
        assert await asyncio.wait_for(loop_responsive, 1) is True
        release.set()
        watchdog.cancel()
        await write

        async def append(index: int) -> None:
            await store.append_message(
                conversation_id=conversation.id,
                project_id=project.id,
                sender_type="agent",
                sender_id=f"worker-{index % 4}",
                sender_name="Performance Test",
                message_kind="progress",
                content=f"parallel-{index}",
            )

        await asyncio.gather(*(append(index) for index in range(40)))
        messages = await store.list_messages(conversation.id)
        assert len(messages) == 41
        assert len({message.id for message in messages}) == len(messages)
        assert {message.content for message in messages} == {
            "blocked sqlite callback",
            *(f"parallel-{index}" for index in range(40)),
        }
        worker_thread = store._worker._thread
        await store.aclose()
        assert not worker_thread.is_alive()
    finally:
        release.set()
        await store.aclose()


@pytest.mark.asyncio
async def test_cancelled_waiter_does_not_interrupt_sqlite_transaction(tmp_path: Path) -> None:
    db_path = tmp_path / "cancel.sqlite3"
    store = CommandSpaceStore(db_path)
    entered = threading.Event()
    release = threading.Event()

    def pause_insert() -> int:
        entered.set()
        release.wait(timeout=2)
        return 0

    def install_delay_trigger() -> None:
        store._conn.create_function("phase12d_pause", 0, pause_insert)
        store._conn.executescript(
            """
            CREATE TEMP TRIGGER phase12d_pause_insert
            BEFORE INSERT ON chat_messages
            BEGIN SELECT phase12d_pause(); END;
            """
        )

    store._worker.call(install_delay_trigger)
    project = (await store.list_projects())[0]
    conversation = (await store.list_conversations(project.id))[0]
    write = asyncio.create_task(
        store.append_message(
            conversation_id=conversation.id,
            project_id=project.id,
            sender_type="agent",
            sender_id="cancellation-test",
            sender_name="Cancellation Test",
            message_kind="progress",
            content="transaction completes after caller cancellation",
        )
    )
    watchdog = threading.Timer(2, release.set)
    watchdog.start()
    try:
        assert await asyncio.to_thread(entered.wait, 1)
        write.cancel()
        with pytest.raises(asyncio.CancelledError):
            await write
    finally:
        release.set()
        watchdog.cancel()

    try:
        messages = await store.list_messages(conversation.id)
        assert [message.content for message in messages] == [
            "transaction completes after caller cancellation"
        ]
    finally:
        await store.aclose()

    # Confirm the committed transaction is visible to a separately opened connection.
    with sqlite3.connect(str(db_path)) as reopened:
        count = reopened.execute("SELECT COUNT(*) FROM chat_messages").fetchone()[0]
    assert count == 1
