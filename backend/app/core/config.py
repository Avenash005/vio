"""Configuration management combining environment variables and YAML files."""

from __future__ import annotations

import os
from functools import lru_cache
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

import yaml
from pydantic import BaseModel, Field, SecretStr, field_validator
from pydantic_settings import BaseSettings, SettingsConfigDict


def _default_project_root() -> Path:
    """Resolve the repository root directory from backend/app/core/config.py."""
    return Path(__file__).resolve().parents[3]


class PlatformConfig(BaseModel):
    """Platform identity and lifecycle metadata loaded from settings.yaml."""

    name: str = "Violet Orchestrator"
    organization: str = "Violet Star"
    version: str = "0.1.0"
    phase: int = 1
    environment: str = "development"


class OrchestratorLimitsConfig(BaseModel):
    """Execution concurrency, timeout, and retry settings."""

    max_concurrent_slots: int = Field(default=5, ge=1, le=32)
    default_timeout_seconds: int = Field(default=120, ge=5, le=3600)
    max_retries: int = Field(default=2, ge=0, le=10)
    max_tool_iterations: int = Field(default=12, ge=1, le=50)
    max_remediation_attempts: int = Field(default=2, ge=0, le=10)
    workspace_isolation_mode: str = "git_worktree"


class HardwareProfileConfig(BaseModel):
    """Hardware resource budget constraints for local model execution."""

    target_vram_mb: int = Field(default=8188, ge=0)
    max_simultaneous_local_large_models: int = Field(default=1, ge=1)
    prefer_cloud_for_heavy_reasoning: bool = True


class OllamaSettingsConfig(BaseModel):
    """Ollama client defaults from YAML config."""

    base_url: str = "http://127.0.0.1:11434"
    timeout_seconds: float = Field(default=90.0, gt=0.1, le=600.0)
    health_timeout_seconds: float = Field(default=5.0, gt=0.1, le=60.0)
    keep_alive: str = "5m"
    default_num_ctx: int = Field(default=8192, ge=512, le=131072)
    require_approval_for_pull: bool = True


class SecurityPolicyConfig(BaseModel):
    """Baseline permission and approval boundary settings."""

    github_write_enabled: bool = False
    require_api_auth: bool = False
    require_approval_for: list[str] = Field(default_factory=list)


class ModelResilienceConfig(BaseModel):
    """Configurable circuit-breaker, health caching, and bounded retry settings."""

    circuit_failure_threshold: int = Field(default=3, ge=1, le=20)
    circuit_rate_limit_threshold: int = Field(default=2, ge=1, le=20)
    circuit_cooldown_seconds: float = Field(default=30.0, gt=0.0, le=3600.0)
    health_cache_ttl_seconds: float = Field(default=15.0, ge=0.0, le=600.0)
    health_monitor_interval_seconds: float = Field(default=30.0, ge=0.0, le=600.0)
    gateway_retry_budget: int = Field(default=3, ge=0, le=20)
    max_attempts_per_request: int = Field(default=4, ge=1, le=20)


class YamlAppConfig(BaseModel):
    """Validated structure of config/settings.yaml."""

    platform: PlatformConfig = Field(default_factory=PlatformConfig)
    orchestrator: OrchestratorLimitsConfig = Field(default_factory=OrchestratorLimitsConfig)
    hardware: HardwareProfileConfig = Field(default_factory=HardwareProfileConfig)
    ollama: OllamaSettingsConfig = Field(default_factory=OllamaSettingsConfig)
    security: SecurityPolicyConfig = Field(default_factory=SecurityPolicyConfig)
    resilience: ModelResilienceConfig = Field(default_factory=ModelResilienceConfig)


class EnvSettings(BaseSettings):
    """Environment-variable overrides and secret credentials.

    Credentials are stored as SecretStr so they are never serialized or printed
    in plain text by accident.
    """

    model_config = SettingsConfigDict(
        env_file=(".env", str(_default_project_root() / ".env")),
        env_file_encoding="utf-8",
        extra="ignore",
        case_sensitive=False,
    )

    violet_app_name: str | None = None
    violet_env: str | None = None
    violet_host: str = "127.0.0.1"
    violet_port: int = Field(default=8000, ge=1, le=65535)
    violet_log_level: str = "INFO"
    violet_config_dir: Path | None = None
    violet_workspace_dir: Path | None = None
    violet_log_dir: Path | None = None
    violet_db_path: Path | None = None
    violet_max_concurrent_slots: int | None = Field(default=None, ge=1, le=32)
    violet_ollama_base_url: str | None = None
    violet_ollama_timeout_seconds: float | None = Field(default=None, gt=0.1, le=600.0)
    violet_api_token: SecretStr | None = None
    violet_require_api_auth: bool | None = None
    violet_public_origin: str | None = None

    openai_api_key: SecretStr | None = None
    anthropic_api_key: SecretStr | None = None
    gemini_api_key: SecretStr | None = None
    openrouter_api_key: SecretStr | None = None
    github_token: SecretStr | None = None

    @field_validator("violet_log_level")
    @classmethod
    def _normalize_log_level(cls, value: str) -> str:
        allowed = {"DEBUG", "INFO", "WARNING", "ERROR", "CRITICAL"}
        upper = value.strip().upper()
        if upper not in allowed:
            raise ValueError(f"Invalid log level '{value}'. Must be one of {sorted(allowed)}.")
        return upper


class AppSettings(BaseModel):
    """Resolved runtime configuration combining environment and YAML settings."""

    project_root: Path
    config_dir: Path
    workspace_dir: Path
    log_dir: Path
    db_path: Path
    host: str
    port: int
    log_level: str
    platform: PlatformConfig
    orchestrator: OrchestratorLimitsConfig
    hardware: HardwareProfileConfig
    ollama: OllamaSettingsConfig
    security: SecurityPolicyConfig
    resilience: ModelResilienceConfig = Field(default_factory=ModelResilienceConfig)
    configured_secrets: dict[str, bool]
    api_auth_enabled: bool = False
    api_auth_required: bool = False
    public_origin: str | None = None

    @property
    def agents_config_path(self) -> Path:
        return self.config_dir / "agents.yaml"

    @property
    def models_config_path(self) -> Path:
        return self.config_dir / "models.yaml"

    @property
    def settings_config_path(self) -> Path:
        return self.config_dir / "settings.yaml"


def load_yaml_file(path: Path) -> dict[str, Any]:
    """Load a YAML mapping from disk, raising a clear error on invalid content."""
    if not path.exists():
        raise FileNotFoundError(f"Configuration file not found: {path}")
    raw_text = path.read_text(encoding="utf-8")
    loaded = yaml.safe_load(raw_text)
    if loaded is None:
        return {}
    if not isinstance(loaded, dict):
        raise ValueError(f"Expected top-level YAML mapping in {path}, got {type(loaded).__name__}")
    return loaded


def _resolve_dir(candidate: Path | None, default_relative: str, root: Path) -> Path:
    if candidate is None:
        return (root / default_relative).resolve()
    if candidate.is_absolute():
        return candidate.resolve()
    return (root / candidate).resolve()


class CredentialResolver:
    """Runtime secret lookup that never stores plaintext credentials on AppSettings."""

    def __init__(self, env_settings: EnvSettings | None = None) -> None:
        self._env_settings = env_settings

    def get_secret(self, env_var_name: str | None) -> str | None:
        """Return a trimmed credential string from EnvSettings or process env, or None."""
        if not env_var_name:
            return None
        if self._env_settings is not None:
            attr_map: dict[str, SecretStr | None] = {
                "OPENAI_API_KEY": self._env_settings.openai_api_key,
                "ANTHROPIC_API_KEY": self._env_settings.anthropic_api_key,
                "GEMINI_API_KEY": self._env_settings.gemini_api_key,
                "OPENROUTER_API_KEY": self._env_settings.openrouter_api_key,
                "GITHUB_TOKEN": self._env_settings.github_token,
                "VIOLET_API_TOKEN": self._env_settings.violet_api_token,
            }
            secret = attr_map.get(env_var_name)
            if secret is not None:
                val = secret.get_secret_value().strip()
                return val or None
        raw = os.environ.get(env_var_name, "").strip()
        return raw or None

    def has_secret(self, env_var_name: str | None) -> bool:
        """Return True if the credential is configured and non-empty."""
        return self.get_secret(env_var_name) is not None


def _has_secret_env(env_var_name: str, env_settings: EnvSettings) -> bool:
    """Check whether a named credential environment variable has a non-empty value."""
    return CredentialResolver(env_settings).has_secret(env_var_name)


def build_app_settings(
    project_root: Path | None = None,
    env_settings: EnvSettings | None = None,
) -> AppSettings:
    """Construct resolved AppSettings from YAML config and environment overrides."""
    root = (project_root or _default_project_root()).resolve()
    env = env_settings or EnvSettings()

    config_dir = _resolve_dir(env.violet_config_dir, "config", root)
    workspace_dir = _resolve_dir(env.violet_workspace_dir, "workspace", root)
    log_dir = _resolve_dir(env.violet_log_dir, "logs", root)
    db_path = (
        (env.violet_db_path.resolve() if env.violet_db_path.is_absolute() else (root / env.violet_db_path).resolve())
        if env.violet_db_path is not None
        else (workspace_dir.parent / "data" / "violet_orchestrator.db").resolve()
    )

    settings_path = config_dir / "settings.yaml"
    yaml_data = load_yaml_file(settings_path) if settings_path.exists() else {}
    yaml_cfg = YamlAppConfig.model_validate(yaml_data)

    platform_cfg = yaml_cfg.platform.model_copy()
    if env.violet_app_name:
        platform_cfg.name = env.violet_app_name
    if env.violet_env:
        platform_cfg.environment = env.violet_env

    orchestrator_cfg = yaml_cfg.orchestrator.model_copy()
    if env.violet_max_concurrent_slots is not None:
        orchestrator_cfg.max_concurrent_slots = env.violet_max_concurrent_slots

    ollama_cfg = yaml_cfg.ollama.model_copy()
    if env.violet_ollama_base_url:
        ollama_cfg.base_url = env.violet_ollama_base_url.rstrip("/")
    else:
        ollama_cfg.base_url = ollama_cfg.base_url.rstrip("/")
    if env.violet_ollama_timeout_seconds is not None:
        ollama_cfg.timeout_seconds = env.violet_ollama_timeout_seconds

    configured_secrets = {
        env_name: _has_secret_env(env_name, env)
        for env_name in (
            "OPENAI_API_KEY",
            "ANTHROPIC_API_KEY",
            "GEMINI_API_KEY",
            "OPENROUTER_API_KEY",
            "GITHUB_TOKEN",
        )
    }

    security_cfg = yaml_cfg.security.model_copy()
    if env.violet_require_api_auth is not None:
        security_cfg.require_api_auth = env.violet_require_api_auth

    non_loopback_host = env.violet_host.strip().lower() not in {"127.0.0.1", "localhost", "::1"}
    token_defined = (env.violet_api_token is not None) or ("VIOLET_API_TOKEN" in os.environ)
    api_auth_enabled = _has_secret_env("VIOLET_API_TOKEN", env)
    api_auth_required = bool(
        security_cfg.require_api_auth
        or non_loopback_host
        or platform_cfg.environment.strip().lower() == "production"
        or token_defined
    )
    public_origin = env.violet_public_origin.rstrip("/") if env.violet_public_origin else None
    if public_origin:
        parsed_origin = urlsplit(public_origin)
        if (
            parsed_origin.scheme not in {"http", "https"}
            or not parsed_origin.hostname
            or parsed_origin.username is not None
            or parsed_origin.password is not None
            or parsed_origin.path
            or parsed_origin.query
            or parsed_origin.fragment
        ):
            raise ValueError("Security configuration error: VIOLET_PUBLIC_ORIGIN must be a valid origin without credentials, path, query, or fragment.")
    if (
        non_loopback_host
        or platform_cfg.environment.strip().lower() == "production"
        or security_cfg.require_api_auth
    ) and not api_auth_enabled:
        raise ValueError(
            "Security configuration error: VIOLET_API_TOKEN must be configured and non-empty "
            "when binding non-loopback hosts, running in production, or require_api_auth is enabled."
        )
    if (non_loopback_host or platform_cfg.environment.strip().lower() == "production") and (
        not public_origin or not public_origin.startswith("https://")
    ):
        raise ValueError("Security configuration error: VIOLET_PUBLIC_ORIGIN must be an HTTPS origin for production or non-loopback deployments.")

    return AppSettings(
        project_root=root,
        config_dir=config_dir,
        workspace_dir=workspace_dir,
        log_dir=log_dir,
        db_path=db_path,
        host=env.violet_host,
        port=env.violet_port,
        log_level=env.violet_log_level,
        platform=platform_cfg,
        orchestrator=orchestrator_cfg,
        hardware=yaml_cfg.hardware,
        ollama=ollama_cfg,
        security=security_cfg,
        resilience=yaml_cfg.resilience,
        configured_secrets=configured_secrets,
        api_auth_enabled=api_auth_enabled,
        api_auth_required=api_auth_required,
        public_origin=public_origin,
    )


@lru_cache(maxsize=1)
def get_settings() -> AppSettings:
    """Return cached application settings instance."""
    return build_app_settings()
