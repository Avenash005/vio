"""Validated terminal execution tool without shell interpolation."""

from __future__ import annotations

import asyncio
import shlex
import shutil
from pathlib import Path

from pydantic import BaseModel, Field

from app.tools.audit import sanitize_audit_value
from app.tools.base import BaseTool
from app.tools.errors import ToolPermissionDeniedError, ToolTimeoutError, ToolValidationError
from app.tools.filesystem import resolve_workspace_path
from app.tools.schemas import ToolExecutionContext

_SHELL_METACHARACTERS = (";", "&&", "||", "|", ">", "<", "`", "$(", "\n", "\r")

_ALLOWED_EXECUTABLES = frozenset(
    {"pytest", "python", "py", "git", "npm", "npx", "node", "ruff", "mypy", "echo"}
)

_ALLOWED_GIT_SUBCOMMANDS = frozenset(
    {"status", "diff", "log", "branch", "show", "rev-parse"}
)

_BLOCKED_EXECUTABLES = frozenset(
    {
        "rm",
        "del",
        "rmdir",
        "erase",
        "format",
        "mkfs",
        "shutdown",
        "reboot",
        "powershell",
        "pwsh",
        "cmd",
        "bash",
        "sh",
        "curl",
        "wget",
        "pip",
        "pip3",
    }
)


def validate_command(command: str) -> list[str]:
    """Parse and validate a terminal command against shell injection and dangerous binaries."""
    stripped = command.strip()
    if not stripped:
        raise ToolValidationError("Command cannot be empty")

    for token in _SHELL_METACHARACTERS:
        if token in stripped:
            raise ToolPermissionDeniedError(
                f"Shell operator '{token}' is not permitted in terminal commands"
            )

    try:
        argv = shlex.split(stripped, posix=True)
    except ValueError as exc:
        raise ToolValidationError(f"Malformed command syntax: {exc}") from exc

    if not argv:
        raise ToolValidationError("Command cannot be empty")

    exe = Path(argv[0]).name.lower().removesuffix(".exe")
    if exe in _BLOCKED_EXECUTABLES:
        raise ToolPermissionDeniedError(f"Executable '{exe}' is blocked by terminal security policy")

    if exe not in _ALLOWED_EXECUTABLES:
        raise ToolPermissionDeniedError(
            f"Executable '{exe}' is not in the permitted development command allowlist"
        )

    if exe in ("python", "py") and len(argv) >= 2 and argv[1] in ("-c", "--command"):
        raise ToolPermissionDeniedError("Inline python -c execution is forbidden")

    if exe == "git":
        sub = argv[1].lower() if len(argv) >= 2 else ""
        if sub not in _ALLOWED_GIT_SUBCOMMANDS:
            raise ToolPermissionDeniedError(
                f"Git subcommand '{sub}' is not permitted in terminal.run (use read-only git tools)"
            )

    return argv


class TerminalRunInput(BaseModel):
    command: str = Field(min_length=1, max_length=500)
    cwd: str = Field(default=".")
    timeout_seconds: float = Field(default=30.0, gt=0.1, le=120.0)


class TerminalRunOutput(BaseModel):
    command: str
    exit_code: int
    passed: bool
    stdout: str
    stderr: str
    truncated: bool


class TerminalRunTool(BaseTool):
    id = "terminal.run"
    name = "Run Validated Terminal Command"
    category = "terminal"
    description = (
        "Execute an allowlisted development/test command without shell interpolation "
        "inside the workspace root."
    )
    input_model = TerminalRunInput
    output_model = TerminalRunOutput
    required_permissions = ("tests:run",)
    default_timeout_seconds = 30.0

    async def run(
        self, validated_input: BaseModel, context: ToolExecutionContext
    ) -> TerminalRunOutput:
        assert isinstance(validated_input, TerminalRunInput)
        argv = validate_command(validated_input.command)
        cwd_path, _ = resolve_workspace_path(Path(context.workspace_root), validated_input.cwd)
        if not cwd_path.exists() or not cwd_path.is_dir():
            raise ToolValidationError(f"Working directory does not exist: '{validated_input.cwd}'")

        resolved_exe = shutil.which(argv[0])
        exec_argv = [resolved_exe, *argv[1:]] if resolved_exe else argv

        proc = await asyncio.create_subprocess_exec(
            *exec_argv,
            cwd=str(cwd_path),
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
        )
        try:
            raw_out, raw_err = await asyncio.wait_for(
                proc.communicate(), timeout=validated_input.timeout_seconds
            )
        except TimeoutError as exc:
            proc.kill()
            await proc.communicate()
            raise ToolTimeoutError(
                f"Command timed out after {validated_input.timeout_seconds}s"
            ) from exc

        max_chars = 8000
        stdout_text = str(sanitize_audit_value(raw_out.decode("utf-8", errors="replace")))
        stderr_text = str(sanitize_audit_value(raw_err.decode("utf-8", errors="replace")))
        truncated = len(stdout_text) > max_chars or len(stderr_text) > max_chars

        exit_code = int(proc.returncode or 0)
        return TerminalRunOutput(
            command=validated_input.command,
            exit_code=exit_code,
            passed=(exit_code == 0),
            stdout=stdout_text[:max_chars],
            stderr=stderr_text[:max_chars],
            truncated=truncated,
        )
