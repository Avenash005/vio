"""Regression checks ensuring test settings ignore workstation configuration."""

from __future__ import annotations

import os
import hashlib
import shutil
import sqlite3
import subprocess
import sys
import tempfile
from pathlib import Path

from app.core.config import EnvSettings, build_app_settings
from app.main import app as module_app
from tests.runtime_isolation import isolated_test_environment


def test_default_test_settings_ignore_a_local_dotenv_file(
    monkeypatch, tmp_path: Path
) -> None:  # type: ignore[no-untyped-def]
    (tmp_path / ".env").write_text(
        "VIOLET_API_TOKEN=synthetic-dotenv-token\n"
        "VIOLET_ENV=production\n"
        "OPENAI_API_KEY=synthetic-provider-key\n",
        encoding="utf-8",
    )
    monkeypatch.chdir(tmp_path)

    settings = EnvSettings()

    assert settings.violet_api_token is None
    assert settings.violet_env is None
    assert settings.openai_api_key is None


def test_inherited_operator_and_provider_settings_are_isolated() -> None:
    assert "VIOLET_API_TOKEN" not in os.environ
    assert "OPENAI_API_KEY" not in os.environ
    assert "ANTHROPIC_API_KEY" not in os.environ
    assert "GEMINI_API_KEY" not in os.environ
    assert "OPENROUTER_API_KEY" not in os.environ
    assert "GITHUB_TOKEN" not in os.environ


def test_module_app_uses_temporary_data_paths(project_root: Path) -> None:
    settings = module_app.state.settings
    temp_root = Path(tempfile.gettempdir()).resolve()

    assert settings.db_path.is_relative_to(temp_root)
    assert settings.workspace_dir.is_relative_to(temp_root)
    assert settings.log_dir.is_relative_to(temp_root)
    assert not settings.db_path.is_relative_to(project_root)


def test_implicit_runtime_paths_are_scoped_to_each_test(
    project_root: Path, tmp_path: Path
) -> None:
    settings = build_app_settings(
        project_root=project_root,
        env_settings=EnvSettings(_env_file=None),
    )

    assert settings.db_path.is_relative_to(tmp_path)
    assert settings.workspace_dir.is_relative_to(tmp_path)
    assert settings.log_dir.is_relative_to(tmp_path)


def test_test_process_environment_overrides_remain_case_scoped(monkeypatch) -> None:  # type: ignore[no-untyped-def]
    monkeypatch.setenv("VIOLET_API_TOKEN", "synthetic-case-scoped-token")
    settings = EnvSettings(_env_file=None)
    assert settings.violet_api_token is not None
    assert settings.violet_api_token.get_secret_value() == "synthetic-case-scoped-token"


def test_application_bootstrap_does_not_touch_simulated_checkout_runtime(
    project_root: Path, tmp_path: Path
) -> None:
    checkout = tmp_path / "simulated-checkout"
    runtime = tmp_path / "isolated-test-runtime"
    (checkout / "config").mkdir(parents=True)
    shutil.copytree(project_root / "config", checkout / "config", dirs_exist_ok=True)

    (checkout / ".env").write_text(
        "VIOLET_ENV=production\n"
        f"VIOLET_DB_PATH={checkout / 'data' / 'violet_orchestrator.db'}\n"
        f"VIOLET_WORKSPACE_DIR={checkout / 'workspace'}\n"
        f"VIOLET_LOG_DIR={checkout / 'logs'}\n"
        "VIOLET_API_TOKEN=synthetic-dotenv-operator-token\n"
        "OPENAI_API_KEY=synthetic-dotenv-provider-key\n",
        encoding="utf-8",
    )
    fake_db = checkout / "data" / "violet_orchestrator.db"
    fake_db.parent.mkdir(parents=True)
    with sqlite3.connect(fake_db) as connection:
        connection.execute("CREATE TABLE synthetic_marker (value TEXT)")
        connection.execute("INSERT INTO synthetic_marker VALUES ('untouched-fixture')")
    fake_wal = checkout / "data" / "violet_orchestrator.db-wal"
    fake_shm = checkout / "data" / "violet_orchestrator.db-shm"
    fake_wal.write_bytes(b"synthetic-wal-marker")
    fake_shm.write_bytes(b"synthetic-shm-marker")
    fake_log = checkout / "logs" / "orchestrator.log"
    fake_log.parent.mkdir(parents=True)
    fake_log.write_bytes(b"synthetic-log-marker\n")
    fake_workspace = checkout / "workspace" / "projects" / "sample" / "keep.txt"
    fake_workspace.parent.mkdir(parents=True)
    fake_workspace.write_bytes(b"synthetic-workspace-marker\n")

    def snapshot(root: Path) -> dict[str, str]:
        return {
            path.relative_to(root).as_posix(): hashlib.sha256(path.read_bytes()).hexdigest()
            for path in root.rglob("*")
            if path.is_file()
        }

    protected_before = snapshot(checkout)
    environment = isolated_test_environment(checkout, runtime)
    runtime_paths = [
        Path(environment["VIOLET_DB_PATH"]),
        Path(environment["VIOLET_LOG_DIR"]),
        Path(environment["VIOLET_WORKSPACE_DIR"]),
    ]
    assert all(path.is_relative_to(runtime.resolve()) for path in runtime_paths)

    child_env = {
        "PATH": os.environ.get("PATH", ""),
        "PYTHONPATH": str(project_root / "backend"),
        "TEMP": str(runtime / "temp"),
        "TMP": str(runtime / "temp"),
        "SYSTEMROOT": os.environ.get("SYSTEMROOT", ""),
        **environment,
    }
    Path(child_env["TEMP"]).mkdir(parents=True)
    script = (
        "from pathlib import Path; "
        "from app.core.config import EnvSettings; "
        "EnvSettings.model_config = {**EnvSettings.model_config, 'env_file': None}; "
        "from app.main import app; "
        "assert app.state.operator_token is None; "
        "assert app.state.settings.platform.environment == 'development'; "
        "assert app.state.settings.db_path == Path(__import__('os').environ['VIOLET_DB_PATH']).resolve()"
    )
    completed = subprocess.run(
        [str(project_root / ".venv" / "Scripts" / "python.exe"), "-c", script],
        cwd=checkout,
        env=child_env,
        capture_output=True,
        text=True,
        timeout=45,
        check=False,
    )
    assert completed.returncode == 0, completed.stderr

    assert Path(environment["VIOLET_DB_PATH"]).is_file()
    assert (Path(environment["VIOLET_LOG_DIR"]) / "orchestrator.log").is_file()
    assert snapshot(checkout) == protected_before
    assert not (checkout / "data" / "violet_orchestrator.db-journal").exists()
