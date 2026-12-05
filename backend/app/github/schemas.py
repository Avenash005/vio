"""Pydantic schemas for GitHub discovery, browsing, branches, commits, PRs, and issues."""

from __future__ import annotations

from typing import Any, Literal

from pydantic import BaseModel, Field


class GitHubAuthStatus(BaseModel):
    """Safe authentication status (never exposes GITHUB_TOKEN)."""

    token_configured: bool
    authenticated: bool
    username: str | None = None
    scopes: list[str] = Field(default_factory=list)
    github_write_enabled: bool
    error: str | None = None


class GitHubRepoSummary(BaseModel):
    """Repository summary returned by GitHub discovery."""

    full_name: str
    name: str
    owner: str
    description: str | None = None
    default_branch: str = "main"
    private: bool = False
    language: str | None = None
    stargazers_count: int = 0
    open_issues_count: int = 0
    html_url: str = ""


class GitHubRepoDiscoveryResponse(BaseModel):
    count: int = Field(ge=0)
    repositories: list[GitHubRepoSummary]


class GitHubContentItem(BaseModel):
    name: str
    path: str
    type: Literal["file", "dir", "symlink", "submodule"] | str
    size: int | None = None
    sha: str | None = None


class GitHubBrowseResponse(BaseModel):
    owner: str
    repo: str
    path: str
    ref: str | None = None
    kind: Literal["dir", "file"]
    entries: list[GitHubContentItem] = Field(default_factory=list)
    content: str | None = None


class GitHubRepoAnalysisResponse(BaseModel):
    repository: GitHubRepoSummary
    branches: list[str]
    recent_commits: list[dict[str, Any]]
    open_pull_requests: list[dict[str, Any]]
    open_issues: list[dict[str, Any]]
    root_entries: list[GitHubContentItem]


class GitBranchListResponse(BaseModel):
    current_branch: str | None
    branches: list[str]


class GitCreateBranchRequest(BaseModel):
    branch_name: str = Field(min_length=1, max_length=120)
    start_point: str = Field(default="HEAD", min_length=1)
    task_id: str | None = None
    working_dir: str | None = None
    agent_id: str = Field(default="git_manager", min_length=1)


class GitCreateBranchResponse(BaseModel):
    branch_name: str
    created: bool
    worktree_path: str | None = None


class GitDiffSummaryResponse(BaseModel):
    target_path: str
    branch: str | None = None
    staged_files: list[str] = Field(default_factory=list)
    unstaged_files: list[str] = Field(default_factory=list)
    untracked_files: list[str] = Field(default_factory=list)
    diff_stat: str = ""
    diff_text: str = ""


class CommitProposalRequest(BaseModel):
    task_id: str | None = None
    working_dir: str | None = None
    task_title: str | None = None
    commit_type: Literal["feat", "fix", "refactor", "docs", "test", "chore"] | None = None
    scope: str | None = None


class CommitProposalResponse(BaseModel):
    proposed_message: str
    changed_files: list[str]
    diff_stat: str


class GitCommitRequest(BaseModel):
    message: str = Field(min_length=3, max_length=500)
    files: list[str] | None = None
    task_id: str | None = None
    working_dir: str | None = None
    agent_id: str = Field(default="git_manager", min_length=1)
    approved: bool = False
    approved_by: str | None = None


class GitCommitResponse(BaseModel):
    committed: bool
    commit_sha: str
    branch: str | None = None
    message: str
    files_committed: list[str] = Field(default_factory=list)


class GitPushRequest(BaseModel):
    branch_name: str = Field(min_length=1)
    remote: str = Field(default="origin", min_length=1)
    initial_publication: bool = False
    task_id: str | None = None
    working_dir: str | None = None
    agent_id: str = Field(default="git_manager", min_length=1)
    approved: bool = False
    approved_by: str | None = None


class GitPushResponse(BaseModel):
    pushed: bool
    remote: str
    branch_name: str
    remote_url: str | None = None


class PullRequestCreateRequest(BaseModel):
    title: str = Field(min_length=3, max_length=256)
    body: str = ""
    head: str = Field(min_length=1)
    base: str = Field(default="main", min_length=1)
    draft: bool = True
    agent_id: str = Field(default="git_manager", min_length=1)
    task_id: str | None = None
    approved: bool = False
    approved_by: str | None = None


class PullRequestDetailResponse(BaseModel):
    number: int
    title: str
    state: str
    draft: bool = False
    head_branch: str
    base_branch: str
    html_url: str = ""
    mergeable: bool | None = None
    reviews: list[dict[str, Any]] = Field(default_factory=list)
    status_state: str | None = None
    changed_files: list[str] = Field(default_factory=list)


class PullRequestReviewRequest(BaseModel):
    event: Literal["APPROVE", "REQUEST_CHANGES", "COMMENT"] = "COMMENT"
    body: str = Field(min_length=1)
    agent_id: str = Field(default="code_reviewer", min_length=1)
    task_id: str | None = None
    approved: bool = False
    approved_by: str | None = None


class PullRequestMergeRequest(BaseModel):
    commit_title: str | None = None
    merge_method: Literal["merge", "squash", "rebase"] = "squash"
    agent_id: str = Field(default="git_manager", min_length=1)
    task_id: str | None = None
    approved: bool = False
    approved_by: str | None = None


class IssueCreateRequest(BaseModel):
    title: str = Field(min_length=3, max_length=256)
    body: str = ""
    labels: list[str] = Field(default_factory=list)
    agent_id: str = Field(default="chief_architect", min_length=1)
    task_id: str | None = None
    approved: bool = False
    approved_by: str | None = None


class GitHubRepoCreateRequest(BaseModel):
    name: str = Field(min_length=1, max_length=100)
    description: str = Field(default="", max_length=350)
    private: bool = False
    auto_init: bool = False
    org: str | None = None
    agent_id: str = Field(default="git_manager", min_length=1)
    task_id: str | None = None
    approved: bool = False
    approved_by: str | None = None


class GitHubRepoCreateResponse(BaseModel):
    created: bool = True
    full_name: str
    name: str
    owner: str
    private: bool = False
    default_branch: str = "main"
    html_url: str
    clone_url: str
    ssh_url: str = ""


class GitInitRequest(BaseModel):
    default_branch: str = Field(default="main", min_length=1, max_length=120)
    task_id: str | None = None
    working_dir: str | None = None
    agent_id: str = Field(default="git_manager", min_length=1)


class GitInitResponse(BaseModel):
    initialized: bool
    branch: str
    repo_dir: str


class GitRemoteRequest(BaseModel):
    remote: str = Field(default="origin", min_length=1, max_length=80)
    url: str = Field(min_length=1, max_length=500)
    task_id: str | None = None
    working_dir: str | None = None
    agent_id: str = Field(default="git_manager", min_length=1)


class GitRemoteResponse(BaseModel):
    configured: bool
    remote: str
    url: str
    action: Literal["added", "updated"]
