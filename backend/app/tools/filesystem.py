"""Workspace-restricted filesystem tools with agent-scoped write enforcement."""

from __future__ import annotations

import os
from pathlib import Path, PurePosixPath
from typing import Any

from pydantic import BaseModel, Field

from app.tools.base import BaseTool
from app.tools.errors import ToolExecutionError, ToolPermissionDeniedError, ToolValidationError
from app.tools.schemas import ToolExecutionContext

_PROTECTED_PATH_PARTS = frozenset({".git", ".env", "id_rsa", "id_ed25519", ".netrc", ".violet_state"})
_PROTECTED_SUFFIXES = (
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
_WINDOWS_RESERVED_DEVICES = frozenset(
    {
        "con",
        "prn",
        "aux",
        "nul",
        *(f"com{i}" for i in range(1, 10)),
        *(f"lpt{i}" for i in range(1, 10)),
    }
)
_MAX_READ_FILE_BYTES = 5 * 1024 * 1024  # 5 MiB
_MAX_WRITE_FILE_BYTES = 2 * 1024 * 1024  # 2 MiB


def resolve_workspace_path(root: Path, raw_path: str) -> tuple[Path, str]:
    """Resolve raw_path strictly within root, blocking traversal, NTFS ADS/trailing-dot tricks, and sensitive files."""
    cleaned = raw_path.strip().replace("\\", "/")
    if not cleaned:
        raise ToolValidationError("Path cannot be empty")
    if "\x00" in cleaned:
        raise ToolValidationError("Path cannot contain null bytes")
    if cleaned.startswith("/") or (len(cleaned) >= 2 and cleaned[1] == ":"):
        raise ToolValidationError(f"Path must be relative to workspace root: '{raw_path}'")

    posix = PurePosixPath(cleaned)
    if ".." in posix.parts:
        raise ToolValidationError(f"Path traversal ('..') is forbidden: '{raw_path}'")

    for part in posix.parts:
        if ":" in part:
            raise ToolValidationError(f"Alternate data stream or colon in path '{part}' is forbidden")
        if part not in (".", "..") and part != part.rstrip(". "):
            raise ToolValidationError(f"Trailing dot or space in path component '{part}' is forbidden")
        low_part = part.lower()
        stem = low_part.split(".", 1)[0]
        if stem in _WINDOWS_RESERVED_DEVICES and low_part != ".":
            raise ToolValidationError(f"Reserved Windows device name '{part}' is forbidden")
        if low_part in _PROTECTED_PATH_PARTS or low_part.startswith(".env."):
            raise ToolPermissionDeniedError(
                f"Access to protected path component '{part}' is forbidden"
            )
    if posix.name.rstrip(". ").lower().endswith(_PROTECTED_SUFFIXES):
        raise ToolPermissionDeniedError(f"Access to key/certificate file '{posix.name}' is forbidden")

    root_resolved = root.resolve()
    target = (root_resolved / cleaned).resolve()
    if not target.is_relative_to(root_resolved):
        raise ToolValidationError(f"Resolved path escapes workspace root: '{raw_path}'")

    rel_posix = target.relative_to(root_resolved).as_posix()
    for resolved_part in PurePosixPath(rel_posix).parts:
        low_res = resolved_part.lower()
        if low_res in _PROTECTED_PATH_PARTS or low_res.startswith(".env."):
            raise ToolPermissionDeniedError(
                f"Access to protected path component '{resolved_part}' is forbidden"
            )
    if PurePosixPath(rel_posix).name.lower().endswith(_PROTECTED_SUFFIXES):
        raise ToolPermissionDeniedError(
            f"Access to key/certificate file '{PurePosixPath(rel_posix).name}' is forbidden"
        )
    return target, rel_posix


_FRONTEND_ROOT_FILES = frozenset(
    {
        "index.html",
        "package.json",
        "package-lock.json",
        "tsconfig.json",
        "tsconfig.app.json",
        "tsconfig.node.json",
        "vite.config.ts",
        "vite.config.js",
        "vitest.config.ts",
        "vitest.config.js",
        "postcss.config.js",
        "postcss.config.cjs",
        "tailwind.config.js",
        "tailwind.config.ts",
    }
)
_FRONTEND_WORKSPACE_EXTRA_FILES = frozenset({".gitignore", "README.md"})
_BACKEND_WORKSPACE_EXTRA_FILES = frozenset(
    {
        ".gitignore",
        ".env.example",
        "README.md",
        "requirements.txt",
        "pyproject.toml",
        "pytest.ini",
        "main.py",
        "app.py",
        "config.py",
        "models.py",
        "schemas.py",
        "routes.py",
        "__init__.py",
    }
)


def enforce_agent_write_scope(
    permissions: list[str],
    rel_posix: str,
    *,
    in_project_workspace: bool = False,
) -> None:
    """Enforce role-scoped write boundaries (e.g. frontend vs backend vs tests vs docs)."""
    perms = set(permissions)
    if "workspace:write" in perms:
        return
    if "workspace:write_frontend" in perms:
        if (
            rel_posix == "frontend"
            or rel_posix.startswith("frontend/")
            or rel_posix == "src"
            or rel_posix.startswith("src/")
            or rel_posix == "public"
            or rel_posix.startswith("public/")
            or rel_posix in _FRONTEND_ROOT_FILES
            or (in_project_workspace and rel_posix in _FRONTEND_WORKSPACE_EXTRA_FILES)
        ):
            return
    if "workspace:write_backend" in perms and (
        rel_posix == "backend"
        or rel_posix.startswith("backend/")
        or (
            in_project_workspace
            and (
                rel_posix == "app"
                or rel_posix.startswith("app/")
                or rel_posix in _BACKEND_WORKSPACE_EXTRA_FILES
            )
        )
    ):
        return
    if "workspace:write_tests" in perms and (
        rel_posix.startswith("tests/")
        or "/tests/" in f"/{rel_posix}"
        or rel_posix.startswith("test_")
        or "/test_" in f"/{rel_posix}"
        or ".test." in Path(rel_posix).name
        or ".spec." in Path(rel_posix).name
    ):
        return
    if "workspace:write_migrations" in perms and (
        rel_posix.startswith("migrations/")
        or "/migrations/" in f"/{rel_posix}"
        or rel_posix.startswith("db/")
        or (rel_posix.startswith(("db/", "migrations/", "sql/")) and rel_posix.endswith(".sql"))
    ):
        return
    if "docs:write_specs" in perms and (
        rel_posix == "docs"
        or rel_posix.startswith("docs/")
        or (in_project_workspace and rel_posix == "README.md")
    ):
        return

    raise ToolPermissionDeniedError(
        f"Agent permissions {sorted(perms)} do not permit writing '{rel_posix}'"
    )


class ReadFileInput(BaseModel):
    path: str = Field(min_length=1)
    max_lines: int = Field(default=400, ge=1, le=2000)


class ReadFileOutput(BaseModel):
    path: str
    content: str
    line_count: int
    truncated: bool


class ReadFileTool(BaseTool):
    id = "fs.read_file"
    name = "Read Workspace File"
    category = "filesystem"
    description = "Read a UTF-8 text file strictly inside the allowed workspace root."
    input_model = ReadFileInput
    output_model = ReadFileOutput
    required_permissions = ("repo:read",)
    default_timeout_seconds = 10.0

    async def run(
        self, validated_input: BaseModel, context: ToolExecutionContext
    ) -> ReadFileOutput:
        assert isinstance(validated_input, ReadFileInput)
        target, rel = resolve_workspace_path(Path(context.workspace_root), validated_input.path)
        if not target.exists() or not target.is_file():
            raise ToolExecutionError(f"File not found: '{rel}'")
        size_bytes = target.stat().st_size
        if size_bytes > _MAX_READ_FILE_BYTES:
            raise ToolValidationError(
                f"File '{rel}' ({size_bytes} bytes) exceeds max read size limit ({_MAX_READ_FILE_BYTES} bytes)"
            )
        text = target.read_text(encoding="utf-8")
        lines = text.splitlines()
        truncated = len(lines) > validated_input.max_lines
        clipped = "\n".join(lines[: validated_input.max_lines])
        return ReadFileOutput(
            path=rel,
            content=clipped,
            line_count=len(lines),
            truncated=truncated,
        )


class ListDirInput(BaseModel):
    path: str = Field(default=".")
    max_entries: int = Field(default=200, ge=1, le=1000)


class ListDirOutput(BaseModel):
    path: str
    entries: list[dict[str, Any]]
    truncated: bool


class ListDirTool(BaseTool):
    id = "fs.list_dir"
    name = "List Workspace Directory"
    category = "filesystem"
    description = "List files and subdirectories inside the allowed workspace root."
    input_model = ListDirInput
    output_model = ListDirOutput
    required_permissions = ("repo:read",)
    default_timeout_seconds = 10.0

    async def run(
        self, validated_input: BaseModel, context: ToolExecutionContext
    ) -> ListDirOutput:
        assert isinstance(validated_input, ListDirInput)
        target, rel = resolve_workspace_path(Path(context.workspace_root), validated_input.path)
        if not target.exists() or not target.is_dir():
            raise ToolExecutionError(f"Directory not found: '{rel}'")

        items = sorted(target.iterdir(), key=lambda p: (not p.is_dir(), p.name.lower()))
        visible = [
            p
            for p in items
            if p.name.lower() not in _PROTECTED_PATH_PARTS
            and not p.name.lower().startswith(".env.")
            and not p.name.lower().endswith(_PROTECTED_SUFFIXES)
        ]
        truncated = len(visible) > validated_input.max_entries
        entries = [
            {
                "name": p.name,
                "kind": "dir" if p.is_dir() else "file",
                "size_bytes": p.stat().st_size if p.is_file() else None,
            }
            for p in visible[: validated_input.max_entries]
        ]
        return ListDirOutput(path=rel, entries=entries, truncated=truncated)


class WriteFileInput(BaseModel):
    path: str = Field(min_length=1, max_length=500)
    content: str = Field(max_length=_MAX_WRITE_FILE_BYTES)
    create_parents: bool = True


class WriteFileOutput(BaseModel):
    path: str
    bytes_written: int


class WriteFileTool(BaseTool):
    id = "fs.write_file"
    name = "Write Workspace File"
    category = "filesystem"
    description = "Write a file inside the agent's permitted workspace scope."
    input_model = WriteFileInput
    output_model = WriteFileOutput
    required_permissions = ("workspace:write",)
    default_timeout_seconds = 10.0

    async def run(
        self, validated_input: BaseModel, context: ToolExecutionContext
    ) -> WriteFileOutput:
        assert isinstance(validated_input, WriteFileInput)
        target, rel = resolve_workspace_path(Path(context.workspace_root), validated_input.path)
        in_ws = bool(context.project_id) or (
            Path(context.workspace_root).resolve() != Path(context.repo_root).resolve()
        )
        enforce_agent_write_scope(context.agent_permissions, rel, in_project_workspace=in_ws)
        encoded = validated_input.content.encode("utf-8")
        if len(encoded) > _MAX_WRITE_FILE_BYTES:
            raise ToolValidationError(
                f"Write content ({len(encoded)} bytes) exceeds max file write limit ({_MAX_WRITE_FILE_BYTES} bytes)"
            )
        if validated_input.create_parents:
            target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(encoded)
        return WriteFileOutput(path=rel, bytes_written=len(encoded))


class DeleteFileInput(BaseModel):
    path: str = Field(min_length=1)


class DeleteFileOutput(BaseModel):
    path: str
    deleted: bool


class DeleteFileTool(BaseTool):
    id = "fs.delete_file"
    name = "Delete Workspace File"
    category = "filesystem"
    description = "Delete a file inside the workspace (destructive; requires explicit approval)."
    input_model = DeleteFileInput
    output_model = DeleteFileOutput
    required_permissions = ("workspace:write",)
    destructive = True
    requires_approval = True
    approval_action = "delete_files"
    default_timeout_seconds = 10.0

    async def run(
        self, validated_input: BaseModel, context: ToolExecutionContext
    ) -> DeleteFileOutput:
        assert isinstance(validated_input, DeleteFileInput)
        target, rel = resolve_workspace_path(Path(context.workspace_root), validated_input.path)
        in_ws = bool(context.project_id) or (
            Path(context.workspace_root).resolve() != Path(context.repo_root).resolve()
        )
        enforce_agent_write_scope(context.agent_permissions, rel, in_project_workspace=in_ws)
        if not target.exists() or not target.is_file():
            raise ToolExecutionError(f"File not found: '{rel}'")
        target.unlink()
        return DeleteFileOutput(path=rel, deleted=True)
