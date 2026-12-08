"""Repeatable synthetic benchmark for CommandSpaceStore responsiveness and latency.

Run from the repository root with:
    .\\.venv\\Scripts\\python.exe backend\\scripts\\benchmark_storage.py
The database is created under a temporary directory inside the repository and
removed automatically when the benchmark exits.
"""

from __future__ import annotations

import asyncio
import json
import statistics
import sys
import tempfile
import time
from pathlib import Path
from typing import Any

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from app.storage.store import CommandSpaceStore


async def run_benchmark(sequential_writes: int = 400, concurrent_writes: int = 200) -> dict[str, Any]:
    repository_root = Path(__file__).resolve().parents[2]
    with tempfile.TemporaryDirectory(prefix="vio-storage-bench-", dir=repository_root) as root:
        started = time.perf_counter()
        store = CommandSpaceStore(Path(root) / "benchmark.sqlite3")
        initialize_ms = (time.perf_counter() - started) * 1000
        try:
            project = (await store.list_projects())[0]
            conversation = (await store.list_conversations(project.id))[0]
            loop = asyncio.get_running_loop()
            heartbeat_at = loop.time()
            heartbeat = loop.create_future()
            loop.call_soon(lambda: heartbeat.set_result(loop.time()))

            write_latencies: list[float] = []
            for index in range(sequential_writes):
                operation_started = time.perf_counter()
                await store.append_message(
                    conversation_id=conversation.id,
                    project_id=project.id,
                    sender_type="agent",
                    sender_id="benchmark",
                    sender_name="Benchmark",
                    message_kind="progress",
                    content=f"sequential-{index}",
                )
                write_latencies.append((time.perf_counter() - operation_started) * 1000)

            heartbeat_lag_ms = (await heartbeat - heartbeat_at) * 1000
            concurrent_started = time.perf_counter()
            await asyncio.gather(
                *(
                    store.append_message(
                        conversation_id=conversation.id,
                        project_id=project.id,
                        sender_type="agent",
                        sender_id=f"worker-{index % 8}",
                        sender_name="Benchmark",
                        message_kind="progress",
                        content=f"concurrent-{index}",
                    )
                    for index in range(concurrent_writes)
                )
            )
            concurrent_total_ms = (time.perf_counter() - concurrent_started) * 1000
            read_started = time.perf_counter()
            messages = await store.list_messages(conversation.id)
            read_ms = (time.perf_counter() - read_started) * 1000
            ordered = all(
                left.created_at_utc <= right.created_at_utc
                for left, right in zip(messages, messages[1:])
            )
            return {
                "initialization_ms": round(initialize_ms, 3),
                "sequential_writes": sequential_writes,
                "write_p50_ms": round(statistics.median(write_latencies), 3),
                "write_p95_ms": round(
                    sorted(write_latencies)[int(0.95 * (len(write_latencies) - 1))], 3
                ),
                "heartbeat_scheduling_lag_ms": round(heartbeat_lag_ms, 3),
                "concurrent_writes": concurrent_writes,
                "concurrent_total_ms": round(concurrent_total_ms, 3),
                "list_messages_ms": round(read_ms, 3),
                "messages_read": len(messages),
                "message_order_preserved": ordered,
            }
        finally:
            store.close()


if __name__ == "__main__":
    print(json.dumps(asyncio.run(run_benchmark()), indent=2))
