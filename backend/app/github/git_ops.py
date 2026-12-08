"""Local Git operations, diff inspection, branch management, and commit message generation."""

from __future__ import annotations

import asyncio
import re
import shutil
from pathlib import Path
from urllib.parse import urlparse

from app.github.errors import GitHubEngineError, ProtectedBranchError
from app.github.schemas import (
    CommitProposalResponse,
    GitBranchListResponse,
    GitCommitResponse,
    GitDiffSummaryResponse,
)

_PROTECTED_BRANCHES = frozenset({"main", "master"})
_BRANCH_NAME_RE = re.compile(r"^[A-Za-z0-9._/-]+$")
_REMOTE_NAME_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]*$")
_SSH_REMOTE_RE = re.compile(r"^git@[A-Za-z0-9._-]+:[A-Za-z0-9._/-]+(?:\.git)?$")


def validate_remote_url(raw_url: str) -> str:
    """Validate a Git remote URL without allowing embedded credentials or shell metacharacters."""
    cleaned = raw_url.strip()
    if not cleaned or any(ch in cleaned for ch in ("\n", "\r", "\x00", ";", "&", "|", "`")):
        raise GitHubEngineError(f"Invalid Git remote URL '{raw_url}'")

    if _SSH_REMOTE_RE.match(cleaned):
        return cleaned

    parsed = urlparse(cleaned)
    if parsed.scheme in {"https", "http"}:
        if parsed.username is not None or parsed.password is not None:
            raise GitHubEngineError("Embedded credentials in remote URL are forbidden")
        if not parsed.netloc or not parsed.path or parsed.path == "/":
            raise GitHubEngineError(f"Incomplete Git remote URL '{raw_url}'")
        return cleaned

    # Allow local directory bare repositories (used for offline testing) when explicitly present
    if parsed.scheme == "" or parsed.scheme == "file" or (len(cleaned) >= 2 and cleaned[1] == ":"):
        local_path = Path(parsed.path if parsed.scheme == "file" else cleaned).resolve()
        if local_path.exists():
            return str(local_path)

    raise GitHubEngineError(f"Unsupported or invalid Git remote URL '{raw_url}'")


def normalize_branch_name(branch_name: str) -> str:
    cleaned = branch_name.strip().removeprefix("refs/heads/")
    if not cleaned or ".." in cleaned or cleaned.startswith("-") or not _BRANCH_NAME_RE.match(cleaned):
        raise GitHubEngineError(f"Invalid branch name '{branch_name}'")
    return cleaned


def assert_not_protected_branch(branch_name: str) -> str:
    cleaned = normalize_branch_name(branch_name)
    if cleaned.lower() in _PROTECTED_BRANCHES:
        raise ProtectedBranchError(
            f"Direct push or modification on protected branch '{cleaned}' is forbidden"
        )
    return cleaned


async def run_git(repo_dir: Path, *args: str, timeout: float = 15.0) -> str:
    """Execute a git command safely without shell interpolation."""
    from app.tools.terminal import _safe_subprocess_env

    git_exe = shutil.which("git")
    if git_exe is None:
        raise GitHubEngineError("git executable not found on PATH")

    proc = await asyncio.create_subprocess_exec(
        git_exe,
        "-C",
        str(repo_dir),
        *args,
        env=_safe_subprocess_env(),
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
    )
    try:
        out, err = await asyncio.wait_for(proc.communicate(), timeout=timeout)
    except TimeoutError as exc:
        proc.kill()
        await proc.communicate()
        raise GitHubEngineError(f"git command timed out after {timeout}s") from exc
    except asyncio.CancelledError:
        proc.kill()
        await proc.communicate()
        raise

    if proc.returncode != 0:
        err_msg = err.decode("utf-8", errors="replace").strip()
        out_msg = out.decode("utf-8", errors="replace").strip()
        raise GitHubEngineError(err_msg or out_msg or f"git exited with {proc.returncode}")
    return out.decode("utf-8", errors="replace")


_SENSITIVE_COMMIT_NAMES = frozenset({".env", "id_rsa", "id_ed25519", ".netrc"})
_SENSITIVE_COMMIT_SUFFIXES = (
    ".pem",
    ".key",
    ".p12",
    ".pfx",
    ".db",
    ".db-wal",
    ".db-shm",
    ".db-journal",
    ".sqlite",
    ".sqlite3",
)


def _is_sensitive_git_path(rel_path: str) -> bool:
    p = Path(rel_path.strip().replace("\\", "/"))
    name = p.name.rstrip(". ").split(":", 1)[0].lower()
    if name in _SENSITIVE_COMMIT_NAMES or name.startswith(".env."):
        return True
    return name.endswith(_SENSITIVE_COMMIT_SUFFIXES)


class GitEngine:
    """Executes safe local Git branch, diff, commit, and push operations."""

    async def current_branch(self, repo_dir: Path) -> str | None:
        try:
            name = (await run_git(repo_dir, "rev-parse", "--abbrev-ref", "HEAD")).strip()
            return name or None
        except GitHubEngineError:
            return None

    async def list_branches(self, repo_dir: Path) -> GitBranchListResponse:
        current = await self.current_branch(repo_dir)
        try:
            out = await run_git(repo_dir, "branch", "--format=%(refname:short)")
            branches = [line.strip() for line in out.splitlines() if line.strip()]
        except GitHubEngineError:
            branches = []
        return GitBranchListResponse(current_branch=current, branches=branches)

    async def create_branch(
        self, repo_dir: Path, branch_name: str, *, start_point: str = "HEAD", checkout: bool = True
    ) -> str:
        safe_branch = assert_not_protected_branch(branch_name)
        safe_start = normalize_branch_name(start_point) if start_point != "HEAD" else "HEAD"
        if checkout:
            await run_git(repo_dir, "checkout", "-b", safe_branch, safe_start)
        else:
            await run_git(repo_dir, "branch", safe_branch, safe_start)
        return safe_branch

    async def inspect_changes(self, repo_dir: Path) -> GitDiffSummaryResponse:
        branch = await self.current_branch(repo_dir)
        porcelain = await run_git(repo_dir, "status", "--porcelain", "-uall")

        staged: list[str] = []
        unstaged: list[str] = []
        untracked: list[str] = []
        for line in porcelain.splitlines():
            if len(line) < 4:
                continue
            x, y = line[0], line[1]
            path_part = line[3:].strip()
            if x == "?" and y == "?":
                untracked.append(path_part)
            else:
                if x not in (" ", "?"):
                    staged.append(path_part)
                if y not in (" ", "?"):
                    unstaged.append(path_part)

        try:
            diff_stat = (await run_git(repo_dir, "diff", "HEAD", "--stat")).strip()
            diff_text = (await run_git(repo_dir, "diff", "HEAD")).strip()
        except GitHubEngineError:
            diff_stat = (await run_git(repo_dir, "diff", "--stat")).strip()
            diff_text = (await run_git(repo_dir, "diff")).strip()

        return GitDiffSummaryResponse(
            target_path=str(repo_dir),
            branch=branch,
            staged_files=staged,
            unstaged_files=unstaged,
            untracked_files=untracked,
            diff_stat=diff_stat[:4000],
            diff_text=diff_text[:12000],
        )

    def propose_commit_message(
        self,
        changes: GitDiffSummaryResponse,
        *,
        task_title: str | None = None,
        commit_type: str | None = None,
        scope: str | None = None,
    ) -> CommitProposalResponse:
        all_files = list(
            dict.fromkeys([*changes.staged_files, *changes.unstaged_files, *changes.untracked_files])
        )
        inferred_type = commit_type or self._infer_commit_type(all_files)
        inferred_scope = scope or self._infer_scope(all_files)
        header_prefix = f"{inferred_type}({inferred_scope})" if inferred_scope else inferred_type

        if task_title and task_title.strip():
            subject = task_title.strip().rstrip(".")
            subject = subject[0].lower() + subject[1:] if len(subject) > 1 else subject.lower()
        elif all_files:
            if len(all_files) == 1:
                subject = f"update {Path(all_files[0]).name}"
            else:
                subject = f"update {len(all_files)} files across {inferred_scope or 'workspace'}"
        else:
            subject = "prepare repository changes"

        body_lines = [f"- {path}" for path in all_files[:15]]
        if len(all_files) > 15:
            body_lines.append(f"- ...and {len(all_files) - 15} more file(s)")
        message = f"{header_prefix}: {subject}"
        if body_lines:
            message = f"{message}\n\nChanged files:\n" + "\n".join(body_lines)

        return CommitProposalResponse(
            proposed_message=message,
            changed_files=all_files,
            diff_stat=changes.diff_stat,
        )

    @staticmethod
    def _infer_commit_type(files: list[str]) -> str:
        if not files:
            return "chore"
        if all("test" in f.lower() for f in files):
            return "test"
        if all(f.startswith("docs/") or f.lower().endswith(".md") for f in files):
            return "docs"
        if all(f.startswith("config/") for f in files):
            return "chore"
        return "feat"

    @staticmethod
    def _infer_scope(files: list[str]) -> str | None:
        if not files:
            return None
        top_dirs = {f.split("/", 1)[0] for f in files if "/" in f}
        if len(top_dirs) == 1:
            return next(iter(top_dirs))
        return None

    async def commit_changes(
        self, repo_dir: Path, message: str, *, files: list[str] | None = None
    ) -> GitCommitResponse:
        if files:
            for f in files:
                cleaned = f.strip().replace("\\", "/")
                if (
                    not cleaned
                    or ".." in Path(cleaned).parts
                    or cleaned.startswith("/")
                    or (len(cleaned) >= 2 and cleaned[1] == ":")
                ):
                    raise GitHubEngineError(f"Invalid file path for commit: '{f}'")
                if _is_sensitive_git_path(cleaned):
                    raise GitHubEngineError(f"Refusing to stage sensitive file '{f}'")
            await run_git(repo_dir, "add", "--", *files)
        else:
            await run_git(repo_dir, "add", "-A")

        staged_out = (await run_git(repo_dir, "diff", "--cached", "--name-only")).strip()
        staged_files = [line.strip() for line in staged_out.splitlines() if line.strip()]
        sensitive_staged = [f for f in staged_files if _is_sensitive_git_path(f)]
        if sensitive_staged:
            await run_git(repo_dir, "reset", "HEAD", "--", *sensitive_staged)
            staged_files = [f for f in staged_files if f not in set(sensitive_staged)]
        if not staged_files:
            raise GitHubEngineError("No staged changes to commit")

        await run_git(repo_dir, "commit", "-m", message)
        sha = (await run_git(repo_dir, "rev-parse", "--short", "HEAD")).strip()
        branch = await self.current_branch(repo_dir)
        return GitCommitResponse(
            committed=True,
            commit_sha=sha,
            branch=branch,
            message=message,
            files_committed=staged_files,
        )

    async def init_repository(
        self, repo_dir: Path, *, default_branch: str = "main"
    ) -> tuple[bool, str]:
        safe_branch = normalize_branch_name(default_branch)
        repo_dir.mkdir(parents=True, exist_ok=True)
        already_git = (repo_dir / ".git").exists()
        if not already_git:
            await run_git(repo_dir, "init", "-b", safe_branch)

        for cfg_key, cfg_default in (
            ("user.name", "Violet Orchestrator"),
            ("user.email", "violet@orchestrator.local"),
        ):
            try:
                existing = (await run_git(repo_dir, "config", "--get", cfg_key)).strip()
            except GitHubEngineError:
                existing = ""
            if not existing:
                await run_git(repo_dir, "config", cfg_key, cfg_default)

        current = await self.current_branch(repo_dir) or safe_branch
        return (not already_git), current

    async def get_remote_url(self, repo_dir: Path, remote: str = "origin") -> str | None:
        if remote.startswith("-") or not _REMOTE_NAME_RE.match(remote):
            raise GitHubEngineError(f"Invalid remote name '{remote}'")
        try:
            url = (await run_git(repo_dir, "remote", "get-url", remote)).strip()
            return url or None
        except GitHubEngineError:
            return None

    async def configure_remote(
        self, repo_dir: Path, *, remote: str = "origin", url: str
    ) -> tuple[str, str]:
        if remote.startswith("-") or not _REMOTE_NAME_RE.match(remote):
            raise GitHubEngineError(f"Invalid remote name '{remote}'")
        validated_url = validate_remote_url(url)
        existing = await self.get_remote_url(repo_dir, remote)
        if existing is not None:
            await run_git(repo_dir, "remote", "set-url", remote, validated_url)
            return validated_url, "updated"
        await run_git(repo_dir, "remote", "add", remote, validated_url)
        return validated_url, "added"

    async def remote_branch_exists(
        self, repo_dir: Path, remote: str, branch_name: str
    ) -> bool:
        if remote.startswith("-") or not _REMOTE_NAME_RE.match(remote):
            raise GitHubEngineError(f"Invalid remote name '{remote}'")
        out = await run_git(
            repo_dir, "ls-remote", "--heads", "--", remote, f"refs/heads/{branch_name}", timeout=20.0
        )
        return bool(out.strip())

    async def push_branch(
        self,
        repo_dir: Path,
        branch_name: str,
        *,
        remote: str = "origin",
        allow_initial_main_push: bool = False,
    ) -> str:
        if remote.startswith("-") or not _REMOTE_NAME_RE.match(remote):
            raise GitHubEngineError(f"Invalid remote name '{remote}'")

        cleaned = normalize_branch_name(branch_name)
        if cleaned.lower() in _PROTECTED_BRANCHES:
            if not allow_initial_main_push:
                raise ProtectedBranchError(
                    f"Direct push or modification on protected branch '{cleaned}' is forbidden"
                )
            remote_url = await self.get_remote_url(repo_dir, remote)
            if not remote_url:
                raise GitHubEngineError(
                    f"Cannot perform initial push to '{cleaned}': remote '{remote}' is not configured"
                )
            validate_remote_url(remote_url)
            if await self.remote_branch_exists(repo_dir, remote, cleaned):
                raise ProtectedBranchError(
                    f"Protected branch '{cleaned}' already exists on remote '{remote}'; direct push is forbidden"
                )
        else:
            remote_url = await self.get_remote_url(repo_dir, remote)
            if remote_url:
                validate_remote_url(remote_url)

        await run_git(repo_dir, "push", "-u", "--", remote, cleaned, timeout=30.0)
        return cleaned
