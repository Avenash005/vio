"""Validated terminal execution tool without shell interpolation."""

from __future__ import annotations

import asyncio
import os
import shlex
import shutil
from dataclasses import dataclass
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

_SENSITIVE_ENV_SUBSTRINGS = ("API_KEY", "SECRET", "TOKEN", "PASSWORD", "DATABASE_URL", "PRIVATE_KEY")


def _safe_subprocess_env() -> dict[str, str]:
    """Strip host API keys and secrets before spawning terminal subprocesses."""
    return {
        k: v
        for k, v in os.environ.items()
        if not any(s in k.upper() for s in _SENSITIVE_ENV_SUBSTRINGS)
    }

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


_MUTATING_RUFF_FLAGS = ("--fix", "--unsafe-fixes", "--fix-only", "--add-noqa", "-o", "--output-file")


def _validate_ruff_args(lowered_ruff_args: list[str]) -> None:
    if any(a == f or a.startswith(f"{f}=") for a in lowered_ruff_args for f in _MUTATING_RUFF_FLAGS):
        raise ToolPermissionDeniedError("Mutating or output-writing ruff flags are forbidden")
    if lowered_ruff_args and lowered_ruff_args[0] == "format" and not (
        "--check" in lowered_ruff_args or "--diff" in lowered_ruff_args
    ):
        raise ToolPermissionDeniedError("ruff format requires --check or --diff")


def _extract_python_module_invocation(lowered_args: list[str]) -> tuple[str | None, list[str], bool]:
    """Scan Python interpreter flags before script/module. Returns (module_name, mod_args, has_inline_c)."""
    i = 0
    while i < len(lowered_args):
        tok = lowered_args[i]
        if tok == "--":
            break
        if not tok.startswith("-") or tok == "-":
            break
        if tok == "--command" or tok.startswith("--command="):
            return None, [], True
        if tok == "-c" or (tok.startswith("-c") and len(tok) > 2):
            return None, [], True
        if tok == "-m":
            mod = lowered_args[i + 1] if i + 1 < len(lowered_args) else ""
            return mod, lowered_args[i + 2 :], False
        if tok.startswith("-m") and len(tok) > 2:
            return tok[2:], lowered_args[i + 1 :], False
        if not tok.startswith("--") and tok.startswith("-") and tok not in ("-w", "-x"):
            flags = tok[1:]
            if "c" in flags:
                return None, [], True
            if "m" in flags:
                after_m = flags.split("m", 1)[1]
                if after_m:
                    return after_m, lowered_args[i + 1 :], False
                mod = lowered_args[i + 1] if i + 1 < len(lowered_args) else ""
                return mod, lowered_args[i + 2 :], False
        if tok in ("-w", "--check-hash-based-pycs"):
            i += 2
            continue
        i += 1
    return None, [], False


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
        # Preserve Windows path backslashes when splitting commands on Windows.
        argv = shlex.split(stripped, posix=(os.name != "nt"))
    except ValueError as exc:
        raise ToolValidationError(f"Malformed command syntax: {exc}") from exc
    if os.name == "nt":
        argv = [arg[1:-1] if len(arg) >= 2 and arg[0] == arg[-1] and arg[0] in ('"', "'") else arg for arg in argv]

    if not argv:
        raise ToolValidationError("Command cannot be empty")

    raw_cmd_bin = argv[0]
    exe = Path(raw_cmd_bin).name.lower().removesuffix(".exe")
    if exe in _BLOCKED_EXECUTABLES:
        raise ToolPermissionDeniedError(f"Executable '{exe}' is blocked by terminal security policy")

    if exe not in _ALLOWED_EXECUTABLES:
        raise ToolPermissionDeniedError(
            f"Executable '{exe}' is not in the permitted development command allowlist"
        )

    if any(sep in raw_cmd_bin for sep in ("/", "\\", ":")):
        import sys as _sys

        try:
            is_trusted_python = (
                exe in ("python", "py")
                and Path(raw_cmd_bin).resolve() == Path(_sys.executable).resolve()
            )
        except OSError:
            is_trusted_python = False
        if not is_trusted_python:
            raise ToolPermissionDeniedError(
                f"Path-prefixed executable '{raw_cmd_bin}' is not permitted; use allowlisted binary name"
            )

    lowered_args = [a.lower() for a in argv[1:]]
    if exe in ("python", "py"):
        mod, mod_args, has_inline_c = _extract_python_module_invocation(lowered_args)
        if has_inline_c:
            raise ToolPermissionDeniedError("Inline python -c execution is forbidden")
        if mod is not None:
            if mod not in {"pytest", "unittest", "mypy", "ruff", "py_compile", "json.tool"}:
                raise ToolPermissionDeniedError(
                    f"Module 'python -m {mod}' is not in the safe Python module allowlist"
                )
            if mod == "ruff":
                _validate_ruff_args(mod_args)

    if exe == "node":
        if any(
            a in ("-e", "--eval", "-p", "--print", "-r", "--require", "--import", "--loader", "--experimental-loader")
            or a.startswith(("--eval=", "--print=", "--require=", "--import=", "--loader=", "--experimental-loader="))
            for a in lowered_args
        ):
            raise ToolPermissionDeniedError("Inline or preloaded node execution (-e/-r/--import) is forbidden")

    if exe == "npm":
        sub_npm = lowered_args[0] if lowered_args else ""
        if sub_npm not in {"--version", "-v", "--help", "help", "test", "t", "run"}:
            raise ToolPermissionDeniedError(
                f"npm subcommand '{sub_npm}' is not permitted in terminal.run"
            )
        if sub_npm == "run":
            script = lowered_args[1] if len(lowered_args) >= 2 else ""
            if script not in _SAFE_NPM_RUN_SCRIPTS:
                raise ToolPermissionDeniedError(
                    f"npm run script '{script}' is not in the safe check script allowlist"
                )

    if exe == "npx" and any(
        a in ("-y", "--yes", "-p", "--package") or a.startswith("--package=")
        for a in lowered_args
    ):
        raise ToolPermissionDeniedError("Unattended or arbitrary package download via npx is forbidden")

    if exe == "ruff":
        _validate_ruff_args(lowered_args)

    if exe == "git":
        sub = argv[1].lower() if len(argv) >= 2 else ""
        if sub not in _ALLOWED_GIT_SUBCOMMANDS:
            raise ToolPermissionDeniedError(
                f"Git subcommand '{sub}' is not permitted in terminal.run (use read-only git tools)"
            )
        if any(
            a == "--output" or a.startswith(("--output=", "--exec-path=", "--git-dir=", "--work-tree="))
            for a in lowered_args[1:]
        ):
            raise ToolPermissionDeniedError("File-writing or repository-override git flags are forbidden")

    return argv


_SAFE_NPM_RUN_SCRIPTS = frozenset({"test", "lint", "typecheck", "check", "test:unit", "test:run"})
_SAFE_PYTHON_MODULES = frozenset({"pytest", "unittest", "mypy"})
_MUTATING_GIT_BRANCH_FLAGS = frozenset(
    {
        "-d",
        "-m",
        "-c",
        "--delete",
        "--move",
        "--copy",
        "--set-upstream-to",
        "--unset-upstream",
        "--edit-description",
        "--track",
        "--no-track",
    }
)
_SAFE_GIT_BRANCH_FLAGS = frozenset(
    {
        "--list",
        "-l",
        "-a",
        "--all",
        "-r",
        "--remotes",
        "-v",
        "-vv",
        "--verbose",
        "--show-current",
        "--contains",
        "--no-contains",
        "--merged",
        "--no-merged",
    }
)


@dataclass(frozen=True)
class TerminalCommandClassification:
    """Safety/idempotency classification for an allowlisted terminal.run command."""

    executable: str
    safe_idempotent: bool
    reason: str


def _classify_ruff_args(args: list[str]) -> tuple[bool, str]:
    lower = [a.lower() for a in args]
    if not lower or lower in (["--version"], ["-v"], ["--help"], ["-h"]):
        return True, "Read-only ruff metadata check"
    sub = lower[0]
    if sub == "format":
        if "--check" in lower or "--diff" in lower:
            return True, "Read-only ruff format check"
        return False, "ruff format modifies workspace files"
    if sub == "check" or not sub.startswith("-"):
        mutating_flags = ("--fix", "--unsafe-fixes", "--fix-only", "--add-noqa", "-o", "--output-file")
        if any(a == f or a.startswith(f"{f}=") for a in lower for f in mutating_flags):
            return False, "ruff check with auto-fix/output flags mutates workspace files"
        return True, "Read-only ruff check"
    return False, f"Unclassified ruff subcommand '{sub}'"


def classify_terminal_command(command: str) -> TerminalCommandClassification:
    """Classify a terminal command as demonstrably safe/idempotent vs uncertain on crash."""
    try:
        argv = validate_command(command)
    except Exception as exc:
        return TerminalCommandClassification(
            executable="",
            safe_idempotent=False,
            reason=f"Command cannot be verified as safe/idempotent: {exc}",
        )

    exe = Path(argv[0]).name.lower().removesuffix(".exe")
    args = argv[1:]
    lower = [a.lower() for a in args]

    if exe == "echo":
        return TerminalCommandClassification(exe, True, "Read-only echo output without redirection")

    if exe == "pytest":
        return TerminalCommandClassification(exe, True, "Idempotent pytest verification run")

    if exe == "mypy":
        return TerminalCommandClassification(exe, True, "Read-only mypy type check")

    if exe == "git":
        sub = lower[0] if lower else ""
        if any(a == "--output" or a.startswith("--output=") for a in lower[1:]):
            return TerminalCommandClassification(exe, False, f"git {sub} --output writes a file")
        if sub in {"status", "log", "show", "rev-parse", "diff"}:
            return TerminalCommandClassification(exe, True, f"Read-only git {sub}")
        if sub == "branch":
            branch_args = args[1:]
            branch_lower = lower[1:]
            if any(a.lower() in _MUTATING_GIT_BRANCH_FLAGS or a in ("-D", "-M", "-C") for a in branch_args):
                return TerminalCommandClassification(exe, False, "git branch mutation flag detected")
            positional = [a for a in branch_lower if not a.startswith("-")]
            if positional and not any(a in ("--contains", "--no-contains", "--merged", "--no-merged", "--list", "-l") for a in branch_lower):
                return TerminalCommandClassification(exe, False, "git branch may create a branch")
            if all(
                (not a.startswith("-")) or a in _SAFE_GIT_BRANCH_FLAGS
                for a in branch_lower
            ):
                return TerminalCommandClassification(exe, True, "Read-only git branch listing")
            return TerminalCommandClassification(exe, False, "Unclassified git branch flags")
        return TerminalCommandClassification(exe, False, f"Non-idempotent git subcommand '{sub}'")

    if exe == "ruff":
        safe, reason = _classify_ruff_args(args)
        return TerminalCommandClassification(exe, safe, reason)

    if exe in ("python", "py"):
        if args in (["--version"], ["-V"], ["--help"], ["-h"]):
            return TerminalCommandClassification(exe, True, "Read-only python version/help check")
        # Require -m to precede any positional script path (preventing 'python evil.py -m pytest' bypass)
        mod, mod_args, _ = _extract_python_module_invocation(lower)
        if mod is not None:
            if mod in _SAFE_PYTHON_MODULES:
                return TerminalCommandClassification(exe, True, f"Idempotent python -m {mod} run")
            if mod == "ruff":
                safe, reason = _classify_ruff_args(mod_args)
                return TerminalCommandClassification(exe, safe, reason)
        return TerminalCommandClassification(
            exe, False, "Arbitrary Python script/module execution may have side effects"
        )

    if exe == "npm":
        if lower in (["--version"], ["-v"], ["--help"], ["help"]):
            return TerminalCommandClassification(exe, True, "Read-only npm metadata check")
        if lower and lower[0] in ("test", "t"):
            return TerminalCommandClassification(exe, True, "Idempotent npm test run")
        if len(lower) >= 2 and lower[0] == "run" and lower[1] in _SAFE_NPM_RUN_SCRIPTS:
            return TerminalCommandClassification(exe, True, f"Idempotent npm run {lower[1]} check")
        return TerminalCommandClassification(
            exe, False, "npm command may mutate packages, build artifacts, or external registries"
        )

    if exe == "node":
        has_preload = any(
            a in ("-r", "--require", "--import", "--loader", "--experimental-loader", "-e", "--eval", "-p", "--print")
            or a.startswith(("--require=", "--import=", "--loader=", "--experimental-loader=", "--eval=", "--print="))
            for a in lower
        )
        if not has_preload and (
            lower in (["--version"], ["-v"])
            or (lower and lower[0] in ("--check", "-c") and len(lower) >= 2)
        ):
            return TerminalCommandClassification(exe, True, "Read-only node syntax/version check")
        return TerminalCommandClassification(
            exe, False, "Arbitrary or preloaded Node.js execution may have side effects"
        )

    if exe == "npx":
        return TerminalCommandClassification(
            exe, False, "npx package execution may produce external or filesystem side effects"
        )

    return TerminalCommandClassification(
        exe, False, f"Command '{exe}' is not classified as demonstrably safe/idempotent"
    )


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
        if resolved_exe is None:
            raise ToolValidationError(f"Executable '{argv[0]}' not found on system PATH")
        resolved_exe_path = Path(resolved_exe).resolve()
        ws_resolved = Path(context.workspace_root).resolve()
        # Block binaries planted inside the workspace or cwd (Windows cwd search precedence)
        if resolved_exe_path.is_relative_to(cwd_path.resolve()) or resolved_exe_path.is_relative_to(ws_resolved):
            raise ToolPermissionDeniedError(
                f"Executing workspace-local binary '{argv[0]}' is forbidden"
            )
        exec_argv = [str(resolved_exe_path), *argv[1:]]

        proc = await asyncio.create_subprocess_exec(
            *exec_argv,
            cwd=str(cwd_path),
            env=_safe_subprocess_env(),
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
        except asyncio.CancelledError:
            proc.kill()
            await proc.communicate()
            raise

        max_chars = 8000
        stdout_text = str(sanitize_audit_value(raw_out.decode("utf-8", errors="replace")))
        stderr_text = str(sanitize_audit_value(raw_err.decode("utf-8", errors="replace")))
        truncated = len(stdout_text) > max_chars or len(stderr_text) > max_chars

        exit_code = int(proc.returncode if proc.returncode is not None else -1)
        return TerminalRunOutput(
            command=validated_input.command,
            exit_code=exit_code,
            passed=(exit_code == 0),
            stdout=stdout_text[:max_chars],
            stderr=stderr_text[:max_chars],
            truncated=truncated,
        )
