"""Unit and integration tests for Phase 5 GitHub Engineering Engine."""

from __future__ import annotations

import base64
import json
import subprocess
from pathlib import Path

import httpx
import pytest

from app.agents.registry import AgentRegistry
from app.core.config import CredentialResolver, EnvSettings, build_app_settings
from app.github.client import GitHubApiClient
from app.github.engine import GitHubEngineeringEngine
from app.github.errors import (
    GitApprovalRequiredError,
    GitHubWriteDisabledError,
    ProtectedBranchError,
)
from app.github.git_ops import GitEngine
from app.github.schemas import (
    CommitProposalRequest,
    GitCommitRequest,
    GitCreateBranchRequest,
    GitPushRequest,
    IssueCreateRequest,
    PullRequestCreateRequest,
    PullRequestMergeRequest,
    PullRequestReviewRequest,
)
from app.github.tools import register_github_engine_tools
from app.orchestrator.worktrees import WorktreeManager
from app.tools.audit import ToolAuditLogStore
from app.tools.bootstrap import build_default_tool_registry
from app.tools.errors import ToolApprovalRequiredError, ToolPermissionDeniedError
from app.tools.executor import ToolExecutor
from app.tools.schemas import ToolExecuteRequest


def _init_temp_git_repo(repo_dir: Path) -> None:
    repo_dir.mkdir(parents=True, exist_ok=True)
    subprocess.run(["git", "init", "-b", "main"], cwd=repo_dir, check=True, capture_output=True)
    subprocess.run(["git", "config", "user.email", "violet@example.com"], cwd=repo_dir, check=True)
    subprocess.run(["git", "config", "user.name", "Violet Bot"], cwd=repo_dir, check=True)
    (repo_dir / "README.md").write_text("# Demo Repo\n", encoding="utf-8")
    subprocess.run(["git", "add", "README.md"], cwd=repo_dir, check=True)
    subprocess.run(["git", "commit", "-m", "chore: initial commit"], cwd=repo_dir, check=True, capture_output=True)


def _mock_github_transport(expected_token: str) -> httpx.AsyncBaseTransport:
    def handler(request: httpx.Request) -> httpx.Response:
        auth = request.headers.get("authorization")
        if auth is not None:
            assert auth == f"Bearer {expected_token}"

        path = request.url.path
        if request.method == "GET" and path == "/user":
            return httpx.Response(
                200,
                json={"login": "violet-bot"},
                headers={"x-oauth-scopes": "repo, read:org"},
            )
        if request.method == "GET" and path == "/user/repos":
            return httpx.Response(
                200,
                json=[
                    {
                        "full_name": "violetstar/demo",
                        "name": "demo",
                        "owner": {"login": "violetstar"},
                        "description": "Demo service",
                        "default_branch": "main",
                        "private": True,
                        "language": "Python",
                        "stargazers_count": 12,
                        "open_issues_count": 2,
                        "html_url": "https://github.com/violetstar/demo",
                    }
                ],
            )
        if request.method == "GET" and path == "/repos/violetstar/demo":
            return httpx.Response(
                200,
                json={
                    "full_name": "violetstar/demo",
                    "name": "demo",
                    "owner": {"login": "violetstar"},
                    "default_branch": "main",
                    "private": False,
                    "language": "Python",
                },
            )
        if request.method == "GET" and path == "/repos/violetstar/demo/branches":
            return httpx.Response(200, json=[{"name": "main"}, {"name": "feat/api"}])
        if request.method == "GET" and path == "/repos/violetstar/demo/commits":
            return httpx.Response(
                200,
                json=[{"sha": "abcdef1234567", "commit": {"message": "feat: init", "author": {"name": "Dev"}}}],
            )
        if request.method == "GET" and path == "/repos/violetstar/demo/contents":
            return httpx.Response(
                200,
                json=[{"name": "README.md", "path": "README.md", "type": "file", "size": 12, "sha": "111"}],
            )
        if request.method == "GET" and path == "/repos/violetstar/demo/contents/README.md":
            encoded = base64.b64encode(b"# Demo Repo\n").decode("ascii")
            return httpx.Response(
                200,
                json={"name": "README.md", "path": "README.md", "type": "file", "encoding": "base64", "content": encoded},
            )
        if request.method == "GET" and path == "/repos/violetstar/demo/pulls":
            return httpx.Response(
                200,
                json=[{"number": 5, "title": "Add auth", "state": "open", "head": {"ref": "feat/api"}, "base": {"ref": "main"}}],
            )
        if request.method == "GET" and path == "/repos/violetstar/demo/pulls/5":
            return httpx.Response(
                200,
                json={
                    "number": 5,
                    "title": "Add auth",
                    "state": "open",
                    "draft": False,
                    "mergeable": True,
                    "head": {"ref": "feat/api", "sha": "sha123"},
                    "base": {"ref": "main"},
                    "html_url": "https://github.com/violetstar/demo/pull/5",
                },
            )
        if request.method == "GET" and path == "/repos/violetstar/demo/pulls/5/reviews":
            return httpx.Response(
                200,
                json=[{"id": 1, "state": "APPROVED", "user": {"login": "reviewer"}, "body": "LGTM"}],
            )
        if request.method == "GET" and path == "/repos/violetstar/demo/pulls/5/files":
            return httpx.Response(200, json=[{"filename": "backend/app/auth.py"}])
        if request.method == "GET" and path == "/repos/violetstar/demo/commits/sha123/status":
            return httpx.Response(200, json={"state": "success"})
        if request.method == "GET" and path == "/repos/violetstar/demo/issues":
            return httpx.Response(
                200,
                json=[
                    {"number": 9, "title": "Bug in router", "state": "open", "labels": [{"name": "bug"}]},
                    {"number": 5, "title": "Add auth", "state": "open", "pull_request": {}},
                ],
            )
        if request.method == "POST" and path == "/repos/violetstar/demo/pulls":
            body = json.loads(request.content.decode("utf-8"))
            return httpx.Response(
                201,
                json={
                    "number": 11,
                    "title": body["title"],
                    "state": "open",
                    "draft": body.get("draft", True),
                    "html_url": "https://github.com/violetstar/demo/pull/11",
                },
            )
        if request.method == "POST" and path == "/repos/violetstar/demo/pulls/11/reviews":
            return httpx.Response(200, json={"id": 99, "state": "APPROVED"})
        if request.method == "PUT" and path == "/repos/violetstar/demo/pulls/11/merge":
            return httpx.Response(200, json={"merged": True, "sha": "merge999"})
        if request.method == "POST" and path == "/repos/violetstar/demo/issues":
            body = json.loads(request.content.decode("utf-8"))
            return httpx.Response(201, json={"number": 12, "title": body["title"], "state": "open"})
        return httpx.Response(404, text=f"Not found token={expected_token}")

    return httpx.MockTransport(handler)


async def test_github_auth_discovery_browsing_and_analysis(
    project_root: Path, tmp_path: Path
) -> None:
    repo_dir = tmp_path / "repo"
    _init_temp_git_repo(repo_dir)
    token = "ghp_phase5secret1234567890"
    env = EnvSettings(
        _env_file=None,
        violet_log_dir=tmp_path / "logs",
        violet_workspace_dir=tmp_path / "workspace",
        github_token=token,
    )
    settings = build_app_settings(project_root=project_root, env_settings=env)
    settings.project_root = repo_dir
    resolver = CredentialResolver(env)
    audit = ToolAuditLogStore()
    engine = GitHubEngineeringEngine(
        settings=settings,
        api_client=GitHubApiClient(resolver, transport=_mock_github_transport(token)),
        git_engine=GitEngine(),
        worktree_manager=WorktreeManager(repo_dir, settings.workspace_dir),
        audit_store=audit,
    )

    auth = await engine.get_auth_status()
    assert auth.token_configured is True
    assert auth.authenticated is True
    assert auth.username == "violet-bot"
    assert auth.github_write_enabled is False

    repos = await engine.discover_repositories()
    assert repos.count == 1
    assert repos.repositories[0].full_name == "violetstar/demo"

    readme = await engine.browse_contents("violetstar", "demo", path="README.md")
    assert readme.kind == "file"
    assert readme.content == "# Demo Repo\n"

    analysis = await engine.analyze_repository("violetstar", "demo")
    assert "feat/api" in analysis.branches
    assert len(analysis.open_issues) == 1  # PR filtered out cleanly
    assert analysis.open_issues[0]["number"] == 9

    pr_detail = await engine.get_pull_request_detail("violetstar", "demo", 5)
    assert pr_detail.status_state == "success"
    assert pr_detail.changed_files == ["backend/app/auth.py"]

    all_logs = await audit.list_logs()
    assert token not in str(all_logs)


async def test_worktree_branch_diff_commit_and_policy_guards(
    project_root: Path, tmp_path: Path
) -> None:
    repo_dir = tmp_path / "repo"
    _init_temp_git_repo(repo_dir)
    token = "ghp_phase5secret1234567890"
    env = EnvSettings(
        _env_file=None,
        violet_log_dir=tmp_path / "logs",
        violet_workspace_dir=tmp_path / "workspace",
        github_token=token,
    )
    settings = build_app_settings(project_root=project_root, env_settings=env)
    settings.project_root = repo_dir
    resolver = CredentialResolver(env)
    audit = ToolAuditLogStore()
    wt_mgr = WorktreeManager(repo_dir, settings.workspace_dir)
    engine = GitHubEngineeringEngine(
        settings=settings,
        api_client=GitHubApiClient(resolver, transport=_mock_github_transport(token)),
        git_engine=GitEngine(),
        worktree_manager=wt_mgr,
        audit_store=audit,
    )

    # Create an isolated task worktree and modify a file inside it
    wt = await wt_mgr.acquire(
        task_id="t5",
        agent_id="backend_engineer",
        target_paths=["backend/service.py"],
        create_worktree=True,
    )
    assert wt is not None
    wt_path = Path(wt.path)
    (wt_path / "backend").mkdir(parents=True, exist_ok=True)
    (wt_path / "backend" / "service.py").write_text("def ok(): return True\n", encoding="utf-8")

    # Inspect diff & propose Conventional Commit message
    diff = await engine.inspect_diff(task_id="t5")
    assert "backend/service.py" in diff.untracked_files
    proposal = await engine.propose_commit(
        CommitProposalRequest(task_id="t5", task_title="Add service module")
    )
    assert proposal.proposed_message.startswith("feat(backend):")

    # Unapproved commit must raise GitApprovalRequiredError
    with pytest.raises(GitApprovalRequiredError):
        await engine.commit_changes(
            GitCommitRequest(message=proposal.proposed_message, task_id="t5", approved=False)
        )

    # Approved commit succeeds inside isolated worktree
    commit_res = await engine.commit_changes(
        GitCommitRequest(
            message=proposal.proposed_message,
            task_id="t5",
            approved=True,
            approved_by="user",
        )
    )
    assert commit_res.committed is True
    assert len(commit_res.commit_sha) >= 6

    # Creating a protected branch or pushing to main is always forbidden
    with pytest.raises(ProtectedBranchError):
        await engine.create_branch(GitCreateBranchRequest(branch_name="main", task_id="t5"))
    with pytest.raises(ProtectedBranchError):
        await engine.push_branch(
            GitPushRequest(branch_name="main", task_id="t5", approved=True, approved_by="user")
        )

    # With github_write_enabled=False (default), all remote GitHub writes are blocked
    with pytest.raises(GitHubWriteDisabledError):
        await engine.push_branch(
            GitPushRequest(branch_name="violet/t5", task_id="t5", approved=True, approved_by="user")
        )
    with pytest.raises(GitHubWriteDisabledError):
        await engine.create_pull_request(
            "violetstar",
            "demo",
            PullRequestCreateRequest(
                title="Add service", head="violet/t5", base="main", approved=True, approved_by="user"
            ),
        )
    with pytest.raises(GitHubWriteDisabledError):
        await engine.create_issue(
            "violetstar",
            "demo",
            IssueCreateRequest(title="Track work", approved=True, approved_by="user"),
        )

    # When explicitly enabled in settings, writes still require approval, then succeed
    settings.security.github_write_enabled = True
    with pytest.raises(GitApprovalRequiredError):
        await engine.create_pull_request(
            "violetstar",
            "demo",
            PullRequestCreateRequest(title="Add service", head="violet/t5", approved=False),
        )

    pr = await engine.create_pull_request(
        "violetstar",
        "demo",
        PullRequestCreateRequest(
            title="Add service", head="violet/t5", approved=True, approved_by="user"
        ),
    )
    assert pr.number == 11

    rev = await engine.submit_pull_request_review(
        "violetstar",
        "demo",
        11,
        PullRequestReviewRequest(event="APPROVE", body="Looks good", approved=True, approved_by="lead"),
    )
    assert rev["state"] == "APPROVED"

    merged = await engine.merge_pull_request(
        "violetstar",
        "demo",
        11,
        PullRequestMergeRequest(approved=True, approved_by="lead"),
    )
    assert merged["merged"] is True

    await wt_mgr.release("t5")


async def test_tool_executor_integration_for_git_manager(
    project_root: Path, tmp_path: Path
) -> None:
    repo_dir = tmp_path / "repo"
    _init_temp_git_repo(repo_dir)
    env = EnvSettings(
        _env_file=None,
        violet_log_dir=tmp_path / "logs",
        violet_workspace_dir=tmp_path / "workspace",
    )
    settings = build_app_settings(project_root=project_root, env_settings=env)
    settings.project_root = repo_dir
    agent_registry = AgentRegistry.from_yaml(settings.agents_config_path)
    resolver = CredentialResolver(env)
    audit = ToolAuditLogStore()
    registry = build_default_tool_registry(settings, resolver)
    wt_mgr = WorktreeManager(repo_dir, settings.workspace_dir)
    engine = GitHubEngineeringEngine(
        settings=settings,
        api_client=GitHubApiClient(resolver, transport=_mock_github_transport("unused")),
        git_engine=GitEngine(),
        worktree_manager=wt_mgr,
        audit_store=audit,
    )
    register_github_engine_tools(registry, engine)
    executor = ToolExecutor(settings, agent_registry, registry, audit)

    # Create feature branch as git_manager
    branch_res = await executor.execute(
        "git.create_branch",
        ToolExecuteRequest(agent_id="git_manager", arguments={"branch_name": "feat/phase5-test"}),
    )
    assert branch_res.output["data"]["created"] is True

    # Modify a file and test approval-gated git.commit_changes
    (repo_dir / "notes.txt").write_text("hello\n", encoding="utf-8")
    with pytest.raises(ToolApprovalRequiredError) as exc_info:
        await executor.execute(
            "git.commit_changes",
            ToolExecuteRequest(agent_id="git_manager", arguments={"message": "feat: add notes"}),
        )
    assert exc_info.value.approval_action == "git_commit"

    committed = await executor.execute(
        "git.commit_changes",
        ToolExecuteRequest(
            agent_id="git_manager",
            arguments={"message": "feat: add notes"},
            approved_actions=["git_commit"],
        ),
    )
    assert committed.output["data"]["committed"] is True

    # github.create_pull_request is denied while github_write_enabled=False
    with pytest.raises(ToolPermissionDeniedError, match="github_write_enabled is False"):
        await executor.execute(
            "github.create_pull_request",
            ToolExecuteRequest(
                agent_id="git_manager",
                arguments={"owner": "violetstar", "repo": "demo", "title": "PR", "head": "feat/phase5-test"},
            ),
        )
