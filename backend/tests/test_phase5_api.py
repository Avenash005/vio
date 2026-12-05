"""API integration tests for Phase 5 /api/v1/github endpoints."""

from __future__ import annotations

from pathlib import Path

from fastapi.testclient import TestClient

from app.agents.registry import AgentRegistry
from app.core.config import CredentialResolver, EnvSettings, build_app_settings
from app.github.client import GitHubApiClient
from app.github.engine import GitHubEngineeringEngine
from app.github.git_ops import GitEngine
from app.github.tools import register_github_engine_tools
from app.main import create_app
from app.models.registry import ModelRegistry
from app.orchestrator.worktrees import WorktreeManager
from app.tools.audit import ToolAuditLogStore
from app.tools.bootstrap import build_default_tool_registry
from app.tools.executor import ToolExecutor
from tests.conftest import make_mock_ollama_client
from tests.test_github_engine import _init_temp_git_repo, _mock_github_transport


def test_phase5_github_api_endpoints(project_root: Path, tmp_path: Path) -> None:
    repo_dir = tmp_path / "repo"
    _init_temp_git_repo(repo_dir)
    token = "ghp_api_test_token_1234567890"
    env = EnvSettings(
        _env_file=None,
        violet_log_dir=tmp_path / "logs",
        violet_workspace_dir=tmp_path / "workspace",
        github_token=token,
    )
    settings = build_app_settings(project_root=project_root, env_settings=env)
    settings.project_root = repo_dir

    agent_registry = AgentRegistry.from_yaml(settings.agents_config_path)
    model_registry = ModelRegistry.from_yaml(settings.models_config_path)
    resolver = CredentialResolver(env)
    audit_store = ToolAuditLogStore()
    tool_registry = build_default_tool_registry(settings, resolver)
    tool_executor = ToolExecutor(settings, agent_registry, tool_registry, audit_store)
    wt_mgr = WorktreeManager(repo_dir, settings.workspace_dir)
    gh_engine = GitHubEngineeringEngine(
        settings=settings,
        api_client=GitHubApiClient(resolver, transport=_mock_github_transport(token)),
        git_engine=GitEngine(),
        worktree_manager=wt_mgr,
        audit_store=audit_store,
    )
    register_github_engine_tools(tool_registry, gh_engine)

    app = create_app(
        settings=settings,
        agent_registry=agent_registry,
        model_registry=model_registry,
        ollama_client=make_mock_ollama_client(connected=False),
        credential_resolver=resolver,
        tool_registry=tool_registry,
        tool_audit_store=audit_store,
        tool_executor=tool_executor,
        github_engine=gh_engine,
    )

    with TestClient(app) as client:
        auth = client.get("/api/v1/github/auth/status")
        assert auth.status_code == 200
        assert auth.json()["authenticated"] is True
        assert auth.json()["github_write_enabled"] is False
        assert token not in auth.text

        repos = client.get("/api/v1/github/repos")
        assert repos.status_code == 200
        assert repos.json()["count"] == 1

        analysis = client.get("/api/v1/github/repos/violetstar/demo/analyze")
        assert analysis.status_code == 200
        assert analysis.json()["repository"]["name"] == "demo"

        pr = client.get("/api/v1/github/repos/violetstar/demo/pulls/5")
        assert pr.status_code == 200
        assert pr.json()["status_state"] == "success"

        issues = client.get("/api/v1/github/repos/violetstar/demo/issues")
        assert issues.status_code == 200
        assert issues.json()["count"] == 1

        # Create branch, edit file, propose commit, require approval (409), then commit (200)
        branch = client.post("/api/v1/github/git/branches", json={"branch_name": "feat/api-test"})
        assert branch.status_code == 201
        (repo_dir / "feature.py").write_text("print('ok')\n", encoding="utf-8")

        propose = client.post("/api/v1/github/git/commit/propose", json={"task_title": "Add feature"})
        assert propose.status_code == 200
        msg = propose.json()["proposed_message"]

        unapproved = client.post(
            "/api/v1/github/git/commit", json={"message": msg, "approved": False}
        )
        assert unapproved.status_code == 409

        committed = client.post(
            "/api/v1/github/git/commit",
            json={"message": msg, "approved": True, "approved_by": "lead"},
        )
        assert committed.status_code == 200
        assert committed.json()["committed"] is True

        # Protected branch & disabled github_write_enabled -> 403
        push_main = client.post(
            "/api/v1/github/git/push",
            json={"branch_name": "main", "approved": True, "approved_by": "lead"},
        )
        assert push_main.status_code == 403

        create_pr = client.post(
            "/api/v1/github/repos/violetstar/demo/pulls",
            json={"title": "Add API feature", "head": "feat/api-test", "approved": True, "approved_by": "lead"},
        )
        assert create_pr.status_code == 403
