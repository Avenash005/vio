"""Read-only local Git tools and read-only GitHub API tools."""

from __future__ import annotations

import asyncio
import re
import shutil
from pathlib import Path
from typing import Any

import httpx
from pydantic import BaseModel, Field

from app.core.config import CredentialResolver
from app.tools.base import BaseTool
from app.tools.errors import ToolExecutionError, ToolValidationError
from app.tools.filesystem import resolve_workspace_path
from app.tools.schemas import ToolExecutionContext

_GITHUB_READ_AGENTS = (
    "chief_architect",
    "git_manager",
    "security_reviewer",
    "code_reviewer",
    "qa_engineer",
)

_OWNER_REPO_RE = re.compile(r"^[A-Za-z0-9._-]+$")


async def _run_git_ro(repo_root: Path, *args: str) -> str:
    from app.tools.audit import _redact_string
    from app.tools.terminal import _safe_subprocess_env

    git_exe = shutil.which("git")
    if git_exe is None:
        raise ToolExecutionError("git executable is not available on PATH")
    proc = await asyncio.create_subprocess_exec(
        git_exe,
        "-C",
        str(repo_root),
        *args,
        env=_safe_subprocess_env(),
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
    )
    try:
        out, err = await asyncio.wait_for(proc.communicate(), timeout=15.0)
    except TimeoutError as exc:
        proc.kill()
        await proc.communicate()
        raise ToolExecutionError("git command timed out") from exc
    except asyncio.CancelledError:
        proc.kill()
        await proc.communicate()
        raise
    if proc.returncode != 0:
        raise ToolExecutionError(_redact_string(err.decode("utf-8", errors="replace").strip()) or "git error")
    return _redact_string(out.decode("utf-8", errors="replace").strip())


class GitStatusInput(BaseModel):
    pass


class GitStatusOutput(BaseModel):
    status_output: str


def _resolve_git_context_dir(context: ToolExecutionContext) -> Path:
    ws = Path(context.workspace_root)
    if (ws / ".git").exists():
        return ws
    return Path(context.repo_root)


class GitStatusTool(BaseTool):
    id = "git.status"
    name = "Git Status (Read-Only)"
    category = "git"
    description = "Inspect working tree status and branch summary."
    input_model = GitStatusInput
    output_model = GitStatusOutput
    required_permissions = ("repo:read",)

    async def run(
        self, validated_input: BaseModel, context: ToolExecutionContext
    ) -> GitStatusOutput:
        output = await _run_git_ro(_resolve_git_context_dir(context), "status", "--short", "--branch")
        return GitStatusOutput(status_output=output)


class GitDiffInput(BaseModel):
    path: str | None = None
    stat_only: bool = True


class GitDiffOutput(BaseModel):
    diff: str


class GitDiffTool(BaseTool):
    id = "git.diff"
    name = "Git Diff (Read-Only)"
    category = "git"
    description = "Inspect unstaged git diff inside the repository."
    input_model = GitDiffInput
    output_model = GitDiffOutput
    required_permissions = ("repo:read",)

    async def run(
        self, validated_input: BaseModel, context: ToolExecutionContext
    ) -> GitDiffOutput:
        assert isinstance(validated_input, GitDiffInput)
        args = ["diff"]
        if validated_input.stat_only:
            args.append("--stat")
        git_dir = _resolve_git_context_dir(context)
        if validated_input.path:
            _, rel = resolve_workspace_path(git_dir, validated_input.path)
            args.extend(["--", rel])
        output = await _run_git_ro(git_dir, *args)
        return GitDiffOutput(diff=output[:8000])


class GitLogInput(BaseModel):
    limit: int = Field(default=10, ge=1, le=50)


class GitLogOutput(BaseModel):
    commits: list[str]


class GitLogTool(BaseTool):
    id = "git.log"
    name = "Git Commit Log (Read-Only)"
    category = "git"
    description = "Inspect recent commit history."
    input_model = GitLogInput
    output_model = GitLogOutput
    required_permissions = ("repo:read",)

    async def run(
        self, validated_input: BaseModel, context: ToolExecutionContext
    ) -> GitLogOutput:
        assert isinstance(validated_input, GitLogInput)
        try:
            output = await _run_git_ro(
                _resolve_git_context_dir(context), "log", f"-n{validated_input.limit}", "--oneline"
            )
            lines = [line for line in output.splitlines() if line.strip()]
        except ToolExecutionError as exc:
            if "does not have any commits" in str(exc):
                lines = []
            else:
                raise
        return GitLogOutput(commits=lines)


class _GitHubReadBase(BaseTool):
    category = "github"
    required_permissions = ("repo:read",)
    allowed_agent_ids = _GITHUB_READ_AGENTS
    default_timeout_seconds = 15.0

    def __init__(
        self,
        credential_resolver: CredentialResolver,
        *,
        base_url: str = "https://api.github.com",
        transport: httpx.AsyncBaseTransport | None = None,
    ) -> None:
        self._credentials = credential_resolver
        self._base_url = base_url.rstrip("/")
        self._transport = transport

    @staticmethod
    def _validate_owner_repo(owner: str, repo: str) -> None:
        if (
            not _OWNER_REPO_RE.match(owner)
            or not _OWNER_REPO_RE.match(repo)
            or ".." in owner
            or ".." in repo
            or owner.startswith(".")
            or repo.startswith(".")
        ):
            raise ToolValidationError("Invalid GitHub owner or repository name")

    async def _get_json(self, path: str, params: dict[str, Any] | None = None) -> Any:
        token = self._credentials.get_secret("GITHUB_TOKEN")
        headers = {
            "Accept": "application/vnd.github+json",
            "User-Agent": "Violet-Orchestrator",
        }
        if token:
            headers["Authorization"] = f"Bearer {token}"

        kwargs: dict[str, Any] = {
            "base_url": self._base_url,
            "timeout": self.default_timeout_seconds,
        }
        if self._transport is not None:
            kwargs["transport"] = self._transport

        try:
            async with httpx.AsyncClient(**kwargs) as client:
                response = await client.get(path, headers=headers, params=params)
                if response.status_code >= 400:
                    detail = response.text[:250].strip()
                    if token:
                        detail = detail.replace(token, "[REDACTED]")
                    raise ToolExecutionError(
                        f"GitHub API HTTP {response.status_code}: {detail}"
                    )
                return response.json()
        except httpx.RequestError as exc:
            msg = str(exc)
            if token:
                msg = msg.replace(token, "[REDACTED]")
            raise ToolExecutionError(f"GitHub API request failed: {msg}") from exc


class GitHubRepoInput(BaseModel):
    owner: str = Field(min_length=1)
    repo: str = Field(min_length=1)


class GitHubRepoOutput(BaseModel):
    full_name: str
    description: str | None = None
    default_branch: str
    private: bool
    stargazers_count: int = 0
    html_url: str


class GitHubGetRepoTool(_GitHubReadBase):
    id = "github.get_repo"
    name = "GitHub Get Repository (Read-Only)"
    description = "Fetch read-only metadata for a GitHub repository."
    input_model = GitHubRepoInput
    output_model = GitHubRepoOutput

    async def run(
        self, validated_input: BaseModel, context: ToolExecutionContext
    ) -> GitHubRepoOutput:
        assert isinstance(validated_input, GitHubRepoInput)
        self._validate_owner_repo(validated_input.owner, validated_input.repo)
        data = await self._get_json(f"/repos/{validated_input.owner}/{validated_input.repo}")
        return GitHubRepoOutput(
            full_name=str(data.get("full_name", "")),
            description=data.get("description"),
            default_branch=str(data.get("default_branch", "main")),
            private=bool(data.get("private", False)),
            stargazers_count=int(data.get("stargazers_count", 0)),
            html_url=str(data.get("html_url", "")),
        )


class GitHubListBranchesOutput(BaseModel):
    branches: list[str]


class GitHubListBranchesTool(_GitHubReadBase):
    id = "github.list_branches"
    name = "GitHub List Branches (Read-Only)"
    description = "List branches in a GitHub repository (read-only)."
    input_model = GitHubRepoInput
    output_model = GitHubListBranchesOutput

    async def run(
        self, validated_input: BaseModel, context: ToolExecutionContext
    ) -> GitHubListBranchesOutput:
        assert isinstance(validated_input, GitHubRepoInput)
        self._validate_owner_repo(validated_input.owner, validated_input.repo)
        data = await self._get_json(
            f"/repos/{validated_input.owner}/{validated_input.repo}/branches",
            params={"per_page": 50},
        )
        branches = [
            str(item["name"])
            for item in (data if isinstance(data, list) else [])
            if isinstance(item, dict) and "name" in item
        ]
        return GitHubListBranchesOutput(branches=branches)


class GitHubPullsInput(BaseModel):
    owner: str = Field(min_length=1)
    repo: str = Field(min_length=1)
    state: str = Field(default="open", pattern="^(open|closed|all)$")


class GitHubPullsOutput(BaseModel):
    pull_requests: list[dict[str, Any]]


class GitHubListPullRequestsTool(_GitHubReadBase):
    id = "github.list_pull_requests"
    name = "GitHub List Pull Requests (Read-Only)"
    description = "List pull requests for a GitHub repository (read-only)."
    input_model = GitHubPullsInput
    output_model = GitHubPullsOutput

    async def run(
        self, validated_input: BaseModel, context: ToolExecutionContext
    ) -> GitHubPullsOutput:
        assert isinstance(validated_input, GitHubPullsInput)
        self._validate_owner_repo(validated_input.owner, validated_input.repo)
        data = await self._get_json(
            f"/repos/{validated_input.owner}/{validated_input.repo}/pulls",
            params={"state": validated_input.state, "per_page": 30},
        )
        prs = [
            {
                "number": item.get("number"),
                "title": item.get("title"),
                "state": item.get("state"),
                "head": (item.get("head") or {}).get("ref"),
                "base": (item.get("base") or {}).get("ref"),
            }
            for item in (data if isinstance(data, list) else [])
            if isinstance(item, dict)
        ]
        return GitHubPullsOutput(pull_requests=prs)
