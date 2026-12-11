"""Uvicorn app factory for subprocess regressions, isolated from developer config."""

from __future__ import annotations

from app.core.config import EnvSettings

# This module runs in a fresh Uvicorn process, outside pytest's conftest hooks.
# Disable only dotenv loading for that subprocess before importing app.main,
# whose module-level app factory is constructed during import.
EnvSettings.model_config = {**EnvSettings.model_config, "env_file": None}

from app.main import app
