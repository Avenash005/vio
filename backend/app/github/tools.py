"""Phase 5 Git and GitHub Engineering Engine tools registered into ToolRegistry."""

from __future__ import annotations

from typing import Any, Literal

from pydantic import BaseModel, Field

from app.github.engine import GitHubEngineeringEngine
from app.github.errors import (
    GitApprovalRequiredError,
    GitHubEngineError,
    GitHubWriteDisabledError,
    ProtectedBranchError,
)
from app.github.schemas import (
    CommitProposalRequest,
    GitCommitRequest,
    GitCreateBranchRequest,
    GitHubRepoCreateRequest,
    GitInitRequest,
    GitPushRequest,
    GitRemoteRequest,
    IssueCreateRequest,
    PullRequestCreateRequest,
    PullRequestMergeRequest,
    PullRequestReviewRequest,
)
from app.tools.base import BaseTool
from app.tools.errors import (
    ToolApprovalRequiredError,
    ToolExecutionError,
    ToolPermissionDeniedError,
)
from app.tools.registry import ToolRegistry
from app.tools.schemas import ToolExecutionContext

_GITHUB_READ_AGENTS = (
    "chief_architect",
    "git_manager",
    "security_reviewer",
    "code_reviewer",
    "qa_engineer",
)


class _EmptyInput(BaseModel):
    pass


class _DictOutput(BaseModel):
    data: dict[str, Any]


class GitHubAuthStatusTool(BaseTool):
    id = "github.auth_status"
    name = "GitHub Auth Status"
    category = "github"
    description = "Check GitHub token configuration and authenticated user identity."
    input_model = _EmptyInput
    output_model = _DictOutput
    required_permissions = ("repo:read",)
    allowed_agent_ids = _GITHUB_READ_AGENTS

    def __init__(self, engine: GitHubEngineeringEngine) -> None:
        self._engine = engine

    async def run(self, validated_input: BaseModel, context: ToolExecutionContext) -> _DictOutput:
        res = await self._engine.get_auth_status(agent_id=context.agent_id)
        return _DictOutput(data=res.model_dump())


class _DiscoverReposInput(BaseModel):
    org: str | None = None
    per_page: int = Field(default=20, ge=1, le=100)


class GitHubDiscoverReposTool(BaseTool):
    id = "github.discover_repos"
    name = "GitHub Discover Repositories"
    category = "github"
    description = "Discover repositories accessible to the authenticated GitHub account or org."
    input_model = _DiscoverReposInput
    output_model = _DictOutput
    required_permissions = ("repo:read",)
    allowed_agent_ids = _GITHUB_READ_AGENTS

    def __init__(self, engine: GitHubEngineeringEngine) -> None:
        self._engine = engine

    async def run(self, validated_input: BaseModel, context: ToolExecutionContext) -> _DictOutput:
        assert isinstance(validated_input, _DiscoverReposInput)
        try:
            res = await self._engine.discover_repositories(
                org=validated_input.org,
                per_page=validated_input.per_page,
                agent_id=context.agent_id,
            )
            return _DictOutput(data=res.model_dump())
        except GitHubEngineError as exc:
            raise ToolExecutionError(str(exc)) from exc


class _RepoRefInput(BaseModel):
    owner: str = Field(min_length=1)
    repo: str = Field(min_length=1)


class GitHubAnalyzeRepoTool(BaseTool):
    id = "github.analyze_repo"
    name = "GitHub Analyze Repository"
    category = "github"
    description = "Analyze repository metadata, branches, recent commits, PRs, issues, and root tree."
    input_model = _RepoRefInput
    output_model = _DictOutput
    required_permissions = ("repo:read",)
    allowed_agent_ids = _GITHUB_READ_AGENTS

    def __init__(self, engine: GitHubEngineeringEngine) -> None:
        self._engine = engine

    async def run(self, validated_input: BaseModel, context: ToolExecutionContext) -> _DictOutput:
        assert isinstance(validated_input, _RepoRefInput)
        try:
            res = await self._engine.analyze_repository(
                validated_input.owner, validated_input.repo, agent_id=context.agent_id
            )
            return _DictOutput(data=res.model_dump())
        except GitHubEngineError as exc:
            raise ToolExecutionError(str(exc)) from exc


class _ListIssuesInput(BaseModel):
    owner: str = Field(min_length=1)
    repo: str = Field(min_length=1)
    state: str = Field(default="open", pattern="^(open|closed|all)$")


class GitHubListIssuesTool(BaseTool):
    id = "github.list_issues"
    name = "GitHub List Issues (Read-Only)"
    category = "github"
    description = "List issues for a GitHub repository."
    input_model = _ListIssuesInput
    output_model = _DictOutput
    required_permissions = ("repo:read",)
    allowed_agent_ids = _GITHUB_READ_AGENTS

    def __init__(self, engine: GitHubEngineeringEngine) -> None:
        self._engine = engine

    async def run(self, validated_input: BaseModel, context: ToolExecutionContext) -> _DictOutput:
        assert isinstance(validated_input, _ListIssuesInput)
        try:
            issues = await self._engine.list_issues(
                validated_input.owner, validated_input.repo, state=validated_input.state
            )
            return _DictOutput(data={"issues": issues})
        except GitHubEngineError as exc:
            raise ToolExecutionError(str(exc)) from exc


class _PullDetailInput(BaseModel):
    owner: str = Field(min_length=1)
    repo: str = Field(min_length=1)
    pull_number: int = Field(ge=1)


class GitHubGetPullDetailTool(BaseTool):
    id = "github.get_pr_detail"
    name = "GitHub Get Pull Request Detail"
    category = "github"
    description = "Inspect pull request status, reviews, CI check state, and changed files."
    input_model = _PullDetailInput
    output_model = _DictOutput
    required_permissions = ("repo:read",)
    allowed_agent_ids = _GITHUB_READ_AGENTS

    def __init__(self, engine: GitHubEngineeringEngine) -> None:
        self._engine = engine

    async def run(self, validated_input: BaseModel, context: ToolExecutionContext) -> _DictOutput:
        assert isinstance(validated_input, _PullDetailInput)
        try:
            res = await self._engine.get_pull_request_detail(
                validated_input.owner, validated_input.repo, validated_input.pull_number
            )
            return _DictOutput(data=res.model_dump())
        except GitHubEngineError as exc:
            raise ToolExecutionError(str(exc)) from exc


class _CreateBranchInput(BaseModel):
    branch_name: str = Field(min_length=1)
    start_point: str = "HEAD"


class GitCreateBranchTool(BaseTool):
    id = "git.create_branch"
    name = "Git Create Feature Branch"
    category = "git"
    description = "Create and checkout a non-protected feature branch in the repository or worktree."
    input_model = _CreateBranchInput
    output_model = _DictOutput
    required_permissions = ("git:branch",)
    allowed_agent_ids = ("git_manager",)

    def __init__(self, engine: GitHubEngineeringEngine) -> None:
        self._engine = engine

    async def run(self, validated_input: BaseModel, context: ToolExecutionContext) -> _DictOutput:
        assert isinstance(validated_input, _CreateBranchInput)
        try:
            res = await self._engine.create_branch(
                GitCreateBranchRequest(
                    branch_name=validated_input.branch_name,
                    start_point=validated_input.start_point,
                    task_id=context.task_id,
                    working_dir=context.workspace_root,
                    agent_id=context.agent_id,
                )
            )
            return _DictOutput(data=res.model_dump())
        except ProtectedBranchError as exc:
            raise ToolPermissionDeniedError(str(exc)) from exc
        except GitHubEngineError as exc:
            raise ToolExecutionError(str(exc)) from exc


class _ProposeCommitInput(BaseModel):
    task_title: str | None = None
    commit_type: str | None = None
    scope: str | None = None


class GitProposeCommitTool(BaseTool):
    id = "git.propose_commit"
    name = "Git Propose Commit Message"
    category = "git"
    description = "Inspect local/worktree changes and generate a Conventional Commit proposal."
    input_model = _ProposeCommitInput
    output_model = _DictOutput
    required_permissions = ("repo:read",)
    allowed_agent_ids = ("git_manager", "chief_architect", "code_reviewer")

    def __init__(self, engine: GitHubEngineeringEngine) -> None:
        self._engine = engine

    async def run(self, validated_input: BaseModel, context: ToolExecutionContext) -> _DictOutput:
        assert isinstance(validated_input, _ProposeCommitInput)
        try:
            res = await self._engine.propose_commit(
                CommitProposalRequest(
                    task_id=context.task_id,
                    working_dir=context.workspace_root,
                    task_title=validated_input.task_title,
                    commit_type=validated_input.commit_type,  # type: ignore[arg-type]
                    scope=validated_input.scope,
                )
            )
            return _DictOutput(data=res.model_dump())
        except GitHubEngineError as exc:
            raise ToolExecutionError(str(exc)) from exc


class _CommitChangesInput(BaseModel):
    message: str = Field(min_length=3)
    files: list[str] | None = None


class GitCommitChangesTool(BaseTool):
    id = "git.commit_changes"
    name = "Git Commit Changes (Approval-Gated)"
    category = "git"
    description = "Stage and commit changes locally after explicit user approval."
    input_model = _CommitChangesInput
    output_model = _DictOutput
    required_permissions = ("git:commit_local",)
    allowed_agent_ids = ("git_manager",)
    requires_approval = True
    approval_action = "git_commit"

    def __init__(self, engine: GitHubEngineeringEngine) -> None:
        self._engine = engine

    async def run(self, validated_input: BaseModel, context: ToolExecutionContext) -> _DictOutput:
        assert isinstance(validated_input, _CommitChangesInput)
        try:
            res = await self._engine.commit_changes(
                GitCommitRequest(
                    message=validated_input.message,
                    files=validated_input.files,
                    task_id=context.task_id,
                    working_dir=context.workspace_root,
                    agent_id=context.agent_id,
                    approved=True,
                    approved_by=f"task:{context.task_id or 'executor'}",
                )
            )
            return _DictOutput(data=res.model_dump())
        except GitApprovalRequiredError as exc:
            raise ToolApprovalRequiredError(str(exc), approval_action=exc.action) from exc
        except GitHubEngineError as exc:
            raise ToolExecutionError(str(exc)) from exc


class _CreatePullRequestInput(BaseModel):
    owner: str = Field(min_length=1)
    repo: str = Field(min_length=1)
    title: str = Field(min_length=3)
    body: str = ""
    head: str = Field(min_length=1)
    base: str = "main"
    draft: bool = True


class GitHubCreatePullRequestTool(BaseTool):
    id = "github.create_pull_request"
    name = "GitHub Create Pull Request (Approval-Gated)"
    category = "github"
    description = "Create a GitHub pull request (requires github_write_enabled and explicit approval)."
    input_model = _CreatePullRequestInput
    output_model = _DictOutput
    required_permissions = ("git:branch",)
    allowed_agent_ids = ("git_manager",)
    requires_approval = True
    approval_action = "github_create_pr"

    def __init__(self, engine: GitHubEngineeringEngine) -> None:
        self._engine = engine

    async def run(self, validated_input: BaseModel, context: ToolExecutionContext) -> _DictOutput:
        assert isinstance(validated_input, _CreatePullRequestInput)
        try:
            res = await self._engine.create_pull_request(
                validated_input.owner,
                validated_input.repo,
                PullRequestCreateRequest(
                    title=validated_input.title,
                    body=validated_input.body,
                    head=validated_input.head,
                    base=validated_input.base,
                    draft=validated_input.draft,
                    agent_id=context.agent_id,
                    task_id=context.task_id,
                    approved=True,
                    approved_by=f"task:{context.task_id or 'executor'}",
                ),
            )
            return _DictOutput(data=res.model_dump())
        except (GitHubWriteDisabledError, ProtectedBranchError) as exc:
            raise ToolPermissionDeniedError(str(exc)) from exc
        except GitApprovalRequiredError as exc:
            raise ToolApprovalRequiredError(str(exc), approval_action=exc.action) from exc
        except GitHubEngineError as exc:
            raise ToolExecutionError(str(exc)) from exc


class _CreateRepositoryInput(BaseModel):
    name: str = Field(min_length=1, max_length=100)
    description: str = ""
    private: bool = False
    auto_init: bool = False
    org: str | None = None


class GitHubCreateRepositoryTool(BaseTool):
    id = "github.create_repository"
    name = "GitHub Create Repository (Approval-Gated)"
    category = "github"
    description = "Create a new GitHub repository under the authenticated user or organization."
    input_model = _CreateRepositoryInput
    output_model = _DictOutput
    required_permissions = ("git:branch",)
    allowed_agent_ids = ("git_manager",)
    requires_approval = True
    approval_action = "github_create_repo"

    def __init__(self, engine: GitHubEngineeringEngine) -> None:
        self._engine = engine

    async def run(self, validated_input: BaseModel, context: ToolExecutionContext) -> _DictOutput:
        assert isinstance(validated_input, _CreateRepositoryInput)
        try:
            res = await self._engine.create_repository(
                GitHubRepoCreateRequest(
                    name=validated_input.name,
                    description=validated_input.description,
                    private=validated_input.private,
                    auto_init=validated_input.auto_init,
                    org=validated_input.org,
                    agent_id=context.agent_id,
                    task_id=context.task_id,
                    approved=True,
                    approved_by=f"task:{context.task_id or 'executor'}",
                )
            )
            return _DictOutput(data=res.model_dump())
        except GitHubWriteDisabledError as exc:
            raise ToolPermissionDeniedError(str(exc)) from exc
        except GitApprovalRequiredError as exc:
            raise ToolApprovalRequiredError(str(exc), approval_action=exc.action) from exc
        except GitHubEngineError as exc:
            raise ToolExecutionError(str(exc)) from exc


class _InitRepoInput(BaseModel):
    default_branch: str = Field(default="main", min_length=1, max_length=120)


class GitInitRepositoryTool(BaseTool):
    id = "git.init_repository"
    name = "Git Initialize Local Repository"
    category = "git"
    description = "Initialize a local Git repository in the active project workspace if needed."
    input_model = _InitRepoInput
    output_model = _DictOutput
    required_permissions = ("git:branch",)
    allowed_agent_ids = ("git_manager",)

    def __init__(self, engine: GitHubEngineeringEngine) -> None:
        self._engine = engine

    async def run(self, validated_input: BaseModel, context: ToolExecutionContext) -> _DictOutput:
        assert isinstance(validated_input, _InitRepoInput)
        try:
            res = await self._engine.init_repository(
                GitInitRequest(
                    default_branch=validated_input.default_branch,
                    task_id=context.task_id,
                    working_dir=context.workspace_root,
                    agent_id=context.agent_id,
                )
            )
            return _DictOutput(data=res.model_dump())
        except GitHubEngineError as exc:
            raise ToolExecutionError(str(exc)) from exc


class _ConfigureRemoteInput(BaseModel):
    remote: str = Field(default="origin", min_length=1, max_length=80)
    url: str = Field(min_length=1, max_length=500)


class GitConfigureRemoteTool(BaseTool):
    id = "git.configure_remote"
    name = "Git Configure Remote"
    category = "git"
    description = "Add or update a validated Git remote URL in the active project workspace."
    input_model = _ConfigureRemoteInput
    output_model = _DictOutput
    required_permissions = ("git:branch",)
    allowed_agent_ids = ("git_manager",)

    def __init__(self, engine: GitHubEngineeringEngine) -> None:
        self._engine = engine

    async def run(self, validated_input: BaseModel, context: ToolExecutionContext) -> _DictOutput:
        assert isinstance(validated_input, _ConfigureRemoteInput)
        try:
            res = await self._engine.configure_remote(
                GitRemoteRequest(
                    remote=validated_input.remote,
                    url=validated_input.url,
                    task_id=context.task_id,
                    working_dir=context.workspace_root,
                    agent_id=context.agent_id,
                )
            )
            return _DictOutput(data=res.model_dump())
        except GitHubEngineError as exc:
            raise ToolExecutionError(str(exc)) from exc


class _PushBranchInput(BaseModel):
    branch_name: str = Field(min_length=1)
    remote: str = Field(default="origin", min_length=1)
    initial_publication: bool = False


class GitPushBranchTool(BaseTool):
    id = "git.push_branch"
    name = "Git Push Branch (Approval-Gated)"
    category = "git"
    description = "Push committed changes to a remote repository (requires github_write_enabled and explicit approval)."
    input_model = _PushBranchInput
    output_model = _DictOutput
    required_permissions = ("git:commit_local",)
    allowed_agent_ids = ("git_manager",)
    requires_approval = True
    approval_action = "github_push"

    def __init__(self, engine: GitHubEngineeringEngine) -> None:
        self._engine = engine

    async def run(self, validated_input: BaseModel, context: ToolExecutionContext) -> _DictOutput:
        assert isinstance(validated_input, _PushBranchInput)
        try:
            res = await self._engine.push_branch(
                GitPushRequest(
                    branch_name=validated_input.branch_name,
                    remote=validated_input.remote,
                    initial_publication=validated_input.initial_publication,
                    task_id=context.task_id,
                    working_dir=context.workspace_root,
                    agent_id=context.agent_id,
                    approved=True,
                    approved_by=f"task:{context.task_id or 'executor'}",
                )
            )
            return _DictOutput(data=res.model_dump())
        except (GitHubWriteDisabledError, ProtectedBranchError) as exc:
            raise ToolPermissionDeniedError(str(exc)) from exc
        except GitApprovalRequiredError as exc:
            raise ToolApprovalRequiredError(str(exc), approval_action=exc.action) from exc
        except GitHubEngineError as exc:
            raise ToolExecutionError(str(exc)) from exc


class _SubmitPRReviewInput(BaseModel):
    owner: str = Field(min_length=1)
    repo: str = Field(min_length=1)
    pull_number: int = Field(ge=1)
    event: Literal["COMMENT", "APPROVE", "REQUEST_CHANGES"] = "COMMENT"
    body: str = ""


class GitHubSubmitPRReviewTool(BaseTool):
    id = "github.submit_pr_review"
    name = "Submit GitHub PR Review (Approval-Gated)"
    category = "github"
    description = "Submit a pull request review on GitHub (requires github_write_enabled and explicit approval)."
    input_model = _SubmitPRReviewInput
    output_model = _DictOutput
    required_permissions = ("repo:read",)
    allowed_agent_ids = ("git_manager", "code_reviewer", "security_reviewer")
    requires_approval = True
    approval_action = "github_submit_review"

    def __init__(self, engine: GitHubEngineeringEngine) -> None:
        self._engine = engine

    async def run(self, validated_input: BaseModel, context: ToolExecutionContext) -> _DictOutput:
        assert isinstance(validated_input, _SubmitPRReviewInput)
        try:
            res = await self._engine.submit_pull_request_review(
                validated_input.owner,
                validated_input.repo,
                validated_input.pull_number,
                PullRequestReviewRequest(
                    event=validated_input.event,
                    body=validated_input.body,
                    task_id=context.task_id,
                    agent_id=context.agent_id,
                    approved=True,
                    approved_by=f"task:{context.task_id or 'executor'}",
                ),
            )
            return _DictOutput(data=res)
        except (GitHubWriteDisabledError, ProtectedBranchError) as exc:
            raise ToolPermissionDeniedError(str(exc)) from exc
        except GitApprovalRequiredError as exc:
            raise ToolApprovalRequiredError(str(exc), approval_action=exc.action) from exc
        except GitHubEngineError as exc:
            raise ToolExecutionError(str(exc)) from exc


class _MergePRInput(BaseModel):
    owner: str = Field(min_length=1)
    repo: str = Field(min_length=1)
    pull_number: int = Field(ge=1)
    merge_method: Literal["merge", "squash", "rebase"] = "squash"
    commit_title: str | None = None


class GitHubMergePullRequestTool(BaseTool):
    id = "github.merge_pull_request"
    name = "Merge GitHub Pull Request (Approval-Gated)"
    category = "github"
    description = "Merge a pull request on GitHub (requires github_write_enabled and explicit approval)."
    input_model = _MergePRInput
    output_model = _DictOutput
    required_permissions = ("git:commit_local",)
    allowed_agent_ids = ("git_manager",)
    requires_approval = True
    approval_action = "merge_pull_request"

    def __init__(self, engine: GitHubEngineeringEngine) -> None:
        self._engine = engine

    async def run(self, validated_input: BaseModel, context: ToolExecutionContext) -> _DictOutput:
        assert isinstance(validated_input, _MergePRInput)
        try:
            res = await self._engine.merge_pull_request(
                validated_input.owner,
                validated_input.repo,
                validated_input.pull_number,
                PullRequestMergeRequest(
                    merge_method=validated_input.merge_method,
                    commit_title=validated_input.commit_title,
                    task_id=context.task_id,
                    agent_id=context.agent_id,
                    approved=True,
                    approved_by=f"task:{context.task_id or 'executor'}",
                ),
            )
            return _DictOutput(data=res)
        except (GitHubWriteDisabledError, ProtectedBranchError) as exc:
            raise ToolPermissionDeniedError(str(exc)) from exc
        except GitApprovalRequiredError as exc:
            raise ToolApprovalRequiredError(str(exc), approval_action=exc.action) from exc
        except GitHubEngineError as exc:
            raise ToolExecutionError(str(exc)) from exc


class _CreateIssueInput(BaseModel):
    owner: str = Field(min_length=1)
    repo: str = Field(min_length=1)
    title: str = Field(min_length=1, max_length=200)
    body: str = ""
    labels: list[str] = Field(default_factory=list)


class GitHubCreateIssueTool(BaseTool):
    id = "github.create_issue"
    name = "Create GitHub Issue (Approval-Gated)"
    category = "github"
    description = "Create a GitHub issue (requires github_write_enabled and explicit approval)."
    input_model = _CreateIssueInput
    output_model = _DictOutput
    required_permissions = ("repo:read",)
    allowed_agent_ids = ("chief_architect", "git_manager", "qa_engineer")
    requires_approval = True
    approval_action = "github_create_issue"

    def __init__(self, engine: GitHubEngineeringEngine) -> None:
        self._engine = engine

    async def run(self, validated_input: BaseModel, context: ToolExecutionContext) -> _DictOutput:
        assert isinstance(validated_input, _CreateIssueInput)
        try:
            res = await self._engine.create_issue(
                validated_input.owner,
                validated_input.repo,
                IssueCreateRequest(
                    title=validated_input.title,
                    body=validated_input.body,
                    labels=validated_input.labels,
                    task_id=context.task_id,
                    agent_id=context.agent_id,
                    approved=True,
                    approved_by=f"task:{context.task_id or 'executor'}",
                ),
            )
            return _DictOutput(data=res)
        except (GitHubWriteDisabledError, ProtectedBranchError) as exc:
            raise ToolPermissionDeniedError(str(exc)) from exc
        except GitApprovalRequiredError as exc:
            raise ToolApprovalRequiredError(str(exc), approval_action=exc.action) from exc
        except GitHubEngineError as exc:
            raise ToolExecutionError(str(exc)) from exc


def register_github_engine_tools(
    registry: ToolRegistry, engine: GitHubEngineeringEngine
) -> None:
    """Register all Phase 5/6.1 Git/GitHub engineering tools into ToolRegistry."""
    for tool in (
        GitHubAuthStatusTool(engine),
        GitHubDiscoverReposTool(engine),
        GitHubAnalyzeRepoTool(engine),
        GitHubListIssuesTool(engine),
        GitHubGetPullDetailTool(engine),
        GitHubCreateRepositoryTool(engine),
        GitInitRepositoryTool(engine),
        GitConfigureRemoteTool(engine),
        GitCreateBranchTool(engine),
        GitProposeCommitTool(engine),
        GitCommitChangesTool(engine),
        GitPushBranchTool(engine),
        GitHubCreatePullRequestTool(engine),
        GitHubSubmitPRReviewTool(engine),
        GitHubMergePullRequestTool(engine),
        GitHubCreateIssueTool(engine),
    ):
        registry.register(tool, replace=True)
