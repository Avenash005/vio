"""Comprehensive tests for Phase 12 Workstream 3: Deep Code Reviewer & Evidence Pipeline."""

from __future__ import annotations

import json
import os
import shutil
import sqlite3
import subprocess
from pathlib import Path
from typing import Any

import pytest
from fastapi.testclient import TestClient

from app.agents.registry import AgentRegistry
from app.core.config import CredentialResolver, EnvSettings, build_app_settings
from app.main import create_app
from app.models.errors import ProviderUnavailableError
from app.models.gateway import ModelGateway
from app.models.provider_manager import ProviderManager
from app.models.registry import ModelRegistry
from app.models.router import ModelRouter
from app.models.schemas import InferenceResponse
from app.orchestrator.context import SharedContextStore
from app.orchestrator.logs import ExecutionLogStore
from app.orchestrator.messaging import MessageBus
from app.orchestrator.permissions import PermissionEnforcer
from app.orchestrator.review_pipeline import CodeReviewPipeline
from app.orchestrator.runtime import AgentRuntime
from app.orchestrator.scheduler import TaskScheduler
from app.orchestrator.schemas import TaskCreateRequest
from app.orchestrator.state import TaskState
from app.orchestrator.worktrees import WorktreeManager
from app.storage.migrations import apply_migrations, rollback_migrations
from app.storage.store import CommandSpaceStore
from tests.conftest import make_mock_ollama_client


def _init_git(repo: Path) -> None:
    repo.mkdir(parents=True, exist_ok=True)
    subprocess.run(["git", "init", "-b", "main"], cwd=repo, check=True, capture_output=True)
    subprocess.run(["git", "config", "user.email", "rev@test.local"], cwd=repo, check=True)
    subprocess.run(["git", "config", "user.name", "Reviewer Test"], cwd=repo, check=True)
    (repo / "base.py").write_text("VALUE = 1\n", encoding="utf-8")
    subprocess.run(["git", "add", "."], cwd=repo, check=True)
    subprocess.run(["git", "commit", "-m", "init"], cwd=repo, check=True, capture_output=True)


def _make_review_stack(
    project_root: Path,
    tmp_path: Path,
    *,
    db_name: str = "ws3_review.db",
    max_files: int = 40,
    max_file_bytes: int = 65_536,
    max_total_context_bytes: int = 180_000,
) -> tuple[CommandSpaceStore, SharedContextStore, MessageBus, ModelGateway, CodeReviewPipeline]:
    env = EnvSettings(
        _env_file=None,
        violet_log_dir=tmp_path / "logs",
        violet_workspace_dir=tmp_path / "ws",
        openai_api_key="sk-test-review-secret",
    )
    settings = build_app_settings(project_root=project_root, env_settings=env)
    agent_registry = AgentRegistry.from_yaml(settings.agents_config_path)
    model_registry = ModelRegistry.from_yaml(settings.models_config_path)
    resolver = CredentialResolver(env)
    manager = ProviderManager(model_registry=model_registry, settings=settings, credential_resolver=resolver)
    router = ModelRouter(
        model_registry=model_registry,
        settings=settings,
        ollama_client=make_mock_ollama_client(connected=False),
        circuit_breakers=manager.circuit_breakers,
    )
    gateway = ModelGateway(model_registry=model_registry, provider_manager=manager, router=router)
    store = CommandSpaceStore(tmp_path / db_name)
    ctx = SharedContextStore(command_store=store)
    bus = MessageBus(agent_registry, command_store=store)
    pipeline = CodeReviewPipeline(
        model_gateway=gateway,
        context_store=ctx,
        message_bus=bus,
        command_store=store,
        max_files=max_files,
        max_file_bytes=max_file_bytes,
        max_total_context_bytes=max_total_context_bytes,
    )
    return store, ctx, bus, gateway, pipeline


def _stub_gateway_response(gateway: ModelGateway, payload_fn) -> None:
    async def _fake_gen(req: Any) -> InferenceResponse:
        content = payload_fn(req)
        return InferenceResponse(
            provider_id="openai",
            model="gpt-4o",
            model_profile_id="cloud-openai-reasoning",
            requested_model_id="cloud-openai-reasoning",
            selected_model_id="cloud-openai-reasoning",
            content=content if isinstance(content, str) else json.dumps(content),
            latency_ms=10.0,
            finish_reason="stop",
        )

    gateway.generate = _fake_gen  # type: ignore[method-assign]


def test_migration_v6_and_rollback_safety(tmp_path: Path) -> None:
    db_path = tmp_path / "mig_v6.db"
    conn = sqlite3.connect(str(db_path))
    try:
        applied = apply_migrations(conn)
        assert applied == [1, 2, 3, 4, 5, 6]
        tables = {
            r[0]
            for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall()
        }
        assert {"review_reports", "review_findings"}.issubset(tables)

        rolled = rollback_migrations(conn, 5)
        assert rolled == [6]
        tables_after = {
            r[0]
            for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall()
        }
        assert "review_reports" not in tables_after
        assert "review_findings" not in tables_after
        assert "tool_executions" in tables_after

        reapplied = apply_migrations(conn)
        assert reapplied == [6]
    finally:
        conn.close()


async def test_real_source_inspection_git_and_non_git_with_secret_redaction(
    project_root: Path, tmp_path: Path
) -> None:
    store, _, _, gateway, pipeline = _make_review_stack(project_root, tmp_path)
    prompts_seen: list[str] = []
    _stub_gateway_response(
        gateway,
        lambda req: (
            prompts_seen.append(req.messages[-1].content)
            or {"summary": "Clean review", "findings": []}
        ),
    )

    try:
        # 1. Git repository with uncommitted file (containing secret literal to test redaction!)
        git_ws = tmp_path / "git_ws"
        _init_git(git_ws)
        (git_ws / "service.py").write_text(
            "def greet() -> str:\n    token = 'sk-hardcoded-secret-token-value-9999'\n    return token\n",
            encoding="utf-8",
        )
        rep_git = await pipeline.review_workspace(git_ws, run_tests=False)
        assert any(f.path == "service.py" for f in rep_git.inspected_files)
        # Raw secret must NEVER leak into LLM prompt or persisted findings
        assert "sk-hardcoded-secret-token-value-9999" not in prompts_seen[-1]
        assert "sk-hardcoded-secret-token-value-9999" not in rep_git.model_dump_json()
        # Deterministic secret scan catches it cleanly -> NEEDS_CHANGES (never PASS)
        assert rep_git.status == "NEEDS_CHANGES"
        assert any(f.severity == "critical" and f.source == "deterministic" for f in rep_git.findings)

        # 2. Non-Git workspace works via fallback scan -> PASS on clean code
        non_git_ws = tmp_path / "plain_ws"
        non_git_ws.mkdir()
        (non_git_ws / "math_util.py").write_text(
            "def add(a: int, b: int) -> int:\n    return a + b\n",
            encoding="utf-8",
        )
        rep_plain = await pipeline.review_workspace(non_git_ws, run_tests=False)
        assert rep_plain.status == "PASS"
        assert [f.path for f in rep_plain.inspected_files] == ["math_util.py"]
        assert "def add(a: int, b: int) -> int:" in prompts_seen[-1]
    finally:
        store.close()


async def test_path_traversal_and_symlink_escape_rejected(
    project_root: Path, tmp_path: Path
) -> None:
    store, _, _, gateway, pipeline = _make_review_stack(project_root, tmp_path)
    _stub_gateway_response(gateway, lambda _req: {"summary": "Clean", "findings": []})
    try:
        ws = tmp_path / "sym_ws"
        ws.mkdir()
        outside = tmp_path / "outside_secret.py"
        outside.write_text("SECRET_DATA = 'do-not-read'\n", encoding="utf-8")
        (ws / "good.py").write_text("X = 42\n", encoding="utf-8")

        symlink_target = ws / "escape_link.py"
        try:
            os.symlink(outside, symlink_target)
            symlink_created = True
        except OSError:
            symlink_created = False

        rep = await pipeline.review_workspace(
            ws,
            target_paths=["../../outside_secret.py", *(["escape_link.py"] if symlink_created else [])],
            run_tests=False,
        )
        assert rep.status == "BLOCKED"
        reasons = {s.reason for s in rep.skipped_files}
        assert "outside_workspace" in reasons
        if symlink_created:
            assert "symlink_escape" in reasons
        assert "do-not-read" not in rep.model_dump_json()
    finally:
        store.close()


async def test_binary_oversized_secret_and_limit_exclusions(
    project_root: Path, tmp_path: Path
) -> None:
    store, _, _, gateway, pipeline = _make_review_stack(
        project_root,
        tmp_path,
        max_files=2,
        max_file_bytes=500,
    )
    _stub_gateway_response(gateway, lambda _req: {"summary": "Checked limits", "findings": []})
    try:
        ws = tmp_path / "limits_ws"
        (ws / "node_modules" / "pkg").mkdir(parents=True)
        (ws / "node_modules" / "pkg" / "dep.js").write_text("module.exports = 1;\n", encoding="utf-8")
        (ws / ".env").write_text("API_KEY=secret\n", encoding="utf-8")
        (ws / "cert.pem").write_text("PRIVATE KEY DATA\n", encoding="utf-8")
        (ws / "logo.png").write_bytes(b"\x89PNG\r\n\x1a\n\x00\x00binary")
        (ws / "huge.py").write_text("x = 1\n" * 300, encoding="utf-8")
        (ws / "a_ok.py").write_text("A = 1\n", encoding="utf-8")
        (ws / "b_ok.py").write_text("B = 2\n", encoding="utf-8")
        (ws / "c_extra.py").write_text("C = 3\n", encoding="utf-8")

        rep = await pipeline.review_workspace(ws, run_tests=False)
        assert len(rep.inspected_files) == 2
        skipped_by_reason = {s.reason for s in rep.skipped_files}
        assert "secret_file" in skipped_by_reason
        assert "binary" in skipped_by_reason
        assert "oversized" in skipped_by_reason
        assert "file_limit_exceeded" in skipped_by_reason
        # Skipped files present -> PASS_WITH_WARNINGS (never silent PASS)
        assert rep.status == "PASS_WITH_WARNINGS"
    finally:
        store.close()


async def test_line_range_validation_invalid_llm_findings_rejected_and_deduped(
    project_root: Path, tmp_path: Path
) -> None:
    store, _, _, gateway, pipeline = _make_review_stack(project_root, tmp_path)

    ws = tmp_path / "val_ws"
    ws.mkdir()
    (ws / "app.py").write_text(
        "def run_query(user_id: str) -> str:\n"
        "    sql = f'SELECT * FROM users WHERE id = {user_id}'\n"
        "    return sql\n",
        encoding="utf-8",
    )

    llm_payload = {
        "summary": "Found SQL injection and hallucinations.",
        "findings": [
            # Valid high finding + duplicate overlapping finding
            {
                "severity": "high",
                "category": "security",
                "file_path": "app.py",
                "start_line": 2,
                "end_line": 2,
                "description": "Unsanitized string interpolation in SQL query",
                "technical_reasoning": "Direct f-string formatting into SQL allows SQL injection.",
                "reproduction": "Pass `' OR '1'='1` as user_id.",
                "remediation": "Use parameterized SQL bindings.",
                "confidence": 0.95,
                "evidence_excerpt": "SELECT * FROM users WHERE id = {user_id}",
            },
            {
                "severity": "medium",
                "category": "security",
                "file_path": "app.py",
                "start_line": 1,
                "end_line": 3,
                "description": "Unsanitized string interpolation in SQL query",
                "technical_reasoning": "Duplicate overlapping description.",
                "reproduction": "Same.",
                "remediation": "Use parameters.",
                "confidence": 0.6,
            },
            # Invalid: missing file
            {
                "severity": "critical",
                "category": "bug",
                "file_path": "nonexistent.py",
                "start_line": 1,
                "end_line": 1,
                "description": "Ghost finding",
                "technical_reasoning": "N/A",
                "reproduction": "N/A",
                "remediation": "N/A",
                "confidence": 0.9,
            },
            # Invalid: traversal path
            {
                "severity": "high",
                "category": "security",
                "file_path": "../outside.py",
                "start_line": 1,
                "end_line": 1,
                "description": "Traversal",
                "technical_reasoning": "N/A",
                "reproduction": "N/A",
                "remediation": "N/A",
                "confidence": 0.8,
            },
            # Invalid: out-of-range line number
            {
                "severity": "low",
                "category": "style",
                "file_path": "app.py",
                "start_line": 1,
                "end_line": 999,
                "description": "Out of bounds",
                "technical_reasoning": "N/A",
                "reproduction": "N/A",
                "remediation": "N/A",
                "confidence": 0.8,
            },
            # Invalid: malformed severity
            {
                "severity": "catastrophic",
                "category": "style",
                "file_path": "app.py",
                "start_line": 1,
                "end_line": 1,
                "description": "Bad severity",
                "technical_reasoning": "N/A",
                "reproduction": "N/A",
                "remediation": "N/A",
                "confidence": 0.5,
            },
            # Invalid: unsupported/hallucinated evidence excerpt
            {
                "severity": "medium",
                "category": "bug",
                "file_path": "app.py",
                "start_line": 2,
                "end_line": 2,
                "description": "Hallucinated snippet",
                "technical_reasoning": "Fake call",
                "reproduction": "Run fake",
                "remediation": "Remove fake",
                "confidence": 0.9,
                "evidence_excerpt": "subprocess.Popen(shell=True)",
            },
        ],
    }
    _stub_gateway_response(gateway, lambda _req: llm_payload)

    try:
        rep = await pipeline.review_workspace(ws, run_tests=False)
        assert rep.status == "NEEDS_CHANGES"  # High finding blocks PASS
        assert len(rep.findings) == 1  # Overlapping duplicate merged, 5 invalids rejected
        assert rep.findings[0].severity == "high"
        assert rep.findings[0].finding_id.startswith("revf-")
        assert len(rep.rejected_findings) == 5
    finally:
        store.close()


async def test_deterministic_check_failures_and_model_failure_states(
    project_root: Path, tmp_path: Path
) -> None:
    store, _, _, gateway, pipeline = _make_review_stack(project_root, tmp_path)
    try:
        # 1. Failing py_compile syntax check -> NEEDS_CHANGES (never masked as PASS even if LLM says PASS!)
        _stub_gateway_response(gateway, lambda _req: {"summary": "Looks great!", "findings": []})
        broken_ws = tmp_path / "broken_py"
        broken_ws.mkdir()
        (broken_ws / "bad.py").write_text("def broken(:\n    pass\n", encoding="utf-8")

        rep_syntax = await pipeline.review_workspace(broken_ws, run_tests=False)
        assert rep_syntax.status == "NEEDS_CHANGES"
        compile_chk = next(c for c in rep_syntax.checks if c.check_id == "python_py_compile")
        assert compile_chk.status == "failed"
        assert any(f.source == "deterministic" and f.category == "syntax" for f in rep_syntax.findings)

        # 2. Model provider outage -> BLOCKED (even on syntactically valid workspace)
        clean_ws = tmp_path / "clean_py"
        clean_ws.mkdir()
        (clean_ws / "ok.py").write_text("OK = True\n", encoding="utf-8")

        async def _fail_gen(_req: Any) -> InferenceResponse:
            raise ProviderUnavailableError("All providers down", provider_id="openai")

        gateway.generate = _fail_gen  # type: ignore[method-assign]
        rep_model_err = await pipeline.review_workspace(clean_ws, run_tests=False)
        assert rep_model_err.status == "BLOCKED"
        assert rep_model_err.model_error is not None

        # 3. Malformed non-JSON artifact -> BLOCKED
        _stub_gateway_response(gateway, lambda _req: "LGTM without valid json")
        rep_bad_json = await pipeline.review_workspace(clean_ws, run_tests=False)
        assert rep_bad_json.status == "BLOCKED"
        assert "Invalid JSON" in (rep_bad_json.model_error or "")
    finally:
        store.close()


async def test_empty_workspace_and_missing_files_return_blocked(
    project_root: Path, tmp_path: Path
) -> None:
    store, _, _, gateway, pipeline = _make_review_stack(project_root, tmp_path)
    _stub_gateway_response(gateway, lambda _req: {"summary": "Empty ok", "findings": []})
    try:
        rep_missing_ws = await pipeline.review_workspace(tmp_path / "nonexistent_dir", run_tests=False)
        assert rep_missing_ws.status == "BLOCKED"

        empty_ws = tmp_path / "empty_ws"
        empty_ws.mkdir()
        rep_empty = await pipeline.review_workspace(empty_ws, run_tests=False)
        assert rep_empty.status == "BLOCKED"

        # Clean file present, explicit target file missing -> BLOCKED
        (empty_ws / "exists.py").write_text("X = 1\n", encoding="utf-8")
        rep_missing_file = await pipeline.review_workspace(
            empty_ws, target_paths=["exists.py", "missing.py"], run_tests=False
        )
        assert rep_missing_file.status == "BLOCKED"
        assert any(s.path == "missing.py" and s.reason == "missing" for s in rep_missing_file.skipped_files)
    finally:
        store.close()


async def test_review_persistence_messagebus_idempotency_and_restart_survival(
    project_root: Path, tmp_path: Path
) -> None:
    db_name = "ws3_persist.db"
    store1, ctx1, bus1, gateway1, pipeline1 = _make_review_stack(
        project_root, tmp_path, db_name=db_name
    )
    _stub_gateway_response(
        gateway1,
        lambda _req: {
            "summary": "Warning on magic constant.",
            "findings": [
                {
                    "severity": "low",
                    "category": "maintainability",
                    "file_path": "mod.py",
                    "start_line": 1,
                    "end_line": 1,
                    "description": "Use named constant instead of magic literal",
                    "technical_reasoning": "Improves clarity",
                    "reproduction": "Inspect mod.py line 1",
                    "remediation": "Define MAX_RETRIES constant",
                    "confidence": 0.85,
                    "evidence_excerpt": "X = 999",
                }
            ],
        },
    )
    ws = tmp_path / "persist_ws"
    ws.mkdir()
    (ws / "mod.py").write_text("X = 999\n", encoding="utf-8")

    rep1 = await pipeline1.review_workspace(
        ws,
        task_id="task-rev-1",
        project_id="proj-rev-1",
        context_id="ctx-rev-1",
        recipient_agent_id="backend_engineer",
        run_tests=False,
    )
    assert rep1.status == "PASS_WITH_WARNINGS"

    # Re-run identical review on unchanged files -> fingerprint idempotency prevents duplicate DB/MessageBus entries!
    rep2 = await pipeline1.review_workspace(
        ws,
        task_id="task-rev-1",
        project_id="proj-rev-1",
        context_id="ctx-rev-1",
        recipient_agent_id="backend_engineer",
        run_tests=False,
    )
    assert rep2.review_id == rep1.review_id
    reports_in_db = await store1.list_review_reports(project_id="proj-rev-1")
    assert len(reports_in_db) == 1
    msgs_before_restart = await bus1.list_messages(to_agent_id="backend_engineer")
    assert len(msgs_before_restart) == 1
    assert msgs_before_restart[0].message_type == "review"
    store1.close()

    # Simulate restart with fresh Store + MessageBus hydration
    store2 = CommandSpaceStore(tmp_path / db_name)
    agent_registry = AgentRegistry.from_yaml(project_root / "config" / "agents.yaml")
    bus2 = MessageBus(agent_registry, command_store=store2)
    await bus2.hydrate()
    try:
        hydrated_report = await store2.get_review_report(rep1.review_id)
        assert hydrated_report is not None
        assert hydrated_report["status"] == "PASS_WITH_WARNINGS"
        assert len(hydrated_report["findings"]) == 1
        assert hydrated_report["findings"][0]["finding_id"] == rep1.findings[0].finding_id

        hydrated_msgs = await bus2.list_messages(to_agent_id="backend_engineer")
        assert len(hydrated_msgs) == 1
        assert hydrated_msgs[0].id == msgs_before_restart[0].id
    finally:
        store2.close()


async def test_scheduler_qa_remediation_and_api_integration(
    project_root: Path, tmp_path: Path
) -> None:
    env = EnvSettings(
        _env_file=None,
        violet_log_dir=tmp_path / "logs",
        violet_workspace_dir=tmp_path / "ws",
        openai_api_key="sk-test-api",
    )
    isolated_project_root = tmp_path / "review-project-root"
    shutil.copytree(project_root / "config", isolated_project_root / "config")
    settings = build_app_settings(project_root=isolated_project_root, env_settings=env)
    agent_registry = AgentRegistry.from_yaml(settings.agents_config_path)
    model_registry = ModelRegistry.from_yaml(settings.models_config_path)
    resolver = CredentialResolver(env)
    manager = ProviderManager(model_registry=model_registry, settings=settings, credential_resolver=resolver)
    router = ModelRouter(
        model_registry=model_registry,
        settings=settings,
        ollama_client=make_mock_ollama_client(connected=False),
        circuit_breakers=manager.circuit_breakers,
    )
    gateway = ModelGateway(model_registry=model_registry, provider_manager=manager, router=router)
    store = CommandSpaceStore(tmp_path / "ws3_sched.db")
    ctx = SharedContextStore(command_store=store)
    bus = MessageBus(agent_registry, command_store=store)
    logs = ExecutionLogStore(command_store=store)

    proj_ws = settings.workspace_dir / "projects" / "proj-ws3"
    _init_git(proj_ws)
    (proj_ws / "service.py").write_text("SECRET = 'sk-leak-in-source-000000000000'\n", encoding="utf-8")

    # Gateway returns PASS from LLM, but deterministic secret scan MUST catch leak -> NEEDS_CHANGES -> blocks downstream!
    _stub_gateway_response(gateway, lambda _req: {"summary": "LLM found no issues", "findings": []})

    runtime = AgentRuntime(
        agent_registry=agent_registry,
        model_gateway=gateway,
        model_router=router,
        context_store=ctx,
        message_bus=bus,
        log_store=logs,
        command_store=store,
        workspace_dir=settings.workspace_dir,
    )
    scheduler = TaskScheduler(
        settings,
        agent_registry,
        runtime,
        PermissionEnforcer(settings.security),
        WorktreeManager(repo_root=settings.workspace_dir, workspace_dir=settings.workspace_dir / "wt"),
        logs,
        bus,
        ctx,
        command_store=store,
    )

    await scheduler.start()
    try:
        # Completed backend implementation precedes review so remediation targets backend_engineer
        impl = await scheduler.submit_task(
            TaskCreateRequest(
                title="Implement service",
                description="Write service.py",
                assigned_agent_id="backend_engineer",
                project_id="proj-ws3",
                project_repo_root=str(proj_ws),
                max_remediation_attempts=1,
            ),
            _wake=False,
        )
        # Stub normal runtime execution for non-review tasks quickly by pre-marking impl completed
        # Or wait: gateway returns {"summary": ...} for impl too -> impl completes cleanly!
        await scheduler.run_until_idle(timeout_seconds=5.0)
        assert (await scheduler.get_task(impl.id)).state == TaskState.COMPLETED

        rev_task = await scheduler.submit_task(
            TaskCreateRequest(
                title="Review service.py",
                description="Perform deep code review",
                assigned_agent_id="code_reviewer",
                project_id="proj-ws3",
                project_repo_root=str(proj_ws),
                target_paths=["service.py"],
                max_remediation_attempts=1,
            ),
            _wake=False,
        )
        pub_task = await scheduler.submit_task(
            TaskCreateRequest(
                title="Publish reviewed branch",
                description="Depends on review passing",
                assigned_agent_id="git_manager",
                dependencies=[rev_task.id],
                project_id="proj-ws3",
                project_repo_root=str(proj_ws),
            ),
            _wake=False,
        )
        await scheduler.run_until_idle(timeout_seconds=10.0)

        rev_done = await scheduler.get_task(rev_task.id)
        assert rev_done is not None
        assert rev_done.review_status == "NEEDS_CHANGES"
        assert rev_done.state == TaskState.FAILED

        # Because remediation failed re-verification too (secret still present), git_manager MUST be BLOCKED!
        pub_done = await scheduler.get_task(pub_task.id)
        assert pub_done is not None and pub_done.state == TaskState.BLOCKED

        # Clean up secret -> run direct HTTP review API -> verify PASS & GET /reviews/{id}
        (proj_ws / "service.py").write_text("SERVICE_NAME = 'violet'\n", encoding="utf-8")
        app = create_app(
            settings=settings,
            agent_registry=agent_registry,
            model_registry=model_registry,
            provider_manager=manager,
            model_router=router,
            model_gateway=gateway,
            command_store=store,
        )
        with TestClient(app) as client:
            # Each destination is outside both configured roots. Keep the
            # test independent of the host OS and the checkout's absolute path.
            outside_workspace = tmp_path / "outside-workspace"
            outside_workspace.mkdir()
            outside_workspace = outside_workspace.resolve()
            assert not outside_workspace.is_relative_to(settings.workspace_dir.resolve())
            assert not outside_workspace.is_relative_to(settings.project_root.resolve())
            unauthorized_paths = [
                str(outside_workspace),
                str(settings.workspace_dir / ".." / "outside-workspace"),
                "C:/Windows/System32",
                "/foreign-platform/absolute/workspace",
            ]

            # A symlink placed inside the workspace must not grant access to
            # its outside target. Some Windows runners do not permit symlink
            # creation without elevated privileges, so include it where the
            # host supports ordinary unprivileged directory symlinks.
            symlink_escape = settings.workspace_dir / "outside-link"
            try:
                symlink_escape.symlink_to(outside_workspace, target_is_directory=True)
            except (OSError, NotImplementedError):
                pass
            else:
                unauthorized_paths.append(str(symlink_escape))

            for unauthorized_path in unauthorized_paths:
                r_forbid = client.post(
                    "/api/v1/orchestrator/reviews",
                    json={"workspace_path": unauthorized_path, "run_tests": False},
                )
                assert r_forbid.status_code == 403, unauthorized_path

            r_ok = client.post(
                "/api/v1/orchestrator/reviews",
                json={
                    "project_id": "proj-ws3",
                    "target_paths": ["service.py"],
                    "run_tests": False,
                },
            )
            assert r_ok.status_code == 201
            body = r_ok.json()
            assert body["status"] == "PASS"
            review_id = body["review_id"]

            r_get = client.get(f"/api/v1/orchestrator/reviews/{review_id}")
            assert r_get.status_code == 200
            assert r_get.json()["status"] == "PASS"
    finally:
        await scheduler.stop()
        await manager.aclose()
        store.close()
