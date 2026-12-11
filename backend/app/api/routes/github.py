"""GitHub Engineering Engine REST endpoints under /api/v1/github."""

from __future__ import annotations

from typing import Any

from fastapi import APIRouter, Depends, HTTPException, Query, status

from app.api.dependencies import get_command_store, get_github_engine
from app.storage.store import CommandSpaceStore
from app.github.engine import GitHubEngineeringEngine
from app.github.errors import (
    GitApprovalRequiredError,
    GitHubApiError,
    GitHubAuthError,
    GitHubEngineError,
    GitHubWriteDisabledError,
    ProtectedBranchError,
)
from app.github.schemas import (
    CommitProposalRequest,
    CommitProposalResponse,
    GitBranchListResponse,
    GitCommitRequest,
    GitCommitResponse,
    GitCreateBranchRequest,
    GitCreateBranchResponse,
    GitDiffSummaryResponse,
    GitHubAuthStatus,
    GitHubBrowseResponse,
    GitHubRepoAnalysisResponse,
    GitHubRepoCreateRequest,
    GitHubRepoCreateResponse,
    GitHubRepoDiscoveryResponse,
    GitInitRequest,
    GitInitResponse,
    GitPushRequest,
    GitPushResponse,
    GitRemoteRequest,
    GitRemoteResponse,
    IssueCreateRequest,
    PullRequestCreateRequest,
    PullRequestDetailResponse,
    PullRequestMergeRequest,
    PullRequestReviewRequest,
)

router = APIRouter(prefix="/github", tags=["github"])


def _map_github_error(exc: Exception) -> HTTPException:
    from app.tools.audit import _redact_string

    safe_detail = _redact_string(str(exc))
    if isinstance(exc, (GitHubWriteDisabledError, ProtectedBranchError)):
        return HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail=safe_detail)
    if isinstance(exc, GitApprovalRequiredError):
        return HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail={"message": safe_detail, "action": exc.action},
        )
    if isinstance(exc, GitHubAuthError):
        return HTTPException(status_code=status.HTTP_502_BAD_GATEWAY, detail=safe_detail)
    if isinstance(exc, (GitHubApiError, GitHubEngineError)):
        return HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=safe_detail)
    return HTTPException(
        status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
        detail="Internal GitHub engine error",
    )


@router.get("/auth/status", response_model=GitHubAuthStatus, summary="Check GitHub auth status")
async def github_auth_status(
    engine: GitHubEngineeringEngine = Depends(get_github_engine),
) -> GitHubAuthStatus:
    return await engine.get_auth_status()


@router.post(
    "/repos",
    response_model=GitHubRepoCreateResponse,
    status_code=status.HTTP_201_CREATED,
    summary="Create a new GitHub repository (approval + github_write_enabled required)",
)
async def create_repository(
    request: GitHubRepoCreateRequest,
    engine: GitHubEngineeringEngine = Depends(get_github_engine),
) -> GitHubRepoCreateResponse:
    try:
        return await engine.create_repository(request)
    except Exception as exc:
        raise _map_github_error(exc) from exc


@router.get(
    "/repos",
    response_model=GitHubRepoDiscoveryResponse,
    summary="Discover GitHub repositories",
)
async def discover_repositories(
    org: str | None = Query(default=None),
    per_page: int = Query(default=30, ge=1, le=100),
    engine: GitHubEngineeringEngine = Depends(get_github_engine),
) -> GitHubRepoDiscoveryResponse:
    try:
        return await engine.discover_repositories(org=org, per_page=per_page)
    except Exception as exc:
        raise _map_github_error(exc) from exc


@router.get(
    "/repos/{owner}/{repo}/analyze",
    response_model=GitHubRepoAnalysisResponse,
    summary="Analyze GitHub repository structure, branches, commits, PRs, and issues",
)
async def analyze_repository(
    owner: str,
    repo: str,
    engine: GitHubEngineeringEngine = Depends(get_github_engine),
) -> GitHubRepoAnalysisResponse:
    try:
        return await engine.analyze_repository(owner, repo)
    except Exception as exc:
        raise _map_github_error(exc) from exc


@router.get(
    "/repos/{owner}/{repo}/contents",
    response_model=GitHubBrowseResponse,
    summary="Browse GitHub repository directory or file contents",
)
async def browse_repository_contents(
    owner: str,
    repo: str,
    path: str = Query(default=""),
    ref: str | None = Query(default=None),
    engine: GitHubEngineeringEngine = Depends(get_github_engine),
) -> GitHubBrowseResponse:
    try:
        return await engine.browse_contents(owner, repo, path=path, ref=ref)
    except Exception as exc:
        raise _map_github_error(exc) from exc


@router.post(
    "/git/init",
    response_model=GitInitResponse,
    status_code=status.HTTP_201_CREATED,
    summary="Initialize a local Git repository in workspace or worktree",
)
async def init_local_repository(
    request: GitInitRequest,
    engine: GitHubEngineeringEngine = Depends(get_github_engine),
) -> GitInitResponse:
    try:
        return await engine.init_repository(request)
    except Exception as exc:
        raise _map_github_error(exc) from exc


@router.post(
    "/git/remote",
    response_model=GitRemoteResponse,
    summary="Configure a Git remote URL safely",
)
async def configure_local_remote(
    request: GitRemoteRequest,
    engine: GitHubEngineeringEngine = Depends(get_github_engine),
) -> GitRemoteResponse:
    try:
        return await engine.configure_remote(request)
    except Exception as exc:
        raise _map_github_error(exc) from exc


@router.get(
    "/git/branches",
    response_model=GitBranchListResponse,
    summary="List local or worktree Git branches",
)
async def list_local_branches(
    task_id: str | None = Query(default=None),
    engine: GitHubEngineeringEngine = Depends(get_github_engine),
) -> GitBranchListResponse:
    try:
        return await engine.list_local_branches(task_id=task_id)
    except Exception as exc:
        raise _map_github_error(exc) from exc


@router.post(
    "/git/branches",
    response_model=GitCreateBranchResponse,
    status_code=status.HTTP_201_CREATED,
    summary="Create a feature branch in the repository or isolated worktree",
)
async def create_local_branch(
    request: GitCreateBranchRequest,
    engine: GitHubEngineeringEngine = Depends(get_github_engine),
) -> GitCreateBranchResponse:
    try:
        return await engine.create_branch(request)
    except Exception as exc:
        raise _map_github_error(exc) from exc


@router.get(
    "/git/diff",
    response_model=GitDiffSummaryResponse,
    summary="Inspect local or worktree Git changes and diffs",
)
async def inspect_local_diff(
    task_id: str | None = Query(default=None),
    engine: GitHubEngineeringEngine = Depends(get_github_engine),
) -> GitDiffSummaryResponse:
    try:
        return await engine.inspect_diff(task_id=task_id)
    except Exception as exc:
        raise _map_github_error(exc) from exc


@router.post(
    "/git/commit/propose",
    response_model=CommitProposalResponse,
    summary="Generate a meaningful Conventional Commit message from diffs",
)
async def propose_commit_message(
    request: CommitProposalRequest,
    engine: GitHubEngineeringEngine = Depends(get_github_engine),
) -> CommitProposalResponse:
    try:
        return await engine.propose_commit(request)
    except Exception as exc:
        raise _map_github_error(exc) from exc


@router.post(
    "/git/commit",
    response_model=GitCommitResponse,
    summary="Commit local/worktree changes (requires explicit approval)",
)
async def commit_changes(
    request: GitCommitRequest,
    engine: GitHubEngineeringEngine = Depends(get_github_engine),
) -> GitCommitResponse:
    try:
        return await engine.commit_changes(request)
    except Exception as exc:
        raise _map_github_error(exc) from exc


@router.post(
    "/git/push",
    response_model=GitPushResponse,
    summary="Push a feature branch (blocked on main/master and when github_write_enabled=false)",
)
async def push_branch(
    request: GitPushRequest,
    engine: GitHubEngineeringEngine = Depends(get_github_engine),
) -> GitPushResponse:
    try:
        return await engine.push_branch(request)
    except Exception as exc:
        raise _map_github_error(exc) from exc


@router.get(
    "/repos/{owner}/{repo}/pulls",
    summary="List pull requests for a repository",
)
async def list_pull_requests(
    owner: str,
    repo: str,
    state: str = Query(default="open", pattern="^(open|closed|all)$"),
    engine: GitHubEngineeringEngine = Depends(get_github_engine),
) -> dict[str, Any]:
    try:
        prs = await engine.list_pull_requests(owner, repo, state=state)
        return {"count": len(prs), "pull_requests": prs}
    except Exception as exc:
        raise _map_github_error(exc) from exc


@router.get(
    "/repos/{owner}/{repo}/pulls/{pull_number}",
    response_model=PullRequestDetailResponse,
    summary="Get pull request status, reviews, checks, and changed files",
)
async def get_pull_request_detail(
    owner: str,
    repo: str,
    pull_number: int,
    engine: GitHubEngineeringEngine = Depends(get_github_engine),
) -> PullRequestDetailResponse:
    try:
        return await engine.get_pull_request_detail(owner, repo, pull_number)
    except Exception as exc:
        raise _map_github_error(exc) from exc


@router.post(
    "/repos/{owner}/{repo}/pulls",
    response_model=PullRequestDetailResponse,
    status_code=status.HTTP_201_CREATED,
    summary="Create a GitHub pull request (approval + github_write_enabled required)",
)
async def create_pull_request(
    owner: str,
    repo: str,
    request: PullRequestCreateRequest,
    engine: GitHubEngineeringEngine = Depends(get_github_engine),
) -> PullRequestDetailResponse:
    try:
        return await engine.create_pull_request(owner, repo, request)
    except Exception as exc:
        raise _map_github_error(exc) from exc


@router.post(
    "/repos/{owner}/{repo}/pulls/{pull_number}/reviews",
    summary="Submit a pull request review (approval + github_write_enabled required)",
)
async def submit_pull_request_review(
    owner: str,
    repo: str,
    pull_number: int,
    request: PullRequestReviewRequest,
    engine: GitHubEngineeringEngine = Depends(get_github_engine),
) -> dict[str, Any]:
    try:
        return await engine.submit_pull_request_review(owner, repo, pull_number, request)
    except Exception as exc:
        raise _map_github_error(exc) from exc


@router.post(
    "/repos/{owner}/{repo}/pulls/{pull_number}/merge",
    summary="Merge a pull request (explicit approval + github_write_enabled required)",
)
async def merge_pull_request(
    owner: str,
    repo: str,
    pull_number: int,
    request: PullRequestMergeRequest,
    engine: GitHubEngineeringEngine = Depends(get_github_engine),
) -> dict[str, Any]:
    try:
        return await engine.merge_pull_request(owner, repo, pull_number, request)
    except Exception as exc:
        raise _map_github_error(exc) from exc


@router.get(
    "/repos/{owner}/{repo}/issues",
    summary="List repository issues (read-only)",
)
async def list_issues(
    owner: str,
    repo: str,
    state: str = Query(default="open", pattern="^(open|closed|all)$"),
    engine: GitHubEngineeringEngine = Depends(get_github_engine),
) -> dict[str, Any]:
    try:
        issues = await engine.list_issues(owner, repo, state=state)
        return {"count": len(issues), "issues": issues}
    except Exception as exc:
        raise _map_github_error(exc) from exc


@router.post(
    "/repos/{owner}/{repo}/issues",
    status_code=status.HTTP_201_CREATED,
    summary="Create a repository issue (approval + github_write_enabled required)",
)
async def create_issue(
    owner: str,
    repo: str,
    request: IssueCreateRequest,
    engine: GitHubEngineeringEngine = Depends(get_github_engine),
) -> dict[str, Any]:
    try:
        return await engine.create_issue(owner, repo, request)
    except Exception as exc:
        raise _map_github_error(exc) from exc


@router.get("/publications", summary="List persisted GitHub commit, push, and PR publication records")
async def list_github_publications(
    project_id: str | None = Query(default=None),
    task_id: str | None = Query(default=None),
    limit: int = Query(default=50, ge=1, le=500),
    command_store: CommandSpaceStore = Depends(get_command_store),
) -> dict[str, Any]:
    records = await command_store.list_github_publications(
        project_id=project_id, task_id=task_id, limit=limit
    )
    return {"count": len(records), "publications": records}
