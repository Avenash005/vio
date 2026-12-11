"""Model and provider registry backed by config/models.yaml."""

from __future__ import annotations

from pathlib import Path

from pydantic import BaseModel, Field

from app.core.config import load_yaml_file
from app.models.schemas import (
    ModelProfile,
    ModelStatus,
    OllamaConnectivityStatus,
    ProviderConfig,
    ProviderStatus,
)


class _ModelsYamlPayload(BaseModel):
    providers: list[ProviderConfig] = Field(default_factory=list)
    models: list[ModelProfile] = Field(default_factory=list)


class ModelRegistry:
    """In-memory registry for AI providers and configurable model profiles."""

    def __init__(
        self,
        providers: list[ProviderConfig] | None = None,
        models: list[ModelProfile] | None = None,
    ) -> None:
        self._providers: dict[str, ProviderConfig] = {}
        self._models: dict[str, ModelProfile] = {}

        for provider in providers or []:
            self.register_provider(provider)
        for model in models or []:
            self.register_model(model)

    @classmethod
    def from_yaml(cls, path: Path) -> ModelRegistry:
        """Load and validate providers and model profiles from YAML."""
        raw = load_yaml_file(path)
        payload = _ModelsYamlPayload.model_validate(raw)
        return cls(providers=payload.providers, models=payload.models)

    def register_provider(self, provider: ProviderConfig) -> None:
        """Register a model provider, rejecting duplicate IDs."""
        if provider.id in self._providers:
            raise ValueError(f"Duplicate provider id '{provider.id}' in registry")
        self._providers[provider.id] = provider

    def register_model(self, model: ModelProfile) -> None:
        """Register a model profile, verifying its provider exists."""
        if model.id in self._models:
            raise ValueError(f"Duplicate model id '{model.id}' in registry")
        if model.provider_id not in self._providers:
            raise ValueError(
                f"Model '{model.id}' references unknown provider '{model.provider_id}'"
            )
        self._models[model.id] = model

    def list_providers(self, configured_secrets: dict[str, bool] | None = None) -> list[ProviderStatus]:
        """Return safe provider status entries without ever exposing secret values."""
        secrets = configured_secrets or {}
        statuses: list[ProviderStatus] = []
        for provider in self._providers.values():
            key_configured = (
                bool(secrets.get(provider.api_key_env, False))
                if provider.requires_api_key and provider.api_key_env
                else not provider.requires_api_key
            )
            statuses.append(
                ProviderStatus(
                    id=provider.id,
                    name=provider.name,
                    kind=provider.kind,
                    base_url=provider.base_url,
                    enabled=provider.enabled,
                    requires_api_key=provider.requires_api_key,
                    api_key_env=provider.api_key_env,
                    api_key_configured=key_configured,
                    supports_discovery=provider.supports_discovery,
                    supports_streaming=provider.supports_streaming,
                )
            )
        return statuses

    def get_provider(self, provider_id: str) -> ProviderConfig | None:
        return self._providers.get(provider_id)

    def get_model(self, model_id: str) -> ModelProfile | None:
        return self._models.get(model_id)

    def list_models(
        self,
        configured_secrets: dict[str, bool] | None = None,
        ollama_status: OllamaConnectivityStatus | None = None,
    ) -> list[ModelStatus]:
        """Return configured models enriched with real provider/Ollama availability."""
        secrets = configured_secrets or {}
        installed_ollama_names = {
            item.name for item in (ollama_status.installed_models if ollama_status else [])
        }
        ollama_connected = ollama_status.connected if ollama_status else False

        results: list[ModelStatus] = []
        for model in self._models.values():
            provider = self._providers[model.provider_id]
            available, reason = self._evaluate_availability(
                model=model,
                provider=provider,
                secrets=secrets,
                ollama_connected=ollama_connected,
                installed_ollama_names=installed_ollama_names,
            )
            results.append(
                ModelStatus(
                    id=model.id,
                    provider_id=model.provider_id,
                    model_name=model.model_name,
                    display_name=model.display_name,
                    tier=model.tier,
                    capabilities=model.capabilities,
                    context_window=model.context_window,
                    estimated_vram_mb=model.estimated_vram_mb,
                    cost_tier=model.cost_tier,
                    latency_tier=model.latency_tier,
                    timeout_seconds=model.timeout_seconds,
                    keep_alive=model.keep_alive,
                    recommended_num_ctx=model.recommended_num_ctx,
                    enabled=model.enabled,
                    available=available,
                    availability_reason=reason,
                )
            )
        return results

    @staticmethod
    def _evaluate_availability(
        model: ModelProfile,
        provider: ProviderConfig,
        secrets: dict[str, bool],
        ollama_connected: bool,
        installed_ollama_names: set[str],
    ) -> tuple[bool, str]:
        if not model.enabled:
            return False, "Model profile is disabled in configuration"
        if not provider.enabled:
            return False, f"Provider '{provider.id}' is disabled in configuration"

        if provider.id == "ollama":
            if not ollama_connected:
                return False, "Ollama server is not connected"
            if model.model_name in installed_ollama_names:
                return True, "Installed in local Ollama"
            return False, f"Model '{model.model_name}' is not installed in Ollama"

        if provider.requires_api_key:
            env_name = provider.api_key_env or ""
            if not secrets.get(env_name, False):
                return False, f"Missing credential in environment variable {env_name}"
            return True, "Provider API key configured"

        return True, "Provider ready"

    @property
    def provider_count(self) -> int:
        return len(self._providers)

    @property
    def model_count(self) -> int:
        return len(self._models)
