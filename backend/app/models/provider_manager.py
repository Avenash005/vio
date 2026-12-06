"""Provider adapter lifecycle, health check aggregation, and live model discovery."""

from __future__ import annotations

import asyncio
from collections.abc import Mapping

import httpx

from app.core.config import AppSettings, CredentialResolver
from app.models.errors import ProviderAuthError, ProviderError
from app.models.providers._openai_compat import (
    execute_openai_discover,
    execute_openai_generate,
    execute_openai_health_check,
    execute_openai_stream,
)
from app.models.providers.anthropic import AnthropicProvider
from app.models.providers.base import BaseModelProvider
from app.models.providers.gemini import GeminiProvider
from app.models.providers.ollama import OllamaProvider
from app.models.providers.openai import OpenAIProvider
from app.models.providers.openrouter import OpenRouterProvider
from app.models.registry import ModelRegistry
from app.models.schemas import (
    DiscoveredModel,
    InferenceRequest,
    InferenceResponse,
    ModelDiscoveryResponse,
    ProviderConfig,
    ProviderDiscoveryResult,
    ProviderHealthListResponse,
    ProviderHealthStatus,
    StreamChunk,
)


class GenericOpenAICompatProvider(BaseModelProvider):
    """Adapter for any additional configurable OpenAI-compatible API endpoint."""

    def _headers(self, api_key: str) -> dict[str, str]:
        headers = {"Content-Type": "application/json"}
        if api_key:
            headers["Authorization"] = f"Bearer {api_key}"
        return headers

    async def health_check(self) -> ProviderHealthStatus:
        if not self.config.enabled:
            return self._health_disabled()
        try:
            api_key = self._require_api_key()
        except ProviderAuthError as exc:
            return self._health_unconfigured(str(exc))
        return await execute_openai_health_check(self, self._headers(api_key), api_key)

    async def discover_models(self) -> list[DiscoveredModel]:
        self._ensure_enabled()
        api_key = self._require_api_key()
        return await execute_openai_discover(self, self._headers(api_key), api_key)

    async def generate(self, request: InferenceRequest) -> InferenceResponse:
        self._ensure_enabled()
        api_key = self._require_api_key()
        return await execute_openai_generate(self, request, self._headers(api_key), api_key)

    async def stream(self, request: InferenceRequest):
        self._ensure_enabled()
        api_key = self._require_api_key()
        async for chunk in execute_openai_stream(self, request, self._headers(api_key), api_key):
            yield chunk

_PROVIDER_CLASSES: dict[str, type[BaseModelProvider]] = {
    "ollama": OllamaProvider,
    "openai": OpenAIProvider,
    "anthropic": AnthropicProvider,
    "gemini": GeminiProvider,
    "openrouter": OpenRouterProvider,
}


class ProviderManager:
    """Instantiates and manages provider adapters for all configured AI providers."""

    def __init__(
        self,
        model_registry: ModelRegistry,
        settings: AppSettings,
        credential_resolver: CredentialResolver,
        *,
        transports: Mapping[str, httpx.AsyncBaseTransport] | None = None,
        retry_base_delay: float = 0.25,
    ) -> None:
        self._providers: dict[str, BaseModelProvider] = {}
        transport_map = dict(transports or {})

        for status in model_registry.list_providers(settings.configured_secrets):
            cfg = model_registry.get_provider(status.id)
            if cfg is None:
                continue
            adapter = self._build_adapter(
                cfg=cfg,
                settings=settings,
                credential_resolver=credential_resolver,
                transport=transport_map.get(cfg.id),
                retry_base_delay=retry_base_delay,
            )
            self._providers[cfg.id] = adapter

    @staticmethod
    def _build_adapter(
        cfg: ProviderConfig,
        settings: AppSettings,
        credential_resolver: CredentialResolver,
        transport: httpx.AsyncBaseTransport | None,
        retry_base_delay: float,
    ) -> BaseModelProvider:
        cls = _PROVIDER_CLASSES.get(cfg.id)
        if cls is None:
            if cfg.api_format in ("openai", "auto"):
                cls = GenericOpenAICompatProvider
            elif cfg.api_format == "ollama":
                cls = OllamaProvider
            elif cfg.api_format == "anthropic":
                cls = AnthropicProvider
            elif cfg.api_format == "gemini":
                cls = GeminiProvider
            else:
                raise ValueError(f"Unsupported provider id '{cfg.id}'")

        # Apply settings override for Ollama base_url / timeout if configured.
        effective_cfg = cfg
        timeout = float(settings.orchestrator.default_timeout_seconds)
        if cfg.id == "ollama" or cfg.api_format == "ollama":
            effective_cfg = cfg.model_copy(update={"base_url": settings.ollama.base_url})
            timeout = settings.ollama.timeout_seconds

        return cls(
            config=effective_cfg,
            credential_resolver=credential_resolver,
            default_timeout_seconds=timeout,
            max_retries=settings.orchestrator.max_retries,
            retry_base_delay=retry_base_delay,
            transport=transport,
        )

    async def aclose(self) -> None:
        """Close pooled HTTP connections across all provider adapters."""
        await asyncio.gather(*(adapter.aclose() for adapter in self._providers.values()))

    def get_provider(self, provider_id: str) -> BaseModelProvider | None:
        return self._providers.get(provider_id)

    def list_provider_ids(self) -> list[str]:
        return list(self._providers.keys())

    async def check_all_health(self) -> ProviderHealthListResponse:
        """Run health checks concurrently across all registered providers."""
        adapters = list(self._providers.values())
        results: list[ProviderHealthStatus] = await asyncio.gather(
            *(adapter.health_check() for adapter in adapters)
        )
        healthy_count = sum(1 for r in results if r.healthy)
        return ProviderHealthListResponse(
            count=len(results),
            healthy_count=healthy_count,
            providers=results,
        )

    async def discover_all_models(self) -> ModelDiscoveryResponse:
        """Discover models from discovery-capable providers without failing on unconfigured ones."""
        results: list[ProviderDiscoveryResult] = await asyncio.gather(
            *(self._discover_one(adapter) for adapter in self._providers.values())
        )
        total = sum(len(item.models) for item in results)
        return ModelDiscoveryResponse(total_discovered=total, providers=results)

    async def _discover_one(self, adapter: BaseModelProvider) -> ProviderDiscoveryResult:
        if not adapter.config.enabled:
            return ProviderDiscoveryResult(
                provider_id=adapter.provider_id,
                status="skipped",
                error="Provider is disabled in configuration",
            )
        if not adapter.config.supports_discovery:
            return ProviderDiscoveryResult(
                provider_id=adapter.provider_id,
                status="skipped",
                error="Provider does not advertise model discovery",
            )
        try:
            models = await adapter.discover_models()
            return ProviderDiscoveryResult(
                provider_id=adapter.provider_id,
                status="ok",
                models=models,
            )
        except ProviderAuthError as exc:
            return ProviderDiscoveryResult(
                provider_id=adapter.provider_id,
                status="skipped",
                error=str(exc),
            )
        except ProviderError as exc:
            return ProviderDiscoveryResult(
                provider_id=adapter.provider_id,
                status="error",
                error=str(exc),
            )
