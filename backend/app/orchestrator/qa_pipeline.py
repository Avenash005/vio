"""Independent automated Quality Assurance & acceptance verification pipeline."""

from __future__ import annotations

import asyncio
import json
import re
import shutil
import sys
import time
from pathlib import Path
from typing import Any

from pydantic import BaseModel, Field

from app.orchestrator.schemas import TaskRecord

_SECRET_LEAK_RE = re.compile(
    r"(sk-[A-Za-z0-9_\-]{16,}|gh[pousr]_[A-Za-z0-9_]{16,}|github_pat_[A-Za-z0-9_]{16,}|AIza[0-9A-Za-z\-_]{20,}|-----BEGIN [A-Z ]+ PRIVATE KEY-----)"
)


class QAReport(BaseModel):
    """Structured independent QA verification report."""

    task_id: str
    project_id: str | None = None
    passed: bool
    passed_checks: list[str] = Field(default_factory=list)
    failed_checks: list[str] = Field(default_factory=list)
    warnings: list[str] = Field(default_factory=list)
    evidence: dict[str, Any] = Field(default_factory=dict)
    suggested_corrections: list[str] = Field(default_factory=list)
    commands_run: list[str] = Field(default_factory=list)
    responsible_agent_id: str | None = None
    summary: str = ""
    duration_ms: float = 0.0


class QAPipeline:
    """Independently verifies files, content, tests, syntax/types, builds, and security hygiene."""

    def __init__(self, *, command_store: Any | None = None) -> None:
        self._command_store = command_store

    def set_command_store(self, command_store: Any) -> None:
        self._command_store = command_store

    @staticmethod
    async def _run_cmd(argv: list[str], cwd: Path, timeout_seconds: float = 30.0) -> tuple[int, str, str]:
        from app.tools.audit import _redact_string
        from app.tools.terminal import _safe_subprocess_env

        exe = shutil.which(argv[0])
        if exe is None:
            return 127, "", f"Executable '{argv[0]}' not found"
        proc = await asyncio.create_subprocess_exec(
            exe,
            *argv[1:],
            cwd=str(cwd),
            env=_safe_subprocess_env(),
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
        )
        try:
            out_b, err_b = await asyncio.wait_for(proc.communicate(), timeout=timeout_seconds)
        except TimeoutError:
            proc.kill()
            await proc.communicate()
            return 124, "", f"Command timed out after {timeout_seconds}s"
        except asyncio.CancelledError:
            proc.kill()
            await proc.communicate()
            raise
        return (
            int(proc.returncode or 0),
            _redact_string(out_b.decode("utf-8", errors="replace")[:4000]),
            _redact_string(err_b.decode("utf-8", errors="replace")[:4000]),
        )

    async def verify_workspace(
        self,
        task: TaskRecord,
        workspace_root: Path | None,
        *,
        modified_files: list[str] | None = None,
        run_project_checks: bool = True,
    ) -> QAReport:
        """Execute independent verification checks against the task workspace."""
        start = time.perf_counter()
        passed_checks: list[str] = []
        failed_checks: list[str] = []
        warnings: list[str] = []
        suggested_corrections: list[str] = []
        commands_run: list[str] = []
        evidence: dict[str, Any] = {
            "workspace_root": str(workspace_root) if workspace_root else None,
            "modified_files": list(modified_files or []),
            "verified_files": [],
        }

        ws = workspace_root.resolve() if workspace_root is not None else None
        if ws is None or not ws.exists():
            if task.expected_outputs or task.expected_content:
                failed_checks.append("Workspace directory does not exist to verify expected outputs")
                suggested_corrections.append("Ensure an isolated workspace is provisioned before running development work.")
        else:
            # 1. Verify expected_outputs exist
            for rel_path in task.expected_outputs:
                target = (ws / rel_path).resolve()
                if not target.is_relative_to(ws):
                    failed_checks.append(f"Expected output '{rel_path}' escapes workspace boundary")
                    continue
                if target.exists() and target.is_file():
                    passed_checks.append(f"file_exists:{rel_path}")
                    evidence["verified_files"].append(rel_path)
                else:
                    failed_checks.append(f"Expected file missing: '{rel_path}'")
                    suggested_corrections.append(f"Create file '{rel_path}' inside the task workspace.")

            # 2. Verify expected_content assertions
            for rel_path, expected_substr in task.expected_content.items():
                target = (ws / rel_path).resolve()
                if not target.is_relative_to(ws) or not target.exists() or not target.is_file():
                    failed_checks.append(f"Cannot verify content of missing file '{rel_path}'")
                    suggested_corrections.append(f"Create '{rel_path}' containing: {expected_substr}")
                    continue
                actual = target.read_text(encoding="utf-8", errors="replace")
                if expected_substr in actual:
                    passed_checks.append(f"content_match:{rel_path}")
                    evidence[f"content:{rel_path}"] = actual[:500]
                else:
                    failed_checks.append(
                        f"Content mismatch in '{rel_path}': expected '{expected_substr}', found '{actual[:200]}'"
                    )
                    suggested_corrections.append(
                        f"Update '{rel_path}' so it contains exact text: {expected_substr}"
                    )

            # 3. Verify modified_files exist and scan for secrets / static security risks
            files_to_scan = list(dict.fromkeys([*(modified_files or []), *task.expected_outputs, *task.expected_content.keys()]))
            for rel_path in files_to_scan:
                target = (ws / rel_path).resolve()
                if not target.is_relative_to(ws) or not target.exists() or not target.is_file():
                    continue
                low_name = target.name.rstrip(". ").split(":", 1)[0].lower()
                if low_name == ".env" or low_name.startswith(".env."):
                    failed_checks.append(f"Sensitive environment file created in workspace: '{rel_path}'")
                    suggested_corrections.append(f"Remove '{rel_path}' and keep secrets in environment variables only.")
                    continue
                text = target.read_text(encoding="utf-8", errors="replace")
                if _SECRET_LEAK_RE.search(text):
                    failed_checks.append(f"Potential secret/API key detected in '{rel_path}'")
                    suggested_corrections.append(f"Remove hardcoded secret pattern from '{rel_path}'.")
                else:
                    passed_checks.append(f"security_scan:{rel_path}")

            # 4. Syntax / test checks in workspace when applicable and not already failing core checks
            if run_project_checks:
                py_files: list[Path] = []
                for f in files_to_scan:
                    if not f.endswith(".py"):
                        continue
                    candidate_py = (ws / f).resolve()
                    if candidate_py.is_relative_to(ws) and candidate_py.exists() and candidate_py.is_file():
                        py_files.append(candidate_py)
                if py_files:
                    py_exe = shutil.which("python") or shutil.which("py")
                    if py_exe:
                        cmd = [py_exe, "-m", "py_compile", *(str(p) for p in py_files[:20])]
                        commands_run.append("python -m py_compile ...")
                        code, out, err = await self._run_cmd(cmd, ws, timeout_seconds=20.0)
                        if code == 0:
                            passed_checks.append("python_syntax_compile")
                        else:
                            failed_checks.append(f"Python syntax check failed: {err or out}")
                            suggested_corrections.append("Fix Python syntax errors reported by py_compile.")

                has_py_tests = any(ws.glob("test_*.py")) or (ws / "tests").is_dir()
                if has_py_tests:
                    py_exe = sys.executable or shutil.which("python") or shutil.which("py")
                    pytest_cmd = [py_exe, "-m", "pytest", "-q"] if py_exe else (["pytest", "-q"] if shutil.which("pytest") else None)
                    if pytest_cmd:
                        commands_run.append("pytest -q")
                        code, out, err = await self._run_cmd(pytest_cmd, ws, timeout_seconds=45.0)
                        evidence["pytest_output"] = (out or err)[:1500]
                        if code == 0:
                            passed_checks.append("pytest_suite")
                        else:
                            failed_checks.append(f"pytest failed (exit {code}): {(err or out)[:300]}")
                            suggested_corrections.append("Inspect failing pytest assertions and fix implementation.")

                pkg_json = ws / "package.json"
                if pkg_json.exists() and (ws / "node_modules").is_dir() and shutil.which("npm"):
                    try:
                        pkg = json.loads(pkg_json.read_text(encoding="utf-8"))
                        scripts = pkg.get("scripts") if isinstance(pkg, dict) else {}
                    except ValueError:
                        scripts = {}
                    if isinstance(scripts, dict) and "test" in scripts:
                        commands_run.append("npm test -- --run")
                        code, out, err = await self._run_cmd(
                            ["npm", "test", "--", "--run"], ws, timeout_seconds=60.0
                        )
                        evidence["npm_test_output"] = (out or err)[:1500]
                        if code == 0:
                            passed_checks.append("npm_test")
                        else:
                            failed_checks.append(f"npm test failed (exit {code})")
                            suggested_corrections.append("Fix failing frontend/Node tests.")

        duration_ms = round((time.perf_counter() - start) * 1000.0, 2)
        passed = len(failed_checks) == 0
        summary = (
            f"QA verified {len(passed_checks)} check(s) in {duration_ms}ms."
            if passed
            else f"QA failed {len(failed_checks)} check(s): {'; '.join(failed_checks[:3])}"
        )
        report = QAReport(
            task_id=task.id,
            project_id=task.project_id,
            passed=passed,
            passed_checks=passed_checks,
            failed_checks=failed_checks,
            warnings=warnings,
            evidence=evidence,
            suggested_corrections=suggested_corrections,
            commands_run=commands_run,
            responsible_agent_id=task.assigned_agent_id if not passed else None,
            summary=summary,
            duration_ms=duration_ms,
        )
        if self._command_store is not None:
            try:
                await self._command_store.record_qa_result(
                    task_id=task.id,
                    project_id=task.project_id,
                    passed=report.passed,
                    passed_checks=report.passed_checks,
                    failed_checks=report.failed_checks,
                    warnings=report.warnings,
                    evidence=report.evidence,
                    suggested_corrections=report.suggested_corrections,
                    duration_ms=report.duration_ms,
                )
            except Exception:
                pass
        return report
