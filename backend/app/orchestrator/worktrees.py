"""Isolated Git worktrees and file-path lock manager for parallel agent execution."""

from __future__ import annotations

import asyncio
import os
import re
import shutil
import stat
import subprocess
from datetime import datetime, timezone
from pathlib import Path, PurePosixPath
from uuid import uuid4

from app.orchestrator.schemas import WorktreeInfo

_SAFE_PROJECT_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,63}$")


def validate_project_id(project_id: str) -> str:
    cleaned = project_id.strip()
    if not cleaned or ".." in cleaned or not _SAFE_PROJECT_ID_RE.match(cleaned):
        raise ValueError(f"Invalid project_id '{project_id}'")
    return cleaned


class FileConflictError(RuntimeError):
    """Raised when a task attempts to lock paths already owned by another active task."""


def normalize_target_path(raw_path: str) -> str:
    """Normalize a repository-relative target path and reject traversal attempts."""
    cleaned = raw_path.strip().replace("\\", "/")
    if not cleaned:
        raise ValueError("Target path cannot be empty")
    if cleaned.startswith("/") or (len(cleaned) >= 2 and cleaned[1] == ":"):
        raise ValueError(f"Target path must be repository-relative: '{raw_path}'")
    posix = PurePosixPath(cleaned)
    if ".." in posix.parts:
        raise ValueError(f"Path traversal not allowed in target path: '{raw_path}'")
    normalized = str(posix).strip("/")
    return normalized or "."


def paths_overlap(a: str, b: str) -> bool:
    """Return True if two normalized relative paths are identical or one contains the other."""
    if os.name == "nt":
        a = a.lower()
        b = b.lower()
    if a == "." or b == "." or a == b:
        return True
    return a.startswith(f"{b}/") or b.startswith(f"{a}/")


class WorktreeManager:
    """Coordinates isolated Git worktrees, persistent project workspaces, and exclusive path locks."""

    def __init__(self, repo_root: Path, workspace_dir: Path) -> None:
        self._repo_root = repo_root.resolve()
        self._workspace_dir = workspace_dir.resolve()
        self._lock = asyncio.Lock()
        self._active_worktrees: dict[str, WorktreeInfo] = {}
        self._project_workspaces: dict[str, WorktreeInfo] = {}
        self._locked_paths_by_task: dict[str, list[str]] = {}

    async def has_conflict(
        self, target_paths: list[str], *, project_id: str | None = None, create_worktree: bool = False
    ) -> str | None:
        """Check whether any target path or shared persistent project workspace conflicts."""
        async with self._lock:
            if project_id is not None and create_worktree and not target_paths:
                for active in self._active_worktrees.values():
                    if active.project_id == project_id:
                        return (
                            f"Project workspace '{project_id}' is currently in use by task '{active.task_id}'"
                        )
            if not target_paths:
                return None
            normalized = [normalize_target_path(p) for p in target_paths]
            return self._find_conflict_unlocked(normalized)

    def _find_conflict_unlocked(self, normalized: list[str]) -> str | None:
        for other_task_id, existing_paths in self._locked_paths_by_task.items():
            for existing in existing_paths:
                for candidate in normalized:
                    if paths_overlap(candidate, existing):
                        return (
                            f"Path '{candidate}' conflicts with '{existing}' "
                            f"locked by active task '{other_task_id}'"
                        )
        return None

    async def acquire(
        self,
        *,
        task_id: str,
        agent_id: str,
        target_paths: list[str],
        create_worktree: bool,
        project_id: str | None = None,
        project_repo_root: Path | None = None,
    ) -> WorktreeInfo | None:
        """Acquire exclusive path locks and optionally provision an isolated or persistent project workspace."""
        normalized = [normalize_target_path(p) for p in target_paths]
        base_repo = (project_repo_root or self._repo_root).resolve()

        async with self._lock:
            conflict = self._find_conflict_unlocked(normalized)
            if conflict is not None:
                raise FileConflictError(conflict)
            if normalized:
                self._locked_paths_by_task[task_id] = normalized

            if not create_worktree:
                return None

            if project_id is not None:
                safe_pid = validate_project_id(project_id)
                for active in self._active_worktrees.values():
                    if active.project_id == safe_pid and not normalized:
                        self._locked_paths_by_task.pop(task_id, None)
                        raise FileConflictError(
                            f"Project workspace '{safe_pid}' is currently locked by active task '{active.task_id}'"
                        )
                existing_proj = self._project_workspaces.get(safe_pid)
                if existing_proj is not None and Path(existing_proj.path).exists():
                    info = existing_proj.model_copy(
                        update={
                            "task_id": task_id,
                            "agent_id": agent_id,
                            "locked_paths": normalized,
                        }
                    )
                    self._active_worktrees[task_id] = info
                    return info

                self._workspace_dir.mkdir(parents=True, exist_ok=True)
                projects_dir = (self._workspace_dir / "projects").resolve()
                projects_dir.mkdir(parents=True, exist_ok=True)
                worktree_path = (projects_dir / safe_pid).resolve()
                if not worktree_path.is_relative_to(projects_dir):
                    raise ValueError(f"Project workspace path escapes projects dir: '{safe_pid}'")
                branch_name = f"violet/proj-{safe_pid}"

                try:
                    created_git = await asyncio.to_thread(
                        self._provision_git_or_dir,
                        worktree_path,
                        branch_name,
                        repo_root=base_repo,
                        preserve_existing=True,
                    )
                except Exception:
                    self._locked_paths_by_task.pop(task_id, None)
                    raise

                info = WorktreeInfo(
                    task_id=task_id,
                    agent_id=agent_id,
                    project_id=safe_pid,
                    persistent=True,
                    path=str(worktree_path),
                    branch=branch_name if created_git else None,
                    mode="git_worktree" if created_git else "isolated_dir",
                    locked_paths=normalized,
                    created_at_utc=datetime.now(timezone.utc).isoformat(),
                )
                self._project_workspaces[safe_pid] = info
                self._active_worktrees[task_id] = info
                return info

            self._workspace_dir.mkdir(parents=True, exist_ok=True)
            worktree_path = self._workspace_dir / f"wt-{task_id}"
            branch_name = f"violet/{task_id}"

            try:
                created_git = await asyncio.to_thread(
                    self._provision_git_or_dir,
                    worktree_path,
                    branch_name,
                    repo_root=base_repo,
                    preserve_existing=worktree_path.exists(),
                )
            except Exception:
                self._locked_paths_by_task.pop(task_id, None)
                raise

            info = WorktreeInfo(
                task_id=task_id,
                agent_id=agent_id,
                project_id=None,
                persistent=False,
                path=str(worktree_path),
                branch=branch_name if created_git else None,
                mode="git_worktree" if created_git else "isolated_dir",
                locked_paths=normalized,
                created_at_utc=datetime.now(timezone.utc).isoformat(),
            )
            self._active_worktrees[task_id] = info
            return info

    def _provision_git_or_dir(
        self,
        worktree_path: Path,
        branch_name: str,
        *,
        repo_root: Path | None = None,
        preserve_existing: bool = False,
    ) -> bool:
        """Create a real git worktree when HEAD exists; otherwise create an isolated dir."""
        target_repo = (repo_root or self._repo_root).resolve()
        if preserve_existing and worktree_path.exists():
            return (worktree_path / ".git").exists()
        if worktree_path.exists():
            shutil.rmtree(worktree_path, ignore_errors=True)

        git_exe = shutil.which("git")
        if git_exe is not None and self._repo_has_head(git_exe, target_repo):
            result = subprocess.run(
                [
                    git_exe,
                    "-C",
                    str(target_repo),
                    "worktree",
                    "add",
                    "-b",
                    branch_name,
                    str(worktree_path),
                    "HEAD",
                ],
                capture_output=True,
                text=True,
                timeout=15.0,
                check=False,
            )
            if result.returncode == 0:
                return True
            if "already exists" in (result.stderr or "").lower():
                alt_branch = f"{branch_name}-{uuid4().hex[:6]}"
                retry_res = subprocess.run(
                    [
                        git_exe,
                        "-C",
                        str(target_repo),
                        "worktree",
                        "add",
                        "-b",
                        alt_branch,
                        str(worktree_path),
                        "HEAD",
                    ],
                    capture_output=True,
                    text=True,
                    timeout=15.0,
                    check=False,
                )
                if retry_res.returncode == 0:
                    return True

        worktree_path.mkdir(parents=True, exist_ok=True)
        return False

    def _repo_has_head(self, git_exe: str, repo_root: Path | None = None) -> bool:
        target_repo = (repo_root or self._repo_root).resolve()
        # Require target_repo itself to be the git repository root so parent OS folders (e.g. $HOME/.git) are never picked up
        if not (target_repo / ".git").exists():
            top = subprocess.run(
                [git_exe, "-C", str(target_repo), "rev-parse", "--show-toplevel"],
                capture_output=True,
                text=True,
                timeout=5.0,
                check=False,
            )
            if top.returncode != 0:
                return False
            if Path(top.stdout.strip()).resolve() != target_repo:
                return False
        probe = subprocess.run(
            [git_exe, "-C", str(target_repo), "rev-parse", "--verify", "HEAD"],
            capture_output=True,
            text=True,
            timeout=5.0,
            check=False,
        )
        return probe.returncode == 0

    async def release(self, task_id: str, *, cleanup_directory: bool = True) -> None:
        """Release path locks and optionally clean up non-persistent task worktrees."""
        async with self._lock:
            self._locked_paths_by_task.pop(task_id, None)
            info = self._active_worktrees.pop(task_id, None)

        if info is not None and cleanup_directory and not info.persistent:
            await asyncio.to_thread(self._cleanup_worktree_fs, info)

    async def get_project_workspace(self, project_id: str) -> WorktreeInfo | None:
        async with self._lock:
            info = self._project_workspaces.get(project_id)
            return info.model_copy() if info is not None else None

    async def list_project_workspaces(self) -> list[WorktreeInfo]:
        async with self._lock:
            return [w.model_copy() for w in self._project_workspaces.values()]

    async def cleanup_project_workspace(
        self, project_id: str, *, project_repo_root: Path | None = None
    ) -> bool:
        """Explicitly remove a persistent project workspace upon project completion or cancellation."""
        safe_pid = validate_project_id(project_id)
        async with self._lock:
            info = self._project_workspaces.pop(safe_pid, None)
            for tid, wt in list(self._active_worktrees.items()):
                if wt.project_id == safe_pid:
                    self._active_worktrees.pop(tid, None)
                    self._locked_paths_by_task.pop(tid, None)

        if info is None:
            projects_dir = (self._workspace_dir / "projects").resolve()
            candidate = (projects_dir / safe_pid).resolve()
            if not candidate.is_relative_to(projects_dir) or not candidate.exists():
                return False
            info = WorktreeInfo(
                task_id=f"cleanup-{safe_pid}",
                agent_id="orchestrator",
                project_id=safe_pid,
                persistent=True,
                path=str(candidate),
                branch=f"violet/proj-{safe_pid}",
                mode="git_worktree" if (candidate / ".git").exists() else "isolated_dir",
                created_at_utc=datetime.now(timezone.utc).isoformat(),
            )

        await asyncio.to_thread(self._cleanup_worktree_fs, info, repo_root=project_repo_root)
        return True

    async def cleanup_orphaned_worktrees(self, active_task_ids: set[str]) -> int:
        """Remove orphaned non-persistent wt-* directories left behind by prior crashes."""
        if not self._workspace_dir.exists():
            return 0
        removed = 0
        for child in list(self._workspace_dir.iterdir()):
            if not child.is_dir() or not child.name.startswith("wt-"):
                continue
            tid = child.name[3:]
            if tid in active_task_ids:
                continue
            info = WorktreeInfo(
                task_id=tid,
                agent_id="orchestrator",
                project_id=None,
                persistent=False,
                path=str(child),
                branch=f"violet/{tid}",
                mode="git_worktree" if (child / ".git").exists() else "isolated_dir",
                created_at_utc=datetime.now(timezone.utc).isoformat(),
            )
            await asyncio.to_thread(self._cleanup_worktree_fs, info)
            removed += 1
        return removed

    def _cleanup_worktree_fs(
        self, info: WorktreeInfo, *, repo_root: Path | None = None
    ) -> None:
        target_repo = (repo_root or self._repo_root).resolve()
        wt_path = Path(info.path)
        git_exe = shutil.which("git")
        if info.mode == "git_worktree" and git_exe is not None:
            subprocess.run(
                [
                    git_exe,
                    "-C",
                    str(target_repo),
                    "worktree",
                    "remove",
                    "--force",
                    str(wt_path),
                ],
                capture_output=True,
                text=True,
                timeout=10.0,
                check=False,
            )
            if info.branch:
                subprocess.run(
                    [git_exe, "-C", str(target_repo), "branch", "-D", info.branch],
                    capture_output=True,
                    text=True,
                    timeout=5.0,
                    check=False,
                )
        if wt_path.exists():
            def _handle_remove_readonly(func: object, path: str, _exc: BaseException) -> None:
                try:
                    os.chmod(path, stat.S_IWRITE)
                    if callable(func):
                        func(path)
                except OSError:
                    pass

            shutil.rmtree(wt_path, onexc=_handle_remove_readonly)

    async def list_worktrees(self) -> list[WorktreeInfo]:
        async with self._lock:
            return [w.model_copy() for w in self._active_worktrees.values()]

    @property
    def active_count(self) -> int:
        return len(self._active_worktrees)
