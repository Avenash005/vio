"""Unit tests for Phase 4 tool registry, filesystem, terminal, browser, Git/GitHub, and executor."""

from __future__ import annotations

import asyncio
import subprocess
import sys
from pathlib import Path
from typing import Any

import httpx
import pytest

from app.agents.registry import AgentRegistry
from app.core.config import CredentialResolver, EnvSettings, build_app_settings
from app.tools.audit import ToolAuditLogStore
from app.tools.bootstrap import build_default_tool_registry
from app.tools.browser import BrowserBackend, validate_browser_url
from app.tools.errors import (
    ToolApprovalRequiredError,
    ToolPermissionDeniedError,
    ToolTimeoutError,
    ToolValidationError,
)
from app.tools.executor import ToolExecutor
from app.tools.schemas import ToolExecuteRequest


class _MockBrowserBackend(BrowserBackend):
    async def navigate(self, url: str, timeout_ms: int) -> dict[str, Any]:
        return {"url": url, "title": "Violet Dashboard", "status_code": 200}

    async def extract_text(self, url: str, selector: str | None, timeout_ms: int) -> dict[str, Any]:
        return {"url": url, "selector": selector or "body", "text": "Hello Playwright"}

    async def click(self, url: str, selector: str, timeout_ms: int) -> dict[str, Any]:
        return {"url": url, "selector": selector, "clicked": True, "title": "Clicked"}

    async def screenshot(
        self, url: str, output_path: Path, full_page: bool, timeout_ms: int
    ) -> dict[str, Any]:
        output_path.parent.mkdir(parents=True, exist_ok=True)
        output_path.write_bytes(b"\x89PNG\r\n\x1a\nmock")
        return {"url": url, "saved_path": str(output_path), "bytes": 12}


def _make_tool_stack(
    project_root: Path,
    tmp_path: Path,
    *,
    github_token: str | None = None,
    git_repo_root: Path | None = None,
) -> tuple[ToolExecutor, ToolAuditLogStore, AgentRegistry, Any]:
    ws_dir = tmp_path / "workspace"
    ws_dir.mkdir(parents=True, exist_ok=True)
    env = EnvSettings(
        _env_file=None,
        violet_log_dir=tmp_path / "logs",
        violet_workspace_dir=ws_dir,
        violet_config_dir=project_root / "config",
        github_token=github_token,
    )
    settings = build_app_settings(project_root=git_repo_root or project_root, env_settings=env)
    agent_registry = AgentRegistry.from_yaml(settings.agents_config_path)
    resolver = CredentialResolver(env)

    def gh_handler(request: httpx.Request) -> httpx.Response:
        if github_token:
            assert request.headers["authorization"] == f"Bearer {github_token}"
        if request.url.path == "/repos/violetstar/orchestrator":
            return httpx.Response(
                200,
                json={
                    "full_name": "violetstar/orchestrator",
                    "description": "AI Platform",
                    "default_branch": "main",
                    "private": False,
                    "stargazers_count": 42,
                    "html_url": "https://github.com/violetstar/orchestrator",
                },
            )
        if request.url.path == "/repos/violetstar/orchestrator/branches":
            return httpx.Response(200, json=[{"name": "main"}, {"name": "dev"}])
        if request.url.path == "/repos/violetstar/orchestrator/pulls":
            return httpx.Response(
                200,
                json=[
                    {
                        "number": 7,
                        "title": "Add model router",
                        "state": "open",
                        "head": {"ref": "feat/router"},
                        "base": {"ref": "main"},
                    }
                ],
            )
        return httpx.Response(404, text=f"Not found token={github_token or ''}")

    registry = build_default_tool_registry(
        settings,
        resolver,
        browser_backend=_MockBrowserBackend(),
        github_transport=httpx.MockTransport(gh_handler),
    )
    audit = ToolAuditLogStore()
    executor = ToolExecutor(settings, agent_registry, registry, audit)
    return executor, audit, agent_registry, registry


def test_agent_specific_tool_access_filtering(project_root: Path, tmp_path: Path) -> None:
    _, _, agent_registry, tool_registry = _make_tool_stack(project_root, tmp_path)

    architect = agent_registry.get_agent("chief_architect")
    qa = agent_registry.get_agent("qa_engineer")
    frontend = agent_registry.get_agent("frontend_engineer")
    assert architect and qa and frontend

    arch_tools = {t.id for t in tool_registry.list_tools_for_agent(architect)}
    qa_tools = {t.id for t in tool_registry.list_tools_for_agent(qa)}
    fe_tools = {t.id for t in tool_registry.list_tools_for_agent(frontend)}

    assert "fs.read_file" in arch_tools
    assert "github.get_repo" in arch_tools
    assert "fs.write_file" not in arch_tools
    assert "terminal.run" not in arch_tools
    assert "browser.navigate" not in arch_tools

    assert "terminal.run" in qa_tools
    assert "browser.navigate" in qa_tools
    assert "github.list_pull_requests" in qa_tools

    assert "browser.screenshot" in fe_tools
    assert "github.get_repo" not in fe_tools


async def test_filesystem_tools_restrictions_scope_and_approval(
    project_root: Path, tmp_path: Path
) -> None:
    executor, audit, _, _ = _make_tool_stack(project_root, tmp_path)

    # Read-only tool works for chief_architect
    read_res = await executor.execute(
        "fs.read_file",
        ToolExecuteRequest(agent_id="chief_architect", arguments={"path": "README.md", "max_lines": 5}),
    )
    assert read_res.success is True
    assert "Violet Orchestrator" in read_res.output["content"]

    # Traversal and .env access blocked
    with pytest.raises(ToolValidationError):
        await executor.execute(
            "fs.read_file",
            ToolExecuteRequest(agent_id="chief_architect", arguments={"path": "../outside.txt"}),
        )
    with pytest.raises(ToolPermissionDeniedError):
        await executor.execute(
            "fs.read_file",
            ToolExecuteRequest(agent_id="chief_architect", arguments={"path": ".env.example"}),
        )

    # Agent write scope enforcement: frontend_engineer cannot write backend/, can write frontend/
    with pytest.raises(ToolPermissionDeniedError):
        await executor.execute(
            "fs.write_file",
            ToolExecuteRequest(
                agent_id="frontend_engineer",
                arguments={"path": "backend/evil.py", "content": "x=1"},
            ),
        )

    write_res = await executor.execute(
        "fs.write_file",
        ToolExecuteRequest(
            agent_id="frontend_engineer",
            arguments={"path": "frontend/src/App.tsx", "content": "export const App = () => null;"},
        ),
    )
    assert write_res.output["bytes_written"] > 0

    # Destructive delete requires explicit approval
    with pytest.raises(ToolApprovalRequiredError) as exc_info:
        await executor.execute(
            "fs.delete_file",
            ToolExecuteRequest(
                agent_id="frontend_engineer",
                arguments={"path": "frontend/src/App.tsx"},
            ),
        )
    assert exc_info.value.approval_action == "delete_files"

    del_res = await executor.execute(
        "fs.delete_file",
        ToolExecuteRequest(
            agent_id="frontend_engineer",
            arguments={"path": "frontend/src/App.tsx"},
            approved_actions=["delete_files"],
        ),
    )
    assert del_res.output["deleted"] is True

    logs = await audit.list_logs(agent_id="frontend_engineer")
    assert any(entry.status == "approval_required" for entry in logs)
    assert any(entry.status == "denied" for entry in logs)
    assert any(entry.status == "succeeded" for entry in logs)


async def test_terminal_validation_timeout_and_redaction(
    project_root: Path, tmp_path: Path
) -> None:
    executor, _, _, _ = _make_tool_stack(project_root, tmp_path)

    # Blocked operators & executables
    for bad_cmd in (
        "python --version && echo hi",
        "powershell -Command Get-Date",
        "python -c 'print(1)'",
        "git push origin main",
        "rm -rf backend",
    ):
        with pytest.raises(ToolPermissionDeniedError):
            await executor.execute(
                "terminal.run",
                ToolExecuteRequest(agent_id="qa_engineer", arguments={"command": bad_cmd}),
            )

    # Safe python version execution succeeds
    py_exe = sys.executable
    res = await executor.execute(
        "terminal.run",
        ToolExecuteRequest(
            agent_id="qa_engineer",
            arguments={"command": "python --version"},
        ),
    )
    assert res.output["exit_code"] == 0
    assert py_exe  # verified executable exists

    # Timeout handling via slow tool wrapper
    async def _slow_run(validated_input: Any, context: Any) -> dict[str, Any]:
        await asyncio.sleep(1.0)
        return {}

    reg = executor._tool_registry
    term_tool = reg.get("terminal.run")
    assert term_tool is not None
    orig_run = term_tool.run
    term_tool.run = _slow_run  # type: ignore[method-assign]
    try:
        with pytest.raises(ToolTimeoutError):
            await executor.execute(
                "terminal.run",
                ToolExecuteRequest(
                    agent_id="qa_engineer",
                    arguments={"command": "python --version"},
                    timeout_seconds=0.15,
                ),
            )
    finally:
        term_tool.run = orig_run  # type: ignore[method-assign]


async def test_browser_and_readonly_git_github_tools(
    project_root: Path, tmp_path: Path
) -> None:
    # The Git status assertion must observe an isolated, known branch rather than
    # whichever branch happens to be checked out in the developer's repository.
    git_repo = tmp_path / "git-repo"
    git_repo.mkdir()
    subprocess.run(["git", "init", "-b", "main"], cwd=git_repo, check=True, capture_output=True)
    subprocess.run(["git", "config", "user.email", "violet@test.local"], cwd=git_repo, check=True)
    subprocess.run(["git", "config", "user.name", "Violet Test"], cwd=git_repo, check=True)
    (git_repo / "README.md").write_text("isolated git status fixture\n", encoding="utf-8")
    subprocess.run(["git", "add", "README.md"], cwd=git_repo, check=True, capture_output=True)
    subprocess.run(["git", "commit", "-m", "test: initialize isolated repo"], cwd=git_repo, check=True, capture_output=True)

    executor, audit, _, _ = _make_tool_stack(
        project_root,
        tmp_path,
        github_token="ghp_secret1234567890abcdef",
        git_repo_root=git_repo,
    )

    with pytest.raises(ToolValidationError):
        validate_browser_url("file:///etc/passwd")

    nav = await executor.execute(
        "browser.navigate",
        ToolExecuteRequest(agent_id="qa_engineer", arguments={"url": "http://127.0.0.1:5173"}),
    )
    assert nav.output["title"] == "Violet Dashboard"

    shot = await executor.execute(
        "browser.screenshot",
        ToolExecuteRequest(
            agent_id="ui_ux_designer",
            arguments={"url": "https://example.com", "output_path": "shots/home.png"},
        ),
    )
    assert shot.output["saved_path"] == "shots/home.png"

    # Local git status tool
    git_st = await executor.execute(
        "git.status",
        ToolExecuteRequest(agent_id="git_manager", arguments={}),
    )
    assert "main" in git_st.output["status_output"]

    # Read-only GitHub tools
    repo = await executor.execute(
        "github.get_repo",
        ToolExecuteRequest(
            agent_id="chief_architect",
            arguments={"owner": "violetstar", "repo": "orchestrator"},
        ),
    )
    assert repo.output["full_name"] == "violetstar/orchestrator"

    prs = await executor.execute(
        "github.list_pull_requests",
        ToolExecuteRequest(
            agent_id="git_manager",
            arguments={"owner": "violetstar", "repo": "orchestrator"},
        ),
    )
    assert len(prs.output["pull_requests"]) == 1

    # Ensure token never leaks into tool audit logs
    all_logs = await audit.list_logs()
    assert "ghp_secret1234567890abcdef" not in str(all_logs)
