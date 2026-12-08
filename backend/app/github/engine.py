"""Phase 5 GitHub Engineering Engine orchestrating local Git, worktrees, and GitHub API."""

from __future__ import annotations

import base64
import time
from pathlib import Path
from typing import Any

from app.core.config import AppSettings
from app.github.client import GitHubApiClient
from app.github.errors import (
    GitApprovalRequiredError,
    GitHubEngineError,
    GitHubWriteDisabledError,
)
from app.github.git_ops import GitEngine, assert_not_protected_branch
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
    GitHubContentItem,
    GitHubRepoAnalysisResponse,
    GitHubRepoCreateRequest,
    GitHubRepoCreateResponse,
    GitHubRepoDiscoveryResponse,
    GitHubRepoSummary,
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
from app.orchestrator.worktrees import WorktreeManager
from app.tools.audit import ToolAuditLogStore


class GitHubEngineeringEngine:
    """High-level coordinator for GitHub discovery, analysis, worktree Git ops, and PR workflows."""

    def __init__(
        self,
        settings: AppSettings,
        api_client: GitHubApiClient,
        git_engine: GitEngine,
        worktree_manager: WorktreeManager,
        audit_store: ToolAuditLogStore,
        *,
        command_store: Any | None = None,
    ) -> None:
        self._settings = settings
        self._api = api_client
        self._git = git_engine
        self._worktrees = worktree_manager
        self._audit = audit_store
        self._command_store = command_store

    def set_command_store(self, command_store: Any) -> None:
        self._command_store = command_store

    async def _audit_op(
        self,
        *,
        tool_id: str,
        agent_id: str,
        task_id: str | None,
        status: str,
        start: float,
        arguments: dict[str, Any],
        error: str | None = None,
    ) -> None:
        await self._audit.record(
            tool_id=tool_id,
            agent_id=agent_id,
            task_id=task_id,
            status=status,  # type: ignore[arg-type]
            duration_ms=(time.perf_counter() - start) * 1000.0,
            arguments=arguments,
            error=error,
        )

    async def _require_github_write_enabled(
        self,
        *,
        tool_id: str,
        agent_id: str,
        task_id: str | None,
        start: float,
        arguments: dict[str, Any],
    ) -> None:
        if not self._settings.security.github_write_enabled:
            msg = (
                f"Operation '{tool_id}' blocked: github_write_enabled is False in security settings"
            )
            await self._audit_op(
                tool_id=tool_id,
                agent_id=agent_id,
                task_id=task_id,
                status="denied",
                start=start,
                arguments=arguments,
                error=msg,
            )
            raise GitHubWriteDisabledError(msg)

    async def _require_approval(
        self,
        *,
        approved: bool,
        approved_by: str | None,
        action: str,
        tool_id: str,
        agent_id: str,
        task_id: str | None,
        start: float,
        arguments: dict[str, Any],
    ) -> None:
        if not (approved and approved_by and approved_by.strip()):
            msg = f"Explicit user approval (approved=True, approved_by) required for '{action}'"
            await self._audit_op(
                tool_id=tool_id,
                agent_id=agent_id,
                task_id=task_id,
                status="approval_required",
                start=start,
                arguments=arguments,
                error=msg,
            )
            raise GitApprovalRequiredError(msg, action=action)

    async def _resolve_repo_dir(
        self, task_id: str | None, *, working_dir: str | None = None
    ) -> Path:
        if working_dir:
            candidate_ws = Path(working_dir).resolve()
            root_res = self._settings.project_root.resolve()
            ws_res = self._settings.workspace_dir.resolve()
            if not (candidate_ws.is_relative_to(ws_res) or candidate_ws.is_relative_to(root_res)):
                raise GitHubEngineError(
                    f"Working directory '{working_dir}' escapes permitted workspace boundaries"
                )
            return candidate_ws
        if task_id is None:
            return self._settings.project_root.resolve()
        for wt in await self._worktrees.list_worktrees():
            if wt.task_id == task_id:
                return Path(wt.path).resolve()
        if "/" in task_id or "\\" in task_id or ".." in task_id:
            raise GitHubEngineError(f"Invalid task_id '{task_id}'")
        candidate = (self._settings.workspace_dir / f"wt-{task_id}").resolve()
        if not candidate.is_relative_to(self._settings.workspace_dir.resolve()):
            raise GitHubEngineError(f"Task worktree path escapes workspace for '{task_id}'")
        if candidate.exists() and candidate.is_dir():
            return candidate
        raise GitHubEngineError(f"No isolated worktree found for task_id '{task_id}'")

    # --- 1. Auth & Repository Discovery ---

    async def get_auth_status(self, *, agent_id: str = "git_manager") -> GitHubAuthStatus:
        start = time.perf_counter()
        status = await self._api.check_auth(
            github_write_enabled=self._settings.security.github_write_enabled
        )
        await self._audit_op(
            tool_id="github.auth_status",
            agent_id=agent_id,
            task_id=None,
            status="succeeded" if status.authenticated or not status.token_configured else "failed",
            start=start,
            arguments={},
            error=status.error,
        )
        return status

    async def create_repository(
        self, request: GitHubRepoCreateRequest
    ) -> GitHubRepoCreateResponse:
        start = time.perf_counter()
        args = {
            "name": request.name,
            "org": request.org,
            "private": request.private,
            "auto_init": request.auto_init,
            "approved_by": request.approved_by,
        }
        await self._require_github_write_enabled(
            tool_id="github.create_repository",
            agent_id=request.agent_id,
            task_id=request.task_id,
            start=start,
            arguments=args,
        )
        await self._require_approval(
            approved=request.approved,
            approved_by=request.approved_by,
            action="github_create_repo",
            tool_id="github.create_repository",
            agent_id=request.agent_id,
            task_id=request.task_id,
            start=start,
            arguments=args,
        )
        created = await self._api.create_repository(
            name=request.name,
            description=request.description,
            private=request.private,
            auto_init=request.auto_init,
            org=request.org,
        )
        owner_obj = created.get("owner") or {}
        owner_login = (
            owner_obj.get("login", "") if isinstance(owner_obj, dict) else ""
        )
        html_url = str(created.get("html_url", ""))
        clone_url = str(created.get("clone_url", ""))
        ssh_url = str(created.get("ssh_url", ""))
        await self._audit_op(
            tool_id="github.create_repository",
            agent_id=request.agent_id,
            task_id=request.task_id,
            status="succeeded",
            start=start,
            arguments={**args, "html_url": html_url},
        )
        return GitHubRepoCreateResponse(
            created=True,
            full_name=str(created.get("full_name", f"{owner_login}/{request.name}".strip("/"))),
            name=str(created.get("name", request.name)),
            owner=str(owner_login),
            private=bool(created.get("private", request.private)),
            default_branch=str(created.get("default_branch", "main")),
            html_url=html_url,
            clone_url=clone_url,
            ssh_url=ssh_url,
        )

    async def discover_repositories(
        self,
        *,
        org: str | None = None,
        per_page: int = 30,
        agent_id: str = "chief_architect",
    ) -> GitHubRepoDiscoveryResponse:
        start = time.perf_counter()
        if org is not None:
            cleaned_org = org.strip()
            self._api.validate_owner_repo(cleaned_org, "repo")
            path = f"/orgs/{cleaned_org}/repos"
        else:
            path = "/user/repos"
        data, _ = await self._api.request_json(
            "GET",
            path,
            params={"per_page": per_page, "sort": "updated"},
            require_auth=(org is None),
        )
        repos = [
            self._to_repo_summary(item)
            for item in (data if isinstance(data, list) else [])
            if isinstance(item, dict)
        ]
        await self._audit_op(
            tool_id="github.discover_repos",
            agent_id=agent_id,
            task_id=None,
            status="succeeded",
            start=start,
            arguments={"org": org, "per_page": per_page},
        )
        return GitHubRepoDiscoveryResponse(count=len(repos), repositories=repos)

    @staticmethod
    def _to_repo_summary(item: dict[str, Any]) -> GitHubRepoSummary:
        owner_obj = item.get("owner") or {}
        owner_login = owner_obj.get("login", "") if isinstance(owner_obj, dict) else ""
        return GitHubRepoSummary(
            full_name=str(item.get("full_name", "")),
            name=str(item.get("name", "")),
            owner=str(owner_login),
            description=item.get("description"),
            default_branch=str(item.get("default_branch", "main")),
            private=bool(item.get("private", False)),
            language=item.get("language"),
            stargazers_count=int(item.get("stargazers_count", 0)),
            open_issues_count=int(item.get("open_issues_count", 0)),
            html_url=str(item.get("html_url", "")),
        )

    # --- 2. Repository Browsing & Analysis ---

    async def browse_contents(
        self,
        owner: str,
        repo: str,
        *,
        path: str = "",
        ref: str | None = None,
        agent_id: str = "chief_architect",
    ) -> GitHubBrowseResponse:
        start = time.perf_counter()
        self._api.validate_owner_repo(owner, repo)
        clean_path = path.strip().strip("/")
        if ".." in Path(clean_path).parts:
            raise GitHubEngineError(f"Invalid repository path '{path}'")
        api_path = f"/repos/{owner}/{repo}/contents/{clean_path}" if clean_path else f"/repos/{owner}/{repo}/contents"
        params = {"ref": ref} if ref else None
        data, _ = await self._api.request_json("GET", api_path, params=params)

        if isinstance(data, list):
            entries = [
                GitHubContentItem(
                    name=str(item.get("name", "")),
                    path=str(item.get("path", "")),
                    type=str(item.get("type", "file")),
                    size=item.get("size"),
                    sha=item.get("sha"),
                )
                for item in data
                if isinstance(item, dict)
            ]
            resp = GitHubBrowseResponse(
                owner=owner, repo=repo, path=clean_path, ref=ref, kind="dir", entries=entries
            )
        elif isinstance(data, dict):
            raw_content = data.get("content")
            decoded: str | None = None
            if isinstance(raw_content, str) and data.get("encoding") == "base64":
                decoded = base64.b64decode(raw_content).decode("utf-8", errors="replace")
            elif isinstance(raw_content, str):
                decoded = raw_content
            resp = GitHubBrowseResponse(
                owner=owner, repo=repo, path=clean_path, ref=ref, kind="file", content=decoded
            )
        else:
            resp = GitHubBrowseResponse(
                owner=owner, repo=repo, path=clean_path, ref=ref, kind="dir"
            )

        await self._audit_op(
            tool_id="github.browse_repo",
            agent_id=agent_id,
            task_id=None,
            status="succeeded",
            start=start,
            arguments={"owner": owner, "repo": repo, "path": clean_path, "ref": ref},
        )
        return resp

    async def analyze_repository(
        self, owner: str, repo: str, *, agent_id: str = "chief_architect"
    ) -> GitHubRepoAnalysisResponse:
        start = time.perf_counter()
        self._api.validate_owner_repo(owner, repo)
        repo_data, _ = await self._api.request_json("GET", f"/repos/{owner}/{repo}")
        branches_data, _ = await self._api.request_json(
            "GET", f"/repos/{owner}/{repo}/branches", params={"per_page": 30}
        )
        commits_data, _ = await self._api.request_json(
            "GET", f"/repos/{owner}/{repo}/commits", params={"per_page": 10}
        )
        pulls_data, _ = await self._api.request_json(
            "GET", f"/repos/{owner}/{repo}/pulls", params={"state": "open", "per_page": 20}
        )
        issues_data, _ = await self._api.request_json(
            "GET", f"/repos/{owner}/{repo}/issues", params={"state": "open", "per_page": 20}
        )
        contents = await self.browse_contents(owner, repo, agent_id=agent_id)

        branches = [
            str(b["name"])
            for b in (branches_data if isinstance(branches_data, list) else [])
            if isinstance(b, dict) and "name" in b
        ]
        commits = [
            {
                "sha": str(c.get("sha", ""))[:7],
                "message": ((c.get("commit") or {}).get("message") or "").splitlines()[0],
                "author": ((c.get("commit") or {}).get("author") or {}).get("name"),
            }
            for c in (commits_data if isinstance(commits_data, list) else [])
            if isinstance(c, dict)
        ]
        prs = [
            {
                "number": p.get("number"),
                "title": p.get("title"),
                "head": (p.get("head") or {}).get("ref"),
                "base": (p.get("base") or {}).get("ref"),
            }
            for p in (pulls_data if isinstance(pulls_data, list) else [])
            if isinstance(p, dict)
        ]
        issues = [
            {"number": i.get("number"), "title": i.get("title"), "state": i.get("state")}
            for i in (issues_data if isinstance(issues_data, list) else [])
            if isinstance(i, dict) and "pull_request" not in i
        ]

        await self._audit_op(
            tool_id="github.analyze_repo",
            agent_id=agent_id,
            task_id=None,
            status="succeeded",
            start=start,
            arguments={"owner": owner, "repo": repo},
        )
        return GitHubRepoAnalysisResponse(
            repository=self._to_repo_summary(repo_data if isinstance(repo_data, dict) else {}),
            branches=branches,
            recent_commits=commits,
            open_pull_requests=prs,
            open_issues=issues,
            root_entries=contents.entries,
        )

    # --- 3, 4, 5, 6, 10. Local Git Branches, Worktrees, Diffs, Commits, & Push ---

    async def init_repository(self, request: GitInitRequest) -> GitInitResponse:
        start = time.perf_counter()
        repo_dir = await self._resolve_repo_dir(request.task_id, working_dir=request.working_dir)
        initialized, branch = await self._git.init_repository(
            repo_dir, default_branch=request.default_branch
        )
        await self._audit_op(
            tool_id="git.init_repository",
            agent_id=request.agent_id,
            task_id=request.task_id,
            status="succeeded",
            start=start,
            arguments={"repo_dir": str(repo_dir), "branch": branch, "initialized": initialized},
        )
        return GitInitResponse(initialized=initialized, branch=branch, repo_dir=str(repo_dir))

    async def configure_remote(self, request: GitRemoteRequest) -> GitRemoteResponse:
        start = time.perf_counter()
        repo_dir = await self._resolve_repo_dir(request.task_id, working_dir=request.working_dir)
        validated_url, action = await self._git.configure_remote(
            repo_dir, remote=request.remote, url=request.url
        )
        await self._audit_op(
            tool_id="git.configure_remote",
            agent_id=request.agent_id,
            task_id=request.task_id,
            status="succeeded",
            start=start,
            arguments={"remote": request.remote, "url": validated_url, "action": action},
        )
        return GitRemoteResponse(
            configured=True,
            remote=request.remote,
            url=validated_url,
            action=action,  # type: ignore[arg-type]
        )

    async def list_local_branches(
        self, *, task_id: str | None = None, working_dir: str | None = None
    ) -> GitBranchListResponse:
        repo_dir = await self._resolve_repo_dir(task_id, working_dir=working_dir)
        return await self._git.list_branches(repo_dir)

    async def create_branch(self, request: GitCreateBranchRequest) -> GitCreateBranchResponse:
        start = time.perf_counter()
        repo_dir = await self._resolve_repo_dir(request.task_id, working_dir=request.working_dir)
        created_name = await self._git.create_branch(
            repo_dir, request.branch_name, start_point=request.start_point
        )
        await self._audit_op(
            tool_id="git.create_branch",
            agent_id=request.agent_id,
            task_id=request.task_id,
            status="succeeded",
            start=start,
            arguments={"branch_name": created_name, "start_point": request.start_point},
        )
        return GitCreateBranchResponse(
            branch_name=created_name,
            created=True,
            worktree_path=str(repo_dir) if (request.task_id or request.working_dir) else None,
        )

    async def inspect_diff(
        self,
        *,
        task_id: str | None = None,
        working_dir: str | None = None,
        agent_id: str = "git_manager",
    ) -> GitDiffSummaryResponse:
        start = time.perf_counter()
        repo_dir = await self._resolve_repo_dir(task_id, working_dir=working_dir)
        summary = await self._git.inspect_changes(repo_dir)
        await self._audit_op(
            tool_id="git.inspect_diff",
            agent_id=agent_id,
            task_id=task_id,
            status="succeeded",
            start=start,
            arguments={"target_path": str(repo_dir)},
        )
        return summary

    async def propose_commit(self, request: CommitProposalRequest) -> CommitProposalResponse:
        repo_dir = await self._resolve_repo_dir(request.task_id, working_dir=request.working_dir)
        changes = await self._git.inspect_changes(repo_dir)
        return self._git.propose_commit_message(
            changes,
            task_title=request.task_title,
            commit_type=request.commit_type,
            scope=request.scope,
        )

    async def commit_changes(self, request: GitCommitRequest) -> GitCommitResponse:
        start = time.perf_counter()
        args = {"message": request.message, "files": request.files, "approved_by": request.approved_by}
        await self._require_approval(
            approved=request.approved,
            approved_by=request.approved_by,
            action="git_commit",
            tool_id="git.commit_changes",
            agent_id=request.agent_id,
            task_id=request.task_id,
            start=start,
            arguments=args,
        )
        repo_dir = await self._resolve_repo_dir(request.task_id, working_dir=request.working_dir)
        res = await self._git.commit_changes(repo_dir, request.message, files=request.files)
        if self._command_store is not None:
            try:
                await self._command_store.upsert_github_publication(
                    pub_id=f"ghpub-{request.task_id or 'local'}",
                    task_id=request.task_id,
                    project_id=None,
                    branch=res.branch or "",
                    commit_sha=res.commit_sha,
                    status="committed",
                )
            except Exception:
                pass
        await self._audit_op(
            tool_id="git.commit_changes",
            agent_id=request.agent_id,
            task_id=request.task_id,
            status="succeeded",
            start=start,
            arguments={**args, "commit_sha": res.commit_sha},
        )
        return res

    async def push_branch(self, request: GitPushRequest) -> GitPushResponse:
        start = time.perf_counter()
        args = {
            "branch_name": request.branch_name,
            "remote": request.remote,
            "initial_publication": request.initial_publication,
            "approved_by": request.approved_by,
        }
        if not request.initial_publication:
            try:
                assert_not_protected_branch(request.branch_name)
            except Exception as exc:
                await self._audit_op(
                    tool_id="git.push_branch",
                    agent_id=request.agent_id,
                    task_id=request.task_id,
                    status="denied",
                    start=start,
                    arguments=args,
                    error=str(exc),
                )
                raise

        await self._require_github_write_enabled(
            tool_id="git.push_branch",
            agent_id=request.agent_id,
            task_id=request.task_id,
            start=start,
            arguments=args,
        )
        await self._require_approval(
            approved=request.approved,
            approved_by=request.approved_by,
            action="github_push",
            tool_id="git.push_branch",
            agent_id=request.agent_id,
            task_id=request.task_id,
            start=start,
            arguments=args,
        )
        repo_dir = await self._resolve_repo_dir(request.task_id, working_dir=request.working_dir)
        remote_url = await self._git.get_remote_url(repo_dir, request.remote)
        try:
            pushed = await self._git.push_branch(
                repo_dir,
                request.branch_name,
                remote=request.remote,
                allow_initial_main_push=request.initial_publication,
            )
        except Exception as exc:
            await self._audit_op(
                tool_id="git.push_branch",
                agent_id=request.agent_id,
                task_id=request.task_id,
                status="denied" if "protected branch" in str(exc).lower() else "failed",
                start=start,
                arguments=args,
                error=str(exc),
            )
            raise
        if self._command_store is not None:
            try:
                await self._command_store.upsert_github_publication(
                    pub_id=f"ghpub-{request.task_id or pushed}",
                    task_id=request.task_id,
                    project_id=None,
                    branch=pushed,
                    status="pushed",
                )
            except Exception:
                pass
        await self._audit_op(
            tool_id="git.push_branch",
            agent_id=request.agent_id,
            task_id=request.task_id,
            status="succeeded",
            start=start,
            arguments={**args, "remote_url": remote_url},
        )
        from app.tools.audit import _redact_string

        return GitPushResponse(
            pushed=True,
            remote=request.remote,
            branch_name=pushed,
            remote_url=_redact_string(remote_url) if remote_url else None,
        )

    # --- 7, 8, 9. Pull Requests & Issues ---

    async def list_pull_requests(
        self, owner: str, repo: str, *, state: str = "open"
    ) -> list[dict[str, Any]]:
        self._api.validate_owner_repo(owner, repo)
        data, _ = await self._api.request_json(
            "GET", f"/repos/{owner}/{repo}/pulls", params={"state": state, "per_page": 30}
        )
        return [
            {
                "number": item.get("number"),
                "title": item.get("title"),
                "state": item.get("state"),
                "draft": bool(item.get("draft", False)),
                "head": (item.get("head") or {}).get("ref"),
                "base": (item.get("base") or {}).get("ref"),
                "html_url": item.get("html_url"),
            }
            for item in (data if isinstance(data, list) else [])
            if isinstance(item, dict)
        ]

    async def get_pull_request_detail(
        self, owner: str, repo: str, pull_number: int
    ) -> PullRequestDetailResponse:
        self._api.validate_owner_repo(owner, repo)
        pr, _ = await self._api.request_json("GET", f"/repos/{owner}/{repo}/pulls/{pull_number}")
        reviews_raw, _ = await self._api.request_json(
            "GET", f"/repos/{owner}/{repo}/pulls/{pull_number}/reviews"
        )
        files_raw, _ = await self._api.request_json(
            "GET", f"/repos/{owner}/{repo}/pulls/{pull_number}/files"
        )
        head_obj = pr.get("head") or {}
        head_sha = head_obj.get("sha")
        status_state: str | None = None
        if isinstance(head_sha, str) and head_sha:
            status_data, _ = await self._api.request_json(
                "GET", f"/repos/{owner}/{repo}/commits/{head_sha}/status"
            )
            if isinstance(status_data, dict):
                status_state = status_data.get("state")

        return PullRequestDetailResponse(
            number=int(pr.get("number", pull_number)),
            title=str(pr.get("title", "")),
            state=str(pr.get("state", "open")),
            draft=bool(pr.get("draft", False)),
            head_branch=str(head_obj.get("ref", "")),
            base_branch=str((pr.get("base") or {}).get("ref", "main")),
            html_url=str(pr.get("html_url", "")),
            mergeable=pr.get("mergeable"),
            reviews=[
                {
                    "id": r.get("id"),
                    "state": r.get("state"),
                    "user": (r.get("user") or {}).get("login"),
                    "body": r.get("body"),
                }
                for r in (reviews_raw if isinstance(reviews_raw, list) else [])
                if isinstance(r, dict)
            ],
            status_state=status_state,
            changed_files=[
                str(f["filename"])
                for f in (files_raw if isinstance(files_raw, list) else [])
                if isinstance(f, dict) and "filename" in f
            ],
        )

    async def create_pull_request(
        self, owner: str, repo: str, request: PullRequestCreateRequest
    ) -> PullRequestDetailResponse:
        start = time.perf_counter()
        self._api.validate_owner_repo(owner, repo)
        args = {
            "owner": owner,
            "repo": repo,
            "head": request.head,
            "base": request.base,
            "title": request.title,
            "approved_by": request.approved_by,
        }
        try:
            safe_head = assert_not_protected_branch(request.head)
        except Exception as exc:
            await self._audit_op(
                tool_id="github.create_pull_request",
                agent_id=request.agent_id,
                task_id=request.task_id,
                status="denied",
                start=start,
                arguments=args,
                error=str(exc),
            )
            raise

        await self._require_github_write_enabled(
            tool_id="github.create_pull_request",
            agent_id=request.agent_id,
            task_id=request.task_id,
            start=start,
            arguments=args,
        )
        await self._require_approval(
            approved=request.approved,
            approved_by=request.approved_by,
            action="github_create_pr",
            tool_id="github.create_pull_request",
            agent_id=request.agent_id,
            task_id=request.task_id,
            start=start,
            arguments=args,
        )
        created, _ = await self._api.request_json(
            "POST",
            f"/repos/{owner}/{repo}/pulls",
            json_body={
                "title": request.title,
                "body": request.body,
                "head": safe_head,
                "base": request.base,
                "draft": request.draft,
            },
            require_auth=True,
        )
        if self._command_store is not None:
            try:
                await self._command_store.upsert_github_publication(
                    pub_id=f"ghpub-{request.task_id or safe_head}",
                    task_id=request.task_id,
                    project_id=None,
                    owner=owner,
                    repo=repo,
                    branch=safe_head,
                    base_branch=request.base,
                    pr_number=created.get("number"),
                    pr_url=created.get("html_url"),
                    status="pr_created",
                )
            except Exception:
                pass
        await self._audit_op(
            tool_id="github.create_pull_request",
            agent_id=request.agent_id,
            task_id=request.task_id,
            status="succeeded",
            start=start,
            arguments={**args, "pr_number": created.get("number")},
        )
        return PullRequestDetailResponse(
            number=int(created.get("number", 0)),
            title=str(created.get("title", request.title)),
            state=str(created.get("state", "open")),
            draft=bool(created.get("draft", request.draft)),
            head_branch=safe_head,
            base_branch=request.base,
            html_url=str(created.get("html_url", "")),
        )

    async def submit_pull_request_review(
        self, owner: str, repo: str, pull_number: int, request: PullRequestReviewRequest
    ) -> dict[str, Any]:
        start = time.perf_counter()
        self._api.validate_owner_repo(owner, repo)
        args = {"owner": owner, "repo": repo, "pull_number": pull_number, "event": request.event}
        await self._require_github_write_enabled(
            tool_id="github.submit_pr_review",
            agent_id=request.agent_id,
            task_id=request.task_id,
            start=start,
            arguments=args,
        )
        await self._require_approval(
            approved=request.approved,
            approved_by=request.approved_by,
            action="github_submit_review",
            tool_id="github.submit_pr_review",
            agent_id=request.agent_id,
            task_id=request.task_id,
            start=start,
            arguments=args,
        )
        data, _ = await self._api.request_json(
            "POST",
            f"/repos/{owner}/{repo}/pulls/{pull_number}/reviews",
            json_body={"event": request.event, "body": request.body},
            require_auth=True,
        )
        await self._audit_op(
            tool_id="github.submit_pr_review",
            agent_id=request.agent_id,
            task_id=request.task_id,
            status="succeeded",
            start=start,
            arguments=args,
        )
        return data if isinstance(data, dict) else {}

    async def merge_pull_request(
        self, owner: str, repo: str, pull_number: int, request: PullRequestMergeRequest
    ) -> dict[str, Any]:
        start = time.perf_counter()
        self._api.validate_owner_repo(owner, repo)
        args = {"owner": owner, "repo": repo, "pull_number": pull_number, "method": request.merge_method}
        await self._require_github_write_enabled(
            tool_id="github.merge_pull_request",
            agent_id=request.agent_id,
            task_id=request.task_id,
            start=start,
            arguments=args,
        )
        await self._require_approval(
            approved=request.approved,
            approved_by=request.approved_by,
            action="merge_pull_request",
            tool_id="github.merge_pull_request",
            agent_id=request.agent_id,
            task_id=request.task_id,
            start=start,
            arguments=args,
        )
        body: dict[str, Any] = {"merge_method": request.merge_method}
        if request.commit_title:
            body["commit_title"] = request.commit_title
        data, _ = await self._api.request_json(
            "PUT",
            f"/repos/{owner}/{repo}/pulls/{pull_number}/merge",
            json_body=body,
            require_auth=True,
        )
        await self._audit_op(
            tool_id="github.merge_pull_request",
            agent_id=request.agent_id,
            task_id=request.task_id,
            status="succeeded",
            start=start,
            arguments=args,
        )
        return data if isinstance(data, dict) else {}

    async def list_issues(
        self, owner: str, repo: str, *, state: str = "open"
    ) -> list[dict[str, Any]]:
        self._api.validate_owner_repo(owner, repo)
        data, _ = await self._api.request_json(
            "GET", f"/repos/{owner}/{repo}/issues", params={"state": state, "per_page": 30}
        )
        return [
            {
                "number": item.get("number"),
                "title": item.get("title"),
                "state": item.get("state"),
                "labels": [
                    lb.get("name") for lb in (item.get("labels") or []) if isinstance(lb, dict)
                ],
                "html_url": item.get("html_url"),
            }
            for item in (data if isinstance(data, list) else [])
            if isinstance(item, dict) and "pull_request" not in item
        ]

    async def create_issue(
        self, owner: str, repo: str, request: IssueCreateRequest
    ) -> dict[str, Any]:
        start = time.perf_counter()
        self._api.validate_owner_repo(owner, repo)
        args = {"owner": owner, "repo": repo, "title": request.title}
        await self._require_github_write_enabled(
            tool_id="github.create_issue",
            agent_id=request.agent_id,
            task_id=request.task_id,
            start=start,
            arguments=args,
        )
        await self._require_approval(
            approved=request.approved,
            approved_by=request.approved_by,
            action="github_create_issue",
            tool_id="github.create_issue",
            agent_id=request.agent_id,
            task_id=request.task_id,
            start=start,
            arguments=args,
        )
        data, _ = await self._api.request_json(
            "POST",
            f"/repos/{owner}/{repo}/issues",
            json_body={"title": request.title, "body": request.body, "labels": request.labels},
            require_auth=True,
        )
        await self._audit_op(
            tool_id="github.create_issue",
            agent_id=request.agent_id,
            task_id=request.task_id,
            status="succeeded",
            start=start,
            arguments=args,
        )
        return data if isinstance(data, dict) else {}
