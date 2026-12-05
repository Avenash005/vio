"""Tests for configuration loading, overrides, and secret safety."""

from __future__ import annotations

import logging
from pathlib import Path

import pytest

from app.core.config import EnvSettings, build_app_settings, load_yaml_file
from app.core.logging import SecretRedactionFilter


def test_build_app_settings_loads_yaml_and_overrides(project_root: Path, tmp_path: Path) -> None:
    env = EnvSettings(
        _env_file=None,
        violet_app_name="Violet Test",
        violet_max_concurrent_slots=3,
        violet_ollama_base_url="http://127.0.0.1:11435/",
        violet_log_dir=tmp_path / "logs",
        openai_api_key="sk-secret-do-not-leak-abcdef",
    )
    settings = build_app_settings(project_root=project_root, env_settings=env)

    assert settings.platform.name == "Violet Test"
    assert settings.platform.organization == "Violet Star"
    assert settings.orchestrator.max_concurrent_slots == 3
    assert settings.ollama.base_url == "http://127.0.0.1:11435"
    assert settings.security.github_write_enabled is False
    assert settings.configured_secrets["OPENAI_API_KEY"] is True
    assert settings.configured_secrets["ANTHROPIC_API_KEY"] is False

    serialized = settings.model_dump_json()
    assert "sk-secret-do-not-leak-abcdef" not in serialized


def test_load_yaml_file_errors(tmp_path: Path) -> None:
    missing = tmp_path / "missing.yaml"
    with pytest.raises(FileNotFoundError):
        load_yaml_file(missing)

    non_mapping = tmp_path / "list.yaml"
    non_mapping.write_text("- item1\n- item2\n", encoding="utf-8")
    with pytest.raises(ValueError):
        load_yaml_file(non_mapping)


def test_secret_redaction_filter_masks_tokens() -> None:
    redaction_filter = SecretRedactionFilter()
    record = logging.LogRecord(
        name="test",
        level=logging.INFO,
        pathname=__file__,
        lineno=1,
        msg="Using token sk-proj1234567890abcdef and ghp_1234567890abcdef1234",
        args=(),
        exc_info=None,
    )
    assert redaction_filter.filter(record) is True
    assert "sk-proj1234567890abcdef" not in record.getMessage()
    assert "ghp_1234567890abcdef1234" not in record.getMessage()
    assert "[REDACTED]" in record.getMessage()
